from __future__ import annotations

import asyncio
from weakref import WeakValueDictionary


class UserLocks:
    """One lock per user, so that nobody waits for another user's operation."""

    def __init__(self) -> None:
        # Locks disappear by themselves once nobody holds or awaits them.
        self._locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()

    def get(self, user_id: int) -> asyncio.Lock:
        lock = self._locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[user_id] = lock
        return lock
