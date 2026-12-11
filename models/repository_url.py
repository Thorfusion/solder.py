from urllib.parse import quote


def artifact_url(base, slug, filename):
    """Build a launcher URL, encoding each path component exactly once."""
    return f"{str(base).rstrip('/')}/{quote(str(slug), safe='')}/{quote(str(filename), safe='')}"
