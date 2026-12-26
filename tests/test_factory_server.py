"""Tests de scripts/factory_server.py — REST, anti path-traversal y WebSocket."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import factory_events as fe
import factory_server as fs

# 1x1 PNG valido minimo.
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00"
    b"\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture
def isolated_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirige PROJECT_ROOT del servidor a un directorio temporal limpio."""
    (tmp_path / "runs").mkdir()
    monkeypatch.setattr(fs, "PROJECT_ROOT", tmp_path)
    # El bus de eventos tambien apunta a tmp_path: ningun test del servidor puede
    # escribir en el runs/factory_live.jsonl real del repo.
    monkeypatch.setattr(fe, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(fs, "POLL_INTERVAL_SEC", 0.05)
    # Aislar el simulation manager entre tests.
    monkeypatch.setattr(fs, "sim_manager", fs._SimulationManager())
    fs.tailer.reset_to_current()
    return tmp_path


def _write_events(live_path: Path, events: list[dict]) -> None:
    live_path.parent.mkdir(parents=True, exist_ok=True)
    with live_path.open("a", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")


def _ev(agent: str, status: str, message: str, *, run_id: str = "r1", stage: str = "s1", progress=None) -> dict:
    return {
        "ts_utc": "2026-12-26T00:00:00Z",
        "run_id": run_id,
        "agent": agent,
        "stage": stage,
        "status": status,
        "message": message,
        "progress": progress,
        "meta": {},
    }


def test_index_placeholder_y_ui_real(isolated_root: Path):
    client = TestClient(fs.app)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "ui/factory_ui.html" in resp.text

    ui_dir = isolated_root / "ui"
    ui_dir.mkdir()
    (ui_dir / "factory_ui.html").write_text("<html><body>UI Real</body></html>", encoding="utf-8")

    resp2 = client.get("/")
    assert resp2.status_code == 200
    assert "UI Real" in resp2.text


def test_index_sirve_factory_ui_real_del_repo():
    """GET / entrega el ui/factory_ui.html real versionado (Fabrica Visual pixel-art)."""
    real_ui = Path(fs.__file__).resolve().parent.parent / "ui" / "factory_ui.html"
    assert real_ui.is_file(), "falta ui/factory_ui.html en el repo"
    assert fs._ui_path().resolve() == real_ui

    client = TestClient(fs.app)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "<canvas" in resp.text
    assert "BEERAL-LABX" in resp.text
    assert resp.content == real_ui.read_bytes()
    # La UI debe consumir el contrato real del servidor y no depender de CDNs externos.
    for needle in ("/ws", "/api/simulate", "/api/reset", "/api/state"):
        assert needle in resp.text
    for agent in fe.AGENTS:
        assert f"'{agent}'" in resp.text
    assert "<script src=" not in resp.text
    assert "<link " not in resp.text


def test_api_state_reconstruye_agentes_y_ultimos_10_runs(isolated_root: Path):
    runs = isolated_root / "runs"
    live = runs / fe.LIVE_FILENAME
    _write_events(live, [
        _ev("vigia", "WORKING", "ingesta", run_id="run_a"),
        _ev("vigia", "DONE", "ranking listo", run_id="run_a"),
        _ev("forja_3d", "WORKING", "escena 2/4", run_id="run_b", progress=0.5),
    ])
    # Linea corrupta debe ignorarse sin romper /api/state.
    with live.open("a", encoding="utf-8") as fh:
        fh.write("{json roto\n")

    # Crear 12 directorios con mtime escalonado para validar limite de 10 y orden desc.
    base_ts = 1_700_000_000
    for i in range(12):
        d = runs / f"run_{i:02d}"
        d.mkdir()
        (d / "meta.json").write_text("{}", encoding="utf-8")
        if i == 11:
            sub = d / "shots_v2"
            sub.mkdir()
            (sub / "v2_contact_sheet.png").write_bytes(TINY_PNG)
        os.utime(d, (base_ts + i * 10, base_ts + i * 10))

    client = TestClient(fs.app)
    resp = client.get("/api/state")
    assert resp.status_code == 200
    data = resp.json()

    assert set(data["agents"].keys()) == set(fe.AGENTS)
    assert data["agents"]["vigia"]["status"] == "DONE"
    assert data["agents"]["vigia"]["message"] == "ranking listo"
    assert data["agents"]["forja_3d"]["status"] == "WORKING"
    assert data["agents"]["forja_3d"]["progress"] == 0.5
    assert data["agents"]["despacho"]["status"] == "IDLE"
    assert data["active_run_id"] == "run_b"
    assert data["total_events"] == 3

    recent = data["recent_runs"]
    assert len(recent) == 10
    assert recent[0]["run_id"] == "run_11"
    assert recent[0]["artifact_count"] == 2
    assert recent[0]["has_contact_sheet"] is True
    assert recent[0]["images"][0] == "shots_v2/v2_contact_sheet.png"
    assert recent[-1]["run_id"] == "run_02"


def test_api_reset_limpia_solo_live_y_conserva_runs(isolated_root: Path):
    runs = isolated_root / "runs"
    hist = runs / "render_historico"
    hist.mkdir()
    marker = hist / "output.json"
    marker.write_text('{"keep": true}', encoding="utf-8")

    live = runs / fe.LIVE_FILENAME
    _write_events(live, [
        _ev("vigia", "DONE", "ok"),
        _ev("escritor", "WORKING", "borrador"),
    ])

    client = TestClient(fs.app)
    resp = client.post("/api/reset")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "reset"
    assert body["state"]["total_events"] == 0
    for agent_name in fe.AGENTS:
        assert body["state"]["agents"][agent_name]["status"] == "IDLE"

    assert live.read_text(encoding="utf-8") == ""
    assert hist.is_dir()
    assert marker.read_text(encoding="utf-8") == '{"keep": true}'


def test_api_artifact_sirve_imagenes_y_bloquea_traversal(isolated_root: Path):
    runs = isolated_root / "runs"
    run_dir = runs / "render_test"
    nested = run_dir / "shots_v2"
    nested.mkdir(parents=True)
    (run_dir / "shot_01.png").write_bytes(TINY_PNG)
    (run_dir / "frame.jpg").write_bytes(b"\xff\xd8\xff\xe0dummy")
    (run_dir / "notes.txt").write_text("no servir", encoding="utf-8")
    (nested / "v2_contact_sheet.png").write_bytes(TINY_PNG)

    # Archivo sensible fuera de runs/
    secret = isolated_root / "secret.png"
    secret.write_bytes(TINY_PNG)

    client = TestClient(fs.app)

    # Validos
    r_png = client.get("/api/artifact/render_test/shot_01.png")
    assert r_png.status_code == 200
    assert r_png.headers["content-type"] == "image/png"
    assert r_png.content == TINY_PNG

    r_jpg = client.get("/api/artifact/render_test/frame.jpg")
    assert r_jpg.status_code == 200
    assert r_jpg.headers["content-type"] == "image/jpeg"

    r_nested = client.get("/api/artifact/render_test/shots_v2/v2_contact_sheet.png")
    assert r_nested.status_code == 200
    assert r_nested.content == TINY_PNG

    # Fallback seguro por nombre simple dentro del mismo run_id
    r_fallback = client.get("/api/artifact/render_test/v2_contact_sheet.png")
    assert r_fallback.status_code == 200
    assert r_fallback.content == TINY_PNG

    # Extension no permitida
    assert client.get("/api/artifact/render_test/notes.txt").status_code == 400

    # Intentos de path-traversal (URL-encoded, double-encoded, backslash, etc.)
    traversal_cases = [
        "/api/artifact/render_test/..%2F..%2Fsecret.png",
        "/api/artifact/render_test/%2e%2e%2f%2e%2e%2fsecret.png",
        "/api/artifact/render_test/%252e%252e%252f%252e%252e%252fsecret.png",
        "/api/artifact/render_test/..%5C..%5Csecret.png",
        "/api/artifact/..%2Fsecret/secret.png",
        "/api/artifact/render_test/C:%2FWindows%2Fwin.png",
    ]
    for url in traversal_cases:
        resp = client.get(url)
        assert resp.status_code in (400, 404), f"esperaba bloqueo en {url}, obtuve {resp.status_code}"

    # Glob no debe devolver archivos arbitrarios
    assert client.get("/api/artifact/render_test/*.png").status_code == 404

    # Inexistentes
    assert client.get("/api/artifact/no_existe/shot_01.png").status_code == 404
    assert client.get("/api/artifact/render_test/no_existe.png").status_code == 404


def test_api_simulate_evita_doble_ejecucion(isolated_root: Path, monkeypatch: pytest.MonkeyPatch):
    scripts_dir = isolated_root / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "simulate_factory_run.py").write_text("# stub\n", encoding="utf-8")

    fake_proc = MagicMock()
    fake_proc.pid = 4321
    fake_proc.poll.return_value = None  # aun corriendo
    popen_mock = MagicMock(return_value=fake_proc)
    monkeypatch.setattr(fs.subprocess, "Popen", popen_mock)

    client = TestClient(fs.app)
    r1 = client.post("/api/simulate?speed=2.0")
    assert r1.status_code == 200
    assert r1.json()["status"] == "started"
    assert r1.json()["pid"] == 4321
    assert popen_mock.call_count == 1

    # Segunda llamada mientras sigue vivo -> 409 Conflict
    r2 = client.post("/api/simulate")
    assert r2.status_code == 409
    assert r2.json()["status"] == "already_running"
    assert popen_mock.call_count == 1

    # Una vez terminado, permite lanzar de nuevo
    fake_proc.poll.return_value = 0
    r3 = client.post("/api/simulate")
    assert r3.status_code == 200
    assert popen_mock.call_count == 2


def test_websocket_snapshot_broadcast_y_reset(isolated_root: Path):
    live = isolated_root / "runs" / fe.LIVE_FILENAME
    # Escribir 35 eventos para confirmar que el snapshot entrega los ultimos 30.
    _write_events(live, [
        _ev("vigia", "WORKING", f"msg {i}", run_id="ws_run") for i in range(35)
    ])

    with TestClient(fs.app) as client:
        with client.websocket_connect("/ws") as ws:
            snap = ws.receive_json()
            assert snap["type"] == "snapshot"
            assert snap["state"]["total_events"] == 35
            assert snap["state"]["agents"]["vigia"]["message"] == "msg 34"
            assert len(snap["events"]) == 30
            assert snap["events"][0]["message"] == "msg 5"
            assert snap["events"][-1]["message"] == "msg 34"

            # Ping/pong basico
            ws.send_text("ping")
            assert ws.receive_json() == {"type": "pong"}

            # Broadcast en vivo al anexar linea nueva
            _write_events(live, [_ev("cirujano", "DONE", "en vivo", run_id="ws_run")])
            time.sleep(0.05)
            msg = ws.receive_json()
            assert msg["type"] == "event"
            assert msg["event"]["agent"] == "cirujano"
            assert msg["event"]["message"] == "en vivo"

            # Reset notifica al cliente WS conectado
            r_reset = client.post("/api/reset")
            assert r_reset.status_code == 200
            reset_msg = ws.receive_json()
            assert reset_msg["type"] == "reset"
            assert reset_msg["state"]["total_events"] == 0
            assert reset_msg["state"]["agents"]["cirujano"]["status"] == "IDLE"
