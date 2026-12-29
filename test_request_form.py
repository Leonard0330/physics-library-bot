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
def tap(prefix):
    data = next(x for x in datas() if x == prefix or x.startswith(prefix + ":"))
    rf._callback(cb(data))
    return data
def status(): 
    with rf._db() as c: return [r["status"] for r in c.execute("SELECT status FROM resource_requests")]

d.upsert_user(5); d.upsert_user(9); d.set_admin(9, True); d.set_user_lang(5, "en")
boss = NS(id=9, language_code="en", username="b", first_name="b")

# no result -> offer the form, with the query pre-filled
bot.handle_search_query(msg("x"), "string theory <intro>")
new = [x for x in datas() if x.startswith("rq:new:")][0]
rf._callback(cb(new)); tap("rq:kind:book")
assert any(x.startswith("rq:use:") for x in datas())
tap("rq:use"); bot.text_handler(msg("Zwiebach, 2nd ed"))
send = tap("rq:send")
assert status() == ["open"] and any("&lt;intro&gt;" in t for t, k in log), log
rf._callback(cb(send))                       # double tap / stale button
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
bot.waiting_search.add(5); rf._callback(cb("rq:new")); tap("rq:kind:other")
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


AUDIT_SCENARIO = r'''
import request_form as rf
import my_library as ml
import admin, concurrent.futures
from html import unescape
T.delete_message = lambda *a: None
T.edit_message_reply_markup = lambda s, *a, **k: log.append(("markup", k))
T.send_chat_action = lambda *a, **k: None
docs = []
T.send_document = lambda s,c,f,**k: docs.append((f,k))

d.upsert_user(5); d.upsert_user(9); d.upsert_user(8)
d.set_admin(9, True); d.set_user_lang(5,"en"); d.set_user_lang(9,"en")
boss = NS(id=9, language_code="en", username="boss", first_name="Admin")
def admin_cb(data):
    c = cb(data); c.from_user = boss; c.message.chat = NS(id=9, type="private"); return c
def boss_msg(text):
    return NS(from_user=boss, chat=NS(id=9,type="private"), text=text, content_type="text")
def wire():
    return [b for row in log[-1][1]["reply_markup"].keyboard for b in row]
def data(prefix):
    return next(b.callback_data for b in wire() if (b.callback_data or "").startswith(prefix))

# Concurrent first access upgrades a real old table in place.
with d.get_connection() as conn:
    conn.execute("CREATE TABLE resource_requests (id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,"
                 "kind TEXT NOT NULL,title TEXT NOT NULL,details TEXT NOT NULL DEFAULT '',"
                 "status TEXT NOT NULL DEFAULT 'open',created_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.execute("INSERT INTO resource_requests(user_id,kind,title,status) VALUES (5,'book','Old request','done')")
with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
    rows = list(pool.map(lambda _: rf._get(1), range(12)))
assert all(row["title"] == "Old request" and row["note"] == "" and row["resource_id"] is None for row in rows)
with d.get_connection() as conn:
    assert {r[1] for r in conn.execute("PRAGMA table_info(resource_requests)")} >= {"note", "resource_id"}

# A nonce prevents old forms from changing a new one with the same step. Old
# persisted, nonce-less forms still accept their original buttons.
rf.start(5,u); stale=data("rq:kind:book:")
rf.start(5,u); fresh=data("rq:kind:article:")
rf._callback(cb(stale)); assert rf._forms[5]["step"]=="kind"
rf._callback(cb(fresh)); assert rf._forms[5]["kind"]=="article"
rf.clear(5)
rf._forms[5]={"step":"kind","query":"old"}
rf._callback(cb("rq:kind:book")); assert rf._forms[5]["step"]=="title"
rf.clear(5)
rid,_=rf._save(5,"book","A missing book","Original information")
# Multiple messages and details are retained, and old admin panel inputs do not hijack the flow.
admin.admin_sessions[9]={"step":"wait_delete_id"}
rf._callback(admin_cb(f"rq:reply:{rid}"))
assert 9 not in admin.admin_sessions
rf.handle_text(boss_msg("   "))  # blank input re-prompts instead of KeyError
bot.text_handler(boss_msg("First <message>"))
rf._callback(admin_cb(f"rq:reply:{rid}")); bot.text_handler(boss_msg("Second message"))
assert rf._notes(rf._get(rid))[0] == ["First <message>","Second message"]
rf._callback(cb(f"rq:more:{rid}")); rf.handle_text(msg("x"*700))
rf._callback(cb(f"rq:more:{rid}")); rf.handle_text(msg("y"*700))
assert "Original information" in rf._get(rid)["details"] and "x"*700 in rf._get(rid)["details"]
rf._callback(admin_cb(f"rq:declined:{rid}:info"))
assert rf._notes(rf._get(rid)) == (["First <message>","Second message"],"info")
text,mk=rf.my_view(5,"en"); assert "Not enough information" in text
log.clear(); rf._callback(cb(f"rq:notes:{rid}:0")); assert "First &lt;message&gt;" in log[-1][0]

# Link the visible catalog ID, not only the hidden row number.
field="quantum_mechanics"
book=d.add_resource(title="Actual linked book",author="X",language="en",physics_field=field,file_id="B")
r2,_=rf._save(5,"book","A very different requested title","")
rf._callback(admin_cb(f"rq:link:{r2}"))
rf.handle_text(boss_msg("#"+"9"*100))
assert rf.is_active(9)
rf.handle_text(boss_msg(d.get_display_id(d.get_resource(book))))
assert rf._get(r2)["status"]=="done" and rf._get(r2)["resource_id"]==book
assert any(b.callback_data==f"find:{r2}" for _,k in log for row in getattr(k.get("reply_markup"),"keyboard",[]) for b in row if hasattr(b,"callback_data"))
log.clear(); bot.find_request_callback(cb(f"find:{r2}"))
assert "Actual linked book" in log[-1][0]
log.clear(); bot.resource_info(cb(f"info:{book}")); assert "Actual linked book" in log[-1][0]
other=cb(f"find:{r2}"); other.from_user=NS(id=8,language_code="en"); log.clear()
bot.find_request_callback(other); assert log[-1][1].get("show_alert")
# Deleting a linked resource preserves the request and falls back to title search.
d.delete_book(book)
log.clear(); bot.find_request_callback(cb(f"find:{r2}")); assert "No results" in log[-1][0]

# Requests older than ten remain accessible, cancellations appear in history.
for i in range(12):
    rr,_=rf._save(5,"other",f"Historical request {i}","")
    rf._set(rr,status="done")
cancelled,_=rf._save(5,"other","Cancel me","")
rf._callback(cb(f"rq:drop:{cancelled}"))
assert rf._get(cancelled)["status"]=="cancelled"
text,mk=rf.my_view(5,"en")
assert "Cancelled" in text and any(b.callback_data=="rq:mine:1" for row in mk.keyboard for b in row)
text,mk=rf.my_view(5,"en",100)
assert "Old request" in text

# Old queue pages beyond the first ten are reachable.
with rf._db() as conn:
    for i in range(14):
        conn.execute("INSERT INTO resource_requests(user_id,kind,title) VALUES (8,'book',?)",(f"Queue {i}",))
log.clear(); rf.show_open(9,boss)
assert any(b.callback_data=="rq:queue:1" for row in log[0][1]["reply_markup"].keyboard for b in row)
log.clear(); rf._callback(admin_cb("rq:queue:1"))
assert any("Queue 13" in t for t,k in log)

# Main navigation must remain in the bottom reply keyboard, just like
# the pre-audit bot. Check the actual Telegram serialization in both languages.
def reply_rows(index=-1):
    keyboard = log[index][1]["reply_markup"]
    assert isinstance(keyboard, __import__("telebot").types.ReplyKeyboardMarkup), keyboard
    rows = keyboard.to_dict()["keyboard"]
    assert all("callback_data" not in button for row in rows for button in row)
    return [[button["text"] for button in row] for row in rows]
def press(label):
    log.clear()
    bot.text_handler(msg(label))
    assert log

navigation_book=d.add_resource(title="Navigation Book",author="X",language="en",physics_field=field)
navigation_article=d.add_resource(title="Navigation Article",author="X",language="en",physics_field=field,resource_type="article")
ui._names=lambda: ["arxiv","zenodo"]
for lang in ("en", "fa"):
    d.set_user_lang(5,lang); bot.user_langs.pop(5,None)
    B=lambda key: bot.BTN[key][lang]
    main=[[B("search")],[B("browse"),B("ext_search")],[ml.LABEL[lang],B("request")],[B("about")]]
    bot.send_home(5,u); assert reply_rows()==main
    # Browse and About are inline: every step edits the same message and has a way back.
    T.edit_message_text = lambda s,t,*a,**k: log.append((t,dict(k, edited=True)))
    def tap(handler, value):
        log.clear(); handler(cb(value)); assert log[-1][1].get("edited"), value
    press(B("browse")); assert data("browse:books") and data("browse:recent")
    tap(bot.browse_callback,"browse:books"); assert data("booksub:all") and data("browse:home")
    tap(bot.booksub_callback,"booksub:all"); assert "Navigation Book" in log[-1][0] and "Navigation Article" not in log[-1][0]
    assert data("browse:books")
    tap(bot.booksub_callback,"booksub:fields"); assert data("fieldres:") and data("browse:books")
    tap(bot.field_resources,f"fieldres:{field}:book"); assert data("booksub:fields")
    tap(bot.browse_callback,"browse:articles"); assert data("artsub:all")
    tap(bot.artsub_callback,"artsub:all"); assert "Navigation Article" in log[-1][0] and data("browse:articles")
    tap(bot.browse_callback,"browse:fields"); assert data("fieldpage:") and data("browse:home")
    tap(bot.field_page_callback,f"fieldpage:{field}"); assert data("browse:fields")
    tap(bot.field_resources,f"fieldres:{field}:"); assert data(f"fieldpage:{field}")
    tap(bot.browse_callback,"browse:top"); assert data("browse:home")
    tap(bot.browse_callback,"browse:recent"); assert data("browse:home")
    press(B("about")); assert data("about:help") and data("about:lang")
    for page in ("help","stats","project"):
        tap(bot.about_callback,f"about:{page}"); assert data("about:home")
    tap(bot.about_callback,"about:home")
    log.clear(); bot.about_callback(cb("about:top")); assert 5 in bot.waiting_contact
    press("❌ لغو" if lang=="fa" else "❌ Cancel")
    assert reply_rows(-2)==main and data("about:help") and 5 not in bot.waiting_contact
    # A bottom sub-menu left on screen from an older version restores the main menu.
    press(B("rb_books")); assert reply_rows(0)==main and data("browse:books")
    press(B("back")); assert reply_rows()==main
    cancel = "❌ لغو" if lang=="fa" else "❌ Cancel"
    press(B("search")); assert len(log)==1 and reply_rows()==[[cancel]] and 5 in bot.waiting_search
    press(cancel); assert len(log)==1 and reply_rows()==main and 5 not in bot.waiting_search
    press(B("search")); assert reply_rows()==[[cancel]]
    log.clear(); bot.cancel_command(msg("/cancel"))
    assert reply_rows()==main and 5 not in bot.waiting_search
    press(B("search")); assert reply_rows()==[[cancel]]
    press("Navigation Book")
    assert len(log)==2 and reply_rows(0)==main and 5 not in bot.waiting_search
    assert "Navigation Book" in log[-1][0] and data("sfopen:")
    # Direct typing still sends just the results, without a new keyboard message.
    press("Navigation Book"); assert len(log)==1 and "Navigation Book" in log[-1][0]
    press(B("search")); press("Unmatched words 92376219")
    assert reply_rows(0)==main and 5 not in bot.waiting_search and data("online:") and data("rq:new:")
    # Administrators use the same search/cancel flow and return to their own menu.
    d.set_admin(5,True)
    press(B("search")); assert reply_rows()==[[cancel]]
    press(cancel); assert reply_rows()==main+[[admin.tr("open_panel_btn",lang)]] and 5 not in bot.waiting_search
    d.set_admin(5,False)
    ui._sel[5]=set()
    press(B("ext_search")); source_rows=reply_rows()
    assert any("arXiv" in label for row in source_rows for label in row)
    assert ui.is_waiting(5)
    press(next(label for row in source_rows for label in row if "arXiv" in label))
    assert ui.is_waiting(5) and "arxiv" in ui._sel[5] and reply_rows()
    press(ui.TX["btn_cancel"][lang] if hasattr(ui,"TX") else ("❌ لغو" if lang=="fa" else "❌ Cancel"))
    assert reply_rows()==main and not ui.is_waiting(5)

# The old incorrect inline Browse buttons must still open the restored menu.
d.set_user_lang(5,"en"); bot.user_langs.pop(5,None)
log.clear(); ml._callback(cb("ml:follow")); follow=data(f"ml:set:1:{field}")
ml._callback(cb(follow)); ml._callback(cb(follow))
assert d.is_subscribed(5,field)
unfollow=data(f"ml:set:0:{field}"); ml._callback(cb(unfollow)); ml._callback(cb(unfollow))
assert not d.is_subscribed(5,field)
log.clear(); ml._callback(cb("ml:saved")); assert log[-1][1].get("edited") and data("ml:home")
log.clear(); ml._callback(cb("ml:history")); assert log[-1][1].get("edited") and data("ml:home")
group=cb("ml:requests"); group.message.chat=NS(id=-20,type="group")
log.clear(); ml._callback(group); assert log[-1][1].get("show_alert") and "private chat" in log[-1][0]

# No results: exact query online, request form, filters and expired query handling.
calls=[]
ui.search_for=lambda chat,user,query:calls.append((chat,user.id,query))
log.clear(); bot.handle_search_query(msg("x"),"Missing <book>")
online=data("online:"); bot.online_search_callback(cb(online))
assert calls==[(5,5,"Missing <book>")]
log.clear(); bot.online_search_callback(cb("online:999999999")); assert log[-1][1].get("show_alert")

# A DOI-only article has a real clickable link; missing sources do not count as deliveries.
article=d.add_resource(title="DOI only",author="A",language="en",physics_field=field,
                       resource_type="article",doi="10.1234/xyz")
log.clear(); bot.send_resource_card(5,u,d.get_resource(article))
assert "https://doi.org/10.1234/xyz" in log[-1][0]
assert any(b.text=="🔗 Open article" for b in wire())
log.clear(); bot.download(cb(f"download:{article}"))
assert any("https://doi.org/10.1234/xyz" in t for t,k in log)
assert d.get_resource(article)["download_count"]==1
missing=d.add_resource(title="No access",author="A",language="en",physics_field=field,resource_type="article")
bot.download(cb(f"download:{missing}")); assert d.get_resource(missing)["download_count"]==0
long=d.add_resource(title="&"*2200,author="A"*2200,language="en",physics_field=field,file_id="long")
drow=d.get_resource(long)
caption=bot._fmt_book_caption(drow,"Quantum","English",d.get_display_id(drow))
assert len(caption)<=1024 and "<code>" in caption
print("AUDIT OK")
'''


def test_audited_flows():
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, DB_PATH=os.path.join(tmp, "t.db"), BOT_TOKEN="1:a", PYTHONIOENCODING="utf-8")
        env.pop("STATE_DB_PATH", None)
        p = subprocess.run([sys.executable, "-c", PRELUDE + AUDIT_SCENARIO], cwd=HERE, env=env,
                           capture_output=True, text=True, timeout=60)
        assert p.returncode == 0, p.stdout + p.stderr
        assert "AUDIT OK" in p.stdout


def test_request_draft_survives_restart():
    first = r'''
import request_form as rf
d.upsert_user(5)
rf.start(5,u,"Preserved title")
print(rf._forms[5]["nonce"])
'''
    second = r'''
import request_form as rf
nonce=__import__("sys").argv[1]
assert rf._forms[5]["nonce"]==nonce
rf._callback(cb("rq:kind:book:"+nonce))
rf._callback(cb("rq:use:"+nonce))
rf._callback(cb("rq:skip:"+nonce))
rf._callback(cb("rq:send:"+nonce))
assert rf._get(1)["title"]=="Preserved title"
print("OK")
'''
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, DB_PATH=os.path.join(tmp, "t.db"), BOT_TOKEN="1:a", PYTHONIOENCODING="utf-8")
        env.pop("STATE_DB_PATH", None)
        a = subprocess.run([sys.executable, "-c", PRELUDE + first], cwd=HERE, env=env, capture_output=True, text=True, timeout=60)
        assert a.returncode == 0, a.stderr
        b = subprocess.run([sys.executable, "-c", PRELUDE + second, a.stdout.splitlines()[-1]], cwd=HERE,
                           env=env, capture_output=True, text=True, timeout=60)
        assert b.returncode == 0, b.stderr
        assert "OK" in b.stdout


EXTERNAL_ARTICLE_SCENARIO = r'''
import request_form as rf
from external_search import AccessStatus
from concurrent.futures import ThreadPoolExecutor

recipients=[]
def send(s, chat_id, text, **kwargs):
    recipients.append((chat_id,text,kwargs))
    log.append((text,kwargs))
    return NS(message_id=len(log))
T.send_message=send
T.delete_message=lambda *a,**k: None
d.upsert_user(5); d.upsert_user(9); d.upsert_user(8)
d.set_user_lang(5,"en"); d.set_user_lang(9,"en"); d.set_admin(9,True)
def callbacks():
    return [b.callback_data for row in log[-1][1]["reply_markup"].keyboard for b in row]
def data(prefix):
    return next(b for b in callbacks() if b.startswith(prefix))
def button_labels():
    return [b.text for row in log[-1][1]["reply_markup"].keyboard for b in row]

closed=SearchResult(title="Closed <paper> & its application",source="ads",identifier="2026ApJ...123L",
                    authors=["A. Example","B. Researcher"],publication_year=2026,journal="Example Journal",
                    doi="10.1234/closed",landing_page_url="https://example.org/article/closed",access_status=AccessStatus.CLOSED)
open_article=SearchResult(title="Open PDF",source="arxiv",identifier="2412.01234",
                          pdf_url="https://arxiv.org/pdf/2412.01234",access_status=AccessStatus.OPEN)
unknown=SearchResult(title="Missing PDF, unknown access",source="hal",identifier="hal-123")
closed_with_url=SearchResult(title="Closed despite link",source="ads",identifier="closed2",
                            pdf_url="https://arxiv.org/pdf/2412.01234",access_status=AccessStatus.CLOSED)
tok=ui._ctx_put("original search words", SearchField.AUTO)
ui._pages_put(tok,SearchPage([closed,open_article,unknown,closed_with_url],1,10,4,False),"original search words",SearchField.AUTO)

# Both deep-link and older inline details show the correct button.
ui.open_link(5,u,f"xs_{tok}_1_0")
assert "📝 Request this article" in button_labels() and "xs:close" in callbacks()
assert not any(x.startswith("xs:f:") for x in callbacks())
request=data("xs:q:")
assert len(request.encode()) <= 64
assert rf.count(5)==0 and not rf.is_active(5)
ui._callback(cb(f"xs:d:{tok}:1:1"))
assert any(x.startswith("xs:f:") for x in callbacks()) and not any(x.startswith("xs:q:") for x in callbacks())
ui._callback(cb(f"xs:q:{tok}:1:1"))   # forged request on a downloadable paper
assert "downloadable PDF" in log[-1][0] and not rf.is_active(5)
ui._callback(cb(f"xs:d:{tok}:1:3"))
assert data("xs:q:") == f"xs:q:{tok}:1:3"
ui._callback(cb(f"xs:d:{tok}:1:2"))
assert data("xs:q:") == f"xs:q:{tok}:1:2"

# Group attempts and expired result references cannot create a draft.
group=cb(request); group.message.chat=NS(id=-7,type="group")
ui._callback(group)
assert log[-1][1].get("show_alert") and "private chat" in log[-1][0] and not rf.is_active(5)
ui._callback(cb("xs:q:expired:1:0"))
assert log[-1][1].get("show_alert") and not rf.is_active(5)
ui._callback(cb(f"xs:q:{tok}:1:-1"))
assert not rf.is_active(5)

# The request button immediately shows a prefilled confirmation, not input steps.
bot.waiting_search.add(5)
ui._callback(cb(request))
assert 5 not in bot.waiting_search
form=rf._forms[5]
assert form["step"]=="confirm" and form["kind"]=="article" and form["title"]==closed.title
assert form["external_article"] and rf.count(5)==0
for v in ("NASA ADS","2026ApJ...123L","10.1234/closed","https://example.org/article/closed",
          "A. Example, B. Researcher","2026","Example Journal"):
    assert v in form["details"] and v in log[-1][0], (v,form,log[-1])
assert button_labels()==["✅ Confirm request","❌ Cancel"]
confirm=data("rq:send:"); cancel=data("rq:cancel:")
rf._callback(cb(cancel))
assert not rf.is_active(5) and rf.count(5)==0
rf._callback(cb(confirm))
assert rf.count(5)==0  # an old confirmation cannot submit a cancelled request
ui._callback(cb(request))
fresh=data("rq:send:")
assert fresh!=confirm and rf.count(5)==0
recipients.clear()
with ThreadPoolExecutor(max_workers=2) as pool:
    list(pool.map(lambda _:rf._callback(cb(fresh)),range(2)))
assert rf.count(5)==1 and not rf.is_active(5)
with rf._db() as conn:
    row=conn.execute("SELECT * FROM resource_requests WHERE user_id=5").fetchone()
assert row["kind"]=="article" and row["title"]==closed.title and row["status"]=="open"
for v in ("NASA ADS","2026ApJ...123L","10.1234/closed","https://example.org/article/closed"):
    assert v in row["details"]
assert any(uid==5 and "Request #" in text for uid,text,kw in recipients)
admin_messages=[text for uid,text,kw in recipients if uid==9]
assert len(admin_messages)==1 and "&lt;paper&gt; &amp;" in admin_messages[0] and "10.1234/closed" in admin_messages[0]
text,mk=rf.my_view(5,"en"); assert "Closed &lt;paper&gt;" in text and "Pending" in text

# Repeat request for the same open article uses the existing duplicate check.
ui._callback(cb(request)); fresh=data("rq:send:")
rf._callback(cb(fresh))
assert rf.count(5)==1 and any("already requested" in text.lower() for text,kw in log)

# Saved articles continue to work after the original result cache expires.
d.save_external(5,ui._item_key(unknown),ui._result_to_json(unknown))
saved=d.get_external_saved(5)[0]
d.save_external(8,ui._item_key(closed),ui._result_to_json(closed))
other=d.get_external_saved(8)[0]
ui._ctx.pop(tok,None)
ui._pages._d.pop(f"{tok}:1",None)
assert ui._pages_get(tok,1) is None
ui._callback(cb(f"xs:sq:{other['id']}"))
assert not rf.is_active(5) and rf.count(5)==1
ui._callback(cb(f"xs:sd:{saved['id']}"))
assert "📝 Request this article" in button_labels() and f"xs:sq:{saved['id']}" in callbacks()
d.set_user_lang(5,"fa"); bot.user_langs.pop(5,None)
ui._callback(cb(f"xs:sd:{saved['id']}"))
assert "📝 درخواست این مقاله" in button_labels()
ui._callback(cb(f"xs:sq:{saved['id']}"))
assert rf._forms[5]["title"]==unknown.title and "hal-123" in rf._forms[5]["details"]
assert button_labels()==["✅ تأیید درخواست","❌ لغو"]
rf._callback(cb(data("rq:send:")))
assert rf.count(5)==2

# Existing open-request limit also applies to automatically filled requests.
d.set_user_lang(5,"en"); bot.user_langs.pop(5,None)
for i in range(rf.MAX_OPEN-2):
    rid,why=rf._save(5,"book",f"Manual book {i}","")
    assert rid and not why
another=SearchResult(title="Another article",source="hal",identifier="hal-789")
d.save_external(5,ui._item_key(another),ui._result_to_json(another))
new_id=next(x["id"] for x in d.get_external_saved(5) if x["item_key"]==ui._item_key(another))
ui._callback(cb(f"xs:sq:{new_id}")); rf._callback(cb(data("rq:send:")))
assert rf.count(5)==rf.MAX_OPEN and "open requests" in log[-1][0]

# Extremely long or incomplete provider metadata remains within existing limits.
long=SearchResult(title="Long title " + "x"*900,source="ads",doi="10.1234/long",
                  authors=["Y"*200]*100,landing_page_url="https://example.org/"+"z"*1000)
rf.start_external_article(5,u,long,"NASA ADS")
draft=rf._forms[5]
assert len(draft["title"])<=rf.MAX_TITLE and len(draft["details"])<=rf.MAX_DETAILS
assert "10.1234/long" in draft["details"] and "Source: NASA ADS" in draft["details"]
assert "Full title: Long title" in draft["details"]
assert "https://example.org/" not in draft["details"]   # do not clip a long URL
rf.clear(5)
print("EXTERNAL ARTICLE OK")
'''


def test_external_article_one_tap_requests():
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, DB_PATH=os.path.join(tmp, "t.db"), BOT_TOKEN="1:a", PYTHONIOENCODING="utf-8")
        env.pop("STATE_DB_PATH", None)
        p = subprocess.run([sys.executable, "-c", PRELUDE + EXTERNAL_ARTICLE_SCENARIO], cwd=HERE, env=env,
                           capture_output=True, text=True, timeout=60)
        assert p.returncode == 0, p.stdout + p.stderr
        assert "EXTERNAL ARTICLE OK" in p.stdout


def test_external_article_confirmation_survives_restart():
    first = r'''
import request_form as rf
d.upsert_user(5)
r=SearchResult(title="Preserved external title",source="hal",identifier="hal-123",doi="10.1234/restart")
tok=ui._ctx_put("q",SearchField.AUTO)
ui._pages_put(tok,SearchPage([r],1,10,1,False),"q",SearchField.AUTO)
ui._callback(cb(f"xs:q:{tok}:1:0"))
assert rf.count(5)==0 and rf._forms[5]["step"]=="confirm"
print(rf._forms[5]["nonce"])
'''
    second = r'''
import request_form as rf
nonce=__import__("sys").argv[1]
assert rf._forms[5]["nonce"]==nonce and rf._forms[5]["external_article"]
rf._callback(cb("rq:send:"+nonce))
assert rf.count(5)==1 and rf._get(1)["title"]=="Preserved external title"
assert "10.1234/restart" in rf._get(1)["details"]
print("OK")
'''
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, DB_PATH=os.path.join(tmp, "t.db"), BOT_TOKEN="1:a", PYTHONIOENCODING="utf-8")
        env.pop("STATE_DB_PATH", None)
        a = subprocess.run([sys.executable, "-c", PRELUDE + first], cwd=HERE, env=env,
                           capture_output=True, text=True, timeout=60)
        assert a.returncode == 0, a.stdout + a.stderr
        b = subprocess.run([sys.executable, "-c", PRELUDE + second, a.stdout.splitlines()[-1]], cwd=HERE,
                           env=env, capture_output=True, text=True, timeout=60)
        assert b.returncode == 0, b.stdout + b.stderr
        assert "OK" in b.stdout
