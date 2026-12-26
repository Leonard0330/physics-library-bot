"""Restart test: run the bot, stop the process, start a new one, press the old buttons."""
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))

PRELUDE = '''
from types import SimpleNamespace as NS
from datetime import date
import telebot
log = []
T = telebot.TeleBot
T.get_me = lambda s: NS(username="x")
T.infinity_polling = lambda s, *a, **k: None
T.send_message = lambda s, c, t, **k: (log.append((t, k)), NS(message_id=len(log)))[1]
T.edit_message_text = lambda s, t, *a, **k: log.append((t, k))
T.answer_callback_query = lambda s, i, t=None, **k: log.append((t or "", k))
import bot, database as d, external_search_ui as ui
from external_search import SearchPage, SearchResult, AccessStatus, SearchField
u = NS(id=5, language_code="en", username="u", first_name="n")
chat = NS(id=5)
def cb(data): return NS(id="1", data=data, from_user=u, message=NS(chat=chat, message_id=1))
def msg(text): return NS(from_user=u, chat=chat, text=text, content_type="text")
'''

FIRST = '''
d.upsert_user(5)
field = list(d.PHYSICS_FIELDS)[0]
for n in range(25):
    d.add_resource(title=f"Book {n:02}", author="A", language="en", physics_field=field)
bot.handle_books(msg("books"))
token = log[-1][1]["reply_markup"].keyboard[0][3].callback_data.split(":")[1]
bot.sf_lang_callback(cb("sf_lang:en"))
bot.sf_type_callback(cb("sf_type:book"))
bot.search_filter_callback(cb("sf:go"))
ui.start(5, u)
ui.handle_text(msg("\\u2b1c arXiv"))
x = ui._ctx_put("dark matter", SearchField.TITLE, ["arxiv"])
r = SearchResult(title="Saved paper", source="arxiv", published=date(2021, 3, 4),
                 access_status=AccessStatus.OPEN)
ui._pages_put(x, SearchPage([r], 1, 5, 1, False), "dark matter", SearchField.TITLE)
print(token, x)
'''

SECOND = '''
token, x = __import__("sys").argv[1:3]
assert 5 in bot.waiting_search and ui.is_waiting(5)
assert bot.search_filters[5] == {"language": "en", "resource_type": "book"}
assert ui._sel[5] == {"arxiv"}
log.clear(); bot.page_callback(cb(f"page:{token}:1"))
assert "Book 10" in log[-1][0], log
assert bot._ctx_save("search|new") != token
log.clear(); ui._callback(cb(f"xs:d:{x}:1:0"))
assert "Saved paper" in log[-1][0] and "2021-03-04" in log[-1][0], log
print("OK")
'''


def run(code, env, *args):
    return subprocess.run([sys.executable, "-c", PRELUDE + code, *args], cwd=HERE, env=env,
                          capture_output=True, text=True, timeout=60)


def test_state_survives_restart():
    tmp = tempfile.mkdtemp()
    env = dict(os.environ, DB_PATH=os.path.join(tmp, "t.db"), BOT_TOKEN="1:a", PYTHONIOENCODING="utf-8")
    env.pop("STATE_DB_PATH", None)
    first = run(FIRST, env)
    assert first.returncode == 0, first.stderr
    second = run(SECOND, env, *first.stdout.split()[-2:])
    # "Bot is running..." comes from bot.py; the tokens are printed last
    assert second.returncode == 0, second.stderr
    assert "OK" in second.stdout
