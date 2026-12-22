from __future__ import annotations

import json
import os
import threading
import time
from datetime import date, datetime, timezone

import httpx
import pytest

from sc_dl import cli
from sc_dl.api import AuthError, Cancelled, RateGate, SchulCloudClient, login_local
from sc_dl.config import Config, token_is_expired
from sc_dl.crawler import Crawler
from sc_dl.download import download_all, plan_paths, safe_name
from sc_dl.util import SpeedMeter, human_duration, human_size
from sc_dl.filters import FileFilter, parse_day

from .fake_server import FakeSchulCloud

BASE = "https://brandenburg.cloud"


@pytest.fixture
def fake():
    return FakeSchulCloud()


@pytest.fixture
def client(fake):
    c = SchulCloudClient(BASE, "tok", delay=0, transport=fake.transport())
    yield c
    c.close()


def rel_paths(planned, out):
    return sorted(str(t.relative_to(out)).replace("\\", "/") for _, t in planned)


def test_login_local(fake):
    token = login_local(BASE, "a@b.de", "pw", transport=fake.transport())
    assert token.startswith("header.")
    with pytest.raises(AuthError):
        login_local(BASE, "a@b.de", "falsch", transport=fake.transport())


def test_crawl_collects_all_sources(client, tmp_path):
    report = Crawler(client).run()
    planned = plan_paths(report.items, tmp_path)
    assert rel_paths(planned, tmp_path) == [
        "Mathe 10a/Aufgaben/Hausaufgabe 1/Aufgabe 1.docx",
        "Mathe 10a/Aufgaben/Hausaufgabe 1/Aufgabenstellung.html",
        "Mathe 10a/Board - Unterricht/01 Woche 3/01 Geraden/Folien.pdf",
        "Mathe 10a/Board - Unterricht/01 Woche 3/02 Bilder/Fotos/Bild (2).png",
        "Mathe 10a/Board - Unterricht/01 Woche 3/02 Bilder/Fotos/Bild.png",
        "Mathe 10a/Kursdateien/Blatt.pdf",
        "Mathe 10a/Kursdateien/Prüfungen/Klausur.pdf",
        "Mathe 10a/Themen/01 Lineare Funktionen/Arbeitsblatt.pdf",
        "Mathe 10a/Themen/01 Lineare Funktionen/Blatt.pdf",
        "Mathe 10a/Themen/01 Lineare Funktionen/Thema.html",
        "Raum Physik-AG/Board - AG/01 Abschnitt 1/01 Karte 1/Protokoll.pdf",
    ]
    assert any("gesperrt" in w for w in report.warnings)


def test_filters(client):
    items = Crawler(client).run().items
    only_pdf_topic = FileFilter(topics=["funktion"], types=["PDF"]).apply(items)
    assert {i.name for i in only_pdf_topic} == {"Arbeitsblatt.pdf", "Blatt.pdf"}

    since = FileFilter(since=parse_day("01.10.2026")).apply(items)
    assert "Klausur.pdf" not in {i.name for i in since}
    assert "Aufgabe 1.docx" not in {i.name for i in since}

    until = FileFilter(until=date(2026, 6, 30)).apply(items)
    assert [i.name for i in until] == ["Klausur.pdf"]

    rooms = FileFilter(containers=["physik"]).apply(items)
    assert [i.name for i in rooms] == ["Protokoll.pdf"]


def test_container_filter_skips_requests(fake, client):
    Crawler(client, container_filter=["physik"]).run()
    paths = [r.url.path for r in fake.requests]
    assert not any("course-rooms" in p for p in paths)


def test_download_and_resume(fake, client, tmp_path):
    items = Crawler(client).run().items
    planned = plan_paths(items, tmp_path)
    result = download_all(client, planned, tmp_path, workers=2, log=lambda _: None)
    assert result.failed == 0
    assert result.downloaded == len(planned)
    assert (tmp_path / "Mathe 10a/Kursdateien/Prüfungen/Klausur.pdf").read_bytes() == b"123456789"
    assert (tmp_path / "Raum Physik-AG/Board - AG/01 Abschnitt 1/01 Karte 1/Protokoll.pdf").read_bytes() == b"ROOMPD"
    assert not list(tmp_path.rglob("*.part"))

    # Token darf nie an den externen Speicher-Host gehen
    for req, auth in zip(fake.requests, fake.auth_headers):
        if req.url.host == "s3.example.org":
            assert auth is None

    again = download_all(client, planned, tmp_path, workers=2, log=lambda _: None)
    assert again.downloaded == 0
    assert again.skipped == len(planned)


def test_safe_name():
    assert safe_name('a/b:c*?"<>|.') == "a_b_c______"
    assert safe_name("CON.txt") == "_CON.txt"
    assert safe_name("  ") == "_"
    long = safe_name("x" * 300 + ".pdf")
    assert len(long) == 120 and long.endswith(".pdf")


def test_config_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("SC_DL_CONFIG_DIR", str(tmp_path))
    cfg = Config(base_url="https://example.org", token="abc")
    path = cfg.save()
    assert Config.load().token == "abc"
    assert json.loads(path.read_text())["base_url"] == "https://example.org"
    if os.name != "nt":  # Windows kennt keine POSIX-Rechte; %APPDATA% ist per ACL nur für den Benutzer
        assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_token_expiry():
    # {"exp":1} bzw. {"exp":9999999999}
    assert token_is_expired("h.eyJleHAiOjF9.s")
    assert not token_is_expired("h.eyJleHAiOjk5OTk5OTk5OTl9.s")
    assert not token_is_expired("kein-jwt")


def test_cli_download_dry_run(fake, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SC_DL_CONFIG_DIR", str(tmp_path / "cfg"))
    Config(base_url=BASE, token="h.eyJleHAiOjk5OTk5OTk5OTl9.s").save()
    monkeypatch.setattr(
        cli, "make_client", lambda cfg, delay=0: SchulCloudClient(BASE, cfg.token, delay=0, transport=fake.transport())
    )
    out = tmp_path / "out"
    code = cli.main(["download", "--out", str(out), "--kurs", "mathe", "--typ", "pdf", "--dry-run", "--leise"])
    assert code == 0
    text = capsys.readouterr().out
    assert "5 Dateien" in text
    assert "Probelauf" in text
    assert not out.exists()


def test_crawl_order_is_stable_when_parallel(fake):
    """Gleichzeitiges Einsammeln darf die Reihenfolge nicht ändern, egal welche Antwort zuerst kommt."""
    original = fake.handler

    def jitter(request):
        # frühe Anfragen absichtlich langsamer beantworten als späte
        time.sleep(0.03 if "lessons" in request.url.path or "fileStorage" in request.url.path else 0)
        return original(request)

    fake.handler = jitter
    orders = []
    for workers in (1, 2, 8):
        with SchulCloudClient(BASE, "tok", delay=0, transport=fake.transport()) as c:
            seen = []
            report = Crawler(c, workers=workers, progress=lambda *a: seen.append(a)).run()
        orders.append([f"{i.container_name}/{'/'.join(i.folders)}/{i.name}" for i in report.items])
        assert seen[-1] == (2, 2, 11)
        assert report.containers == [("Kurs", "Mathe 10a"), ("Raum", "Physik-AG")]
    assert orders[0] == orders[1] == orders[2]
    assert orders[0][0] == "Mathe 10a/Kursdateien/Prüfungen/Klausur.pdf"
    assert orders[0][-1] == "Physik-AG/Board - AG/01 Abschnitt 1/01 Karte 1/Protokoll.pdf"


def test_crawl_needs_fewer_requests(fake, client):
    Crawler(client).run()
    paths = [r.url.path for r in fake.requests]
    assert sum(p == "/api/v3/cards" for p in paths) == 2  # je Board eine Anfrage, nicht je Spalte
    # Ohne alte Kursdateien und ohne Texte wird das Thema nicht extra abgefragt
    fake.requests.clear()
    report = Crawler(client, include_legacy_files=False, include_texts=False).run()
    assert not any("/api/v3/lessons/" in r.url.path for r in fake.requests)
    assert not any(i.name.endswith(".html") for i in report.items)


def test_task_and_lesson_texts_are_saved(client, tmp_path):
    """Der Text über einer Aufgabe und der Text eines Themas landen als HTML-Datei im jeweiligen Ordner."""
    items = Crawler(client).run().items
    by_name = {i.name: i for i in items if i.source == "text"}
    assert set(by_name) == {"Aufgabenstellung.html", "Thema.html"}
    assert by_name["Aufgabenstellung.html"].folders == ["Aufgaben", "Hausaufgabe 1"]
    assert by_name["Thema.html"].folders == ["Themen", "01 Lineare Funktionen"]
    # in der Reihenfolge steht der Text vor den Dateien der Aufgabe bzw. des Themas
    names = [i.name for i in items]
    assert names.index("Aufgabenstellung.html") < names.index("Aufgabe 1.docx")
    assert names.index("Thema.html") < names.index("Arbeitsblatt.pdf")

    result = download_all(client, plan_paths(items, tmp_path), tmp_path, log=lambda _: None)
    assert result.failed == 0
    task = (tmp_path / "Mathe 10a/Aufgaben/Hausaufgabe 1/Aufgabenstellung.html").read_text(encoding="utf-8")
    assert "<h1>Hausaufgabe 1</h1>" in task
    assert "<p>Bearbeite Seite 12, Nr. 3 &amp; 4.</p>" in task
    assert "Kurs: Mathe 10a" in task and "Abgabe bis: " in task and "2026" in task
    assert "Content-Security-Policy" in task  # Skripte aus dem Text laufen beim Öffnen nicht
    lesson = (tmp_path / "Mathe 10a/Themen/01 Lineare Funktionen/Thema.html").read_text(encoding="utf-8")
    assert "<h2>Einstieg</h2>" in lesson and "Lies zuerst das" in lesson
    assert '<a href="https://example.org/video">Erklärvideo</a>' in lesson
    assert "geheim" not in lesson  # versteckte Abschnitte bleiben draußen

    # zweiter Lauf: auch die Texte gelten als vorhanden
    again = download_all(client, plan_paths(items, tmp_path), tmp_path, log=lambda _: None)
    assert (again.downloaded, again.skipped) == (0, len(items))


def test_text_pages_escape_and_skip_empty():
    from sc_dl.texts import lesson_page, task_page

    assert task_page("K", {"name": "A", "description": "<p> &nbsp;</p>"}) is None
    assert task_page("K", {"name": "A"}) is None
    page = task_page("K <1>", {"name": "<b>A</b>", "description": {"content": "<p>x</p>", "type": "richTextCk5"}})
    assert b"<h1>&lt;b&gt;A&lt;/b&gt;</h1>" in page and b"Kurs: K &lt;1&gt;" in page and b"<p>x</p>" in page
    assert lesson_page("K", "T", {"contents": [{"component": "Etherpad", "content": {"url": "javascript:x"}}]}) is None


def test_crawl_error_and_cancel(fake):
    original = fake.handler

    def expired(request):
        if "/file/list/" in request.url.path:
            return httpx.Response(401, json={})
        return original(request)

    fake.handler = expired
    with SchulCloudClient(BASE, "tok", delay=0, transport=fake.transport()) as c:
        with pytest.raises(AuthError):
            Crawler(c).run()

    fake.handler = original
    cancel = threading.Event()
    cancel.set()
    with SchulCloudClient(BASE, "tok", delay=0, transport=fake.transport()) as c:
        with pytest.raises(Cancelled):
            Crawler(c, cancel=cancel).run()


def test_download_progress_failures_and_mtime(fake, client, tmp_path):
    items = Crawler(client).run().items
    del fake.blobs["fb1"]
    planned = plan_paths(items, tmp_path)
    steps = []
    result = download_all(client, planned, tmp_path, log=lambda _: None, progress=steps.append)
    assert (result.downloaded, result.failed) == (10, 1)
    assert [i.name for i in result.failed_items] == ["Folien.pdf"]
    assert result.errors[0].startswith("Mathe 10a/Board - Unterricht/01 Woche 3/01 Geraden/Folien.pdf: ")
    last = steps[-1]
    assert (last.done, last.total) == (11, 11)
    assert last.bytes_done == last.bytes_total == result.bytes
    assert result.bytes == sum(i.size for i in items) - 5
    stamp = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc).timestamp()
    assert (tmp_path / "Mathe 10a/Kursdateien/Prüfungen/Klausur.pdf").stat().st_mtime == pytest.approx(stamp, abs=2)

    # Zweiter Lauf: nur die fehlgeschlagene Datei wird erneut versucht
    fake.blobs["fb1"] = b"BOARD"
    again = download_all(client, planned, tmp_path, log=lambda _: None)
    assert (again.downloaded, again.skipped, again.failed) == (1, 10, 0)


def test_download_cancel(fake, client, tmp_path):
    items = Crawler(client).run().items
    cancel = threading.Event()
    cancel.set()
    result = download_all(client, plan_paths(items, tmp_path), tmp_path, log=lambda _: None, cancel=cancel)
    assert result.cancelled and result.downloaded == 0 and result.failed == 0
    assert not [p for p in tmp_path.rglob("*") if p.is_file() and p.name != ".sc-dl-index.json"]


def test_rate_gate_spaces_requests():
    gate = RateGate(0.02)
    start = time.monotonic()
    threads = [threading.Thread(target=gate.wait) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert time.monotonic() - start >= 0.09  # 6 Anfragen = 5 Abstände
    gate.pause(0.05)
    start = time.monotonic()
    gate.wait()
    assert time.monotonic() - start >= 0.04


def test_util_formatting():
    assert human_size(None) == "?"
    assert human_size(512) == "512 B"
    assert human_size(1536) == "1.5 KB"
    assert human_size(5 * 1024**3) == "5.0 GB"
    assert human_duration(42) == "42 s"
    assert human_duration(125) == "2:05 min"
    assert human_duration(3700) == "1:01 h"
    meter = SpeedMeter(window=5)
    meter.update(0, now=0.0)
    assert meter.update(1000, now=2.0) == 500
