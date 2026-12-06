"""Tests for bounded response cache eviction and expiration."""

from app.utils.response_cache import ResponseCache


def test_cache_evicts_least_recently_used_entry():
    cache = ResponseCache(maxsize=2, ttl=60)
    cache["a"] = 1
    cache["b"] = 2
    assert cache.get("a") == 1
    cache["c"] = 3
    assert cache.get("b") is None
    assert cache.get("a") == 1
    assert cache.get("c") == 3


def test_cache_expires_entries(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("app.utils.response_cache.monotonic", lambda: clock[0])
    cache = ResponseCache(maxsize=2, ttl=10)
    cache["a"] = 1
    clock[0] = 10.0
    assert cache.get("a") is None
    assert len(cache) == 0


def test_cache_enforces_estimated_byte_budget_and_replacement():
    from app.utils.response_cache import estimate_size

    a = {"entries": ["a" * 100]}
    b = {"entries": ["b" * 100]}
    size_a = estimate_size(("a", a))
    size_b = estimate_size(("b", b))
    cache = ResponseCache(maxsize=10, ttl=60, max_bytes=max(size_a, size_b))
    cache["a"] = a
    cache["b"] = b
    assert cache.get("a") is None
    assert cache.get("b") == b
    assert cache.current_bytes <= cache.max_bytes
    cache["b"] = {"entries": []}
    assert cache.current_bytes == estimate_size(("b", {"entries": []}))
    cache.clear()
    assert cache.current_bytes == 0


def test_oversized_replacement_is_not_cached():
    cache = ResponseCache(maxsize=10, ttl=60, max_bytes=400)
    cache["key"] = 1
    assert cache.get("key") == 1
    cache["key"] = "x" * 1000
    assert cache.get("key") is None
    assert cache.current_bytes == 0


def test_expiry_releases_byte_budget(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("app.utils.response_cache.monotonic", lambda: clock[0])
    cache = ResponseCache(maxsize=10, ttl=10, max_bytes=1000)
    cache["a"] = {"value": "x"}
    assert cache.current_bytes > 0
    clock[0] = 10
    assert cache.get("a") is None
    assert cache.current_bytes == 0
