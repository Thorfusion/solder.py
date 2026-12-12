import re
from urllib.parse import quote


def is_repository_component(value):
    return (
        isinstance(value, str)
        and value not in {".", ".."}
        and re.fullmatch(r"[^/\\\x00-\x1f]+", value) is not None
    )


def artifact_url(base, slug, filename):
    """Build a launcher URL, encoding each path component exactly once."""
    return f"{str(base).rstrip('/')}/{quote(str(slug), safe='')}/{quote(str(filename), safe='')}"
