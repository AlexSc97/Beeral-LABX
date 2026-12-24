#!/usr/bin/env python3
"""repair_scene_v2.py - continuidad visual de una escena vestida con el estilo V2.2.

Reparaciones de continuidad aplicadas a un .blend YA vestido por `apply_style_v2.py`
(Escena 01 quedo fuera de la linea base del laboratorio):

  * Driver del agua: garantiza `frame * 0.010` sobre el socket W del Noise Texture de
    MAT_WATER_DARK_GREEN (se fuerza `noise_dimensions=4D` para que el socket exista y el
    driver tenga efecto). Si el driver ya existe, se conserva intacto.
    Motivo: el shot_01.blend del agente perdio ese driver al re-construir el material del agua
    y el resto de escenas si lo tienen.
  * `scene.view_settings.exposure` (continuidad con Escenas 02-08).
  * `CAM_MAIN.data.dof.aperture_fstop` (+ `use_dof=True`).

Opcionalmente renderiza un preview PNG del frame medio DESPUES de guardar los arreglos (los
ajustes de salida del preview no se guardan en el .blend).

Uso:
    blender -b --factory-startup -P scripts/repair_scene_v2.py -- \
        --blend runs/<run>/shots_v2/shot_01.blend --exposure 0.05 --fstop 2.0 \
        --preview-frame 75 --preview-out runs/<run>/shots_v2/preview_01.png \
        [--report-out <json>]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import bpy

WATER_MATERIAL = "MAT_WATER_DARK_GREEN"
WATER_OBJ = "ENV_WATER_SURFACE"
WATER_DRIVER_EXPR = "frame * 0.010"
CAM = "CAM_MAIN"

REPORT: dict = {}


def warn(msg: str) -> None:
    print(f"[WARN] {msg}", file=sys.stderr)


def parse_args(argv=None):
    argv = sys.argv if argv is None else argv
    tail = argv[argv.index("--") + 1:] if "--" in argv else []
    p = argparse.ArgumentParser(description="Reparaciones de continuidad de una escena V2.2")
    p.add_argument("--blend", required=True, help=".blend vestido (se abre y se vuelve a guardar)")
    p.add_argument("--exposure", type=float, default=None, help="scene.view_settings.exposure")
    p.add_argument("--fstop", type=float, default=None, help="CAM_MAIN.data.dof.aperture_fstop")
    p.add_argument("--preview-frame", type=int, default=None)
    p.add_argument("--preview-out", default=None)
    p.add_argument("--report-out", default=None)
    return p.parse_args(tail)


def water_noise(mat):
    nt = getattr(mat, "node_tree", None)
    if nt is None:
        return None, None
    return nt, next((n for n in nt.nodes if n.type == "TEX_NOISE"), None)


def ensure_water_driver() -> dict:
    """Garantiza `frame * 0.010` en el W del Noise Texture del agua. Idempotente."""
    res = {"status": "skipped", "data_path": None, "expression": None}
    mat = bpy.data.materials.get(WATER_MATERIAL)
    if mat is None:
        obj = bpy.data.objects.get(WATER_OBJ)
        if obj is not None and obj.data.materials:
            mat = obj.data.materials[0]
    if mat is None:
        warn(f"no se encontro {WATER_MATERIAL} ni material en {WATER_OBJ}")
        return res
    nt, noise = water_noise(mat)
    if nt is None or noise is None:
        warn(f"no se encontro Noise Texture en {mat.name}")
        return res
    try:
        if noise.noise_dimensions != "4D":
            noise.noise_dimensions = "4D"
            res["forced_4d"] = True
            print("[repair] Noise Texture -> noise_dimensions=4D")
    except Exception as exc:  # noqa: BLE001
        warn(f"no se pudo forzar noise_dimensions=4D: {exc}")
    w_socket = noise.inputs.get("W")
    if w_socket is None:
        warn(f"{noise.name} no expone socket W")
        return res
    data_path = f'nodes["{noise.name}"].inputs["W"].default_value'
    res["data_path"] = data_path
    existing = None
    if nt.animation_data:
        for fc in nt.animation_data.drivers:
            if fc.data_path == data_path:
                existing = fc
                break
    if existing is not None:
        res["status"] = "preserved"
        res["expression"] = existing.driver.expression
        print(f"[repair] driver del agua ya presente (intacto): {existing.driver.expression!r}")
        return res
    fc = w_socket.driver_add("default_value")
    drv = fc.driver
    drv.type = "SCRIPTED"
    drv.expression = WATER_DRIVER_EXPR
    for var in list(drv.variables):
        drv.variables.remove(var)
    res["status"] = "recreated"
    res["expression"] = drv.expression
    print(f"[repair] driver del agua re-creado: {drv.expression!r} en {data_path}")
    return res


def snapshot_render(scene) -> dict:
    img = scene.render.image_settings
    snap = {"filepath": scene.render.filepath, "use_file_extension": scene.render.use_file_extension,
            "frame": scene.frame_current}
    for key in ("media_type", "file_format", "color_mode"):
        if hasattr(img, key):
            snap[f"img_{key}"] = getattr(img, key)
    return snap


def restore_render(scene, snap: dict) -> None:
    img = scene.render.image_settings
    scene.render.filepath = snap["filepath"]
    scene.render.use_file_extension = snap["use_file_extension"]
    if "img_media_type" in snap:
        try:
            img.media_type = snap["img_media_type"]
        except Exception as exc:  # noqa: BLE001
            warn(f"no se pudo restaurar media_type: {exc}")
    for key in ("img_file_format", "img_color_mode"):
        if key in snap:
            attr = key.replace("img_", "")
            if hasattr(img, attr):
                try:
                    setattr(img, attr, snap[key])
                except Exception as exc:  # noqa: BLE001
                    warn(f"no se pudo restaurar {attr}: {exc}")
    scene.frame_set(snap["frame"])


def render_preview(scene, frame: int, png: Path) -> float:
    """media_type=IMAGE ANTES de file_format=PNG (si no, el enum no expone PNG)."""
    scene.frame_set(frame)
    img = scene.render.image_settings
    if hasattr(img, "media_type"):
        try:
            img.media_type = "IMAGE"
        except Exception as exc:  # noqa: BLE001
            warn(f"media_type=IMAGE fallo: {exc}")
    img.file_format = "PNG"
    img.color_mode = "RGB"
    scene.render.use_file_extension = False
    scene.render.filepath = str(png)
    png.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    bpy.ops.render.render(write_still=True)
    return time.perf_counter() - t0


def main() -> int:
    args = parse_args()
    blend = Path(args.blend).expanduser().resolve()
    if not blend.is_file():
        raise SystemExit(f"no existe --blend: {blend}")
    print(f"[repair] abriendo {blend}")
    bpy.ops.wm.open_mainfile(filepath=str(blend))
    scene = bpy.context.scene

    REPORT["water_driver"] = ensure_water_driver()

    if args.exposure is not None:
        scene.view_settings.exposure = float(args.exposure)
        print(f"[repair] exposure = {scene.view_settings.exposure}")
    cam = bpy.data.objects.get(CAM)
    if args.fstop is not None:
        if cam is not None and cam.type == "CAMERA":
            cam.data.dof.use_dof = True
            cam.data.dof.aperture_fstop = float(args.fstop)
            print(f"[repair] aperture_fstop = {cam.data.dof.aperture_fstop}")
        else:
            warn("CAM_MAIN no es camara; no se ajusto el DoF")

    # Verificacion del driver antes de guardar (valores reales en frame 1 vs 60).
    water = bpy.data.objects.get(WATER_OBJ)
    mat = bpy.data.materials.get(WATER_MATERIAL) or (water.data.materials[0]
                                                    if water and water.data.materials else None)
    nt, noise = water_noise(mat) if mat else (None, None)
    vals = {}
    if noise is not None:
        for frame in (1, 60):
            scene.frame_set(frame)
            bpy.context.view_layer.update()
            try:
                vals[str(frame)] = round(float(noise.inputs["W"].default_value), 6)
            except Exception as exc:  # noqa: BLE001
                vals[str(frame)] = f"err {exc}"
        scene.frame_set(1)
    REPORT["water_w"] = vals
    REPORT["water_driver_active"] = (isinstance(vals.get("1"), float)
                                     and isinstance(vals.get("60"), float)
                                     and vals["1"] != vals["60"])
    REPORT["exposure"] = float(scene.view_settings.exposure)
    REPORT["aperture_fstop"] = (float(cam.data.dof.aperture_fstop) if cam is not None else None)

    bpy.ops.wm.save_as_mainfile(filepath=str(blend))
    print(f"[repair] guardado {blend}")

    if args.preview_frame is not None and args.preview_out:
        snap = snapshot_render(scene)
        png = Path(args.preview_out).expanduser().resolve()
        secs = render_preview(scene, int(args.preview_frame), png)
        restore_render(scene, snap)
        REPORT["preview"] = {"frame": int(args.preview_frame), "png": str(png),
                             "seconds": round(secs, 3)}
        print(f"[repair] preview f{args.preview_frame} {png} ({secs:.2f}s)")

    REPORT["blend"] = str(blend)
    print("[repair] REPORT=" + json.dumps(REPORT, ensure_ascii=False))
    if args.report_out:
        out = Path(args.report_out).expanduser().resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(REPORT, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
