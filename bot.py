import os
import logging
import html
import re
from urllib.parse import urlsplit, quote
import threading
import unicodedata
import time
import telebot
from telebot import types
import database
import admin
import analytics
import analytics_dashboard
import state
import request_form
import my_library
import ui_labels
import inline_search
import scheduled_jobs
import external_search_ui as ext_ui
from text_utils import truncate_description as _truncate_description

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

TOKEN = os.environ.get("BOT_TOKEN")
if not TOKEN:
    raise SystemExit("BOT_TOKEN environment variable is not set.")
bot = telebot.TeleBot(TOKEN)


TELEGRAM_CAPTION_LIMIT = 1024
CARD_DESC_MAX = 2500


def _fit_caption(
    fixed_part: str,
    description: str,
    limit: int = TELEGRAM_CAPTION_LIMIT,
) -> str:
    if not description:
        return fixed_part

    DESC_PREFIX = "\n📝 "
    # description is raw text: escape it only after measuring/truncating
    if len(fixed_part + DESC_PREFIX + description) <= limit:
        return fixed_part + DESC_PREFIX + _h(description)

    # How many characters can the description body occupy?
    budget = limit - len(fixed_part) - len(DESC_PREFIX)
    if budget <= 1:
        # Not even room for a single character + ellipsis — drop description
        return fixed_part

    truncated = _truncate_description(description, budget)
    return fixed_part + DESC_PREFIX + _h(truncated)


def _row_get(row, key: str, default=None):
    try:
        val = row[key]
        return val if val is not None else default
    except (IndexError, KeyError):
        return default


def _res_icon(row, rtype=None) -> str:
    """Icon of a resource: articles 📄; books by their own language — Persian 📘, English 📕, others 📒."""
    rt = rtype if rtype is not None else _row_get(row, "resource_type", "book")
    if rt == "article":
        return "📄"
    code = str(_row_get(row, "language", "") or "").strip().lower()
    if code in ("fa", "fas", "per", "persian", "farsi", "فارسی"):
        return "📘"
    if code in ("en", "eng", "english", "انگلیسی"):
        return "📕"
    return "📒"

database.init_db()
try:
    BOT_USERNAME = bot.get_me().username
except Exception:
    BOT_USERNAME = "PhysisLib_Bot"
# scheduler حذف شد — گزارش از داشبورد analytics on-demand ارسال می‌شود


user_langs: dict[int, str] = {}
waiting_search = state.PersistentSet("waiting_search")
# Users currently composing a Contact Us message (per-user, cleared on send/cancel)
waiting_contact = state.PersistentSet("waiting_contact")
CONTACT_MAX_LEN = 3500

# Advanced search filter state
search_filters = state.PersistentDict("search_filters")
# Users typing a custom ISO 639-1 code for the language filter
waiting_search_lang = state.PersistentSet("waiting_search_lang")
filter_query = state.PersistentDict("filter_query")   # uid -> query the filter panel applies to
last_search = state.PersistentDict("last_search")     # uid -> {"q": query, "f": filters used}

# Track whether user is in books or articles sub-menu layer.
# Values: "book" | "article"

# Track which top-level menu layer the user is currently in.
# Values: "browse" | "about" | "main"
user_menu_state = state.PersistentDict("user_menu_state")

# Pagination 
PAGE_SIZE = 10
SEARCH_MAX_LEN = 200

# ── Pagination context store ──────────────────────────────────────────────────
# callback_data is limited to 64 bytes, so the full list context (type, query,
# filters, header) is kept server-side and only a short token travels in the button.
_pg_store = state.PersistentDict("pg_store")   # id → full context string
_pg_reverse: dict[str, int] = {v: k for k, v in _pg_store.items()}   # context → id (re-use token on page flips)
_pg_next_id: list[int] = [max(_pg_store, default=-1) + 1]
_PG_STORE_MAX = 1000
_pg_lock = threading.RLock()
_FETCH_ALL = 100000


def _ctx_save(full_context: str) -> str:
    with _pg_lock:
        cid = _pg_reverse.get(full_context)
        if cid is not None:
            return f"p{cid}"
        if len(_pg_store) >= _PG_STORE_MAX:           # evict oldest
            oldest = next(iter(_pg_store))
            _pg_reverse.pop(_pg_store.pop(oldest), None)
        cid = _pg_next_id[0]
        _pg_next_id[0] += 1
        _pg_store[cid] = full_context
        _pg_reverse[full_context] = cid
        return f"p{cid}"


def _ctx_load(token: str) -> str | None:
    """Retrieve the full context for a token like 'p42'. Returns None if expired."""
    if token.startswith("p") and token[1:].isdigit():
        return _pg_store.get(int(token[1:]))
    return None


def _deeplink(res_id) -> str:
    """t.me deep link that makes the bot open the card of one resource."""
    return f"https://t.me/{BOT_USERNAME}?start=res_{res_id}"


def _fetch_list_rows(ctx_core: str):
    """Return (all_rows, subtitle) for a list context such as 'search|einstein'."""
    parts = ctx_core.split("|", 1)
    list_type = parts[0]
    arg = parts[1] if len(parts) > 1 else ""
    N = _FETCH_ALL
    subtitle = None

    if list_type == "searchf":
        # arg: "<query>|lang:<lf>|field:<ff>|rtype:<rf>"
        parts_f = arg.split("|")
        q_f = parts_f[0] if parts_f else ""
        lf = ff = rf = ""
        for p in parts_f[1:]:
            if p.startswith("lang:"):
                lf = p[5:]
            elif p.startswith("field:"):
                ff = p[6:]
            elif p.startswith("rtype:"):
                rf = p[6:]
        subtitle = q_f
        rows = database.search_resources(query=q_f, language=lf, physics_field=ff,
                                         resource_type=rf, limit=N, offset=0)
    elif list_type == "search":
        subtitle = arg
        rows = database.search_resources(query=arg, limit=N, offset=0)
    elif list_type == "books":
        rows = database.search_resources(resource_type="book", limit=N, offset=0)
    elif list_type == "articles":
        rows = database.search_resources(resource_type="article", limit=N, offset=0)
    elif list_type == "top_all":
        rows = database.get_top_downloads(limit=N, offset=0)
    elif list_type == "top_books":
        rows = database.get_top_downloads(limit=N, resource_type="book", offset=0)
    elif list_type == "top_articles":
        rows = database.get_top_downloads(limit=N, resource_type="article", offset=0)
    elif list_type == "recent_all":
        rows = database.search_resources(limit=N, offset=0, order_by="recent")
    elif list_type == "recent_books":
        rows = database.search_resources(resource_type="book", limit=N, offset=0, order_by="recent")
    elif list_type == "recent_articles":
        rows = database.search_resources(resource_type="article", limit=N, offset=0, order_by="recent")
    elif list_type == "field":
        field_key, rtype = (arg.split("|", 1) + [""])[:2]
        rows = database.search_resources(physics_field=field_key, resource_type=rtype or None,
                                         limit=N, offset=0)
    elif list_type == "bookmarks":
        rows = database.get_bookmarks(int(arg))
    elif list_type == "history":
        rows = database.get_download_history(int(arg), limit=1000)
    else:
        rows = []
    return list(rows), subtitle


def _format_resource_entry(res, number: int) -> str:
    """One numbered entry: linked title (opens the card), author, date, ID."""
    rtype = _row_get(res, "resource_type", "book")
    icon = _res_icon(res, rtype)
    title = _h(str(res["title"]).strip()[:90])
    edition = ""
    if rtype == "book" and _row_get(res, "edition") and str(res["edition"]).strip():
        edition = f" [{_h(str(res['edition'])[:45])}]"
    lines = [f'{number}. {icon} <b><a href="{_deeplink(res["id"])}">{title}</a></b>{edition}']

    author = _row_get(res, "author")
    if author and str(author).strip():
        lines.append(f"👤 <i>{_h(str(author).strip()[:70])}</i>")

    date = _row_get(res, "year") if rtype == "book" else _row_get(res, "publication_date")
    meta = []
    if date:
        meta.append(f"📅 {_h(str(date)[:24])}")
    meta.append(f"🆔 <code>{_h(database.get_display_id(res))}</code>")
    lines.append(" · ".join(meta))
    return "\n".join(lines)


def _format_list_text(lang: str, header: str, subtitle, page_rows, offset: int,
                      total: int, page: int, pages: int) -> str:
    out = [f"<b>{_h(header)}</b>"]
    if subtitle:
        out.append(f"🔎 «{_h(subtitle)}»")
    out.append("📊 " + TEXTS["list_summary"][lang].format(
        a=offset + 1, b=offset + len(page_rows), total=total, p=page + 1, n=pages))
    out.append("")
    out.append("\n\n".join(_format_resource_entry(r, offset + i) for i, r in enumerate(page_rows, 1)))
    return "\n".join(out)


def _pagination_keyboard(context: str, page: int, pages: int) -> types.InlineKeyboardMarkup | None:
    """⏮ ◀️ [x/y] ▶️ ⏭ — unavailable slots are inert placeholders so the row never shifts."""
    if pages <= 1:
        return None
    token = _ctx_save(context)
    B = types.InlineKeyboardButton
    noop = lambda label: B(label, callback_data="pgnoop")
    row = [
        B("⏮", callback_data=f"page:{token}:0") if page > 0 else noop("·"),
        B("◀️", callback_data=f"page:{token}:{page - 1}") if page > 0 else noop("·"),
        noop(f"{page + 1}/{pages}"),
        B("▶️", callback_data=f"page:{token}:{page + 1}") if page < pages - 1 else noop("·"),
        B("⏭", callback_data=f"page:{token}:{pages - 1}") if page < pages - 1 else noop("·"),
    ]
    mk = types.InlineKeyboardMarkup()
    mk.row(*row)
    return mk


def _edit_or_send(chat_id, text, markup, edit_message_id=None, **kwargs):
    if edit_message_id:
        try:
            bot.edit_message_text(text, chat_id=chat_id, message_id=edit_message_id,
                                  reply_markup=markup, **kwargs)
            return
        except Exception as exc:
            if "not modified" in str(exc).lower():
                return
    bot.send_message(chat_id, text, reply_markup=markup, **kwargs)


def _list_back_target(ctx_core: str):
    """The screen a list was opened from, as callback data; None for search results."""
    kind, _, arg = ctx_core.partition("|")
    if kind in ("bookmarks", "history"):
        return "navback:library"
    if kind in ("books", "top_books", "recent_books"):
        return "navback:books"
    if kind in ("articles", "top_articles", "recent_articles"):
        return "navback:articles"
    if kind in ("top_all", "recent_all"):
        return "navback:browse"
    if kind == "field":
        return "navback:fields"
    return None


def _with_back(mk, user, target):
    if not target:
        return mk
    mk = mk or types.InlineKeyboardMarkup()
    mk.row(types.InlineKeyboardButton(btn(user, "back"), callback_data=target))
    return mk


def _send_paginated_list(
    chat_id: int,
    user: types.User,
    context: str,
    page: int,
    header_key: str,
    edit_message_id: int | None = None,
):
    """Render a local resource list as text with linked titles + page navigation."""
    if "|hdr:" in context:
        ctx_core, hkey = context.rsplit("|hdr:", 1)
    else:
        ctx_core, hkey = context, header_key
    if hkey not in TEXTS:
        hkey = "resources_list_header"

    rows, subtitle = _fetch_list_rows(ctx_core)
    total = len(rows)
    if not total:
        # A list can become empty after a deletion, unsave, or concurrent edit.
        key = "bookmarks_empty" if ctx_core.startswith("bookmarks|") else "history_empty" if ctx_core.startswith("history|") else "no_books"
        _edit_or_send(chat_id, t(user, key),
                      _with_back(None, user, _list_back_target(ctx_core)), edit_message_id)
        return
    pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    page = max(0, min(page, pages - 1))
    offset = page * PAGE_SIZE
    page_rows = rows[offset:offset + PAGE_SIZE]

    lang = get_lang(user)
    header = TEXTS[hkey][lang].rstrip(":：").strip()
    text = _format_list_text(lang, header, subtitle, page_rows, offset, total, page, pages)
    mk = _pagination_keyboard(f"{ctx_core}|hdr:{hkey}", page, pages)
    if ctx_core.startswith(("search|", "searchf|")):    # actions stay under the list on every page
        mk = mk or types.InlineKeyboardMarkup()
        mk.row(_filter_button(user, subtitle))
        mk.row(types.InlineKeyboardButton(request_form.BUTTON[lang],
                                          callback_data=f"rq:new:{_retry_save(subtitle)}"))

    mk = _with_back(mk, user, _list_back_target(ctx_core))
    _edit_or_send(chat_id, text, mk, edit_message_id, parse_mode="HTML", disable_web_page_preview=True)
# End Pagination

# texts (FA / EN)
TEXTS = {
    "start": {
        "fa": (
            "<b>📚 به ربات کتابخانه فیزیک خوش آمدید!</b>\n\n"
            "<i>این ربات مجموعه‌ای منتخب از کتاب‌ها و مقالات علمی فیزیک را در شاخه‌های مختلف این علم در اختیار شما قرار می‌دهد.</i>\n\n"
            "🔍 <b>جستجو</b> — یافتن سریع کتاب یا مقاله در کتابخانه با عنوان یا کلیدواژه\n"
            "📂 <b>کتابخانه</b> — مرور منابع بر اساس فیلد، پرطرفدارها یا تازه‌افزوده‌ها\n"
            "🌍 <b>جستجوی خارجی</b> — جستجو در پایگاه‌های علمی آنلاین مثل arXiv و دریافت PDF مقاله‌ها، حتی اگر در کتابخانه نباشند\n"
            "👤 <b>کتابخانه من</b> — ذخیره‌ها، دانلودها، فیلدها و درخواست‌ها\n\n"
            "💡 برای جستجو کافی است عنوان یا نام نویسنده را بنویسید.\n\n"
            "برای راهنمای کامل: <b>درباره ← راهنما</b> 👇"
        ),
        "en": (
            "<b>📚 Welcome to the Physics Library Bot!</b>\n\n"
            "<i>This bot provides a curated collection of physics books and research articles across multiple fields of physics.</i>\n\n"
            "🔍 <b>Search</b> — Quickly find a book or article in the library by title or keywords.\n"
            "📂 <b>Browse</b> — Explore the library by field, popularity, or recently added resources.\n"
            "🌍 <b>External Search</b> — Search online scientific databases such as arXiv and get paper PDFs, even if they aren't in the library.\n"
            "👤 <b>My library</b> — Saved, downloads, followed fields and requests.\n\n"
            "💡 To search, just type a title or an author.\n\n"
            "For detailed instructions, open <b>About → Help</b> 👇"
        ),
    },
    "list_summary": {
        "fa": "{a}–{b} از {total} نتیجه · صفحه {p}/{n}",
        "en": "{a}–{b} of {total} results · page {p}/{n}"
    },
    "list_expired": {
        "fa": "⚠️ این لیست منقضی شده است. لطفاً دوباره آن را باز کنید.",
        "en": "⚠️ This list has expired. Please open it again."
    },
    "recent_header": {
        "fa": "🆕 منابع تازه‌افزوده",
        "en": "🆕 Recently added"
    },
    "no_books": {
        "fa": "📭 هنوز منبعی ثبت نشده.",
        "en": "📭 No resources found."
    },
    "not_found": {
        "fa": "🔍 نتیجه‌ای پیدا نشد.",
        "en": "🔍 No results found."
    },
    "not_found_suggest": {
        "fa": "🔍 نتیجه‌ای پیدا نشد.\nشاید منظور شما «{suggestion}» بوده است؟",
        "en": "🔍 No results found.\nDid you mean \"{suggestion}\"?"
    },
    "save_btn":      {"fa": "🔖 ذخیره", "en": "🔖 Save"},
    "saved_btn":     {"fa": "✅ ذخیره شد", "en": "✅ Saved"},
    "follow_btn":    {"fa": "🔔 دنبال کردن فیلد", "en": "🔔 Follow field"},
    "following_btn": {"fa": "✅ دنبال می‌کنید", "en": "✅ Following"},
    "search_prompt": {
        "fa": "🔍 عنوان، نام نویسنده یا کلیدواژه را بنویسید:",
        "en": "🔍 Type a title, author or keyword:",
    },
    "searching": {"fa": "🔍 در حال جستجو…", "en": "🔍 Searching…"},
    "show_results": {"fa": "🔍 نمایش نتایج", "en": "🔍 Show results"},
    "filter_results": {"fa": "⚙️ فیلتر نتایج", "en": "⚙️ Filter results"},
    "sending": {"fa": "⏳ در حال ارسال…", "en": "⏳ Sending…"},
    "already_sending": {"fa": "⏳ این فایل در حال ارسال است.", "en": "⏳ This file is already on its way."},
    "search_filter_prompt": {
        "fa": (
            "🔍 جستجوی پیشرفته\n"
            "فیلترهای موردنظر خود را انتخاب کنید و سپس کلیدواژه را بنویسید.\n\n"
            "فیلترهای فعال: {active_filters}\n\n"
            "کلیدواژه خود را بنویسید:"
        ),
        "en": (
            "🔍 Advanced Search\n"
            "Select your filters, then type your keyword.\n\n"
            "Active filters: {active_filters}\n\n"
            "Type your keyword:"
        ),
    },
    "search_filter_none": {
        "fa": "هیچ",
        "en": "None"
    },
    "search_filter_header": {
        "fa": "🔍 فیلترهای جستجو را انتخاب کنید:",
        "en": "🔍 Choose search filters:"
    },
    "download": {
        "fa": "📥 دانلود",
        "en": "📥 Download"
    },
    "downloaded": {
        "fa": "✅ دانلود ثبت شد",
        "en": "✅ Download recorded"
    },
    "book_missing": {
        "fa": "❌ منبع پیدا نشد.",
        "en": "❌ Resource not found."
    },
    "download_error": {
        "fa": "⚠️ ارسال فایل با خطا مواجه شد. لطفاً دوباره تلاش کنید.",
        "en": "⚠️ Failed to send the file. Please try again."
    },
    "error_generic": {
        "fa": "⚠️ خطایی رخ داد. لطفاً دوباره تلاش کنید.",
        "en": "⚠️ Something went wrong. Please try again."
    },
    "rate_prompt":  {"fa": "امتیاز خود را انتخاب کنید:", "en": "Choose your rating:"},
    "rate_saved":   {"fa": "✅ امتیاز ثبت شد.",         "en": "✅ Rating saved."},
    "rating_label": {"fa": "⭐ {avg} ({cnt})",           "en": "⭐ {avg} ({cnt})"},
    "rating_none":  {"fa": "⭐ هنوز امتیازی ثبت نشده",   "en": "⭐ No ratings yet"},
    "bookmark_added":   {"fa": "🔖 ذخیره شد.",               "en": "🔖 Saved."},
    "bookmark_removed": {"fa": "🗑 از ذخیره‌شده‌ها حذف شد.", "en": "🗑 Removed from Saved."},
    "bookmarks_empty":  {"fa": "📭 هیچ منبعی ذخیره نشده.",   "en": "📭 No bookmarks yet."},
    "bookmarks_header": {"fa": "🔖 منابع ذخیره‌شده:",         "en": "🔖 Saved resources:"},
    "history_empty":    {"fa": "📭 هنوز چیزی دانلود نکردید.",   "en": "📭 No download history."},
    "history_header":   {"fa": "📥 دانلودها:",        "en": "📥 Downloads:"},
    "subscribed":       {"fa": "🔔 فیلد «{field}» را دنبال می‌کنید.", "en": "🔔 Following «{field}»."},
    "unsubscribed":     {"fa": "🔕 دیگر فیلد «{field}» را دنبال نمی‌کنید.", "en": "🔕 Unfollowed «{field}»."},
    "subscribe_btn":    {"fa": "🔔 دنبال کردن فیلد", "en": "🔔 Follow field"},
    "unsubscribe_btn":  {"fa": "🔕 دنبال نکردن فیلد", "en": "🔕 Unfollow field"},
    "field_subscribe_btn":   {"fa": "🔔 دنبال کردن فیلد",  "en": "🔔 Follow field"},
    "field_unsubscribe_btn": {"fa": "🔕 دنبال نکردن فیلد", "en": "🔕 Unfollow field"},
    "field_back_btn":        {"fa": "🔙 بازگشت به فیلدها",     "en": "🔙 Back to Physics Fields"},
    "field_books_count":     {"fa": "📚 کتاب‌ها: {count}",      "en": "📚 Books: {count}"},
    "field_articles_count":  {"fa": "📄 مقالات: {count}",       "en": "📄 Articles: {count}"},
    "field_resources_header":{"fa": "📋 منابع این فیلد:",       "en": "📋 Resources in this field:"},
    "view_resource":    {"fa": "👁 مشاهده منبع", "en": "👁 View Resource"},
    "lang_changed_fa": {
        "fa": "🌐 زبان به فارسی تغییر کرد.",
        "en": "🌐 Language changed to Persian (FA)."
    },
    "lang_changed_en": {
        "fa": "🌐 Language changed to English.",
        "en": "🌐 Language changed to English."
    },
    "fields_header": {
        "fa": "<b>🌌 فیلدهای فیزیک</b>\nبرای مشاهده منابع، روی فیلد موردنظر بزنید 👇",
        "en": "<b>🌌 Physics Fields</b>\nTap a field to see its resources 👇"
    },
    "no_fields": {
        "fa": "📭 هنوز هیچ منبعی اضافه نشده.",
        "en": "📭 No resources have been added yet."
    },
    "stats_header": {
        "fa": "📊 آمار کتابخانه",
        "en": "📊 Library Statistics"
    },
    "top_books_header": {
        "fa": "⭐️ منابع پرطرفدار",
        "en": "⭐️ Popular resources"
    },
    "books_list_header": {
        "fa": "📚 لیست کتاب‌ها",
        "en": "📚 Books"
    },
    "articles_list_header": {
        "fa": "📄 لیست مقالات",
        "en": "📄 Articles"
    },
    "resources_list_header": {
        "fa": "📋 نتایج جستجو",
        "en": "📋 Search results"
    },
    "browse_header": {
        "fa": "<b>📂 کتابخانه</b>\nیک گزینه را انتخاب کنید:",
        "en": "<b>📂 Browse</b>\nChoose an option:"
    },
    "browse_books_header": {
        "fa": "<b>📚 کتاب‌ها</b>\nیک گزینه را انتخاب کنید:",
        "en": "<b>📚 Books</b>\nChoose an option:"
    },
    "browse_articles_header": {
        "fa": "<b>📄 مقالات</b>\nیک گزینه را انتخاب کنید:",
        "en": "<b>📄 Articles</b>\nChoose an option:"
    },
    "about_header": {
        "fa": "<b>ℹ️ درباره</b>\nیک گزینه را انتخاب کنید:",
        "en": "<b>ℹ️ About</b>\nChoose an option:"
    },
    "contact_prompt": {
        "fa": (
            "📩 <b>تماس با ما</b>\n\n"
            "پیام خود را بنویسید و ارسال کنید. می‌توانید منبع جاافتاده، اطلاعات نادرست، مشکل فنی، "
            "درخواست افزودن کتاب یا مقاله، پیشنهاد یا هر پرسش دیگری را برای ادمین‌ها ارسال کنید.\n\n"
            "برای انصراف، روی «❌ لغو» بزنید."
        ),
        "en": (
            "📩 <b>Contact Us</b>\n\n"
            "Type your message and send it. You can report a missing resource, incorrect information, "
            "a technical problem, request a book or article, share a suggestion, or ask the admins anything.\n\n"
            "Tap “❌ Cancel” to abort."
        )
    },
    "contact_sent": {
        "fa": "✅ پیام شما با موفقیت برای ادمین‌ها ارسال شد. سپاسگزاریم!",
        "en": "✅ Your message was sent to the admins. Thank you!"
    },
    "contact_failed": {
        "fa": "⚠️ ارسال پیام ممکن نشد. لطفاً دوباره تلاش کنید یا «❌ لغو» را بزنید.",
        "en": "⚠️ Couldn't deliver your message. Please try again or tap “❌ Cancel”."
    },
    "contact_cancelled": {
        "fa": "↩️ ارسال پیام لغو شد.",
        "en": "↩️ Message cancelled."
    },
    "contact_invalid": {
        "fa": "⚠️ لطفاً یک پیام متنی (یا عکس/فایل) ارسال کنید، یا «❌ لغو» را بزنید.",
        "en": "⚠️ Please send a text message (or photo/file), or tap “❌ Cancel”."
    },
    "contact_too_long": {
        "fa": "⚠️ پیام شما بسیار طولانی است. لطفاً آن را کوتاه‌تر کنید (حداکثر {n} کاراکتر).",
        "en": "⚠️ Your message is too long. Please shorten it (max {n} characters)."
    },
    "about_project": {
        "fa": (
            "<b>درباره پروژه</b>\n\n"
            "کتابخانه فیزیک یک ربات تلگرام است که با هدف فراهم کردن دسترسی آسان به مجموعه‌ای رو‌به‌رشد از کتاب‌ها و مقالات علمی فیزیک طراحی شده است.\n"
            "این کتابخانه طیف گسترده‌ای از شاخه‌های فیزیک، از مباحث پایه تا زمینه‌های تخصصی، را پوشش می‌دهد و تلاش می‌کند دانشجویان، پژوهشگران و علاقه‌مندان به فیزیک بتوانند منابع موردنیاز خود را به‌سادگی پیدا کنند.\n"
            "این پروژه به‌صورت مستمر در حال توسعه است و به مرور زمان کتاب‌ها و مقالات جدیدی به آن افزوده خواهند شد.\n\n"
            "<b>📬 ارتباط و پشتیبانی:</b> @Kimhmda0705\n"
            "<i>Version: 5.2.4</i>"
        ),
        "en": (
            "<b>About the Project</b>\n\n"
            "Physics Library is a Telegram bot designed to provide easy access to a growing collection of physics books and research articles.\n"
            "The library covers a wide range of topics, from foundational physics to specialized fields, and aims to help students, educators, and researchers quickly discover useful learning resources. The project is continuously expanding, with new books and articles being added over time.\n\n"
            "Thank you for using Physics Library and supporting its growth.\n"
            "<b>📬 Contact &amp; Support:</b> @Kimhmda0705\n"
            "<i>Version: 5.2.4</i>"
        ),
    },
    "help": {
        "fa": (
            "<b>📖 راهنمای استفاده از کتابخانه فیزیک</b>\n\n"

            "<b>🔍 جستجو</b>\n"
            "کتاب یا مقاله‌ای را که در کتابخانه ربات هست با عنوان، نویسنده، کلیدواژه، DOI یا سایر اطلاعات پیدا کنید. کافی است همان‌جا در گفت‌وگو بنویسید (یا /search). پس از دیدن نتایج، با «⚙️ فیلتر نتایج» آن‌ها را بر اساس <b>زبان، فیلد فیزیک و نوع منبع</b> محدود کنید. اگر نتیجه‌ای نبود، ربات موارد مشابه را پیشنهاد می‌دهد.\n\n"

            "<b>📂 کتابخانه</b>\n"
            "بدون جستجوی یک منبع خاص، کتابخانه را مرور کنید:\n"
            "• 📚 <b>کتاب‌ها</b> و 📄 <b>مقالات</b> — هرکدام با گزینه‌های «همه»، «فیلدها»، «پرطرفدار» و «تازه‌افزوده»\n"
            "• 🌌 <b>فیلدهای فیزیک</b> — مشاهده منابع بر اساس شاخه‌های مختلف فیزیک\n"
            "• ⭐️ <b>پرطرفدارها</b> — پردانلودترین منابع کتابخانه\n"
            "• 🆕 <b>تازه‌افزوده‌ها</b> — تازه‌ترین منابعی که به کتابخانه اضافه شده‌اند\n\n"

            "<b>📤 اشتراک در گفت‌وگوها</b>\n"
            "در هر چتی نام کاربری ربات و سپس عنوان را بنویسید. میان‌برها: new، saved، book:، article:\n\n"

            "<b>🌍 جستجوی خارجی</b>\n"
            "اگر منبع موردنظرتان در کتابخانه ربات نبود، از این بخش استفاده کنید. ربات در پایگاه‌های علمی آنلاین (<b>arXiv، Zenodo، HAL و NASA ADS</b>) جستجو می‌کند و در صورت وجود فایل رایگان، PDF مقاله را برایتان می‌فرستد. این جستجو جدا از جستجوی کتابخانه است.\n"
            "1️⃣ پایگاه‌ها را با دکمه‌های پایین صفحه انتخاب کنید (پیش‌فرض: «همه»)\n"
            "2️⃣ عنوان، نام نویسنده، کلیدواژه، DOI، شناسه‌ی arXiv یا لینک arXiv/DOI را بنویسید؛ نوع ورودی خودکار تشخیص داده می‌شود\n"
            "3️⃣ از میان نتایج، روی نام مقاله بزنید تا چکیده و جزئیات را ببینید\n"
            "4️⃣ با «📥 دانلود» فایل را در همین گفت‌وگو دریافت کنید\n"
            "<i>نکته‌ها: محتوای این پایگاه‌ها بیشتر انگلیسی است، پس عبارت را انگلیسی بنویسید. با «محدود به عنوان» یا «محدود به نویسنده» نتایج دقیق‌تر می‌شود. گاهی PDF مقاله در پایگاه موجود نیست یا حجمش زیاد است؛ در این حالت از لینک منبع استفاده کنید.</i>\n\n"

            "<b>👤 کتابخانه من</b>\nذخیره‌ها، دانلودها، فیلدهای دنبال‌شده و درخواست‌های شما یک‌جا هستند.\n\n<b>🔖 ذخیره‌شده‌ها</b>\n"
            "منابع موردعلاقه‌تان را ذخیره کنید و بعداً از منوی اصلی سریع به آن‌ها برگردید.\n\n"

            "<b>📥 دانلودها</b>\n"
            "فهرست منابعی که قبلاً از کتابخانه دانلود کرده‌اید.\n\n"

            "<b>🔔 دنبال کردن فیلدها</b>\n"
            "با دنبال کردن یک فیلد فیزیک، هفته‌ای یک بار خلاصه‌ای از منابع جدید آن فیلد را دریافت می‌کنید.\n\n"

            "<b>⭐ امتیازدهی</b>\n"
            "پس از دانلود هر منبع می‌توانید به آن امتیاز بدهید و به بهتر شدن کتابخانه کمک کنید.\n\n"

            "<b>ℹ️ درباره</b>\n"
            "• ❓ <b>راهنما</b> — همین صفحه\n"
            "• 📊 <b>آمار کتابخانه</b> — تعداد کتاب‌ها، مقالات و دانلودها\n"
            "• 📩 <b>تماس با ما</b> — ارسال پیام به ادمین‌ها: معرفی منبع تازه، گزارش اشتباه یا مشکل فنی، پیشنهاد و سؤال\n"
            "• 💡 <b>درباره پروژه</b> — معرفی کتابخانه و راه ارتباط با پشتیبانی\n\n"

            "<b>🌐 زبان (در بخش درباره)</b>\n"
            "زبان ربات را بین <b>فارسی</b> و <b>English</b> تغییر دهید. این کار فقط زبان منوها و پیام‌ها را عوض می‌کند و جستجو را به منابع یک زبان خاص محدود نمی‌کند.\n\n"

            "<b>💡 نکته</b>\n"
            "هر زمان که مسیر را گم کردید، به منوی اصلی برگردید یا دستور /start را بزنید."
        ),

        "en": (
            "<b>📖 How to use the Physics Library</b>\n\n"

            "<b>🔍 Search</b>\n"
            "Find a book or article that is in the bot's library by title, author, keywords, DOI, or other details. Just type it in the chat (or use /search). Under the results, tap “⚙️ Filter results” to narrow them by <b>language, physics field, and resource type</b>. If nothing matches, the bot suggests similar resources.\n\n"

            "<b>📤 Share in any chat</b>\n"
            "Type the bot's username, then a title. Shortcuts: new, saved, book:, article:\n\n"

            "<b>📂 Browse</b>\n"
            "Explore the library without searching for a specific resource:\n"
            "• 📚 <b>Books</b> and 📄 <b>Articles</b> — each with “All”, “Fields”, “Popular”, and “Recently added” options\n"
            "• 🌌 <b>Physics Fields</b> — resources organized by area of physics\n"
            "• ⭐️ <b>Popular</b> — the most downloaded resources\n"
            "• 🆕 <b>Recently added</b> — the latest additions to the library\n\n"

            "<b>🌍 External Search</b>\n"
            "Use this when a resource isn't in the bot's library. The bot searches online scientific databases (<b>arXiv, Zenodo, HAL, and NASA ADS</b>) and, when a free file is available, sends you the paper's PDF. It is separate from the library search.\n"
            "1️⃣ Pick the sources with the bottom buttons (default: “All”)\n"
            "2️⃣ Type a title, author name, keywords, DOI, arXiv ID, or an arXiv/DOI link; the input type is detected automatically\n"
            "3️⃣ Tap a result's name to see its abstract and details\n"
            "4️⃣ Tap “📥 Download” to receive the file right here in the chat\n"
            "<i>Tips: these databases are mostly in English, so type your query in English. “Title only” and “Author only” make results more precise. Sometimes a paper's PDF isn't available or is too large; in that case use the source link.</i>\n\n"

            "<b>👤 My library</b>\nSaved items, downloads, followed fields and your requests in one place.\n\n<b>🔖 Saved</b>\n"
            "Save resources you like and return to them quickly from the main menu.\n\n"

            "<b>📥 Downloads</b>\n"
            "The list of resources you have previously downloaded from the library.\n\n"

            "<b>🔔 Following Fields</b>\n"
            "Follow a physics field to get a weekly digest of the new resources in it.\n\n"

            "<b>⭐ Rating</b>\n"
            "After downloading a resource, you can rate it to help improve the library.\n\n"

            "<b>ℹ️ About</b>\n"
            "• ❓ <b>Help</b> — this page\n"
            "• 📊 <b>Library Stats</b> — number of books, articles, and downloads\n"
            "• 📩 <b>Contact Us</b> — message the admins: suggest a resource, report incorrect information or a technical problem, or ask a question\n"
            "• 💡 <b>About Project</b> — an introduction to the library and how to reach support\n\n"

            "<b>🌐 Language (under About)</b>\n"
            "Switch the bot between <b>English</b> and <b>فارسی</b>. This only changes the language of menus and messages; it does not limit your search results.\n\n"

            "<b>💡 Tip</b>\n"
            "If you get lost, go back to the main menu or send /start."
        ),
    },
}

# Fixed field descriptions (provided verbatim — do not modify)
FIELD_DESCRIPTIONS: dict[str, dict[str, str]] = {
    "classical_mechanics": {
        "fa": (
            "مطالعه حرکت و برهم‌کنش اجسام و سامانه‌های فیزیکی در چارچوب مکانیک کلاسیک، "
            "شامل قوانین نیوتن و صورت‌بندی‌های لاگرانژی و همیلتونی، همراه با مفاهیمی مانند "
            "انرژی، تکانه، حرکت دورانی و نوسان‌ها."
        ),
        "en": (
            "The study of motion and interactions of physical bodies and systems within classical "
            "mechanics, including Newtonian, Lagrangian, and Hamiltonian formulations, as well as "
            "energy, momentum, rotational motion, and oscillations."
        ),
    },
    "electromagnetism": {
        "fa": (
            "مطالعه میدان‌ها و پدیده‌های الکتریکی و مغناطیسی و برهم‌کنش آن‌ها با بارها و "
            "جریان‌ها، شامل الکترواستاتیک، مغناطیس، الکترودینامیک، القای الکترومغناطیسی و "
            "امواج الکترومغناطیسی."
        ),
        "en": (
            "The study of electric and magnetic fields and their interactions with charges and "
            "currents, including electrostatics, magnetism, electrodynamics, electromagnetic "
            "induction, and electromagnetic waves."
        ),
    },
    "general_physics": {
        "fa": (
            "مباحث بنیادی و مقدماتی فیزیک در حوزه‌های مختلف، از جمله مکانیک، گرما و "
            "ترمودینامیک، الکتریسیته و مغناطیس، امواج و اپتیک، و آشنایی مقدماتی با مفاهیم "
            "فیزیک نوین."
        ),
        "en": (
            "Fundamental and introductory topics across physics, including mechanics, thermal "
            "physics and thermodynamics, electricity and magnetism, waves and optics, together "
            "with introductory concepts from modern physics."
        ),
    },
    "quantum_mechanics": {
        "fa": (
            "مطالعه چارچوب کوانتومی برای توصیف سامانه‌های فیزیکی، شامل حالت‌ها، "
            "مشاهده‌پذیرها، اندازه‌گیری، برهم‌نهی، اسپین، تکانه زاویه‌ای، برهم‌کنش‌ها و "
            "نظریه میدان کوانتومی و کاربردهای آن در توصیف ذرات و میدان‌های بنیادی."
        ),
        "en": (
            "The study of the quantum framework for describing physical systems, including states, "
            "observables, measurement, superposition, spin, angular momentum, interactions, and "
            "quantum field theory and its application to fundamental particles and fields."
        ),
    },
    "relativity": {
        "fa": (
            "مطالعه نسبیت خاص و عام و ساختار فضا-زمان، شامل نسبیت حرکت و زمان و مکان، "
            "چهار‌بردارها، هندسه فضا-زمان، اصل هم‌ارزی، گرانش و معادلات میدان اینشتین."
        ),
        "en": (
            "The study of special and general relativity and the structure of spacetime, including "
            "relativistic motion, space and time, four-vectors, spacetime geometry, the equivalence "
            "principle, gravity, and Einstein's field equations."
        ),
    },
    "thermodynamics_statistical": {
        "fa": (
            "مطالعه قوانین و خواص ترمودینامیکی سامانه‌های ماکروسکوپی و ارتباط آن‌ها با "
            "توصیف میکروسکوپی، شامل دما، آنتروپی، انرژی آزاد، تعادل و فرآیندهای "
            "ترمودینامیکی، ensembles آماری و رفتار جمعی سامانه‌های چندذره‌ای."
        ),
        "en": (
            "The study of thermodynamic laws and macroscopic properties and their connection to "
            "microscopic descriptions, including temperature, entropy, free energy, equilibrium and "
            "thermodynamic processes, statistical ensembles, and collective behavior in many-particle "
            "systems."
        ),
    },
    "mathematical_physics": {
        "fa": (
            "مطالعه و به‌کارگیری ساختارها، روش‌ها و نظریه‌های ریاضی برای صورت‌بندی، تحلیل و "
            "حل مسائل فیزیکی، از جمله معادلات دیفرانسیل، آنالیز، جبر، هندسه، نظریه گروه‌ها و "
            "روش‌های ریاضی مرتبط با فیزیک."
        ),
        "en": (
            "The study and application of mathematical structures, methods, and theories for "
            "formulating, analyzing, and solving problems in physics, including differential "
            "equations, analysis, algebra, geometry, group theory, and related mathematical methods."
        ),
    },
    "condensed_matter": {
        "fa": (
            "مطالعه خواص و رفتار سامانه‌های ماده چگال، شامل جامدات و مایعات، مواد نرم، "
            "سامانه‌های کم‌بعد و نانومقیاس، مواد و ساختارهای پیچیده و پدیده‌هایی مانند رسانش، "
            "مغناطیس، ابررسانایی و گذارهای فازی."
        ),
        "en": (
            "The study of the properties and behavior of condensed systems, including solids and "
            "liquids, soft matter, low-dimensional and nanoscale systems, complex materials and "
            "structures, and phenomena such as conduction, magnetism, superconductivity, and "
            "phase transitions."
        ),
    },
    "optics_amo": {
        "fa": (
            "مطالعه نور و برهم‌کنش آن با ماده و همچنین خواص اتم‌ها و مولکول‌ها، شامل اپتیک "
            "کلاسیک و کوانتومی، لیزرها، طیف‌سنجی، فیزیک اتمی و مولکولی و فرآیندهای مرتبط با "
            "برهم‌کنش نور و ماده."
        ),
        "en": (
            "The study of light and its interaction with matter, together with the properties of "
            "atoms and molecules, including classical and quantum optics, lasers, spectroscopy, "
            "atomic and molecular physics, and light–matter interactions."
        ),
    },
    "nuclear_physics": {
        "fa": (
            "مطالعه ساختار، خواص، پویایی و برهم‌کنش‌های هسته‌های اتمی، شامل ساختار هسته، "
            "واپاشی‌های هسته‌ای، واکنش‌های هسته‌ای، نیروهای هسته‌ای و پدیده‌های مرتبط با هسته."
        ),
        "en": (
            "The study of the structure, properties, dynamics, and interactions of atomic nuclei, "
            "including nuclear structure, radioactive decay, nuclear reactions, nuclear forces, and "
            "related nuclear phenomena."
        ),
    },
    "particle_physics": {
        "fa": (
            "مطالعه بنیادی‌ترین اجزای شناخته‌شده ماده و میدان‌ها و برهم‌کنش‌های بنیادی، شامل "
            "مدل استاندارد، کوارک‌ها و لپتون‌ها، بوزون‌های پیمانه‌ای، سازوکار هیگز و نظریه‌ها "
            "و جستجوهای فراتر از مدل استاندارد."
        ),
        "en": (
            "The study of the fundamental constituents of matter and fundamental fields and "
            "interactions, including the Standard Model, quarks and leptons, gauge bosons, the "
            "Higgs mechanism, and theories and searches beyond the Standard Model."
        ),
    },
    "plasma_physics": {
        "fa": (
            "مطالعه پلاسما و رفتار جمعی ذرات باردار در سامانه‌های متأثر از میدان‌های الکتریکی "
            "و مغناطیسی، شامل امواج و ناپایداری‌های پلاسما، انتقال و برهم‌کنش ذرات و پدیده‌های "
            "مرتبط با پلاسماهای طبیعی و آزمایشگاهی."
        ),
        "en": (
            "The study of plasmas and the collective behavior of charged particles under electric "
            "and magnetic fields, including plasma waves and instabilities, particle transport and "
            "interactions, and phenomena in natural and laboratory plasmas."
        ),
    },
    "astrophysics": {
        "fa": (
            "مطالعه اجرام، ساختارها و پدیده‌های آسمانی و فرآیندهای فیزیکی حاکم بر آن‌ها، از "
            "منظومه‌های سیاره‌ای و ستارگان تا کهکشان‌ها و اجرام فشرده، با تکیه بر مشاهده و "
            "مدل‌سازی فیزیکی."
        ),
        "en": (
            "The study of astronomical objects, structures, and phenomena and the physical "
            "processes governing them, from planetary systems and stars to galaxies and compact "
            "objects, using observations and physical modeling."
        ),
    },
    "cosmology": {
        "fa": (
            "مطالعه جهان در بزرگ‌ترین مقیاس‌ها، شامل ساختار و تحول جهان، مبدأ و تاریخ "
            "کیهانی، انبساط جهان، تشکیل ساختارها و نقش ماده، تابش، ماده تاریک و انرژی تاریک "
            "در تحول کیهان."
        ),
        "en": (
            "The study of the universe on its largest scales, including its structure and "
            "evolution, cosmic origin and history, expansion, structure formation, and the roles "
            "of matter, radiation, dark matter, and dark energy in cosmic evolution."
        ),
    },
    "computational_nonlinear": {
        "fa": (
            "توسعه و به‌کارگیری روش‌های محاسباتی، عددی و الگوریتمی برای مدل‌سازی و حل مسائل "
            "فیزیکی، همراه با مطالعه سامانه‌های غیرخطی، پویایی پیچیده، آشوب، bifurcationها و "
            "رفتارهای جمعی و emergent."
        ),
        "en": (
            "The development and application of computational, numerical, and algorithmic methods "
            "for modeling and solving physical problems, together with the study of nonlinear "
            "systems, complex dynamics, chaos, bifurcations, and collective and emergent behavior."
        ),
    },
    "biophysics_medical": {
        "fa": (
            "کاربرد اصول و روش‌های فیزیک برای مطالعه سامانه‌ها و فرآیندهای زیستی و برای توسعه "
            "و استفاده از روش‌های فیزیکی در پزشکی، شامل زیست‌مولکول‌ها، غشاها و سامانه‌های "
            "زیستی، تصویربرداری پزشکی، پرتودرمانی و حفاظت در برابر پرتو."
        ),
        "en": (
            "The application of physical principles and methods to biological systems and processes "
            "and to medicine, including biomolecules, membranes and biological systems, medical "
            "imaging, radiation therapy, and radiation protection."
        ),
    },
    "chemical_physics": {
        "fa": (
            "مطالعه ساختار، خواص و پویایی سامانه‌های شیمیایی با استفاده از اصول فیزیک، "
            "به‌ویژه مکانیک کوانتومی، مکانیک آماری، ترمودینامیک، فیزیک مولکولی و روش‌های "
            "طیف‌سنجی."
        ),
        "en": (
            "The study of the structure, properties, and dynamics of chemical systems using "
            "physical principles, particularly quantum mechanics, statistical mechanics, "
            "thermodynamics, molecular physics, and spectroscopic methods."
        ),
    },
    "acoustics": {
        "fa": (
            "مطالعه تولید، انتشار، پراکندگی، بازتاب و دریافت امواج مکانیکی صوتی در محیط‌های "
            "مختلف، شامل ارتعاشات، آکوستیک فیزیکی، آکوستیک مهندسی و پدیده‌های صوتی در "
            "گازها، مایعات و جامدات."
        ),
        "en": (
            "The study of the generation, propagation, scattering, reflection, and detection of "
            "mechanical sound waves in different media, including vibrations, physical acoustics, "
            "engineering acoustics, and acoustic phenomena in gases, liquids, and solids."
        ),
    },
    "history_philosophy": {
        "fa": (
            "مطالعه تحول تاریخی نظریه‌ها، مفاهیم و روش‌های فیزیک و بررسی پرسش‌های فلسفی "
            "درباره ماهیت نظریه‌های فیزیکی، تبیین علمی، اندازه‌گیری، واقع‌گرایی و حدود شناخت "
            "در فیزیک."
        ),
        "en": (
            "The study of the historical development of physical theories, concepts, and methods, "
            "together with philosophical questions concerning physical theories, scientific "
            "explanation, measurement, realism, and the limits of knowledge in physics."
        ),
    },
    "other": {
        "fa": (
            "منابعی که به‌طور مشخص در یکی از فیلدهای اصلی این کتابخانه قرار نمی‌گیرند یا "
            "به‌صورت معنادار میان چند حوزه فیزیک و علوم مرتبط ارتباط برقرار می‌کنند."
        ),
        "en": (
            "Resources that do not clearly belong to one of the library's main physics fields or "
            "that meaningfully connect multiple areas of physics and related scientific disciplines."
        ),
    },
}

# Main Buttons
BTN = {
    # Main menu (4 buttons)
    "search":  {"fa": "🔍 جستجو",          "en": "🔍 Search"},
    "browse":  {"fa": "📂 کتابخانه",           "en": "📂 Browse"},
    "about":   {"fa": "ℹ️ درباره",         "en": "ℹ️ About"},
    "lang":    {"fa": "🌐 English",        "en": "🌐 فارسی"},
    "ext_search": ext_ui.BUTTON_LABEL,   # External Search (separate from local search)
    "request": request_form.MENU_LABEL,

    # Browse sub-menu inline buttons
    "b_books": ui_labels.BOOKS,
    "b_articles": ui_labels.ARTICLES,
    "b_fields": ui_labels.FIELDS,
    "b_top": ui_labels.POPULAR,
    "b_recent": ui_labels.RECENT,

    # Books/Articles sub-menu inline buttons
    "sb_all":    {"fa": "📚 همه",           "en": "📚 All"},
    "sb_fields": {"fa": "🌌 بر اساس حوزه",  "en": "🌌 By field"},
    "sb_top": ui_labels.POPULAR,
    "sb_recent": ui_labels.RECENT,

    # Resource-type submenus use their own labels so books and articles are never ambiguous.
    "bk_all":    {"fa": "📚 همهٔ کتاب‌ها",          "en": "📚 All books"},
    "bk_fields": {"fa": "🌌 کتاب‌ها بر اساس حوزه",  "en": "🌌 Books by field"},
    "bk_top":    {"fa": "⭐️ کتاب‌های پرطرفدار",    "en": "⭐️ Popular books"},
    "bk_recent": {"fa": "🆕 کتاب‌های تازه‌افزوده", "en": "🆕 Recently added books"},
    "ar_all":    {"fa": "📄 همهٔ مقاله‌ها",          "en": "📄 All articles"},
    "ar_fields": {"fa": "🌌 مقاله‌ها بر اساس حوزه",  "en": "🌌 Articles by field"},
    "ar_top":    {"fa": "⭐️ مقاله‌های پرطرفدار",    "en": "⭐️ Popular articles"},
    "ar_recent": {"fa": "🆕 مقاله‌های تازه‌افزوده", "en": "🆕 Recently added articles"},

    # About sub-menu inline buttons
    "ab_help":    {"fa": "❓ راهنما",          "en": "❓ Help"},
    "ab_stats":   {"fa": "📊 آمار کتابخانه",   "en": "📊 Library Stats"},
    "ab_top":     {"fa": "📩 تماس با ما",      "en": "📩 Contact Us"},  # key kept; now Contact Us
    "ab_about":   {"fa": "💡 درباره پروژه",    "en": "💡 About Project"},

    # Advanced search filter buttons
    "sf_lang":       {"fa": "🌐 زبان",            "en": "🌐 Language"},
    "sf_field":      {"fa": "🌌 فیلد فیزیکی",     "en": "🌌 Physics Field"},
    "sf_type":       {"fa": "🏷️ نوع منبع",         "en": "🏷️ Resource Type"},
    "sf_clear":      {"fa": "🗑 حذف فیلترها",      "en": "🗑 Clear Filters"},
    "sf_search":     {"fa": "🔍 شروع جستجو",        "en": "🔍 Start Searching"},

    # user features
    "my_bookmarks": ui_labels.SAVED,
    "my_history": ui_labels.DOWNLOADS,

    # Reply keyboard sub-menu items (Browse)
    "rb_books": ui_labels.BOOKS,
    "rb_articles": ui_labels.ARTICLES,
    "rb_fields": ui_labels.FIELDS,
    "rb_top": ui_labels.POPULAR,
    "rb_recent": ui_labels.RECENT,

    # Reply keyboard sub-menu items (About)
    "ra_help":    {"fa": "❓ راهنما",         "en": "❓ Help"},
    "ra_stats":   {"fa": "📊 آمار کتابخانه",  "en": "📊 Library Stats"},
    "ra_top":     {"fa": "📩 تماس با ما",     "en": "📩 Contact Us"},  # key kept; now Contact Us
    "ra_about":   {"fa": "💡 درباره پروژه",   "en": "💡 About Project"},

    # Back button
    "back": {"fa": "🔙 بازگشت", "en": "🔙 Back"},

    # kept for backward-compat (used in old inline keyboards that may still exist)
    "books":   {"fa": "📚 همه کتاب‌ها",    "en": "📚 All Books"},
    "fields":  {"fa": "🌌 فیلدهای فیزیک", "en": "🌌 Physics Fields"},
    "stats":   {"fa": "📊 آمار",           "en": "📊 Stats"},
    "top":     {"fa": "⭐️ پرطرفدارها",    "en": "⭐️ Popular books"},
    "help":    {"fa": "❓ راهنما",         "en": "❓ Help"},
}

# Reply keyboards already on users' phones still send earlier labels.
_OLD_LABEL_ALIASES = {
    "📰 مقاله‌ها": "📄 مقاله‌ها",
    "📰 Articles": "📄 Articles",
    "🧭 حوزه‌های فیزیک": "🌌 حوزه‌های فیزیک",
    "🧭 Physics fields": "🌌 Physics fields",
    "🔥 محبوب‌ترین‌ها": "⭐️ پرطرفدارها",
    "🔥 Most popular": "⭐️ Popular",
    "✨ تازه‌افزوده‌ها": "🆕 تازه‌افزوده‌ها",
    "✨ Recently added": "🆕 Recently added",
    "🧭 بر اساس حوزه": "🌌 بر اساس حوزه",
    "🧭 By field": "🌌 By field",
    "🧭 کتاب‌ها بر اساس حوزه": "🌌 کتاب‌ها بر اساس حوزه",
    "🧭 Books by field": "🌌 Books by field",
    "🔥 محبوب‌ترین کتاب‌ها": "⭐️ کتاب‌های پرطرفدار",
    "🔥 Most popular books": "⭐️ Popular books",
    "✨ تازه‌افزوده‌ترین کتاب‌ها": "🆕 کتاب‌های تازه‌افزوده",
    "✨ Recently added books": "🆕 Recently added books",
    "📰 همهٔ مقاله‌ها": "📄 همهٔ مقاله‌ها",
    "📰 All articles": "📄 All articles",
    "🧭 مقاله‌ها بر اساس حوزه": "🌌 مقاله‌ها بر اساس حوزه",
    "🧭 Articles by field": "🌌 Articles by field",
    "🔥 محبوب‌ترین مقاله‌ها": "⭐️ مقاله‌های پرطرفدار",
    "🔥 Most popular articles": "⭐️ Popular articles",
    "✨ تازه‌افزوده‌ترین مقاله‌ها": "🆕 مقاله‌های تازه‌افزوده",
    "✨ Recently added articles": "🆕 Recently added articles",
    "🔖 Bookmarks": "🔖 Saved",
    "📥 تاریخچه دانلودها": "📥 دانلودها",
    "📥 History": "📥 Downloads",
    "🏆 پرطرفدارها": "⭐️ پرطرفدارها",
    "🏆 Top Books": "⭐️ Popular books",
    "⭐️ محبوب‌ترین‌ها": "⭐️ پرطرفدارها",
    "⭐️ Most popular": "⭐️ Popular",
    "⭐️ محبوب‌ترین کتاب‌ها": "⭐️ کتاب‌های پرطرفدار",
    "⭐️ Most popular books": "⭐️ Popular books",
    "🆕 تازه‌افزوده‌ترین کتاب‌ها": "🆕 کتاب‌های تازه‌افزوده",
    "⭐️ محبوب‌ترین مقاله‌ها": "⭐️ مقاله‌های پرطرفدار",
    "⭐️ Most popular articles": "⭐️ Popular articles",
    "🆕 تازه‌افزوده‌ترین مقاله‌ها": "🆕 مقاله‌های تازه‌افزوده",
    "⭐️ Top Books": "⭐️ Popular books",
}

# helpers
def get_lang(user: types.User) -> str:
    uid = user.id
    if uid in user_langs:
        return user_langs[uid]


    lang = database.get_user_lang(uid)
    if not lang:
        lang = "fa" if (user.language_code or "").startswith("fa") else "en"
        database.set_user_lang(uid, lang)

    user_langs[uid] = lang
    return lang


def t(user: types.User, key: str) -> str:
    return TEXTS[key][get_lang(user)]


def btn(user: types.User, key: str) -> str:
    return BTN[key][get_lang(user)]


def main_keyboard(user: types.User) -> types.ReplyKeyboardMarkup:
    lang = get_lang(user)
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    kb.row(types.KeyboardButton(btn(user, "search")))
    kb.row(types.KeyboardButton(btn(user, "browse")), types.KeyboardButton(btn(user, "ext_search")))
    kb.row(types.KeyboardButton(my_library.LABEL[lang]), types.KeyboardButton(btn(user, "request")))
    kb.row(types.KeyboardButton(btn(user, "about")))
    if admin.is_admin(user.id):
        kb.add(types.KeyboardButton(admin.tr("open_panel_btn", lang)))
    return kb


def cancel_keyboard(user: types.User) -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    lang = get_lang(user)
    kb.add(types.KeyboardButton("❌ لغو" if lang == "fa" else "❌ Cancel"))
    return kb


# Map every possible label (FA + EN) for the four sub-menu actions to an action key.
# Built lazily after BTN is populated (it's a module-level dict so we read it here).
def _build_submenu_action_map() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for action, btn_key in (
        ("all",    "sb_all"),
        ("fields", "sb_fields"),
        ("top",    "sb_top"),
        ("recent", "sb_recent"),
    ):
        for lang in ("fa", "en"):
            mapping[BTN[btn_key][lang]] = action
    return mapping

_SUBMENU_ACTION_BY_LABEL: dict[str, str] = _build_submenu_action_map()


def _OLD_SUBMENU_LABELS() -> set:
    keys = ("rb_books", "rb_articles", "rb_fields", "rb_top", "rb_recent",
            "ra_help", "ra_stats", "ra_top", "ra_about")
    return {BTN[k][lang] for k in keys for lang in ("fa", "en")} | set(_SUBMENU_ACTION_BY_LABEL)


def browse_keyboard(user: types.User) -> types.InlineKeyboardMarkup:
    lang = get_lang(user)
    mk = types.InlineKeyboardMarkup()
    mk.row(
        types.InlineKeyboardButton(BTN["b_books"][lang],    callback_data="browse:books"),
        types.InlineKeyboardButton(BTN["b_articles"][lang], callback_data="browse:articles"),
    )
    mk.row(
        types.InlineKeyboardButton(BTN["b_fields"][lang],   callback_data="browse:fields"),
    )
    mk.row(
        types.InlineKeyboardButton(BTN["b_top"][lang],      callback_data="browse:top"),
        types.InlineKeyboardButton(BTN["b_recent"][lang],   callback_data="browse:recent"),
    )
    return mk


def books_submenu_keyboard(user: types.User) -> types.InlineKeyboardMarkup:
    lang = get_lang(user)
    mk = types.InlineKeyboardMarkup()
    mk.row(
        types.InlineKeyboardButton(BTN["bk_all"][lang],    callback_data="booksub:all"),
        types.InlineKeyboardButton(BTN["bk_fields"][lang], callback_data="booksub:fields"),
    )
    mk.row(
        types.InlineKeyboardButton(BTN["bk_top"][lang],    callback_data="booksub:top"),
        types.InlineKeyboardButton(BTN["bk_recent"][lang], callback_data="booksub:recent"),
    )
    mk.row(types.InlineKeyboardButton(btn(user, "back"), callback_data="browse:home"))
    return mk


def articles_submenu_keyboard(user: types.User) -> types.InlineKeyboardMarkup:
    lang = get_lang(user)
    mk = types.InlineKeyboardMarkup()
    mk.row(
        types.InlineKeyboardButton(BTN["ar_all"][lang],    callback_data="artsub:all"),
        types.InlineKeyboardButton(BTN["ar_fields"][lang], callback_data="artsub:fields"),
    )
    mk.row(
        types.InlineKeyboardButton(BTN["ar_top"][lang],    callback_data="artsub:top"),
        types.InlineKeyboardButton(BTN["ar_recent"][lang], callback_data="artsub:recent"),
    )
    mk.row(types.InlineKeyboardButton(btn(user, "back"), callback_data="browse:home"))
    return mk


def about_keyboard(user: types.User) -> types.InlineKeyboardMarkup:
    lang = get_lang(user)
    mk = types.InlineKeyboardMarkup()
    mk.row(
        types.InlineKeyboardButton(BTN["ab_help"][lang],  callback_data="about:help"),
        types.InlineKeyboardButton(BTN["ab_stats"][lang], callback_data="about:stats"),
    )
    mk.row(
        types.InlineKeyboardButton(BTN["ab_top"][lang],   callback_data="about:top"),
        types.InlineKeyboardButton(BTN["ab_about"][lang], callback_data="about:project"),
    )
    mk.row(types.InlineKeyboardButton(BTN["lang"][lang], callback_data="about:lang"))
    return mk


def search_filter_keyboard(user: types.User) -> types.InlineKeyboardMarkup:

    lang = get_lang(user)
    uid = user.id
    f = search_filters.get(uid, {})

    lang_val  = f.get("language", "")
    field_val = f.get("physics_field", "")
    rtype_val = f.get("resource_type", "")

    # checkmarker
    lang_label  = f"🌐 {lang_val.upper()} ✓" if lang_val  else BTN["sf_lang"][lang]
    field_label = f"🌌 {database.PHYSICS_FIELDS.get(field_val, ('?','?'))[0 if lang=='fa' else 1][:15]} ✓" if field_val else BTN["sf_field"][lang]
    _rtype_names = {"book": {"fa": "کتاب", "en": "Book"}, "article": {"fa": "مقاله", "en": "Article"}}
    rtype_label = f"🏷️ {_rtype_names.get(rtype_val, {}).get(lang, rtype_val)} ✓" if rtype_val else BTN["sf_type"][lang]

    mk = types.InlineKeyboardMarkup()
    mk.row(
        types.InlineKeyboardButton(lang_label,  callback_data="sf:lang"),
        types.InlineKeyboardButton(field_label, callback_data="sf:field"),
    )
    mk.row(
        types.InlineKeyboardButton(rtype_label, callback_data="sf:type"),
        types.InlineKeyboardButton(BTN["sf_clear"][lang], callback_data="sf:clear"),
    )
    mk.row(
        types.InlineKeyboardButton(t(user, "show_results") if uid in filter_query else BTN["sf_search"][lang],
                                   callback_data="sf:go"),
    )
    return mk

def _send_about(chat_id: int, user: types.User):
    bot.send_message(chat_id, t(user, "about_header"), reply_markup=about_keyboard(user), parse_mode="HTML")


# ── Browse / About / My library options shown in the bottom keyboard ─────────
_TYPE_ITEMS = ("all", "fields", "top", "recent")
_TYPE_LABELS = {
    "book:all":    BTN["bk_all"],
    "book:fields": BTN["bk_fields"],
    "book:top":    BTN["bk_top"],
    "book:recent": BTN["bk_recent"],
    "article:all":    BTN["ar_all"],
    "article:fields": BTN["ar_fields"],
    "article:top":    BTN["ar_top"],
    "article:recent": BTN["ar_recent"],
}

_BROWSE_BACK = {"fa": "🔙 بازگشت به کتابخانه", "en": "🔙 Back to Browse"}


def _menu_actions() -> dict[str, str]:
    """Label (both languages) -> action for every bottom sub-menu button."""
    tables = {f"browse:{k}": BTN["rb_" + k] for k in ("books", "articles", "fields", "top", "recent")}
    tables.update({"about:help": BTN["ra_help"], "about:stats": BTN["ra_stats"],
                   "about:contact": BTN["ra_top"], "about:project": BTN["ra_about"],
                   "browse:home": _BROWSE_BACK})
    tables.update({f"type:{k}": v for k, v in _TYPE_LABELS.items()})
    tables.update({f"lib:{k}": my_library.TX[k]
                   for k in ("saved", "external", "history", "follow", "requests")})
    return {label: action for action, labels in tables.items() for label in labels.values()}


def _reply_menu(user: types.User, rows: list, back: dict | None = None) -> types.ReplyKeyboardMarkup:
    lang = get_lang(user)
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    for row in rows:
        kb.row(*[types.KeyboardButton(labels[lang]) for labels in row])
    kb.row(types.KeyboardButton((back or BTN["back"])[lang]))
    return kb


def _show_browse_menu(chat_id: int, user: types.User):
    kb = _reply_menu(user, [[BTN["rb_books"], BTN["rb_articles"]], [BTN["rb_fields"]],
                            [BTN["rb_top"], BTN["rb_recent"]]])
    bot.send_message(chat_id, t(user, "browse_header"), reply_markup=kb, parse_mode="HTML")


def _show_about_menu(chat_id: int, user: types.User):
    kb = _reply_menu(user, [[BTN["ra_help"], BTN["ra_stats"]], [BTN["ra_top"], BTN["ra_about"]],
                            [BTN["lang"]]])
    bot.send_message(chat_id, t(user, "about_header"), reply_markup=kb, parse_mode="HTML")


def _show_library_menu(chat_id: int, user: types.User):
    tx = my_library.TX
    kb = _reply_menu(user, [[tx["saved"], tx["history"]], [tx["external"]],
                            [tx["follow"]], [tx["requests"]]])
    bot.send_message(chat_id, my_library.LABEL[get_lang(user)], reply_markup=kb)


def _run_menu_action(message: types.Message, action: str):
    user, chat_id = message.from_user, message.chat.id
    lang = get_lang(user)
    group, item = action.split(":", 1)
    _leave_all_inputs(user.id)
    if group == "browse":
        if item == "home":
            _show_browse_menu(chat_id, user)
        elif item in ("books", "articles"):
            rtype = item[:-1]
            labels = [_TYPE_LABELS[f"{rtype}:{k}"] for k in _TYPE_ITEMS]
            bot.send_message(chat_id, t(user, f"browse_{item}_header"),
                             reply_markup=_reply_menu(user, [labels[:2], labels[2:]], back=_BROWSE_BACK), parse_mode="HTML")
        elif item == "fields":
            handle_fields(message, from_browse=True)
        elif item == "top":
            send_resource_list(chat_id, user, database.get_top_downloads(limit=1, offset=0),
                               header_key="top_books_header", pg_context="top_all|")
        else:
            send_resource_list(chat_id, user, database.search_resources(limit=1, offset=0, order_by="recent"),
                               header_key="recent_header", pg_context="recent_all|")
    elif group == "type":
        rtype, kind = item.split(":")
        header = f"{rtype}s_list_header"
        if kind == "fields":
            handle_fields(message, resource_type=rtype)
            return
        if kind == "all":
            probe, context = database.search_resources(resource_type=rtype, limit=1, offset=0), f"{rtype}s|"
        elif kind == "top":
            probe, context = database.get_top_downloads(limit=1, resource_type=rtype, offset=0), f"top_{rtype}s|"
        else:
            probe = database.search_resources(resource_type=rtype, limit=1, offset=0, order_by="recent")
            context = f"recent_{rtype}s|"
        send_resource_list(chat_id, user, probe, header_key=header, pg_context=context)
    elif group == "about":
        if item == "contact":
            _start_contact(chat_id, user)
        else:
            text = (_stats_text(user) if item == "stats"
                    else t(user, "about_project" if item == "project" else "help"))
            bot.send_message(chat_id, text, parse_mode="HTML")
    elif item in ("saved", "history"):
        _show_library_list(chat_id, user, "bookmarks" if item == "saved" else "history")
    else:
        if item == "external":
            text, mk = ext_ui._saved_list(user, lang, 0)
        elif item == "follow":
            text, mk = my_library._follow(user, lang)
        else:
            text, mk = request_form.my_view(user.id, lang)
        bot.send_message(chat_id, text, reply_markup=mk, parse_mode="HTML")


def _retire_old_keyboard(chat_id: int, user: types.User):
    """A bottom sub-menu left over from an older version: put the main menu back."""
    _leave_all_inputs(user.id)
    bot.send_message(chat_id, "منو به‌روز شد 👇" if get_lang(user) == "fa" else "The menu was updated 👇",
                     reply_markup=main_keyboard(user))


def _start_contact(chat_id: int, user: types.User):
    """Enter the Contact Us composing state for this user only."""
    uid = user.id
    waiting_search.discard(uid)
    user_menu_state[uid] = "about"
    waiting_contact.add(uid)
    bot.send_message(chat_id, t(user, "contact_prompt"),
                     reply_markup=cancel_keyboard(user), parse_mode="HTML")


def _contact_known_labels() -> set:
    labels = {BTN[k][l] for k in BTN for l in ("fa", "en")}
    labels.update({"🌐 English", "🌐 فارسی", *my_library.LABEL.values()})
    labels.update(request_form.ADMIN_LABEL.values())
    labels.update({admin.tr("open_panel_btn", "fa"), admin.tr("open_panel_btn", "en")})
    for key, values in admin.T.items():
        if key.startswith("btn_") and isinstance(values, dict):
            labels.update(value for value in (values.get("fa"), values.get("en")) if isinstance(value, str))
    return labels


# External Search (Telegram UI layer; core lives in the independent external_search package)
ext_ui.init(bot, get_lang, main_keyboard, cancel_keyboard,
            is_menu_label=lambda s: s in _contact_known_labels(),
            library=database,   # saved external results (My library)
            store=state,   # external-search buttons and input survive restarts
            link=lambda payload: f"https://t.me/{BOT_USERNAME}?start={payload}",
            request_button=request_form.BUTTON,
            request_external=request_form.start_external_article,
            # ext_* analytics events (own names; local search_*/file_* stats stay untouched)
            on_event=lambda ev, uid, extra=None: analytics.log_event(ev, user_id=uid, extra=extra))


def _leave_other_inputs(uid: int):
    waiting_search.discard(uid)
    waiting_search_lang.discard(uid)
    waiting_contact.discard(uid)
    ext_ui.clear(uid)


def _leave_for_request(uid: int):
    _leave_other_inputs(uid)
    admin.admin_sessions.pop(uid, None)
    user_menu_state.pop(uid, None)
    search_filters.pop(uid, None)
    filter_query.pop(uid, None)


request_form.init(bot, get_lang, main_keyboard, on_start=_leave_for_request)


inline_search.init(bot, BOT_USERNAME)
scheduled_jobs.init(bot, BOT_USERNAME)


def _forward_contact_to_admins(message: types.Message) -> int:
    """Send the user's message to every admin independently. Returns #successes."""
    user = message.from_user
    uname = f"@{user.username}" if user.username else "—"
    sent = 0
    try:
        admins = database.list_admins()
    except Exception as exc:
        logging.error("contact: could not load admin list: %s", exc)
        return 0
    for a in admins:
        admin_id = a["user_id"]
        a_lang = admin.get_lang(admin_id)
        if a_lang == "fa":
            header = (f"📩 پیام جدید از کاربر\n👤 نام: {user.first_name or '—'}\n"
                      f"🔗 نام کاربری: {uname}\n🆔 شناسه: {user.id}")
        else:
            header = (f"📩 New message from a user\n👤 Name: {user.first_name or '—'}\n"
                      f"🔗 Username: {uname}\n🆔 ID: {user.id}")
        try:
            if message.content_type == "text":
                bot.send_message(admin_id, f"{header}\n\n{message.text.strip()}")
            else:
                bot.send_message(admin_id, header)
                bot.copy_message(admin_id, message.chat.id, message.message_id)
            sent += 1
        except Exception as exc:
            logging.warning("contact: failed to deliver message from %s to admin %s: %s",
                            user.id, admin_id, exc)
    return sent


def _finish_contact(message: types.Message):
    """Deliver the message, then confirm / report failure to the user."""
    user = message.from_user
    uid = user.id
    try:
        sent = _forward_contact_to_admins(message)
    except Exception as exc:
        logging.exception("contact: unexpected error for user %s: %s", uid, exc)
        sent = 0
    if sent:
        waiting_contact.discard(uid)
        user_menu_state[uid] = "about"
        bot.send_message(message.chat.id, t(user, "contact_sent"),
                         reply_markup=main_keyboard(user))
        _send_about(message.chat.id, user)
    else:
        # Keep the state so the user can retry or press Cancel.
        bot.send_message(message.chat.id, t(user, "contact_failed"),
                         reply_markup=cancel_keyboard(user))


def _enter_admin_panel_state(uid: int):
    """Admin panel replaces the user menus: drop stale Browse/About/Search/Contact
    state and mark the user as 'admin' so the shared 🔙 Back label is routed to
    the admin panel handler instead of the user home."""
    request_form.clear(uid)
    waiting_search.discard(uid)
    waiting_search_lang.discard(uid)
    waiting_contact.discard(uid)
    ext_ui.clear(uid)
    user_menu_state[uid] = "admin"


def send_home(chat_id: int, user: types.User):
    uid = user.id
    waiting_contact.discard(uid)
    waiting_search.discard(uid)
    waiting_search_lang.discard(uid)
    ext_ui.clear(uid)
    request_form.clear(uid)
    admin.admin_sessions.pop(uid, None)
    filter_query.pop(uid, None)
    search_filters.pop(uid, None)
    user_menu_state.pop(uid, None)
    bot.send_message(
        chat_id,
        t(user, "start"),
        reply_markup=main_keyboard(user),
        parse_mode="HTML"
    )


# /start
@bot.message_handler(commands=["requests"])
def requests_command(message: types.Message):
    request_form.show_open(message.chat.id, message.from_user)


@bot.message_handler(commands=["start"])
def start(message: types.Message):
    user = message.from_user
    is_new = database.upsert_user(
        user_id=user.id,
        username=user.username or "",
        first_name=user.first_name or ""
    )
    # فقط اولین /start به عنوان ثبت‌نام ثبت می‌شود؛
    # /start های بعدی (بازگشت به خانه) با is_new=False لاگ می‌شوند
    analytics.log_user_started(user.id, is_new=is_new)

    # Deep link from a list title: /start res_<id> → show that resource's card
    parts = (message.text or "").split(maxsplit=1)
    payload = parts[1].strip() if len(parts) > 1 else ""
    if payload and not is_new:
        # A tapped name arrives as a "/start …" message: remove it to keep the chat clean
        try:
            bot.delete_message(message.chat.id, message.message_id)
        except Exception as exc:
            logging.debug("could not delete deep-link message: %s", exc)
    if payload == "inline" or payload.startswith("is_"):  # inline search guide / contextual options
        send_home(message.chat.id, user)
        inline_search.open_panel(message.chat.id, user, payload, _retry_save,
                                 request_form.BUTTON[get_lang(user)])
        return
    if payload == "request":                           # legacy inline-search links
        send_home(message.chat.id, user)
        words = inline_search.last_missed(user.id)
        if not words:
            request_form.start(message.chat.id, user)
            return
        fa = get_lang(user) == "fa"
        token = _retry_save(words)
        mk = types.InlineKeyboardMarkup()
        mk.row(types.InlineKeyboardButton("🌍 جستجوی آنلاین" if fa else "🌍 Search online",
                                          callback_data=f"online:{token}"))
        mk.row(types.InlineKeyboardButton(request_form.BUTTON["fa" if fa else "en"],
                                          callback_data=f"rq:new:{token}"))
        bot.send_message(message.chat.id, f"🔍 «{words}»" if fa else f"🔍 “{words}”", reply_markup=mk)
        return
    if payload.startswith("in_") and payload[3:].isdigit():   # opened from a shared card
        analytics.log_event("inline_opened", user_id=user.id, resource_id=int(payload[3:]),
                            extra={"is_new": is_new})
        payload = "res_" + payload[3:]
    if payload.startswith("xs_"):
        if is_new:
            send_home(message.chat.id, user)
        try:
            ext_ui.open_link(message.chat.id, user, payload)
        except Exception:
            # A malformed or stale shared link must never take down the bot.
            logging.exception("external-search deep link handler failed")
            try:
                bot.send_message(message.chat.id, t(user, "error_generic"))
            except Exception:
                logging.exception("could not report deep-link failure")
        return
    if payload.startswith("res_") and payload[4:].isdigit():
        if is_new:
            send_home(message.chat.id, user)   # give brand-new users the menu too
        res = database.get_resource(int(payload[4:]))
        if not res:
            bot.send_message(message.chat.id, t(user, "book_missing"))
            return
        send_resource_card(message.chat.id, user, res)
        return

    send_home(message.chat.id, user)


# /admin
@bot.message_handler(commands=["admin"])
def admin_command(message: types.Message):
    if admin.is_admin(message.from_user.id):
        _enter_admin_panel_state(message.from_user.id)
    waiting_contact.discard(message.from_user.id)
    admin.handle_admin_command(bot, message)

# /backup 
@bot.message_handler(commands=["backup"])
def backup_command(message: types.Message):
    admin.handle_backup_command(bot, message)

# /addadmin <id> 
@bot.message_handler(commands=["addadmin"])
def addadmin_command(message: types.Message):
    parts = message.text.split(maxsplit=1)
    args = parts[1] if len(parts) > 1 else ""
    admin.handle_addadmin_command(bot, message, args)

# /restore
@bot.message_handler(commands=["restore"])
def restore_command(message: types.Message):
    admin.handle_restore_command(bot, message)

def _leave_all_inputs(uid: int):
    admin.admin_sessions.pop(uid, None)
    user_menu_state.pop(uid, None)
    filter_query.pop(uid, None)
    search_filters.pop(uid, None)
    _leave_other_inputs(uid)
    request_form.clear(uid)


# /search [words]
@bot.message_handler(commands=["search"])
def search_command(message: types.Message):
    parts = message.text.split(maxsplit=1)
    if len(parts) > 1 and parts[1].strip():
        _direct_search(message, parts[1].strip())
    else:
        _start_search(message.chat.id, message.from_user)


# /help
@bot.message_handler(commands=["help"])
def help_command(message: types.Message):
    user = message.from_user
    _leave_all_inputs(user.id)
    bot.send_message(message.chat.id, t(user, "help"), reply_markup=main_keyboard(user), parse_mode="HTML")


# /language
@bot.message_handler(commands=["language"])
def language_command(message: types.Message):
    _leave_all_inputs(message.from_user.id)
    toggle_language(message)


COMMANDS = {
    "fa": [("start", "منوی اصلی"), ("search", "جستجوی کتابخانه"), ("help", "راهنما"),
           ("language", "تغییر زبان"), ("cancel", "لغو")],
    "en": [("start", "Main menu"), ("search", "Search the library"), ("help", "How to use the bot"),
           ("language", "Change language"), ("cancel", "Cancel")],
}


def _set_commands(lang: str, **where):
    try:
        bot.set_my_commands([types.BotCommand(c, d) for c, d in COMMANDS[lang]], **where)
    except Exception as exc:
        logging.warning("could not set the command menu: %s", exc)


def register_commands():
    _set_commands("en")                          # default
    _set_commands("fa", language_code="fa")      # Telegram clients set to Persian


# /cancel
@bot.message_handler(commands=["cancel"])
def cancel_command(message: types.Message):
    uid = message.from_user.id
    if uid in waiting_search or uid in waiting_search_lang:
        _leave_all_inputs(uid)
        bot.send_message(message.chat.id,
                         "↩️ لغو شد." if get_lang(message.from_user) == "fa" else "↩️ Cancelled.",
                         reply_markup=main_keyboard(message.from_user))
        return
    if uid in waiting_contact:
        waiting_contact.discard(message.from_user.id)
        user_menu_state[message.from_user.id] = "about"
        bot.send_message(message.chat.id, t(message.from_user, "contact_cancelled"),
                         reply_markup=main_keyboard(message.from_user))
        _send_about(message.chat.id, message.from_user)
        return
    if ext_ui.is_waiting(message.from_user.id) and user_menu_state.get(message.from_user.id) != "admin":
        ext_ui.clear(message.from_user.id)
        bot.send_message(message.chat.id,
                         "↩️ لغو شد." if get_lang(message.from_user) == "fa" else "↩️ Cancelled.",
                         reply_markup=main_keyboard(message.from_user))
        return
    if request_form.is_active(uid):
        _leave_all_inputs(uid)
        bot.send_message(message.chat.id,
                         "↩️ لغو شد." if get_lang(message.from_user) == "fa" else "↩️ Cancelled.",
                         reply_markup=main_keyboard(message.from_user))
        return
    if admin.is_admin(uid) and uid in admin._restore_sessions:
        admin.handle_cancel_command(bot, message)
        return
    send_home(message.chat.id, message.from_user)   # nothing to cancel: main menu



# document handler 
@bot.message_handler(
    func=lambda m: getattr(m.chat, "type", "private") == "private" and m.from_user.id in waiting_contact,
    content_types=["photo", "document", "video", "voice", "audio"],
)
def contact_media_handler(message: types.Message):
    try:
        _finish_contact(message)
    except Exception as exc:
        logging.exception("contact_media_handler error: %s", exc)


@bot.message_handler(content_types=["document"])
def document_handler(message: types.Message):
    admin.handle_admin_document(bot, message)


@bot.message_handler(func=lambda m: m.forward_from is not None, content_types=["text"])
def forward_handler(message: types.Message):
    if admin.handle_admin_forward(bot, message):
        return
    text_handler(message)


# admin callback
@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_"))
def admin_callback(callback: types.CallbackQuery):
    try:
        admin.handle_admin_callback(bot, callback)
    except Exception as exc:
        import logging
        logging.exception("admin_callback error (data=%s): %s", callback.data, exc)
        analytics.log_bot_error(
            callback.from_user.id,
            handler="admin_callback",
            error_msg=str(exc),
        )
        try:
            bot.answer_callback_query(callback.id, "⚠️ خطای داخلی رخ داد. لطفاً دوباره تلاش کنید.", show_alert=True)
        except Exception:
            pass

@bot.message_handler(content_types=["text"])
def text_handler(message: types.Message):
    user = message.from_user
    text = (message.text or "").strip()
    uid  = user.id
    if text in _OLD_LABEL_ALIASES:
        text = message.text = _OLD_LABEL_ALIASES[text]
    if not text or getattr(message, "via_bot", None):
        return
    if getattr(message.chat, "type", "private") != "private":
        # Public group browsing remains available; private forms/history and
        # background private-chat sessions must never consume group messages.
        if text in BTN["browse"].values():
            bot.send_message(message.chat.id, t(user, "browse_header"), reply_markup=browse_keyboard(user), parse_mode="HTML")
        elif text in (*BTN["search"].values(), *BTN["ext_search"].values(), *request_form.MENU_LABEL.values(), *my_library.LABEL.values()):
            bot.send_message(message.chat.id, request_form.TX["private"][get_lang(user)])
        return

    # ── Back button is always handled by the bot, never by admin state ──────
    # Check it first so that an admin in the middle of a panel flow cannot
    # accidentally have "Back" swallowed by the admin text handler.
    if text in (BTN["back"]["fa"], BTN["back"]["en"]):
        request_form.clear(uid)
        waiting_contact.discard(uid)
        waiting_search.discard(uid)
        ext_ui.clear(uid)
        if user_menu_state.get(uid) == "admin" and admin.is_admin(uid):
            # Admin "Manage Admins" → Back uses the same label as the user Back.
            admin.handle_admin_text(bot, message)
            return
        send_home(message.chat.id, user)
        return

    if text in (admin.T["btn_exit"]["fa"], admin.T["btn_exit"]["en"]):
        send_home(message.chat.id, user)      # also drops any half-finished admin step
        return

    action = _menu_actions().get(text)
    if action and user_menu_state.get(uid) != "admin":
        _run_menu_action(message, action)
        return

    # Search cancellation must be handled before shared menu/admin handlers.
    if (uid in waiting_search or uid in waiting_search_lang) and text in ("❌ لغو", "❌ Cancel"):
        cancel_command(message)
        return

    # ── Request form ────────────────────────────────────────────────────────
    # Starting anything else (a menu button, a search, contact) abandons the form
    if request_form.is_active(uid) and text in ("❌ لغو", "❌ Cancel"):
        request_form.handle_text(message)
        return
    if (text in _contact_known_labels() or uid in waiting_search or uid in waiting_search_lang
            or uid in waiting_contact or ext_ui.is_waiting(uid)):
        request_form.clear(uid)
    elif request_form.handle_text(message):
        return
    menu_names = {label: key for key in ("search", "browse", "ext_search", "request", "about")
                  for label in BTN[key].values()}
    menu_names.update({label: "my_library" for label in my_library.LABEL.values()})
    if text in menu_names:
        _leave_all_inputs(uid)
        try:
            analytics.log_event("main_menu_tapped", user_id=uid, extra={"menu": menu_names[text]})
        except Exception:
            pass  # analytics may never block navigation
    if text in my_library.LABEL.values():
        _leave_all_inputs(uid)
        _show_library_menu(message.chat.id, user)
        return
    if text in request_form.MENU_LABEL.values():
        request_form.start(message.chat.id, user)
        return

    # ── Contact Us composing state ──────────────────────────────────────────
    if uid in waiting_contact:
        if text in ("❌ لغو", "❌ Cancel"):
            waiting_contact.discard(uid)
            user_menu_state[uid] = "about"
            bot.send_message(message.chat.id, t(user, "contact_cancelled"),
                             reply_markup=main_keyboard(user))
            _send_about(message.chat.id, user)
            return
        if not text:
            bot.send_message(message.chat.id, t(user, "contact_invalid"),
                             reply_markup=cancel_keyboard(user))
            return
        if text in _contact_known_labels():
            # User pressed another menu button: leave contact mode, handle normally.
            waiting_contact.discard(uid)
        elif len(text) > CONTACT_MAX_LEN:
            bot.send_message(message.chat.id,
                             t(user, "contact_too_long").format(n=CONTACT_MAX_LEN),
                             reply_markup=cancel_keyboard(user))
            return
        else:
            _finish_contact(message)
            return

    if admin.handle_admin_text(bot, message):
        return

    # A menu button is never a search query: leave the local-search input state
    if text in _contact_known_labels():
        waiting_search.discard(uid)
        waiting_search_lang.discard(uid)

    # External Search: query entry. If a local-search flow is active it takes over.
    if uid in waiting_search or uid in waiting_search_lang:
        ext_ui.clear(uid)
    elif ext_ui.handle_text(message):
        return

    # custom language code entry for search filter
    if uid in waiting_search_lang:
        waiting_search_lang.discard(uid)
        code = text.strip().lower()
        if code not in database.VALID_ISO_639_1:
            lang = get_lang(user)
            err_msg = (f"⚠️ کد '{code[:20]}' معتبر نیست. لطفاً یک کد دوحرفی ISO 639-1 وارد کنید (برای نمونه: nl, ru, zh):"
                       if lang == "fa" else
                       f"⚠️ '{code[:20]}' is not a valid ISO 639-1 code. Enter a two-letter code (e.g. nl, ru, zh):")
            waiting_search_lang.add(uid)   # let user retry
            bot.send_message(message.chat.id, err_msg, reply_markup=cancel_keyboard(user))
            return
        search_filters[uid] = {**search_filters.get(uid, {}), "language": code}
        _send_search_filter_panel(message.chat.id, user)
        return

    # waiting search
    if uid in waiting_search:
        waiting_search.discard(uid)
        handle_search_query(message, text[:SEARCH_MAX_LEN], restore_keyboard=True)
        return

    # main buttons
    all_btns = {BTN[k][l] for k in BTN for l in ("fa", "en")}
    # also match dynamic lang button labels
    all_btns.update({"🌐 English", "🌐 فارسی"})
    # admin panel button labels (both languages)
    all_btns.update({admin.tr("open_panel_btn", "fa"), admin.tr("open_panel_btn", "en")})

    lang = get_lang(user)

    # ── Main menu buttons ──────────────────────────────────────────────────
    if text in BTN["search"].values():
        _start_search(message.chat.id, user)

    elif text in BTN["ext_search"].values():
        # External Search keeps its existing search providers and UI.
        _leave_all_inputs(uid)
        ext_ui.start(message.chat.id, user)

    elif text in BTN["browse"].values():
        _leave_all_inputs(uid)
        _show_browse_menu(message.chat.id, user)

    elif text in (BTN["my_bookmarks"]["fa"], BTN["my_bookmarks"]["en"]):
        # Show bookmarks content directly; keep the Main Menu reply keyboard.
        handle_my_bookmarks(message)

    elif text in (BTN["my_history"]["fa"], BTN["my_history"]["en"]):
        # Show history content directly; keep the Main Menu reply keyboard.
        handle_my_history(message)

    elif text in BTN["about"].values():
        _leave_all_inputs(uid)
        _show_about_menu(message.chat.id, user)

    elif text in ("🌐 English", "🌐 فارسی"):
        toggle_language(message)

    elif text in (admin.tr("open_panel_btn", "fa"), admin.tr("open_panel_btn", "en")):
        if admin.is_admin(uid):
            _enter_admin_panel_state(uid)
        admin.handle_admin_command(bot, message)

    # ── Bottom sub-menus of older versions: open the matching inline screen ──
    elif text in _OLD_SUBMENU_LABELS():
        _retire_old_keyboard(message.chat.id, user)
        if text in (*BTN["rb_books"].values(), *BTN["rb_articles"].values(), *BTN["rb_fields"].values(),
                    *BTN["rb_top"].values(), *BTN["rb_recent"].values(), *_SUBMENU_ACTION_BY_LABEL):
            bot.send_message(message.chat.id, t(user, "browse_header"), reply_markup=browse_keyboard(user), parse_mode="HTML")
        elif text in BTN["ra_top"].values():
            _start_contact(message.chat.id, user)
        else:
            _send_about(message.chat.id, user)

    # ── backward-compat: old reply-keyboard buttons still work ─────────────
    elif text in BTN["books"].values():
        handle_books(message)
    elif text in BTN["fields"].values():
        handle_fields(message)
    elif text in BTN["stats"].values():
        handle_stats(message)
    elif text in BTN["top"].values():
        handle_top(message)
    elif text in BTN["help"].values():
        bot.send_message(message.chat.id, t(user, "help"), reply_markup=main_keyboard(user), parse_mode="HTML")

    elif text not in all_btns:
        if _is_search_text(message, text):
            _direct_search(message, text)
        else:
            send_home(message.chat.id, user)


def _is_search_text(message: types.Message, text: str) -> bool:
    """True if free text outside every input flow should be searched in the library."""
    return (bool(text) and getattr(message.chat, "type", "private") == "private"
            and not getattr(message, "via_bot", None)          # our own inline cards
            and not text.startswith("/")
            # keyboard buttons start with a symbol (❌ 🔙 ⏭ 📤 …), also stale ones
            and not unicodedata.category(text[0]).startswith("S")
            and len(text) >= 2)


def _direct_search(message: types.Message, query: str):
    """A new search typed by the user: always starts without filters."""
    uid = message.from_user.id
    restore_keyboard = uid in waiting_search or uid in waiting_search_lang
    _leave_all_inputs(uid)
    handle_search_query(message, query[:SEARCH_MAX_LEN], restore_keyboard=restore_keyboard)


def _start_search(chat_id: int, user: types.User):
    """Search button, /search and "Search again": enter cancellable input mode."""
    _leave_all_inputs(user.id)
    waiting_search.add(user.id)
    bot.send_message(chat_id, t(user, "search_prompt"), reply_markup=cancel_keyboard(user))


# handlers
def _send_search_filter_panel(chat_id: int, user: types.User, edit_message_id: int | None = None):
    """ارسال یا ویرایش پنل فیلترهای جستجو."""
    lang = get_lang(user)
    uid  = user.id
    f    = search_filters.get(uid, {})

    active_parts = []
    if f.get("language"):
        active_parts.append(f"زبان: {f['language'].upper()}" if lang == "fa" else f"Lang: {f['language'].upper()}")
    if f.get("physics_field"):
        fa_n, en_n = database.PHYSICS_FIELDS.get(f["physics_field"], (f["physics_field"], f["physics_field"]))
        active_parts.append(fa_n if lang == "fa" else en_n)
    if f.get("resource_type"):
        rtype_labels = {"book": ("کتاب", "Book"), "article": ("مقاله", "Article")}
        label = rtype_labels.get(f["resource_type"], (f["resource_type"], f["resource_type"]))
        active_parts.append(label[0] if lang == "fa" else label[1])

    active_str = "، ".join(active_parts) if active_parts else TEXTS["search_filter_none"][lang]
    header = TEXTS["search_filter_header"][lang]
    full_text = f"{header}\n\n{'فیلترهای فعال' if lang=='fa' else 'Active filters'}: {active_str}"

    # Append total resource count so user knows the size of what they're searching
    try:
        stats = database.get_library_stats()
        total = stats.get("total_resources", 0)
        if total:
            count_line = (f"\n📚 جمعاً {total} منبع در کتابخانه"
                          if lang == "fa" else
                          f"\n📚 {total} resources in the library")
            full_text += count_line
    except Exception:
        pass

    if uid in filter_query:
        full_text += f"\n\n🔎 «{filter_query[uid]}»"

    mk = search_filter_keyboard(user)
    if edit_message_id:
        try:
            bot.edit_message_text(full_text, chat_id=chat_id, message_id=edit_message_id, reply_markup=mk)
            return
        except Exception:
            pass
    bot.send_message(chat_id, full_text, reply_markup=mk)


def handle_books(message: types.Message):
    user = message.from_user
    probe = database.search_resources(resource_type="book", limit=1, offset=0)
    send_resource_list(message.chat.id, user, probe, header_key="books_list_header",
                       pg_context="books|")


_retry_queries = state.PersistentDict("retry_queries")
_RETRY_MAX = 500
_retry_lock = threading.RLock()
_retry_counter = [max(map(int, _retry_queries), default=0)]


def _retry_save(query: str) -> str:
    with _retry_lock:
        for token, saved in _retry_queries.items():
            if saved == query:
                return token
        if len(_retry_queries) >= _RETRY_MAX:
            _retry_queries.pop(next(iter(_retry_queries)))
        _retry_counter[0] += 1
        token = str(_retry_counter[0])
        _retry_queries[token] = query
        return token


def _filter_button(user: types.User, query: str) -> types.InlineKeyboardButton:
    return types.InlineKeyboardButton(t(user, "filter_results"),
                                      callback_data=f"sfopen:{_retry_save(query)}")


@bot.callback_query_handler(func=lambda c: c.data.startswith("sfopen:"))
def filter_open_callback(callback: types.CallbackQuery):
    user = callback.from_user
    query = _retry_queries.get(callback.data.split(":", 1)[1])
    if not query:
        bot.answer_callback_query(callback.id, t(user, "list_expired"), show_alert=True)
        return
    bot.answer_callback_query(callback.id)
    _leave_other_inputs(user.id)
    request_form.clear(user.id)
    last = last_search.get(user.id, {})
    search_filters[user.id] = dict(last.get("f", {})) if last.get("q") == query else {}
    filter_query[user.id] = query
    _send_search_filter_panel(callback.message.chat.id, user)


def handle_search_query(message: types.Message, query: str, *, restore_keyboard: bool = False):
    user = message.from_user
    uid  = user.id

    # Telegram permits only one reply markup per message. Restore the bottom
    # menu on submission, leaving result messages free to use their inline actions.
    # Free-text searches from the main menu do not need this extra message.
    if restore_keyboard:
        bot.send_message(message.chat.id, t(user, "searching"),
                         reply_markup=main_keyboard(user))

    # Read active filters for this user
    f         = search_filters.pop(uid, {})
    filter_query.pop(uid, None)
    lang_f    = f.get("language", "")
    field_f   = f.get("physics_field", "")
    rtype_f   = f.get("resource_type", "")
    has_filters = bool(lang_f or field_f or rtype_f)

    # ── analytics: search_submitted (قبل از اجرا — کاربر جستجو کرد) ──────────
    # "|" is the context separator used by pagination; strip it from user input
    query = query.replace("|", " ").strip()
    last_search[uid] = {"q": query, "f": f}
    analytics.log_search_submitted(uid, has_filters=has_filters)

    # Quick check: does anything match at all?
    try:
        probe = database.search_resources(
            query=query,
            language=lang_f,
            physics_field=field_f,
            resource_type=rtype_f,
            limit=1,
            offset=0,
        )
    except Exception as exc:
        # ── analytics: search_error (خطای فنی در جستجو) ──────────────────────
        analytics.log_search_error(uid, error_msg=str(exc))
        logging.exception("handle_search_query: DB error for uid=%s: %s", uid, exc)
        bot.send_message(message.chat.id, t(user, "error_generic"))
        return

    if not probe:
        # ── analytics: search_no_results (جستجو اجرا شد، نتیجه نبود) ─────────
        analytics.log_search_no_results(uid, has_filters=has_filters)

        lang = get_lang(user)
        active_filters = has_filters

        # Suggest similar results (broader match, ignoring active filters)
        try:
            suggestions = database.suggest_similar(query, limit=3)
        except Exception:
            logging.exception("Could not load search suggestions")
            suggestions = []
        _nf_mk = types.InlineKeyboardMarkup()
        nf_parse = None

        if suggestions:
            head = ("🔍 نتیجه‌ای پیدا نشد. شاید منظور شما یکی از این موارد بوده است:"
                    if lang == "fa" else
                    "🔍 No results found. Did you mean one of these?")
            entries = "\n\n".join(_format_resource_entry(s, i) for i, s in enumerate(suggestions, 1))
            msg = f"{_h(head)}\n\n{entries}"
            nf_parse = "HTML"
        else:
            msg = t(user, "not_found")

        # Never a dead end: search online or request, with the same words
        token = _retry_save(query)
        _nf_mk.row(types.InlineKeyboardButton(
            "🌍 جستجوی آنلاین همین عبارت" if lang == "fa" else "🌍 Search this online",
            callback_data=f"online:{token}"))
        _nf_mk.row(types.InlineKeyboardButton(request_form.BUTTON[lang], callback_data=f"rq:new:{token}"))
        if active_filters:
            _nf_mk.row(types.InlineKeyboardButton(
                "🔍 جستجو بدون فیلتر" if lang == "fa" else "🔍 Search without filters",
                callback_data=f"search_no_filter:{token}"))
            _nf_mk.row(_filter_button(user, query))
        _nf_mk.row(types.InlineKeyboardButton(
            "🔍 عبارت دیگر" if lang == "fa" else "🔍 Try other words", callback_data="search_again"))
        bot.send_message(message.chat.id, msg, reply_markup=_nf_mk,
                         parse_mode=nf_parse, disable_web_page_preview=True)
        return

    # ── analytics: search_completed (جستجو نتیجه داشت) ──────────────────────
    # probe حاوی یک نتیجه است؛ تعداد کامل نتایج اینجا fetch نمی‌شود
    # تا performance تأثیر نگیرد — result_count=1 نشانگر "حداقل یک نتیجه" است.
    analytics.log_search_completed(uid, result_count=1)

    # Build a context string that encodes all active filters so pagination works
    # Format: search_f|<query>|lang:<lang_f>|field:<field_f>|rtype:<rtype_f>
    # We keep the existing "search|<query>" format when no filters are active,
    # and use "searchf|..." when filters are present.
    if lang_f or field_f or rtype_f:
        pg_ctx = f"searchf|{query}|lang:{lang_f}|field:{field_f}|rtype:{rtype_f}"
    else:
        pg_ctx = f"search|{query}"

    send_resource_list(
        message.chat.id, user, probe, header_key="resources_list_header",
        pg_context=pg_ctx,
    )


def handle_fields(message: types.Message, user_override: types.User = None,
                  resource_type: str = None, from_browse: bool = False,
                  edit_message_id: int | None = None):
    user = user_override or message.from_user
    lang = get_lang(user)

    buttons = []
    for field_key, (label_fa, label_en) in database.PHYSICS_FIELDS.items():
        label = label_fa if lang == "fa" else label_en
        if from_browse:
            # In Browse → Physics Fields: open the dedicated field page
            cb = f"fieldpage:{field_key}"
        else:
            # In Books/Articles sub-menus: open filtered resource list (existing behaviour)
            rtype_part = resource_type or ""
            cb = f"fieldres:{field_key}:{rtype_part}"
        buttons.append(types.InlineKeyboardButton(label, callback_data=cb))

    markup = types.InlineKeyboardMarkup()
    for i in range(0, len(buttons), 2):
        markup.row(*buttons[i:i+2])

    back = {"book": "browse:books", "article": "browse:articles"}.get(resource_type, "browse:home")
    _edit_or_send(message.chat.id, t(user, "fields_header"),
                  _with_back(markup, user, back), edit_message_id, parse_mode="HTML")


def _stats_text(user: types.User) -> str:
    s = database.get_library_stats()
    lang = get_lang(user)
    is_adm = admin.is_admin(user.id)

    if lang == "fa":
        pending_line = ""
        if is_adm and s.get('pending_total'):
            pending_line = (
                f"\n⏳ در انتظار انتشار: <b>{s['pending_total']}</b>"
                + (f"\n  • منتظر فایل: {s['pending_awaiting_file']}" if s.get('pending_awaiting_file') else "")
                + (f"\n  • فایل دریافت شده: {s['pending_file_received']}" if s.get('pending_file_received') else "")
            )
        text = (
            f"<b>📊 آمار کتابخانه</b>\n\n"
            f"📚 کتاب‌ها: <b>{s['total_books']}</b>\n"
            f"📄 مقالات: <b>{s.get('total_articles', 0)}</b>\n"
            f"<i>🌐 فارسی: {s['fa_books']}  |  انگلیسی: {s['en_books']}  |  دیگران: {s.get('other_books', 0)}</i>\n"
            f"⬇️ کل دانلودها: <b>{s['total_downloads']}</b>\n"
            f"🌌 فیلدهای فعال: <b>{s['unique_fields']}</b>"
            f"{pending_line}"
        )
    else:
        pending_line = ""
        if is_adm and s.get('pending_total'):
            pending_line = (
                f"\n⏳ Pending: <b>{s['pending_total']}</b>"
                + (f"\n  • Awaiting file: {s['pending_awaiting_file']}" if s.get('pending_awaiting_file') else "")
                + (f"\n  • File received: {s['pending_file_received']}" if s.get('pending_file_received') else "")
            )
        text = (
            f"<b>📊 Library Stats</b>\n\n"
            f"📚 Books: <b>{s['total_books']}</b>\n"
            f"📄 Articles: <b>{s.get('total_articles', 0)}</b>\n"
            f"<i>🌐 Persian: {s['fa_books']}  |  English: {s['en_books']}  |  Others: {s.get('other_books', 0)}</i>\n"
            f"⬇️ Total Downloads: <b>{s['total_downloads']}</b>\n"
            f"🌌 Active Fields: <b>{s['unique_fields']}</b>"
            f"{pending_line}"
        )

    return text


def handle_stats(message: types.Message):
    bot.send_message(message.chat.id, _stats_text(message.from_user),
                     reply_markup=main_keyboard(message.from_user), parse_mode="HTML")


def handle_top(message: types.Message):
    user = message.from_user
    probe = database.get_top_downloads(limit=1, offset=0)
    send_resource_list(message.chat.id, user, probe, header_key="top_books_header",
                       pg_context="top_all|")


def toggle_language(message: types.Message):
    user = message.from_user
    current = get_lang(user)
    new_lang = "en" if current == "fa" else "fa"
    user_langs[user.id] = new_lang
    database.set_user_lang(user.id, new_lang)

    key = "lang_changed_en" if new_lang == "en" else "lang_changed_fa"
    bot.send_message(
        message.chat.id,
        TEXTS[key][new_lang],
        reply_markup=main_keyboard(user)
    )
    # the menu follows the language chosen in the bot, not only the Telegram app's
    _set_commands(new_lang, scope=types.BotCommandScopeChat(message.chat.id))


def send_resource_list(chat_id: int, user: types.User, rows, header_key: str,
                       pg_context: str, edit_message_id: int | None = None):
    """Show a paginated text list. `rows` is only a probe: empty → 'nothing found'."""
    if not rows:
        _edit_or_send(chat_id, t(user, "no_books"),
                      _with_back(None, user, _list_back_target(pg_context)), edit_message_id)
        return
    _send_paginated_list(chat_id, user, pg_context, page=0, header_key=header_key,
                         edit_message_id=edit_message_id)


# ── Central formatters ────────────────────────────────────────────────────────
#
# All resource cards and download captions go through these functions.
# Parse mode: HTML  (safe — we escape every user-supplied value via _h()).
#
# ── Standard formatting spec (applied everywhere a resource is displayed) ──
#   Title / عنوان       → <b>Bold</b>
#   Author / نویسنده    → <i>Italic</i>
#   ID (display ID)     → <code>Monospace</code>  (Telegram makes these
#                         tap-to-copy on mobile automatically)
#   All other fields    → Regular / Normal text
#   No new emojis added; existing emojis and structure preserved.
#
# _h()  : escape a raw string for Telegram HTML
# _fmt_book_card()      : full interactive card  (send_message, HTML)
# _fmt_article_card()   : full interactive card  (send_message, HTML)
# _fmt_book_caption()   : compact send_document caption  (plain text, no tags)
# _fmt_article_caption(): compact send_document caption  (plain text, no tags)
#
# Captions intentionally stay plain-text: Telegram's caption HTML renderer
# works, but mixing parse_mode with _safe_caption truncation can leave
# unclosed tags.  The card message already shows the rich formatted version.

def _h(s) -> str:
    """Escape a value for Telegram HTML parse_mode."""
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# نام بومی زبان‌ها برای نمایش در رابط کاربری (بر اساس کد ISO 639-1)
def _lang_native(code: str) -> str:
    """Return the native name of a language given its ISO 639-1 code.

    Delegates to database.lang_native() so admin.py and bot.py share a
    single source of truth (database.LANG_NATIVE).
    """
    return database.lang_native(code)


def _fmt_book_card(book, lang: str, field: str, lang_label: str, disp: str,
                   rating_str: str) -> str:
    """
    HTML card for a book — used in send_book_card (interactive message).

    Formatting spec:
      Title   → <b>Bold</b>      (edition appended in regular text, not italic)
      Author  → <i>Italic</i>
      ID      → <code>Monospace</code>  (tap-to-copy on Telegram mobile)
      All other fields (year, language, field, pages, volume, publisher,
                        description, downloads, rating) → Regular text
    """
    lines: list[str] = []

    # ── Title  [Bold]  +  edition  [Regular — part of bibliographic info]
    title_str = _h(book["title"])
    edition_str = ""
    if _row_get(book, "edition") and str(book["edition"]).strip():
        edition_str = f" ({_h(book['edition'])})"
    lines.append(f"{_res_icon(book, 'book')} <b>{title_str}</b>{edition_str}")

    # ── Author  [Italic]
    lines.append(f"✍ <i>{_h(book['author'])}</i>")

    # ── Bibliographic block — all Regular text
    #    order: publisher / year / language / field / pages / volume
    lines.append("")
    main = [str(_h(book["year"]))] if _row_get(book, "year") else []
    lines.append(" · ".join(main + [_h(lang_label), _h(field)]))
    extra = [f"{fmt.format(_h(book[k]))}" for k, fmt in (("publisher", "{}"), ("volume", "Vol. {}"), ("pages", "{} pp."))
             if _row_get(book, k) and str(book[k]).strip()]
    if extra:
        lines.append(" · ".join(extra))
    lines.append(f"⬇️ {_h(book['download_count'])} · {rating_str}")

    if _row_get(book, "description") and str(book["description"]).strip():
        lines.append("")
        lines.append(f"📝 {_h(_truncate_description(str(book['description']), CARD_DESC_MAX))}")
    lines.append("")

    # ── Identifier  [Monospace — tap-to-copy]
    lines.append(f"🔖 <code>{_h(disp)}</code>")

    return "\n".join(lines)


def _article_url(res):
    """Only build clickable http(s) links. DOI-only articles are openable too."""
    value = str(_row_get(res, "url", "") or "").strip()
    try:
        parts = urlsplit(value)
        if parts.scheme in ("http", "https") and parts.netloc and not any(ch.isspace() for ch in value):
            return value
    except ValueError:
        pass
    doi = str(_row_get(res, "doi", "") or "").strip()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if doi.lower().startswith(prefix):
            doi = doi[len(prefix):].strip()
            break
    if doi.lower().startswith("10.") and "/" in doi and not any(ch.isspace() for ch in doi):
        return "https://doi.org/" + quote(doi, safe="/:;()-.")
    return ""


def _fmt_article_card(res, lang: str, field: str, lang_label: str, disp: str,
                      rating_str: str) -> str:
    """
    HTML card for an article — used in send_resource_card (interactive message).

    Formatting spec:
      Title   → <b>Bold</b>
      Author  → <i>Italic</i>
      ID / DOI → <code>Monospace</code>  (tap-to-copy on Telegram mobile)
      All other fields (journal, volume, issue, pages, date, language, field,
                        publisher, description, downloads, rating) → Regular text
    """
    lines: list[str] = []

    # ── Title  [Bold]
    lines.append(f"📄 <b>{_h(res['title'])}</b>")

    # ── Author  [Italic]
    if _row_get(res, "author"):
        lines.append(f"✍ <i>{_h(res['author'])}</i>")

    # ── Bibliographic block — all Regular text
    #    order: journal / volume+issue / pages / date / publisher / language / field
    bib: list[str] = []
    if _row_get(res, "journal"):
        bib.append(f"📰 {_h(res['journal'])}")
    vi_parts: list[str] = []
    if _row_get(res, "volume"):
        vi_parts.append(f"Vol. {_h(res['volume'])}")
    if _row_get(res, "issue"):
        vi_parts.append(f"No. {_h(res['issue'])}")
    if vi_parts:
        bib.append(f"🔢 {', '.join(vi_parts)}")
    if _row_get(res, "pages"):
        bib.append(f"📄 pp. {_h(res['pages'])}")
    if _row_get(res, "publication_date"):
        bib.append(f"📅 {_h(res['publication_date'])}")
    if _row_get(res, "publisher") and str(res["publisher"]).strip():
        bib.append(f"🏢 {_h(res['publisher'])}")
    bib.append(f"🌐 {_h(lang_label)}")
    bib.append(f"🌌 {_h(field)}")
    if bib:
        lines.append("\n".join(bib))

    # ── Identifiers  [Monospace — tap-to-copy]
    if _row_get(res, "doi"):
        lines.append(f"🔗 DOI: <code>{_h(res['doi'])}</code>")
    url = _article_url(res)
    if url:
        lines.append(f"🔗 <a href=\"{html.escape(url, quote=True)}\">{_h(url)}</a>")
    lines.append(f"🔖 <code>{_h(disp)}</code>")

    # ── Description  [Regular]
    if _row_get(res, "description") and str(res["description"]).strip():
        lines.append("")
        lines.append(f"📝 {_h(_truncate_description(str(res['description']), CARD_DESC_MAX))}")

    # ── Footer  [Regular]
    lines.append("")
    lines.append(f"⬇️ {_h(res['download_count'])}   {rating_str}")

    return "\n".join(lines)


def _fmt_book_caption(res, field: str, lang_label: str, disp: str) -> str:
    """
    HTML caption for send_document (book).

    Formatting spec (mirrors the interactive card):
      Title   → <b>Bold</b>
      Author  → <i>Italic</i>
      ID      → <code>Monospace</code>  (tap-to-copy on Telegram mobile)
      All other fields → Regular text

    Adaptive Description: all metadata fields are always preserved in full.
    Only the description may be shortened automatically by _fit_caption() so
    the total stays within Telegram's 1024-character caption limit.
    """
    # ── Fixed part (everything except description) ────────────────────────
    title_str = _h(res['title'])
    edition_str = ""
    if _row_get(res, "edition") and str(res["edition"]).strip():
        edition_str = f" ({_h(res['edition'])})"
    title_line = f"{_res_icon(res)} <b>{title_str}</b>{edition_str}"

    fixed_parts: list[str] = [title_line]
    fixed_parts.append(f"✍ <i>{_h(res['author'])}</i>")
    if _row_get(res, "year"):
        fixed_parts.append(f"📅 {_h(res['year'])}")
    fixed_parts.append(f"🌐 {_h(lang_label)}")
    fixed_parts.append(f"🌌 {_h(field)}")
    if _row_get(res, "pages") and str(res["pages"]).strip():
        fixed_parts.append(f"📄 {_h(res['pages'])} pp.")
    fixed_parts.append(f"🔖 <code>{_h(disp)}</code>")
    fixed_parts.append(f"⬇️ {_h(res['download_count'])}")

    fixed = "\n".join(fixed_parts)

    # ── Description (adaptive — may be truncated) ─────────────────────────
    desc = ""
    if _row_get(res, "description") and str(res["description"]).strip():
        desc = str(res["description"]).strip()

    # ── Signature always appears last, after description ──────────────────
    SIGNATURE = f"\n\n@{BOT_USERNAME}"
    body = _fit_caption(fixed, desc, limit=TELEGRAM_CAPTION_LIMIT - len(SIGNATURE))
    # Extremely long imported metadata can exceed the caption budget even
    # without a description. Keep the essential title, ID and signature intact.
    if len(body + SIGNATURE) > TELEGRAM_CAPTION_LIMIT:
        title = _truncate_description(str(res["title"]), 100)
        body = f"{_res_icon(res)} <b>{_h(title)}</b>\n🔖 <code>{_h(disp)}</code>"
    return body + SIGNATURE


def _fmt_article_caption(res, field: str, lang_label: str, disp: str) -> str:
    """
    HTML caption for send_document (article).

    Formatting spec (mirrors the interactive card):
      Title   → <b>Bold</b>
      Author  → <i>Italic</i>
      ID/DOI  → <code>Monospace</code>  (tap-to-copy on Telegram mobile)
      All other fields → Regular text

    Adaptive Description: all metadata fields are always preserved in full.
    Only the description may be shortened automatically by _fit_caption() so
    the total stays within Telegram's 1024-character caption limit.
    """
    # ── Fixed part (everything except description) ────────────────────────
    fixed_parts: list[str] = [f"📄 <b>{_h(res['title'])}</b>"]
    if _row_get(res, "author"):
        fixed_parts.append(f"✍ <i>{_h(res['author'])}</i>")
    if _row_get(res, "journal"):
        fixed_parts.append(f"📰 {_h(res['journal'])}")
    vi_parts: list[str] = []
    if _row_get(res, "volume"):
        vi_parts.append(f"Vol.{_h(res['volume'])}")
    if _row_get(res, "issue"):
        vi_parts.append(f"No.{_h(res['issue'])}")
    if vi_parts:
        fixed_parts.append(f"🔢 {' '.join(vi_parts)}")
    if _row_get(res, "pages"):
        fixed_parts.append(f"📄 pp. {_h(res['pages'])}")
    if _row_get(res, "publication_date"):
        fixed_parts.append(f"📅 {_h(res['publication_date'])}")
    if _row_get(res, "doi"):
        fixed_parts.append(f"🔗 DOI: <code>{_h(res['doi'])}</code>")
    url = _article_url(res)
    if url:
        fixed_parts.append(f"🔗 <a href=\"{html.escape(url, quote=True)}\">{_h(url)}</a>")
    fixed_parts.append(f"🌐 {_h(lang_label)}")
    fixed_parts.append(f"🌌 {_h(field)}")
    fixed_parts.append(f"🔖 <code>{_h(disp)}</code>")
    fixed_parts.append(f"⬇️ {_h(res['download_count'])}")

    fixed = "\n".join(fixed_parts)

    # ── Description (adaptive — may be truncated) ─────────────────────────
    desc = ""
    if _row_get(res, "description") and str(res["description"]).strip():
        desc = str(res["description"]).strip()

    # ── Signature always appears last, after description ──────────────────
    SIGNATURE = f"\n\n@{BOT_USERNAME}"
    body = _fit_caption(fixed, desc, limit=TELEGRAM_CAPTION_LIMIT - len(SIGNATURE))
    # Extremely long imported metadata can exceed the caption budget even
    # without a description. Keep the essential title, ID and signature intact.
    if len(body + SIGNATURE) > TELEGRAM_CAPTION_LIMIT:
        title = _truncate_description(str(res["title"]), 100)
        body = f"{_res_icon(res)} <b>{_h(title)}</b>\n🔖 <code>{_h(disp)}</code>"
    return body + SIGNATURE

def _star_row(res_id: int, chosen=None) -> list:
    return [types.InlineKeyboardButton(f"{'★' if chosen == i else '☆'}{i}",
                                       callback_data=f"rate:{res_id}:{i}") for i in range(1, 6)]


def _card_keyboard(user: types.User, res, can_download: bool) -> types.InlineKeyboardMarkup:
    mk = types.InlineKeyboardMarkup()
    share = types.InlineKeyboardButton(
        "📤 اشتراک‌گذاری" if get_lang(user) == "fa" else "📤 Share",
        switch_inline_query=database.get_display_id(res))
    if not can_download:
        mk.row(share)
    else:
        label = (t(user, "download") if _row_get(res, "file_id")
                 else "🔗 دریافت لینک مقاله" if get_lang(user) == "fa" else "🔗 Open article")
        mk.row(types.InlineKeyboardButton(label, callback_data=f"download:{res['id']}"), share)
    saved = database.is_bookmarked(user.id, res["id"])
    followed = database.is_subscribed(user.id, res["physics_field"])
    mk.row(
        types.InlineKeyboardButton(t(user, "saved_btn" if saved else "save_btn"),
                                   callback_data=f"bookmark:{res['id']}"),
        types.InlineKeyboardButton(t(user, "following_btn" if followed else "follow_btn"),
                                   callback_data=f"subscribe:{res['physics_field']}"),
    )
    rated = database.get_user_rating(user.id, res["id"])
    if rated:       # new ratings are asked for under the delivered file
        mk.row(*_star_row(res["id"], rated))
    return mk


# ── Book Card ─────────────────────────────────────────────────────────────────

def _safe_resource_card(text, res, lang, field, lang_label, disp, rating_str):
    # Telegram counts rendered text rather than HTML source. UTF-16 length is
    # a conservative check for emoji-heavy imported titles/descriptions.
    plain = html.unescape(re.sub(r"<[^>]*>", "", text))
    if len(plain.encode("utf-16-le")) // 2 <= 4096:
        return text
    title = _truncate_description(str(res["title"]), 160)
    author = _truncate_description(str(res["author"] or ""), 180)
    lines = [f"{_res_icon(res)} <b>{_h(title)}</b>"]
    if author:
        lines.append(f"✍ <i>{_h(author)}</i>")
    lines.append(f"🌐 {_h(lang_label)} · 🌌 {_h(str(field)[:140])}")
    year = _row_get(res, "publication_date") or _row_get(res, "year")
    if year:
        lines.append(f"📅 {_h(str(year)[:24])}")
    lines.append(f"🔖 <code>{_h(disp)}</code>")
    if res["resource_type"] == "article":
        url = _article_url(res)
        if url:
            lines.append(f'🔗 <a href="{html.escape(url, quote=True)}">{"مشاهده مقاله" if lang == "fa" else "Open article"}</a>')
    if _row_get(res, "description"):
        lines.append("📝 " + _h(_truncate_description(str(res["description"]), 800)))
    lines.append(f"⬇️ {_h(res['download_count'])} · {rating_str}")
    return "\n".join(lines)


def send_book_card(chat_id: int, user: types.User, book):
    lang = get_lang(user)
    field_fa, field_en = database.PHYSICS_FIELDS.get(
        book["physics_field"], ("نامشخص", "Unknown")
    )
    field = field_fa if lang == "fa" else field_en
    lang_label = _lang_native(book["language"])
    disp = database.get_display_id(book)

    rs = database.get_rating_stats(book["id"])
    rating_str = (
        TEXTS["rating_label"][lang].format(avg=rs["avg"], cnt=rs["cnt"])
        if rs["avg"] is not None
        else TEXTS["rating_none"][lang]
    )

    text = _fmt_book_card(book, lang, field, lang_label, disp, rating_str)
    text = _safe_resource_card(text, book, lang, field, lang_label, disp, rating_str)

    markup = _card_keyboard(user, book, bool(_row_get(book, "file_id")))
    bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)

# ── Book / Article Card ───────────────────────────────────────────────────────

def send_resource_card(chat_id: int, user: types.User, res):
    lang = get_lang(user)
    rtype = res["resource_type"] if "resource_type" in res.keys() else "book"
    if rtype == "book":
        send_book_card(chat_id, user, res)
        return

    # Article card
    field_fa, field_en = database.PHYSICS_FIELDS.get(res["physics_field"], ("نامشخص", "Unknown"))
    field = field_fa if lang == "fa" else field_en
    lang_label = _lang_native(res["language"])
    disp = database.get_display_id(res)

    rs = database.get_rating_stats(res["id"])
    rating_str = (
        TEXTS["rating_label"][lang].format(avg=rs["avg"], cnt=rs["cnt"])
        if rs["avg"] is not None
        else TEXTS["rating_none"][lang]
    )

    text = _fmt_article_card(res, lang, field, lang_label, disp, rating_str)
    text = _safe_resource_card(text, res, lang, field, lang_label, disp, rating_str)

    markup = _card_keyboard(user, res, bool(_row_get(res, "file_id") or _article_url(res)))
    bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)


# callback: book specs from list (legacy — kept for old inline keyboards still in circulation)
@bot.callback_query_handler(func=lambda c: c.data.startswith("bookinfo:"))
def book_info(callback: types.CallbackQuery):
    user = callback.from_user
    res_id = int(callback.data.split(":")[1])
    res = database.get_resource(res_id)

    if not res:
        bot.answer_callback_query(callback.id, t(user, "book_missing"), show_alert=True)
        return

    bot.answer_callback_query(callback.id)
    send_resource_card(callback.message.chat.id, user, res)


# callback: download

_sending: set[tuple[int, int]] = set()      # (user, resource) currently being sent
_sending_lock = threading.Lock()


@bot.callback_query_handler(func=lambda c: c.data.startswith("download:"))
def download(callback: types.CallbackQuery):
    """Acknowledge the tap at once, then send; a double tap sends only one copy."""
    user = callback.from_user
    key = (user.id, int(callback.data.split(":")[1]))
    with _sending_lock:
        busy = key in _sending
        _sending.add(key)
    if busy:
        bot.answer_callback_query(callback.id, t(user, "already_sending"))
        return
    try:
        _deliver(callback)
    finally:
        with _sending_lock:
            _sending.discard(key)


def _deliver(callback: types.CallbackQuery):
    user = callback.from_user
    res_id = int(callback.data.split(":")[1])
    res = database.get_resource(res_id)

    if not res:
        bot.answer_callback_query(callback.id, t(user, "book_missing"))
        return

    lang = get_lang(user)
    field_fa, field_en = database.PHYSICS_FIELDS.get(
        res["physics_field"], ("نامشخص", "Unknown")
    )
    field = field_fa if lang == "fa" else field_en
    lang_label = _lang_native(res["language"])
    disp = database.get_display_id(res)
    rtype = res["resource_type"] if "resource_type" in res.keys() else "book"

    if not _row_get(res, "file_id") and (rtype != "article" or not _article_url(res)):
        bot.answer_callback_query(callback.id, TEXTS["download_error"][lang], show_alert=True)
        return
    # ── analytics: file_requested (کاربر دکمه دانلود زد) ────────────────────
    analytics.log_file_requested(user.id, resource_id=res_id, resource_type=rtype)

    chat_id = callback.message.chat.id
    try:    # feedback only: a failure here must not stop the delivery
        bot.answer_callback_query(callback.id, t(user, "sending"))
        bot.send_chat_action(chat_id, "upload_document" if _row_get(res, "file_id") else "typing")
    except Exception as exc:
        logging.debug("download feedback failed: %s", exc)

    stars = types.InlineKeyboardMarkup()
    stars.row(*_star_row(res_id, database.get_user_rating(user.id, res_id)))

    try:
        if rtype == "article":
            # --- Article download ---
            # _fmt_article_caption() guarantees len(caption) <= 1024 via adaptive
            # description truncation — no follow-up message needed.
            caption = _fmt_article_caption(res, field, lang_label, disp)

            if _row_get(res, "file_id"):
                bot.send_document(
                    callback.message.chat.id,
                    res["file_id"],
                    caption=caption,
                    parse_mode="HTML", reply_markup=stars,
                )
            else:
                # For link-only articles, always provide an actual clickable
                # URL (including DOI-only records), even with oversized metadata.
                url = _article_url(res)
                link = f'<a href="{html.escape(url, quote=True)}">{"🔗 مشاهده مقاله" if lang == "fa" else "🔗 Open article"}</a>'
                if '<a href=' not in caption:
                    caption += "\n" + link
                bot.send_message(chat_id, caption, parse_mode="HTML", reply_markup=stars,
                                 disable_web_page_preview=True)

        else:
            # --- Book download ---
            # _fmt_book_caption() guarantees len(caption) <= 1024 via adaptive
            # description truncation — no follow-up message needed.
            caption = _fmt_book_caption(res, field, lang_label, disp)
            if not _row_get(res, "file_id"):
                analytics.log_file_send_failed(user.id, resource_id=res_id, resource_type=rtype)
                bot.send_message(chat_id, TEXTS["download_error"][lang])
                return
            bot.send_document(
                callback.message.chat.id,
                res["file_id"],
                caption=caption,
                parse_mode="HTML", reply_markup=stars,
            )

    except Exception as exc:
        # ── analytics: file_send_failed ───────────────────────────────────────
        analytics.log_file_send_failed(user.id, resource_id=res_id, resource_type=rtype)
        logging.warning("download: failed to send resource id=%s to uid=%s: %s", res_id, user.id, exc)
        bot.send_message(chat_id, TEXTS["download_error"][lang])
        return

    # ── analytics: file_sent (فایل با موفقیت تحویل داده شد) ─────────────────
    analytics.log_file_sent(user.id, resource_id=res_id, resource_type=rtype)

    # Record only after a confirmed successful delivery
    try:
        database.record_download(res_id, user.id)
    except Exception as exc:
        logging.exception("record_download failed for res_id=%s uid=%s: %s", res_id, user.id, exc)




# callback: advanced search filters
@bot.callback_query_handler(func=lambda c: c.data.startswith("sf:"))
def search_filter_callback(callback: types.CallbackQuery):
    user   = callback.from_user
    uid    = user.id
    lang   = get_lang(user)
    action = callback.data.split(":", 1)[1]
    bot.answer_callback_query(callback.id)

    if action == "clear":
        search_filters.pop(uid, None)
        _send_search_filter_panel(callback.message.chat.id, user,
                                  edit_message_id=callback.message.message_id)
        return

    if action == "go":
        request_form.clear(uid)
        query = filter_query.get(uid)
        if query:   # filtering earlier results: run at once
            restore_keyboard = uid in waiting_search or uid in waiting_search_lang
            _leave_other_inputs(uid)
            callback.message.from_user = user
            handle_search_query(callback.message, query, restore_keyboard=restore_keyboard)
            return
        # Start waiting for keyword text
        search_filters.setdefault(uid, {})
        waiting_search.add(uid)
        f    = search_filters.get(uid, {})
        active_parts = []
        if f.get("language"):
            active_parts.append(f"زبان: {f['language'].upper()}" if lang == "fa" else f"Lang: {f['language'].upper()}")
        if f.get("physics_field"):
            fa_n, en_n = database.PHYSICS_FIELDS.get(f["physics_field"], (f["physics_field"], f["physics_field"]))
            active_parts.append(fa_n if lang == "fa" else en_n)
        if f.get("resource_type"):
            rtype_labels = {"book": ("کتاب", "Book"), "article": ("مقاله", "Article")}
            label = rtype_labels.get(f["resource_type"], (f["resource_type"], f["resource_type"]))
            active_parts.append(label[0] if lang == "fa" else label[1])
        active_str = "، ".join(active_parts) if active_parts else TEXTS["search_filter_none"][lang]
        prompt = TEXTS["search_filter_prompt"][lang].format(active_filters=active_str)
        bot.send_message(callback.message.chat.id, prompt, reply_markup=cancel_keyboard(user))
        return

    if action == "lang":
        # Inline keyboard for language selection
        mk = types.InlineKeyboardMarkup()
        mk.row(
            types.InlineKeyboardButton("فارسی", callback_data="sf_lang:fa"),
            types.InlineKeyboardButton("English", callback_data="sf_lang:en"),
        )
        mk.row(
            types.InlineKeyboardButton("Deutsch", callback_data="sf_lang:de"),
            types.InlineKeyboardButton("Français", callback_data="sf_lang:fr"),
        )
        if lang == "fa":
            mk.row(types.InlineKeyboardButton("🔤 کد دیگر…", callback_data="sf_lang:__type__"))
            mk.row(types.InlineKeyboardButton("✖️ بدون فیلتر زبان", callback_data="sf_lang:"))
        else:
            mk.row(types.InlineKeyboardButton("🔤 Other code…", callback_data="sf_lang:__type__"))
            mk.row(types.InlineKeyboardButton("✖️ No language filter", callback_data="sf_lang:"))
        bot.send_message(callback.message.chat.id,
                         "🌐 زبان:" if lang == "fa" else "🌐 Language:",
                         reply_markup=mk)
        return

    if action == "field":
        # Build physics field inline keyboard
        mk = types.InlineKeyboardMarkup()
        buttons = []
        for key, (lfa, len_) in database.PHYSICS_FIELDS.items():
            label = lfa if lang == "fa" else len_
            buttons.append(types.InlineKeyboardButton(label, callback_data=f"sf_field:{key}"))
        for i in range(0, len(buttons), 2):
            mk.row(*buttons[i:i+2])
        clear_label = "✖️ بدون فیلتر فیلد" if lang == "fa" else "✖️ No field filter"
        mk.row(types.InlineKeyboardButton(clear_label, callback_data="sf_field:"))
        bot.send_message(callback.message.chat.id,
                         "🌌 فیلد فیزیکی:" if lang == "fa" else "🌌 Physics Field:",
                         reply_markup=mk)
        return

    if action == "type":
        mk = types.InlineKeyboardMarkup()
        if lang == "fa":
            mk.row(
                types.InlineKeyboardButton("📚 کتاب",  callback_data="sf_type:book"),
                types.InlineKeyboardButton("📄 مقاله", callback_data="sf_type:article"),
            )
            mk.row(types.InlineKeyboardButton("✖️ بدون فیلتر نوع", callback_data="sf_type:"))
        else:
            mk.row(
                types.InlineKeyboardButton("📚 Book",    callback_data="sf_type:book"),
                types.InlineKeyboardButton("📄 Article", callback_data="sf_type:article"),
            )
            mk.row(types.InlineKeyboardButton("✖️ No type filter", callback_data="sf_type:"))
        bot.send_message(callback.message.chat.id,
                         "🏷️ نوع منبع:" if lang == "fa" else "🏷️ Resource Type:",
                         reply_markup=mk)
        return


@bot.callback_query_handler(func=lambda c: c.data.startswith("sf_lang:"))
def sf_lang_callback(callback: types.CallbackQuery):
    uid = callback.from_user.id
    user = callback.from_user
    lang = get_lang(user)
    val = callback.data.split(":", 1)[1]

    # دکمه «کد دیگر» → از کاربر کد ISO را به‌صورت متن می‌خواهیم
    if val == "__type__":
        bot.answer_callback_query(callback.id)
        waiting_search_lang.add(uid)
        hint = ("🔤 کد ISO 639-1 زبان را بنویسید (برای نمونه: nl، ru، zh، …):"
                if lang == "fa" else
                "🔤 Type the ISO 639-1 language code (e.g. nl, ru, zh, …):")
        bot.send_message(callback.message.chat.id, hint, reply_markup=cancel_keyboard(user))
        return

    search_filters[uid] = {**search_filters.get(uid, {}), "language": val}
    bot.answer_callback_query(callback.id, "✅")
    _send_search_filter_panel(callback.message.chat.id, user, edit_message_id=callback.message.message_id)


@bot.callback_query_handler(func=lambda c: c.data.startswith("sf_field:"))
def sf_field_callback(callback: types.CallbackQuery):
    uid = callback.from_user.id
    val = callback.data.split(":", 1)[1]
    search_filters[uid] = {**search_filters.get(uid, {}), "physics_field": val}
    bot.answer_callback_query(callback.id, "✅")
    _send_search_filter_panel(callback.message.chat.id, callback.from_user,
                              edit_message_id=callback.message.message_id)


@bot.callback_query_handler(func=lambda c: c.data.startswith("sf_type:"))
def sf_type_callback(callback: types.CallbackQuery):
    uid = callback.from_user.id
    val = callback.data.split(":", 1)[1]
    search_filters[uid] = {**search_filters.get(uid, {}), "resource_type": val}
    bot.answer_callback_query(callback.id, "✅")
    _send_search_filter_panel(callback.message.chat.id, callback.from_user,
                              edit_message_id=callback.message.message_id)


# callback: resinfo (unified resource card)
@bot.callback_query_handler(func=lambda c: (c.data or "").startswith(("resinfo:", "info:")))
# info: is the legacy linked-request notification callback.
def resource_info(callback: types.CallbackQuery):
    user = callback.from_user
    res_id = int(callback.data.split(":")[1])
    res = database.get_resource(res_id)
    if not res:
        bot.answer_callback_query(callback.id, t(user, "book_missing"), show_alert=True)
        return
    bot.answer_callback_query(callback.id)
    send_resource_card(callback.message.chat.id, user, res)


# callback: browse sub-menu
def _is_private(callback) -> bool:
    return getattr(callback.message.chat, "type", "private") == "private"


def _open_screen(callback) -> None:
    """Acknowledge a menu tap; in private chats it also ends any half-finished input."""
    bot.answer_callback_query(callback.id)
    if _is_private(callback):
        _leave_all_inputs(callback.from_user.id)


@bot.callback_query_handler(func=lambda c: c.data.startswith("navback:"))
def navigation_back_callback(callback: types.CallbackQuery):
    """Close a content message and keep the already-visible reply keyboard.

    Main-menu-derived navigation lives in the bottom keyboard. These callbacks
    only remove the temporary list/card message, so returning never creates a
    second copy of the same menu in the chat.
    """
    user = callback.from_user
    if not callback.message or not _is_private(callback):
        bot.answer_callback_query(callback.id, request_form.TX["private"][get_lang(user)], show_alert=True)
        return
    bot.answer_callback_query(callback.id)
    _leave_all_inputs(user.id)
    try:
        bot.delete_message(callback.message.chat.id, callback.message.message_id)
    except Exception as exc:
        logging.debug("could not remove navigation message: %s", exc)


@bot.callback_query_handler(func=lambda c: c.data.startswith("browse:"))
def browse_callback(callback: types.CallbackQuery):
    user = callback.from_user
    action = callback.data.split(":")[1]
    _open_screen(callback)
    chat_id, mid = callback.message.chat.id, callback.message.message_id

    if action == "home":
        _edit_or_send(chat_id, t(user, "browse_header"), browse_keyboard(user), mid, parse_mode="HTML")
    elif action == "books":
        _edit_or_send(chat_id, t(user, "browse_books_header"), books_submenu_keyboard(user), mid, parse_mode="HTML")
    elif action == "articles":
        _edit_or_send(chat_id, t(user, "browse_articles_header"), articles_submenu_keyboard(user), mid, parse_mode="HTML")
    elif action == "fields":
        handle_fields(callback.message, user_override=user, from_browse=True, edit_message_id=mid)
    elif action == "top":
        probe = database.get_top_downloads(limit=1, offset=0)
        send_resource_list(chat_id, user, probe, header_key="top_books_header",
                           pg_context="top_all|", edit_message_id=mid)
    elif action == "recent":
        probe = database.search_resources(limit=1, offset=0, order_by="recent")
        send_resource_list(chat_id, user, probe, header_key="recent_header",
                           pg_context="recent_all|", edit_message_id=mid)


def _type_submenu(callback, rtype: str) -> None:
    """All / Fields / Popular / Recent for books or articles."""
    user = callback.from_user
    action = callback.data.split(":")[1]
    _open_screen(callback)
    chat_id, mid = callback.message.chat.id, callback.message.message_id
    header = f"{rtype}s_list_header"

    if action == "fields":
        handle_fields(callback.message, user_override=user, resource_type=rtype, edit_message_id=mid)
        return
    if action == "all":
        probe = database.search_resources(resource_type=rtype, limit=1, offset=0)
        context = f"{rtype}s|"
    elif action == "top":
        probe = database.get_top_downloads(limit=1, resource_type=rtype, offset=0)
        context = f"top_{rtype}s|"
    elif action == "recent":
        probe = database.search_resources(resource_type=rtype, limit=1, offset=0, order_by="recent")
        context = f"recent_{rtype}s|"
    else:
        return
    send_resource_list(chat_id, user, probe, header_key=header, pg_context=context, edit_message_id=mid)


@bot.callback_query_handler(func=lambda c: c.data.startswith("booksub:"))
def booksub_callback(callback: types.CallbackQuery):
    _type_submenu(callback, "book")


@bot.callback_query_handler(func=lambda c: c.data.startswith("artsub:"))
def artsub_callback(callback: types.CallbackQuery):
    _type_submenu(callback, "article")


@bot.callback_query_handler(func=lambda c: c.data.startswith("about:"))
def about_callback(callback: types.CallbackQuery):
    user = callback.from_user
    action = callback.data.split(":")[1]
    if action in ("top", "lang") and not _is_private(callback):   # both change the bottom keyboard
        bot.answer_callback_query(callback.id, request_form.TX["private"][get_lang(user)], show_alert=True)
        return
    _open_screen(callback)
    chat_id, mid = callback.message.chat.id, callback.message.message_id

    def screen(text, markup=None):
        _edit_or_send(chat_id, text, markup or _with_back(None, user, "navback:about"), mid,
                      parse_mode="HTML")

    if action == "home":
        screen(t(user, "about_header"), about_keyboard(user))
    elif action == "help":
        screen(t(user, "help"))
    elif action == "stats":
        screen(_stats_text(user))
    elif action == "project":
        screen(t(user, "about_project"))
    elif action == "top":   # callback name kept; now Contact Us
        _start_contact(chat_id, user)
    elif action == "lang":
        callback.message.from_user = user
        toggle_language(callback.message)     # also refreshes the main keyboard
        screen(t(user, "about_header"), about_keyboard(user))


def send_field_page(chat_id: int, user: types.User, field_key: str,
                    edit_message_id: int | None = None):
    """Send (or edit) the dedicated field page for Browse → Physics Fields."""
    lang = get_lang(user)
    fa_name, en_name = database.PHYSICS_FIELDS.get(field_key, (field_key, field_key))
    field_name = fa_name if lang == "fa" else en_name

    desc_dict = FIELD_DESCRIPTIONS.get(field_key, {})
    description = desc_dict.get(lang, desc_dict.get("en", ""))

    counts = database.get_field_counts(field_key)
    books_line    = TEXTS["field_books_count"][lang].format(count=counts["books"])
    articles_line = TEXTS["field_articles_count"][lang].format(count=counts["articles"])

    # HTML-escape all user-visible strings; description comes from our own
    # FIELD_DESCRIPTIONS dict (no user input), but escape it for safety.
    text = (
        f"🌌 {_h(field_name)}\n\n"
        f"{_h(description)}\n\n"
        f"{_h(books_line)}\n{_h(articles_line)}"
    )

    # Build keyboard
    mk = types.InlineKeyboardMarkup()

    # Subscribe / unsubscribe button
    if database.is_subscribed(user.id, field_key):
        sub_label = TEXTS["field_unsubscribe_btn"][lang]
    else:
        sub_label = TEXTS["field_subscribe_btn"][lang]
    mk.add(types.InlineKeyboardButton(sub_label, callback_data=f"fieldsub:{field_key}"))

    # Resources list button (opens paginated list of all resources in this field)
    total = counts["books"] + counts["articles"]
    if total > 0:
        res_label = TEXTS["field_resources_header"][lang]
        mk.add(types.InlineKeyboardButton(res_label, callback_data=f"fieldres:{field_key}:"))

    # Back button → Physics Fields list
    mk.add(types.InlineKeyboardButton(
        TEXTS["field_back_btn"][lang],
        callback_data="navback:fields"
    ))

    if edit_message_id:
        try:
            bot.edit_message_text(text, chat_id=chat_id,
                                  message_id=edit_message_id, reply_markup=mk,
                                  parse_mode="HTML")
            return
        except Exception:
            pass
    bot.send_message(chat_id, text, reply_markup=mk, parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("fieldpage:"))
def field_page_callback(callback: types.CallbackQuery):
    """Open the dedicated field page (only triggered from Browse → Physics Fields)."""
    user = callback.from_user
    field_key = callback.data.split(":", 1)[1]
    if field_key not in database.PHYSICS_FIELDS:
        bot.answer_callback_query(callback.id, t(user, "list_expired"), show_alert=True)
        return
    bot.answer_callback_query(callback.id)
    send_field_page(callback.message.chat.id, user, field_key,
                    edit_message_id=callback.message.message_id)


@bot.callback_query_handler(func=lambda c: c.data.startswith("fieldsub:"))
def field_subscribe_callback(callback: types.CallbackQuery):
    """Subscribe/unsubscribe from the field page and refresh it in-place."""
    user = callback.from_user
    lang = get_lang(user)
    field_key = callback.data.split(":", 1)[1]
    if field_key not in database.PHYSICS_FIELDS:
        bot.answer_callback_query(callback.id, t(user, "list_expired"), show_alert=True)
        return
    subscribed = database.toggle_subscription(user.id, field_key)
    fa_n, en_n = database.PHYSICS_FIELDS.get(field_key, (field_key, field_key))
    field_name = fa_n if lang == "fa" else en_n
    key = "subscribed" if subscribed else "unsubscribed"
    bot.answer_callback_query(
        callback.id,
        TEXTS[key][lang].format(field=field_name)
    )
    # Refresh the field page in-place so the subscribe button label toggles
    send_field_page(callback.message.chat.id, user, field_key,
                    edit_message_id=callback.message.message_id)


@bot.callback_query_handler(func=lambda c: c.data.startswith("fieldres:"))
def field_resources(callback: types.CallbackQuery):
    user = callback.from_user
    parts = callback.data.split(":")
    field_key = parts[1]
    rtype_raw = parts[2] if len(parts) > 2 else ""
    rtype = rtype_raw or None  # empty string → None
    if field_key not in database.PHYSICS_FIELDS or rtype not in (None, "book", "article"):
        bot.answer_callback_query(callback.id, t(user, "list_expired"), show_alert=True)
        return
    probe = database.search_resources(physics_field=field_key, resource_type=rtype, limit=1, offset=0)
    if not probe:
        bot.answer_callback_query(callback.id, t(user, "no_books"), show_alert=True)
        return
    bot.answer_callback_query(callback.id)
    hkey = "articles_list_header" if rtype == "article" else "books_list_header" if rtype == "book" else "resources_list_header"
    send_resource_list(callback.message.chat.id, user, probe, header_key=hkey,
                       pg_context=f"field|{field_key}|{rtype_raw}",
                       edit_message_id=callback.message.message_id)


# callback: pagination navigation
@bot.callback_query_handler(func=lambda c: c.data.startswith("page:"))
def page_callback(callback: types.CallbackQuery):
    user = callback.from_user
    # format: page:<token>:<page_number>
    # token is a short "p<id>" string produced by _ctx_save(); page number is last.
    _, rest = callback.data.split(":", 1)
    if ":" not in rest:
        bot.answer_callback_query(callback.id, t(user, "list_expired"), show_alert=True)
        return
    token, page_str = rest.rsplit(":", 1)
    try:
        page = int(page_str)
    except ValueError:
        bot.answer_callback_query(callback.id)
        return

    # Resolve the short token back to the full context string
    context = _ctx_load(token)
    if context is None:
        # Session expired (e.g. bot restarted) — inform user gracefully
        bot.answer_callback_query(
            callback.id,
            t(user, "list_expired"),
            show_alert=True,
        )
        return

    if context.startswith(("bookmarks|", "history|")):
        owner = context.split("|", 2)[1]
        if owner != str(user.id) or getattr(callback.message.chat, "type", "private") != "private":
            bot.answer_callback_query(callback.id, t(user, "list_expired"), show_alert=True)
            return
    bot.answer_callback_query(callback.id)
    _send_paginated_list(
        chat_id=callback.message.chat.id,
        user=user,
        context=context,
        page=page,
        header_key="",          # extracted from context inside the function
        edit_message_id=callback.message.message_id,
    )


@bot.callback_query_handler(func=lambda c: c.data == "pgnoop")
def pagination_noop(callback: types.CallbackQuery):
    bot.answer_callback_query(callback.id)


# ── Rate callback ─────────────────────────────────────────────────────────────
@bot.callback_query_handler(func=lambda c: c.data.startswith("rate:"))
def rate_callback(callback: types.CallbackQuery):
    user = callback.from_user
    lang = "fa"  # safe fallback before any DB call
    try:
        lang = get_lang(user)
        _, res_id_str, rating_str = callback.data.split(":")
        res_id = int(res_id_str)
        rating = int(rating_str)
        if not 1 <= rating <= 5:
            raise ValueError(f"rating out of range: {rating}")
        database.rate_resource(user.id, res_id, rating)
        bot.answer_callback_query(callback.id, TEXTS["rate_saved"][lang])
    except Exception as exc:
        logging.exception("rate_callback: error for uid=%s data=%s: %s", user.id, callback.data, exc)
        bot.answer_callback_query(
            callback.id,
            "⚠️ خطایی رخ داد." if lang == "fa" else "⚠️ An error occurred.",
            show_alert=True,
        )
        return
    # Refresh the star row in-place + update rating line in card text
    try:
        old_mk = callback.message.reply_markup
        if old_mk:
            new_rows = []
            for row in old_mk.keyboard:
                # Detect the star row: all buttons have callback_data starting with "rate:"
                if all(b.callback_data and b.callback_data.startswith("rate:") for b in row):
                    new_rows.append([
                        types.InlineKeyboardButton(
                            f"{'★' if i == rating else '☆'}{i}",
                            callback_data=f"rate:{res_id}:{i}"
                        ) for i in range(1, 6)
                    ])
                else:
                    new_rows.append(list(row))
            new_mk = types.InlineKeyboardMarkup(new_rows)

            # Also refresh the rating line in the message text
            old_text = callback.message.html_text or callback.message.text or ""
            rs = database.get_rating_stats(res_id)
            new_rating_str = (
                TEXTS["rating_label"][lang].format(avg=rs["avg"], cnt=rs["cnt"])
                if rs["avg"] is not None
                else TEXTS["rating_none"][lang]
            )
            import re as _re
            # Replace the rating portion on the footer line (⬇️ ... ⭐ ...)
            new_text = _re.sub(
                r'(⬇️[^\n]*?)\s+⭐[^\n]*',
                lambda m: m.group(1) + "   " + new_rating_str,
                old_text,
            )
            if new_text != old_text:
                bot.edit_message_text(
                    new_text, callback.message.chat.id, callback.message.message_id,
                    parse_mode="HTML", reply_markup=new_mk
                )
            else:
                bot.edit_message_reply_markup(
                    callback.message.chat.id, callback.message.message_id,
                    reply_markup=new_mk
                )
    except Exception:
        pass


# ── Bookmark callback ──────────────────────────────────────────────────────────
@bot.callback_query_handler(func=lambda c: c.data.startswith("bookmark:"))
def bookmark_callback(callback: types.CallbackQuery):
    user = callback.from_user
    lang = "fa"  # safe fallback before any DB call
    res_id = None
    try:
        res_id = int(callback.data.split(":")[1])
        lang = get_lang(user)
        added = database.toggle_bookmark(user.id, res_id)
        key = "bookmark_added" if added else "bookmark_removed"
        bot.answer_callback_query(callback.id, TEXTS[key][lang])
    except Exception as exc:
        logging.exception("bookmark_callback: DB error for uid=%s res_id=%s: %s", user.id, res_id, exc)
        bot.answer_callback_query(
            callback.id,
            "⚠️ خطایی رخ داد." if lang == "fa" else "⚠️ An error occurred.",
            show_alert=True,
        )
        return
    # Refresh the 🔖 button label in-place
    try:
        old_mk = callback.message.reply_markup
        if old_mk:
            new_bm_label = TEXTS["saved_btn" if added else "save_btn"][lang]
            new_rows = []
            for row in old_mk.keyboard:
                new_row = []
                for btn_item in row:
                    if btn_item.callback_data and btn_item.callback_data.startswith("bookmark:"):
                        new_row.append(types.InlineKeyboardButton(
                            new_bm_label, callback_data=btn_item.callback_data
                        ))
                    else:
                        new_row.append(btn_item)
                new_rows.append(new_row)
            new_mk = types.InlineKeyboardMarkup(new_rows)
            bot.edit_message_reply_markup(
                callback.message.chat.id, callback.message.message_id, reply_markup=new_mk
            )
    except Exception:
        pass


# ── Subscribe callback ─────────────────────────────────────────────────────────
@bot.callback_query_handler(func=lambda c: c.data.startswith("subscribe:"))
def subscribe_callback(callback: types.CallbackQuery):
    user = callback.from_user
    lang = get_lang(user)
    field_key = callback.data.split(":", 1)[1]
    if field_key not in database.PHYSICS_FIELDS:
        bot.answer_callback_query(callback.id, t(user, "list_expired"), show_alert=True)
        return
    subscribed = database.toggle_subscription(user.id, field_key)
    fa_n, en_n = database.PHYSICS_FIELDS.get(field_key, (field_key, field_key))
    field_name = fa_n if lang == "fa" else en_n
    key = "subscribed" if subscribed else "unsubscribed"
    bot.answer_callback_query(callback.id,
        TEXTS[key][lang].format(field=field_name))
    try:
        label = TEXTS["following_btn" if subscribed else "follow_btn"][lang]
        rows = [[types.InlineKeyboardButton(label, callback_data=b.callback_data)
                 if b.callback_data == callback.data else b for b in row]
                for row in callback.message.reply_markup.keyboard]
        bot.edit_message_reply_markup(callback.message.chat.id, callback.message.message_id,
                                      reply_markup=types.InlineKeyboardMarkup(rows))
    except Exception as exc:
        logging.debug("follow button not refreshed: %s", exc)


# ── Saved & Downloads text routes ───────────────────────────────────────────
def _show_library_list(chat_id: int, user: types.User, kind: str, edit_message_id: int | None = None):
    """kind: "bookmarks" or "history". Edits the My library message when given its id."""
    try:
        _send_paginated_list(chat_id, user, f"{kind}|{user.id}", page=0,
                             header_key=f"{kind}_header", edit_message_id=edit_message_id)
    except Exception as exc:
        logging.exception("library list %s failed for uid=%s: %s", kind, user.id, exc)
        bot.send_message(chat_id, "⚠️ خطا در بارگذاری فهرست." if get_lang(user) == "fa"
                         else "⚠️ Failed to load the list.")


def handle_my_bookmarks(message: types.Message):
    if getattr(message.chat, "type", "private") != "private":
        bot.send_message(message.chat.id, request_form.TX["private"][get_lang(message.from_user)])
        return
    _show_library_list(message.chat.id, message.from_user, "bookmarks")


def handle_my_history(message: types.Message):
    if getattr(message.chat, "type", "private") != "private":
        bot.send_message(message.chat.id, request_form.TX["private"][get_lang(message.from_user)])
        return
    _show_library_list(message.chat.id, message.from_user, "history")


# callback: retry search without filters
@bot.callback_query_handler(func=lambda c: c.data.startswith("search_no_filter:"))
def search_no_filter_callback(callback: types.CallbackQuery):
    user = callback.from_user
    uid  = user.id
    query = _retry_queries.get(callback.data.split(":", 1)[1])
    if not query:
        bot.answer_callback_query(callback.id, t(user, "list_expired"), show_alert=True)
        return
    bot.answer_callback_query(callback.id)
    callback.message.from_user = user
    _direct_search(callback.message, query)

request_form.set_query_lookup(lambda token: _retry_queries.get(token, ""))


@bot.callback_query_handler(func=lambda c: c.data.startswith("find:"))
def find_request_callback(callback: types.CallbackQuery):
    user = callback.from_user
    if not callback.message or getattr(callback.message.chat, "type", "private") != "private":
        bot.answer_callback_query(callback.id, request_form.TX["private"][get_lang(user)], show_alert=True)
        return
    raw = callback.data.split(":", 1)[1]
    row = request_form.own_request(int(raw), user.id) if raw.isascii() and raw.isdigit() and len(raw) <= 18 else None
    if not row:
        bot.answer_callback_query(callback.id, t(user, "list_expired"), show_alert=True)
        return
    bot.answer_callback_query(callback.id)
    resource = database.get_resource(row["resource_id"]) if row["resource_id"] else None
    if resource:
        _leave_all_inputs(user.id)
        send_resource_card(callback.message.chat.id, user, resource)
    else:
        callback.message.from_user = user
        _direct_search(callback.message, row["title"])

@bot.callback_query_handler(func=lambda c: c.data.startswith("online:"))
def online_search_callback(callback: types.CallbackQuery):
    user = callback.from_user
    query = _retry_queries.get(callback.data.split(":", 1)[1])
    if not query:
        bot.answer_callback_query(callback.id, t(user, "list_expired"), show_alert=True)
        return
    bot.answer_callback_query(callback.id)
    _leave_all_inputs(user.id)
    ext_ui.search_for(callback.message.chat.id, user, query)


my_library.init(bot, get_lang,
                lambda chat_id, user, mid: _show_library_list(chat_id, user, "bookmarks", mid),
                lambda chat_id, user, mid: _show_library_list(chat_id, user, "history", mid),
                on_open=_leave_all_inputs)

# callback: search again shortcut
@bot.callback_query_handler(func=lambda c: c.data == "search_again")
def search_again_callback(callback: types.CallbackQuery):
    user = callback.from_user
    uid  = user.id
    bot.answer_callback_query(callback.id)
    _start_search(callback.message.chat.id, user)

print("Bot is running...")
scheduled_jobs.start()
threading.Thread(target=register_commands, daemon=True).start()
bot.infinity_polling()
