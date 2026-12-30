"""One "My library" screen: saved, history, followed fields, requests. Callbacks: ``ml:``."""
from telebot import types

import database
import request_form

LABEL = {"fa": "👤 کتابخانه من", "en": "👤 My library"}
TX = {
    "home": {"fa": "👤 کتابخانه من", "en": "👤 My library"},
    "saved": {"fa": "🔖 ذخیره‌شده‌ها", "en": "🔖 Saved"},
    "external": {"fa": "🌍 منابع خارجی ذخیره‌شده", "en": "🌍 Saved external"},
    "history": {"fa": "📥 دانلودها", "en": "📥 History"},
    "follow": {"fa": "🔔 فیلدهای دنبال‌شده", "en": "🔔 Followed fields"},
    "requests": {"fa": "📨 درخواست‌های من", "en": "📨 My requests"},
    "follow_help": {"fa": "🔔 برای دنبال کردن یا لغو، روی هر فیلد بزنید. منابع جدید فیلدهای ✅ در خلاصه هفتگی می‌آید.",
                    "en": "🔔 Tap a field to follow or unfollow. New items in ✅ fields appear in your weekly digest."},
    "back": {"fa": "🔙 بازگشت", "en": "🔙 Back"},
}
_bot = _get_lang = _saved = _history = None
_on_open = lambda uid: None


def init(bot, get_lang, show_saved, show_history, on_open=lambda uid: None):
    global _bot, _get_lang, _saved, _history, _on_open
    _on_open = on_open
    _bot, _get_lang, _saved, _history = bot, get_lang, show_saved, show_history
    bot.callback_query_handler(func=lambda c: (c.data or "").startswith("ml:"))(_callback)


def _button(text, data):
    return types.InlineKeyboardButton(text, callback_data=data)


def _home(user, lang):
    n = lambda key, count: f"{TX[key][lang]} ({count})"
    mk = types.InlineKeyboardMarkup()
    with database.get_connection() as conn:
        saved = conn.execute("SELECT COUNT(*) FROM bookmarks WHERE user_id=?", (user.id,)).fetchone()[0]
        history = conn.execute("SELECT COUNT(DISTINCT book_id) FROM download_logs WHERE user_id=?", (user.id,)).fetchone()[0]
        external = conn.execute("SELECT COUNT(*) FROM external_bookmarks WHERE user_id=?", (user.id,)).fetchone()[0]
    mk.row(_button(n("saved", saved), "ml:saved"),
           _button(n("history", history if history <= 1000 else "1000+"), "ml:history"))
    mk.row(_button(n("external", external), "xs:sl:0"))
    mk.row(_button(n("follow", len(database.get_user_subscriptions(user.id))), "ml:follow"))
    mk.row(_button(n("requests", request_form.count(user.id)), "ml:requests"))
    return TX["home"][lang], mk


def _follow(user, lang):
    mine = set(database.get_user_subscriptions(user.id))
    buttons = [_button(("✅ " if key in mine else "▫️ ") + names[0 if lang == "fa" else 1],
                       f"ml:set:{'0' if key in mine else '1'}:{key}")
               for key, names in database.PHYSICS_FIELDS.items()]
    mk = types.InlineKeyboardMarkup()
    for i in range(0, len(buttons), 2):
        mk.row(*buttons[i:i + 2])
    mk.row(_button(TX["back"][lang], "navback:library"))
    return TX["follow_help"][lang], mk


def show(chat_id, user):
    if chat_id != user.id:
        _bot.send_message(chat_id, request_form.TX["private"][_get_lang(user)])
        return
    text, mk = _home(user, _get_lang(user))
    _bot.send_message(chat_id, text, reply_markup=mk)


def _callback(c):
    user, lang = c.from_user, _get_lang(c.from_user)
    if not c.message or getattr(c.message.chat, "type", "private") != "private":
        _bot.answer_callback_query(c.id, request_form.TX["private"][lang], show_alert=True)
        return
    parts = c.data.split(":")
    if len(parts) < 2:
        _bot.answer_callback_query(c.id)
        return
    action = parts[1]
    _on_open(user.id)
    _bot.answer_callback_query(c.id)
    if action == "home":
        try:
            _bot.delete_message(c.message.chat.id, c.message.message_id)
        except Exception:
            pass
        return
    if action in ("saved", "history"):
        (_saved if action == "saved" else _history)(c.message.chat.id, user, c.message.message_id)
        return
    if action == "toggle" and len(parts) > 2 and parts[2] in database.PHYSICS_FIELDS:
        # Keep older keyboards valid.
        database.toggle_subscription(user.id, parts[2])
        action = "follow"
    if action == "set" and len(parts) == 4 and parts[2] in ("0", "1") and parts[3] in database.PHYSICS_FIELDS:
        # Explicit state, not a toggle: a double tap cannot undo a follow.
        with database.get_connection() as conn:
            if parts[2] == "1":
                conn.execute("INSERT OR IGNORE INTO subscriptions(user_id,physics_field) VALUES (?,?)",
                             (user.id, parts[3]))
            else:
                conn.execute("DELETE FROM subscriptions WHERE user_id=? AND physics_field=?", (user.id, parts[3]))
        action = "follow"
    if action == "requests":
        text, mk = request_form.my_view(user.id, lang)
    elif action == "follow":
        text, mk = _follow(user, lang)
    else:
        text, mk = _home(user, lang)
    try:
        _bot.edit_message_text(text, chat_id=c.message.chat.id, message_id=c.message.message_id,
                               reply_markup=mk, parse_mode="HTML")
    except Exception as exc:
        if "not modified" in str(exc).lower():
            return
        _bot.send_message(c.message.chat.id, text, reply_markup=mk, parse_mode="HTML")
