"""Inline mode, driven through the real bot module."""
import os
import subprocess
import sys
import tempfile

from test_restart_state import PRELUDE, HERE

SCENARIO = r'''
import inline_search as s
answers = []
T.answer_inline_query = lambda self, i, r, **k: answers.append((r, k))
T.delete_message = lambda *a: None
field = list(d.PHYSICS_FIELDS)[0]
ids = [d.add_resource(title=f"Electrodynamics <{n}>", author="Griffiths", language="en", physics_field=field) for n in range(45)]
def q(text, offset="", qid="1"):
    return NS(id=qid, query=text, offset=offset, from_user=NS(id=77, language_code="en"))

s.answer(q("g")); assert len(answers[-1][0]) == 20      # single-letter preview
answers.clear()
s.answer(q("griff"))                                   # prefix while typing
r, k = answers[-1]
assert len(r) == 20 and k["next_offset"] == "20" and "&lt;" in r[0].input_message_content.message_text
assert r[0].reply_markup.keyboard[0][0].url.endswith("start=in_" + r[0].id)
r[0].to_json()
s.answer(q("griff", "40")); assert len(answers[-1][0]) == 5 and answers[-1][1]["next_offset"] == ""
s.answer(q("electrodinamics")); assert answers[-1][0]   # typo is corrected
s.answer(q('"( OR *')); s.answer(q(""))                # odd input and empty query do not fail
assert len(answers) == 5, len(answers)
s.answer(q("zzzzqqq")); assert answers[-1][0] == [] and answers[-1][1]["button"].start_parameter.startswith("is_")
assert d.get_user_lang(77) is None                     # no user row created by typing
s._latest.clear()
s.answer(q("article: griff")); assert answers[-1][0] == []
s.answer(q("book: griff")); assert len(answers[-1][0]) == 20
s.answer(q("saved")); assert answers[-1][0] == [] and answers[-1][1]["cache_time"] == 0
d.toggle_bookmark(77, ids[0]); s.answer(q("saved")); assert len(answers[-1][0]) == 1
s.answer(q("new")); assert len(answers[-1][0]) == 20
s._latest[77] = "2"; n = len(answers); s.answer(q("griff", qid="1")); assert len(answers) == n
s._latest.clear()

# Full library ranking: match exact title, cross-language author, keyboard layout,
# metadata, DOI, and filtered matches that would otherwise fall outside the cap.
qm = "quantum_mechanics"
a = d.add_resource(title="Introduction to Quantum Mechanics", author="David J. Griffiths",
                   language="en", physics_field=qm, year=2018, file_id="testfile")
b = d.add_resource(title="مكانيك كوانتومي", author="آزمایش", language="fa", physics_field=qm, year=2024)
p = d.add_resource(title="Quantum Measurements", author="A. Researcher", language="en",
                   physics_field=qm, resource_type="article", doi="10.1234/abc.2024",
                   journal="Experimental Physics Review", publication_date="2024-06-03",
                   url="https://example.com/paper")
for n in range(s.MAX_RESULTS + 5):
    d.add_resource(title=f"Quantum Measurements Handbook {n}", author="Other",
                   language="en", physics_field=qm)
s._cache.clear()
def result_ids(text, uid=77):
    return [r["id"] for r in s.select(text, uid)[0]]
assert result_ids("Introduction to Quantum Mechanics")[0] == a
assert a in result_ids("quantom mechanics")
assert a in result_ids("book: گریفیتس lang:en field:QM")
assert b in result_ids("مکانیک کوانتومی lang:fa")
assert a in result_ids("لقهببهفاس")
assert result_ids("article: quantum measurements lang:en field:QM year:2024") == [p]
assert result_ids("article: Experimental Physics Review") == [p]
assert result_ids("https://doi.org/10.1234/abc.2024") == [p]
assert result_ids(d.get_display_id(d.get_resource(p))) == [p]
assert result_ids(d.get_display_id(d.get_resource(p))[1:]) == [p]
assert result_ids(f"#{p}") == [p]
assert result_ids("lang:fa book: field:QM year:۲۰۲۴") == [b]
assert result_ids("book: year:2024 field:QM") == [b]
assert result_ids("article: year:2024 field:QM") == [p]
assert result_ids("lang:not-a-language quantum") == []
assert s.parse("lang:not-a-language quantum").error == "lang"
assert len(result_ids("book: quantum")) == s.MAX_RESULTS
assert s.parse("history: book: lang:en griff").personal
assert result_ids("saved: griff") == [ids[0]]
assert result_ids("saved: griff", uid=78) == []
d.record_download(p, 77)
assert result_ids("history: article: quantum") == [p]
assert result_ids("history", uid=78) == []
assert result_ids("history: book:") == []
s.answer(q("history")); assert answers[-1][1]["cache_time"] == 0
s.answer(q("quantum", offset="not-a-number"))
assert len(answers[-1][0]) == s.PAGE
s.answer(q("quantum", offset="180"))
assert len(answers[-1][0]) == 20 and answers[-1][1]["next_offset"] == ""

# Shared cards include useful identifiers, document type, language, and availability.
d.rate_resource(77, p, 5)
s.answer(q("article: year:2024 field:QM"))
card = answers[-1][0][0]
assert "2024" in card.description and "English" in card.description and "Link" in card.description
assert "10.1234/abc.2024" in card.input_message_content.message_text
assert "⭐ 5.0 (1)" in card.input_message_content.message_text
assert "field:QM" in card.reply_markup.keyboard[1][0].switch_inline_query_current_chat
assert card.to_json()

# Use the exact original query even after more typing; don't mix users or filters.
s.answer(q("book: UnfindableXYZ lang:fa"))
old = answers[-1][1]["button"].start_parameter
s.answer(q("DifferentMissingWords"))
assert s._context(old, 77) == "book: UnfindableXYZ lang:fa"
assert s._context(old, 78) is None
user77 = NS(id=77, language_code="en", username="v", first_name="V")
log.clear()
bot.start(NS(from_user=user77, chat=NS(id=77), text=f"/start {old}", message_id=1, content_type="text"))
panel, kw = log[-1]
assert "UnfindableXYZ" in panel and "DifferentMissingWords" not in panel
buttons = [btn for row in kw["reply_markup"].keyboard for btn in row]
online = next(btn for btn in buttons if (btn.callback_data or "").startswith("online:"))
assert bot._retry_queries[online.callback_data.split(":")[1]] == "UnfindableXYZ"
assert any((btn.switch_inline_query_current_chat or "") == "book: lang:fa UnfindableXYZ" for btn in buttons)
for btn in buttons:
    wire = btn.to_dict()
    assert len(wire) > 1, wire  # telebot drops an empty switch_inline_query string
field_button = next(btn for btn in buttons if (btn.callback_data or "").startswith("is:fields:"))
s._field_panel(NS(id="field", data=field_button.callback_data, from_user=user77,
                  message=NS(chat=NS(id=77), message_id=1)))
assert any("book: lang:fa field:QM UnfindableXYZ" == btn.switch_inline_query_current_chat
           for row in log[-1][1]["reply_markup"].keyboard for btn in row)
s.answer(NS(id="fa", query="article: year:2024",
         offset="", from_user=NS(id=999, language_code="fa")))
assert "مقاله" in answers[-1][0][0].description and d.get_user_lang(999) is None

# Queries replaced during ranking are discarded, and the guide never posts fake results.
select = s.select
def slow(query, uid):
    s._latest[uid] = "newer"
    return select(query, uid)
s.select = slow
n = len(answers)
s.answer(q("griff", qid="old"))
assert len(answers) == n
s.select = select
s._latest.clear()
s.answer(q(""))
assert answers[-1][1]["button"].start_parameter == "inline"
log.clear()
bot.start(NS(from_user=u, chat=chat, text="/start inline", message_id=1, content_type="text"))
assert "Inline library search" in log[-1][0]
assert all(len(btn.to_dict()) > 1 for row in log[-1][1]["reply_markup"].keyboard for btn in row)


log.clear()
bot.start(NS(from_user=u, chat=chat, text=f"/start in_{ids[0]}", message_id=1, content_type="text"))
assert "Electrodynamics" in log[-1][0]
print("OK")
'''


def test_inline_mode():
    tmp = tempfile.mkdtemp()
    env = dict(os.environ, DB_PATH=os.path.join(tmp, "t.db"), BOT_TOKEN="1:a", PYTHONIOENCODING="utf-8")
    env.pop("STATE_DB_PATH", None)
    p = subprocess.run([sys.executable, "-c", PRELUDE + SCENARIO], cwd=HERE, env=env,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    assert "OK" in p.stdout
