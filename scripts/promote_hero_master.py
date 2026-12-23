#!/usr/bin/env python3
"""Promueve un shot_01.blend a una escena MAESTRA reutilizable (spino_hero_master.blend).

Ajustes limpios que aplica (solo estos):
  * Limpia la animacion (animation_data_clear) de CAM_MAIN y CAM_TARGET para que cada
    toma nueva arranque sin keyframes arrastrados de la toma 1. Conserva el constraint
    TRACK_TO de CAM_MAIN y las texturas/materiales intactos.
  * Restaura/garantiza el driver del agua: `frame * 0.010` sobre el socket W del
    Noise Texture de la superficie ENV_WATER_SURFACE (dimension 4D). Si ya existe, se
    conserva intacto; si falta, se re-crea (motivo: el shot_01.blend del agente perdio
    ese driver al re-construir el material del agua).
  * scene.view_settings.exposure = 0.05 (ligero levantamiento de sombras para movil
    con vignette=PI/5).
  * CAM_MAIN.data.dof.aperture_fstop = 2.2 (suaviza el fondo).
  * Limpia scene.render.filepath a una ruta neutra temporal. NO toca EEVEE,
    1080x1920, 30 fps, AgX ni FFMPEG H264 sin audio.
  * Empaqueta las texturas del .glb ya importado y guarda el master.

Uso:
    blender -b -P scripts/promote_hero_master.py -- <shot_01.blend> <salida_master.blend>
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import bpy

WATER_DRIVER_EXPR = "frame * 0.010"
WATER_OBJ = "ENV_WATER_SURFACE"
CAM_MAIN = "CAM_MAIN"
CAM_TARGET = "CAM_TARGET"
NEUTRAL_TIMEFILE_PREFIX = "spino_hero_master_render_"


def warn(msg: str) -> None:
    print(f"[WARN] {msg}", file=sys.stderr)


def _paths() -> tuple[Path, Path]:
    args = sys.argv
    tail = args[args.index("--") + 1:] if "--" in args else []
    if len(tail) < 2:
        raise SystemExit(
            "Uso: blender -b -P scripts/promote_hero_master.py -- <shot_01.blend> <master.blend>")
    src = Path(tail[0]).expanduser().resolve()
    dst = Path(tail[1]).expanduser().resolve()
    return src, dst


def _clear_camera_animation() -> list[str]:
    """Limpia la animacion de la camara y el target conservando constraints."""
    cleared = []
    for name in (CAM_MAIN, CAM_TARGET):
        obj = bpy.data.objects.get(name)
        if obj is None:
            warn(f"objeto no encontrado, se omite: {name}")
            continue
        if obj.animation_data:
            obj.animation_data_clear()
            cleared.append(name)
            print(f"[git] animation_data_clear() en {name}")
        else:
            print(f"[git] {name} ya estaba sin animation_data")
        # Los constraints (p. ej. TRACK_TO) NO se tocan.
    return cleared


def _purge_orphan_camera_actions() -> list[str]:
    """Elimina acciones huerfanas de camara resultantes de animation_data_clear()."""
    removed = []
    for act in list(bpy.data.actions):
        if act.users == 0 and ("CAM_MAIN" in act.name or "CAM_TARGET" in act.name):
            removed.append(act.name)
            bpy.data.actions.remove(act)
    if removed:
        print(f"[git] acciones de camara huerfanas eliminadas: {removed}")
    return removed


def _water_noise_node(mat):
    nt = getattr(mat, "node_tree", None)
    if nt is None:
        return None, None
    for node in nt.nodes:
        if node.type == "TEX_NOISE":
            return nt, node
    return nt, None


def _ensure_water_driver(mat) -> dict:
    """Garantiza el driver del agua sobre el W del Noise Texture (dimension 4D)."""
    result = {"status": "skipped", "data_path": None, "expression": None}
    nt, noise = _water_noise_node(mat)
    if nt is None or noise is None:
        warn(f"no se encontro Noise Texture en {mat.name}")
        return result

    # El driver solo tiene efecto en ruido 4D: activamos W.
    try:
        if noise.noise_dimensions != "4D":
            noise.noise_dimensions = "4D"
            print("[git] Noise Texture -> noise_dimensions=4D")
    except Exception as exc:  # noqa: BLE001
        warn(f"no se pudo forzar noise_dimensions=4D: {exc}")

    w_socket = noise.inputs.get("W")
    if w_socket is None:
        warn(f"el Noise Texture {noise.name} no expone socket W")
        return result

    data_path = f'nodes["{noise.name}"].inputs["W"].default_value'
    result["data_path"] = data_path

    existing = None
    if nt.animation_data:
        for fc in nt.animation_data.drivers:
            if fc.data_path == data_path:
                existing = fc
                break

    if existing is not None:
        result["status"] = "preserved"
        result["expression"] = existing.driver.expression
        print(f"[git] driver del agua ya presente (intacto): {existing.driver.expression!r}")
        return result

    fc = w_socket.driver_add("default_value")
    drv = fc.driver
    drv.type = "SCRIPTED"
    drv.expression = WATER_DRIVER_EXPR
    for var in list(drv.variables):
        drv.variables.remove(var)
    result["status"] = "recreated"
    result["expression"] = drv.expression
    print(f"[git] driver del agua re-creado: {drv.expression!r} en {data_path}")
    return result


def _apply_scene_tweaks() -> dict:
    scene = bpy.context.scene
    scene.view_settings.exposure = 0.05
    print("[git] scene.view_settings.exposure = 0.05")

    cam = bpy.data.objects.get(CAM_MAIN)
    if cam and cam.type == "CAMERA":
        cam.data.dof.use_dof = True
        cam.data.dof.aperture_fstop = 2.2
        print("[git] CAM_MAIN.data.dof.aperture_fstop = 2.2")
    else:
        warn("CAM_MAIN no es una camara; no se ajusto DoF")

    neutral = Path(tempfile.gettempdir()) / NEUTRAL_TIMEFILE_PREFIX
    old = scene.render.filepath
    scene.render.filepath = str(neutral)
    print(f"[git] scene.render.filepath {old!r} -> {scene.render.filepath!r}")

    return {
        "exposure": float(scene.view_settings.exposure),
        "aperture_fstop": float(cam.data.dof.aperture_fstop) if cam else None,
        "render_filepath": scene.render.filepath,
    }


def _pack_textures() -> int:
    packed = 0
    for img in bpy.data.images:
        if img.packed_file is not None:
            packed += 1
    try:
        bpy.ops.file.pack_all()
        print("[git] bpy.ops.file.pack_all() ejecutado")
    except Exception as exc:  # noqa: BLE001
        warn(f"pack_all fallo (se conservan las texturas ya empaquetadas): {exc}")
    images = [{"name": i.name, "packed": i.packed_file is not None,
               "size": list(i.size)} for i in bpy.data.images]
    return images


def _verify(water_driver: dict) -> dict:
    """Re-verifica sobre el .blend cargado en memoria (post-tweaks)."""
    scene = bpy.context.scene
    report: dict = {}
    report["exposure"] = float(scene.view_settings.exposure)
    cam = bpy.data.objects.get(CAM_MAIN)
    report["cam_main_keyframes"] = None
    if cam is not None:
        report["cam_main_keyframes"] = {
            "has_animation_data": bool(cam.animation_data),
            "has_action": bool(cam.animation_data and cam.animation_data.action),
            "constraints": [c.type for c in cam.constraints],
        }
        report["aperture_fstop"] = float(cam.data.dof.aperture_fstop)
    target = bpy.data.objects.get(CAM_TARGET)
    report["cam_target_has_action"] = bool(target and target.animation_data and target.animation_data.action)

    # Water driver: valor del socket W en frame 1 vs 60.
    water = bpy.data.objects.get(WATER_OBJ)
    vals = {}
    if water and water.data.materials:
        mat = water.data.materials[0]
        nt, noise = _water_noise_node(mat)
        if noise is not None:
            for frame in (1, 60):
                scene.frame_set(frame)
                bpy.context.view_layer.update()
                try:
                    vals[str(frame)] = float(noise.inputs["W"].default_value)
                except Exception as exc:  # noqa: BLE001
                    vals[str(frame)] = f"err {exc}"
            scene.frame_set(1)
    report["water_w"] = vals
    report["water_driver"] = water_driver
    report["differ_frame1_60"] = (isinstance(vals.get("1"), float)
                                  and isinstance(vals.get("60"), float)
                                  and vals["1"] != vals["60"])

    meshes = [o.name for o in bpy.data.objects if o.type == "MESH"]
    report["mesh_count"] = len(meshes)
    report["meshes"] = meshes
    report["material_count"] = len(bpy.data.materials)
    report["image_count"] = len([i for i in bpy.data.images if i.type == "IMAGE"])
    report["packed_image_count"] = len([i for i in bpy.data.images if i.packed_file is not None])
    report["has_spino_mesh"] = any("Spino" in (o.data.name or "") for o in bpy.data.objects if o.type == "MESH")
    return report


def promote(src: Path, dst: Path) -> dict:
    print(f"[git] abriendo {src}")
    bpy.ops.wm.open_mainfile(filepath=str(src))

    cleared = _clear_camera_animation()
    purged = _purge_orphan_camera_actions()

    water = bpy.data.objects.get(WATER_OBJ)
    water_driver = {"status": "skipped", "data_path": None, "expression": None}
    if water and water.data.materials:
        water_driver = _ensure_water_driver(water.data.materials[0])
    else:
        warn(f"{WATER_OBJ} sin material; no se pudo verificar el driver del agua")

    tweaks = _apply_scene_tweaks()
    images = _pack_textures()

    report = _verify(water_driver)
    report["cleared_camera_anim"] = cleared
    report["purged_actions"] = purged
    report["tweaks"] = tweaks
    report["images"] = images

    dst.parent.mkdir(parents=True, exist_ok=True)
    bpy.ops.wm.save_as_mainfile(filepath=str(dst))
    report["saved_to"] = str(dst)
    print("###MASTER_REPORT###")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"[git] master guardado en {dst}")
    return report


def main() -> None:
    src, dst = _paths()
    if not src.is_file():
        raise SystemExit(f"no existe el .blend origen: {src}")
    promote(src, dst)


if __name__ == "__main__":
    main()
