#!/usr/bin/env python3
"""
watch_gha.py — Placement Portal Watcher (GitHub Actions version)

This is a single-cycle version of the watcher optimized for running as a
GitHub Actions scheduled workflow. It:
  1. Decodes state.json from the STATE_JSON_B64 env var (GitHub secret)
  2. Runs one poll-extract-notify cycle
  3. Exits (GitHub Actions handles the schedule)

All other logic (extraction, dedup, notifications) is identical to watch.py.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import smtplib
import sqlite3
import sys
import time
from dataclasses import dataclass
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from playwright.sync_api import sync_playwright, BrowserContext, Page, Error as PlaywrightError

# ─── Paths ────────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).parent
STATE_FILE = BASE_DIR / "state.json"
DB_FILE = BASE_DIR / "seen_messages.db"

# ─── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("watcher")

# ─── Config ───────────────────────────────────────────────────────────────────


def _env(key: str, required: bool = True, default: str = "") -> str:
    """Read an env var."""
    val = os.getenv(key, "").strip()
    if not val:
        if required:
            logger.critical("Missing required env var: %s", key)
            sys.exit(1)
        return default
    return val


PORTAL_URL = _env("PORTAL_MESSAGES_URL")
TELEGRAM_TOKEN = _env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = _env("TELEGRAM_CHAT_ID")
SMTP_SERVER = _env("SMTP_SERVER", required=False, default="smtp.gmail.com")
SMTP_PORT = int(_env("SMTP_PORT", required=False, default="587"))
SMTP_USERNAME = _env("SMTP_USERNAME", required=False)
SMTP_PASSWORD = _env("SMTP_PASSWORD", required=False)
EMAIL_RECIPIENTS = [r.strip() for r in _env("EMAIL_RECIPIENTS", required=False).split(",") if r.strip()]
HEALTHCHECK_URL = _env("HEALTHCHECK_PING_URL", required=False)
POLL_INTERVAL = max(30, int(_env("POLL_INTERVAL_SECONDS", required=False, default="90")))
LOOP_DURATION = max(0, int(_env("LOOP_DURATION_SECONDS", required=False, default="0")))

# ─── CSS Selectors ────────────────────────────────────────────────────────────
# ADJUST THESE to match your portal's actual HTML structure.
SELECTOR_MESSAGE_ITEM = "article, .post, .blog-post, .message-item, .notice-card, tr.message-row, .placement-item, li.list-group-item"
SELECTOR_TITLE = ".entry-title a, h2 a, h3 a, .post-title a, .message-title, a.title"
SELECTOR_DATE = "time.entry-date, time, .date, .entry-date, .post-date, .message-date, .meta-date, span.text-muted"
SELECTOR_LINK = ".entry-title a, h2 a, h3 a, a[rel='bookmark'], a[href]"
SELECTOR_BODY = ".entry-content, .post-content, .message-body, .entry-summary, .excerpt, p"

DETAIL_BODY_SELECTORS = (
    ".entry-content",
    ".post-content",
    ".message-body",
    ".notice-body",
    ".blog-post-content",
    ".entry-summary",
    ".excerpt",
    "article",
    "main",
)
SKIP_DETAIL_EXTENSIONS = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".zip", ".rar", ".png", ".jpg", ".jpeg")

LOGIN_URL_MARKERS = ["/login", "/sso", "/cas/", "/auth", "signin", "saml", "/accounts/"]


# ─── Data ─────────────────────────────────────────────────────────────────────
@dataclass
class Message:
    uid: str
    title: str
    date: str
    link: str
    body: str
    body_html: str = ""


def _make_uid(link: str, date: str) -> str:
    raw = f"{link.strip()}|{date.strip()}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


# ─── Database ─────────────────────────────────────────────────────────────────
def _init_db(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS seen_messages (
            uid TEXT PRIMARY KEY, title TEXT, date TEXT, link TEXT, first_seen REAL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)
    """)
    conn.commit()


def _is_first_run(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT value FROM meta WHERE key = 'seeded'").fetchone() is None


def _mark_seeded(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('seeded', '1')")
    conn.commit()


def _is_seen(conn: sqlite3.Connection, uid: str) -> bool:
    return conn.execute("SELECT 1 FROM seen_messages WHERE uid = ?", (uid,)).fetchone() is not None


def _mark_seen(conn: sqlite3.Connection, msg: Message) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO seen_messages (uid, title, date, link, first_seen) VALUES (?, ?, ?, ?, ?)",
        (msg.uid, msg.title, msg.date, msg.link, time.time()),
    )
    conn.commit()


def _seen_count(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) FROM seen_messages").fetchone()
    return row[0] if row else 0


# ─── Page Extraction ─────────────────────────────────────────────────────────
def _extract_messages(page: Page) -> list[Message]:
    items = page.query_selector_all(SELECTOR_MESSAGE_ITEM)
    messages: list[Message] = []

    for item in items:
        title_el = item.query_selector(SELECTOR_TITLE)
        title = (title_el.inner_text() if title_el else "").strip()

        date_el = item.query_selector(SELECTOR_DATE)
        date = (date_el.inner_text() if date_el else "").strip()

        # Link (prefer entry-title or permalink anchor)
        link_el = item.query_selector(SELECTOR_LINK) or title_el
        raw_href = link_el.get_attribute("href") if link_el else ""

        if not title and not raw_href:
            continue

        link = urljoin(page.url, raw_href) if raw_href else page.url

        body_el = item.query_selector(SELECTOR_BODY)
        body = (body_el.inner_text() if body_el else "").strip()
        body_html = body_el.inner_html() if body_el else ""

        uid = _make_uid(link, date)
        messages.append(Message(uid=uid, title=title, date=date, link=link, body=body, body_html=body_html))

    return messages


def _detect_session_expiry(page: Page, expected_url: str = "") -> bool:
    current_url = page.url.lower().rstrip("/")
    if any(marker in current_url for marker in LOGIN_URL_MARKERS):
        return True
    if current_url in ("https://campus.placements.iitb.ac.in", "http://campus.placements.iitb.ac.in"):
        return True
    target = (expected_url or PORTAL_URL).lower()
    if "/blog" in target and "/blog" not in current_url:
        return True
    return False


def _has_login_form(page: Page) -> bool:
    """Detect an in-page login prompt even if the URL stays under /blog."""
    try:
        if page.query_selector("input[type='password'], form[action*='login'], form[action*='sso'], form#loginForm"):
            return True
        title = (page.title() or "").lower()
        return any(tok in title for tok in ("sign in", "sso login", "log in"))
    except Exception:
        return False


def _wait_for_messages_or_settle(page: Page, timeout_ms: int = 6000) -> None:
    """Wait for at least one message element to appear, or settle briefly."""
    try:
        page.wait_for_selector(SELECTOR_MESSAGE_ITEM, timeout=timeout_ms)
        page.wait_for_timeout(400)
    except PlaywrightError:
        page.wait_for_timeout(500)


def _safe_page_title(page: Page) -> str:
    try:
        return (page.title() or "").strip()
    except Exception:
        return ""


def _enrich_message_from_detail(context: BrowserContext, msg: Message) -> None:
    """
    Open the individual notice page (msg.link) to retrieve full body HTML and
    hyperlinks (e.g. 'Shortlist Link') stripped from the blog index excerpt.
    Falls back silently to the listing-page content on any error.
    """
    if not msg.link or msg.link.rstrip("/") == PORTAL_URL.rstrip("/"):
        return

    parsed_path = urlparse(msg.link).path.lower()
    if parsed_path.endswith(SKIP_DETAIL_EXTENSIONS):
        return

    detail_page = context.new_page()
    try:
        logger.info("Fetching notice detail page: %s", msg.link)
        detail_page.goto(msg.link, wait_until="domcontentloaded", timeout=30_000)
        detail_page.wait_for_timeout(1500)

        if _detect_session_expiry(detail_page, expected_url=msg.link):
            logger.warning("Detail page redirected to login (%s); keeping listing excerpt.", detail_page.url)
            return

        body_el = None
        for sel in DETAIL_BODY_SELECTORS:
            candidate = detail_page.query_selector(sel)
            if candidate and candidate.inner_text().strip():
                body_el = candidate
                break

        if not body_el:
            logger.debug("No detail body element matched on %s; keeping listing excerpt.", msg.link)
            return

        detail_text = body_el.inner_text().strip()
        detail_html = body_el.inner_html()
        if detail_text:
            msg.body = detail_text
        if detail_html:
            msg.body_html = detail_html
    except Exception:
        logger.warning("Failed to enrich detail page for '%s'; using listing excerpt.", msg.title, exc_info=True)
    finally:
        detail_page.close()


# ─── Notifications ────────────────────────────────────────────────────────────
def _send_telegram(text: str, fallback_plain: str = "") -> bool:
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        resp = requests.post(url, json=payload, timeout=15)
        if resp.ok:
            logger.info("Telegram sent OK")
            return True
        if resp.status_code == 400 and fallback_plain:
            logger.warning("Telegram HTML rejected (%s); retrying as plain text.", resp.text[:200])
            plain_payload = {
                "chat_id": TELEGRAM_CHAT_ID,
                "text": fallback_plain[:4096],
                "disable_web_page_preview": True,
            }
            retry_resp = requests.post(url, json=plain_payload, timeout=15)
            if retry_resp.ok:
                logger.info("Telegram plain-text fallback sent OK")
                return True
            logger.error("Telegram fallback HTTP %s: %s", retry_resp.status_code, retry_resp.text[:300])
            return False
        logger.error("Telegram HTTP %s: %s", resp.status_code, resp.text[:300])
        return False
    except Exception:
        logger.exception("Telegram send failed")
        return False


def _send_email(subject: str, body_html: str) -> bool:
    if not SMTP_USERNAME or not SMTP_PASSWORD or not EMAIL_RECIPIENTS:
        logger.info("Email not configured, skipping.")
        return False
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = SMTP_USERNAME
        msg["To"] = ", ".join(EMAIL_RECIPIENTS)
        msg.attach(MIMEText(body_html, "html"))

        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=20) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.sendmail(SMTP_USERNAME, EMAIL_RECIPIENTS, msg.as_string())

        logger.info("Email sent OK -> %s", EMAIL_RECIPIENTS)
        return True
    except Exception:
        logger.exception("Email send failed")
        return False


def _html_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


@dataclass
class _Segment:
    """A uniformly styled inline text run extracted from notice HTML."""
    text: str
    href: str = ""
    bold: bool = False
    italic: bool = False


class _NoticeHTMLParser(HTMLParser):
    """Convert arbitrary notice HTML into styled inline segments and deduplicated links."""

    BLOCK_END_DOUBLE = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote"}
    BLOCK_END_SINGLE = {"div", "li", "tr", "section", "article"}
    SKIP_TAGS = {"script", "style", "noscript"}

    def __init__(self, base_url: str, page_url: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.page_norm = page_url.strip().rstrip("/")
        self.segments: list[_Segment] = []
        self.links: list[tuple[str, str]] = []
        self._seen_urls: set[str] = set()
        self._bold_depth = 0
        self._italic_depth = 0
        self._skip_depth = 0
        self._current_href = ""
        self._link_text_parts: list[str] = []
        self._row_cell_count = 0

    def _append_text(self, text: str, force_plain: bool = False) -> None:
        if not text:
            return
        if force_plain:
            seg = _Segment(text=text)
        else:
            seg = _Segment(
                text=text,
                href=self._current_href,
                bold=self._bold_depth > 0,
                italic=self._italic_depth > 0,
            )
        if self.segments:
            prev = self.segments[-1]
            if (prev.href, prev.bold, prev.italic) == (seg.href, seg.bold, seg.italic):
                prev.text += seg.text
                return
        self.segments.append(seg)

    def _append_break(self, newlines: int = 1) -> None:
        if not self.segments:
            return
        if not self.segments[-1].href and self.segments[-1].text.endswith(" "):
            self.segments[-1].text = self.segments[-1].text.rstrip(" ")
            if not self.segments[-1].text:
                self.segments.pop()
        if not self.segments:
            return
        tail = "".join(s.text for s in self.segments[-3:])
        trailing = len(tail) - len(tail.rstrip("\n"))
        needed = newlines - trailing
        if needed > 0:
            self._append_text("\n" * needed, force_plain=True)

    @staticmethod
    def _resolve_href(raw_href: str, base_url: str) -> str:
        href = raw_href.strip()
        if not href or href.startswith("#"):
            return ""
        lower = href.lower()
        if lower.startswith(("javascript:", "data:", "vbscript:")):
            return ""
        resolved = urljoin(base_url, href) if base_url else href
        scheme = urlparse(resolved).scheme.lower()
        if scheme not in ("http", "https", "mailto"):
            return ""
        return resolved

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return

        if tag == "br":
            self._append_break(1)
        elif tag in ("b", "strong", "h1", "h2", "h3", "h4", "h5", "h6"):
            self._bold_depth += 1
        elif tag in ("i", "em"):
            self._italic_depth += 1
        elif tag == "li":
            self._append_break(1)
            self._append_text("\u2022 ", force_plain=True)
        elif tag == "tr":
            self._row_cell_count = 0
            self._append_break(1)
        elif tag in ("td", "th"):
            if self._row_cell_count > 0:
                self._append_text(" | ", force_plain=True)
            self._row_cell_count += 1
        elif tag == "a":
            attr_map = dict(attrs)
            raw_href = attr_map.get("href") or ""
            self._current_href = self._resolve_href(raw_href, self.base_url)
            self._link_text_parts = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return

        if tag in ("b", "strong", "h1", "h2", "h3", "h4", "h5", "h6"):
            if tag in self.BLOCK_END_DOUBLE:
                self._append_break(2)
            self._bold_depth = max(0, self._bold_depth - 1)
        elif tag in ("i", "em"):
            self._italic_depth = max(0, self._italic_depth - 1)
        elif tag == "a":
            if self._current_href:
                label = " ".join("".join(self._link_text_parts).split())
                url_norm = self._current_href.rstrip("/")
                if url_norm != self.page_norm and self._current_href not in self._seen_urls:
                    self._seen_urls.add(self._current_href)
                    self.links.append((label or self._current_href, self._current_href))
            self._current_href = ""
            self._link_text_parts = []
        elif tag in self.BLOCK_END_DOUBLE:
            self._append_break(2)
        elif tag in self.BLOCK_END_SINGLE:
            self._append_break(1)

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        cleaned = re.sub(r"[ \t\r\n]+", " ", data)
        if not cleaned:
            return
        if cleaned.startswith(" ") and (not self.segments or self.segments[-1].text.endswith("\n")):
            cleaned = cleaned.lstrip(" ")
        if not cleaned:
            return
        if self._current_href:
            self._link_text_parts.append(cleaned)
        self._append_text(cleaned)


def _parse_body_segments(msg: Message) -> tuple[list[_Segment], list[tuple[str, str]]]:
    """Parse msg.body_html into normalized segments and extracted links, or fall back to msg.body."""
    if not msg.body_html:
        return ([_Segment(text=msg.body)] if msg.body else []), []

    parser = _NoticeHTMLParser(base_url=msg.link or PORTAL_URL, page_url=msg.link)
    parser.feed(msg.body_html)
    parser.close()

    segments = [s for s in parser.segments if s.text]
    while segments and not segments[0].text.strip():
        segments.pop(0)
    if segments:
        segments[0].text = segments[0].text.lstrip()
    while segments and not segments[-1].text.strip():
        segments.pop()
    if segments:
        segments[-1].text = segments[-1].text.rstrip()

    if not segments and msg.body:
        return [_Segment(text=msg.body)], parser.links
    return segments, parser.links


def _format_segment_html(seg: _Segment, newline_tag: str = "\n") -> str:
    inner = _html_escape(seg.text)
    if newline_tag != "\n":
        inner = inner.replace("\n", newline_tag)
    if seg.href:
        inner = f'<a href="{_html_escape(seg.href)}">{inner}</a>'
    if seg.bold:
        inner = f"<b>{inner}</b>"
    if seg.italic:
        inner = f"<i>{inner}</i>"
    return inner


def _render_telegram_body(segments: list[_Segment], max_chars: int) -> str:
    if not segments:
        return ""
    suffix = "\n\n... <i>(truncated)</i>"
    parts: list[str] = []
    used = 0
    truncated = False

    for seg in segments:
        chunk = _format_segment_html(seg)
        if used + len(chunk) <= max_chars:
            parts.append(chunk)
            used += len(chunk)
            continue

        remaining = max_chars - used - len(suffix)
        if not seg.href and remaining > 20:
            wrapper_len = (7 if seg.bold else 0) + (7 if seg.italic else 0)
            budget = max(0, remaining - wrapper_len)
            slice_text = seg.text[:budget]
            while slice_text and len(_format_segment_html(_Segment(slice_text, bold=seg.bold, italic=seg.italic))) > remaining:
                slice_text = slice_text[:-max(1, len(slice_text) // 10)]
            if slice_text.strip():
                parts.append(_format_segment_html(_Segment(slice_text.rstrip(), bold=seg.bold, italic=seg.italic)))
        truncated = True
        break

    rendered = "".join(parts).rstrip()
    if truncated:
        rendered += suffix
    return rendered


def _format_links_block_tg(links: list[tuple[str, str]], max_chars: int = 1500) -> str:
    if not links:
        return ""
    lines = ["\U0001f4ce <b>Links in Notice:</b>"]
    used = len(lines[0])
    for idx, (label, url) in enumerate(links):
        if label.rstrip("/") == url.rstrip("/"):
            line = f"\u2022 {_html_escape(url)}"
        else:
            line = f"\u2022 <a href=\"{_html_escape(url)}\">{_html_escape(label)}</a>: {_html_escape(url)}"
        if used + 1 + len(line) > max_chars and idx > 0:
            lines.append(f"\u2022 <i>...and {len(links) - idx} more link(s) on portal</i>")
            break
        lines.append(line)
        used += 1 + len(line)
    return "\n".join(lines)


def _notify_new_message(msg: Message) -> bool:
    segments, links = _parse_body_segments(msg)

    header_tg = (
        f"\U0001f4e2 <b>New Placement Notice</b>\n\n"
        f"<b>{_html_escape(msg.title)}</b>\n"
        f"\U0001f4c5 {_html_escape(msg.date)}\n\n"
    )
    links_tg = _format_links_block_tg(links)
    portal_tg = f"\U0001f517 <a href=\"{_html_escape(msg.link)}\">Open on Portal</a>"
    footer_tg = f"\n\n{links_tg}\n\n{portal_tg}" if links_tg else f"\n\n{portal_tg}"

    max_body_chars = max(400, 3900 - len(header_tg) - len(footer_tg))
    body_tg = _render_telegram_body(segments, max_chars=max_body_chars)
    tg_text = f"{header_tg}{body_tg}{footer_tg}"

    links_plain = "\n".join(f"- {lbl}: {url}" for lbl, url in links)
    tg_plain = (
        f"\U0001f4e2 New Placement Notice\n\n"
        f"{msg.title}\n"
        f"\U0001f4c5 {msg.date}\n\n"
        f"{msg.body[:3000]}\n\n"
        + (f"Links in Notice:\n{links_plain}\n\n" if links_plain else "")
        + f"Open on Portal: {msg.link}"
    )

    email_subject = f"[Placement] {msg.title}"
    body_html_formatted = "".join(_format_segment_html(s, newline_tag="<br>") for s in segments)
    links_email = ""
    if links:
        items_html = "".join(
            f"<li><a href=\"{_html_escape(url)}\">{_html_escape(label)}</a></li>"
            for label, url in links
        )
        links_email = f"<p><strong>Links in Notice:</strong></p><ul>{items_html}</ul>"

    email_body = (
        f"<h3>New Placement Notice</h3>"
        f"<p><strong>{_html_escape(msg.title)}</strong></p>"
        f"<p><strong>Date:</strong> {_html_escape(msg.date)}</p>"
        f"<hr/>"
        f"<div style='white-space: pre-wrap; font-size: 14px; line-height: 1.5;'>{body_html_formatted}</div>"
        f"{links_email}"
        f"<hr/>"
        f"<p><a href=\"{_html_escape(msg.link)}\">Open on Portal</a></p>"
    )

    tg_ok = _send_telegram(tg_text, fallback_plain=tg_plain)
    email_ok = _send_email(email_subject, email_body)

    if not tg_ok:
        logger.warning("Telegram failed for: %s", msg.title)
    if not email_ok:
        logger.warning("Email failed for: %s", msg.title)

    return tg_ok or email_ok


def _notify_alert(alert_text: str) -> None:
    tg_text = f"\u26a0\ufe0f Watcher Alert\n\n{alert_text}"
    _send_telegram(tg_text)
    _send_email("[Watcher Alert]", f"<h3>Watcher Alert</h3><p>{_html_escape(alert_text)}</p>")


def _ping_healthcheck() -> None:
    if not HEALTHCHECK_URL:
        return
    try:
        requests.get(HEALTHCHECK_URL, timeout=10)
        logger.debug("Healthcheck pinged OK")
    except Exception:
        logger.exception("Healthcheck ping failed")


def _ping_healthcheck_fail() -> None:
    if not HEALTHCHECK_URL:
        return
    try:
        requests.get(f"{HEALTHCHECK_URL}/fail", timeout=10)
    except Exception:
        pass


# ─── Session Handling ─────────────────────────────────────────────────────────
def _restore_session() -> None:
    """Decode state.json from the STATE_JSON_B64 env var (GitHub secret)."""
    b64 = os.getenv("STATE_JSON_B64", "").strip()
    if b64:
        logger.info("Restoring state.json from STATE_JSON_B64 secret...")
        data = base64.b64decode(b64)
        STATE_FILE.write_bytes(data)
        logger.info("state.json restored (%d bytes).", len(data))
    elif not STATE_FILE.exists():
        logger.critical(
            "No state.json found and STATE_JSON_B64 is empty. "
            "Run login_once.py first, then add the base64-encoded state.json as a GitHub secret."
        )
        sys.exit(1)


def _load_portal_messages(page: Page) -> tuple[list[Message], int, bool]:
    """
    Navigate to PORTAL_URL, handle slow renders or silent SSO re-auth,
    and return (messages, http_status, session_expired).
    """
    auth_url = "https://campus.placements.iitb.ac.in/blog/placement/authplacement/"
    resp = page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=60_000)
    http_status = resp.status if resp else 0
    _wait_for_messages_or_settle(page, timeout_ms=6000)

    messages = _extract_messages(page) if http_status < 400 else []
    needs_reauth = (
        _detect_session_expiry(page)
        or http_status in (401, 403)
        or (http_status < 400 and not messages and _has_login_form(page))
    )

    if needs_reauth:
        logger.info(
            "Auth/redirect detected (URL=%s, HTTP=%s). Attempting silent SSO re-authentication...",
            page.url,
            http_status,
        )
        auth_resp = page.goto(auth_url, wait_until="domcontentloaded", timeout=60_000)
        http_status = auth_resp.status if auth_resp else http_status
        _wait_for_messages_or_settle(page, timeout_ms=5000)
        if not _detect_session_expiry(page) and page.url.rstrip("/") != PORTAL_URL.rstrip("/"):
            resp2 = page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=60_000)
            http_status = resp2.status if resp2 else http_status
            _wait_for_messages_or_settle(page, timeout_ms=5000)
        logger.info("After silent re-auth attempt, URL is: %s (HTTP=%s)", page.url, http_status)
        messages = _extract_messages(page) if http_status < 400 else []

    if _detect_session_expiry(page) or http_status in (401, 403) or (http_status < 400 and not messages and _has_login_form(page)):
        return [], http_status, True

    # If HTTP looks OK but 0 messages appeared, retry once (reload) before treating as empty
    if http_status < 400 and not messages:
        logger.warning("0 messages on initial load (URL=%s, HTTP=%s); retrying page load once...", page.url, http_status)
        page.wait_for_timeout(2000)
        resp_retry = page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=60_000)
        http_status = resp_retry.status if resp_retry else http_status
        _wait_for_messages_or_settle(page, timeout_ms=6000)
        if _detect_session_expiry(page) or http_status in (401, 403):
            return [], http_status, True
        messages = _extract_messages(page) if http_status < 400 else []

    return messages, http_status, False


def _run_single_cycle(
    context: BrowserContext,
    conn: sqlite3.Connection,
    health_state: dict[str, int] | None = None,
    confirm_threshold: int = 1,
) -> bool:
    """
    Run one poll-extract-notify cycle.
    Returns True if polling may continue, or False on a confirmed fatal alert
    condition so the runner stops without spamming repeated alerts.
    """
    if health_state is None:
        health_state = {"zero_streak": 0, "session_streak": 0}

    page = context.new_page()
    try:
        logger.info("Navigating to %s", PORTAL_URL)
        messages, http_status, session_expired = _load_portal_messages(page)

        if session_expired:
            health_state["session_streak"] += 1
            title = _safe_page_title(page)
            logger.error(
                "Session expired! (streak=%d/%d, HTTP=%s, URL=%s, title=%r)",
                health_state["session_streak"], confirm_threshold, http_status, page.url, title,
            )
            _ping_healthcheck_fail()
            if health_state["session_streak"] < confirm_threshold:
                return True
            _notify_alert(
                f"Session expired -- the watcher was redirected to the login page.\n"
                f"HTTP: {http_status} | URL: {page.url} | Title: {title or 'N/A'}\n"
                "Re-run login_once.py on your laptop, then update the STATE_JSON_B64 GitHub secret."
            )
            return False

        # Transient server/rate-limit errors (429, 500, 502, 503, 504, etc.)
        if http_status >= 400:
            logger.warning(
                "Transient portal HTTP %s on %s (title=%r); skipping alert and retrying next cycle.",
                http_status, page.url, _safe_page_title(page),
            )
            _ping_healthcheck_fail()
            return True

        logger.info("Extracted %d message(s).", len(messages))

        # Structure change
        prev_count = _seen_count(conn)
        if len(messages) == 0 and prev_count > 0:
            health_state["zero_streak"] += 1
            title = _safe_page_title(page)
            logger.warning(
                "0 messages found with DB=%d (streak=%d/%d, HTTP=%s, URL=%s, title=%r).",
                prev_count, health_state["zero_streak"], confirm_threshold, http_status, page.url, title,
            )
            _ping_healthcheck_fail()
            if health_state["zero_streak"] < confirm_threshold:
                return True
            _notify_alert(
                f"Page structure change: found 0 messages across {confirm_threshold} check(s), "
                f"but DB has {prev_count}.\n"
                f"HTTP: {http_status} | URL: {page.url} | Title: {title or 'N/A'}\n"
                "Check CSS selectors in watch_gha.py."
            )
            return False

        # Valid page extraction — reset failure streaks
        health_state["zero_streak"] = 0
        health_state["session_streak"] = 0

        # First run seed
        if _is_first_run(conn):
            logger.info("First run: seeding %d messages (no notifications).", len(messages))
            for msg in messages:
                _mark_seen(conn, msg)
            _mark_seeded(conn)
            _ping_healthcheck()
            return True

        # New messages
        new_messages = [m for m in messages if not _is_seen(conn, m.uid)]
        if not new_messages:
            logger.info("No new messages.")
            _ping_healthcheck()
            return True

        logger.info("Found %d NEW message(s)!", len(new_messages))
        for msg in new_messages:
            logger.info("  New: %s | %s | %s", msg.date, msg.title, msg.link)
            _enrich_message_from_detail(context, msg)
            if _notify_new_message(msg):
                _mark_seen(conn, msg)
                logger.info("  Marked seen: %s", msg.uid[:12])
            else:
                logger.error("  BOTH channels failed for '%s', will retry next run.", msg.title)

        _ping_healthcheck()
        return True

    except PlaywrightError:
        logger.exception("Playwright error")
        _ping_healthcheck_fail()
        return True
    except Exception:
        logger.exception("Unexpected error")
        _ping_healthcheck_fail()
        return True
    finally:
        page.close()


# ─── Main ─────────────────────────────────────────────────────────────────────
def main() -> None:
    _restore_session()

    conn = sqlite3.connect(str(DB_FILE))
    _init_db(conn)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(storage_state=str(STATE_FILE))
        try:
            deadline = time.monotonic() + LOOP_DURATION if LOOP_DURATION > 0 else 0.0
            confirm_threshold = 2 if LOOP_DURATION > 0 else 1
            health_state = {"zero_streak": 0, "session_streak": 0}
            cycle = 0
            while True:
                cycle += 1
                logger.info("--- Cycle %d ---", cycle)
                should_continue = _run_single_cycle(
                    context, conn, health_state=health_state, confirm_threshold=confirm_threshold
                )
                if not should_continue or LOOP_DURATION <= 0:
                    break
                remaining = deadline - time.monotonic()
                if remaining < POLL_INTERVAL:
                    logger.info("Loop budget nearly reached (%.0fs left); exiting cleanly.", max(0.0, remaining))
                    break
                logger.info("Sleeping %ds until next cycle...", POLL_INTERVAL)
                time.sleep(POLL_INTERVAL)
        finally:
            context.close()
            browser.close()
            conn.close()

    logger.info("Run complete.")


if __name__ == "__main__":
    main()
