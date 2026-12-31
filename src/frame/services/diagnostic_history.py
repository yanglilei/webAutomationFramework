"""Bounded, local history for the desktop log page."""
import json
import logging
from logging.handlers import QueueListener, RotatingFileHandler
from pathlib import Path
from queue import Full, Queue


class History:
    def __init__(self, directory):
        self.path = Path(directory) / "desktop.jsonl"
        self.queue = Queue(maxsize=4096)
        self.sink = RotatingFileHandler(self.path, maxBytes=2*1024*1024, backupCount=3,
                                        encoding="utf-8", delay=True)
        self.listener = QueueListener(self.queue, self.sink)
        self.listener.start()
        self.dropped = 0

    def append(self, entry):
        # Only post-redaction fields. Keep records bounded even with long tracebacks.
        row = {k: (v[:8192] if isinstance(v, str) else v) for k, v in entry.items()}
        try:
            self.queue.put_nowait(logging.makeLogRecord({"msg": json.dumps(row, ensure_ascii=False)}))
        except Full:
            self.dropped += 1

    def close(self):
        self.queue.join()
        self.listener.stop()
        self.sink.close()

    def read(self, task_id="", remote_scope="", start=None, end=None):
        from collections import deque
        records = deque(maxlen=2000)
        for ext in (".3", ".2", ".1", ""):
            path = Path(str(self.path) + ext)
            try:
                with path.open(encoding="utf8", errors="replace") as stream:
                    for line in stream:
                        try:
                            row = json.loads(line)
                            if not isinstance(row, dict) or (task_id and row.get("task_id") != task_id):
                                continue
                            if remote_scope and row.get("remote_scope") != remote_scope:
                                continue
                            if not all(isinstance(row.get(k), str) for k in
                                       ("level", "username", "module", "message", "detail")):
                                continue
                            if not isinstance(row.get("created"), (float, int)) or not 0 < row["created"] < 4102444800:
                                continue
                            if start is not None and row["created"] < start:
                                continue
                            if end is not None and row["created"] >= end:
                                continue
                            if "line" in row:
                                records.append(row)
                        except ValueError:
                            continue
            except OSError:
                continue
        return list(records)
