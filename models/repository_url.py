import re
import unicodedata
from urllib.parse import quote


def repository_slug_part(value):
    """Normalize a provider name for a new Solder repository slug."""
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = value.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-zA-Z0-9]+", "-", value).strip("-").lower()


def is_repository_component(value):
    return (
        isinstance(value, str)
        and value not in {".", ".."}
        and re.fullmatch(r"[^/\\\x00-\x1f]+", value) is not None
    )


def artifact_url(base, slug, filename):
    """Build a launcher URL, encoding each path component exactly once."""
    return f"{str(base).rstrip('/')}/{quote(str(slug), safe='')}/{quote(str(filename), safe='')}"
