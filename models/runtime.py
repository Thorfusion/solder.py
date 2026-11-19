"""Deployment modes and worker settings without application or database imports."""

from dataclasses import dataclass
import os


def _enabled(value):
    return str(value or "").strip().lower() in {"true", "t", "1", "yes", "y"}


def _positive_integer(environ, name, default):
    value = environ.get(name)
    if value is None or not str(value).strip():
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a positive integer") from None
    if number < 1:
        raise ValueError(f"{name} must be a positive integer")
    return number


@dataclass(frozen=True)
class RuntimeSettings:
    api_only: bool
    management_only: bool
    write_api: bool
    workers: int
    threads: int

    @property
    def management_enabled(self):
        return not self.api_only

    @property
    def read_api_enabled(self):
        return not self.management_only

    @classmethod
    def from_environment(cls, environ=None):
        if environ is None:
            environ = os.environ
        api_only = _enabled(environ.get("API_ONLY"))
        management_only = _enabled(environ.get("MANAGEMENT_ONLY"))
        if api_only and management_only:
            raise ValueError("API_ONLY and MANAGEMENT_ONLY cannot both be enabled")
        return cls(
            api_only=api_only,
            management_only=management_only,
            write_api=_enabled(environ.get("WRITE_API") or environ.get("WRITABLE_API")),
            workers=_positive_integer(environ, "GUNICORN_WORKERS", 2 if api_only else 1),
            threads=_positive_integer(environ, "GUNICORN_THREADS", 4 if api_only else 8),
        )
