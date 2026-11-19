"""Process-local read caches; the shared database revision crosses processes."""

from threading import RLock

from cachetools import TTLCache, cached

from .common import cache_size, cache_ttl


_caches = []


def api_cached(key):
    cache = TTLCache(cache_size, cache_ttl)
    lock = RLock()
    _caches.append((cache, lock))
    return cached(cache, key=key, lock=lock)


def clear_api_caches():
    for cache, lock in _caches:
        with lock:
            cache.clear()
