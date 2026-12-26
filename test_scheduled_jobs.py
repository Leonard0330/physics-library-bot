"""Daily backup (opt-in) and weekly digest, with a controlled clock."""
import os
import subprocess
import sys
import tempfile

from test_restart_state import PRELUDE, HERE

SCENARIO = '''
import time
from datetime import datetime, timedelta
import scheduled_jobs as j
files, texts = [], []
T.send_document = lambda s, c, f, **k: files.append(c)
T.send_message = lambda s, c, t, **k: texts.append((c, t))
for uid in (5, 8, 9):
    d.upsert_user(uid)
d.set_admin(8, True); d.set_admin(9, True)
now = datetime.now().replace(hour=12)

# backup: nobody until asked, then only those who asked, once a day
j._last.clear(); j.run_backup(now); assert files == []
def cmd(uid): j._toggle(NS(from_user=NS(id=uid), chat=NS(id=uid)))
cmd(5); cmd(9)                                    # 5 is not an admin
j.run_backup(now); j.run_backup(now); assert files == [9], files
j.run_backup(now + timedelta(days=1)); assert files == [9, 9]
d.set_admin(9, False); j.run_backup(now + timedelta(days=2)); assert files == [9, 9]

# digest: one message per subscriber, once per week
field = list(d.PHYSICS_FIELDS)[0]
d.toggle_subscription(5, field)
j._last.pop("digest", None); j.run_digest(now)          # first start only sets the clock
for n in range(20):
    d.add_resource(title=f"New <{n}>", author="A", language="en", physics_field=field)
time.sleep(1.1); texts.clear()
j.run_digest(now); assert texts == []
j.run_digest(now + timedelta(days=7))
assert len(texts) == 1 and texts[0][0] == 5 and "&lt;19&gt;" in texts[0][1] and "5" in texts[0][1]
j.run_digest(now + timedelta(days=7)); assert len(texts) == 1
print("OK")
'''


def test_scheduled_jobs():
    tmp = tempfile.mkdtemp()
    env = dict(os.environ, DB_PATH=os.path.join(tmp, "t.db"), BOT_TOKEN="1:a", PYTHONIOENCODING="utf-8",
               BACKUP_HOUR="3")
    env.pop("STATE_DB_PATH", None)
    p = subprocess.run([sys.executable, "-c", PRELUDE.replace("import bot, ", "import telebot.types\nimport threading\nthreading.Thread.start = lambda self: None\nimport bot, ") + SCENARIO],
                       cwd=HERE, env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    assert "OK" in p.stdout
