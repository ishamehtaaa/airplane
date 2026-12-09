"""Your places, trips and limits, kept out of git.

They live in <data_dir>/settings.json (the server's data volume) and are
edited from the website's flights settings page. config.toml holds defaults
and scanner internals; any section saved here replaces the same section of
config.toml wholesale.

First run: if settings.json doesn't exist yet, it is created from whatever
config.toml has for these sections, so nothing is lost when moving over."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

EDITABLE = ("destinations", "travel_windows", "thresholds", "dashboard")
FILENAME = "settings.json"

_lock = threading.Lock()


def settings_path(raw: dict[str, Any], config_path: Path) -> Path:
    d = Path(raw.get("general", {}).get("data_dir", "var"))
    return (d if d.is_absolute() else config_path.parent / d) / FILENAME


def pick(data: dict[str, Any]) -> dict[str, Any]:
    return {k: data[k] for k in EDITABLE if k in data}


def overlay(raw: dict[str, Any], path: Path) -> dict[str, Any]:
    """config.toml's dict with settings.json laid over it (seeding the file
    from config.toml the first time)."""
    if not path.exists():
        seed = pick(raw)
        if seed:
            write(path, json.loads(json.dumps(seed, default=str)))
        return raw
    saved = json.loads(path.read_text(encoding="utf-8"))
    return {**raw, **pick(saved)}


def write(path: Path, settings: dict[str, Any]) -> None:
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(pick(settings), indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
