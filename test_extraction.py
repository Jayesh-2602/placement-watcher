#!/usr/bin/env python3
"""
test_extraction.py — Unit tests for message extraction logic.

Tests against sample HTML to verify selectors, dedup, and edge cases.
Run with:  python test_extraction.py
"""

import hashlib
import io
import sqlite3
import tempfile
import os
import sys
from pathlib import Path

# Fix Windows console encoding for emoji
if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# Set safe dummy env vars before importing watch/watch_gha so tests never require .env
for _env_key, _env_val in {
    "PORTAL_MESSAGES_URL": "https://campus.placements.iitb.ac.in/blog/placement/",
    "TELEGRAM_BOT_TOKEN": "test-token",
    "TELEGRAM_CHAT_ID": "123456",
    "SMTP_USERNAME": "test@example.com",
    "SMTP_PASSWORD": "test-password",
    "EMAIL_RECIPIENTS": "test@example.com",
}.items():
    os.environ.setdefault(_env_key, _env_val)

import watch  # noqa: E402
import watch_gha  # noqa: E402

# ─── Sample HTML ──────────────────────────────────────────────────────────────
# This is a realistic sample page with multiple message formats.
# ⚠️  Replace this with your actual portal HTML once you have it.
SAMPLE_HTML = """
<!DOCTYPE html>
<html>
<head><title>Messages — Placement Portal</title></head>
<body>
<div id="messages-container">

  <!-- Format A: div-based message cards -->
  <div class="message-item">
    <a href="/messages/1234" class="message-title">TCS Recruitment Drive — Oct 2026</a>
    <span class="message-date">02 Oct 2026</span>
    <p class="message-body">TCS is visiting campus on 15th October for B.Tech CS/IT students…</p>
  </div>

  <div class="message-item">
    <a href="/messages/1235" class="message-title">Infosys InfyTQ Registration Deadline</a>
    <span class="message-date">01 Oct 2026</span>
    <p class="message-body">Last date to register for InfyTQ certification is 5th October…</p>
  </div>

  <div class="message-item">
    <a href="/messages/1236" class="message-title">Resume Workshop — Mandatory for Final Year</a>
    <span class="message-date">30 Sep 2026</span>
    <p class="message-body">All final year students must attend the resume building workshop…</p>
  </div>

  <!-- Duplicate link with different date (should be treated as different) -->
  <div class="message-item">
    <a href="/messages/1234" class="message-title">TCS Drive Update — Rescheduled</a>
    <span class="message-date">03 Oct 2026</span>
    <p class="message-body">The TCS drive has been rescheduled to 20th October…</p>
  </div>

</div>
</body>
</html>
"""

# HTML that simulates a login redirect (session expired)
LOGIN_REDIRECT_HTML = """
<!DOCTYPE html>
<html>
<head><title>SSO Login</title></head>
<body><form id="loginForm"><input name="username"/></form></body>
</html>
"""

# HTML with no messages (structure change)
EMPTY_PAGE_HTML = """
<!DOCTYPE html>
<html>
<head><title>Messages</title></head>
<body><div id="messages-container"></div></body>
</html>
"""


def make_uid(link: str, date: str) -> str:
    raw = f"{link.strip()}|{date.strip()}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def test_extraction_with_playwright():
    """Test actual extraction using Playwright against sample HTML."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("⚠️  Playwright not installed — skipping browser-based tests.")
        print("   Run: pip install playwright && playwright install chromium")
        return False

    print("=" * 60)
    print("  TEST: Message Extraction (Playwright)")
    print("=" * 60)

    # Write sample HTML to a temp file
    with tempfile.NamedTemporaryFile(mode="w", suffix=".html", delete=False, encoding="utf-8") as f:
        f.write(SAMPLE_HTML)
        html_path = f.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()

            # ── Test 1: Basic extraction ──────────────────────────────
            page.goto(f"file://{html_path}")
            page.wait_for_timeout(500)

            items = page.query_selector_all(".message-item")
            assert len(items) == 4, f"Expected 4 items, got {len(items)}"
            print(f"  ✅ Found {len(items)} message items")

            # Extract each message
            messages = []
            for item in items:
                title_el = item.query_selector(".message-title")
                date_el = item.query_selector(".message-date")
                link_el = item.query_selector("a[href]")
                body_el = item.query_selector(".message-body")

                title = title_el.inner_text().strip() if title_el else ""
                date = date_el.inner_text().strip() if date_el else ""
                href = link_el.get_attribute("href") if link_el else ""
                body = body_el.inner_text().strip()[:200] if body_el else ""
                uid = make_uid(href, date)

                messages.append({
                    "uid": uid, "title": title, "date": date,
                    "link": href, "body": body
                })

            # ── Test 2: Verify extracted data ─────────────────────────
            assert messages[0]["title"] == "TCS Recruitment Drive — Oct 2026"
            assert messages[0]["date"] == "02 Oct 2026"
            assert messages[0]["link"] == "/messages/1234"
            print(f"  ✅ Message 1: {messages[0]['title']}")

            assert messages[1]["title"] == "Infosys InfyTQ Registration Deadline"
            print(f"  ✅ Message 2: {messages[1]['title']}")

            assert messages[2]["title"] == "Resume Workshop — Mandatory for Final Year"
            print(f"  ✅ Message 3: {messages[2]['title']}")

            # ── Test 3: Dedup — same link, different date = different UID
            assert messages[0]["link"] == messages[3]["link"], "Links should match"
            assert messages[0]["uid"] != messages[3]["uid"], "UIDs should differ (different dates)"
            print(f"  ✅ Dedup: same link + different date → different UIDs")

            # ── Test 4: Dedup — identical link + date = same UID ──────
            uid_a = make_uid("/messages/1234", "02 Oct 2026")
            uid_b = make_uid("/messages/1234", "02 Oct 2026")
            assert uid_a == uid_b, "Identical link+date should produce same UID"
            print(f"  ✅ Dedup: identical link+date → same UID")

            # ── Test 5: Session expiry detection ─────────────────────
            with tempfile.NamedTemporaryFile(mode="w", suffix=".html", delete=False, encoding="utf-8") as lf:
                lf.write(LOGIN_REDIRECT_HTML)
                login_path = lf.name

            page.goto(f"file://{login_path}")
            # Simulate checking URL for login markers
            # (In real usage, the URL would be the SSO URL, not a file://)
            # We test the marker-matching logic directly:
            test_urls = [
                ("https://sso.college.ac.in/cas/login?service=...", True),
                ("https://portal.college.ac.in/auth/saml", True),
                ("https://portal.college.ac.in/messages", False),
                ("https://accounts.google.com/signin", True),
            ]
            login_markers = ["/login", "/sso", "/cas/", "/auth", "signin", "saml"]
            for url, expected in test_urls:
                detected = any(m in url.lower() for m in login_markers)
                assert detected == expected, f"URL {url}: expected {expected}, got {detected}"
            print(f"  ✅ Session expiry detection: all URL patterns correct")

            # ── Test 6: Empty page (structure change) ────────────────
            with tempfile.NamedTemporaryFile(mode="w", suffix=".html", delete=False, encoding="utf-8") as ef:
                ef.write(EMPTY_PAGE_HTML)
                empty_path = ef.name

            page.goto(f"file://{empty_path}")
            page.wait_for_timeout(500)
            empty_items = page.query_selector_all(".message-item")
            assert len(empty_items) == 0, "Expected 0 items on empty page"
            print(f"  ✅ Structure change detection: 0 items on empty page")

            os.unlink(login_path)
            os.unlink(empty_path)
            browser.close()

    finally:
        os.unlink(html_path)

    return True


def test_database_logic():
    """Test SQLite dedup and first-run seeding logic."""
    print()
    print("=" * 60)
    print("  TEST: Database Logic")
    print("=" * 60)

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    try:
        conn = sqlite3.connect(db_path)

        # Init
        conn.execute("""
            CREATE TABLE IF NOT EXISTS seen_messages (
                uid TEXT PRIMARY KEY, title TEXT, date TEXT, link TEXT, first_seen REAL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)
        """)
        conn.commit()

        # Test first-run detection
        row = conn.execute("SELECT value FROM meta WHERE key = 'seeded'").fetchone()
        assert row is None, "Should be first run"
        print("  ✅ First run detected correctly")

        # Seed some messages
        test_msgs = [
            (make_uid("/msg/1", "01 Oct"), "Msg 1", "01 Oct", "/msg/1", 1.0),
            (make_uid("/msg/2", "02 Oct"), "Msg 2", "02 Oct", "/msg/2", 2.0),
        ]
        for m in test_msgs:
            conn.execute("INSERT OR IGNORE INTO seen_messages VALUES (?, ?, ?, ?, ?)", m)
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('seeded', '1')")
        conn.commit()

        # Verify seeded
        row = conn.execute("SELECT value FROM meta WHERE key = 'seeded'").fetchone()
        assert row is not None, "Should be seeded now"
        print("  ✅ Seeded flag set correctly")

        # Verify dedup
        uid1 = make_uid("/msg/1", "01 Oct")
        seen = conn.execute("SELECT 1 FROM seen_messages WHERE uid = ?", (uid1,)).fetchone()
        assert seen is not None, "Message 1 should be seen"
        print("  ✅ Existing message correctly marked as seen")

        uid_new = make_uid("/msg/3", "03 Oct")
        seen = conn.execute("SELECT 1 FROM seen_messages WHERE uid = ?", (uid_new,)).fetchone()
        assert seen is None, "Message 3 should be unseen"
        print("  ✅ New message correctly detected as unseen")

        # Verify seen count
        count = conn.execute("SELECT COUNT(*) FROM seen_messages").fetchone()[0]
        assert count == 2, f"Expected 2 seen, got {count}"
        print(f"  ✅ Seen count: {count}")

        # Test INSERT OR IGNORE (no duplicate crash)
        conn.execute("INSERT OR IGNORE INTO seen_messages VALUES (?, ?, ?, ?, ?)", test_msgs[0])
        conn.commit()
        count = conn.execute("SELECT COUNT(*) FROM seen_messages").fetchone()[0]
        assert count == 2, "Should still be 2 after duplicate insert"
        print("  ✅ Duplicate insert handled (INSERT OR IGNORE)")

        conn.close()
    finally:
        os.unlink(db_path)

    return True


def test_notification_formatting():
    """Test that notification text includes the full message body."""
    print()
    print("=" * 60)
    print("  TEST: Notification Formatting")
    print("=" * 60)

    def html_escape(s):
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    title = "TCS Recruitment Drive — Oct 2026"
    date = "02 Oct 2026"
    link = "https://portal.example.com/messages/1234"
    body = "TCS is visiting campus on 15th October for B.Tech CS/IT students."

    # Telegram format
    body_escaped = html_escape(body)
    tg_text = (
        f"📢 <b>New Placement Notice</b>\n\n"
        f"<b>{html_escape(title)}</b>\n"
        f"📅 {html_escape(date)}\n\n"
        f"{body_escaped}\n\n"
        f"🔗 <a href=\"{html_escape(link)}\">Open on Portal</a>"
    )

    assert "TCS Recruitment Drive" in tg_text
    assert date in tg_text
    assert link in tg_text
    assert "visiting campus" in tg_text  # body is now included
    print("  ✅ Telegram: title + date + full body + link")

    # Email format
    body_html_formatted = html_escape(body).replace("\n", "<br>")
    email_body = (
        f"<h3>New Placement Notice</h3>"
        f"<p><strong>{html_escape(title)}</strong></p>"
        f"<p><strong>Date:</strong> {html_escape(date)}</p>"
        f"<hr/>"
        f"<div>{body_html_formatted}</div>"
        f"<hr/>"
        f"<p><a href=\"{html_escape(link)}\">Open on Portal</a></p>"
    )

    assert title in email_body
    assert date in email_body
    assert link in email_body
    assert "visiting campus" in email_body
    print("  ✅ Email: title + date + full body + link")

    # Test HTML escaping
    dangerous_title = "Test <script>alert('xss')</script> & Co."
    escaped = html_escape(dangerous_title)
    assert "<script>" not in escaped
    assert "&lt;script&gt;" in escaped
    assert "&amp;" in escaped
    print("  ✅ HTML escaping works correctly")

    return True


def test_uid_stability():
    """Test that UIDs are stable and deterministic."""
    print()
    print("=" * 60)
    print("  TEST: UID Stability")
    print("=" * 60)

    # Same inputs → same UID
    uid1 = make_uid("/messages/1234", "02 Oct 2026")
    uid2 = make_uid("/messages/1234", "02 Oct 2026")
    assert uid1 == uid2
    print(f"  ✅ Deterministic: {uid1[:16]}...")

    # Different date → different UID
    uid3 = make_uid("/messages/1234", "03 Oct 2026")
    assert uid1 != uid3
    print(f"  ✅ Different date → different UID")

    # Different link → different UID
    uid4 = make_uid("/messages/9999", "02 Oct 2026")
    assert uid1 != uid4
    print(f"  ✅ Different link → different UID")

    # Whitespace handling
    uid5 = make_uid("  /messages/1234  ", "  02 Oct 2026  ")
    uid6 = make_uid("/messages/1234", "02 Oct 2026")
    assert uid5 == uid6
    print(f"  ✅ Whitespace-insensitive")

    return True


def test_detail_link_extraction_and_formatting():
    """Test real watch/watch_gha detail-page enrichment, link extraction, and no-link safety."""
    print()
    print("=" * 60)
    print("  TEST: Detail-Page Link Extraction & Formatting")
    print("=" * 60)

    # 1. Notice WITH a link inside the detail page (HTML parsing + Telegram/Email formatting)
    for mod_name, mod in [("watch", watch), ("watch_gha", watch_gha)]:
        msg_with_link = mod.Message(
            uid="u1",
            title="Outcome Labs | Interview Shortlist",
            date="NOVEMBER 28, 2026 AT 2:15 AM",
            link="https://campus.placements.iitb.ac.in/blog/placement/outcome-labs/",
            body="The following students have been shortlisted... Shortlist Link",
            body_html=(
                '<p>The following students have been <strong>shortlisted</strong> and '
                '<strong>waitlisted</strong> for the interview for the following job role:</p>'
                '<p><strong>Job Code 1</strong>: AI/ML Developer</p>'
                '<p><a href="https://docs.google.com/spreadsheets/d/abc123">Shortlist Link</a></p>'
                '<p><a href="/uploads/schedule.pdf">Interview Schedule</a></p>'
                '<p><a href="javascript:void(0)">Ignore JS</a> <a href="#top">Ignore Anchor</a></p>'
            ),
        )

        sent_tg = []
        sent_email = []
        orig_tg = mod._send_telegram
        orig_email = mod._send_email
        mod._send_telegram = lambda text, fallback_plain="": (sent_tg.append((text, fallback_plain)), True)[1]
        mod._send_email = lambda subj, html: (sent_email.append((subj, html)), True)[1]
        try:
            ok = mod._notify_new_message(msg_with_link)
        finally:
            mod._send_telegram = orig_tg
            mod._send_email = orig_email

        assert ok, f"{mod_name}: _notify_new_message should succeed"
        tg_text, tg_plain = sent_tg[0]
        _, email_html = sent_email[0]

        assert '<a href="https://docs.google.com/spreadsheets/d/abc123">Shortlist Link</a>' in tg_text
        assert "https://campus.placements.iitb.ac.in/uploads/schedule.pdf" in tg_text
        assert "Links in Notice:" in tg_text
        assert "javascript:" not in tg_text
        assert "#top" not in tg_text
        assert "Open on Portal" in tg_text
        assert "https://docs.google.com/spreadsheets/d/abc123" in tg_plain
        assert '<a href="https://docs.google.com/spreadsheets/d/abc123">Shortlist Link</a>' in email_html
        print(f"  ✅ {mod_name}: link extraction + relative URL + JS/anchor filtering OK")

        # 2. Notice WITH NO links inside the detail page (must NOT error or add Links block)
        msg_no_link = mod.Message(
            uid="u2",
            title="General Placement Update",
            date="NOVEMBER 28, 2026 AT 3:00 PM",
            link="https://campus.placements.iitb.ac.in/blog/placement/general-update/",
            body="Please report to LHC 101 at 5 PM.",
            body_html="<p>Please report to <strong>LHC 101</strong> at 5 PM.</p>",
        )
        sent_tg.clear()
        sent_email.clear()
        mod._send_telegram = lambda text, fallback_plain="": (sent_tg.append((text, fallback_plain)), True)[1]
        mod._send_email = lambda subj, html: (sent_email.append((subj, html)), True)[1]
        try:
            ok_no_link = mod._notify_new_message(msg_no_link)
        finally:
            mod._send_telegram = orig_tg
            mod._send_email = orig_email

        assert ok_no_link, f"{mod_name}: no-link notice should succeed"
        tg_no_link = sent_tg[0][0]
        email_no_link = sent_email[0][1]
        assert "Links in Notice:" not in tg_no_link
        assert "Links in Notice:" not in email_no_link
        assert "<b>LHC 101</b>" in tg_no_link
        assert "Open on Portal" in tg_no_link
        print(f"  ✅ {mod_name}: no-link notice handled cleanly without errors")

        # 3. Long notice truncation preserves valid HTML & keeps extracted links intact
        long_para = "<p>" + ("Student Roll No 23B0001. " * 250) + "</p>"
        msg_long = mod.Message(
            uid="u3",
            title="Long Shortlist Notice",
            date="NOVEMBER 28, 2026 AT 4:00 PM",
            link="https://campus.placements.iitb.ac.in/blog/placement/long-notice/",
            body="long text",
            body_html=long_para + '<p><a href="https://example.com/final-list">Shortlist Link</a></p>',
        )
        sent_tg.clear()
        mod._send_telegram = lambda text, fallback_plain="": (sent_tg.append((text, fallback_plain)), True)[1]
        mod._send_email = lambda subj, html: True
        try:
            mod._notify_new_message(msg_long)
        finally:
            mod._send_telegram = orig_tg
            mod._send_email = orig_email

        tg_long = sent_tg[0][0]
        assert len(tg_long) <= 4096, f"Telegram message exceeded 4096 chars: {len(tg_long)}"
        assert "... <i>(truncated)</i>" in tg_long
        assert "https://example.com/final-list" in tg_long
        print(f"  ✅ {mod_name}: long notice truncated safely ({len(tg_long)} chars) with links preserved")

    # 4. End-to-end Playwright test: listing excerpt (no link) -> detail page (has link)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("  ⚠️  Playwright not installed — skipping browser detail-page test.")
        return True

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        detail_with_link = tmp / "post1.html"
        detail_without_link = tmp / "post2.html"
        index_html = tmp / "index.html"

        detail_with_link.write_text(
            """<!DOCTYPE html><html><body>
            <article>
              <header class="entry-header">
                <h1 class="entry-title"><a href="post1.html">Outcome Labs | Interview Shortlist</a></h1>
              </header>
              <div class="entry-content">
                <p>The following students have been <strong>shortlisted</strong>:</p>
                <p><a href="https://docs.google.com/spreadsheets/d/shortlist99">Shortlist Link</a></p>
              </div>
            </article>
            </body></html>""",
            encoding="utf-8",
        )
        detail_without_link.write_text(
            """<!DOCTYPE html><html><body>
            <article>
              <div class="entry-content">
                <p>Orientation session will be held tomorrow at 10 AM.</p>
              </div>
            </article>
            </body></html>""",
            encoding="utf-8",
        )
        index_html.write_text(
            f"""<!DOCTYPE html><html><body>
            <article class="post">
              <h2 class="entry-title"><a href="{detail_with_link.as_uri()}">Outcome Labs | Interview Shortlist</a></h2>
              <time class="entry-date">NOVEMBER 28, 2026 AT 2:15 AM</time>
              <div class="entry-summary"><p>The following students have been shortlisted: Shortlist Link</p></div>
            </article>
            <article class="post">
              <h2 class="entry-title"><a href="{detail_without_link.as_uri()}">Orientation Update</a></h2>
              <time class="entry-date">NOVEMBER 28, 2026 AT 3:00 AM</time>
              <div class="entry-summary"><p>Orientation session will be held tomorrow at 10 AM.</p></div>
            </article>
            <article class="post">
              <h2 class="entry-title"><a href="{(tmp / 'missing.html').as_uri()}">Missing Detail Page</a></h2>
              <time class="entry-date">NOVEMBER 28, 2026 AT 4:00 AM</time>
              <div class="entry-summary"><p>Fallback listing excerpt text.</p></div>
            </article>
            </body></html>""",
            encoding="utf-8",
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context()
            page = context.new_page()
            page.goto(index_html.as_uri())
            msgs = watch._extract_messages(page)
            assert len(msgs) == 3, f"Expected 3 messages, got {len(msgs)}"

            # Before enrichment: listing excerpt has no href for Shortlist Link
            _, pre_links = watch._parse_body_segments(msgs[0])
            assert pre_links == [], f"Expected 0 links on listing excerpt, got {pre_links}"

            # Enrich all 3 from detail pages (note: file:// URLs don't have '/blog', so _detect_session_expiry won't trigger)
            for m in msgs:
                watch._enrich_message_from_detail(context, m)

            _, links0 = watch._parse_body_segments(msgs[0])
            assert links0 == [("Shortlist Link", "https://docs.google.com/spreadsheets/d/shortlist99")], links0
            print("  ✅ Playwright detail fetch extracted 'Shortlist Link' from post1")

            _, links1 = watch._parse_body_segments(msgs[1])
            assert links1 == [], f"Expected 0 links on post2, got {links1}"
            assert "Orientation session" in msgs[1].body
            print("  ✅ Playwright detail fetch handled no-link post2 cleanly")

            assert "Fallback listing excerpt text." in msgs[2].body
            print("  ✅ Playwright detail fetch gracefully fell back when detail page failed")

            browser.close()

    return True


def test_transient_glitch_and_alert_guards():
    """Verify transient 429/5xx, single 0-message blips, and in-page login detection."""
    print()
    print("=" * 60)
    print("  TEST: Transient Glitch & False-Alarm Guards")
    print("=" * 60)

    class _FakePage:
        def __init__(self, url="https://campus.placements.iitb.ac.in/blog/placement/", title="Placement Blog"):
            self.url = url
            self._title = title
            self.closed = False

        def title(self):
            return self._title

        def close(self):
            self.closed = True

    class _FakeContext:
        def new_page(self):
            return _FakePage()

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name

    try:
        conn = sqlite3.connect(db_path)
        watch_gha._init_db(conn)
        watch_gha._mark_seen(
            conn,
            watch_gha.Message(uid="existing1", title="Old Notice", date="01 Dec", link="https://example.com/1", body="hi"),
        )
        watch_gha._mark_seeded(conn)

        alerts = []
        orig_load = watch_gha._load_portal_messages
        orig_alert = watch_gha._notify_alert
        orig_hc_fail = watch_gha._ping_healthcheck_fail
        watch_gha._notify_alert = lambda txt: alerts.append(txt)
        watch_gha._ping_healthcheck_fail = lambda: None

        try:
            health_state = {"zero_streak": 0, "session_streak": 0}
            ctx = _FakeContext()

            # 1. Transient HTTP 429 rate-limit -> NO alert, keep looping (returns True)
            watch_gha._load_portal_messages = lambda page: ([], 429, False)
            cont = watch_gha._run_single_cycle(ctx, conn, health_state=health_state, confirm_threshold=2)
            assert cont is True and len(alerts) == 0, f"HTTP 429 should not alert: {alerts}"
            print("  ✅ Transient HTTP 429 suppressed without alert")

            # 2. Single 0-message cycle -> NO alert yet, keep looping
            watch_gha._load_portal_messages = lambda page: ([], 200, False)
            cont = watch_gha._run_single_cycle(ctx, conn, health_state=health_state, confirm_threshold=2)
            assert cont is True and len(alerts) == 0, f"Single 0-message blip should not alert: {alerts}"
            print("  ✅ Single 0-message blip tolerated (confirm_threshold=2)")

            # 3. Valid recovery cycle -> resets zero_streak back to 0
            watch_gha._load_portal_messages = lambda page: (
                [watch_gha.Message(uid="existing1", title="Old Notice", date="01 Dec", link="https://example.com/1", body="hi")],
                200,
                False,
            )
            cont = watch_gha._run_single_cycle(ctx, conn, health_state=health_state, confirm_threshold=2)
            assert cont is True and health_state["zero_streak"] == 0
            print("  ✅ Recovery cycle reset zero_streak cleanly")

            # 4. Two consecutive 0-message cycles -> alerts ONCE with diagnostics and stops loop
            watch_gha._load_portal_messages = lambda page: ([], 200, False)
            cont1 = watch_gha._run_single_cycle(ctx, conn, health_state=health_state, confirm_threshold=2)
            cont2 = watch_gha._run_single_cycle(ctx, conn, health_state=health_state, confirm_threshold=2)
            assert cont1 is True and cont2 is False
            assert len(alerts) == 1
            assert "HTTP: 200" in alerts[0] and "Title: Placement Blog" in alerts[0]
            print("  ✅ 2 consecutive 0-message cycles alerted once with HTTP/URL/Title diagnostics")
        finally:
            watch_gha._load_portal_messages = orig_load
            watch_gha._notify_alert = orig_alert
            watch_gha._ping_healthcheck_fail = orig_hc_fail
            conn.close()
    finally:
        os.unlink(db_path)

    # 5. In-page login form detection with Playwright
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content("<html><head><title>Portal</title></head><body><form><input type='password'></form></body></html>")
            assert watch_gha._has_login_form(page) is True
            page.set_content("<html><head><title>Notices</title></head><body><article><p>Please login to register.</p></article></body></html>")
            assert watch_gha._has_login_form(page) is False
            browser.close()
            print("  ✅ In-page login form detection accurate (no false positive on notice text)")
    except ImportError:
        print("  ⚠️  Playwright not installed — skipped _has_login_form browser check.")

    return True


if __name__ == "__main__":
    print()
    results = []

    results.append(("UID Stability", test_uid_stability()))
    results.append(("Notification Formatting", test_notification_formatting()))
    results.append(("Database Logic", test_database_logic()))
    results.append(("Extraction (Playwright)", test_extraction_with_playwright()))
    results.append(("Detail Link Extraction", test_detail_link_extraction_and_formatting()))
    results.append(("Transient Glitch Guards", test_transient_glitch_and_alert_guards()))

    print()
    print("=" * 60)
    print("  SUMMARY")
    print("=" * 60)
    all_pass = True
    for name, passed in results:
        status = "✅ PASS" if passed else "⚠️  SKIP/FAIL"
        print(f"  {status}  {name}")
        if not passed:
            all_pass = False

    print()
    if all_pass:
        print("  🎉 All tests passed!")
    else:
        print("  ⚠️  Some tests were skipped (likely Playwright not installed).")
    print()
    sys.exit(0 if all_pass else 1)
