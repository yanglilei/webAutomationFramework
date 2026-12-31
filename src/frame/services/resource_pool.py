"""线程间共用的名额账本。等待队列按进入预留的先后顺序补足。"""
from hashlib import sha256
from threading import Lock

_lock = Lock()
_active = {}
_waiting = {}
_held = {}
_committed = set()
capacity = 100


def _key(username):
    return sha256(str(username).strip().encode()).hexdigest() if username else None


def _fill():
    # 已开始批次保留账号锁，实际启动仍受新容量限制。未开始批次重新计算整批预留。
    used = len(_active)
    keys = {v[1] for v in _active.values() if v[1]}
    for owner in _committed:
        used += len(_held[owner])
        keys.update(k for k in _held[owner] if k)
    for owner, wanted in _waiting.items():
        count = 0 if keys.intersection(wanted) or len(wanted) > capacity else max(0, capacity - used)
        _held[owner] = wanted[:count]
        used += len(_held[owner])
        keys.update(k for k in _held[owner] if k)


def set_capacity(value):
    global capacity
    with _lock:
        capacity = max(1, min(100, int(value)))
        _fill()


def request_batch(owner, accounts):
    """到期才进入预留队列。返回已预留人数，人数齐备也不会自行启动。"""
    keys = [_key(name) for name in accounts]
    if not keys or len(set(keys)) != len(keys):
        raise ValueError("批次账号为空或重复")
    with _lock:
        if owner not in _committed:
            _waiting[owner] = keys
            _fill()
        return len(_held[owner])


def commit_batch(owner):
    with _lock:
        if owner in _committed:
            return True
        _fill()
        if owner not in _waiting or len(_held[owner]) != len(_waiting[owner]):
            return False
        _committed.add(owner)
        del _waiting[owner]
        return True


def _drop(owner):
    _waiting.pop(owner, None)
    _held.pop(owner, None)
    _committed.discard(owner)
    _fill()


def unreserve(owner):
    with _lock:
        _drop(owner)


def reserve(owner, username, remote):
    key = _key(username)
    with _lock:
        if not remote and owner in _committed:
            if key not in _held[owner] or len(_active) >= capacity:
                return None
            _held[owner].remove(key)
            if not _held[owner]:
                del _held[owner]
                _committed.remove(owner)
        elif (len(_active) + sum(map(len, _held.values())) >= capacity or
              key and (any(v[1] == key for v in _active.values()) or
                       any(key in keys for keys in _held.values()))):
            return None
        ticket = object()
        _active[ticket] = owner, key, remote
        return ticket


def release(ticket):
    with _lock:
        _active.pop(ticket, None)
        _fill()


def finish(owner):
    with _lock:
        for ticket, value in list(_active.items()):
            if value[0] == owner:
                del _active[ticket]
        _drop(owner)


def _reserved():
    # A lower limit may suspend some members of an already committed batch.
    # Keep their account locks but count only slots actually available to them.
    return min(sum(map(len, _held.values())), max(0, capacity - len(_active)))


def suspended_logins():
    with _lock:
        return max(0, sum(len(_held[o]) for o in _committed) - max(0, capacity - len(_active)))


def usage():
    with _lock:
        remote = sum(1 for value in _active.values() if value[2])
        reserved = _reserved()
        return dict(local=len(_active)-remote, remote=remote, reserved=reserved,
                    free=max(0, capacity-len(_active)-reserved))


def snapshot():
    with _lock:
        local = [key for _, key, remote in _active.values() if not remote]
        slots = len(local) + _reserved()
        for keys in _held.values():
            local.extend(keys)
        return slots, sorted(k for k in local if k)
