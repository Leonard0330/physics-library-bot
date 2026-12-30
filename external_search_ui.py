"""Telegram UI for External Search.

This is the only place that connects the independent `external_search` package to
Telegram. The package itself stays Telegram-free. bot.py calls into this module
through a few hooks (see init/start/handle_text/clear); no provider-specific logic
lives here.

The source menu is a reply keyboard (bottom, like the main menu): the user ticks sources and simply types
the query (smart search: title/author/keywords, DOI, arXiv id or link are detected automatically);
results use inline buttons, with “limit to title/author” refinements.
Callback data namespace: ``xs:`` (``xs:p:<token>:<page>``,
``xs:d:<token>:<page>:<idx>`` details, ``xs:b:<token>:<page>`` back to the list,
``xs:f:<token>:<page>:<idx>`` send PDF, ``xs:r:<token>:<t|a|x>`` limit to title/author or widen to all fields, ``xs:n`` no-op, ``xs:new``).
Usage events go through an injected ``on_event(event, user_id, extra)`` hook (bot.py wires it to
analytics); they use their own ``ext_*`` names and never the local ``search_*``/``file_*`` events.
Query text is never reported, only field, counts and error kinds.
State and result pages use the existing optional bot state store, not library tables.
PDFs are downloaded by the package (record's own PDF link only) into a temporary
directory that is always removed after sending or on error.
"""
import asyncio
import html
import json
import itertools
import logging
import math
import re
import secrets
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import date
from typing import Callable, Dict, Optional

from telebot import types

from external_search import (AccessStatus, SearchResult, Capability, InvalidPdfError, InvalidQueryError,
                             PdfTooLargeError, PdfUnavailableError, ProviderNetworkError,
                             ProviderResponseError, ProviderTimeout, SearchFailedError,
                             SearchField, SearchManager, SearchPage, build_manager)
from external_search import config as xs_config
from external_search.manager import SearchCursor
from external_search.utils.pdf import safe_filename
from external_search.utils.query import classify_query
from text_utils import truncate_description

log = logging.getLogger(__name__)

PREFIX = "xs:"
PAGE_SIZE = xs_config.DEFAULT_PAGE_SIZE  # exactly 10 results per complete page
MAX_QUERY_LEN = 200
CTX_MAX = 500
COOLDOWN_MAX_USERS = 5000   # bound on remembered per-user cooldown timestamps
PAGES_MAX = 300           # cached result pages (needed for details/back without a new search)
ABSTRACT_MAX = 2500
DETAIL_AUTHORS_MAX = 12
SAFE_LEN = 3900            # Telegram limit is 4096; keep a margin
SIGNATURE = "\n\n@PhysisLib_Bot"      # same stamp bot.py puts under every library file
CANCEL_LABELS = {"❌ لغو", "❌ Cancel"}
_MARK = re.compile(r"^(?:✅|⬜)\s*")

BUTTON_LABEL = {"fa": "🌍 جستجوی خارجی", "en": "🌍 External Search"}

PROVIDER_LABELS = {"arxiv": "arXiv", "zenodo": "Zenodo", "hal": "HAL", "ads": "NASA ADS"}     # display names only; fallback is the provider name

FIELD_LABELS = {
    SearchField.TITLE:   {"fa": "📖 عنوان",    "en": "📖 Title"},
    SearchField.AUTHOR:  {"fa": "👤 نویسنده",  "en": "👤 Author"},
    SearchField.KEYWORD: {"fa": "🔑 کلیدواژه", "en": "🔑 Keywords"},
    SearchField.AUTO:    {"fa": "🔎 جستجوی هوشمند", "en": "🔎 Smart search"},
    SearchField.DOI:     {"fa": "🔗 DOI", "en": "🔗 DOI"},
    SearchField.ID:      {"fa": "🆔 شناسه‌ی arXiv", "en": "🆔 arXiv ID"},
}

TX = {
    "pick": {
        "fa": "🌍 <b>جستجوی خارجی</b>\nمنبع (یا منابع) را با دکمه‌ها انتخاب کنید؛ پیش‌فرض «همه» است.\nاین جستجو جدا از کتابخانه‌ی محلی است.\n\nسپس مستقیماً بنویسید: عنوان، نام نویسنده، کلیدواژه، DOI، شناسه‌ی arXiv یا لینک arXiv/DOI. نوع ورودی به‌صورت خودکار تشخیص داده می‌شود.\nℹ️ محتوای این منابع عمدتاً انگلیسی است؛ لطفاً عبارت را به انگلیسی بنویسید.",
        "en": "🌍 <b>External Search</b>\nPick one or more sources with the buttons; the default is “All”.\nThis is separate from the local library search.\n\nThen just type: a title, author name, keywords, a DOI, an arXiv ID or an arXiv/DOI link. The input type is detected automatically.\nℹ️ Content is mostly English; type your query in English.",
    },
    "ask_sources": {"fa": "📚 منابع", "en": "📚 Sources"},
    "all_sources": {"fa": "همه", "en": "All"},
    "btn_cancel": {"fa": "❌ لغو", "en": "❌ Cancel"},
    "pick_hint": {"fa": "لطفاً از دکمه‌های پایین صفحه استفاده کنید 👇", "en": "Please use the buttons below 👇"},
    "sel_now": {"fa": "📚 منابع فعلی: {sources}", "en": "📚 Current sources: {sources}"},
    "btn_only_title": {"fa": "📖 محدود به عنوان", "en": "📖 Title only"},
    "btn_only_author": {"fa": "👤 محدود به نویسنده", "en": "👤 Author only"},
    "btn_widen": {"fa": "🔎 همه‌ی فیلدها", "en": "🔎 All fields"},
    "url_unsupported": {
        "fa": "⚠️ این لینک قابل شناسایی نیست. لطفاً لینک arXiv یا DOI ارسال کنید، یا عنوان/نویسنده/کلیدواژه را بنویسید:",
        "en": "⚠️ This link is not recognised. Send an arXiv or DOI link, or type a title/author/keywords:",
    },
    "searching": {"fa": "🔎 جستجو ارسال شد.", "en": "🔎 Search submitted."},
    "header": {
        "fa": "<b>🌍 {field}</b>\n🔎 «{query}»\n📊 {first}–{last} از {total} نتیجه · صفحه {page}/{pages}",
        "en": "<b>🌍 {field}</b>\n🔎 «{query}»\n📊 {first}–{last} of {total} results · page {page}/{pages}",
    },
    "header_unknown_total": {
        "fa": "<b>🌍 {field}</b>\n🔎 «{query}»\n📊 {first}–{last} · صفحه {page}",
        "en": "<b>🌍 {field}</b>\n🔎 «{query}»\n📊 {first}–{last} · Page {page}",
    },
    "search_busy": {"fa": "⏳ لطفاً تا پایان دریافت نتایج صبر کنید.", "en": "⏳ Please wait for the results."},
    "loading_page": {"fa": "⏳ در حال دریافت صفحه…", "en": "⏳ Loading page…"},
    "partial_sources": {"fa": "⚠️ منابع در دسترس نبودند: {sources}", "en": "⚠️ Sources unavailable: {sources}"},
    "source": {"fa": "📚 منبع", "en": "📚 Source"},
    "link": {"fa": "🔗 لینک", "en": "🔗 Link"},
    "authors_more": {"fa": "و دیگران", "en": "et al."},
    "no_results": {
        "fa": "🔎 نتیجه‌ای پیدا نشد. لطفاً عبارت را ساده‌تر یا به انگلیسی بنویسید.",
        "en": "🔎 No results found. Try simpler or English terms.",
    },
    "no_more": {"fa": "🔎 نتیجه‌ی بیشتری وجود ندارد.", "en": "🔎 No more results."},
    "invalid": {
        "fa": "⚠️ عبارت معتبر نیست. حداقل یک حرف یا عدد وارد کنید:",
        "en": "⚠️ Invalid query. Enter at least one letter or digit:",
    },
    "too_long": {
        "fa": "⚠️ عبارت خیلی طولانی است (حداکثر {n} نویسه). لطفاً کوتاه‌تر بنویسید:",
        "en": "⚠️ Query too long (max {n} characters). Please shorten it:",
    },
    "btn_save": {"fa": "🔖 ذخیره", "en": "🔖 Save"},
    "btn_unsave": {"fa": "🗑 حذف از ذخیره‌ها", "en": "🗑 Remove from saved"},
    "saved_ok": {"fa": "✅ در کتابخانه من ذخیره شد", "en": "✅ Saved to My library"},
    "removed_ok": {"fa": "🗑 حذف شد", "en": "🗑 Removed"},
    "saved_title": {"fa": "🌍 منابع خارجی ذخیره‌شده", "en": "🌍 Saved external results"},
    "saved_empty": {"fa": "هنوز چیزی ذخیره نکرده‌اید.", "en": "Nothing saved yet."},
    "saved_back": {"fa": "🔙 بازگشت", "en": "🔙 Back"},
    "saved_gone": {"fa": "این مورد دیگر در ذخیره‌ها نیست.", "en": "This item is no longer saved."},
    "btn_retry": {"fa": "🔄 تلاش دوباره", "en": "🔄 Retry"},
    "err_timeout": {
        "fa": "⚠️ پاسخی از سرویس جستجو نرسید (timeout). لطفاً کمی بعد دوباره تلاش کنید.",
        "en": "⚠️ The search service did not respond in time. Please try again shortly.",
    },
    "err_network": {
        "fa": "⚠️ اتصال به سرویس جستجو برقرار نشد یا سرویس شلوغ است. لطفاً کمی بعد دوباره تلاش کنید.",
        "en": "⚠️ Could not reach the search service, or it is busy. Please try again shortly.",
    },
    "err_response": {
        "fa": "⚠️ سرویس جستجو پاسخ نامعتبری داد. لطفاً دوباره تلاش کنید.",
        "en": "⚠️ The search service returned an invalid response. Please try again.",
    },
    "err_generic": {
        "fa": "⚠️ خطایی در جستجوی خارجی رخ داد. لطفاً دوباره تلاش کنید.",
        "en": "⚠️ Something went wrong with the external search. Please try again.",
    },
    "expired": {
        "fa": "⏳ این جستجو منقضی شده است. لطفاً دوباره جستجو کنید.",
        "en": "⏳ This search has expired. Please search again.",
    },
    "loading_article": {"fa": "⏳ در حال بازیابی مقاله…", "en": "⏳ Recovering the article…"},
    "cancelled": {"fa": "↩️ لغو شد.", "en": "↩️ Cancelled."},
    "new_search": {"fa": "🌍 جستجوی جدید", "en": "🌍 New search"},
    "d_no_abstract": {"fa": "چکیده‌ای موجود نیست.", "en": "No abstract available."},
    "btn_pdf": {"fa": "📥 دانلود", "en": "📥 Download"},
    "btn_request_article": {"fa": "📝 درخواست این مقاله", "en": "📝 Request this article"},
    "request_private": {"fa": "درخواست مقاله فقط در گفتگوی خصوصی ربات امکان‌پذیر است.",
                        "en": "Article requests are available in the bot’s private chat."},
    "request_pdf_available": {"fa": "PDF این مقاله برای دانلود در دسترس است.",
                              "en": "This article already has a downloadable PDF."},
    "btn_back": {"fa": "◀️ بازگشت به نتایج", "en": "◀️ Back to results"},
    "pdf_wait": {"fa": "⏳ در حال دریافت PDF…", "en": "⏳ Fetching the PDF…"},
    "pdf_cooldown": {
        "fa": "⏳ لطفاً {n} ثانیه صبر کنید و دوباره درخواست PDF بدهید.",
        "en": "⏳ Please wait {n} s before requesting another PDF.",
    },
    "pdf_busy": {"fa": "⏳ دریافت این PDF در حال انجام است.", "en": "⏳ This PDF is already being fetched."},
    "pdf_unavailable": {
        "fa": "⚠️ PDF این مقاله در منبع در دسترس نیست.",
        "en": "⚠️ The PDF of this paper is not available at its source.",
    },
    "pdf_too_large": {
        "fa": "⚠️ حجم این PDF بیشتر از حد مجاز ارسال است؛ لطفاً آن را از لینک منبع دریافت کنید.",
        "en": "⚠️ This PDF is larger than the allowed size; please open it from the source link.",
    },
    "pdf_invalid": {
        "fa": "⚠️ فایل دریافتی PDF معتبر نبود، بنابراین ارسال نشد. لطفاً بعداً دوباره تلاش کنید.",
        "en": "⚠️ The downloaded file was not a valid PDF, so it was not sent. Please try again later.",
    },
    "pdf_timeout": {
        "fa": "⚠️ دریافت PDF بیش از حد طول کشید (timeout). لطفاً دوباره تلاش کنید.",
        "en": "⚠️ Fetching the PDF timed out. Please try again.",
    },
    "pdf_network": {
        "fa": "⚠️ اتصال به منبع PDF برقرار نشد یا سرویس شلوغ است. لطفاً کمی بعد دوباره تلاش کنید.",
        "en": "⚠️ Could not reach the PDF source, or it is busy. Please try again shortly.",
    },
    "pdf_send_failed": {
        "fa": "⚠️ PDF دریافت شد ولی ارسال آن در تلگرام ناموفق بود. لطفاً دوباره تلاش کنید.",
        "en": "⚠️ The PDF was fetched but sending it on Telegram failed. Please try again.",
    },
    "pdf_generic": {
        "fa": "⚠️ خطایی در دریافت PDF رخ داد. لطفاً دوباره تلاش کنید.",
        "en": "⚠️ Something went wrong while fetching the PDF. Please try again.",
    },
    "no_free_pdf": {
        "fa": "ℹ️ برای این مورد PDF رایگانی برای ارسال در دسترس نیست؛ از لینک منبع استفاده کنید.",
        "en": "ℹ️ No free PDF is available to send for this item. Use the source link.",
    },
    "unavailable": {
        "fa": "⚠️ جستجوی خارجی در حال حاضر در دسترس نیست.",
        "en": "⚠️ External search is currently unavailable.",
    },
}

# ── module state (persisted when init() gets a store) ───────────────────────────────────────────
_bot = None
_get_lang: Callable = None
_main_keyboard: Callable = None
_cancel_keyboard: Callable = None
_is_menu_label: Callable[[str], bool] = lambda s: False
_manager: Optional[SearchManager] = None
_submit: Callable = None
_on_event: Optional[Callable] = None
_link: Callable = None             # payload -> t.me deep link (tappable result names)
_request_button: Optional[dict] = None
_request_external: Optional[Callable] = None   # opens the existing prefilled request form
_pdf_submit: Callable = None       # separate pool: slow PDF downloads must not starve searches

_menu: set = set()                                    # uids in the search box (source menu + query input)
_sel: Dict[int, set] = {}                             # uid -> chosen providers (empty = all)
_ctx: "OrderedDict[str, tuple]" = OrderedDict()       # token -> (query, field value)
_ctx_lock = threading.Lock()
_ctx_counter = itertools.count(1)
# Per-process random prefix: after a restart, buttons of old messages cannot match another
# user's fresh context (the counter alone would restart at 1).
_BOOT = secrets.token_hex(6)
# (token, page) -> (SearchPage, query, field value); lets details/back work without a new search
_pages: "OrderedDict[tuple, tuple]" = OrderedDict()
_link_items = OrderedDict()  # token:page:index -> SearchResult, durable deep-link fallback
_link_recovery_busy = set()
_streams = OrderedDict()      # token -> persisted upstream cursor + unshown result buffer
_search_busy = set()         # user IDs with a queued/running search
_busy_messages = set()       # (chat_id, message_id) awaiting an edit
_callback_busy = set()       # (chat_id, message_id) currently handling a tap
_busy_tokens = set()         # serialize cursor mutations, even for old duplicate messages
_abandoned = set()           # users who changed menus during a pending search
_pdf_last: Dict[int, float] = {}                    # uid -> time of last accepted PDF request
_clock: Callable[[], float] = time.monotonic
_pdf_busy = set()                                     # (uid, token, page, idx) being fetched


def init(bot, get_lang: Callable, main_keyboard: Callable, cancel_keyboard: Callable,
         is_menu_label: Optional[Callable[[str], bool]] = None,
         manager: Optional[SearchManager] = None, submit: Optional[Callable] = None,
         pdf_submit: Optional[Callable] = None, on_event: Optional[Callable] = None,
         store=None, link: Optional[Callable] = None, request_button: Optional[dict] = None,
         library=None, request_external: Optional[Callable] = None) -> None:
    """Wire the module to the bot (dependency injection avoids importing bot.py)."""
    global _menu, _sel, _ctx, _pages, _link_items, _streams, _link, _request_button, _request_external
    _link = link or (lambda payload: f"https://t.me/PhysisLib_Bot?start={payload}")
    _request_button = request_button
    _request_external = request_external
    global _bot, _get_lang, _main_keyboard, _cancel_keyboard, _is_menu_label, _manager, _submit, _pdf_submit, _on_event
    _bot, _get_lang = bot, get_lang
    _main_keyboard, _cancel_keyboard = main_keyboard, cancel_keyboard
    _is_menu_label = is_menu_label or (lambda s: False)
    _manager = manager
    _on_event = on_event
    _submit = submit or ThreadPoolExecutor(max_workers=4, thread_name_prefix="xs").submit
    _pdf_submit = pdf_submit or (_submit if submit else
                                 ThreadPoolExecutor(max_workers=2, thread_name_prefix="xs-pdf").submit)
    if store is None:        # tests and standalone use: memory only
        _menu, _sel, _ctx, _pages, _link_items, _streams = set(), {}, OrderedDict(), OrderedDict(), OrderedDict(), OrderedDict()
    else:
        _menu = store.PersistentSet("xs_menu")
        _sel = store.PersistentDict("xs_sel", encode=sorted, decode=set)
        _ctx = store.PersistentDict("xs_ctx", decode=tuple)
        # result pages are keyed by (token, page) and hold dataclasses
        _pages = _PageStore(store)
        # Individual title links survive page eviction and restart independently
        # from the bounded page cache.
        _link_items = store.PersistentDict("xs_links", encode=_result_to_json, decode=_result_from_json)
        _streams = store.PersistentDict("xs_streams", encode=_cursor_to_json, decode=_cursor_from_json)
    with _ctx_lock:
        _search_busy.clear()
        _busy_messages.clear()
        _callback_busy.clear()
        _busy_tokens.clear()
        _abandoned.clear()
        _link_recovery_busy.clear()
        _pdf_busy.clear()
        _pdf_last.clear()
    bot.callback_query_handler(func=lambda c: (c.data or "").startswith(PREFIX))(_callback)
    global _library
    _library = library


_library = None
SAVED_PER_PAGE = 8


def _mgr() -> SearchManager:
    global _manager
    with _ctx_lock:
        if _manager is None:
            _manager = build_manager()
        return _manager


def _emit(event: str, user, **extra) -> None:
    """Report a usage event; analytics problems must never affect the user flow."""
    if _on_event is None:
        return
    try:
        _on_event(event, user.id, extra or None)
    except Exception:  # noqa: BLE001
        log.warning("external search: on_event failed (event=%s)", event, exc_info=True)


def _tx(key: str, lang: str, **kw) -> str:
    s = TX[key][lang if lang in ("fa", "en") else "en"]
    return s.format(**kw) if kw else s


def _e(s) -> str:
    return html.escape(str(s), quote=True)


def _source_label(name: str) -> str:
    return PROVIDER_LABELS.get(name, name)


# ── state API used by bot.py ────────────────────────────────────────────────
def clear(uid: int) -> None:
    _menu.discard(uid)
    with _ctx_lock:
        if uid in _search_busy:
            _abandoned.add(uid)


def is_waiting(uid: int) -> bool:
    return uid in _menu


def _providers_of(uid: int):
    names = _names()
    sel = _sel.get(uid)
    return ([n for n in names if n in sel] or names) if sel else names


def _names() -> list:
    try:
        return _mgr().available(Capability.SEARCH)
    except Exception:
        log.exception("external search manager unavailable")
        return []


def _menu_keyboard(lang: str, names, selected) -> types.ReplyKeyboardMarkup:
    """Bottom (reply) keyboard: source toggles and cancel."""
    mk = types.ReplyKeyboardMarkup(resize_keyboard=True)
    toggles = [("✅ " if not selected else "⬜ ") + _tx("all_sources", lang)]
    toggles += [("✅ " if n in selected else "⬜ ") + _source_label(n) for n in names]
    for i in range(0, len(toggles), 3):
        mk.row(*toggles[i:i + 3])
    mk.row(_tx("btn_cancel", lang))
    return mk


def _sources_text(uid: int, lang: str) -> str:
    sel = _providers_of(uid)
    return ", ".join(_source_label(n) for n in sel) if sel else _tx("all_sources", lang)


def _open_menu(chat_id: int, user, lang: str) -> None:
    clear(user.id)
    names = _names()
    if not names:
        _bot.send_message(chat_id, _tx("unavailable", lang), reply_markup=_main_keyboard(user))
        return
    sel = _sel.setdefault(user.id, set())
    sel.intersection_update(names)
    _menu.add(user.id)
    _bot.send_message(chat_id, _tx("pick", lang), parse_mode="HTML",
                      reply_markup=_menu_keyboard(lang, names, sel))


def start(chat_id: int, user) -> None:
    """Entry point from the main-menu button: show the source menu
    (a reply keyboard at the bottom, like the main menu)."""
    _open_menu(chat_id, user, _get_lang(user))


def search_for(chat_id: int, user, query: str) -> None:
    """Search all chosen sources for words the user already typed."""
    text = (query or "").strip()[:MAX_QUERY_LEN]
    names = _names()
    if not names or not any(ch.isalnum() for ch in text) or classify_query(text)[0] == "url":
        start(chat_id, user)
        return
    _run_query(user, _get_lang(user), chat_id, text, names, _sel.setdefault(user.id, set()))


def _menu_text(user, lang: str, chat_id: int, text: str) -> bool:
    """A text message in the search box (always consumed): a source toggle or the query itself."""
    uid = user.id
    names = _names()
    sel = _sel.setdefault(uid, set())
    sel.intersection_update(names)
    if not _MARK.match(text):
        return _run_query(user, lang, chat_id, text, names, sel)
    bare = _MARK.sub("", text).strip()
    if bare == _tx("all_sources", lang):
        sel.clear()
    else:
        name = next((n for n in names if _source_label(n) == bare), None)
        if name is None:
            _bot.send_message(chat_id, _tx("pick_hint", lang), reply_markup=_menu_keyboard(lang, names, sel))
            return True
        sel.symmetric_difference_update({name})
        if sel >= set(names):              # everything ticked == "All"
            sel.clear()
    _sel[uid] = sel                        # save the new choice
    _bot.send_message(chat_id, _tx("sel_now", lang, sources=_e(_sources_text(uid, lang))),
                      parse_mode="HTML", reply_markup=_menu_keyboard(lang, names, sel))
    return True


def _effective_field(query: str, field: SearchField) -> SearchField:
    """What the smart search detected (for labels and analytics); other fields stay as chosen."""
    if field != SearchField.AUTO:
        return field
    return {"doi": SearchField.DOI, "arxiv": SearchField.ID}.get(classify_query(query)[0], SearchField.AUTO)


def _run_query(user, lang: str, chat_id: int, text: str, names, sel) -> bool:
    def reject(key, **kw):
        _bot.send_message(chat_id, _tx(key, lang, **kw), reply_markup=_menu_keyboard(lang, names, sel))
        return True
    if len(text) > MAX_QUERY_LEN:
        return reject("too_long", n=MAX_QUERY_LEN)
    if not any(ch.isalnum() for ch in text):
        return reject("invalid")
    if classify_query(text)[0] == "url":
        return reject("url_unsupported")
    uid = user.id
    with _ctx_lock:
        busy = uid in _search_busy
    if busy:
        return reject("search_busy")
    _menu.add(uid)          # stay in search mode until Cancel or another menu button
    field = SearchField.AUTO
    _emit("ext_search_submitted", user, field=_effective_field(text, field).value)
    providers = _providers_of(uid)
    token = _ctx_put(text, field, providers)
    # Keep the source keyboard. Telegram cannot edit a message carrying a reply
    # keyboard into an inline results message, so results are sent separately.
    placeholder = _bot.send_message(chat_id, _tx("searching", lang),
                                    reply_markup=_menu_keyboard(lang, names, sel))
    _queue_search(chat_id, user, token, text, field, 1, placeholder.message_id, True, providers)
    return True


def handle_text(message) -> bool:
    """Called by bot.py's text handler. Returns True if the message was consumed."""
    user = message.from_user
    uid = user.id
    if uid not in _menu:
        return False
    text = (message.text or "").strip()
    lang = _get_lang(user)
    chat_id = message.chat.id
    if text in CANCEL_LABELS:
        clear(uid)
        _bot.send_message(chat_id, _tx("cancelled", lang), reply_markup=_main_keyboard(user))
        return True
    if _is_menu_label(text):
        clear(uid)           # another menu button: leave this flow, let bot.py handle it
        return False
    return _menu_text(user, lang, chat_id, text)


# ── callbacks ───────────────────────────────────────────────────────────────
def _callback(c) -> None:
    message = getattr(c, "message", None)
    if message is None:
        _bot.answer_callback_query(c.id, _tx("expired", _get_lang(c.from_user)), show_alert=True)
        return
    key = (message.chat.id, message.message_id)
    with _ctx_lock:
        busy = key in _callback_busy
        if not busy:
            _callback_busy.add(key)
    if busy:
        _bot.answer_callback_query(c.id, _tx("search_busy", _get_lang(c.from_user)))
        return
    try:
        _handle_callback(c)
    finally:
        with _ctx_lock:
            _callback_busy.discard(key)


def _handle_callback(c) -> None:
    user = c.from_user
    lang = _get_lang(user)
    parts = (c.data or "").split(":")
    try:
        action = parts[1]
        if action not in ("n", "new"):
            key = (c.message.chat.id, c.message.message_id)
            with _ctx_lock:
                busy = key in _busy_messages
            if busy:
                _bot.answer_callback_query(c.id, _tx("search_busy", lang))
                return
        if action == "p" and len(parts) == 4:
            page = int(parts[3])
            ctx = _ctx_get(parts[2])
            if page < 1:
                raise ValueError("bad page")
            if ctx is None:
                _bot.answer_callback_query(c.id, _tx("expired", lang), show_alert=True)
                return
            entry = _pages_get(parts[2], page)
            if entry is not None:
                # A visited page is immutable and needs no request or worker queue.
                _bot.answer_callback_query(c.id)
                pg, query, field = entry
                _show(c.message.chat.id, c.message.message_id,
                      format_page(pg, query, SearchField(field), lang, parts[2]),
                      _page_markup(parts[2], pg, lang, query, SearchField(field)))
                return
            with _ctx_lock:
                stream = _streams.get(parts[2])
                busy = parts[2] in _busy_tokens
            if busy:
                _bot.answer_callback_query(c.id, _tx("search_busy", lang))
                return
            if stream is None or page < stream.next_page:
                # An evicted or pre-upgrade cursor cannot reproduce old indices.
                _bot.answer_callback_query(c.id, _tx("expired", lang), show_alert=True)
                return
            if page != stream.next_page or not (stream.pending or any((stream.next_pages or {}).values())):
                _bot.answer_callback_query(c.id, _tx("no_more", lang))
                return
            _queue_search(c.message.chat.id, user, parts[2], ctx[0], SearchField(ctx[1]),
                          page, c.message.message_id, False, ctx[2], callback=c)
        elif action in ("d", "f", "q") and len(parts) == 5:
            page, idx = int(parts[3]), int(parts[4])
            entry = _pages_get(parts[2], page)
            if entry is None:
                _bot.answer_callback_query(c.id, _tx("expired", lang), show_alert=True)
                return
            if not 0 <= idx < len(entry[0].results):
                raise ValueError("bad index")
            r = entry[0].results[idx]
            if action == "d":
                _bot.answer_callback_query(c.id)
                _emit("ext_details_viewed", user, source=r.source)
                _show(c.message.chat.id, c.message.message_id, format_details(r, lang),
                      _details_markup(parts[2], page, idx, r, lang, user.id))
            elif action == "q":
                _request_article(c, user, lang, r)
            else:
                _start_pdf(c, user, lang, parts[2], page, idx, r)
        elif action == "s" and len(parts) == 6 and parts[5] in ("0", "1") and _library is not None:
            page, idx = int(parts[3]), int(parts[4])
            entry = _pages_get(parts[2], page)
            if entry is None:
                _bot.answer_callback_query(c.id, _tx("expired", lang), show_alert=True)
                return
            if not 0 <= idx < len(entry[0].results):
                raise ValueError("bad index")
            r = entry[0].results[idx]
            # Explicit state, not a toggle: a double tap cannot undo a save.
            if parts[5] == "1":
                _library.save_external(user.id, _item_key(r), _result_to_json(r))
            else:
                _library.remove_external(user.id, _item_key(r))
            _bot.answer_callback_query(c.id, _tx("saved_ok" if parts[5] == "1" else "removed_ok", lang))
            mk = _details_markup(parts[2], page, idx, r, lang, user.id)
            old = getattr(c.message, "reply_markup", None)
            if old and any(b.callback_data == f"{PREFIX}close" for row in old.keyboard for b in row):
                _closable(mk)
            _show(c.message.chat.id, c.message.message_id, format_details(r, lang), mk)
        elif action in ("sl", "sd", "sx", "sf", "sq") and len(parts) == 3 and _library is not None:
            _saved_callback(c, user, lang, action, int(parts[2]))
        elif action == "b" and len(parts) == 4:
            page = int(parts[3])
            entry = _pages_get(parts[2], page)
            if entry is None:
                _bot.answer_callback_query(c.id, _tx("expired", lang), show_alert=True)
                return
            _bot.answer_callback_query(c.id)
            pg, query, field = entry
            _show(c.message.chat.id, c.message.message_id,
                  format_page(pg, query, SearchField(field), lang, parts[2]),
                  _page_markup(parts[2], pg, lang, query, SearchField(field)))
        elif action == "r" and len(parts) == 4 and parts[3] in ("t", "a", "x"):
            ctx = _ctx_get(parts[2])
            if ctx is None:
                _bot.answer_callback_query(c.id, _tx("expired", lang), show_alert=True)
                return
            field = {"t": SearchField.TITLE, "a": SearchField.AUTHOR, "x": SearchField.AUTO}[parts[3]]
            with _ctx_lock:
                busy = user.id in _search_busy
            if busy:
                _bot.answer_callback_query(c.id, _tx("search_busy", lang))
                return
            _emit("ext_search_submitted", user, field=_effective_field(ctx[0], field).value)
            tok = _ctx_put(ctx[0], field, ctx[2])
            _queue_search(c.message.chat.id, user, tok, ctx[0], field, 1,
                          c.message.message_id, True, ctx[2], callback=c)
        elif action == "close":
            _bot.answer_callback_query(c.id)
            _bot.delete_message(c.message.chat.id, c.message.message_id)
        elif action == "n":
            _bot.answer_callback_query(c.id)
        elif action == "new":
            _bot.answer_callback_query(c.id)
            start(c.message.chat.id, user)
        else:
            raise ValueError("unknown action")
    except (ValueError, IndexError, AttributeError):
        _bot.answer_callback_query(c.id)


# ── saved results (My library) ──────────────────────────────────────────────
def _item_key(r) -> str:
    return f"{r.source}:{r.identifier or r.doi or r.landing_page_url or r.title}"


def _result_to_json(r) -> str:
    data = asdict(r)
    data["published"] = r.published.isoformat() if r.published else None
    data["access_status"] = r.access_status.value
    return json.dumps(data)


def _result_from_json(raw: str) -> SearchResult:
    data = json.loads(raw)
    data["published"] = date.fromisoformat(data["published"]) if data["published"] else None
    data["access_status"] = AccessStatus(data["access_status"])
    return SearchResult(**data)


def _saved_list(user, lang: str, page: int):
    rows = _library.get_external_saved(user.id)
    pages = max(1, math.ceil(len(rows) / SAVED_PER_PAGE))
    page = min(max(page, 0), pages - 1)
    mk = types.InlineKeyboardMarkup()
    for row in rows[page * SAVED_PER_PAGE:(page + 1) * SAVED_PER_PAGE]:
        title = _result_from_json(row["data"]).title
        mk.add(types.InlineKeyboardButton(_short(title, 60), callback_data=f"{PREFIX}sd:{row['id']}"))
    nav = []
    if page > 0:
        nav.append(types.InlineKeyboardButton("◀️", callback_data=f"{PREFIX}sl:{page - 1}"))
    if page < pages - 1:
        nav.append(types.InlineKeyboardButton("▶️", callback_data=f"{PREFIX}sl:{page + 1}"))
    if nav:
        mk.row(*nav)
    mk.add(types.InlineKeyboardButton(_tx("saved_back", lang), callback_data="ml:home"))
    text = f"<b>{_tx('saved_title', lang)}</b> ({len(rows)})"
    return (text if rows else f"{text}\n\n{_tx('saved_empty', lang)}"), mk


def _saved_callback(c, user, lang: str, action: str, number: int) -> None:
    chat_id, mid = c.message.chat.id, c.message.message_id
    if chat_id != user.id:      # a saved list is personal
        _bot.answer_callback_query(c.id)
        return
    if action == "sl":
        clear(user.id)
        _bot.answer_callback_query(c.id)
        _show(chat_id, mid, *_saved_list(user, lang, number))
        return
    # Looked up among this user's rows only.
    row = next((x for x in _library.get_external_saved(user.id) if x["id"] == number), None)
    if row is None:
        _bot.answer_callback_query(c.id, _tx("saved_gone", lang), show_alert=True)
        return
    r = _result_from_json(row["data"])
    if action == "sf":
        _start_pdf(c, user, lang, "saved", number, 0, r)
    elif action == "sq":
        _request_article(c, user, lang, r)
    elif action == "sx":
        _library.remove_external(user.id, row["item_key"])
        _bot.answer_callback_query(c.id, _tx("removed_ok", lang))
        _show(chat_id, mid, *_saved_list(user, lang, 0))
    else:
        _bot.answer_callback_query(c.id)
        mk = types.InlineKeyboardMarkup()
        if _has_pdf(r):
            mk.add(types.InlineKeyboardButton(_tx("btn_pdf", lang), callback_data=f"{PREFIX}sf:{number}"))
        elif _request_external is not None:
            mk.add(types.InlineKeyboardButton(_tx("btn_request_article", lang), callback_data=f"{PREFIX}sq:{number}"))
        mk.add(types.InlineKeyboardButton(_tx("btn_unsave", lang), callback_data=f"{PREFIX}sx:{number}"))
        mk.add(types.InlineKeyboardButton(_tx("saved_back", lang), callback_data=f"{PREFIX}sl:0"))
        _show(chat_id, mid, format_details(r, lang), mk)


def _cursor_to_json(cursor):
    data = asdict(cursor)
    data["seen"] = sorted(cursor.seen)
    for r in data["pending"]:
        r["published"] = r["published"].isoformat() if r["published"] else None
    return data


def _cursor_from_json(raw):
    data = dict(raw)
    data["seen"] = set(data["seen"])
    pending = []
    for r in data["pending"]:
        r = dict(r)
        r["published"] = date.fromisoformat(r["published"]) if r["published"] else None
        r["access_status"] = AccessStatus(r["access_status"])
        pending.append(SearchResult(**r))
    data["pending"] = pending
    return SearchCursor(**data)


def _page_to_json(entry):
    page, query, field = entry
    data = asdict(page)
    for r in data["results"]:
        r["published"] = r["published"].isoformat() if r["published"] else None
    return [data, query, field]


def _page_from_json(raw):
    data, query, field = raw
    results = []
    for r in data["results"]:
        r["published"] = date.fromisoformat(r["published"]) if r["published"] else None
        r["access_status"] = AccessStatus(r["access_status"])
        results.append(SearchResult(**r))
    return SearchPage(**{**data, "results": results}), query, field


class _PageStore:
    """(token, page) -> entry, saved under the string key "token:page"."""

    def __init__(self, store):
        self._d = store.PersistentDict("xs_pages", encode=_page_to_json, decode=_page_from_json)

    def __setitem__(self, key, value):
        self._d[f"{key[0]}:{key[1]}"] = value

    def get(self, key):
        return self._d.get(f"{key[0]}:{key[1]}")

    def move_to_end(self, key):
        pass                                # assigning already moved it to the end on disk

    def popitem(self, last=False):
        return self._d.popitem(last=last)

    def __len__(self):
        return len(self._d)


def _ctx_put(query: str, field: SearchField, providers=None) -> str:
    with _ctx_lock:
        tok = _BOOT + format(next(_ctx_counter), "x")
        while tok in _ctx:
            tok = _BOOT + format(next(_ctx_counter), "x")
        _ctx[tok] = (query, field.value, providers)
        while len(_ctx) > CTX_MAX:
            old, _ = _ctx.popitem(last=False)
            _streams.pop(old, None)
        return tok


def _pages_put(token: str, page: SearchPage, query: str, field: SearchField) -> None:
    with _ctx_lock:
        _pages[(token, page.page)] = (page, query, field.value)
        for idx, result in enumerate(page.results):
            _link_items[f"{token}:{page.page}:{idx}"] = result
        _pages.move_to_end((token, page.page))
        while len(_pages) > PAGES_MAX:
            _pages.popitem(last=False)


def _pages_get(token: str, page: int):
    with _ctx_lock:
        return _pages.get((token, page))


def _ctx_get(token: str):
    with _ctx_lock:
        return _ctx.get(token)


def _recover_link(chat_id: int, user, token: str, page: int, idx: int) -> None:
    """Recover a missing old deep-link record without blocking the Telegram handler."""
    key = f"{token}:{page}:{idx}"
    with _ctx_lock:
        if key in _link_recovery_busy:
            return
        _link_recovery_busy.add(key)
        ctx = _ctx.get(token)
    lang = _get_lang(user)
    if not ctx:
        with _ctx_lock:
            _link_recovery_busy.discard(key)
        try:
            _bot.send_message(chat_id, _tx("expired", lang))
        except Exception:
            log.exception("could not report an expired external-search link")
        return
    try:
        status = _bot.send_message(chat_id, _tx("loading_article", lang))
    except Exception:
        with _ctx_lock:
            _link_recovery_busy.discard(key)
        log.exception("could not send external-search recovery status")
        return

    def recover():
        try:
            query, field_value, providers = ctx
            page_result = asyncio.run(_mgr().search(
                query, SearchField(field_value), page, PAGE_SIZE, providers=providers))
            if not 0 <= idx < len(page_result.results):
                raise LookupError("result no longer exists")
            _pages_put(token, page_result, query, SearchField(field_value))
            result = page_result.results[idx]
            _emit("ext_details_viewed", user, source=result.source)
            markup = _details_markup(token, page, idx, result, lang,
                                     user.id if chat_id == user.id else None)
            _closable(markup)
            _bot.send_message(chat_id, format_details(result, lang), parse_mode="HTML",
                              disable_web_page_preview=True, reply_markup=markup)
            try:
                _bot.delete_message(chat_id, status.message_id)
            except Exception:
                pass
        except Exception:
            log.exception("external search deep link recovery failed")
            try:
                _bot.edit_message_text(_tx("expired", lang), chat_id=chat_id,
                                       message_id=status.message_id)
            except Exception:
                try:
                    _bot.send_message(chat_id, _tx("expired", lang))
                except Exception:
                    log.exception("could not report failed external-search recovery")
        finally:
            with _ctx_lock:
                _link_recovery_busy.discard(key)

    try:
        _submit(recover)
    except Exception:
        with _ctx_lock:
            _link_recovery_busy.discard(key)
        log.exception("could not queue deep link recovery")
        try:
            _bot.send_message(chat_id, _tx("expired", lang))
        except Exception:
            log.exception("could not report queued recovery failure")


# ── search job (runs in worker thread; never blocks telebot handlers) ──────
def _queue_search(chat_id, user, token, query, field, page, message_id, is_new,
                  providers, callback=None):
    key = (chat_id, message_id)
    lang = _get_lang(user)
    with _ctx_lock:
        busy = user.id in _search_busy or token in _busy_tokens or key in _busy_messages
        if not busy:
            _search_busy.add(user.id)
            _abandoned.discard(user.id)
            _busy_tokens.add(token)
            _busy_messages.add(key)
    if busy:
        if callback:
            _bot.answer_callback_query(callback.id, _tx("search_busy", lang))
        else:
            _bot.send_message(chat_id, _tx("search_busy", lang))
        return
    def release():
        with _ctx_lock:
            _search_busy.discard(user.id)
            _abandoned.discard(user.id)
            _busy_tokens.discard(token)
            _busy_messages.discard(key)
    def job():
        try:
            _search_job(chat_id, user, token, query, field, page, message_id, is_new, providers,
                        initial=is_new and callback is None)
        except Exception:
            log.exception("external search: unexpected worker failure")
            try:
                _bot.send_message(chat_id, _tx("err_generic", lang))
            except Exception:
                log.exception("external search: could not report worker failure")
        finally:
            release()
    try:
        with _ctx_lock:
            stream = _streams.get(token)
            buffered = stream is not None and (len(stream.pending) >= PAGE_SIZE or
                                                 not any((stream.next_pages or {}).values()))
        if callback:
            _bot.answer_callback_query(callback.id, None if buffered else _tx("loading_page", lang))
        if buffered:
            job()        # no API call; don't wait behind other slow provider requests
        else:
            _submit(job)
    except Exception:
        release()
        log.exception("external search: could not submit job")
        _bot.send_message(chat_id, _tx("err_generic", lang))


def _search_job(chat_id: int, user, token: str, query: str, field: SearchField,
                page: int, message_id: int, is_new: bool, providers=None, *, initial: bool = False) -> None:
    lang = _get_lang(user)
    with _ctx_lock:
        cursor = _streams.get(token)
    if cursor is None:
        if page != 1:    # never recompute a previously displayed page
            _bot.send_message(chat_id, _tx("expired", lang))
            return
        cursor = SearchCursor()
    try:
        result = asyncio.run(_mgr().search(query, field, page, PAGE_SIZE, providers=providers, cursor=cursor))
    except Exception as exc:  # noqa: BLE001 - every failure becomes a user message
        _report_error(chat_id, user, lang, exc, message_id, _effective_field(query, field), is_new, initial=initial,
                      retry=token if page == 1 and cursor.next_pages else None)
        return
    finally:
        # Even a failed refill may have scanned duplicates. Keep its progress;
        # never restart upstream offsets or overwrite a displayed result page.
        with _ctx_lock:
            if token in _ctx:
                _streams[token] = cursor
    try:
        if is_new:
            _emit("ext_search_no_results" if result.is_empty else "ext_search_completed", user,
                  field=_effective_field(query, field).value, **({} if result.is_empty else {"result_count": result.total or len(result.results)}))
        if result.is_empty:
            if page == 1:
                notice = _tx("no_results", lang)
                if result.errors:
                    notice += "\n" + _partial_notice(result, lang)
                _show(chat_id, message_id, notice, _new_search_markup(lang, token, field), new_message=initial)
            else:
                # The remaining upstream matches may all have been duplicates.
                # Remove the dead Next button without changing the prior IDs.
                previous = _pages_get(token, page - 1)
                if previous is not None:
                    pg, old_query, old_field = previous
                    pg.has_next = False
                    pg.total = result.total
                    pg.errors = result.errors
                    _pages_put(token, pg, old_query, SearchField(old_field))
                    _show(chat_id, message_id, format_page(pg, old_query, SearchField(old_field), lang, token),
                          _page_markup(token, pg, lang, old_query, SearchField(old_field)))
                else:
                    _bot.send_message(chat_id, _tx("no_more", lang))
            return
        _pages_put(token, result, query, field)
        text = format_page(result, query, field, lang, token)
        _show(chat_id, message_id, text, _page_markup(token, result, lang, query, field), new_message=initial)
    except Exception:
        log.exception("external search: failed to display results")
        _bot.send_message(chat_id, _tx("err_generic", lang))


def _show(chat_id: int, message_id: int, text: str, markup, *, new_message: bool = False) -> None:
    """Only edit inline result messages, not the initial reply-keyboard status."""
    if new_message:
        _bot.send_message(chat_id, text, parse_mode="HTML",
                          disable_web_page_preview=True, reply_markup=markup)
        return
    try:
        _bot.edit_message_text(text, chat_id, message_id, parse_mode="HTML",
                               disable_web_page_preview=True, reply_markup=markup)
    except Exception as e:  # noqa: BLE001
        if "message is not modified" in str(e):
            return
        log.warning("edit failed (%s); sending a new message", e)
        _bot.send_message(chat_id, text, parse_mode="HTML",
                          disable_web_page_preview=True, reply_markup=markup)


def _report_error(chat_id, user, lang, exc, message_id, field, is_new, *, initial=False, retry=None) -> None:
    errs = list(exc.errors.values()) if isinstance(exc, SearchFailedError) else [exc]
    if any(isinstance(x, InvalidQueryError) for x in errs):
        key = "invalid"
    elif any(isinstance(x, ProviderTimeout) for x in errs):
        key = "err_timeout"
    elif any(isinstance(x, ProviderNetworkError) for x in errs):
        key = "err_network"
    elif any(isinstance(x, ProviderResponseError) for x in errs):
        key = "err_response"
    else:
        key = "err_generic"
    if key != "invalid":    # bad input is not a technical error
        _emit("ext_search_error", user, field=field.value, kind=key, paged=not is_new)
    if key == "err_generic" and not isinstance(exc, SearchFailedError):
        log.error("external search failed unexpectedly", exc_info=exc)
    else:
        log.warning("external search failed: %s", exc)
    if key == "invalid":
        with _ctx_lock:
            abandoned = user.id in _abandoned
        if initial and not abandoned:   # let the user retype, unless they moved elsewhere
            try:
                _bot.delete_message(chat_id, message_id)
            except Exception:  # noqa: BLE001
                pass
            _menu.add(user.id)        # back to the search box so the user can retype
            _bot.send_message(chat_id, _tx("invalid", lang),
                              reply_markup=_menu_keyboard(lang, _names(), _sel.setdefault(user.id, set())))
        else:
            _bot.send_message(chat_id, _tx("invalid", lang))
        return
    markup = _new_search_markup(lang) if initial or retry else None
    if retry:        # no first page yet: resume this search from its saved cursor
        markup.add(types.InlineKeyboardButton(_tx("btn_retry", lang), callback_data=f"{PREFIX}p:{retry}:1"))
    if initial:      # initial query: offer a fresh search
        _show(chat_id, message_id, _tx(key, lang), markup, new_message=True)
    else:            # pagination/refinement failure: keep existing results and buttons
        _bot.send_message(chat_id, _tx(key, lang), reply_markup=markup)


# ── formatting ──────────────────────────────────────────────────────────────
def _new_search_markup(lang: str, token: Optional[str] = None,
                       field: Optional[SearchField] = None) -> types.InlineKeyboardMarkup:
    mk = types.InlineKeyboardMarkup()
    if token and field in (SearchField.TITLE, SearchField.AUTHOR):     # offer to widen a restricted search
        mk.add(types.InlineKeyboardButton(_tx("btn_widen", lang), callback_data=f"{PREFIX}r:{token}:x"))
    mk.add(types.InlineKeyboardButton(_tx("new_search", lang), callback_data=f"{PREFIX}new"))
    if token and _request_button:
        mk.add(types.InlineKeyboardButton(_request_button[lang], callback_data="rq:new"))
    return mk


def _page_markup(token: str, page: SearchPage, lang: str, query: str = "",
                 field: SearchField = SearchField.AUTO) -> types.InlineKeyboardMarkup:
    mk = types.InlineKeyboardMarkup()
    pages = max(page.page, math.ceil(page.total / page.page_size)) if page.total is not None else None
    if page.has_next and pages is not None and pages <= page.page:
        pages = None
    row = []
    if page.page > 1:
        row.append(types.InlineKeyboardButton("◀️", callback_data=f"{PREFIX}p:{token}:{page.page - 1}"))
    row.append(types.InlineKeyboardButton(f"{page.page}/{pages}" if pages else str(page.page),
                                          callback_data=f"{PREFIX}n"))
    if page.has_next:
        row.append(types.InlineKeyboardButton("▶️", callback_data=f"{PREFIX}p:{token}:{page.page + 1}"))
    mk.row(*row)
    if field in (SearchField.TITLE, SearchField.AUTHOR):
        mk.add(types.InlineKeyboardButton(_tx("btn_widen", lang), callback_data=f"{PREFIX}r:{token}:x"))
    elif field == SearchField.AUTO and classify_query(query)[0] == "text":   # not for DOI / arXiv id
        mk.row(types.InlineKeyboardButton(_tx("btn_only_title", lang), callback_data=f"{PREFIX}r:{token}:t"),
               types.InlineKeyboardButton(_tx("btn_only_author", lang), callback_data=f"{PREFIX}r:{token}:a"))
    mk.add(types.InlineKeyboardButton(_tx("new_search", lang), callback_data=f"{PREFIX}new"))
    if _request_button:
        mk.add(types.InlineKeyboardButton(_request_button[lang], callback_data="rq:new"))
    return mk


def _has_pdf(r) -> bool:
    return bool(r.pdf_url) and r.access_status != AccessStatus.CLOSED


def _request_article(c, user, lang: str, r) -> None:
    """Start the existing prefilled request flow for a result without a PDF."""
    chat = c.message.chat
    if chat.id != user.id or getattr(chat, "type", "private") != "private":
        _bot.answer_callback_query(c.id, _tx("request_private", lang), show_alert=True)
        return
    if _request_external is None:
        _bot.answer_callback_query(c.id, _tx("expired", lang), show_alert=True)
        return
    if _has_pdf(r):
        _bot.answer_callback_query(c.id, _tx("request_pdf_available", lang), show_alert=True)
        return
    _bot.answer_callback_query(c.id)
    _request_external(chat.id, user, r, _source_label(r.source))


def _details_markup(token: str, page: int, idx: int, r, lang: str, uid=None) -> types.InlineKeyboardMarkup:
    mk = types.InlineKeyboardMarkup()
    if _has_pdf(r):
        mk.add(types.InlineKeyboardButton(_tx("btn_pdf", lang), callback_data=f"{PREFIX}f:{token}:{page}:{idx}"))
    elif _request_external is not None and uid is not None:
        mk.add(types.InlineKeyboardButton(_tx("btn_request_article", lang),
                                          callback_data=f"{PREFIX}q:{token}:{page}:{idx}"))
    if _library is not None and uid is not None:
        saved = _library.is_external_saved(uid, _item_key(r))
        mk.add(types.InlineKeyboardButton(_tx("btn_unsave" if saved else "btn_save", lang),
                                          callback_data=f"{PREFIX}s:{token}:{page}:{idx}:{0 if saved else 1}"))
    mk.add(types.InlineKeyboardButton(_tx("btn_back", lang), callback_data=f"{PREFIX}b:{token}:{page}"))
    mk.add(types.InlineKeyboardButton(_tx("new_search", lang), callback_data=f"{PREFIX}new"))
    return mk


def _card_head(r, lang: str, max_authors: int, author_len: int) -> str:
    lines = [f"📄 <b>{_e(_short(r.title, 300))}</b>"]
    if r.authors:
        names = ", ".join(_e(_short(a, author_len)) for a in r.authors[:max_authors])
        if len(r.authors) > max_authors:
            names += " " + _tx("authors_more", lang)
        lines.append(f"✍ <i>{names}</i>")
    if r.journal:
        lines.append(f"📰 {_e(_short(r.journal, 150))}")
    if _date_text(r):
        lines.append(f"📅 {_date_text(r)}")
    if r.doi:
        lines.append(f"🔗 DOI: <code>{_e(_short(r.doi, 100))}</code>")
    if r.identifier:
        lines.append(f"🔖 <code>{_e(_short(r.identifier, 100))}</code>")
    lines.append(_source_line(r, lang))
    return "\n".join(lines)


def _with_abstract(head: str, abstract: str, limit: int) -> str:
    """Add as much of the abstract as fits, cut at a sentence or word."""
    budget = min(ABSTRACT_MAX, limit - len(head) - 4)
    while abstract and budget > 20:
        text = f"{head}\n\n📝 {_e(truncate_description(abstract, budget))}"
        if len(text) <= limit:
            return text
        budget = int(budget * 0.85)         # escaping made it longer
    return head


def format_details(r, lang: str) -> str:
    """The card (HTML, <= SAFE_LEN)."""
    note = "" if _has_pdf(r) else "\n\n" + _tx("no_free_pdf", lang)
    limit = SAFE_LEN - len(note)
    for authors in (DETAIL_AUTHORS_MAX, 6, 3, 1):
        head = _card_head(r, lang, authors, 45)
        if len(head) <= limit - 100:
            break
    else:
        head = f"📄 <b>{_e(_short(r.title, 150))}</b>\n{_e(_short(_source_label(r.source), 30))}"
    if not r.abstract:
        return f"{head}\n\n📝 {_tx('d_no_abstract', lang)}{note}"
    return _with_abstract(head, r.abstract, limit) + note


def _date_text(r) -> Optional[str]:
    """Full date when known, otherwise just the year (e.g. NASA ADS gives month precision)."""
    if r.published:
        return r.published.isoformat()
    return str(r.publication_year) if r.publication_year else None


def _short(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _source_url(r) -> Optional[str]:
    """The record's own page at arXiv, Zenodo, HAL, ADS…; DOI or PDF link as fallbacks."""
    return r.landing_page_url or (f"https://doi.org/{r.doi}" if r.doi else None) or r.pdf_url


def _source_line(r, lang: str) -> str:
    line = f"{_tx('source', lang)}: {_e(_source_label(r.source))}"
    url = _source_url(r)
    if url and len(url) <= 600:       # a longer one would not fit a caption
        line += f' · <a href="{_e(url)}">{_tx("link", lang)}</a>'
    return line


def _format_item(i: int, r, lang: str, compact: bool, url: Optional[str] = None) -> str:
    """Same shape as a local list entry; the name opens the card."""
    title = _e(_short(r.title, 160))
    url = url or _source_url(r)
    head = f'<b><a href="{_e(url)}">{title}</a></b>' if url else f"<b>{title}</b>"
    lines = [f"{i}. 📄 {head}"]
    if r.authors and not compact:
        names = ", ".join(_e(_short(a, 40)) for a in r.authors[:3])
        if len(r.authors) > 3:
            names += " " + _tx("authors_more", lang)
        lines.append(f"👤 <i>{names}</i>")
    meta = []
    if _date_text(r):
        meta.append(f"📅 {_date_text(r)}")
    if r.identifier:
        meta.append(f"🆔 <code>{_e(r.identifier)}</code>")
    if meta:
        lines.append(" · ".join(meta))
    lines.append(_source_line(r, lang) + (" · 📥 PDF" if _has_pdf(r) else ""))
    return "\n".join(lines)


def _partial_notice(page: SearchPage, lang: str) -> str:
    sources = ", ".join(_e(_short(_source_label(n), 25)) for n in page.errors)
    return _tx("partial_sources", lang, sources=sources)


def format_page(page: SearchPage, query: str, field: SearchField, lang: str,
                token: Optional[str] = None) -> str:
    field_label = FIELD_LABELS[_effective_field(query, SearchField(field))][lang]
    q = _e(_short(query, 100))
    first, last = page.start + 1, page.start + len(page.results)
    pages = math.ceil(page.total / page.page_size) if page.total else 0
    if page.total and last <= page.total and (not page.has_next or pages > page.page):
        header = _tx("header", lang, field=field_label, query=q, first=first,
                     last=last, total=page.total, page=page.page, pages=pages)
    else:
        header = _tx("header_unknown_total", lang, field=field_label, query=q,
                     page=page.page, first=first, last=last)
    if page.errors:
        header += "\n" + _partial_notice(page, lang)
    links = [_link(f"xs_{token}_{page.page}_{i}") if token else None for i in range(len(page.results))]
    for compact in (False, True):
        body = "\n\n".join(
            _format_item(page.start + i + 1, r, lang, compact, links[i])
            for i, r in enumerate(page.results))
        text = header + "\n\n" + body
        if len(text) <= SAFE_LEN:
            return text
    # Allocate equal space per item. Keep every detail link, even when titles,
    # author names, provider URLs or identifiers are unusually long. Build
    # valid HTML rather than slicing the serialized string mid-tag/entity.
    lines = []
    budget = (SAFE_LEN - len(header) - 2) // max(1, len(page.results)) - 2
    for i, r in enumerate(page.results):
        url = links[i] or _source_url(r)
        href = f'<a href="{_e(url)}">' if url and len(_e(url)) <= 200 else ""
        tail = "</a>" if href else ""
        suffix = " · " + _e(_short(_source_label(r.source), 20))
        prefix = f"{page.start + i + 1}. 📄 <b>{href}"
        end = f"{tail}</b>{suffix}"
        title_budget = max(1, budget - len(prefix) - len(end))
        limit = min(160, title_budget)
        title = _e(_short(r.title, limit))
        while len(title) > title_budget and limit > 1:
            limit -= 1
            title = _e(_short(r.title, limit))
        lines.append(prefix + title + end)
    return header + "\n\n" + "\n\n".join(lines)


def _closable(mk):
    """A card opened from a title link sits under its list: "close" instead of "back"."""
    for row in mk.keyboard:
        for i, b in enumerate(row):
            if b.callback_data.startswith(f"{PREFIX}b:"):
                row[i] = types.InlineKeyboardButton("✖️", callback_data=f"{PREFIX}close")
    return mk


def open_link(chat_id: int, user, payload: str) -> None:
    """Open a result-name deep link and recover safely when its cache is missing."""
    lang = _get_lang(user)
    token = None
    page = idx = None
    try:
        parts = (payload or "").split("_")
        if len(parts) != 4 or parts[0] != "xs":
            raise ValueError("invalid external-search payload")
        token = parts[1]
        page, idx = int(parts[2]), int(parts[3])
        if not token or page < 1 or idx < 0:
            raise ValueError("invalid external-search coordinates")
    except (ValueError, TypeError, AttributeError):
        try:
            _bot.send_message(chat_id, _tx("expired", lang))
        except Exception:
            log.exception("could not report malformed external-search link")
        return

    try:
        entry = _pages_get(token, page)
        r = entry[0].results[idx] if entry and idx < len(entry[0].results) else None
        if r is None:
            with _ctx_lock:
                r = _link_items.get(f"{token}:{page}:{idx}")
    except Exception:
        log.exception("external-search link lookup failed")
        r = None

    if r is None:
        _recover_link(chat_id, user, token, page, idx)
        return
    try:
        _emit("ext_details_viewed", user, source=r.source)
        mk = _details_markup(token, page, idx, r, lang, user.id if chat_id == user.id else None)
        _closable(mk)
        _bot.send_message(chat_id, format_details(r, lang), parse_mode="HTML",
                          disable_web_page_preview=True, reply_markup=mk)
    except Exception:
        log.exception("external-search article card failed")
        try:
            _bot.send_message(chat_id, _tx("expired", lang))
        except Exception:
            log.exception("could not report external-search card failure")


# ── PDF sending ─────────────────────────────────────────────────────────────
def _start_pdf(c, user, lang: str, token: str, page: int, idx: int, r) -> None:
    chat_id = c.message.chat.id
    if not _has_pdf(r):
        _bot.answer_callback_query(c.id, _tx("pdf_unavailable", lang), show_alert=True)
        return
    key = (user.id, token, page, idx)
    with _ctx_lock:
        now = _clock()
        wait = xs_config.PDF_USER_COOLDOWN - (now - _pdf_last.get(user.id, -1e18))
        if key in _pdf_busy:
            reply = _tx("pdf_busy", lang)
        elif wait > 0:
            reply = _tx("pdf_cooldown", lang, n=math.ceil(wait))
        else:
            reply = None
            _pdf_busy.add(key)
            _pdf_last[user.id] = now        # failed attempts count too: protects the sources
            if len(_pdf_last) > COOLDOWN_MAX_USERS:
                for uid in [u for u, t in _pdf_last.items() if now - t >= xs_config.PDF_USER_COOLDOWN]:
                    del _pdf_last[uid]
    if reply:
        _bot.answer_callback_query(c.id, reply)
        return
    _emit("ext_pdf_requested", user, source=r.source)
    try:
        _bot.answer_callback_query(c.id)
        status = _bot.send_message(chat_id, _tx("pdf_wait", lang))
        _pdf_submit(_pdf_job, chat_id, user, key, r, status.message_id)
    except Exception:
        with _ctx_lock:
            _pdf_busy.discard(key)
        raise


def _pdf_error_key(exc: Exception) -> str:
    if isinstance(exc, PdfUnavailableError):
        return "pdf_unavailable"
    if isinstance(exc, PdfTooLargeError):
        return "pdf_too_large"
    if isinstance(exc, InvalidPdfError):
        return "pdf_invalid"
    if isinstance(exc, ProviderTimeout):
        return "pdf_timeout"
    if isinstance(exc, ProviderNetworkError):
        return "pdf_network"
    return "pdf_generic"


def _pdf_caption(r, lang: str = "en") -> str:
    """Like the local file caption: details, then the abstract, then the signature (<= 1024)."""
    limit = 1024 - len(SIGNATURE)
    for authors in (6, 3, 1):
        head = _card_head(r, lang, authors, 40)
        if len(head) <= limit:
            break
    else:       # absurdly long fields: keep the essentials, never cut inside a tag
        head = f"📄 <b>{_e(_short(r.title, 150))}</b>\n{_tx('source', lang)}: {_e(_source_label(r.source))}"
    return _with_abstract(head, r.abstract or "", limit) + SIGNATURE


def _pdf_job(chat_id: int, user, key, r, status_id: int) -> None:
    """Worker thread: download from the record's own PDF link, validate, send, clean up."""
    lang = _get_lang(user)
    outcome = None                     # None = success, else a TX key for the failure
    try:
        # The temporary directory (and the file in it) is removed on success AND on any error.
        with tempfile.TemporaryDirectory(prefix="xs_pdf_") as tmp:
            try:
                path = asyncio.run(_mgr().download_pdf(r, tmp))
            except Exception as exc:  # noqa: BLE001
                outcome = _pdf_error_key(exc)
                if outcome == "pdf_generic":
                    log.error("external search: PDF download failed unexpectedly", exc_info=exc)
                else:
                    log.warning("external search: PDF download failed: %s", exc)
            else:
                try:
                    with open(path, "rb") as f:
                        _bot.send_document(chat_id, f, caption=_pdf_caption(r, lang), parse_mode="HTML",
                                           visible_file_name=safe_filename(r.identifier))
                except Exception as exc:  # noqa: BLE001
                    outcome = "pdf_send_failed"
                    log.warning("external search: sending PDF failed: %s", exc)
    except Exception:  # noqa: BLE001 - e.g. temp dir creation/cleanup problems
        log.exception("external search: PDF job failed")
        outcome = outcome or "pdf_generic"
    finally:
        with _ctx_lock:
            _pdf_busy.discard(key)
    if outcome is None:
        _emit("ext_pdf_sent", user, source=r.source)
    else:
        _emit("ext_pdf_failed", user, source=r.source, reason=outcome)
    try:
        if outcome is None:
            _bot.delete_message(chat_id, status_id)
        else:
            _show(chat_id, status_id, _tx(outcome, lang), None)
    except Exception:  # noqa: BLE001 - status message is cosmetic
        pass
