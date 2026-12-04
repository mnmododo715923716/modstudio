"""Claude Code thinking effort (`claude --effort <level>`, levels as listed by Claude Code 2.1.312 --help)."""
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_EFFORT = "max"
LABELS = {"low": "低", "medium": "中", "high": "高", "xhigh": "很高", "max": "最高"}


def normalize(value: str | None) -> str:
    """A known level, else the default (old task files have no effort field)."""
    return value if value in EFFORTS else DEFAULT_EFFORT
