"""UX flows: typed search, filters after results, toasts, download feedback, commands."""
import os
import subprocess
import sys
import tempfile

from test_restart_state import PRELUDE, HERE

SCENARIO = '''
acts, docs, menus = [], [], []
T.send_chat_action = lambda s, c, a, **k: acts.append(a)
T.send_document = lambda s, c, f, **k: docs.append(f)
T.set_my_commands = lambda s, c, **k: menus.append(([x.command for x in c], k))
T.edit_message_reply_markup = lambda s, *a, **k: None
field = list(d.PHYSICS_FIELDS)[0]
rid = d.add_resource(title="Electrodynamics", author="Griffiths", language="en", physics_field=field, file_id="F")
d.upsert_user(5)
def buttons(): return [b.callback_data for _, k in log for row in getattr(k.get("reply_markup"), "keyboard", []) for b in row if hasattr(b, "callback_data")]
def said(): return " ".join(str(t) for t, _ in log)

bot.text_handler(msg("Griffiths"))                      # typed text searches
assert "Electrodynamics" in said(), log
opener = [b for b in buttons() if b and b.startswith("sfopen:")][0]
log.clear(); bot.filter_open_callback(cb(opener))
assert "Griffiths" in said() and bot.filter_query[5] == "Griffiths"
bot.sf_type_callback(cb("sf_type:article"))
log.clear(); bot.search_filter_callback(cb("sf:go"))     # applies to the same words
assert "searchf" not in said() and any(b and b.startswith("search_no_filter:") for b in buttons()), log
assert 5 not in bot.filter_query and 5 not in bot.waiting_search
log.clear(); bot.text_handler(msg("Electrodynamics"))    # new words: no filters left over
assert "Griffiths" in said()

log.clear(); bot.text_handler(msg("\\U0001F50D Search"))
assert "Type a title" in said() and not buttons()
log.clear(); bot.search_again_callback(cb("search_again"))
assert "Type a title" in said()
def rows_at(index=-1):
    markup = log[index][1]["reply_markup"]
    assert isinstance(markup, telebot.types.ReplyKeyboardMarkup)
    return [[b["text"] for b in row] for row in markup.to_dict()["keyboard"]]
assert rows_at()==[["❌ Cancel"]] and 5 in bot.waiting_search
log.clear(); bot.search_command(msg("/search Griffiths"))
assert rows_at(0)==[[b["text"] for b in row] for row in bot.main_keyboard(u).to_dict()["keyboard"]]
assert "Electrodynamics" in log[-1][0] and 5 not in bot.waiting_search
log.clear(); bot.search_command(msg("/search"))
assert rows_at()==[["❌ Cancel"]] and 5 in bot.waiting_search
log.clear(); bot.cancel_command(msg("/cancel"))
assert 5 not in bot.waiting_search and rows_at()[0]==["🔍 Search"]
# Legacy advanced-search text entry still supports filters and cancellation.
bot.search_filters[5]={"resource_type":"book"}
log.clear(); bot.search_filter_callback(cb("sf:go"))
assert rows_at()==[["❌ Cancel"]] and 5 in bot.waiting_search
log.clear(); bot.text_handler(msg("Griffiths"))
assert rows_at(0)[0]==["🔍 Search"] and "Electrodynamics" in log[-1][0]
assert bot.last_search[5]["f"]=={"resource_type":"book"} and 5 not in bot.waiting_search
group = msg("Griffiths"); group.chat = NS(id=-1, type="group")
assert not bot._is_search_text(group, "Griffiths")
assert not bot._is_search_text(msg("/nope"), "/nope")

for data, fn in ((f"rate:{rid}:4", bot.rate_callback), (f"bookmark:{rid}", bot.bookmark_callback),
                 (f"subscribe:{field}", bot.subscribe_callback), (f"fieldsub:{field}", bot.field_subscribe_callback)):
    log.clear(); fn(cb(data))
    assert not any(k.get("show_alert") for _, k in log), (data, log)

log.clear(); bot.download(cb(f"download:{rid}"))
assert "Sending" in log[0][0] and acts == ["upload_document"] and docs == ["F"] and not bot._sending
bot._sending.add((5, rid)); log.clear(); bot.download(cb(f"download:{rid}"))
assert docs == ["F"] and "already" in log[-1][0]
bot._sending.clear()
def boom(*a, **k): raise RuntimeError("x")
T.send_document = boom
log.clear(); bot.download(cb(f"download:{rid}"))
assert "Failed to send" in said() and not bot._sending

for text, fn in (("/search Griffiths", bot.search_command), ("/help", bot.help_command), ("/search", bot.search_command)):
    log.clear(); fn(msg(text)); assert log, text
menus.clear(); bot.register_commands(); bot.language_command(msg("/language"))
assert menus[0][0] == ["start", "search", "help", "language", "cancel"] and "scope" in menus[-1][1]
T.send_document = lambda s, c, f, **k: log.append(("doc", k))
log.clear(); bot.send_resource_card(5, u, d.get_resource(rid))
rows = log[-1][1]["reply_markup"].keyboard
assert [len(r) for r in rows] == [2, 2, 5]              # rated above, so stars are shown
log.clear(); bot.download(cb(f"download:{rid}"))
assert [len(r) for r in log[-1][1]["reply_markup"].keyboard] == [5]
log.clear(); bot.text_handler(msg("Griffiths"))
assert len(log) == 1 and any(b.startswith("sfopen:") for b in buttons())   # one message
n = len(bot._retry_queries); bot.text_handler(msg("Griffiths")); assert len(bot._retry_queries) == n

import request_form as rf
rq, _ = rf._save(5, "book", "Griffiths", "")
d.upsert_user(9); d.set_admin(9, True)
a = cb(f"rq:done:{rq}"); a.from_user = NS(id=9, language_code="en", username="b", first_name="b")
log.clear(); rf._callback(a)
assert f"find:{rq}" in buttons(), log
log.clear(); bot.find_request_callback(cb(f"find:{rq}")); assert "Electrodynamics" in said()
import admin
d.set_user_lang(5, "en"); bot.user_langs.pop(5, None)
for label in [admin.T[k]["en"] for k in ("btn_exit", "btn_skip", "btn_publish")] + ["\u274c Cancel"]:
    log.clear(); bot.text_handler(msg(label)); assert "Welcome" in said(), (label, log)
log.clear(); bot.cancel_command(msg("/cancel")); assert "Welcome" in said(), log
d.set_admin(5, True)
admin.admin_sessions[5] = {"step": "wait_delete_id"}
log.clear(); bot.text_handler(msg(admin.T["btn_exit"]["en"]))
assert "Welcome" in said() and 5 not in admin.admin_sessions
for command in (bot.cancel_command, bot.search_command):
    admin.admin_sessions[5] = {"step": "wait_delete_id"}
    command(msg("/x"))
    log.clear(); bot.text_handler(msg("Griffiths")); assert "Electrodynamics" in said(), log
print("OK")
'''


def test_ux_flows():
    tmp = tempfile.mkdtemp()
    env = dict(os.environ, DB_PATH=os.path.join(tmp, "t.db"), BOT_TOKEN="1:a", PYTHONIOENCODING="utf-8")
    env.pop("STATE_DB_PATH", None)
    p = subprocess.run([sys.executable, "-c", PRELUDE + SCENARIO], cwd=HERE, env=env,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    assert "OK" in p.stdout
