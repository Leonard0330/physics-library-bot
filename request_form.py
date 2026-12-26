"""Request form: a user asks for a book, article or anything else; admins answer.

User:  menu button / "Request it" under search results → type → title → details → send
Admin: notification with ✅ / ❌ buttons, /requests, or the panel button.
The requester is told the outcome. Callback data namespace: ``rq:``.
"""
import html
import logging

from telebot import types

import database
import state

log = logging.getLogger(__name__)

MAX_TITLE, MAX_DETAILS, MAX_OPEN, LIST_SIZE = 200, 700, 5, 10
MENU_LABEL = {"fa": "📝 درخواست منبع", "en": "📝 Request a resource"}
ADMIN_LABEL = {"fa": "📥 درخواست‌ها", "en": "📥 Requests"}
BUTTON = {"fa": "📝 پیدا نکردید؟ درخواست دهید", "en": "📝 Not there? Request it"}
KINDS = {"book": {"fa": "📘 کتاب", "en": "📕 Book"},
         "article": {"fa": "📄 مقاله", "en": "📄 Article"},
         "other": {"fa": "💡 چیز دیگر", "en": "💡 Something else"}}
TX = {
    "kind": {"fa": "📝 چه چیزی می‌خواهید درخواست دهید؟", "en": "📝 What would you like to request?"},
    "title": {"fa": "عنوان را بنویسید (یا توضیح دهید چه می‌خواهید):",
              "en": "Type the title (or describe what you need):"},
    "details": {"fa": "نویسنده، سال، ویرایش، DOI یا هر توضیح دیگر را بنویسید. اگر ندارید «رد کردن» را بزنید.",
                "en": "Add author, year, edition, DOI or any note. Or press Skip."},
    "confirm": {"fa": "درخواست شما:", "en": "Your request:"},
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
    conn.execute("""CREATE TABLE IF NOT EXISTS resource_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, kind TEXT NOT NULL,
        title TEXT NOT NULL, details TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open',
        created_at TEXT NOT NULL DEFAULT (datetime('now')))""")
    return conn


def _save(uid, kind, title, details):
    """Return (id, None), or (None, reason)."""
    with _db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("SELECT title FROM resource_requests WHERE user_id=? AND status='open'",
                            (uid,)).fetchall()
        if any(r["title"].casefold() == title.casefold() for r in rows):
            return None, "duplicate"
        if len(rows) >= MAX_OPEN:
            return None, "limit"
        cur = conn.execute("INSERT INTO resource_requests (user_id, kind, title, details) VALUES (?,?,?,?)",
                           (uid, kind, title, details))
        return cur.lastrowid, None


# ── user side ──────────────────────────────────────────────────────────────
def clear(uid):
    _forms.pop(uid, None)


def is_active(uid):
    return uid in _forms


def _markup(*rows):
    mk = types.InlineKeyboardMarkup()
    for row in rows:
        mk.row(*[types.InlineKeyboardButton(text, callback_data=data) for text, data in row])
    return mk


def start(chat_id, user, query=""):
    lang = _get_lang(user)
    _on_start(user.id)        # leave search / contact input, or it would take the typed text
    _forms[user.id] = {"step": "kind", "query": query[:MAX_TITLE]}
    _bot.send_message(chat_id, TX["kind"][lang], reply_markup=_markup(
        [(label[lang], f"rq:kind:{k}") for k, label in KINDS.items()],
        [(TX["cancel"][lang], "rq:cancel")]))


def _ask(chat_id, lang, form):
    """Show the question (or summary) for the form's current step."""
    cancel = (TX["cancel"][lang], "rq:cancel")
    step = form["step"]
    if step == "title":
        rows = [[cancel]]
        if form["query"]:
            rows.insert(0, [(TX["use"][lang].format(q=form["query"][:30]), "rq:use")])
        _bot.send_message(chat_id, TX["title"][lang], reply_markup=_markup(*rows))
    elif step == "details":
        _bot.send_message(chat_id, TX["details"][lang],
                          reply_markup=_markup([(TX["skip"][lang], "rq:skip"), cancel]))
    else:
        text = f"{TX['confirm'][lang]}\n\n{KINDS[form['kind']][lang]}\n{form['title']}"
        if form["details"]:
            text += f"\n{form['details']}"
        _bot.send_message(chat_id, text, reply_markup=_markup([(TX["send"][lang], "rq:send"), cancel]))


def handle_text(message):
    """True if the message belonged to the form."""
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
    if step not in ("title", "details") or not text:
        _ask(message.chat.id, lang, form) if step != "kind" else start(message.chat.id, message.from_user, form["query"])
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


# ── admin side ─────────────────────────────────────────────────────────────
def _admin_view(row, lang):
    text = (f"📥 #{row['id']} · {KINDS[row['kind']][lang]}\n<b>{html.escape(row['title'])}</b>\n"
            f"{html.escape(row['details'])}\n👤 <code>{row['user_id']}</code> · {row['created_at'][:10]}")
    mk = _markup([(TX["added"][lang], f"rq:done:{row['id']}"), (TX["decline"][lang], f"rq:declined:{row['id']}")])
    return text, mk


def _admin_send(chat_id, row, lang):
    text, mk = _admin_view(row, lang)
    _bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=mk)


def _notify_admins(request_id):
    with _db() as conn:
        row = conn.execute("SELECT * FROM resource_requests WHERE id=?", (request_id,)).fetchone()
    for a in database.list_admins():
        try:
            _admin_send(a["user_id"], row, database.get_user_lang(a["user_id"]) or "fa")
        except Exception as exc:
            log.warning("request %s: could not notify admin %s: %s", request_id, a["user_id"], exc)


def show_open(chat_id, user):
    if not database.is_admin(user.id):
        return
    lang = _get_lang(user)
    with _db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM resource_requests WHERE status='open'").fetchone()[0]
        rows = conn.execute("SELECT * FROM resource_requests WHERE status='open' ORDER BY id LIMIT ?",
                            (LIST_SIZE,)).fetchall()
    if not rows:
        _bot.send_message(chat_id, TX["empty"][lang])
        return
    _bot.send_message(chat_id, f"{ADMIN_LABEL[lang]}: {len(rows)}/{total}")
    for row in rows:
        _admin_send(chat_id, row, lang)


def _close(c, status, request_id, lang):
    with _db() as conn:
        changed = conn.execute("UPDATE resource_requests SET status=? WHERE id=? AND status='open'",
                               (status, request_id)).rowcount
        row = conn.execute("SELECT * FROM resource_requests WHERE id=?", (request_id,)).fetchone()
    if not changed:
        _bot.answer_callback_query(c.id, TX["handled"][lang], show_alert=True)
        return
    _bot.answer_callback_query(c.id, "✅")
    try:
        _bot.edit_message_reply_markup(c.message.chat.id, c.message.message_id, reply_markup=None)
    except Exception:
        pass
    try:
        user_lang = database.get_user_lang(row["user_id"]) or "fa"
        find = (_markup([(TX["find"][user_lang], f"find:{request_id}")])
                if status == "done" else None)
        _bot.send_message(row["user_id"], TX[status][user_lang].format(title=row["title"]),
                          reply_markup=find)
    except Exception as exc:
        log.warning("request %s: could not notify user: %s", request_id, exc)


# ── callbacks ──────────────────────────────────────────────────────────────
def _callback(c):
    user, uid = c.from_user, c.from_user.id
    lang = _get_lang(user)
    parts = c.data.split(":")
    action, chat_id = parts[1], c.message.chat.id
    if action in ("done", "declined"):
        if database.is_admin(uid):
            _close(c, action, int(parts[2]), lang)
        else:
            _bot.answer_callback_query(c.id)
        return
    if action == "new":          # "Request it" under search results
        _bot.answer_callback_query(c.id)
        start(chat_id, user, _query_for(parts[2] if len(parts) > 2 else ""))
        return
    form = _forms.get(uid)
    if not form:
        _bot.answer_callback_query(c.id, TX["expired"][lang], show_alert=True)
        return
    _bot.answer_callback_query(c.id)
    step = form["step"]
    if action == "cancel":
        clear(uid)
        _bot.send_message(chat_id, TX["cancelled"][lang], reply_markup=_main_keyboard(user))
        return
    if action == "kind" and step == "kind" and parts[2] in KINDS:
        form = {**form, "kind": parts[2], "step": "title"}
    elif action == "use" and step == "title" and form["query"]:
        form = {**form, "title": form["query"], "details": "", "step": "details"}
    elif action == "skip" and step == "details":
        form = {**form, "details": "", "step": "confirm"}
    elif action == "send" and step == "confirm":
        if _forms.pop(uid, None) is None:      # double tap
            return
        request_id, reason = _save(uid, form["kind"], form["title"], form["details"])
        key = reason or "sent"
        _bot.send_message(chat_id, TX[key][lang].format(id=request_id, n=MAX_OPEN),
                          reply_markup=_main_keyboard(user))
        if request_id:
            _notify_admins(request_id)
        return
    else:
        return                                  # stale button from an earlier step
    _forms[uid] = form
    _ask(chat_id, lang, form)


_query_for = lambda token: ""                   # replaced by bot.py


def title_of(request_id, uid):
    """Title of this user's own request, or None."""
    with _db() as conn:
        row = conn.execute("SELECT title FROM resource_requests WHERE id=? AND user_id=?",
                           (request_id, uid)).fetchone()
    return row["title"] if row else None


def set_query_lookup(fn):
    global _query_for
    _query_for = fn
