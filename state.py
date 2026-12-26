"""Small write-through persistence for the bot's in-memory state.

PersistentDict / PersistentSet behave like dict / set and copy every change to a
separate SQLite file (<DB_PATH>.state), so buttons and half-finished input
survive a restart. The library database itself is not touched.

Only assignments are saved. After changing a stored value in place, assign it
again:  v = d[k]; v.add(x); d[k] = v
"""
import json
import logging
import os
import sqlite3
import threading
from collections import OrderedDict
from collections.abc import MutableMapping, MutableSet

PATH = os.getenv("STATE_DB_PATH") or os.getenv("DB_PATH", "physics_library.db") + ".state"
log = logging.getLogger(__name__)
_lock = threading.RLock()
_conn = None


def _run(sql, args=()):
    """Run one statement. A storage problem is logged and never breaks the bot."""
    global _conn
    with _lock:
        try:
            if _conn is None:
                _conn = sqlite3.connect(PATH, check_same_thread=False)
                _conn.execute("CREATE TABLE IF NOT EXISTS state "
                              "(ns TEXT, k TEXT, v TEXT, PRIMARY KEY (ns, k))")
            with _conn:
                return _conn.execute(sql, args).fetchall()
        except sqlite3.Error as exc:
            log.warning("state: %s", exc)
            return []


class PersistentDict(MutableMapping):
    """Keys: int or str. Values: anything JSON can hold (encode/decode for the rest)."""

    def __init__(self, ns, encode=lambda v: v, decode=lambda v: v):
        self.ns, self._encode = ns, encode
        self._data = OrderedDict()
        for k, v in _run("SELECT k, v FROM state WHERE ns=? ORDER BY rowid", (ns,)):
            try:
                self._data[json.loads(k)] = decode(json.loads(v))
            except (ValueError, TypeError, KeyError) as exc:
                log.warning("state: skipped a bad row in %s: %s", ns, exc)

    def __getitem__(self, key):
        return self._data[key]

    def __setitem__(self, key, value):
        with _lock:
            self._data[key] = value
            _run("INSERT OR REPLACE INTO state VALUES (?,?,?)",
                 (self.ns, json.dumps(key), json.dumps(self._encode(value))))

    def __delitem__(self, key):
        with _lock:
            del self._data[key]
            _run("DELETE FROM state WHERE ns=? AND k=?", (self.ns, json.dumps(key)))

    def __iter__(self):
        return iter(list(self._data))

    def __len__(self):
        return len(self._data)

    def popitem(self, last=False):
        """Remove the oldest entry (or the newest with last=True)."""
        with _lock:
            if not self._data:
                raise KeyError("empty")     # what clear() expects
            key = next(reversed(self._data) if last else iter(self._data))
            return key, self.pop(key)


class PersistentSet(MutableSet):
    def __init__(self, ns):
        self._d = PersistentDict(ns)

    def __contains__(self, x):
        return x in self._d

    def __iter__(self):
        return iter(self._d)

    def __len__(self):
        return len(self._d)

    def add(self, x):
        if x not in self._d:
            self._d[x] = 1

    def discard(self, x):
        self._d.pop(x, None)
