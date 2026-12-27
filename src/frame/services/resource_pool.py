"""In-process reservations shared by all batch threads. No network dependency."""
from hashlib import sha256
from threading import Lock

_lock = Lock()
_active = {}
capacity = 100


def reserve(owner, username, remote):
    key = sha256(str(username).strip().encode()).hexdigest() if username else None
    with _lock:
        if len(_active) >= capacity or (key and any(v[1] == key for v in _active.values())):
            return None
        ticket = object()
        _active[ticket] = owner, key, remote
        return ticket


def release(ticket):
    with _lock:
        _active.pop(ticket, None)


def finish(owner):
    with _lock:
        for ticket, value in list(_active.items()):
            if value[0] == owner:
                del _active[ticket]


def snapshot():
    with _lock:
        local = [key for _, key, remote in _active.values() if not remote]
        return len(local), sorted(k for k in local if k)
