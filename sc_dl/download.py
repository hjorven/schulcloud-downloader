"""Ordnerstruktur planen und Dateien parallel herunterladen."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from .api import AuthError, Cancelled, SchulCloudClient
from .crawler import FileItem

DEFAULT_WORKERS = 4
MAX_WORKERS = 8

INDEX_NAME = ".sc-dl-index.json"
_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_name(name: str, max_len: int = 120) -> str:
    """Macht einen Namen unter Windows, macOS und Linux als Datei-/Ordnername nutzbar."""
    cleaned = _INVALID.sub("_", name).strip().rstrip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        cleaned = "_"
    if cleaned.split(".")[0].upper() in _RESERVED:
        cleaned = "_" + cleaned
    if len(cleaned) > max_len:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            cleaned = stem[: max_len - len(ext) - 1].rstrip() + "." + ext
        else:
            cleaned = cleaned[:max_len].rstrip()
    return cleaned


def plan_paths(items: list[FileItem], out_dir: Path) -> list[tuple[FileItem, Path]]:
    """Ordnet jeder Datei einen eindeutigen Zielpfad zu (doppelte Namen bekommen " (2)" usw.)."""
    used: set[str] = set()
    planned: list[tuple[FileItem, Path]] = []
    for item in items:
        prefix = "Raum " if item.container_kind == "Raum" else ""
        parts = [safe_name(prefix + item.container_name), *(safe_name(f) for f in item.folders)]
        folder = out_dir.joinpath(*parts)
        name = safe_name(item.name)
        candidate = folder / name
        n = 2
        while str(candidate).lower() in used:
            stem, dot, ext = name.rpartition(".")
            candidate = folder / (f"{stem} ({n}).{ext}" if dot else f"{name} ({n})")
            n += 1
        used.add(str(candidate).lower())
        planned.append((item, candidate))
    return planned


def plan_selected(all_items: list[FileItem], selected: list[FileItem], out_dir: Path) -> list[tuple[FileItem, Path]]:
    """Zielpfade für eine Auswahl. Geplant wird über alle gefundenen Dateien, damit eine Datei immer
    denselben Namen bekommt, egal was sonst gerade ausgewählt ist (wichtig bei gleichnamigen Dateien)."""
    wanted = {id(item) for item in selected}
    return [(item, path) for item, path in plan_paths(all_items, out_dir) if id(item) in wanted]


@dataclass
class DownloadResult:
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    bytes: int = 0
    cancelled: bool = False
    errors: list[str] = field(default_factory=list)
    failed_items: list[FileItem] = field(default_factory=list)


@dataclass
class DownloadProgress:
    done: int = 0
    total: int = 0
    bytes_done: int = 0
    bytes_total: int = 0
    current: str = ""


def set_mtime(item: FileItem, target: Path) -> None:
    """Setzt das Änderungsdatum der Datei auf das aus der Schul-Cloud (praktisch zum Sortieren)."""
    stamp = item.updated or item.created
    if not stamp:
        return
    try:
        ts = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        os.utime(target, (ts, ts))
    except (ValueError, OSError, OverflowError):
        pass


class Index:
    """Merkt sich, welche Dateien schon geladen wurden, damit Wiederholungsläufe nur Neues holen."""

    def __init__(self, out_dir: Path):
        self.path = out_dir / INDEX_NAME
        self._lock = threading.Lock()
        try:
            self.data: dict[str, dict] = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            self.data = {}

    def is_current(self, item: FileItem, target: Path) -> bool:
        entry = self.data.get(item.key)
        if not entry or not target.exists():
            return False
        if entry.get("updated") != item.updated:
            return False
        if item.size is not None and target.stat().st_size != item.size:
            return False
        return True

    def record(self, item: FileItem, target: Path) -> None:
        with self._lock:
            self.data[item.key] = {"path": str(target), "updated": item.updated, "size": item.size}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)


def write_text_item(item: FileItem, target: Path) -> int:
    """Schreibt einen Aufgaben- oder Thementext, der schon beim Einsammeln geladen wurde."""
    data = item.content or b""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".part")
    tmp.write_bytes(data)
    tmp.replace(target)
    return len(data)


def download_all(
    client: SchulCloudClient,
    planned: list[tuple[FileItem, Path]],
    out_dir: Path,
    workers: int = DEFAULT_WORKERS,
    log: Callable[[str], None] = print,
    progress: Callable[[DownloadProgress], None] | None = None,
    cancel: threading.Event | None = None,
) -> DownloadResult:
    index = Index(out_dir)
    result = DownloadResult()
    todo: list[tuple[FileItem, Path]] = []
    for item, target in planned:
        if index.is_current(item, target):
            result.skipped += 1
        else:
            todo.append((item, target))

    state = DownloadProgress(total=len(todo), bytes_total=sum(item.size or 0 for item, _ in todo))
    lock = threading.Lock()
    stop = threading.Event()
    last_emit = 0.0

    def should_stop() -> bool:
        return stop.is_set() or (cancel is not None and cancel.is_set())

    def emit(force: bool = False) -> None:
        nonlocal last_emit
        if not progress:
            return
        with lock:
            now = time.monotonic()
            if not force and now - last_emit < 0.15:
                return
            last_emit = now
            snapshot = DownloadProgress(**vars(state))
        progress(snapshot)

    def on_bytes(n: int) -> None:
        with lock:
            state.bytes_done += n
        emit()

    def fetch(item: FileItem, target: Path) -> int:
        if should_stop():
            raise Cancelled()
        with lock:
            state.current = target.name
        if item.source == "text":
            size = write_text_item(item, target)
            on_bytes(size)
        elif item.source == "legacy":
            url = client.legacy_signed_url(item.ref)
            size = client.download_to(url, target, authenticated=False, on_bytes=on_bytes, should_stop=should_stop)
        else:
            size = client.download_to(item.ref, target, authenticated=True, on_bytes=on_bytes, should_stop=should_stop)
        set_mtime(item, target)
        return size

    emit(force=True)
    total = len(todo)
    try:
        with ThreadPoolExecutor(max_workers=min(max(1, workers), MAX_WORKERS), thread_name_prefix="sc-dl-laden") as pool:
            futures = {pool.submit(fetch, item, target): (item, target) for item, target in todo}
            try:
                for fut in as_completed(futures):
                    item, target = futures[fut]
                    rel = target.relative_to(out_dir)
                    try:
                        size = fut.result()
                    except Cancelled:
                        result.cancelled = True
                        continue
                    except AuthError:
                        raise
                    except Exception as err:  # noqa: BLE001 - einzelne Fehler brechen den Lauf nicht ab
                        result.failed += 1
                        result.failed_items.append(item)
                        result.errors.append(f"{rel.as_posix()}: {err}")
                        with lock:
                            state.done += 1
                            done = state.done
                            # Die Größe der Datei wurde eingeplant, kommt aber nicht mehr.
                            state.bytes_total = max(state.bytes_done, state.bytes_total - (item.size or 0))
                        log(f"[{done}/{total}] FEHLER {rel}: {err}")
                    else:
                        index.record(item, target)
                        result.downloaded += 1
                        result.bytes += size
                        with lock:
                            state.done += 1
                            done = state.done
                            # Wich die echte Größe von der angekündigten ab, die Gesamtsumme nachziehen.
                            state.bytes_total = max(state.bytes_done, state.bytes_total + size - (item.size or 0))
                        log(f"[{done}/{total}] {rel}")
                        if done % 20 == 0:
                            index.save()
                    emit(force=True)
            except BaseException:
                # Anmeldung abgelaufen oder Strg+C: laufende Downloads sofort beenden.
                stop.set()
                for other in futures:
                    other.cancel()
                raise
    finally:
        index.save()
    if cancel is not None and cancel.is_set():
        result.cancelled = True
    return result
