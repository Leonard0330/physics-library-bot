"""Single source for shared menu icons and names. Change them here only."""

def _l(icon, fa, en):
    return {"fa": f"{icon} {fa}", "en": f"{icon} {en}"}

BOOKS     = _l("📚", "کتاب‌ها", "Books")
ARTICLES  = _l("📄", "مقاله‌ها", "Articles")
FIELDS    = _l("🌌", "حوزه‌های فیزیک", "Physics fields")
POPULAR   = _l("\u2b50\ufe0f", "پرطرفدارها", "Popular")
RECENT    = _l("🆕", "تازه‌افزوده‌ها", "Recently added")
SAVED     = _l("🔖", "ذخیره‌شده‌ها", "Saved")
DOWNLOADS = _l("📥", "دانلودها", "Downloads")
