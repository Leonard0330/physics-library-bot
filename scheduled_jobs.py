"""Timed jobs: a daily database backup (opt-in per admin) and a weekly digest.

/autobackup turns the daily backup on or off for the admin who sends it.
Nobody receives it until they ask.

Times are the server's local time, set with environment variables:
  BACKUP_HOUR  (default 3)
  DIGEST_DAY   (0=Monday … 6=Sunday, default 4=Friday)
  DIGEST_HOUR  (default 18)
If the bot was off at the scheduled time, the job runs when it is back.
"""
import html
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import admin
import database
import state

log = logging.getLogger(__name__)

BACKUP_HOUR = int(os.getenv("BACKUP_HOUR", "3"))
DIGEST_DAY = int(os.getenv("DIGEST_DAY", "4"))
DIGEST_HOUR = int(os.getenv("DIGEST_HOUR", "18"))
MAX_ITEMS = 15                       # per digest message
MAX_FILE = 49 * 1024 * 1024          # Telegram bots can upload up to 50 MB

TX = {
    "on": {"fa": "✅ پشتیبان روزانه برای شما فعال شد (ساعت {h}:00 به وقت سرور).",
           "en": "✅ Daily backup is ON for you ({h}:00 server time)."},
    "off": {"fa": "🔕 پشتیبان روزانه برای شما خاموش شد.", "en": "🔕 Daily backup is OFF for you."},
    "caption": {"fa": "🗄 پشتیبان روزانه {d}", "en": "🗄 Daily backup {d}"},
    "too_big": {"fa": "⚠️ حجم پایگاه داده از حد تلگرام بیشتر شده و پشتیبان ارسال نشد.",
                "en": "⚠️ The database is too large for Telegram, so no backup was sent."},
    "digest": {"fa": "🗞 <b>تازه‌های این هفته در فیلدهای شما</b>",
               "en": "🗞 <b>New this week in your fields</b>"},
    "more": {"fa": "و {n} مورد دیگر.", "en": "…and {n} more."},
}

_bot = _username = _get_lang = None
_backup_users = state.PersistentSet("backup_users")
_last = state.PersistentDict("schedule")      # job -> last run
_retry_at = 0.0


def init(bot, username):
    global _bot, _username
    _bot, _username = bot, username
    bot.message_handler(commands=["autobackup"])(_toggle)


def start():
    threading.Thread(target=_loop, daemon=True, name="scheduler").start()


def _loop():
    while True:
        for job in (run_backup, run_digest):
            try:
                job(datetime.now())
            except Exception:
                log.exception("scheduled job %s failed", job.__name__)
        time.sleep(60)


def _lang(uid):
    return database.get_user_lang(uid) or "fa"


# ── daily backup ───────────────────────────────────────────────────────────
def _toggle(message):
    uid = message.from_user.id
    lang = _lang(uid)
    if not database.is_admin(uid):
        _bot.send_message(message.chat.id, admin.tr("no_access", lang))
        return
    if uid in _backup_users:
        _backup_users.discard(uid)
        key = "off"
    else:
        _backup_users.add(uid)
        key = "on"
    _bot.send_message(message.chat.id, TX[key][lang].format(h=BACKUP_HOUR))


def run_backup(now):
    global _retry_at
    today = now.strftime("%Y-%m-%d")
    if now.hour < BACKUP_HOUR or _last.get("backup") == today or time.monotonic() < _retry_at:
        return
    targets = [u for u in _backup_users if database.is_admin(u)]     # removed admins get nothing
    if not targets:
        return
    path, name = admin._make_backup_file()
    sent = 0
    try:
        for uid in targets:
            try:
                if os.path.getsize(path) > MAX_FILE:
                    _bot.send_message(uid, TX["too_big"][_lang(uid)])
                else:
                    with open(path, "rb") as f:
                        _bot.send_document(uid, f, caption=TX["caption"][_lang(uid)].format(d=today),
                                           visible_file_name=name, disable_notification=True)
                sent += 1
            except Exception as exc:
                log.warning("daily backup: could not send to %s: %s", uid, exc)
    finally:
        os.unlink(path)
    if sent:
        _last["backup"] = today
    else:
        _retry_at = time.monotonic() + 3600


# ── weekly digest ──────────────────────────────────────────────────────────
def _utc_text():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")     # same format as created_at


def _slot(now):
    """The most recent scheduled digest time that is not in the future."""
    slot = now.replace(hour=DIGEST_HOUR, minute=0, second=0, microsecond=0)
    slot -= timedelta(days=(now.weekday() - DIGEST_DAY) % 7)
    return slot if slot <= now else slot - timedelta(days=7)


def run_digest(now):
    slot = _slot(now).isoformat()
    last = _last.get("digest")
    if last is None:                              # first start: count from now
        _last["digest"] = {"slot": slot, "since": _utc_text()}
        return
    if last["slot"] >= slot:
        return
    until = _utc_text()
    _last["digest"] = {"slot": slot, "since": until}   # saved first: never send twice
    with database.get_connection() as conn:
        rows = conn.execute(
            "SELECT s.user_id AS uid, b.id, b.title, b.resource_type FROM books b "
            "JOIN subscriptions s ON s.physics_field = b.physics_field "
            "WHERE b.created_at >= ? AND b.created_at < ? ORDER BY s.user_id, b.id DESC",
            (last["since"], until)).fetchall()
    per_user = {}
    for r in rows:
        per_user.setdefault(r["uid"], []).append(r)
    for uid, items in per_user.items():
        lang = _lang(uid)
        lines = [TX["digest"][lang], ""]
        for r in items[:MAX_ITEMS]:
            icon = "📄" if r["resource_type"] == "article" else "📕"
            lines.append(f'{icon} <a href="https://t.me/{_username}?start=res_{r["id"]}">'
                         f'{html.escape(r["title"][:120])}</a>')
        if len(items) > MAX_ITEMS:
            lines.append(TX["more"][lang].format(n=len(items) - MAX_ITEMS))
        try:
            _bot.send_message(uid, "\n".join(lines), parse_mode="HTML", disable_web_page_preview=True)
        except Exception as exc:                  # blocked the bot, etc.
            log.warning("digest: could not send to %s: %s", uid, exc)
        time.sleep(0.05)
