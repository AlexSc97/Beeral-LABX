#!/usr/bin/env python3
"""Demostracion: simula una corrida completa de la fabrica (~18s) escribiendo eventos reales.

No usa red, ni LLM, ni Blender: solo recorre el timeline de agentes ``vigia -> despacho``
(incluyendo la revision del ``critico``, el progreso de 4 escenas en ``forja_3d`` y una
pausa breve ``WAITING_HITL`` simulada) emitiendo en ``runs/factory_live.jsonl`` y
``runs/sim_<ts>/events.jsonl``.

Uso:
    .venv/Scripts/python.exe scripts/simulate_factory_run.py [--speed 1.0]
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from factory_events import emit_event  # noqa: E402

# (delay_sec, agent, stage, status, message, progress). La suma de delays ~18s a speed=1.0.
TIMELINE: list[tuple[float, str, str, str, str, float | None]] = [
    (0.2, "vigia", "ingest_channels", "IDLE", "vigia en espera", None),
    (1.4, "vigia", "ingest_channels", "WORKING", "Ingesta de snapshots de canales", None),
    (1.2, "vigia", "rank_outliers", "WORKING", "Ranking determinista de outliers", None),
    (0.5, "vigia", "rank_outliers", "DONE", "Bloques 1-2 completos", None),
    (1.4, "cirujano", "deconstruct", "WORKING", "Deconstruccion multimodal del video patron", None),
    (0.5, "cirujano", "deconstruct", "DONE", "Bloque 3 completo", None),
    (1.4, "escritor", "generate_script", "WORKING", "Guionista redacta el storyboard", None),
    (0.5, "escritor", "generate_script", "DONE", "Borrador listo para auditoria", None),
    (1.2, "critico", "generate_script", "WORKING", "Auditor adversarial revisa el borrador", None),
    (1.4, "critico", "generate_script", "WAITING_HITL", "Espera revision humana simulada", None),
    (0.5, "critico", "generate_script", "DONE", "Veredicto emitido", None),
    (1.4, "cabina_audio", "assemble_short", "WORKING", "TTS edge-tts por escena", None),
    (1.0, "cabina_audio", "assemble_short", "WORKING", "Subtitulos (Whisper fallback)", None),
    (0.4, "cabina_audio", "assemble_short", "DONE", "Audio maestro normalizado", None),
    (0.6, "forja_3d", "build_shotlist", "WORKING", "Shotlist + render por escena", None),
    (0.5, "forja_3d", "render_run_batch", "WORKING", "Render escena 1/4", 0.25),
    (0.5, "forja_3d", "render_run_batch", "WORKING", "Render escena 2/4", 0.5),
    (0.5, "forja_3d", "render_run_batch", "WORKING", "Render escena 3/4", 0.75),
    (0.5, "forja_3d", "render_run_batch", "WORKING", "Render escena 4/4", 1.0),
    (0.4, "forja_3d", "render_run_batch", "DONE", "Clips 3D listos", None),
    (1.2, "despacho", "assemble_short", "WORKING", "Ensamble final + retention-auditor", None),
    (0.5, "despacho", "assemble_short", "DONE", "Short exportado", None),
]


def simulate(speed: float = 1.0) -> int:
    run_id = "sim_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    total = 0.0
    print(f"[sim] run_id={run_id} speed={speed} eventos={len(TIMELINE)}")
    for delay, agent, stage, status, message, progress in TIMELINE:
        time.sleep(max(0.0, delay / speed))
        total += delay
        emit_event(agent, stage, status, message, run_id=run_id, progress=progress)
        prog = f" progress={progress:.2f}" if progress is not None else ""
        print(f"[{status:>11}] {agent:<11} {stage:<16} {message}{prog}")
    print(f"[sim] listo: {len(TIMELINE)} eventos en {total:.1f}s (speed={speed})")
    print("[sim] escribe en runs/factory_live.jsonl y runs/" + run_id + "/events.jsonl")
    return 0


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Simula (sin red/LLM/Blender) una corrida completa de la fabrica.")
    p.add_argument("--speed", type=float, default=1.0,
                   help="factor de velocidad: >1 acelera, <1 ralentiza (default 1.0)")
    args = p.parse_args(argv)
    if args.speed <= 0:
        p.error("--speed debe ser > 0")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    return simulate(speed=args.speed)


if __name__ == "__main__":
    raise SystemExit(main())
