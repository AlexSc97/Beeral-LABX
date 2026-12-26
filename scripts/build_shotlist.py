#!/usr/bin/env python3
"""Genera shotlist.json y los paquetes compactos shot_XX.json (para Antigravity + Blender MCP)
a partir del timing_manifest.json de un run del Bloque 5.

Uso:
    .venv/Scripts/python.exe scripts/build_shotlist.py \
        --timing-manifest runs/render_XXXX/timing_manifest.json

    # Paquete completo: un shot_XX.json por escena en <run>/shots/, apuntando al master:
    .venv/Scripts/python.exe scripts/build_shotlist.py \
        --timing-manifest runs/render_XXXX/timing_manifest.json \
        --all-shots --template-blend assets/3d/templates/spino_hero_master.blend

Compatibilidad: sin --all-shots el comportamiento es identico al anterior (escribe
shotlist.json + shot_01.json en la carpeta del run). Todas las rutas que se escriben van
relativas POSIX a la raiz del proyecto (mueven con el repo); al leer manifiestos previos de
Windows se normalizan los separadores (barra invertida) a `/`.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:  # telemetria de fabrica (opcional): jamas debe romper el pipeline
    from factory_events import emit_event  # noqa: E402
except Exception:  # pragma: no cover
    def emit_event(*a, **k):  # type: ignore[misc]
        return None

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


def _rel(p: Path) -> str:
    """Ruta POSIX relativa a la raiz del proyecto si esta dentro; si no, absoluta normalizada."""
    try:
        return p.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
    except ValueError:
        return _norm(p)


def _resolve(p: str | Path) -> Path:
    """Resuelve una ruta relativa contra la raiz del proyecto (no contra el CWD)."""
    path = Path(p).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


def is_shell_template(template_blend: Path) -> bool:
    """True si la plantilla es el cascaron vacio `short_template.blend` (sin heroe)."""
    return Path(template_blend).name == "short_template.blend"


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


def _full_word_timings(raw_scene: dict) -> list[dict]:
    return [
        {"word": w["word"], "start_sec": w["start_sec"], "end_sec": w["end_sec"]}
        for w in raw_scene.get("word_timings", [])
    ]


def _local_word_timings(raw_scene: dict, fps: int, frames: int) -> list[dict]:
    """Word timings con beat local del clip (.blend): local_start_sec y local_frame (1..frames).

    Los word_timings del manifiesto son absolutos respecto al Short completo; aqui se
    restan contra `start_sec` de la escena para que el director 3D no tenga que restar nada.
    """
    scene_start = float(raw_scene.get("start_sec", 0.0))
    beats = []
    for w in raw_scene.get("word_timings", []):
        rel_sec = max(0.0, float(w["start_sec"]) - scene_start)
        local_frame = int(round(rel_sec * fps)) + 1
        local_frame = max(1, min(frames, local_frame))
        beats.append({
            "word": w["word"],
            "start_sec": w["start_sec"],
            "end_sec": w["end_sec"],
            "local_start_sec": round(rel_sec, 3),
            "local_frame": local_frame,
        })
    return beats


def build(timing_manifest: Path, template_blend: Path, models_dir: Path,
          references_dir: Path, output_dir: Path | None = None,
          all_shots: bool = False) -> dict:
    manifest = json.loads(timing_manifest.read_text(encoding="utf-8"))
    run_dir = timing_manifest.parent
    output_dir = output_dir or run_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    run_id = run_dir.name
    if is_shell_template(template_blend):
        print(f"[WARN] template_blend={template_blend} es el cascaron vacio (short_template.blend): "
              "camara, luces, agua y niebla SIN el modelo/personaje. Los shots saldran sin heroe. "
              "Usa --template-blend assets/3d/templates/spino_hero_master.blend para el master validado.",
              file=sys.stderr)
    fps = int(manifest.get("fps", 30))
    scenes = manifest["scenes"]
    emit_event("forja_3d", "build_shotlist", "WORKING",
               f"Generacion de shotlist ({len(scenes)} escenas)", run_id=run_id)

    shotlist_scenes = []
    cursor_frame = 1
    for pos, scene in enumerate(scenes, start=1):
        idx = int(scene["scene_index"])
        frames = int(scene["frames"])
        emit_event("forja_3d", "build_shotlist", "WORKING",
                   f"Escena {idx}/{len(scenes)}", run_id=run_id,
                   progress=pos / len(scenes))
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
        "timing_manifest": _rel(timing_manifest),
        "fps": fps,
        "total_duration_sec": manifest.get("total_duration_sec"),
        "total_frames": manifest.get("total_frames"),
        "template_blend": _rel(template_blend),
        "primary_asset": _rel(primary_asset) if primary_asset else None,
        "primary_asset_meta": _rel(Path(str(primary_asset) + ".meta.json")) if primary_asset else None,
        "look_reference": _rel(reference) if reference else None,
        "master_audio": _rel(PROJECT_ROOT / str(manifest.get("master_audio_path", "")).replace("\\", "/")),
        "shots": shotlist_scenes,
    }
    (output_dir / "shotlist.json").write_text(
        json.dumps(shotlist, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # --- --all-shots: un shot_XX.json por escena dentro de <output_dir>/shots/ ---
    if all_shots:
        shots_dir = output_dir / "shots"
        shots_dir.mkdir(parents=True, exist_ok=True)
        assets_3d_dir = run_dir / "assets_3d"
        template_rel = _rel(template_blend)
        written = []
        for meta, raw_scene in zip(shotlist_scenes, scenes):
            idx = int(raw_scene["scene_index"])
            payload = {
                "shot_id": meta["shot_id"],
                "fps": fps,
                "frame_start": 1,
                "frame_end": meta["frames"],
                "global_frame_start": meta["frame_start"],
                "global_frame_end": meta["frame_end"],
                "frames": meta["frames"],
                "duration_sec": meta["duration_sec"],
                "on_screen_text": meta["on_screen_text"],
                "voiceover_text": meta["voiceover_text"],
                "visual_prompt": raw_scene.get("visual_prompt", ""),
                "camera_or_transition": raw_scene.get("camera_or_transition", ""),
                "template_blend": template_rel,
                "primary_asset": _rel(primary_asset) if primary_asset else None,
                "primary_asset_meta": _rel(Path(str(primary_asset) + ".meta.json")) if primary_asset else None,
                "look_reference": _rel(reference) if reference else None,
                "output_blend": _rel(shots_dir / f"shot_{idx:02d}.blend"),
                "preview_png": _rel(shots_dir / f"shot_{idx:02d}.png"),
                "output_mp4": _rel(assets_3d_dir / f"scene_{idx:02d}.mp4"),
                "word_timings": _local_word_timings(raw_scene, fps, meta["frames"]),
            }
            shot_path = shots_dir / f"shot_{idx:02d}.json"
            shot_path.write_text(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
                encoding="utf-8")
            written.append(shot_path)
        emit_event("forja_3d", "build_shotlist", "DONE",
                   f"shotlist + {len(written)} shot_XX.json generados", run_id=run_id)
        return {"shotlist": shotlist, "shots": written, "all_shots": True}

    # --- shot_01.json: paquete ultra-compacto para Escena 1 (comportamiento original) ---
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
        "output_blend": _rel(output_dir / "shot_01.blend"),
        "preview_png": _rel(output_dir / "shot_01.png"),
        "word_timings": _full_word_timings(raw_scene),
    }
    (output_dir / "shot_01.json").write_text(
        json.dumps(shot_01, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    emit_event("forja_3d", "build_shotlist", "DONE", "shotlist + shot_01.json generados",
               run_id=run_id)
    return {"shotlist": shotlist, "shot_01": shot_01}


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Genera shotlist.json y shot_XX.json desde timing_manifest.json")
    p.add_argument("--timing-manifest", required=True, help="ruta a runs/<run_id>/timing_manifest.json")
    p.add_argument("--template-blend", default=str(PROJECT_ROOT / "assets" / "3d" / "templates" / "short_template.blend"),
                   help="blend plantilla (por defecto short_template.blend; usa spino_hero_master.blend para el master)")
    p.add_argument("--models-dir", default=str(PROJECT_ROOT / "assets" / "3d" / "models"))
    p.add_argument("--references-dir", default=str(PROJECT_ROOT / "assets" / "3d" / "references"))
    p.add_argument("--output-dir", default=None, help="por defecto, la carpeta del run del manifiesto")
    p.add_argument("--all-shots", action="store_true",
                   help="genera un shot_XX.json por escena en <output-dir>/shots/ apuntando al template-blend")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    tm = _resolve(args.timing_manifest)
    if not tm.is_file():
        print(f"ERROR: no existe timing_manifest: {tm}", file=sys.stderr)
        return 2
    out = _resolve(args.output_dir) if args.output_dir else None
    res = build(
        tm,
        _resolve(args.template_blend),
        _resolve(args.models_dir),
        _resolve(args.references_dir),
        out,
        all_shots=bool(args.all_shots),
    )
    out_dir = out or tm.parent
    print(f"[ok] {out_dir / 'shotlist.json'} ({len(res['shotlist']['shots'])} shots)")
    if args.all_shots:
        for shot_path in res["shots"]:
            payload = json.loads(shot_path.read_text(encoding="utf-8"))
            print(f"[ok] {shot_path} (frames={payload['frames']}, {len(payload['word_timings'])} words)")
    else:
        print(f"[ok] {out_dir / 'shot_01.json'} ({len(res['shot_01']['word_timings'])} words)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
