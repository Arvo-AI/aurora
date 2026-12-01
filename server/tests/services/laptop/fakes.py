"""A small in-memory stand-in for the Redis calls the laptop channel makes."""

import time


class FakeRedis:
    def __init__(self):
        self.lists = {}
        self.values = {}
        self.on_wait = None  # called when a blocking pop finds nothing

    # --- strings
    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.values:
            return None
        self.values[key] = str(value)
        return True

    def get(self, key):
        return self.values.get(key)

    def exists(self, key):
        return int(key in self.values or bool(self.lists.get(key)))

    def mget(self, keys):
        return [self.values.get(key) for key in keys]

    def delete(self, key):
        self.values.pop(key, None)
        self.lists.pop(key, None)

    def expire(self, key, seconds):
        return True

    # --- lists
    def rpush(self, key, value):
        self.lists.setdefault(key, []).append(value)

    def lpop(self, key):
        items = self.lists.get(key) or []
        return items.pop(0) if items else None

    def lrem(self, key, count, value):
        items = self.lists.get(key) or []
        if value in items:
            items.remove(value)
            return 1
        return 0

    def blpop(self, key, timeout=0):
        if not self.lists.get(key) and self.on_wait:
            self.on_wait()
        value = self.lpop(key)
        return (key, value) if value is not None else None

    def pipeline(self):
        return _Pipeline(self)


class _Pipeline:
    def __init__(self, client):
        self._client = client

    def __getattr__(self, name):
        method = getattr(self._client, name)

        def call(*args, **kwargs):
            method(*args, **kwargs)
            return self

        return call

    def execute(self):
        return []


def now():
    return time.time()
