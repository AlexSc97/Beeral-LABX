#!/usr/bin/env python3
"""Genera shotlist.json y shot_01.json (paquete compacto para Antigravity + Blender MCP)
a partir del timing_manifest.json de un run del Bloque 5.

Uso:
    .venv/Scripts/python.exe scripts/build_shotlist.py \
        --timing-manifest runs/render_XXXX/timing_manifest.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

STOPWORDS = {
    "para", "pero", "porque", "como", "cuando", "donde", "desde", "entre", "sobre",
    "todo", "todos", "toda", "todas", "cada", "otro", "otra", "otros", "otras",
    "este", "esta", "estos", "estas", "aquel", "aquella", "mismo", "misma",
    "tiene", "tienen", "eres", "somos", "estas", "están", "están", "hace", "hacen",
    "puede", "pueden", "solo", "sólo", "muy", "más", "menos", "algo", "nada",
    "nadie", "nunca", "siempre", "dentro", "fuera", "bajo", "ante", "hacia",
    "hasta", "según", "sin", "con", "que", "los", "las", "una", "uno", "unos",
    "unas", "del", "por", "sus", "tus", "mis", "nos", "tus", "ti", "mí", "él",
    "ella", "ellos", "ellas", "nosotros", "ustedes", "vosotros", "mundo",
}


def _norm(p: Path) -> str:
    return str(p.resolve()).replace("\\", "/")


def _keywords(word_timings: list[dict], max_beats: int = 8) -> list[dict]:
    """Resumen de palabras clave/beats para lectura rapida del LLM."""
    beats = []
    for w in word_timings:
        raw = str(w.get("word", "")).strip()
        clean = re.sub(r"[^\wáéíóúüñÁÉÍÓÚÜÑ]", "", raw, flags=re.UNICODE).lower()
        if len(clean) < 4 or clean in STOPWORDS:
            continue
        beats.append({
            "word": raw,
            "start_sec": round(float(w["start_sec"]), 3),
            "end_sec": round(float(w["end_sec"]), 3),
        })
        if len(beats) >= max_beats:
            break
    return beats


def _first_glb(models_dir: Path) -> Path | None:
    if not models_dir.is_dir():
        return None
    glbs = sorted(models_dir.glob("*.glb"))
    return glbs[0] if glbs else None


def _first_reference(refs_dir: Path) -> Path | None:
    if not refs_dir.is_dir():
        return None
    for ext in ("*.jpeg", "*.jpg", "*.png", "*.webp"):
        refs = sorted(refs_dir.glob(ext))
        if refs:
            return refs[0]
    return None


def build(timing_manifest: Path, template_blend: Path, models_dir: Path,
          references_dir: Path, output_dir: Path | None = None) -> dict:
    manifest = json.loads(timing_manifest.read_text(encoding="utf-8"))
    run_dir = timing_manifest.parent
    output_dir = output_dir or run_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    fps = int(manifest.get("fps", 30))
    scenes = manifest["scenes"]

    shotlist_scenes = []
    cursor_frame = 1
    for pos, scene in enumerate(scenes, start=1):
        idx = int(scene["scene_index"])
        frames = int(scene["frames"])
        frame_start = cursor_frame
        frame_end = cursor_frame + frames - 1
        cursor_frame = frame_end + 1
        word_timings = scene.get("word_timings", [])
        shotlist_scenes.append({
            "shot_id": f"shot_{idx:02d}",
            "scene_index": idx,
            "frame_start": frame_start,
            "frame_end": frame_end,
            "frames": frames,
            "duration_sec": round(float(scene["duration_sec"]), 3),
            "voiceover_text": scene.get("voiceover_text", ""),
            "on_screen_text": scene.get("on_screen_text", ""),
            "word_timings": _keywords(word_timings),
        })

    primary_asset = _first_glb(models_dir)
    reference = _first_reference(references_dir)

    shotlist = {
        "script_id": manifest.get("script_id"),
        "timing_manifest": _norm(timing_manifest),
        "fps": fps,
        "total_duration_sec": manifest.get("total_duration_sec"),
        "total_frames": manifest.get("total_frames"),
        "template_blend": _norm(template_blend),
        "primary_asset": _norm(primary_asset) if primary_asset else None,
        "primary_asset_meta": _norm(Path(str(primary_asset) + ".meta.json")) if primary_asset else None,
        "look_reference": _norm(reference) if reference else None,
        "master_audio": _norm(PROJECT_ROOT / str(manifest.get("master_audio_path", "").replace("\\", "/"))),
        "shots": shotlist_scenes,
    }
    (output_dir / "shotlist.json").write_text(
        json.dumps(shotlist, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # --- shot_01.json: paquete ultra-compacto para Escena 1 ---
    first = shotlist_scenes[0]
    raw_scene = scenes[0]
    shot_01 = {
        "shot_id": first["shot_id"],
        "fps": fps,
        "frame_start": first["frame_start"],
        "frame_end": first["frame_end"],
        "frames": first["frames"],
        "duration_sec": first["duration_sec"],
        "on_screen_text": first["on_screen_text"],
        "voiceover_text": first["voiceover_text"],
        "visual_prompt": raw_scene.get("visual_prompt", ""),
        "camera_or_transition": raw_scene.get("camera_or_transition", ""),
        "template_blend": shotlist["template_blend"],
        "primary_asset": shotlist["primary_asset"],
        "primary_asset_meta": shotlist["primary_asset_meta"],
        "look_reference": shotlist["look_reference"],
        "output_blend": _norm(output_dir / "shot_01.blend"),
        "preview_png": _norm(output_dir / "shot_01.png"),
        "word_timings": [
            {"word": w["word"], "start_sec": w["start_sec"], "end_sec": w["end_sec"]}
            for w in raw_scene.get("word_timings", [])
        ],
    }
    (output_dir / "shot_01.json").write_text(
        json.dumps(shot_01, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    return {"shotlist": shotlist, "shot_01": shot_01}


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Genera shotlist.json y shot_01.json desde timing_manifest.json")
    p.add_argument("--timing-manifest", required=True, help="ruta a runs/<run_id>/timing_manifest.json")
    p.add_argument("--template-blend", default=str(PROJECT_ROOT / "assets" / "3d" / "templates" / "short_template.blend"))
    p.add_argument("--models-dir", default=str(PROJECT_ROOT / "assets" / "3d" / "models"))
    p.add_argument("--references-dir", default=str(PROJECT_ROOT / "assets" / "3d" / "references"))
    p.add_argument("--output-dir", default=None, help="por defecto, la carpeta del run del manifiesto")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    tm = Path(args.timing_manifest).expanduser().resolve()
    if not tm.is_file():
        print(f"ERROR: no existe timing_manifest: {tm}", file=sys.stderr)
        return 2
    out = Path(args.output_dir).expanduser().resolve() if args.output_dir else None
    res = build(
        tm,
        Path(args.template_blend).expanduser(),
        Path(args.models_dir).expanduser(),
        Path(args.references_dir).expanduser(),
        out,
    )
    out_dir = out or tm.parent
    print(f"[ok] {out_dir / 'shotlist.json'} ({len(res['shotlist']['shots'])} shots)")
    print(f"[ok] {out_dir / 'shot_01.json'} ({len(res['shot_01']['word_timings'])} words)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
