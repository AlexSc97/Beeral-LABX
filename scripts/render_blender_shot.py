#!/usr/bin/env python3
"""Render worker headless reutilizable para shots de Blender (EEVEE, 1080x1920@30fps, MP4 H264 sin audio).

Uso:
    .venv/Scripts/python.exe scripts/render_blender_shot.py \
        --blend runs/<run>/shot_01.blend --output runs/<run>/assets_3d/scene_01.mp4 --frames 150

Fuerza deterministamente engine/resolucion/fps/rango/salida antes de renderizar, mide tiempo
total y s/frame, y valida con ffprobe (resolucion, fps, frames exactos, sin audio).
"""
from __future__ import annotations

import argparse
import glob
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

BLENDER_PY_EXPR = r"""
import bpy
scene = bpy.context.scene
engine = None
for cand in ("BLENDER_EEVEE", "BLENDER_EEVEE_NEXT"):
    try:
        scene.render.engine = cand
        engine = cand
        break
    except Exception:
        pass
if engine is None:
    raise SystemExit("No EEVEE engine available")
scene.render.resolution_x = 1080
scene.render.resolution_y = 1920
scene.render.resolution_percentage = 100
scene.render.fps = 30
scene.render.fps_base = 1.0
scene.frame_start = 1
scene.frame_end = __FRAMES__
img = scene.render.image_settings
if hasattr(img, "media_type"):
    try:
        img.media_type = "VIDEO"
    except Exception:
        pass
img.file_format = "FFMPEG"
ff = scene.render.ffmpeg
ff.format = "MPEG4"
ff.codec = "H264"
ff.constant_rate_factor = "HIGH"
ff.ffmpeg_preset = "GOOD"
ff.audio_codec = "NONE"
scene.render.use_file_extension = False
scene.render.filepath = __OUTPUT__
print("[render_worker] engine=%s %dx%d@%d fps frames=%d..%d out=%s" % (
    engine, scene.render.resolution_x, scene.render.resolution_y,
    scene.render.fps, scene.frame_start, scene.frame_end, scene.render.filepath))
bpy.ops.render.render(animation=True)
print("[render_worker] render done")
"""


def find_blender(explicit: str | None = None) -> Path:
    if explicit:
        p = Path(explicit).expanduser()
        if not p.is_file():
            raise SystemExit(f"--blender-exe no existe: {p}")
        return p
    for name in ("blender.exe", "blender"):
        found = shutil.which(name)
        if found:
            return Path(found)
    candidates = sorted(glob.glob(r"C:\Program Files\Blender Foundation\*\blender.exe"))
    if candidates:
        return Path(candidates[-1])
    raise SystemExit("No se encontro blender.exe en PATH ni en C:\\Program Files\\Blender Foundation\\*")


def ffprobe_info(video: Path) -> dict:
    cmd = ["ffprobe", "-v", "error", "-count_frames", "-show_streams", "-show_format",
           "-of", "json", str(video)]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        raise SystemExit(f"ffprobe fallo: {res.stderr.strip()}")
    return json.loads(res.stdout or "{}")


def validate_output(video: Path, frames: int, fps: int = 30) -> dict:
    info = ffprobe_info(video)
    streams = info.get("streams", [])
    vstreams = [s for s in streams if s.get("codec_type") == "video"]
    astreams = [s for s in streams if s.get("codec_type") == "audio"]
    errors = []
    if not video.is_file():
        errors.append("archivo no existe")
    if len(vstreams) != 1:
        errors.append(f"se esperaba 1 stream de video, hay {len(vstreams)}")
    else:
        v = vstreams[0]
        w, h = int(v.get("width", 0)), int(v.get("height", 0))
        if (w, h) != (1080, 1920):
            errors.append(f"resolucion {w}x{h} != 1080x1920")
        nb = int(v.get("nb_read_frames") or v.get("nb_frames") or 0)
        if nb != frames:
            errors.append(f"frames {nb} != {frames}")
        num, _, den = str(v.get("avg_frame_rate", "0/1")).partition("/")
        try:
            actual_fps = float(num) / float(den or 1)
        except ZeroDivisionError:
            actual_fps = 0.0
        if abs(actual_fps - fps) > 0.01:
            errors.append(f"fps {actual_fps:.3f} != {fps}")
    if astreams:
        errors.append(f"se esperaba 0 streams de audio, hay {len(astreams)}")
    if errors:
        raise SystemExit("VALIDACION FALLIDA:\n  - " + "\n  - ".join(errors))
    dur = float(info.get("format", {}).get("duration", 0.0))
    print(f"[ok] {video} | 1080x1920 | {fps} fps | {frames} frames | {dur:.3f}s | 0 audio")
    return info


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Render worker headless de Blender (EEVEE 1080x1920@30fps MP4 H264 sin audio)")
    p.add_argument("--blend", required=True, help="ruta al .blend a renderizar")
    p.add_argument("--output", required=True, help="ruta exacta del .mp4 de salida (ej. scene_01.mp4)")
    p.add_argument("--frames", required=True, type=int, help="numero exacto de frames a renderizar (frame 1..N)")
    p.add_argument("--fps", type=int, default=30)
    p.add_argument("--blender-exe", default=None, help="ruta a blender.exe (autodetectado si se omite)")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    blend = Path(args.blend).expanduser().resolve()
    output = Path(args.output).expanduser().resolve()
    if not blend.is_file():
        print(f"ERROR: no existe el .blend: {blend}", file=sys.stderr)
        return 2
    if args.frames < 1:
        print("ERROR: --frames debe ser >= 1", file=sys.stderr)
        return 2
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        output.unlink()
    blender = find_blender(args.blender_exe)

    expr = (BLENDER_PY_EXPR
            .replace("__FRAMES__", str(int(args.frames)))
            .replace("__OUTPUT__", repr(str(output))))
    cmd = [str(blender), "-b", str(blend), "--python-expr", expr]
    print(f"[render_worker] blender={blender}")
    print(f"[render_worker] blend={blend} output={output} frames={args.frames} fps={args.fps}")

    t0 = time.perf_counter()
    proc = subprocess.run(cmd)
    elapsed = time.perf_counter() - t0
    if proc.returncode != 0:
        print(f"ERROR: Blender termino con codigo {proc.returncode}", file=sys.stderr)
        return proc.returncode
    if not output.is_file():
        print(f"ERROR: Blender no escribio el archivo esperado: {output}", file=sys.stderr)
        return 3

    print(f"[timing] tiempo total render: {elapsed:.2f}s ({elapsed / args.frames:.3f}s/frame)")
    try:
        validate_output(output, args.frames, args.fps)
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
