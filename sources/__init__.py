"""Phone sources. Each module is independent, returns phones.Record objects, and is
selected with --only. Scoring, dedupe and writing happen once, in leadforge.py."""

ALL = ("onpage", "documents", "tenders", "directories", "registry")
DEFAULT = ("onpage", "documents")


def parse_only(value: str | None) -> tuple[str, ...]:
    """'a,b' -> ('a', 'b'), validated. None/empty -> the default set."""
    if not value:
        return DEFAULT
    names = tuple(dict.fromkeys(v.strip().lower() for v in value.split(",") if v.strip()))
    bad = [n for n in names if n not in ALL]
    if bad:
        raise ValueError(f"unknown source(s) for --only: {', '.join(bad)} (choose from {', '.join(ALL)})")
    return names
