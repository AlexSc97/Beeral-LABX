#!/usr/bin/env python3
"""Orquestador de cola headless: renderiza en lote todos los shot_XX.blend de un run.

Para cada escena del timing_manifest.json del run:
  * Si assets_3d/scene_XX.mp4 ya existe y su conteo de frames coincide EXACTO con
    ffprobe (y no se paso --force) -> [SKIP].
  * Si existe shots/shot_XX.blend (o shot_XX.blend en la raiz del run) -> invoca
    scripts/render_blender_shot.py con el --frames exacto de esa escena -> [OK].
  * Si aun no existe el .blend -> [PENDING] (no aborta las demas escenas).

Al final imprime una tabla de estado de TODAS las escenas del manifiesto y, si --assemble + todas
estan en OK / SKIP validado, ejecuta scripts/assemble_short.py --reuse-run <run_dir>
--assets-dir <assets_dir> (reutiliza output/master.wav y el .ass del run: no se regenera Edge TTS).

Uso:
    .venv/Scripts/python.exe scripts/render_run_batch.py --run-dir runs/render_XXXX \
        [--only 2,3,4] [--force] [--assemble] [--bgm musica.mp3] [--output-name salida.mp4] \
        [--shots-dir DIR] [--assets-dir DIR]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import render_blender_shot as rbs  # noqa: E402

try:  # telemetria de fabrica (opcional): jamas debe romper el pipeline
    from factory_events import emit_event  # noqa: E402
except Exception:  # pragma: no cover
    def emit_event(*a, **k):  # type: ignore[misc]
        return None

STATUS_OK = "OK"
STATUS_SKIP = "SKIP"
STATUS_PENDING = "PENDING"
STATUS_FAIL = "FAIL"


def _resolve(p: str | Path) -> Path:
    path = Path(p).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


def _quiet_probe_frames(video: Path) -> int | None:
    """Cuenta exacta de frames de video del mp4 (nb_read_frames) o None si falla."""
    if not video.is_file():
        return None
    try:
        info = rbs.ffprobe_info(video)
    except SystemExit:
        return None
    vstreams = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
    if len(vstreams) != 1:
        return None
    v = vstreams[0]
    nb = v.get("nb_read_frames") or v.get("nb_frames")
    return int(nb) if nb is not None else None


def _load_scenes(run_dir: Path) -> list[dict]:
    manifest_path = run_dir / "timing_manifest.json"
    if not manifest_path.is_file():
        raise SystemExit(f"ERROR: no existe timing_manifest.json en {run_dir}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    scenes = []
    for scene in manifest["scenes"]:
        scenes.append({
            "scene_index": int(scene["scene_index"]),
            "frames": int(scene["frames"]),
            "duration_sec": float(scene["duration_sec"]),
        })
    scenes.sort(key=lambda s: s["scene_index"])
    return scenes


def _find_blend(run_dir: Path, idx: int, shots_dir: Path | None = None) -> Path | None:
    candidates: list[Path] = []
    if shots_dir is not None:
        candidates.append(shots_dir / f"shot_{idx:02d}.blend")
    candidates += [run_dir / "shots" / f"shot_{idx:02d}.blend",
                   run_dir / f"shot_{idx:02d}.blend"]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _parse_only(value: str | None) -> set[int] | None:
    if not value:
        return None
    out = set()
    for chunk in value.replace(" ", "").split(","):
        if not chunk:
            continue
        out.add(int(chunk))
    return out


def _discover_script(manifest_script_id: str | None, explicit: str | None) -> Path | None:
    """Compatibilidad: resolucion del script_storyboard.json (ya no se usa en --assemble).

    Se conserva para consumidores externos del modulo; el ensamblado ahora reutiliza el run.
    """
    if explicit:
        p = _resolve(explicit)
        return p if p.is_file() else None
    if not manifest_script_id:
        return None
    matches = sorted(PROJECT_ROOT.glob(f"runs/*/scripts/{manifest_script_id}.json"))
    return matches[-1] if matches else None


def _render_scene(assets_dir: Path, idx: int, frames: int, blend: Path,
                  blender_exe: str | None) -> tuple[str, float, int | None, str]:
    """Renderiza una escena. Devuelve (status, segundos, frames_detectados, detalle)."""
    output = assets_dir / f"scene_{idx:02d}.mp4"
    cmd = [
        sys.executable, str(SCRIPTS_DIR / "render_blender_shot.py"),
        "--blend", str(blend),
        "--output", str(output),
        "--frames", str(frames),
    ]
    if blender_exe:
        cmd += ["--blender-exe", blender_exe]
    t0 = time.perf_counter()
    proc = subprocess.run(cmd)
    elapsed = time.perf_counter() - t0
    if proc.returncode != 0:
        return STATUS_FAIL, elapsed, None, f"render_blender_shot exit={proc.returncode}"
    probed = _quiet_probe_frames(output)
    if probed != frames:
        return STATUS_FAIL, elapsed, probed, f"frames {probed} != {frames}"
    return STATUS_OK, elapsed, probed, f"{output.name}"


def run_batch(args) -> int:
    run_dir = _resolve(args.run_dir)
    if not run_dir.is_dir():
        print(f"ERROR: no existe el run dir: {run_dir}", file=sys.stderr)
        return 2

    scenes = _load_scenes(run_dir)
    only = _parse_only(args.only)
    manifest = json.loads((run_dir / "timing_manifest.json").read_text(encoding="utf-8"))
    script_id = manifest.get("script_id")

    shots_dir = _resolve(args.shots_dir) if args.shots_dir else (run_dir / "shots")
    assets_dir = _resolve(args.assets_dir) if args.assets_dir else (run_dir / "assets_3d")

    print(f"[batch] run_dir={run_dir}")
    print(f"[batch] shots_dir={shots_dir} assets_dir={assets_dir}")
    print(f"[batch] escenas en manifiesto: {len(scenes)}"
          + (f" (filtradas por --only={sorted(only)})" if only else ""))
    run_id = run_dir.name
    emit_event("forja_3d", "render_run_batch", "WORKING",
               f"Render por escena ({len(scenes)} escenas)", run_id=run_id)

    results: dict[int, dict] = {}
    for pos, scene in enumerate(scenes, start=1):
        idx = scene["scene_index"]
        frames = scene["frames"]
        emit_event("forja_3d", "render_run_batch", "WORKING",
                   f"Escena {idx:02d}", run_id=run_id, progress=pos / len(scenes))
        if only is not None and idx not in only:
            continue

        output = assets_dir / f"scene_{idx:02d}.mp4"
        pro_a = _quiet_probe_frames(output)
        # SKIP: mp4 existente con conteo exacto de frames (salvo --force)
        if not args.force and pro_a == frames:
            results[idx] = {"status": STATUS_SKIP, "frames": pro_a, "expected": frames,
                            "secs": 0.0, "blend": None, "detail": f"{output.name} ya valido"}
            print(f"[SKIP] escena {idx:02d}: {output.name} ({pro_a} frames OK)")
            continue

        blend = _find_blend(run_dir, idx, shots_dir)
        if blend is None:
            results[idx] = {"status": STATUS_PENDING, "frames": None, "expected": frames,
                            "secs": 0.0, "blend": None, "detail": "sin .blend"}
            print(f"[PENDING] escena {idx:02d}: falta shot_{idx:02d}.blend (esperados {frames} frames)")
            continue

        if args.force and pro_a is not None:
            print(f"[batch] escena {idx:02d}: --force, se re-renderiza pese a {output.name}")
        print(f"[batch] escena {idx:02d}: render {blend.name} -> {output.name} ({frames} frames)")
        status, secs, probed, detail = _render_scene(assets_dir, idx, frames, blend, args.blender_exe)
        results[idx] = {"status": status, "frames": probed, "expected": frames,
                        "secs": secs, "blend": str(blend), "detail": detail}
        print(f"[{status}] escena {idx:02d}: {detail} ({frames} frames, {secs:.2f}s)")

    # --- Tabla final de estado ---
    print("")
    print("[batch] ==== TABLA DE ESTADO ====")
    print(f"{'escena':<7} {'estado':<8} {'frames':<12} {'tiempo':<10} detalle")
    ok_count = skip_count = pending_count = fail_count = 0
    for scene in scenes:
        idx = scene["scene_index"]
        if idx not in results:
            print(f"{idx:02d}      {'(omit)':<8} {'-':<12} {'-':<10} fuera de --only")
            continue
        r = results[idx]
        if r["status"] == STATUS_OK:
            ok_count += 1
        elif r["status"] == STATUS_SKIP:
            skip_count += 1
        elif r["status"] == STATUS_PENDING:
            pending_count += 1
        else:
            fail_count += 1
        frames_str = f"{r['frames']}/{r['expected']}" if r["frames"] is not None else f"-/{r['expected']}"
        secs_str = f"{r['secs']:.2f}s" if r["secs"] else "-"
        print(f"{idx:02d}      {r['status']:<8} {frames_str:<12} {secs_str:<10} {r['detail']}")
    print(f"[batch] resumen: OK={ok_count} SKIP={skip_count} PENDING={pending_count} FAIL={fail_count}")

    selected = [idx for idx in results if results[idx]["status"] in (STATUS_OK, STATUS_SKIP)]
    all_good = (fail_count == 0 and pending_count == 0
                and len(selected) == (len(scenes) if only is None else len(only)))
    emit_event("forja_3d", "render_run_batch", "ERROR" if fail_count else "DONE",
               f"render: OK={ok_count} SKIP={skip_count} PENDING={pending_count} FAIL={fail_count}",
               run_id=run_id,
               meta={"ok": ok_count, "skip": skip_count, "pending": pending_count, "fail": fail_count})

    if args.assemble:
        if not all_good:
            print("[batch] --assemble solicitado pero no todas las escenas estan OK/SKIP; se omite.")
        else:
            rc = _run_assemble(run_dir, script_id, args, assets_dir)
            if rc != 0:
                return rc

    return 1 if fail_count else 0


def _run_assemble(run_dir: Path, script_id: str | None, args, assets_dir: Path | None = None) -> int:
    """--assemble: ensambla REUTILIZANDO el audio/.ass del run (no regenera Edge TTS).

    El timing_manifest.json del run ya trae script_id, duracion y orden de escenas, y su
    output/master.wav + .ass son la fuente de la verdad del audio: se pasan con --reuse-run para
    que los timestamps no cambien. Los clips scene_XX.mp4 se toman de `assets_dir` (por defecto
    <run_dir>/assets_3d, sobreescribible con --assets-dir).
    """
    del script_id  # el manifiesto del run ya identifica el guion
    if assets_dir is None:
        assets_dir = run_dir / "assets_3d"
    cmd = [
        sys.executable, str(SCRIPTS_DIR / "assemble_short.py"),
        "--reuse-run", str(run_dir),
        "--assets-dir", str(assets_dir),
    ]
    if args.bgm:
        cmd += ["--bgm", str(_resolve(args.bgm))]
    if getattr(args, "output_name", None):
        cmd += ["--output-name", getattr(args, "output_name")]
    if args.top_title:
        print("[batch] --top-title se ignora en --assemble: se reutiliza el .ass del run, que ya "
              "lleva quemado su titulo.")
    if getattr(args, "script", None):
        print("[batch] --script se ignora en --assemble: el script_id sale del timing_manifest.json.")
    print(f"[batch] --assemble: {' '.join(cmd)}")
    return subprocess.run(cmd).returncode


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Orquestador de render en cola para los shot_XX.blend de un run")
    p.add_argument("--run-dir", required=True, help="ruta a runs/render_XXXX")
    p.add_argument("--only", default=None, help="lista de escenas a procesar, p. ej. 2,3,4")
    p.add_argument("--force", action="store_true", help="re-renderiza aunque el mp4 ya exista con los frames exactos")
    p.add_argument("--assemble", action="store_true",
                   help="si TODAS las escenas del manifiesto quedan OK/SKIP, ejecuta "
                        "scripts/assemble_short.py --reuse-run <run_dir> --assets-dir <assets_dir> "
                        "automaticamente (reutiliza master.wav y .ass)")
    p.add_argument("--bgm", default=None, help="musica de fondo para el ensamblado (.mp3/.wav)")
    p.add_argument("--output-name", default=None,
                   help="nombre del mp4 de salida dentro de <run_dir>/output (evita pisar renders previos)")
    p.add_argument("--shots-dir", default=None,
                   help="carpeta de los shot_XX.blend (por defecto <run_dir>/shots)")
    p.add_argument("--assets-dir", default=None,
                   help="carpeta de salida de los scene_XX.mp4 y de entrada del ensamblado "
                        "(por defecto <run_dir>/assets_3d)")
    p.add_argument("--script", default=None,
                   help="ignorado en --assemble (compatibilidad): el script_id sale del timing_manifest.json")
    p.add_argument("--top-title", default=None, help="ignorado en --assemble (se reutiliza el .ass del run)")
    p.add_argument("--blender-exe", default=None, help="ruta a blender.exe (autodetectado si se omite)")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    return run_batch(args)


if __name__ == "__main__":
    raise SystemExit(main())
