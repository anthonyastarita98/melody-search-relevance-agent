"""In-memory progress for work that keeps running after the request returns."""

from __future__ import annotations

import threading

_tasks: dict[str, dict] = {}
_lock = threading.Lock()
_counter = 0


def begin(tool: str, message: str) -> str:
    global _counter
    with _lock:
        _counter += 1
        task_id = f"task-{_counter}"
        _tasks[task_id] = {
            "id": task_id,
            "tool": tool,
            "status": "running",
            "done": 0,
            "total": 0,
            "percent": 0,
            "message": message,
            "error": "",
        }
    return task_id


def update(task_id: str, **fields) -> dict:
    with _lock:
        row = _tasks.get(task_id)
        if row is None:
            return {}
        row.update(fields)
        total = int(row.get("total") or 0)
        done = int(row.get("done") or 0)
        if total:
            row["percent"] = min(100, round(100 * done / total))
        return dict(row)


def finish(task_id: str, message: str, **fields) -> dict:
    fields.setdefault("status", "done")
    fields.setdefault("percent", 100)
    return update(task_id, message=message, **fields)


def fail(task_id: str, message: str) -> dict:
    return update(task_id, status="error", message=message, error=message)


def get(task_id: str) -> dict:
    with _lock:
        row = _tasks.get(task_id)
        return dict(row) if row else {}
