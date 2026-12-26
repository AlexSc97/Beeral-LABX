#!/usr/bin/env python3
"""Bus de eventos ultraligero y fail-safe para la fabrica de shorts (Bee Ral).

Objetivo: observar en tiempo real QUE agente/bloque esta trabajando, sin alterar ningun
contrato JSON existente y sin poder detener nunca el pipeline principal.

Cada evento es una linea JSON (JSONL) con las claves::

    ts_utc, run_id, agent, stage, status, message, progress, meta

Se escribe SIEMPRE en ``runs/factory_live.jsonl`` (creando ``runs/`` si no existe) y,
cuando se pasa ``run_id``, tambien en ``runs/<run_id>/events.jsonl``.

Regla critica: TODA escritura va envuelta en ``try/except``; un fallo de disco o de
permisos JAMAS detiene el pipeline.

Desactivacion: ``export BEERAL_DISABLE_EVENTS=1`` -> ``emit_event`` es no-op (tests limpios).
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Agentes canonicos de la fabrica (bloques del pipeline).
AGENTS = (
    "vigia",        # Bloques 1-2 (ingesta + ranking de outliers)
    "cirujano",     # Bloque 3 (deconstruccion multimodal)
    "escritor",     # Bloque 4 (writer del guion)
    "critico",      # Bloque 4 (auditor adversarial)
    "cabina_audio",  # Bloque 5 (TTS + subtitulos)
    "forja_3d",     # Bloques 5b-5c (shotlist + render Blender)
    "despacho",     # ensamble final / retention-auditor
)

# Estados validos del ciclo de vida de un bloque.
STATUSES = ("IDLE", "WORKING", "WAITING_HITL", "DONE", "ERROR")

LIVE_FILENAME = "factory_live.jsonl"
RUN_EVENTS_FILENAME = "events.jsonl"

_DISABLE_ENV = "BEERAL_DISABLE_EVENTS"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _runs_root() -> Path:
    """Raiz de runs/ resuelta en cada llamada (permite monkeypatch en tests)."""
    return Path(PROJECT_ROOT) / "runs"


def _append_line(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)


def emit_event(agent: str, stage: str, status: str, message: str,
               run_id: str | None = None, progress: float | None = None,
               meta: dict | None = None) -> None:
    """Emite un evento de fabrica en JSONL. Fail-safe: nunca propaga errores de E/S."""
    if os.environ.get(_DISABLE_ENV) == "1":
        return

    if agent not in AGENTS:
        raise ValueError(f"agente no canonico: {agent!r} (validos: {', '.join(AGENTS)})")
    if status not in STATUSES:
        raise ValueError(f"estado invalido: {status!r} (validos: {', '.join(STATUSES)})")

    event = {
        "ts_utc": _utc_now_iso(),
        "run_id": run_id,
        "agent": agent,
        "stage": stage,
        "status": status,
        "message": message,
        "progress": progress,
        "meta": meta or {},
    }
    line = json.dumps(event, ensure_ascii=False) + "\n"

    runs_root = _runs_root()
    # Stream global (siempre). Un fallo de disco/permisos jamas debe propagar.
    try:
        _append_line(runs_root / LIVE_FILENAME, line)
    except Exception:
        pass
    # Stream por corrida (solo si hay run_id).
    if run_id:
        try:
            _append_line(runs_root / str(run_id) / RUN_EVENTS_FILENAME, line)
        except Exception:
            pass
