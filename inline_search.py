"""Inline mode: "@bot griffiths" in any chat → pick a resource → it is shared as a card
with an "Open in the bot" button (deep link /start in_<id>).

Speed:
  * prefix search on the existing FTS5 index (milliseconds, matches while typing);
  * typos are corrected against the index vocabulary;
  * ranked ids are cached for CACHE_TTL seconds and shared by all users;
  * own worker threads, so slow downloads elsewhere never delay inline answers;
  * queries already replaced by newer typing are skipped.

BotFather: /setinline (required), /setinlinefeedback (to count shares).
"""
import difflib
import html
import logging
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

from telebot import types

import analytics
import database

log = logging.getLogger(__name__)

PAGE = 20              # results per screen (Telegram allows 50)
MAX_RESULTS = 60
CACHE_TTL = 60         # seconds; new uploads appear within this time
CACHE_MAX = 500
TELEGRAM_CACHE = 60

TX = {
    "open": {"fa": "📚 دریافت از کتابخانه", "en": "📚 Get it from the library"},
    "request": {"fa": "پیدا نشد؟ درخواست دهید", "en": "Not found? Request it"},
    "browse": {"fa": "📚 باز کردن کتابخانه", "en": "📚 Open the library"},
}

_bot = _username = None
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="inline")
_cache: "OrderedDict[str, tuple]" = OrderedDict()     # query -> (expires, rows)
_latest: dict = {}                                    # uid -> id of the newest inline query
_lock = threading.Lock()


def init(bot, username: str):
    global _bot, _username, _vocab
    _bot, _username = bot, username
    _cache.clear()
    _vocab = (0.0, [])
    bot.inline_handler(func=lambda q: True)(_on_query)
    bot.chosen_inline_handler(func=lambda c: True)(_on_chosen)


# ── search ─────────────────────────────────────────────────────────────────
def _fts_prefix(query: str) -> list:
    words = re.findall(r"\w+", query)[:8]
    if not words:
        return []
    match = " ".join(f'"{w}"*' for w in words)        # quoted: user text is never FTS syntax
    try:
        with database.get_connection() as conn:
            return conn.execute(
                "SELECT b.* FROM books_fts JOIN books b ON b.id = books_fts.rowid "
                "WHERE books_fts MATCH ? "
                "ORDER BY bm25(books_fts, 10.0, 6.0, 1.0, 3.0, 1.0), b.download_count DESC LIMIT ?",
                (match, MAX_RESULTS)).fetchall()
    except Exception as exc:
        log.warning("inline: FTS search failed: %s", exc)
        return []


_vocab = (0.0, [])        # (expires, every word in the search index)


def _words() -> list:
    global _vocab
    if _vocab[0] <= time.monotonic():
        try:
            with database.get_connection() as conn:
                conn.execute("CREATE VIRTUAL TABLE temp.v USING fts5vocab(main, 'books_fts', 'row')")
                words = [r[0] for r in conn.execute("SELECT term FROM temp.v")]
        except Exception as exc:
            log.warning("inline: no vocabulary: %s", exc)
            words = []
        _vocab = (time.monotonic() + CACHE_TTL, words)
    return _vocab[1]


def _correct(query: str) -> str:
    """Replace each misspelled word with the closest word in the library."""
    words = _words()
    fixed = []
    for w in re.findall(r"\w+", query)[:8]:
        near = difflib.get_close_matches(w, [v for v in words if abs(len(v) - len(w)) <= 2], 1, 0.75)
        fixed.append(near[0] if near else w)
    return " ".join(fixed)


def find(query: str) -> list:
    """Ranked rows for a query; empty query = most downloaded."""
    key = " ".join(query.split()).casefold()[:100]
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    if not key:
        rows = database.get_top_downloads(limit=MAX_RESULTS)
    elif key.startswith("#"):
        row = database.find_resource_by_display_id(key)
        rows = [row] if row else []
    else:
        rows = _fts_prefix(key)
        if not rows and len(key) >= 3:
            fixed = _correct(key)                     # typos
            if fixed != key:
                rows = _fts_prefix(fixed)
        # Persian spelling variants and DOIs need the full (slower) library search
        if not rows and len(key) >= 3 and (not key.isascii() or key.startswith("10.")):
            rows = database.search_resources(query=key, limit=MAX_RESULTS)
    rows = list(rows)
    with _lock:
        _cache[key] = (now + CACHE_TTL, rows)
        _cache.move_to_end(key)
        while len(_cache) > CACHE_MAX:
            _cache.popitem(last=False)
    return rows


# ── answering ──────────────────────────────────────────────────────────────
def _lang(user) -> str:
    # read only: someone who never started the bot must not be created as a user
    return database.get_user_lang(user.id) or (
        "fa" if (user.language_code or "").startswith("fa") else "en")


def _short(value, n: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= n else text[:n - 1] + "…"


def _result(row, lang: str):
    article = row["resource_type"] == "article"
    icon = "📄" if article else "📕"
    title = _short(row["title"], 200)
    author = _short(row["author"], 100)
    year = (row["publication_date"] if article else row["year"]) or ""
    lines = [f"{icon} <b>{html.escape(title)}</b>"]
    if author:
        lines.append(f"✍ <i>{html.escape(author)}</i>")
    if year:
        lines.append(f"📅 {html.escape(str(year))}")
    if row["description"]:
        lines.append("\n" + html.escape(_short(row["description"], 300)))
    lines.append(f"\n@{_username}")
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton(
        TX["open"][lang], url=f"https://t.me/{_username}?start=in_{row['id']}"))
    return types.InlineQueryResultArticle(
        id=str(row["id"]),
        title=f"{icon} {title}",
        description=" · ".join(x for x in (author, str(year)) if x),
        input_message_content=types.InputTextMessageContent(
            "\n".join(lines), parse_mode="HTML", disable_web_page_preview=True),
        reply_markup=markup)


def answer(q):
    with _lock:
        if _latest.get(q.from_user.id, q.id) != q.id:
            return                                    # the user has typed more since
    try:
        lang = _lang(q.from_user)
        offset = int(q.offset) if q.offset.isdigit() else 0
        rows = find(q.query)
        page = rows[offset:offset + PAGE]
        button = types.InlineQueryResultsButton(
            TX["browse" if rows else "request"][lang],
            start_parameter="inline" if rows else "request")
        _bot.answer_inline_query(
            q.id, [_result(r, lang) for r in page],
            cache_time=TELEGRAM_CACHE, is_personal=True,      # button language differs per user
            next_offset=str(offset + PAGE) if offset + PAGE < len(rows) else "",
            button=button)
    except Exception as exc:                          # e.g. "query is too old"
        log.warning("inline: could not answer %r: %s", q.query, exc)


def _on_query(q):
    with _lock:
        _latest[q.from_user.id] = q.id
        if len(_latest) > 5000:
            _latest.pop(next(iter(_latest)))
    _pool.submit(answer, q)


def _on_chosen(c):
    if str(c.result_id).isdigit():
        analytics.log_event("inline_shared", user_id=c.from_user.id, resource_id=int(c.result_id))
