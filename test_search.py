"""Local search: typos, Persian spellings, sound-alike names, wrong keyboard layout."""
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCENARIO = r'''
import database as d
d.init_db()
field = list(d.PHYSICS_FIELDS)[0]
for title, author, lang in [
        ("Introduction to Quantum Mechanics", "David J. Griffiths", "en"),
        ("Modern Quantum Mechanics", "J. J. Sakurai", "en"),
        ("Classical Electrodynamics", "John David Jackson", "en"),
        ("The Feynman Lectures on Physics", "Richard Feynman", "en"),
        ("Black Holes and Spacetime", "Kip Thorne", "en"),
        ("مكانيك كوانتومي", "زتيلي", "fa"),
        ("مکانیک کلاسیک", "فاطمه احمدی", "fa")]:
    d.add_resource(title=title, author=author, language=lang, physics_field=field)
for query, want in {
        "quantom mechanics": "Modern Quantum", "grifits": "Introduction", "jakson": "Electrodynamics",
        "fynman lectures": "Feynman", "گریفیتس": "Introduction", "جکسون": "Electrodynamics",
        "ساکورایی": "Modern", "مکانیک کوانتومی": "مكانيك", "سیاه چاله": "Black Holes",
        "لقهببهفاس": "Introduction", "jackson pdf": "Electrodynamics",
        "دانلود کتاب مکانیک کلاسیک": "کلاسیک"}.items():
    got = [r["title"] for r in d.search_resources(query=query, limit=5)]
    assert any(want in t for t in got), (query, got)
for query in ("zzzzzz", "cooking", "تاریخ ادبیات"):
    assert not d.search_resources(query=query), query
print("OK")
'''


def test_search_quality():
    env = dict(os.environ, DB_PATH=os.path.join(tempfile.mkdtemp(), "s.db"), PYTHONIOENCODING="utf-8")
    p = subprocess.run([sys.executable, "-c", SCENARIO], cwd=HERE, env=env,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    assert "OK" in p.stdout
