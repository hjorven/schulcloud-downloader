from __future__ import annotations

import json
import threading
import time
import urllib.request
from urllib.error import HTTPError

import pytest

from sc_dl import interactive
from sc_dl.api import SchulCloudClient, login_local
from sc_dl.selection import build_tree, parse_selection
from sc_dl.web import AppState, create_server

from .fake_server import FakeSchulCloud

BASE = "https://brandenburg.cloud"


@pytest.fixture
def fake():
    return FakeSchulCloud()


@pytest.fixture(autouse=True)
def config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("SC_DL_CONFIG_DIR", str(tmp_path / "cfg"))


def test_parse_selection():
    assert parse_selection("", 4) == [1, 2, 3, 4]
    assert parse_selection("alle", 2) == [1, 2]
    assert parse_selection("1, 3-4", 5) == [1, 3, 4]
    assert parse_selection("4-2", 5) == [2, 3, 4]
    with pytest.raises(ValueError):
        parse_selection("7", 5)


def test_interactive_flow(fake, tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    answers = iter(
        [
            BASE,  # Adresse
            "a@b.de",  # E-Mail
            "1",  # Kurs/Raum: Mathe 10a
            "9",  # ungültig -> erneut gefragt
            "1-2",  # Abschnitte: die ersten beiden
            str(out),  # Zielordner
            "j",  # bestätigen
        ]
    )
    transport = fake.transport()
    code = interactive.run(
        input_fn=lambda _: next(answers),
        password_fn=lambda _: "pw",
        client_factory=lambda cfg: SchulCloudClient(cfg.base_url, cfg.token, delay=0, transport=transport),
        login_fn=lambda url, u, p: login_local(url, u, p, transport=transport),
    )
    text = capsys.readouterr().out
    assert code == 0, text
    assert "Ungültige Nummer" in text
    files = sorted(str(p.relative_to(out)).replace("\\", "/") for p in out.rglob("*") if p.is_file() and p.name != ".sc-dl-index.json")
    assert "1. Kurs: Mathe 10a  (10 Dateien" in text
    assert build_tree([]) == []
    assert files == ["Mathe 10a/Kursdateien/Blatt.pdf", "Mathe 10a/Kursdateien/Prüfungen/Klausur.pdf"], text


def _req(base, path, key=None, body=None, host=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method="POST" if body is not None else "GET")
    if key:
        req.add_header("X-SC-Key", key)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if host:
        req.add_header("Host", host)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, resp.read()


def _wait(base, key, phase):
    for _ in range(100):
        _, raw = _req(base, "/api/status", key)
        st = json.loads(raw)
        if st["phase"] in (phase, "error"):
            return st
        time.sleep(0.05)
    raise AssertionError("Zeitüberschreitung")


def _serve(fake, **kwargs):
    transport = fake.transport()
    state = AppState(
        client_factory=lambda url, token: SchulCloudClient(url, token, delay=0, transport=transport),
        login_fn=lambda url, u, p: login_local(url, u, p, transport=transport),
        **kwargs,
    )
    server, key = create_server(state, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, key, f"http://127.0.0.1:{server.server_address[1]}"


def test_web_flow(fake, tmp_path):
    opened = []
    server, key, base = _serve(fake, opener=opened.append)
    try:
        status, page = _req(base, "/")
        assert status == 200 and key.encode() in page
        # Die Oberfläche (dieselbe wie auf GitHub Pages) wird ohne Schlüssel ausgeliefert, die API nicht.
        for name in ("/app.js", "/ui.js", "/style.css?v=1"):
            status, body = _req(base, name)
            assert status == 200 and len(body) > 500
        assert key.encode() not in _req(base, "/ui.js")[1]

        # ohne Schlüssel oder mit fremdem Host gesperrt
        with pytest.raises(HTTPError) as err:
            _req(base, "/api/status")
        assert err.value.code == 403
        with pytest.raises(HTTPError) as err:
            _req(base, "/api/status", key, host="evil.example")
        assert err.value.code == 403
        with pytest.raises(HTTPError) as err:
            _req(base, "/", host="evil.example")
        assert err.value.code == 403

        with pytest.raises(HTTPError) as err:
            _req(base, "/api/login", key, {"url": BASE, "username": "a@b.de", "password": "falsch"})
        assert err.value.code == 401
        with pytest.raises(HTTPError) as err:
            _req(base, "/api/open", key, {})
        assert err.value.code == 409

        status, raw = _req(base, "/api/login", key, {"url": BASE, "username": "a@b.de", "password": "pw"})
        assert json.loads(raw)["school"] == "Testschule"

        _req(base, "/api/scan", key, {})
        st = _wait(base, key, "scanned")
        assert st["found"] == 11
        assert st["scan"] == {"done": 2, "total": 2, "files": 11}
        assert any("gesperrt" in w for w in st["warnings"])

        _, raw = _req(base, "/api/items", key)
        items = json.loads(raw)
        assert items[0]["folders"] == ["Kursdateien", "Prüfungen"]
        room_ids = [i["id"] for i in items if i["kind"] == "Raum" and i["container"] == "Physik-AG"]
        assert len(room_ids) == 1

        out = tmp_path / "web-out"
        _req(base, "/api/download", key, {"ids": room_ids, "out": str(out)})
        st = _wait(base, key, "done")
        assert st["result"]["downloaded"] == 1, st
        assert st["result"]["failedIds"] == [] and st["result"]["cancelled"] is False
        assert (st["progress"]["done"], st["progress"]["total"]) == (1, 1)
        assert st["progress"]["bytesDone"] == 6
        assert (out / "Raum Physik-AG/Board - AG/01 Abschnitt 1/01 Karte 1/Protokoll.pdf").read_bytes() == b"ROOMPD"

        _req(base, "/api/open", key, {})
        assert opened == [out]

        # Suche mit Namensfilter: nur der Raum wird durchsucht
        _req(base, "/api/scan", key, {"filter": "physik"})
        assert _wait(base, key, "scanned")["found"] == 1

        _req(base, "/api/logout", key, {})
        _, raw = _req(base, "/api/status", key)
        assert json.loads(raw)["phase"] == "login"
        _, raw = _req(base, "/api/defaults", key)
        assert json.loads(raw)["saved"] is False
    finally:
        server.shutdown()
        server.server_close()


def test_web_failed_files_and_cancel(fake, tmp_path):
    del fake.blobs["fb1"]  # diese Datei schlägt fehl
    slow = threading.Event()
    original = fake.handler

    def handler(request):
        if slow.is_set() and "/file/list/" in request.url.path:
            time.sleep(0.2)
        return original(request)

    fake.handler = handler
    server, key, base = _serve(fake)
    try:
        _req(base, "/api/login", key, {"url": BASE, "username": "a@b.de", "password": "pw"})
        _req(base, "/api/scan", key, {})
        _wait(base, key, "scanned")
        items = json.loads(_req(base, "/api/items", key)[1])
        ids = [i["id"] for i in items if i["name"] in ("Folien.pdf", "Protokoll.pdf")]
        _req(base, "/api/download", key, {"ids": ids, "out": str(tmp_path / "o")})
        st = _wait(base, key, "done")
        res = st["result"]
        assert (res["downloaded"], res["failed"]) == (1, 1)
        assert res["failedIds"] == [i["id"] for i in items if i["name"] == "Folien.pdf"]
        assert "Folien.pdf" in res["errors"][0]

        # Erneuter Versuch nur einer Datei: die Zielnamen werden über alle Fundstellen geplant,
        # die zweite "Bild.png" heißt also weiter "Bild (2).png" und überschreibt nichts.
        fake.blobs["fb2"] = b"EINS"
        images = [i["id"] for i in items if i["name"] == "Bild.png"]
        _req(base, "/api/download", key, {"ids": images, "out": str(tmp_path / "o"), "only": images[1:]})
        st = _wait(base, key, "done")
        assert (st["result"]["downloaded"], st["progress"]["total"]) == (1, 1)
        folder = tmp_path / "o/Mathe 10a/Board - Unterricht/01 Woche 3/02 Bilder/Fotos"
        assert sorted(p.name for p in folder.iterdir()) == ["Bild (2).png"]
        assert (folder / "Bild (2).png").read_bytes() == b"P2"
        # dasselbe, wenn von vornherein nur die zweite Datei ausgewählt ist
        _req(base, "/api/download", key, {"ids": images[1:], "out": str(tmp_path / "p")})
        _wait(base, key, "done")
        assert [p.name for p in (tmp_path / "p").rglob("*.png")] == ["Bild (2).png"]

        # Eine laufende Suche lässt sich abbrechen
        slow.set()
        _req(base, "/api/scan", key, {})
        _req(base, "/api/cancel", key, {})
        assert _wait(base, key, "ready")["phase"] == "ready"
    finally:
        server.shutdown()
        server.server_close()
