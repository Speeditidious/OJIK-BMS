"""Small per-process LRU response cache with time and memory bounds."""

import sys
from collections import OrderedDict
from time import monotonic
from typing import Generic, TypeVar

from app.core.config import settings

K = TypeVar("K")
V = TypeVar("V")


def estimate_size(value: object) -> int:
    """Estimate the retained Python object graph, counting shared objects once."""
    seen: set[int] = set()
    stack = [value]
    total = 0
    while stack:
        item = stack.pop()
        identity = id(item)
        if identity in seen:
            continue
        seen.add(identity)
        total += sys.getsizeof(item)
        if isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, (tuple, list, set, frozenset)):
            stack.extend(item)
    return total


class ResponseCache(Generic[K, V]):
    """Bound response entries by count, estimated heap size and age."""

    def __init__(self, maxsize: int, ttl: float, max_bytes: int | None = None):
        self.maxsize = maxsize
        self.ttl = ttl
        self.max_bytes = settings.RESPONSE_CACHE_MAX_BYTES if max_bytes is None else max_bytes
        self.current_bytes = 0
        self._entries: OrderedDict[K, tuple[float, V, int]] = OrderedDict()

    def _remove(self, key: K) -> None:
        self.current_bytes -= self._entries.pop(key)[2]

    def get(self, key: K) -> V | None:
        """Return a cached value if it has not expired."""
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry[0] <= monotonic():
            self._remove(key)
            return None
        self._entries.move_to_end(key)
        return entry[1]

    def __setitem__(self, key: K, value: V) -> None:
        if key in self._entries:
            self._remove(key)
        size = estimate_size((key, value))
        if size > self.max_bytes or self.maxsize <= 0:
            return
        self._entries[key] = (monotonic() + self.ttl, value, size)
        self.current_bytes += size
        while len(self._entries) > self.maxsize or self.current_bytes > self.max_bytes:
            self._remove(next(iter(self._entries)))

    def __len__(self) -> int:
        return len(self._entries)

    def clear(self) -> None:
        """Discard all cached entries."""
        self._entries.clear()
        self.current_bytes = 0
