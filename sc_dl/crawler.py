"""Sammelt alle Datei-Fundstellen aus Kursen und Räumen ein, ohne etwas herunterzuladen."""

from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .api import ApiError, AuthError, Cancelled, SchulCloudClient
from .texts import LESSON_FILE, TASK_FILE, lesson_page, task_page
from .util import files_word

DEFAULT_WORKERS = 6
CARD_CHUNK = 20

LEGACY_FILE_LINK = re.compile(r"file=([0-9a-fA-F]{24})")


@dataclass
class FileItem:
    container_kind: str  # "Kurs" oder "Raum"
    container_name: str
    folders: list[str]  # Unterordner innerhalb des Kurses/Raums
    topic: str  # Text, auf den der Themen-Filter angewendet wird
    name: str
    size: int | None
    mime: str | None
    created: str | None
    updated: str | None
    source: str  # "v3" (files-storage), "legacy" (alte Kursdateien) oder "text" (Aufgaben-/Thementext)
    ref: str  # Download-Pfad (v3) bzw. Datei-ID (legacy)
    file_id: str = ""
    content: bytes | None = None  # nur bei "text": der fertige Dateiinhalt

    @property
    def key(self) -> str:
        return f"{self.source}:{self.file_id or self.ref}:{'/'.join(self.folders)}"


@dataclass
class CrawlReport:
    items: list[FileItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    containers: list[tuple[str, str]] = field(default_factory=list)  # (Art, Name)


Log = Callable[[str], None]
Progress = Callable[[int, int, int], None]  # (fertige Kurse/Räume, Kurse/Räume gesamt, gefundene Dateien)


class _Slot:
    """Platzhalter in der Ergebnisliste.

    Die Anfragen laufen gleichzeitig, die Dateien sollen aber in derselben Reihenfolge erscheinen wie
    in der Schul-Cloud. Jede Teilaufgabe schreibt deshalb nur in ihren eigenen Slot; am Ende werden
    die Slots der Reihe nach ausgelesen.
    """

    __slots__ = ("parts",)

    def __init__(self) -> None:
        self.parts: list[Any] = []

    def add(self, item: FileItem) -> None:
        self.parts.append(item)

    def child(self) -> "_Slot":
        slot = _Slot()
        self.parts.append(slot)
        return slot

    def flatten(self, out: list[FileItem]) -> None:
        for part in self.parts:
            if isinstance(part, _Slot):
                part.flatten(out)
            else:
                out.append(part)


@dataclass
class _Group:
    """Ein Kurs oder Raum, solange er durchsucht wird."""

    kind: str
    name: str
    pending: int = 0
    files: int = 0
    legacy: dict[str, FileItem] = field(default_factory=dict)  # alte Kursdateien nach ID
    links: list[tuple[_Slot, list[str], list[str], str]] = field(default_factory=list)


def _nolog(_: str) -> None:
    pass


def _matches_any(name: str, needles: Iterable[str] | None) -> bool:
    if not needles:
        return True
    low = name.lower()
    return any(n.lower() in low for n in needles)


class Crawler:
    def __init__(
        self,
        client: SchulCloudClient,
        log: Log = _nolog,
        include_courses: bool = True,
        include_rooms: bool = True,
        include_legacy_files: bool = True,
        container_filter: list[str] | None = None,
        include_texts: bool = True,
        workers: int = DEFAULT_WORKERS,
        progress: Progress | None = None,
        cancel: threading.Event | None = None,
    ):
        self.client = client
        self.log = log
        self.include_courses = include_courses
        self.include_rooms = include_rooms
        self.include_legacy_files = include_legacy_files
        self.include_texts = include_texts
        self.container_filter = container_filter
        self.workers = max(1, workers)
        self.progress = progress
        self.cancel = cancel
        self.report = CrawlReport()
        self.school_id = ""
        self._cv = threading.Condition()
        self._pool: ThreadPoolExecutor | None = None
        self._pending = 0
        self._error: BaseException | None = None
        self._abort = False
        self._total = 0
        self._done = 0
        self._found = 0

    # ------------------------------------------------------------- Helfer
    def _warn(self, msg: str) -> None:
        self.report.warnings.append(msg)
        self.log(f"Hinweis: {msg}")

    def _safe(self, what: str, fn: Callable[[], Any], default: Any) -> Any:
        if self._abort:  # nach Abbruch oder Fehler keine weiteren Anfragen mehr starten
            raise Cancelled()
        try:
            return fn()
        except AuthError:
            raise
        except ApiError as err:
            if err.status not in (403, 404):
                self._warn(f"{what}: {err}")
            return default

    def _emit(self) -> None:
        if self.progress:
            with self._cv:
                state = (self._done, self._total, self._found)
            self.progress(*state)

    def _add(self, group: _Group, slot: _Slot, item: FileItem) -> None:
        slot.add(item)
        with self._cv:
            group.files += 1
            self._found += 1

    # ------------------------------------------------ gleichzeitige Aufgaben
    def _spawn(self, group: _Group, fn: Callable[..., None], *args: Any) -> None:
        """Stellt eine Teilaufgabe in die Warteschlange. Aufgaben warten nie aufeinander."""
        with self._cv:
            if self._abort or self._pool is None:
                return
            self._pending += 1
            group.pending += 1
            try:
                self._pool.submit(self._run_task, group, fn, args)
            except RuntimeError:  # Pool wird gerade beendet
                self._pending -= 1
                group.pending -= 1

    def _run_task(self, group: _Group, fn: Callable[..., None], args: tuple[Any, ...]) -> None:
        failed = False
        try:
            if not self._abort and self._error is None:
                fn(*args)
        except BaseException as err:  # noqa: BLE001 - wird im Hauptthread erneut ausgelöst
            failed = True
            with self._cv:
                if self._error is None:
                    self._error = err
        try:
            with self._cv:
                group.pending -= 1
                group_done = group.pending == 0
            if group_done and not failed and not self._abort and self._error is None:
                self._finish_group(group)
        except BaseException as err:  # noqa: BLE001
            with self._cv:
                if self._error is None:
                    self._error = err
        finally:
            with self._cv:
                self._pending -= 1
                self._cv.notify_all()

    def _finish_group(self, group: _Group) -> None:
        # Erst jetzt sind alle alten Kursdateien bekannt: Links aus den Themen auflösen.
        for slot, file_ids, folders, title in group.links:
            for file_id in file_ids:
                original = group.legacy.get(file_id)
                if original is None:
                    continue
                self._add(
                    group,
                    slot,
                    FileItem(
                        container_kind=group.kind,
                        container_name=group.name,
                        folders=list(folders),
                        topic=title,
                        name=original.name,
                        size=original.size,
                        mime=original.mime,
                        created=original.created,
                        updated=original.updated,
                        source="legacy",
                        ref=original.ref,
                        file_id=original.file_id,
                    ),
                )
        with self._cv:
            self._done += 1
        self.log(f"{group.kind}: {group.name} ({files_word(group.files)})")
        self._emit()

    def _wait(self) -> None:
        with self._cv:
            while self._pending and self._error is None:
                if self.cancel is not None and self.cancel.is_set():
                    raise Cancelled()
                self._cv.wait(0.1)
            if self._error is not None:
                raise self._error

    # -------------------------------------------------------------- Ablauf
    def run(self) -> CrawlReport:
        me = self.client.me()
        self.school_id = (me.get("school") or {}).get("id", "")
        root = _Slot()
        self._pool = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="sc-dl-suche")
        try:
            if self.include_courses:
                for course in self.client.courses():
                    if not _matches_any(course.get("title", ""), self.container_filter):
                        continue
                    if course.get("isLocked"):
                        self._warn(f"Kurs gesperrt, übersprungen: {course.get('title')}")
                        continue
                    self._start("Kurs", course.get("title") or course["id"], root.child(), self._course, course)
            if self.include_rooms:
                for room in self._safe("Räume", self.client.rooms, []):
                    if not _matches_any(room.get("name", ""), self.container_filter):
                        continue
                    self._start("Raum", room.get("name") or room["id"], root.child(), self._room, room)
            self._emit()
            self._wait()
            self._emit()
        except BaseException:
            self._abort = True
            raise
        finally:
            self._pool.shutdown(wait=True, cancel_futures=True)
            self._pool = None
        root.flatten(self.report.items)
        return self.report

    def _start(self, kind: str, name: str, slot: _Slot, fn: Callable[..., None], obj: dict[str, Any]) -> None:
        group = _Group(kind, name)
        self.report.containers.append((kind, name))
        with self._cv:
            self._total += 1
        self._spawn(group, fn, group, slot, obj)

    def _v3_files(
        self, group: _Group, slot: _Slot, school_id: str, parent_type: str, parent_id: str, folders: list[str], topic: str
    ) -> None:
        records = self._safe(
            f"Dateien {parent_type}/{parent_id}",
            lambda: self.client.list_files(school_id, parent_type, parent_id),
            [],
        )
        for rec in records:
            if rec.get("deletedSince") or rec.get("isUploading"):
                continue
            if rec.get("securityCheckStatus") == "blocked":
                self._warn(f"Datei vom Virenscanner blockiert, übersprungen: {rec.get('name')}")
                continue
            self._add(
                group,
                slot,
                FileItem(
                    container_kind=group.kind,
                    container_name=group.name,
                    folders=list(folders),
                    topic=topic,
                    name=rec.get("name") or rec["id"],
                    size=rec.get("size"),
                    mime=rec.get("mimeType"),
                    created=rec.get("createdAt"),
                    updated=rec.get("contentLastModifiedAt") or rec.get("updatedAt"),
                    source="v3",
                    ref=SchulCloudClient.file_download_path(rec),
                    file_id=rec["id"],
                ),
            )

    def _course(self, group: _Group, slot: _Slot, course: dict[str, Any]) -> None:
        legacy_slot = slot.child()
        has_legacy = False
        if self.include_legacy_files:
            entries = self._safe(
                f"Kursdateien {group.name}", lambda: self.client.list_legacy_files(course["id"], None), []
            )
            has_legacy = bool(entries)
            self._legacy_entries(group, legacy_slot, entries, course["id"], ["Kursdateien"], 0)

        board = self._safe(f"Kurs-Übersicht {group.name}", lambda: self.client.course_room_board(course["id"]), {})
        lesson_no = 0
        for element in board.get("elements", []):
            etype = element.get("type")
            content = element.get("content") or {}
            if etype == "lesson":
                lesson_no += 1
                # Ohne alte Kursdateien gibt es keine Links darauf (und ohne Texte dann gar keine Abfrage des Themas).
                self._spawn(group, self._lesson, group, slot.child(), content, lesson_no, has_legacy)
            elif etype == "task":
                self._spawn(group, self._task, group, slot.child(), content)
            elif etype == "column-board":
                title = content.get("title") or "Board"
                self._spawn(
                    group, self._board, group, slot.child(), content["columnBoardId"], self.school_id, f"Board - {title}"
                )

    def _text_item(
        self, group: _Group, folders: list[str], topic: str, name: str, page: bytes, source_id: str, content: dict[str, Any]
    ) -> FileItem:
        return FileItem(
            container_kind=group.kind,
            container_name=group.name,
            folders=list(folders),
            topic=topic,
            name=name,
            size=len(page),
            mime="text/html",
            created=content.get("createdAt"),
            updated=content.get("updatedAt"),
            source="text",
            ref="",
            file_id=source_id,
            content=page,
        )

    def _task(self, group: _Group, slot: _Slot, content: dict[str, Any]) -> None:
        title = content.get("name") or content["id"]
        folders = ["Aufgaben", title]
        # Der Text über der Aufgabe kommt als eigene Datei mit in den Ordner der Aufgabe.
        page = task_page(group.name, content) if self.include_texts else None
        if page:
            self._add(group, slot, self._text_item(group, folders, title, TASK_FILE, page, content["id"], content))
        self._v3_files(group, slot.child(), self.school_id, "tasks", content["id"], folders, title)

    def _lesson(self, group: _Group, slot: _Slot, content: dict[str, Any], number: int, with_links: bool) -> None:
        title = content.get("name") or content["id"]
        folders = ["Themen", f"{number:02d} {title}"]
        text_slot = slot.child()
        self._v3_files(group, slot.child(), self.school_id, "lessons", content["id"], folders, title)
        if not with_links and not self.include_texts:
            return
        lesson = self._safe(f"Thema {title}", lambda: self.client.lesson(content["id"]), {})
        page = lesson_page(group.name, title, lesson) if self.include_texts else None
        if page:
            self._add(group, text_slot, self._text_item(group, folders, title, LESSON_FILE, page, content["id"], content))
        if not with_links:
            return
        # In Themen eingebettete Links auf alte Kursdateien dem Thema zuordnen.
        file_ids: list[str] = []
        for part in lesson.get("contents", []) or []:
            text = str((part.get("content") or {}).get("text", ""))
            for file_id in LEGACY_FILE_LINK.findall(text):
                if file_id not in file_ids:
                    file_ids.append(file_id)
        if file_ids:
            link_slot = slot.child()
            with self._cv:
                group.links.append((link_slot, file_ids, folders, title))

    def _legacy_dir(
        self, group: _Group, slot: _Slot, owner_id: str, folders: list[str], parent_id: str, depth: int
    ) -> None:
        if depth > 20:
            self._warn(f"Ordner zu tief verschachtelt, abgebrochen: {'/'.join(folders)}")
            return
        entries = self._safe(
            f"Kursdateien {group.name}", lambda: self.client.list_legacy_files(owner_id, parent_id), []
        )
        self._legacy_entries(group, slot, entries, owner_id, folders, depth)

    def _legacy_entries(
        self, group: _Group, slot: _Slot, entries: list[dict[str, Any]], owner_id: str, folders: list[str], depth: int
    ) -> None:
        for entry in entries:
            entry_id = str(entry.get("_id") or entry.get("id"))
            if entry.get("isDirectory"):
                sub = folders + [entry.get("name") or entry_id]
                self._spawn(group, self._legacy_dir, group, slot.child(), owner_id, sub, entry_id, depth + 1)
                continue
            item = FileItem(
                container_kind=group.kind,
                container_name=group.name,
                folders=list(folders),
                topic="/".join(folders[1:]),
                name=entry.get("name") or entry_id,
                size=entry.get("size"),
                mime=entry.get("type"),
                created=entry.get("createdAt"),
                updated=entry.get("updatedAt"),
                source="legacy",
                ref=entry_id,
                file_id=entry_id,
            )
            with self._cv:
                group.legacy[entry_id] = item
            self._add(group, slot, item)

    def _room(self, group: _Group, slot: _Slot, room: dict[str, Any]) -> None:
        school_id = room.get("schoolId") or self.school_id
        boards = self._safe(f"Boards von Raum {group.name}", lambda: self.client.room_boards(room["id"]), [])
        for board in boards:
            title = board.get("title") or "Board"
            self._spawn(group, self._board, group, slot.child(), board["id"], school_id, f"Board - {title}")

    def _board(self, group: _Group, slot: _Slot, board_id: str, school_id: str, board_folder: str) -> None:
        board = self._safe(f"{board_folder} ({group.name})", lambda: self.client.board(board_id), {})
        columns = board.get("columns", []) or []
        per_column = [[c["cardId"] for c in col.get("cards", []) or [] if c.get("cardId")] for col in columns]
        # Alle Karten des Boards in wenigen Anfragen holen statt einer Anfrage je Spalte.
        all_ids = [cid for ids in per_column for cid in ids]
        cards_by_id: dict[str, dict[str, Any]] = {}
        for i in range(0, len(all_ids), CARD_CHUNK):
            chunk = all_ids[i : i + CARD_CHUNK]
            for card in self._safe(f"Karten in {board_folder}", lambda: self.client.cards(chunk), []):
                cards_by_id[card.get("id")] = card

        for col_no, (column, card_ids) in enumerate(zip(columns, per_column), start=1):
            col_title = column.get("title") or f"Abschnitt {col_no}"
            cards = [cards_by_id[cid] for cid in card_ids if cid in cards_by_id]
            for card_no, card in enumerate(cards, start=1):
                card_title = card.get("title") or f"Karte {card_no}"
                base = [board_folder, f"{col_no:02d} {col_title}", f"{card_no:02d} {card_title}"]
                topic = f"{board_folder.removeprefix('Board - ')} / {col_title} / {card_title}"
                for element in card.get("elements", []) or []:
                    etype = element.get("type")
                    if etype == "file":
                        folders = base
                    elif etype == "fileFolder":
                        sub = (element.get("content") or {}).get("title") or element.get("title") or "Ordner"
                        folders = base + [sub]
                    else:
                        continue
                    self._spawn(
                        group, self._v3_files, group, slot.child(), school_id, "boardnodes", element["id"], folders, topic
                    )
