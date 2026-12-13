from __future__ import annotations

import csv
import json
import os
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any


_state_lock = threading.RLock()


@contextmanager
def _locked(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with _state_lock, path.with_suffix(path.suffix + '.lock').open('a+b') as handle:
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b'0'); handle.flush()
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _write_atomic(path, state):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix=path.name + '.', suffix='.tmp', delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(state, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def _read_state(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    if not path.exists():
        return {
            "processed_message_ids": [],
            "skipped_message_ids": [],
            "processed_whatsapp_message_ids": [],
        }
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def load_state(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    if not path.exists():
        return _read_state(path)
    with _locked(path):
        return _read_state(path)


def save_state(path: str | Path, state: dict[str, Any]) -> None:
    path = Path(path)
    with _locked(path):
        _write_atomic(path, state)


def update_state(path: str | Path, mutate) -> dict[str, Any]:
    """Merge an update against the latest state while holding the writer lock."""
    path = Path(path)
    with _locked(path):
        state = _read_state(path)
        mutate(state)
        _write_atomic(path, state)
        return state


def append_log(path: str | Path, row: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "processed_at",
        "status",
        "source",
        "message_id",
        "email_date",
        "sender",
        "subject",
        "invoice_no",
        "invoice_date",
        "input_rows",
        "output_rows",
        "consolidated_rows",
        "output_file",
        "note",
    ]
    exists = path.exists()
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        if not exists:
            writer.writeheader()
        payload = {key: row.get(key, "") for key in fieldnames}
        payload["processed_at"] = payload["processed_at"] or datetime.now().isoformat(timespec="seconds")
        writer.writerow(payload)
