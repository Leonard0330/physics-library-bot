"""Request form: a user asks for a book, article or anything else; admins answer.

User:  menu button / "Request it" under search results → type → title → details → send
External article without a PDF: cached metadata → confirm or cancel
Admin: notification with ✅ / ❌ buttons, /requests, or the panel button.
The requester is told the outcome. Callback data namespace: ``rq:``.
"""
import html
import logging
import json
import secrets
import threading
import unicodedata

from telebot import types

import database
import state

log = logging.getLogger(__name__)

MAX_TITLE, MAX_DETAILS, MAX_OPEN, LIST_SIZE = 200, 700, 5, 10
MY_PAGE_SIZE = 5
MAX_TOTAL_DETAILS = 2400
_LOCKS = [threading.RLock() for _ in range(64)]

def _lock_for(uid):
    return _LOCKS[uid % len(_LOCKS)]
MENU_LABEL = {"fa": "📝 درخواست منبع", "en": "📝 Request a resource"}
ADMIN_LABEL = {"fa": "📥 درخواست‌ها", "en": "📥 Requests"}
BUTTON = {"fa": "📝 پیدا نکردید؟ درخواست دهید", "en": "📝 Not there? Request it"}
KINDS = {"book": {"fa": "📚 کتاب", "en": "📚 Book"},
         "article": {"fa": "📄 مقاله", "en": "📄 Article"},
         "other": {"fa": "💡 چیز دیگر", "en": "💡 Something else"}}
TX = {
    "kind": {"fa": "📝 چه چیزی می‌خواهید درخواست دهید؟", "en": "📝 What would you like to request?"},
    "title": {"fa": "عنوان را بنویسید (یا توضیح دهید چه می‌خواهید):",
              "en": "Type the title (or describe what you need):"},
    "details": {"fa": "نویسنده، سال، ویرایش، DOI یا هر توضیح دیگر را بنویسید. اگر ندارید «رد کردن» را بزنید.",
                "en": "Add author, year, edition, DOI or any note. Or press Skip."},
    "confirm": {"fa": "درخواست شما:", "en": "Your request:"},
    "confirm_article": {"fa": "📝 درخواست افزودن این مقاله به کتابخانه؟",
                        "en": "📝 Request this article to be added to the library?"},
    "confirm_send": {"fa": "✅ تأیید درخواست", "en": "✅ Confirm request"},
    "use": {"fa": "استفاده از «{q}»", "en": "Use “{q}”"},
    "send": {"fa": "✅ ارسال", "en": "✅ Send"},
    "skip": {"fa": "⏭ رد کردن", "en": "⏭ Skip"},
    "cancel": {"fa": "❌ لغو", "en": "❌ Cancel"},
    "cancelled": {"fa": "↩️ لغو شد.", "en": "↩️ Cancelled."},
    "sent": {"fa": "✅ درخواست شماره {id} ثبت شد. نتیجه را به شما خبر می‌دهیم.",
             "en": "✅ Request #{id} saved. We will tell you the result."},
    "limit": {"fa": "شما {n} درخواست در حال بررسی دارید. لطفاً منتظر پاسخ بمانید.",
              "en": "You already have {n} open requests. Please wait for an answer."},
    "duplicate": {"fa": "این درخواست را قبلاً ثبت کرده‌اید.", "en": "You already requested this."},
    "too_long": {"fa": "متن طولانی است (حداکثر {n} نویسه).", "en": "Too long (max {n} characters)."},
    "expired": {"fa": "این فرم منقضی شده است.", "en": "This form has expired."},
    "done": {"fa": "🎉 درخواست شما انجام شد: «{title}»",
             "en": "🎉 Your request was fulfilled: “{title}”"},
    "find": {"fa": "🔍 پیدا کردن در کتابخانه", "en": "🔍 Find it in the library"},
    "declined": {"fa": "متأسفانه فعلاً نمی‌توانیم «{title}» را اضافه کنیم.",
                 "en": "Sorry, we cannot add “{title}” for now."},
    "empty": {"fa": "درخواست بازی وجود ندارد.", "en": "There are no open requests."},
    "handled": {"fa": "قبلاً رسیدگی شده است.", "en": "Already handled."},
    "none_mine": {"fa": "هنوز درخواستی ثبت نکرده‌اید.", "en": "You have no requests yet."},
    "legend": {"fa": "➕ افزودن توضیح · 🗑 لغو درخواست", "en": "➕ add details · 🗑 cancel request"},
    "more": {"fa": "توضیح بیشتر را بنویسید:", "en": "Type the extra details:"},
    "more_ok": {"fa": "✅ توضیح اضافه شد.", "en": "✅ Details added."},
    "dropped": {"fa": "🗑 درخواست لغو شد.", "en": "🗑 Request cancelled."},
    "reply": {"fa": "💬 پیام به کاربر", "en": "💬 Message user"},
    "link": {"fa": "📚 اتصال به منبع", "en": "📚 Link resource"},
    "ask_reply": {"fa": "پیام خود را برای درخواست‌کننده بنویسید:", "en": "Type your message to the requester:"},
    "ask_link": {"fa": "شناسه منبع را بفرستید (مثلاً #QM-B7 یا شمارهٔ داخلی):", "en": "Send the resource ID (e.g. #QM-B7 or its internal number):"},
    "bad_id": {"fa": "منبعی با این شناسه پیدا نشد.", "en": "No resource has that ID."},
    "note": {"fa": "💬 پیام درباره درخواست «{title}»:\n{note}", "en": "💬 About your request “{title}”:\n{note}"},
    "add_btn": {"fa": "➕ افزودن توضیح", "en": "➕ Add details"},
    "open_btn": {"fa": "📖 مشاهده منبع", "en": "📖 Open resource"},
    "delivered": {"fa": "✅ ارسال شد.", "en": "✅ Sent."},
    "private": {"fa": "درخواست‌ها فقط در گفتگوی خصوصی ربات قابل مشاهده هستند.", "en": "Requests are available in the bot’s private chat."},
    "delivery_failed": {"fa": "✅ ذخیره شد؛ ارسال پیام تلگرام موفق نبود.", "en": "✅ Saved, but the Telegram notification could not be delivered."},
    "details_full": {"fa": "متن قبلی محفوظ است؛ حداکثر {n} نویسه دیگر می‌توانید اضافه کنید.", "en": "Existing details are preserved; you may add at most {n} more characters."},
    "details_label": {"fa": "توضیحات", "en": "Details"},
    "messages": {"fa": "پیام‌های مدیر", "en": "Admin messages"},
    "back": {"fa": "🔙 بازگشت", "en": "🔙 Back"},
    "view": {"fa": "مشاهده", "en": "View"},
    "refresh": {"fa": "🔄 به‌روزرسانی", "en": "🔄 Refresh"},
    "invalid": {"fa": "دکمه نامعتبر یا منقضی شده است.", "en": "This button is invalid or expired."},
    "added": {"fa": "✅ اضافه شد", "en": "✅ Added"},
    "decline": {"fa": "❌ رد", "en": "❌ Decline"},
}

_forms = state.PersistentDict("request_form")   # uid -> {"step", "kind", "title", "details", "query"}
_bot = _get_lang = _main_keyboard = None


def init(bot, get_lang, main_keyboard, on_start=lambda uid: None):
    global _bot, _get_lang, _main_keyboard, _on_start
    _on_start = on_start
    _bot, _get_lang, _main_keyboard = bot, get_lang, main_keyboard
    bot.callback_query_handler(func=lambda c: (c.data or "").startswith("rq:"))(_callback)


# ── storage (table is created on demand, so restored old backups work too) ──
def _db():
    conn = database.get_connection()
    try:
        # Fast read-only path once migrated. Serialize the *first* migration,
        # including a recheck, so simultaneous handlers cannot both ALTER.
        have = {r[1] for r in conn.execute("PRAGMA table_info(resource_requests)")}
        if {"note", "resource_id"} <= have:
            return conn
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS resource_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, kind TEXT NOT NULL,
            title TEXT NOT NULL, details TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            note TEXT NOT NULL DEFAULT '', resource_id INTEGER)""")
        have = {r[1] for r in conn.execute("PRAGMA table_info(resource_requests)")}
        for col, spec in (("note", "TEXT NOT NULL DEFAULT ''"), ("resource_id", "INTEGER")):
            if col not in have:
                conn.execute(f"ALTER TABLE resource_requests ADD COLUMN {col} {spec}")
        conn.commit()
        return conn
    except Exception:
        conn.close()
        raise


def _get(request_id):
    with _db() as conn:
        return conn.execute("SELECT * FROM resource_requests WHERE id=?", (request_id,)).fetchone()


def _set(request_id, **values):
    """Update an open request; False if it was already closed."""
    cols = ", ".join(f"{k}=?" for k in values)
    with _db() as conn:
        return bool(conn.execute(f"UPDATE resource_requests SET {cols} WHERE id=? AND status='open'",
                                 (*values.values(), request_id)).rowcount)


def count(uid):
    with _db() as conn:
        return conn.execute("SELECT COUNT(*) FROM resource_requests WHERE user_id=?",
                            (uid,)).fetchone()[0]


STATUS = {"open": {"fa": "⏳ در حال بررسی", "en": "⏳ Pending"},
          "done": {"fa": "✅ انجام شد", "en": "✅ Fulfilled"},
          "declined": {"fa": "❌ رد شد", "en": "❌ Declined"},
          "cancelled": {"fa": "🗑 لغو شد", "en": "🗑 Cancelled"}}
REASONS = {"na": {"fa": "در دسترس نیست", "en": "Not available"},
           "have": {"fa": "در کتابخانه موجود است", "en": "Already in the library"},
           "rights": {"fa": "محدودیت حق نشر", "en": "Copyright restriction"},
           "info": {"fa": "اطلاعات کافی نیست", "en": "Not enough information"}}


# Encode a message history and a decline reason in the already-existing note
# column, while continuing to read legacy plain-text notes and reason codes.
_NOTE_PREFIX = "rq-note-v1:"


def _notes(row):
    raw = row["note"] or ""
    if raw.startswith(_NOTE_PREFIX):
        try:
            value = json.loads(raw[len(_NOTE_PREFIX):])
            messages, reason = value["messages"], value.get("reason", "")
            if isinstance(messages, list) and all(isinstance(m, str) for m in messages) and isinstance(reason, str):
                return messages, reason
        except (ValueError, KeyError, TypeError):
            pass
    if row["status"] == "declined" and raw in REASONS:
        return [], raw
    return ([raw] if raw else []), ""


def _encode_notes(messages, reason=""):
    return _NOTE_PREFIX + json.dumps({"messages": messages, "reason": reason}, ensure_ascii=False)


def _status(row, lang):
    return STATUS.get(row["status"], {}).get(lang, row["status"])


def _page_buttons(page, pages, prefix):
    buttons = []
    if page > 0:
        buttons.append(("‹", f"{prefix}:{page - 1}"))
    if page + 1 < pages:
        buttons.append(("›", f"{prefix}:{page + 1}"))
    return [buttons] if buttons else []


def _page_data(total, size, page):
    pages = max(1, (total + size - 1) // size)
    return max(0, min(page, pages - 1)), pages


def _open_button(row, lang):
    label = TX["open_btn" if row["resource_id"] and database.get_resource(row["resource_id"]) else "find"][lang]
    return (label, f"find:{row['id']}")


def my_view(uid, lang, page=0):
    """List every request (including cancelled ones) in bounded, readable pages."""
    with _db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM resource_requests WHERE user_id=?", (uid,)).fetchone()[0]
        page, pages = _page_data(total, MY_PAGE_SIZE, page)
        rows = conn.execute("SELECT * FROM resource_requests WHERE user_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
                            (uid, MY_PAGE_SIZE, page * MY_PAGE_SIZE)).fetchall()
    lines, buttons = [], []
    for r in rows:
        msgs, reason = _notes(r)
        line = (f"<b>#{r['id']}</b> {html.escape(r['title'])}\n"
                f"{html.escape(_status(r, lang))} · {r['created_at'][:10]}")
        if reason in REASONS:
            line += f"\n💬 {REASONS[reason][lang]}"
        elif msgs:
            line += f"\n💬 {html.escape(msgs[-1][:120])}" + ("…" if len(msgs[-1]) > 120 else "")
        lines.append(line)
        actions = [(f"{TX['view'][lang]} #{r['id']}", f"rq:view:{r['id']}:{page}")]
        if r["status"] == "open":
            actions.extend([(f"➕ #{r['id']}", f"rq:more:{r['id']}"), (f"🗑 #{r['id']}", f"rq:drop:{r['id']}")])
        elif r["status"] == "done":
            label, data = _open_button(r, lang)
            actions.append((label, data))
        buttons.append(actions)
    text = "\n\n".join(lines) or TX["none_mine"][lang]
    if any(r["status"] == "open" for r in rows):
        text += "\n\n" + TX["legend"][lang]
    if pages > 1:
        text += f"\n\n{page + 1}/{pages} · {total}"
    buttons += _page_buttons(page, pages, "rq:mine")
    buttons.append([(MENU_LABEL[lang], "rq:new")])
    buttons.append([(TX["back"][lang], "navback:library")])
    return text, _markup(*buttons)


def _detail_view(row, lang, page=0):
    rid = row["id"]
    msgs, reason = _notes(row)
    text = (f"<b>#{rid} · {html.escape(row['title'])}</b>\n"
            f"{html.escape(_status(row, lang))} · {row['created_at'][:10]}")
    if row["details"]:
        text += f"\n\n<b>{TX['details_label'][lang]}</b>\n{html.escape(row['details'][:MAX_TOTAL_DETAILS])}"
    if reason in REASONS:
        text += f"\n\n💬 {REASONS[reason][lang]}"
    rows = []
    if msgs:
        rows.append([(f"💬 {TX['messages'][lang]} ({len(msgs)})", f"rq:notes:{rid}:0")])
    if row["status"] == "open":
        rows.append([(TX["add_btn"][lang], f"rq:more:{rid}"), (TX["cancel"][lang], f"rq:drop:{rid}")])
    elif row["status"] == "done":
        rows.append([_open_button(row, lang)])
    rows.append([(TX["back"][lang], f"rq:mine:{page}")])
    return text, _markup(*rows)


def _notes_view(row, lang, page):
    rid = row["id"]
    msgs, reason = _notes(row)
    msgs = list(reversed(msgs))
    page, pages = _page_data(len(msgs), 3, page)
    text = f"<b>💬 {TX['messages'][lang]} · #{rid}</b>"
    for message in msgs[page * 3:(page + 1) * 3]:
        text += "\n\n" + html.escape(message[:MAX_DETAILS])
    if reason in REASONS:
        text += "\n\n" + REASONS[reason][lang]
    if pages > 1:
        text += f"\n\n{page + 1}/{pages}"
    rows = _page_buttons(page, pages, f"rq:notes:{rid}")
    rows.append([(TX["back"][lang], f"rq:view:{rid}:0")])
    return text, _markup(*rows)


def _edit(c, text, markup):
    try:
        _bot.edit_message_text(text, chat_id=c.message.chat.id, message_id=c.message.message_id,
                               reply_markup=markup, parse_mode="HTML")
    except Exception as exc:
        if "not modified" not in str(exc).lower():
            _bot.send_message(c.message.chat.id, text, reply_markup=markup, parse_mode="HTML")


def _normal_title(value):
    return " ".join(unicodedata.normalize("NFKC", value).translate(str.maketrans("يك", "یک")).casefold().split())


def _save(uid, kind, title, details):
    """Return (id, None), or (None, reason)."""
    with _db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("SELECT title, kind FROM resource_requests WHERE user_id=? AND status='open'",
                            (uid,)).fetchall()
        if any(r["kind"] == kind and _normal_title(r["title"]) == _normal_title(title) for r in rows):
            return None, "duplicate"
        if len(rows) >= MAX_OPEN:
            return None, "limit"
        cur = conn.execute("INSERT INTO resource_requests (user_id, kind, title, details) VALUES (?,?,?,?)",
                           (uid, kind, title, details))
        return cur.lastrowid, None


# ── user side ──────────────────────────────────────────────────────────────
def clear(uid):
    with _lock_for(uid):
        _forms.pop(uid, None)


def is_active(uid):
    return uid in _forms


def _markup(*rows):
    mk = types.InlineKeyboardMarkup()
    for row in rows:
        mk.row(*[types.InlineKeyboardButton(text, callback_data=data) for text, data in row])
    return mk


def _new_form(**values):
    return {**values, "nonce": secrets.token_hex(5)}


def _form_action(form, action, arg=""):
    return "rq:" + action + (":" + arg if arg else "") + (":" + form["nonce"] if form.get("nonce") else "")


def _prompt_kind(chat_id, lang, form):
    _bot.send_message(chat_id, TX["kind"][lang], reply_markup=_markup(
        [(label[lang], _form_action(form, "kind", k)) for k, label in KINDS.items()],
        [(TX["cancel"][lang], _form_action(form, "cancel"))]))


def start(chat_id, user, query=""):
    lang = _get_lang(user)
    if chat_id != user.id:
        _bot.send_message(chat_id, TX["private"][lang])
        return
    with _lock_for(user.id):
        _on_start(user.id)
        form = _new_form(step="kind", query=(query or "")[:MAX_TITLE])
        _forms[user.id] = form
        _prompt_kind(chat_id, lang, form)


def _one_line(value):
    return " ".join(str(value).split()) if value is not None else ""


def _clip(value, limit):
    return value if len(value) <= limit else value[:limit - 1].rstrip() + "…"


def _external_article_fields(article, source_label, lang):
    """Use only the cached record; keep identifying metadata within form limits."""
    title = _one_line(article.title)
    short_title = _clip(title, MAX_TITLE)
    labels = ({"source": "منبع", "id": "شناسه", "url": "لینک منبع",
               "authors": "نویسندگان", "date": "تاریخ", "journal": "نشریه", "title": "عنوان کامل"}
              if lang == "fa" else
              {"source": "Source", "id": "ID", "url": "Source link",
               "authors": "Authors", "date": "Date", "journal": "Journal", "title": "Full title"})
    lines = []
    remaining = MAX_DETAILS

    def add(label, value, cap, *, whole=False):
        nonlocal remaining
        value = _one_line(value)
        prefix = label + ": "
        budget = min(cap, remaining - len(prefix) - (1 if lines else 0))
        if not value or budget < 1 or (whole and len(value) > budget):
            return
        line = prefix + _clip(value, budget)
        remaining -= len(line) + (1 if lines else 0)
        lines.append(line)

    # Keep persistent identifiers and the original source link before optional
    # descriptive metadata. Never cut a URL in half.
    add(labels["source"], source_label or article.source, 60)
    add("DOI", article.doi, 180, whole=True)
    add(labels["id"], article.identifier, 120, whole=True)
    url = article.landing_page_url or ("https://doi.org/" + article.doi if article.doi else "")
    add(labels["url"], url, 250, whole=True)
    add(labels["date"], article.published or article.publication_year, 25)
    if short_title != title:
        # Keep the full title when the normal request title limit is exceeded.
        add(labels["title"], title, 350)
    add(labels["journal"], article.journal, 100)
    add(labels["authors"], ", ".join(article.authors or []), 160)
    return short_title, "\n".join(lines)


def start_external_article(chat_id, user, article, source_label=""):
    """Open the normal request confirmation directly for an external article."""
    lang = _get_lang(user)
    if chat_id != user.id:
        _bot.send_message(chat_id, TX["private"][lang])
        return
    title, details = _external_article_fields(article, source_label, lang)
    if not title:
        _bot.send_message(chat_id, TX["invalid"][lang])
        return
    with _lock_for(user.id):
        _on_start(user.id)
        # Same persistent form, nonce, duplicate checks, limits, and admin
        # notifications as a manually entered resource request.
        form = _new_form(step="confirm", kind="article", title=title, details=details,
                         query="", external_article=True)
        _forms[user.id] = form
        _ask(chat_id, lang, form)


def _ask(chat_id, lang, form):
    """Show the question (or summary) for the form's current step."""
    cancel = (TX["cancel"][lang], _form_action(form, "cancel"))
    step = form["step"]
    if step == "kind":
        _prompt_kind(chat_id, lang, form)
    elif step in ("more", "a_reply", "a_link"):
        key = {"more": "more", "a_reply": "ask_reply", "a_link": "ask_link"}[step]
        _bot.send_message(chat_id, TX[key][lang], reply_markup=_markup([cancel]))
    elif step == "title":
        rows = [[cancel]]
        if form["query"]:
            rows.insert(0, [(TX["use"][lang].format(q=form["query"][:30]), _form_action(form, "use"))])
        _bot.send_message(chat_id, TX["title"][lang], reply_markup=_markup(*rows))
    elif step == "details":
        _bot.send_message(chat_id, TX["details"][lang],
                          reply_markup=_markup([(TX["skip"][lang], _form_action(form, "skip")), cancel]))
    else:
        confirm = "confirm_article" if form.get("external_article") else "confirm"
        send = "confirm_send" if form.get("external_article") else "send"
        text = f"{TX[confirm][lang]}\n\n{KINDS[form['kind']][lang]}\n{form['title']}"
        if form["details"]:
            text += f"\n{form['details']}"
        _bot.send_message(chat_id, text, reply_markup=_markup([(TX[send][lang], _form_action(form, "send")), cancel]))


def handle_text(message):
    """True if a private-chat message belonged to the form."""
    if getattr(message.chat, "type", "private") != "private":
        return False
    with _lock_for(message.from_user.id):
        return _handle_text_locked(message)


def _handle_text_locked(message):
    uid = message.from_user.id
    form = _forms.get(uid)
    if not form:
        return False
    lang = _get_lang(message.from_user)
    text = (message.text or "").strip()
    if text in (TX["cancel"]["fa"], TX["cancel"]["en"]):
        clear(uid)
        _bot.send_message(message.chat.id, TX["cancelled"][lang], reply_markup=_main_keyboard(message.from_user))
        return True
    step = form["step"]
    if step in ("more", "a_reply", "a_link") and text:
        _follow_up(message, form, step, text, lang)
        return True
    if step not in ("title", "details") or not text:
        _ask(message.chat.id, lang, form)
        return True
    limit = MAX_TITLE if step == "title" else MAX_DETAILS
    if len(text) > limit:
        _bot.send_message(message.chat.id, TX["too_long"][lang].format(n=limit))
        return True
    form = {**form, step: text, "step": "details" if step == "title" else "confirm"}
    form.setdefault("details", "")
    _forms[uid] = form
    _ask(message.chat.id, lang, form)
    return True


def _add_details(rid, uid, text):
    with _db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM resource_requests WHERE id=? AND user_id=? AND status='open'",
                           (rid, uid)).fetchone()
        if not row:
            return None
        addition = ("\n➕ " if row["details"] else "") + text
        remaining = MAX_TOTAL_DETAILS - len(row["details"])
        if len(addition) > remaining:
            return max(0, remaining - (3 if row["details"] else 0))
        conn.execute("UPDATE resource_requests SET details=? WHERE id=?", (row["details"] + addition, rid))
        return True


def _add_note(rid, text):
    with _db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM resource_requests WHERE id=? AND status='open'", (rid,)).fetchone()
        if not row:
            return None
        messages, reason = _notes(row)
        messages.append(text)
        conn.execute("UPDATE resource_requests SET note=? WHERE id=?", (_encode_notes(messages, reason), rid))
        return row


def _resource_from_input(text):
    number = text.strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")).lstrip("#")
    if len(number) <= 18 and number.isascii() and number.isdigit():
        return database.get_resource(int(number))
    # Display IDs, including the user-visible #QM-B7, not only hidden DB IDs.
    if len(number) <= 64 and "-" in number:
        try:
            return database.find_resource_by_display_id(number)
        except (ValueError, OverflowError):
            return None
    return None


def _follow_up(message, form, step, text, lang):
    uid, chat_id, rid = message.from_user.id, message.chat.id, form["id"]
    say = lambda key: _bot.send_message(chat_id, TX[key][lang], reply_markup=_main_keyboard(message.from_user))
    if len(text) > MAX_DETAILS:
        _bot.send_message(chat_id, TX["too_long"][lang].format(n=MAX_DETAILS))
        return
    if step == "more":
        result = _add_details(rid, uid, text)
        if result is True:
            clear(uid)
            say("more_ok")
            _notify_admins(rid)
        elif result is None:
            clear(uid)
            say("handled")
        else:
            _bot.send_message(chat_id, TX["details_full"][lang].format(n=result),
                              reply_markup=_markup([(TX["cancel"][lang], _form_action(form, "cancel"))]))
        return
    if not database.is_admin(uid):
        clear(uid)
        say("handled")
        return
    if step == "a_link":
        resource = _resource_from_input(text)
        if resource is None:
            _bot.send_message(chat_id, TX["bad_id"][lang],
                              reply_markup=_markup([(TX["cancel"][lang], _form_action(form, "cancel"))]))
            return
        clear(uid)
        if _set(rid, status="done", resource_id=resource["id"]):
            say("delivered" if _tell(rid) else "delivery_failed")
        else:
            say("handled")
        return
    clear(uid)
    row = _add_note(rid, text)
    if not row:
        say("handled")
        return
    user_lang = database.get_user_lang(row["user_id"]) or "fa"
    try:
        _bot.send_message(row["user_id"], TX["note"][user_lang].format(title=row["title"], note=text),
                          reply_markup=_markup([(TX["add_btn"][user_lang], f"rq:more:{rid}")]))
        say("delivered")
    except Exception as exc:
        log.warning("request %s: could not message user: %s", rid, exc)
        say("delivery_failed")


def _tell(request_id):
    """Tell the requester that the request was closed."""
    row = _get(request_id)
    try:
        lang = database.get_user_lang(row["user_id"]) or "fa"
        text, mk = TX[row["status"]][lang].format(title=row["title"]), None
        if row["status"] == "done":
            mk = _markup([_open_button(row, lang)])
        else:
            _, reason = _notes(row)
            if reason in REASONS:
                text += f"\n💬 {REASONS[reason][lang]}"
        _bot.send_message(row["user_id"], text, reply_markup=mk)
        return True
    except Exception as exc:
        log.warning("request %s: could not notify user: %s", request_id, exc)
        return False


# ── admin side ─────────────────────────────────────────────────────────────
def _admin_view(row, lang):
    with _db() as conn:
        u = conn.execute("SELECT username, first_name FROM users WHERE user_id=?", (row["user_id"],)).fetchone()
        total = conn.execute("SELECT COUNT(*) FROM resource_requests WHERE user_id=?", (row["user_id"],)).fetchone()[0]
        candidates = conn.execute("SELECT user_id,title FROM resource_requests WHERE status='open' AND kind=?",
                                  (row["kind"],)).fetchall()
        same = len({r["user_id"] for r in candidates if _normal_title(r["title"]) == _normal_title(row["title"])})
    name = html.escape((u["first_name"] if u else "") or "—")
    if u and u["username"]:
        name += f" @{html.escape(u['username'])}"
    count_label = "تعداد درخواست‌ها" if lang == "fa" else "Total requests"
    same_label = "کاربر خواهان همین عنوان" if lang == "fa" else "Users requesting this title"
    text = (f"📥 #{row['id']} · {KINDS[row['kind']][lang]}\n<b>{html.escape(row['title'])}</b>\n"
            f"{html.escape(row['details'][:MAX_TOTAL_DETAILS])}\n\n👤 {name} · <code>{row['user_id']}</code>\n"
            f"{count_label}: {total}\n📅 {row['created_at'][:10]}"
            + (f"\n👥 {same_label}: {same}" if same > 1 else ""))
    messages, _ = _notes(row)
    if messages:
        text += f"\n💬 {html.escape(messages[-1][:200])}"
    rid = row["id"]
    mk = _markup([(TX["added"][lang], f"rq:done:{rid}"), (TX["link"][lang], f"rq:link:{rid}")],
                 [(TX["reply"][lang], f"rq:reply:{rid}"), (TX["decline"][lang], f"rq:reasons:{rid}")])
    return text, mk


def _admin_send(chat_id, row, lang):
    text, mk = _admin_view(row, lang)
    _bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=mk)


def _notify_admins(request_id):
    with _db() as conn:
        row = conn.execute("SELECT * FROM resource_requests WHERE id=?", (request_id,)).fetchone()
    if not row or row["status"] != "open":
        return
    for a in database.list_admins():
        try:
            _admin_send(a["user_id"], row, database.get_user_lang(a["user_id"]) or "fa")
        except Exception as exc:
            log.warning("request %s: could not notify admin %s: %s", request_id, a["user_id"], exc)


def show_open(chat_id, user, page=0):
    if not database.is_admin(user.id):
        return
    lang = _get_lang(user)
    if chat_id != user.id:
        _bot.send_message(chat_id, TX["private"][lang])
        return
    with _db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM resource_requests WHERE status='open'").fetchone()[0]
        page, pages = _page_data(total, LIST_SIZE, page)
        rows = conn.execute("SELECT * FROM resource_requests WHERE status='open' ORDER BY id LIMIT ? OFFSET ?",
                            (LIST_SIZE, page * LIST_SIZE)).fetchall()
    if not rows:
        _bot.send_message(chat_id, TX["empty"][lang])
        return
    start = page * LIST_SIZE + 1
    nav = _page_buttons(page, pages, "rq:queue")
    nav.append([(TX["refresh"][lang], f"rq:queue:{page}")])
    _bot.send_message(chat_id, f"{ADMIN_LABEL[lang]}: {start}–{start + len(rows) - 1}/{total}",
                      reply_markup=_markup(*nav))
    for row in rows:
        _admin_send(chat_id, row, lang)


def _close(c, status, request_id, lang, reason=""):
    with _db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM resource_requests WHERE id=? AND status='open'", (request_id,)).fetchone()
        updated = bool(row)
        if row:
            messages, previous_reason = _notes(row)
            conn.execute("UPDATE resource_requests SET status=?, note=? WHERE id=?",
                         (status, _encode_notes(messages, reason or previous_reason), request_id))
    if not updated:
        _bot.answer_callback_query(c.id, TX["handled"][lang], show_alert=True)
        return
    try:
        _bot.answer_callback_query(c.id, "✅")
    except Exception:
        log.debug("request %s: callback acknowledgment failed", request_id, exc_info=True)
    try:
        _bot.edit_message_reply_markup(c.message.chat.id, c.message.message_id, reply_markup=None)
    except Exception:
        pass
    if not _tell(request_id):
        _bot.send_message(c.message.chat.id, TX["delivery_failed"][lang])


# ── callbacks ──────────────────────────────────────────────────────────────
def _callback(c):
    if not c.message or getattr(c.message.chat, "type", "private") != "private":
        _bot.answer_callback_query(c.id, TX["private"][_get_lang(c.from_user)], show_alert=True)
        return
    with _lock_for(c.from_user.id):
        _callback_locked(c)


def _callback_locked(c):
    user, uid = c.from_user, c.from_user.id
    lang = _get_lang(user)
    parts = c.data.split(":")
    if len(parts) < 2:
        _bot.answer_callback_query(c.id, TX["invalid"][lang], show_alert=True)
        return
    action, chat_id = parts[1], c.message.chat.id
    if action in ("mine", "queue", "view", "notes", "done", "declined", "reasons", "reply", "link", "more", "drop"):
        if len(parts) < 3 or not (parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18):
            _bot.answer_callback_query(c.id, TX["invalid"][lang], show_alert=True)
            return
        rid = int(parts[2])
    if action == "mine":
        _bot.answer_callback_query(c.id)
        _edit(c, *my_view(uid, lang, rid))
        return
    if action == "queue":
        _bot.answer_callback_query(c.id)
        show_open(chat_id, user, rid)
        return
    if action in ("view", "notes"):
        row = own_request(rid, uid)
        if not row:
            _bot.answer_callback_query(c.id, TX["invalid"][lang], show_alert=True)
            return
        page = int(parts[3]) if len(parts) > 3 and parts[3].isascii() and parts[3].isdigit() and len(parts[3]) <= 6 else 0
        _bot.answer_callback_query(c.id)
        _edit(c, *(_detail_view(row, lang, page) if action == "view" else _notes_view(row, lang, page)))
        return
    if action in ("done", "declined", "reasons", "reply", "link"):
        if not database.is_admin(uid):
            _bot.answer_callback_query(c.id)
            return
        if action in ("done", "declined"):
            _close(c, action, rid, lang, parts[3] if len(parts) > 3 and parts[3] in REASONS else "")
            return
        row = _get(rid)
        if not row or row["status"] != "open":
            _bot.answer_callback_query(c.id, TX["handled"][lang], show_alert=True)
            return
        _bot.answer_callback_query(c.id)
        if action == "reasons":
            rows = [[(text[lang], f"rq:declined:{rid}:{key}")] for key, text in REASONS.items()]
            rows.append([(TX["skip"][lang], f"rq:declined:{rid}")])
            rows.append([(TX["back"][lang], f"rq:adminback:{rid}")])
            try:
                _bot.edit_message_reply_markup(chat_id, c.message.message_id, reply_markup=_markup(*rows))
            except Exception as exc:
                if "not modified" not in str(exc).lower():
                    _bot.send_message(chat_id, TX["decline"][lang], reply_markup=_markup(*rows))
        else:
            _on_start(uid)
            form = _new_form(step=f"a_{action}", id=rid, query="")
            _forms[uid] = form
            _ask(chat_id, lang, form)
        return
    if action == "adminback":
        if len(parts) > 2 and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 18 and database.is_admin(uid):
            row = _get(int(parts[2]))
            if row and row["status"] == "open":
                _bot.answer_callback_query(c.id)
                _edit(c, *_admin_view(row, lang))
                return
        _bot.answer_callback_query(c.id, TX["handled"][lang], show_alert=True)
        return
    if action in ("more", "drop"):
        row = _get(rid)
        if not row or row["user_id"] != uid or row["status"] != "open":
            _bot.answer_callback_query(c.id, TX["handled"][lang], show_alert=True)
            return
        _bot.answer_callback_query(c.id)
        if action == "drop":
            if _set(rid, status="cancelled"):
                _bot.send_message(chat_id, TX["dropped"][lang])
            else:
                _bot.send_message(chat_id, TX["handled"][lang])
        else:
            _on_start(uid)
            form = _new_form(step="more", id=rid, query="")
            _forms[uid] = form
            _ask(chat_id, lang, form)
        return
    if action == "new":          # "Request it" under search results
        token = parts[2] if len(parts) > 2 else ""
        query = _query_for(token) if token else ""
        if token and not query:
            _bot.answer_callback_query(c.id, TX["expired"][lang], show_alert=True)
        else:
            _bot.answer_callback_query(c.id)
        start(chat_id, user, query)
        return
    form = _forms.get(uid)
    # Existing in-progress forms from older bot versions had no nonce; keep
    # their old buttons usable. New forms reject buttons from any earlier form.
    if not form or (form.get("nonce") and parts[-1] != form["nonce"]):
        _bot.answer_callback_query(c.id, TX["expired"][lang], show_alert=True)
        return
    _bot.answer_callback_query(c.id)
    step = form["step"]
    if action == "cancel":
        clear(uid)
        _bot.send_message(chat_id, TX["cancelled"][lang], reply_markup=_main_keyboard(user))
        return
    if action == "kind" and step == "kind" and len(parts) > 2 and parts[2] in KINDS:
        form = {**form, "kind": parts[2], "step": "title"}
    elif action == "use" and step == "title" and form["query"]:
        form = {**form, "title": form["query"], "details": "", "step": "details"}
    elif action == "skip" and step == "details":
        form = {**form, "details": "", "step": "confirm"}
    elif action == "send" and step == "confirm":
        # Save before clearing, so a transient DB failure cannot erase a draft.
        request_id, reason = _save(uid, form["kind"], form["title"], form["details"])
        clear(uid)
        key = reason or "sent"
        try:
            _bot.send_message(chat_id, TX[key][lang].format(id=request_id, n=MAX_OPEN),
                              reply_markup=_main_keyboard(user))
        finally:
            if request_id:
                _notify_admins(request_id)
        return
    else:
        return                                  # stale button from an earlier step
    _forms[uid] = form
    _ask(chat_id, lang, form)


_query_for = lambda token: ""                   # replaced by bot.py


def own_request(request_id, uid):
    with _db() as conn:
        return conn.execute("SELECT * FROM resource_requests WHERE id=? AND user_id=?", (request_id, uid)).fetchone()


def title_of(request_id, uid):
    """Title of this user's own request, or None."""
    row = own_request(request_id, uid)
    return row["title"] if row else None


def set_query_lookup(fn):
    global _query_for
    _query_for = fn
