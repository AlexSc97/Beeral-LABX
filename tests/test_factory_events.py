"""Tests de scripts/factory_events.py — formato JSONL, modo fail-safe y desactivacion."""
import json
import os

import pytest

import factory_events as fe


def _events(path):
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return [json.loads(ln) for ln in lines]


@pytest.fixture
def events_enabled(monkeypatch):
    """Reactiva el bus de eventos (conftest lo silencia en toda la suite).

    Solo para tests que ejercitan de verdad la escritura/validacion; siempre con
    PROJECT_ROOT apuntando a ``tmp_path`` para no tocar el feed real.
    """
    monkeypatch.delenv("BEERAL_DISABLE_EVENTS", raising=False)


@pytest.mark.usefixtures("events_enabled")
def test_emit_escribe_jsonl_en_live_y_run(tmp_path, monkeypatch):
    monkeypatch.setattr(fe, "PROJECT_ROOT", tmp_path)
    fe.emit_event("vigia", "ingest_channels", "WORKING", "ingesta en curso",
                  run_id="run_abc", progress=0.5, meta={"canales": 3})

    live = tmp_path / "runs" / "factory_live.jsonl"
    run_ev = tmp_path / "runs" / "run_abc" / "events.jsonl"
    assert live.is_file()
    assert run_ev.is_file()

    for path in (live, run_ev):
        events = _events(path)
        assert len(events) == 1
        ev = events[0]
        assert set(ev) == {"ts_utc", "run_id", "agent", "stage", "status", "message", "progress", "meta"}
        assert ev["agent"] == "vigia"
        assert ev["stage"] == "ingest_channels"
        assert ev["status"] == "WORKING"
        assert ev["message"] == "ingesta en curso"
        assert ev["run_id"] == "run_abc"
        assert ev["progress"] == 0.5
        assert ev["meta"] == {"canales": 3}
        assert ev["ts_utc"].endswith("Z")


@pytest.mark.usefixtures("events_enabled")
def test_sin_run_id_solo_escribe_live(tmp_path, monkeypatch):
    monkeypatch.setattr(fe, "PROJECT_ROOT", tmp_path)
    fe.emit_event("cirujano", "deconstruct", "DONE", "listo")
    assert (tmp_path / "runs" / "factory_live.jsonl").is_file()
    # no debe crear subcarpeta de run alguna
    runs = tmp_path / "runs"
    assert [p for p in runs.iterdir() if p.is_dir()] == []


@pytest.mark.usefixtures("events_enabled")
def test_appendea_varios_eventos_una_linea_por_evento(tmp_path, monkeypatch):
    monkeypatch.setattr(fe, "PROJECT_ROOT", tmp_path)
    for i in range(3):
        fe.emit_event("escritor", "generate_script", "WORKING", f"paso {i}", run_id="r1")
    events = _events(tmp_path / "runs" / "factory_live.jsonl")
    assert [e["message"] for e in events] == ["paso 0", "paso 1", "paso 2"]


@pytest.mark.usefixtures("events_enabled")
def test_meta_y_progress_por_defecto(tmp_path, monkeypatch):
    monkeypatch.setattr(fe, "PROJECT_ROOT", tmp_path)
    fe.emit_event("despacho", "assemble_short", "DONE", "ok", run_id="r2")
    ev = _events(tmp_path / "runs" / "factory_live.jsonl")[0]
    assert ev["progress"] is None
    assert ev["meta"] == {}


@pytest.mark.usefixtures("events_enabled")
def test_fail_safe_ruta_invalida_no_propaga(tmp_path, monkeypatch):
    """PROJECT_ROOT apuntando a un archivo: mkdir falla y emit_event NO debe lanzar."""
    not_a_dir = tmp_path / "soy_un_archivo"
    not_a_dir.write_text("x", encoding="utf-8")
    monkeypatch.setattr(fe, "PROJECT_ROOT", not_a_dir)
    fe.emit_event("vigia", "ingest_channels", "DONE", "no debe romper", run_id="r3")


def test_disable_env_es_noop(tmp_path, monkeypatch):
    monkeypatch.setattr(fe, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("BEERAL_DISABLE_EVENTS", "1")
    fe.emit_event("critico", "generate_script", "DONE", "ignorado", run_id="r4")
    assert not (tmp_path / "runs").exists()


def test_disable_env_solo_activa_con_1(tmp_path, monkeypatch):
    monkeypatch.setattr(fe, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("BEERAL_DISABLE_EVENTS", "0")
    fe.emit_event("critico", "generate_script", "DONE", "si se escribe", run_id="r5")
    assert (tmp_path / "runs" / "factory_live.jsonl").is_file()


@pytest.mark.usefixtures("events_enabled")
def test_agente_no_canonico_lanza():
    with pytest.raises(ValueError):
        fe.emit_event("robot", "stage", "DONE", "m")


@pytest.mark.usefixtures("events_enabled")
def test_estado_invalido_lanza():
    with pytest.raises(ValueError):
        fe.emit_event("vigia", "stage", "PROCESANDO", "m")


def test_agentes_canonicos_completos():
    assert set(fe.AGENTS) == {
        "vigia", "cirujano", "escritor", "critico",
        "cabina_audio", "forja_3d", "despacho",
    }
    assert set(fe.STATUSES) == {"IDLE", "WORKING", "WAITING_HITL", "DONE", "ERROR"}


def test_suite_silencia_eventos_por_defecto():
    """El fixture autouse de conftest.py deja el bus desactivado en toda la suite."""
    assert os.environ.get("BEERAL_DISABLE_EVENTS") == "1"
