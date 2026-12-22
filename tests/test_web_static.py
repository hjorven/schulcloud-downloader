from __future__ import annotations

import json
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from .http_fake import start

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js nicht installiert")
def test_static_app_crawls_and_zips(tmp_path):
    server, _ = start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        out = tmp_path / "out.zip"
        proc = subprocess.run(
            ["node", str(ROOT / "tests" / "web_node_check.js"), base, str(out)],
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
    finally:
        server.shutdown()
        server.server_close()

    assert data["found"] == 11
    assert data["scanProgress"] == {"done": 2, "total": 2, "files": 11}
    assert data["order"][0] == "Kursdateien/Prüfungen/Klausur.pdf"
    assert data["order"][-1] == "Board - AG/01 Abschnitt 1/01 Karte 1/Protokoll.pdf"
    assert data["lastStep"]["done"] == 11
    assert data["lastStep"]["bytesDone"] == data["lastStep"]["bytesTotal"] == data["result"]["bytes"]
    assert data["splitParts"] == list(range(1, 12)) and data["splitFailed"] == 0
    assert data["aborted"] == {"cancelled": True, "downloaded": 0}
    assert data["cancelledScan"] == "CancelError"
    assert data["result"]["failed"] == 0, data["result"]
    assert data["badLogin"] == "E-Mail oder Passwort falsch."
    with zipfile.ZipFile(out) as zf:
        assert zf.testzip() is None
        names = sorted(zf.namelist())
        assert "Mathe 10a/Kursdateien/Prüfungen/Klausur.pdf" in names
        assert zf.read("Mathe 10a/Kursdateien/Prüfungen/Klausur.pdf") == b"123456789"
        assert zf.read("Raum Physik-AG/Board - AG/01 Abschnitt 1/01 Karte 1/Protokoll.pdf") == b"ROOMPD"
        assert "Mathe 10a/Board - Unterricht/01 Woche 3/02 Bilder/Fotos/Bild (2).png" in names
        assert len(names) == 11
        task = zf.read("Mathe 10a/Aufgaben/Hausaufgabe 1/Aufgabenstellung.html").decode()
        assert "<h1>Hausaufgabe 1</h1>" in task and "<p>Bearbeite Seite 12, Nr. 3 &amp; 4.</p>" in task
        assert "Abgabe bis: " in task and "Content-Security-Policy" in task
        lesson = zf.read("Mathe 10a/Themen/01 Lineare Funktionen/Thema.html").decode()
        assert "<h2>Einstieg</h2>" in lesson and "Erklärvideo" in lesson and "geheim" not in lesson


def test_page_matches_package():
    """Die Seite muss den Platzhalter für die lokale Version und die aktuelle Versionsnummer enthalten."""
    from sc_dl import __version__
    from sc_dl.web import KEY_PLACEHOLDER, STATIC_FILES, ui_dir

    html = (ui_dir() / "index.html").read_text(encoding="utf-8")
    assert html.count(KEY_PLACEHOLDER) == 1
    for name in STATIC_FILES:
        assert f'"{name.lstrip("/")}?v={__version__}"' in html
    assert "<script>" not in html and " style=" not in html  # die Sicherheitsrichtlinie verbietet beides
    assert f'version = "{__version__}"' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")
