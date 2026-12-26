"""Inline mode, driven through the real bot module."""
import os
import subprocess
import sys
import tempfile

from test_restart_state import PRELUDE, HERE

SCENARIO = '''
import inline_search as s
answers = []
T.answer_inline_query = lambda self, i, r, **k: answers.append((r, k))
T.delete_message = lambda *a: None
field = list(d.PHYSICS_FIELDS)[0]
ids = [d.add_resource(title=f"Electrodynamics <{n}>", author="Griffiths", language="en", physics_field=field) for n in range(45)]
def q(text, offset="", qid="1"):
    return NS(id=qid, query=text, offset=offset, from_user=NS(id=77, language_code="en"))

s.answer(q("griff"))                                   # prefix while typing
r, k = answers[-1]
assert len(r) == 20 and k["next_offset"] == "20" and "&lt;" in r[0].input_message_content.message_text
assert r[0].reply_markup.keyboard[0][0].url.endswith("start=in_" + r[0].id)
r[0].to_json()
s.answer(q("griff", "40")); assert len(answers[-1][0]) == 5 and answers[-1][1]["next_offset"] == ""
s.answer(q("electrodinamics")); assert answers[-1][0]   # typo is corrected
s.answer(q('"( OR *')); s.answer(q(""))                # odd input and empty query do not fail
assert len(answers) == 5, len(answers)
s.answer(q("zzzzqqq")); assert answers[-1][0] == [] and answers[-1][1]["button"].start_parameter == "request"
assert d.get_user_lang(77) is None                     # no user row created by typing
s._latest[77] = "2"; n = len(answers); s.answer(q("griff", qid="1")); assert len(answers) == n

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
