"""Fails when an old label or a second name for the same thing comes back."""
import pathlib

BANNED = ["Most popular", "Top Books", "Top Resources", "Recently Added", "Bookmarks",
          "📥 History", "Subscribe to this", "محبوب‌ترین", "جدیدترین", "تاریخچه دانلود",
          "📰 مقاله", "📰 Articles", "🧭", "🔥", "✨", "🏆", "📂 Type", "📂 نوع", "🌐 URL"]

bad = []
for name in ("bot.py", "admin.py", "my_library.py", "inline_search.py", "request_form.py"):
    text = pathlib.Path(__file__).with_name(name).read_text(encoding="utf-8")
    if name == "bot.py":  # the alias table lists old labels on purpose
        start = text.index("_OLD_LABEL_ALIASES = {")
        text = text[:start] + text[text.index("\n}\n", start):]
    bad += [f"{name}: {word}" for word in BANNED if word in text]
assert not bad, "\n".join(bad)
print("UI labels are consistent")
