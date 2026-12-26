"""Text helpers shared by local and external search."""
import re


def truncate_description(desc: str, budget: int) -> str:
    ellipsis = "…"
    if len(desc) <= budget:
        return desc

    cut = budget - len(ellipsis)   # room left for content before the ellipsis
    if cut <= 0:
        return ellipsis

    candidate = desc[:cut]

    # 1. Paragraph boundary
    idx = candidate.rfind("\n\n")
    if idx > 0:
        return candidate[:idx].rstrip() + ellipsis

    # 2. Sentence boundary
    m = None
    for m in re.finditer(r"[.!?…](\s|$)", candidate):
        pass   # advance to the *last* match
    if m and m.end() > 0:
        return candidate[: m.end()].rstrip() + ellipsis

    # 3. Word boundary
    idx = candidate.rfind(" ")
    if idx > 0:
        return candidate[:idx].rstrip() + ellipsis

    # 4. Hard cut
    return candidate.rstrip() + ellipsis
