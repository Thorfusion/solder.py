"""Conservative comparisons for automatic updates. Manual selection stays unrestricted."""

import re


_VERSION = re.compile(r"v?([0-9]+(?:\.[0-9]+)*)(?:[-.]?(alpha|beta|rc)[.-]?([0-9]*))?", re.I)
_STAGE = {"alpha": 0, "beta": 1, "rc": 2, "release": 3}


def _version(value, minecraft, stored_mc, channel):
    text = str(value or "").strip().lower()
    if len(text) > 255:
        return None
    # Only strip a known Minecraft prefix, never arbitrary digits or fork names.
    for game in (stored_mc, minecraft):
        if game and text.startswith(prefix := str(game).lower() + "-"):
            text = text[len(prefix):]
            break
    match = _VERSION.fullmatch(text)
    if not match:
        return None
    numbers, stage, serial = match.groups()
    parts = [int(part) for part in numbers.split(".")]
    while parts and parts[-1] == 0:
        parts.pop()
    stage = stage or channel or "release"
    if stage not in _STAGE:
        return None
    return tuple(parts), _STAGE[stage], int(serial or 0)


def is_upgrade(current, candidate, minecraft=None, *, current_mc=None, candidate_mc=None,
               current_channel=None, candidate_channel=None):
    """Skip unknown formats, equivalent versions and moves to a less stable channel."""
    old = _version(current, minecraft, current_mc, current_channel)
    new = _version(candidate, minecraft, candidate_mc, candidate_channel)
    return old is not None and new is not None and new[1] >= old[1] and new > old
