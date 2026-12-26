"""Request form and tap-the-name links, driven through the real bot handlers."""
import os
import subprocess
import sys
import tempfile

from test_restart_state import PRELUDE, HERE

SCENARIO = '''
import request_form as rf
deleted = []
T.delete_message = lambda s, c, m: deleted.append(m)
T.edit_message_reply_markup = lambda s, *a, **k: None
def datas(): return [b.callback_data for row in log[-1][1]["reply_markup"].keyboard for b in row]
def status(): 
    with rf._db() as c: return [r["status"] for r in c.execute("SELECT status FROM resource_requests")]

d.upsert_user(5); d.upsert_user(9); d.set_admin(9, True); d.set_user_lang(5, "en")
boss = NS(id=9, language_code="en", username="b", first_name="b")

# no result -> offer the form, with the query pre-filled
bot.handle_search_query(msg("x"), "string theory <intro>")
new = [x for x in datas() if x.startswith("rq:new:")][0]
rf._callback(cb(new)); rf._callback(cb("rq:kind:book"))
assert "rq:use" in datas()
rf._callback(cb("rq:use")); bot.text_handler(msg("Zwiebach, 2nd ed"))
log.clear(); rf._callback(cb("rq:send"))
assert status() == ["open"] and any("&lt;intro&gt;" in t for t, k in log), log
rf._callback(cb("rq:send"))                       # double tap / stale button
assert status() == ["open"]

# a normal user cannot close it; an admin can, once
rf._callback(cb("rq:done:1")); assert status() == ["open"]
a = cb("rq:done:1"); a.from_user = boss
log.clear(); rf._callback(a); assert status() == ["done"] and any("fulfilled" in t for t, k in log)
log.clear(); rf._callback(a); assert "Already" in log[-1][0]

# a menu button abandons the form
bot.text_handler(msg(rf.MENU_LABEL["en"])); assert rf.is_active(5)
bot.text_handler(msg(bot.BTN["browse"]["en"])); assert not rf.is_active(5)

# an old "Request it" button pressed while a search is waiting for text
bot.waiting_search.add(5); rf._callback(cb("rq:new")); rf._callback(cb("rq:kind:other"))
bot.text_handler(msg("lecture notes")); assert rf._forms[5]["title"] == "lecture notes"
rf.clear(5)

# tapped names: card / details open and the "/start ..." message is removed
i = d.add_resource(title="Optics", author="Hecht", language="en", physics_field=list(d.PHYSICS_FIELDS)[0])
bot.start(NS(from_user=u, chat=chat, text=f"/start res_{i}", message_id=42, content_type="text"))
assert deleted == [42] and "Optics" in log[-1][0]
x = ui._ctx_put("q", SearchField.TITLE)
page = SearchPage([SearchResult(title="Paper", source="arxiv")], 1, 5, 1, False)
ui._pages_put(x, page, "q", SearchField.TITLE)
assert f"?start=xs_{x}_1_0" in ui.format_page(page, "q", SearchField.TITLE, "en", x)
bot.start(NS(from_user=u, chat=chat, text=f"/start xs_{x}_1_0", message_id=43, content_type="text"))
assert deleted[-1] == 43 and "Paper" in log[-1][0] and "xs:close" in datas()
print("OK")
'''


def test_request_form_and_links():
    tmp = tempfile.mkdtemp()
    env = dict(os.environ, DB_PATH=os.path.join(tmp, "t.db"), BOT_TOKEN="1:a", PYTHONIOENCODING="utf-8")
    env.pop("STATE_DB_PATH", None)
    p = subprocess.run([sys.executable, "-c", PRELUDE + SCENARIO], cwd=HERE, env=env,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    assert "OK" in p.stdout
