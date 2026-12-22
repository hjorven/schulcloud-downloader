"""Einsammeln und Herunterladen mit Statuszeile im Terminal (für `sc-dl download` und `sc-dl start`)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable

from .api import SchulCloudClient
from .crawler import Crawler, CrawlReport, FileItem
from .download import DEFAULT_WORKERS, DownloadProgress, DownloadResult, download_all
from .util import SpeedMeter, StatusLine, files_word, human_duration, human_size

CrawlerFactory = Callable[[Callable[[str], None], Callable[[int, int, int], None]], Crawler]


def run_crawl(crawler_factory: CrawlerFactory, quiet: bool = False) -> CrawlReport:
    """Sammelt mit Statuszeile ein. `crawler_factory(log, progress)` liefert den Crawler."""
    status = StatusLine()

    def log(msg: str) -> None:
        if not quiet:
            status.println(msg, sys.stderr)

    def progress(done: int, total: int, files: int) -> None:
        status.update(f"Suche: {done} von {total} Kursen/Räumen fertig, {files_word(files)} gefunden")

    try:
        return crawler_factory(log, progress).run()
    finally:
        status.clear()


def run_download(
    client: SchulCloudClient, planned: list[tuple[FileItem, Path]], out_dir: Path, workers: int = DEFAULT_WORKERS
) -> DownloadResult:
    """Lädt mit Statuszeile (Fortschritt, Geschwindigkeit, Restzeit) und nennt am Ende die Fehler."""
    status = StatusLine()
    meter = SpeedMeter()

    def progress(p: DownloadProgress) -> None:
        speed = meter.update(p.bytes_done)
        text = f"[{p.done}/{p.total}] {human_size(p.bytes_done)}"
        if p.bytes_total:
            text += f" von {human_size(p.bytes_total)} ({min(100, p.bytes_done * 100 // p.bytes_total)} %)"
        if speed > 0:
            text += f", {human_size(speed)}/s"
            if p.bytes_total > p.bytes_done:
                text += f", noch ca. {human_duration((p.bytes_total - p.bytes_done) / speed)}"
        status.update(text)

    try:
        result = download_all(client, planned, out_dir, workers=workers, log=status.println, progress=progress)
    finally:
        status.clear()
    if result.errors:
        print(f"\n{files_word(result.failed)} fehlgeschlagen:")
        for line in result.errors[:30]:
            print(f"    {line}")
        if len(result.errors) > 30:
            print(f"    ... und {len(result.errors) - 30} weitere")
        print("Ein erneuter Aufruf lädt nur die fehlenden Dateien.")
    return result
