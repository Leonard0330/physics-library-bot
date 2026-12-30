"""Inline library search: type @bot followed by a title, author, topic, DOI or ID.

Shortcuts work in English and Persian. Combine scope/type with text and filters,
e.g. "book: quantum lang:en", "saved: griffiths", "article: field:QM year:2024".
An empty query browses popular resources. The button above Telegram's result
list opens a private, interactive search guide (never sends a fake result).

BotFather: /setinline (required), /setinlinefeedback (to count shares).
"""
import html
import logging
import re
import secrets
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace

from telebot import types

import analytics
import database
import ui_labels

log = logging.getLogger(__name__)

PAGE = 20
MAX_RESULTS = 200
CACHE_TTL = 45
CACHE_MAX = 500
TELEGRAM_CACHE = 20
MAX_QUERY = 256
CONTEXT_TTL = 3600
CONTEXT_MAX = 2000

TX = {
    "open": {"fa": "📚 مشاهده و دریافت", "en": "📚 Open resource"},
    "related": {"fa": "🔎 منابع همین حوزه", "en": "🔎 More in this field"},
    "again": {"fa": "🔎 جستجوی دیگر", "en": "🔎 Search again"},
    "guide": {"fa": "🔎 راهنما و فیلترهای جستجو", "en": "🔎 Search guide & filters"},
    "refine": {"fa": "🎛 تغییر فیلترها و گزینه‌های جستجو", "en": "🎛 Refine search & options"},
    "request": {"fa": "نتیجه‌ای نیست • جستجوی آنلاین یا درخواست", "en": "No matches • Search online or request"},
    "no_saved": {"fa": "نتیجه‌ای در ذخیره‌ها نیست • گزینه‌ها", "en": "No saved matches • Search options"},
    "no_history": {"fa": "نتیجه‌ای در تاریخچه نیست • گزینه‌ها", "en": "No history matches • Search options"},
    "no_matches": {"fa": "نتیجه‌ای نیست • تغییر فیلترها", "en": "No matches • Change filters"},
    "invalid": {"fa": "⚠️ فیلتر نامعتبر • راهنما", "en": "⚠️ Invalid filter • See guide"},
    "expired": {"fa": "این پیوند جستجو منقضی شده است. دوباره جستجو کنید.", "en": "This search link has expired. Start a new search below."},
    "book": {"fa": "کتاب", "en": "Book"},
    "article": {"fa": "مقاله", "en": "Article"},
    "doi": {"fa": "شناسه DOI", "en": "DOI"},
    "edition": {"fa": "ویرایش", "en": "Edition"},
    "file": {"fa": "فایل", "en": "File"},
    "link": {"fa": "لینک", "en": "Link"},
    "details": {"fa": "اطلاعات منبع", "en": "Resource details"},
    "downloads": {"fa": "دریافت", "en": "downloads"},
}

_TYPES = {"book": "book", "books": "book", "کتاب": "book", "کتاب‌ها": "book",
          "article": "article", "articles": "article", "مقاله": "article", "مقاله‌ها": "article"}
_MODES = {"new": "new", "recent": "new", "جدید": "new",
          "popular": "popular", "top": "popular", "محبوب": "popular",
          "saved": "saved", "ذخیره": "saved", "ذخیره‌ها": "saved",
          "history": "history", "downloaded": "history", "تاریخچه": "history"}
_FILTERS = {"lang": "language", "language": "language", "زبان": "language",
            "field": "field", "topic": "field", "حوزه": "field",
            "year": "year", "سال": "year"}
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

_bot = _username = None
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="inline")
_cache = OrderedDict()              # public SearchSpec -> (expiry, rows)
_latest = OrderedDict()             # uid -> newest inline query id
_contexts = OrderedDict()           # opaque token -> (expiry, uid, raw query)
_missed = OrderedDict()             # legacy /start request links only
_lock = threading.Lock()


@dataclass(frozen=True)
class SearchSpec:
    text: str = ""
    mode: str = "popular"
    resource_type: str = ""
    language: str = ""
    field: str = ""
    year: str = ""
    error: str = ""

    @property
    def personal(self):
        return self.mode in ("saved", "history")


def init(bot, username: str):
    global _bot, _username
    _bot, _username = bot, username
    with _lock:
        _cache.clear()
        _latest.clear()
        _contexts.clear()
        _missed.clear()
    bot.callback_query_handler(func=lambda c: (c.data or "").startswith("is:fields:"))(_field_panel)
    bot.inline_handler(func=lambda q: True)(_on_query)
    bot.chosen_inline_handler(func=lambda c: True)(_on_chosen)


def _language(value):
    value = value.casefold()
    aliases = {"persian": "fa", "farsi": "fa", "english": "en", "فارسی": "fa", "انگلیسی": "en"}
    value = aliases.get(value, value)
    value = next((code for code, name in database.LANG_NATIVE.items() if name.casefold() == value), value)
    return value if value in database.VALID_ISO_639_1 else ""


def _field(value):
    value = value.casefold()
    return next((key for key, code in database.FIELD_CODES.items()
                 if value in (key.casefold(), code.casefold())), "")


def parse(query: str) -> SearchSpec:
    """Parse only recognized shortcut syntax; normal titles/DOI URLs stay intact."""
    raw = " ".join((query or "")[:MAX_QUERY].split())
    mode, rtype, language, field, year, error = "popular", "", "", "", "", ""
    # Recognized filters may precede or follow text; colon-less words stay literal.
    # A missing/invalid value is reported rather than silently broadening the search.
    pattern = r"(?<!\S)(" + "|".join(_FILTERS) + r")\s*:\s*([^\s]*)"
    def take(match):
        nonlocal language, field, year, error
        name, val = match.group(1).casefold(), match.group(2).translate(_DIGITS)
        kind = _FILTERS[name]
        if kind == "language":
            language = _language(val)
            error = error or ("lang" if not language else "")
        elif kind == "field":
            field = _field(val)
            error = error or ("field" if not field else "")
        else:
            year = val if re.fullmatch(r"[0-9]{4}", val) else ""
            error = error or ("year" if not year else "")
        return " "

    raw = " ".join(re.sub(pattern, take, raw, flags=re.IGNORECASE).split())
    # Explicit prefixes (book:, saved:) can be combined in any order at the start.
    # Common plural/category words without a colon also work, as does a bare mode.
    while raw:
        prefix = re.match(r"^([^\s:]+)\s*:\s*", raw)
        if prefix and prefix.group(1).casefold() in (_TYPES.keys() | _MODES.keys()):
            token = prefix.group(1).casefold()
            raw = raw[prefix.end():]
        else:
            word, _, rest = raw.partition(" ")
            token = word.casefold()
            if token in _TYPES and (not rest or token in ("books", "articles", "کتاب", "مقاله")):
                raw = rest
            elif token in _MODES and (not rest or token in ("saved", "downloaded", "ذخیره", "ذخیره‌ها")):
                raw = ""
            else:
                break
        if token in _TYPES:
            rtype = _TYPES[token]
        else:
            mode = _MODES[token]

    text = " ".join(raw.split())
    return SearchSpec(text, mode, rtype, language, field, year, error)


# ── Search ──────────────────────────────────────────────────────────────────
def _constraints(spec, uid):
    conditions, params = [], []
    for value, name in ((spec.resource_type, "resource_type"), (spec.language, "language"),
                        (spec.field, "physics_field")):
        if value:
            conditions.append(f"b.{name} = ?")
            params.append(value)
    if spec.year:
        conditions.append("substr(CASE WHEN b.resource_type='article' THEN "
                          "COALESCE(NULLIF(b.publication_date,''), b.year, '') "
                          "ELSE COALESCE(b.year,'') END, 1, 4) = ?")
        params.append(spec.year)
    if spec.mode == "saved":
        conditions.append("EXISTS (SELECT 1 FROM bookmarks bm WHERE bm.book_id=b.id AND bm.user_id=?)")
        params.append(uid)
    elif spec.mode == "history":
        conditions.append("EXISTS (SELECT 1 FROM download_logs dl WHERE dl.book_id=b.id AND dl.user_id=?)")
        params.append(uid)
    return conditions, params


def _sort(spec):
    if spec.mode == "new":
        return "b.created_at DESC, b.id DESC"
    if spec.mode == "saved":
        return "(SELECT bm.saved_at FROM bookmarks bm WHERE bm.book_id=b.id AND bm.user_id=?) DESC, b.id DESC"
    if spec.mode == "history":
        return "(SELECT MAX(dl.downloaded_at) FROM download_logs dl WHERE dl.book_id=b.id AND dl.user_id=?) DESC, b.id DESC"
    return "b.download_count DESC, b.created_at DESC, b.id DESC"


def _id_row(text):
    """Recognize a full display ID (also without #) or a numeric #ID."""
    key = text.translate(_DIGITS).replace(" ", "").casefold()
    if re.fullmatch(r"#[0-9]{1,18}", key):
        return True, database.get_resource(int(key[1:]))
    code = key.split("-", 1)[0]
    if key.startswith("#") or ("-" in key and _field(code)):
        if not re.fullmatch(r"#?[a-z0-9]+-[ab]?[0-9]{1,18}", key):
            return True, None
        return True, database.find_resource_by_display_id(key)
    return False, None


def _query_rows(spec, uid):
    if spec.error:
        return []
    conditions, params = _constraints(spec, uid)
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    order = _sort(spec)
    order_params = [uid] if spec.personal else []
    if not spec.text:
        if spec.mode == "popular" and not (spec.language or spec.field or spec.year):
            return database.get_top_downloads(limit=MAX_RESULTS, resource_type=spec.resource_type)
        with database.get_connection() as conn:
            return conn.execute(f"SELECT b.* FROM books b{where} ORDER BY {order} LIMIT ?",
                                params + order_params + [MAX_RESULTS]).fetchall()

    is_id, row = _id_row(spec.text)
    if is_id:
        if row is None:
            return []
        with database.get_connection() as conn:
            clause = " WHERE " + " AND ".join(conditions + ["b.id=?"])
            return conn.execute("SELECT b.* FROM books b" + clause, params + [row["id"]]).fetchall()

    # Share the main library's ranking and normalization, including metadata/DOI,
    # Persian aliases, word prefixes, misspellings and wrong-keyboard recovery.
    # Apply SQL filters *before* any ranking/limit, even for personal collections.
    info = database._prepare_query(spec.text)
    if not info:
        return []
    database._add_cross_variant(info)

    with database.get_connection() as conn:
        # Keep the existing FTS fast path for very broad ordinary prefix queries.
        # When FTS does not already provide a full result window, use the complete
        # filtered collection so metadata, transliterations and typos aren't lost.
        words = info["tokens"]
        simple = (spec.text.isascii() and not info.get("doi") and not info.get("alt")
                  and not info.get("cross") and len(words) <= 8
                  and all(re.fullmatch(r"[a-z]+", word) for word in words))
        candidates = None
        if simple:
            try:
                match = " ".join(f'"{w}"*' for w in words)
                clause = " WHERE " + " AND ".join(["books_fts MATCH ?"] + conditions)
                fast = conn.execute(
                    "SELECT b.* FROM books_fts JOIN books b ON b.id=books_fts.rowid" + clause
                    + " ORDER BY bm25(books_fts, 12.0, 8.0, 0.5, 2.0, 1.0), "
                      "b.download_count DESC, b.id DESC LIMIT ?",
                    [match] + params + [MAX_RESULTS * 2]).fetchall()
                if len(words) == 1 and len(words[0]) == 1 and fast:
                    # The normal ranker deliberately ignores single-letter
                    # prefixes. Inline typing should still give a useful preview.
                    return fast[:MAX_RESULTS]
                if len(fast) >= MAX_RESULTS or (len(spec.text) <= 2 and fast):
                    candidates = fast
            except Exception:
                log.debug("inline: FTS unavailable; using library ranking", exc_info=True)
        if candidates is None:
            candidates = conn.execute(f"SELECT b.* FROM books b{where} ORDER BY {order}",
                                      params + order_params).fetchall()

    found = database._rank_rows(candidates, info)
    if not found:  # Keyboard-layout recovery, just like the normal library search.
        retry = database._prepare_query(database._other_layout(spec.text))
        if retry:
            database._add_cross_variant(retry)
            found = database._rank_rows(candidates, retry)
    return found[:MAX_RESULTS]


def find(query: str) -> list:
    """Compatibility helper: ranked public library search."""
    return select(query, 0)[0]


def select(query: str, uid: int):
    """Return (rows, personal). Never cache a user's bookmarks or history globally."""
    spec = parse(query)
    if spec.personal or spec.error:
        return list(_query_rows(spec, uid)), spec.personal
    key = replace(spec, text=spec.text.casefold())
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            _cache.move_to_end(key)
            return hit[1], False
    rows = list(_query_rows(spec, uid))
    with _lock:
        _cache[key] = (time.monotonic() + CACHE_TTL, rows)
        _cache.move_to_end(key)
        while len(_cache) > CACHE_MAX:
            _cache.popitem(last=False)
    return rows, False


# ── Query-specific private search panel ──────────────────────────────────────
def _remember(uid, query):
    """A short, user-bound deep link captures exactly the query shown at that moment.

    Do not put typed queries in Telegram start payloads or persist them to disk.
    Old links expire gracefully rather than retrying a different user's/current query.
    """
    now = time.monotonic()
    token = secrets.token_urlsafe(12)
    with _lock:
        _contexts[token] = (now + CONTEXT_TTL, uid, query[:MAX_QUERY])
        while len(_contexts) > CONTEXT_MAX:
            _contexts.popitem(last=False)
    return "is_" + token


def _context(payload, uid):
    with _lock:
        item = _contexts.get(payload[3:])
        if item and item[0] > time.monotonic() and item[1] == uid:
            return item[2]
    return None


def last_missed(uid: int) -> str:
    with _lock:
        return _missed.get(uid, "")


def _preset(spec, **changes):
    """Build an editable inline query preserving every other active filter."""
    data = dict(mode=spec.mode, resource_type=spec.resource_type, language=spec.language,
                field=spec.field, year=spec.year, text=spec.text)
    data.update(changes)
    parts = []
    if data["mode"] != "popular":
        parts.append(data["mode"] + ":")
    if data["resource_type"]:
        parts.append(data["resource_type"] + ":")
    if data["language"]:
        parts.append("lang:" + data["language"])
    if data["field"]:
        parts.append("field:" + database.FIELD_CODES.get(data["field"], data["field"]))
    if data["year"]:
        parts.append("year:" + data["year"])
    if data["text"]:
        parts.append(data["text"])
    return " ".join(parts)[:MAX_QUERY]


def open_panel(chat_id, user, payload, retry_save, request_label):
    """Private chat companion for Telegram's single button above inline results."""
    lang = _lang(user)
    fa = lang == "fa"
    raw = _context(payload, user.id) if payload.startswith("is_") else ""
    expired = raw is None
    if expired:
        raw = ""
    spec = parse(raw)
    esc = html.escape
    title = "🔎 <b>جستجوی درون‌خطی کتابخانه</b>" if fa else "🔎 <b>Inline library search</b>"
    instructions = (
        "در هر گفتگو نام کاربری ربات و سپس عنوان، نویسنده، موضوع، DOI یا شناسه منبع را بنویسید. "
        "با انتخاب نتیجه، کارت منبع در همان گفتگو ارسال می‌شود." if fa else
        "In any chat, type the bot username followed by a title, author, topic, DOI or resource ID. "
        "Select a result to send its resource card in that chat.")
    example = f"<code>@{esc(_username)} griffiths</code>"
    # Telegram doesn't allow buttons inside unselected results; the private panel
    # is the place for non-sharing actions and one-tap editable filter presets.
    lines = [title, instructions, example]
    if expired:
        lines.append(TX["expired"][lang])
    elif raw:
        lines.append(("عبارت فعلی:" if fa else "Current query:") + f" <code>{esc(raw)}</code>")
    if spec.error:
        lines.append("فیلتر نامعتبر است؛ یکی از نمونه‌های زیر را امتحان کنید." if fa
                     else "That filter is invalid. Try one of the examples below.")
    lines.append(
        "نمونه فیلترها: <code>lang:fa</code> (زبان)، <code>field:QM</code> (حوزه)، "
        "<code>year:2024</code> (سال). می‌توانید فیلترها را با هم ترکیب کنید."
        if fa else
        "Optional filters: <code>lang:en</code> (language), <code>field:QM</code> (subject), "
        "<code>year:2024</code> (year). Combine them freely.")

    markup = types.InlineKeyboardMarkup()
    def button(label_fa, label_en, query, choose_chat=False):
        kwargs = {"switch_inline_query" if choose_chat else "switch_inline_query_current_chat": query or " "}
        return types.InlineKeyboardButton(label_fa if fa else label_en, **kwargs)
    if raw and not spec.error:
        markup.row(button("↗ جستجو در یک گفتگو", "↗ Search in a chat", raw, True),
                   button("✏️ ادامه در اینجا", "✏️ Edit here", raw))
    else:
        markup.row(button("↗ جستجو در یک گفتگو", "↗ Search in a chat", "", True),
                   button("🔎 شروع جستجو", "🔎 Start typing", ""))
    markup.row(button("همه نوع‌ها", "All types", _preset(spec, resource_type="")),
               button("📚 کتاب‌ها", "📚 Books", _preset(spec, resource_type="book")),
               button("📄 مقاله‌ها", "📄 Articles", _preset(spec, resource_type="article")))
    markup.row(button("🌐 همه زبان‌ها", "🌐 All languages", _preset(spec, language="")),
               button("فارسی", "فارسی", _preset(spec, language="fa")),
               button("English", "English", _preset(spec, language="en")))
    panel_key = _remember(user.id, raw)
    markup.row(types.InlineKeyboardButton("🌌 انتخاب حوزه" if fa else "🌌 Choose subject",
                                          callback_data=f"is:fields:{panel_key}"),
               button("همه حوزه‌ها", "All subjects", _preset(spec, field="")))
    markup.row(button(ui_labels.POPULAR['fa'], ui_labels.POPULAR['en'], _preset(spec, mode="popular")),
               button(ui_labels.RECENT['fa'], ui_labels.RECENT['en'], _preset(spec, mode="new")))
    markup.row(button("🔖 ذخیره‌های من", "🔖 My saved", _preset(spec, mode="saved")),
               button("🕘 تاریخچه من", "🕘 My history", _preset(spec, mode="history")))
    if raw:
        markup.row(button("جستجو در کل کتابخانه", "Search entire library", spec.text))
        markup.row(button("پاک کردن عبارت", "Clear search", ""))
    if spec.text and not spec.error:
        token = retry_save(spec.text)
        markup.row(types.InlineKeyboardButton("🌍 جستجوی آنلاین" if fa else "🌍 Search online",
                                              callback_data=f"online:{token}"))
        markup.row(types.InlineKeyboardButton(request_label, callback_data=f"rq:new:{token}"))
    _bot.send_message(chat_id, "\n\n".join(lines), reply_markup=markup, parse_mode="HTML",
                      disable_web_page_preview=True)


def _field_panel(callback):
    """Offer the actual configured subject list, not a hard-coded list of codes."""
    lang = _lang(callback.from_user)
    fa = lang == "fa"
    raw = _context(callback.data.split(":", 2)[2], callback.from_user.id)
    if raw is None:
        _bot.answer_callback_query(callback.id, TX["expired"][lang], show_alert=True)
        return
    _bot.answer_callback_query(callback.id)
    spec = parse(raw)
    markup = types.InlineKeyboardMarkup()
    for field, names in database.PHYSICS_FIELDS.items():
        name = names[0 if fa else 1]
        code = database.FIELD_CODES.get(field, field)
        markup.row(types.InlineKeyboardButton(
            f"{_short(name, 43)} · {code}",
            switch_inline_query_current_chat=_preset(spec, field=field)))
    markup.row(types.InlineKeyboardButton("همه حوزه‌ها" if fa else "All subjects",
                                          switch_inline_query_current_chat=_preset(spec, field="") or " "))
    text = ("حوزه دلخواه را انتخاب کنید. عبارت و سایر فیلترها حفظ می‌شوند." if fa else
            "Choose a subject. Your search terms and other filters are kept.")
    _bot.send_message(callback.message.chat.id, text, reply_markup=markup)


# ── Rendering / answering ────────────────────────────────────────────────────
def _lang(user) -> str:
    # Read only; typing in another chat must not register the person with the bot.
    lang = database.get_user_lang(user.id)
    return lang if lang in ("fa", "en") else (
        "fa" if (getattr(user, "language_code", None) or "").startswith("fa") else "en")


def _short(value, n: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= n:
        return text
    cut = text[:n - 1]
    word_cut = cut.rfind(" ")
    return (cut[:word_cut] if word_cut >= n * 0.7 else cut).rstrip() + "…"


def _rating_stats(rows):
    if not rows:
        return {}
    ids = [row["id"] for row in rows]
    try:
        with database.get_connection() as conn:
            found = conn.execute(
                "SELECT book_id, ROUND(AVG(rating),1) AS avg, COUNT(*) AS cnt FROM ratings "
                "WHERE book_id IN (" + ",".join("?" for _ in ids) + ") GROUP BY book_id", ids)
            return {r["book_id"]: (r["avg"], r["cnt"]) for r in found}
    except Exception:
        log.warning("inline: could not read ratings", exc_info=True)
        return {}


def _result(row, lang: str, ratings=None):
    article = row["resource_type"] == "article"
    code = str(row["language"] or "").lower()
    icon = "📄" if article else ("📘" if code == "fa" else "📕" if code == "en" else "📒")
    title = _short(row["title"], 180) or TX["details"][lang]
    author = _short(row["author"], 110)
    year = _short((row["publication_date"] or row["year"]) if article else row["year"], 24)
    names = database.PHYSICS_FIELDS.get(row["physics_field"])
    field = _short(names[0 if lang == "fa" else 1], 90) if names else ""
    language = database.lang_native(code) or ""
    kind = TX["article" if article else "book"][lang]
    disp = database.get_display_id(row)
    availability = TX["file" if row["file_id"] else "link" if row["url"] or (article and row["doi"]) else "details"][lang]
    score = f"⬇️ {row['download_count']} {TX['downloads'][lang]}"
    avg, count = (ratings or {}).get(row["id"], (None, 0))
    if avg is not None:
        score += f" · ⭐ {avg} ({count})"
    esc = html.escape
    lines = [f"{icon} <b>{esc(title)}</b>"]
    if author:
        lines.append(f"✍️ <i>{esc(author)}</i>")
    metadata = " · ".join(x for x in (kind, language, year) if x)
    lines.append("\n" + esc(metadata))
    if field:
        lines.append("🌌 " + esc(field))
    source = _short(row["journal"] if article else row["publisher"], 140)
    if source:
        lines.append(esc(source))
    if article and row["doi"]:
        lines.append(f"{TX['doi'][lang]}: <code>{esc(_short(row['doi'], 180))}</code>")
    elif not article and row["edition"]:
        lines.append(f"{TX['edition'][lang]}: {esc(_short(row['edition'], 40))}")
    lines.append(f"🔖 <code>{esc(disp)}</code> · {esc(availability)}")
    lines.append(score)
    if row["description"]:
        lines.append("\n" + esc(_short(row["description"], 320)))
    markup = types.InlineKeyboardMarkup()
    markup.row(types.InlineKeyboardButton(
        TX["open"][lang], url=f"https://t.me/{_username}?start=in_{row['id']}"))
    subject = database.FIELD_CODES.get(row["physics_field"])
    markup.row(types.InlineKeyboardButton(
        TX["related" if subject else "again"][lang],
        switch_inline_query_current_chat=f"field:{subject}" if subject else " "))
    # The result list emphasizes identification and availability, not download
    # counts; popularity and rating remain visible on the actual shared card.
    meta = " · ".join(x for x in (kind, language, year[:4], availability, disp) if x)
    preview = "\n".join(x for x in (_short(author or source or field, 90), meta) if x)
    return types.InlineQueryResultArticle(
        id=str(row["id"]), title=f"{icon} {title}",
        description=preview[:220],
        input_message_content=types.InputTextMessageContent(
            "\n".join(lines), parse_mode="HTML", disable_web_page_preview=True),
        reply_markup=markup)


def _current(q):
    with _lock:
        return _latest.get(q.from_user.id, q.id) == q.id


def answer(q):
    if not _current(q):
        return
    try:
        uid = q.from_user.id
        lang = _lang(q.from_user)
        raw = (q.query or "")[:MAX_QUERY]
        spec = parse(raw)
        offset_str = q.offset or ""
        offset = int(offset_str) if re.fullmatch(r"[0-9]{1,6}", offset_str) else 0
        rows, personal = select(raw, uid)
        if not _current(q):
            return  # do not send stale results after a slow fallback
        page = rows[offset:offset + PAGE]
        ratings = _rating_stats(page)
        results = [_result(row, lang, ratings) for row in page]
        if not _current(q):
            return
        if spec.error:
            label = "invalid"
        elif not raw.strip():
            label = "guide"
        elif rows:
            label = "refine"
        elif spec.mode == "saved":
            label = "no_saved"
        elif spec.mode == "history":
            label = "no_history"
        elif spec.text:
            label = "request"
            with _lock:
                _missed[uid] = spec.text
                _missed.move_to_end(uid)
                while len(_missed) > CONTEXT_MAX:
                    _missed.popitem(last=False)
        else:
            label = "no_matches"
        start = _remember(uid, raw) if raw.strip() else "inline"
        _bot.answer_inline_query(
            q.id, results, cache_time=0 if personal or not rows else TELEGRAM_CACHE,
            is_personal=True,
            next_offset=str(offset + PAGE) if offset + PAGE < len(rows) else "",
            button=types.InlineQueryResultsButton(TX[label][lang], start_parameter=start))
    except Exception:
        log.warning("inline: could not answer query", exc_info=True)


def _on_query(q):
    with _lock:
        _latest[q.from_user.id] = q.id
        _latest.move_to_end(q.from_user.id)
        while len(_latest) > 5000:
            _latest.popitem(last=False)
    _pool.submit(answer, q)


def _on_chosen(c):
    if str(c.result_id).isdigit():
        analytics.log_event("inline_shared", user_id=c.from_user.id, resource_id=int(c.result_id))
