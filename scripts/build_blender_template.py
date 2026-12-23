#!/usr/bin/env python3
"""Construye la plantilla Blender EEVEE determinista para shorts 1080x1920@30fps.

Uso:
    blender -b --factory-startup -P scripts/build_blender_template.py -- assets/3d/templates/short_template.blend

Calibrado para RX 5500 XT 6 GB VRAM, tono cinematografico calido/reflexivo.
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import bpy


WARNINGS: list[str] = []


def warn(msg: str) -> None:
    WARNINGS.append(msg)
    print(f"[WARN] {msg}", file=sys.stderr)


def _out_path() -> Path:
    args = sys.argv
    if "--" in args:
        tail = args[args.index("--") + 1:]
        if tail:
            return Path(tail[0]).expanduser().resolve()
    return Path("assets/3d/templates/short_template.blend").resolve()


def _ensure_nodes(idblock, label: str) -> None:
    """Activa el arbol de nodos sin disparar el DeprecationWarning de use_nodes (Blender 5+)."""
    if hasattr(idblock, "node_tree") and idblock.node_tree is not None:
        return
    try:
        idblock.use_nodes = True
    except Exception as exc:  # noqa: BLE001
        warn(f"No se pudo activar use_nodes en {label}: {exc}")


def _try_set(obj, attr: str, value, label: str | None = None) -> bool:
    label = label or f"{type(obj).__name__}.{attr}"
    if not hasattr(obj, attr):
        warn(f"Atributo no soportado, se omite: {label}")
        return False
    try:
        setattr(obj, attr, value)
        return True
    except Exception as exc:  # noqa: BLE001
        warn(f"No se pudo asignar {label}={value!r}: {exc}")
        return False


def _setup_scene() -> None:
    scene = bpy.context.scene

    # --- Motor: autodetectar EEVEE Next / EEVEE ---
    engine = None
    for candidate in ("BLENDER_EEVEE_NEXT", "BLENDER_EEVEE"):
        try:
            scene.render.engine = candidate
            engine = candidate
            break
        except Exception:  # noqa: BLE001
            continue
    if engine is None:
        warn("No se pudo asignar un motor EEVEE, se deja el actual")
    else:
        print(f"[INFO] Motor asignado: {engine}")

    # --- Resolucion / tiempo ---
    scene.render.resolution_x = 1080
    scene.render.resolution_y = 1920
    scene.render.resolution_percentage = 100
    scene.render.fps = 30
    scene.render.fps_base = 1.0
    scene.frame_start = 1
    scene.frame_end = 150
    scene.frame_current = 1

    # --- EEVEE optimizado ---
    eevee = scene.eevee
    _try_set(eevee, "taa_render_samples", 32)
    _try_set(eevee, "taa_samples", 16)
    _try_set(eevee, "volumetric_tile_size", "8")
    _try_set(eevee, "volumetric_samples", 32)
    _try_set(eevee, "volumetric_start", 1.0)
    _try_set(eevee, "volumetric_end", 45.0)

    # --- Color Management ---
    vs = scene.view_settings
    if not _try_set(vs, "view_transform", "AgX"):
        _try_set(vs, "view_transform", "Filmic")
    look_set = False
    for look in ("AgX - Medium High Contrast", "AgX - Punchy", "None"):
        if _try_set(vs, "look", look):
            look_set = True
            break
    if not look_set:
        warn("No se pudo asignar ningun look de color")
    _try_set(vs, "exposure", -0.15)

    # --- Salida de video compatible con Bloque 5 ---
    img = scene.render.image_settings
    _try_set(img, "media_type", "VIDEO")
    _try_set(img, "file_format", "FFMPEG")
    ff = scene.render.ffmpeg
    _try_set(ff, "format", "MPEG4")
    _try_set(ff, "codec", "H264")
    _try_set(ff, "constant_rate_factor", "HIGH")
    _try_set(ff, "ffmpeg_preset", "GOOD")
    _try_set(ff, "audio_codec", "NONE")


def _make_collections() -> dict:
    names = [
        "00_RIG_CAMERA",
        "01_LIGHTING_ATMO",
        "02_ENV_BASE",
        "03_HERO_SLOT",
        "04_PROPS_FG_BG",
    ]
    scene = bpy.context.scene
    cols = {}
    for name in names:
        col = bpy.data.collections.new(name)
        scene.collection.children.link(col)
        cols[name] = col
    # Eliminar la coleccion por defecto si quedo vacia
    for col in list(bpy.data.collections):
        if col.name not in cols and not col.objects and not col.children:
            bpy.data.collections.remove(col)
    return cols


def _link_only(obj, collection) -> None:
    for col in list(obj.users_collection):
        col.objects.unlink(obj)
    collection.objects.link(obj)


def _setup_world() -> None:
    world = bpy.data.worlds.new("WORLD_CRETACEOUS")
    bpy.context.scene.world = world
    _ensure_nodes(world, "WORLD_CRETACEOUS")
    nt = world.node_tree
    bg = nt.nodes.get("Background")
    if bg is None:
        bg = nt.nodes.new("ShaderNodeBackground")
        out = nt.nodes.get("World Output") or nt.nodes.new("ShaderNodeOutputWorld")
        nt.links.new(bg.outputs["Background"], out.inputs["Surface"])
    # Fondo oscuro humedo suave
    bg.inputs["Color"].default_value = (0.010, 0.020, 0.022, 1.0)
    bg.inputs["Strength"].default_value = 0.55


def _setup_mist(col) -> None:
    bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0.0, 0.0, 6.0))
    obj = bpy.context.active_object
    obj.name = "VOL_MIST_BOX"
    obj.data.name = "VOL_MIST_BOX_MESH"
    obj.dimensions = (22.0, 32.0, 12.0)
    bpy.context.view_layer.update()
    obj.display_type = "WIRE"

    mat = bpy.data.materials.new("MAT_VOL_MIST")
    _ensure_nodes(mat, "MAT_VOL_MIST")
    nt = mat.node_tree
    for n in list(nt.nodes):
        nt.nodes.remove(n)
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    vol = nt.nodes.new("ShaderNodeVolumePrincipled")
    vol.inputs["Color"].default_value = (1.0, 0.82, 0.62, 1.0)
    if "Density" in vol.inputs:
        vol.inputs["Density"].default_value = 0.015
    if "Anisotropy" in vol.inputs:
        vol.inputs["Anisotropy"].default_value = 0.68
    nt.links.new(vol.outputs[0], out.inputs["Volume"])
    obj.data.materials.append(mat)
    _link_only(obj, col)


def _setup_water(col) -> None:
    bpy.ops.mesh.primitive_plane_add(size=45.0, location=(0.0, 0.0, 0.0))
    obj = bpy.context.active_object
    obj.name = "ENV_WATER_SURFACE"
    obj.data.name = "ENV_WATER_SURFACE_MESH"

    mat = bpy.data.materials.new("MAT_WATER_DARK_GREEN")
    _ensure_nodes(mat, "MAT_WATER_DARK_GREEN")
    nt = mat.node_tree
    for n in list(nt.nodes):
        nt.nodes.remove(n)
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.inputs["Base Color"].default_value = (0.012, 0.030, 0.022, 1.0)
    bsdf.inputs["Roughness"].default_value = 0.07
    if "Metallic" in bsdf.inputs:
        bsdf.inputs["Metallic"].default_value = 0.35
    if "Specular IOR Level" in bsdf.inputs:
        bsdf.inputs["Specular IOR Level"].default_value = 0.6

    noise = nt.nodes.new("ShaderNodeTexNoise")
    noise.noise_dimensions = "4D"
    noise.inputs["Scale"].default_value = 6.0
    noise.inputs["Detail"].default_value = 4.0
    noise.inputs["Roughness"].default_value = 0.55
    if "Distortion" in noise.inputs:
        noise.inputs["Distortion"].default_value = 0.4

    # Driver: W = frame * 0.010 (expresion nativa, sin variables externas)
    w_socket = noise.inputs["W"]
    try:
        fc = w_socket.driver_add("default_value")
        drv = fc.driver
        drv.type = "SCRIPTED"
        drv.expression = "frame * 0.010"
        for var in list(drv.variables):
            drv.variables.remove(var)
    except Exception as exc:  # noqa: BLE001
        warn(f"No se pudo crear driver del Noise 4D: {exc}")

    bump = nt.nodes.new("ShaderNodeBump")
    bump.inputs["Strength"].default_value = 0.22
    bump.inputs["Distance"].default_value = 0.15
    nt.links.new(noise.outputs["Fac"], bump.inputs["Height"])
    nt.links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])

    obj.data.materials.append(mat)
    _link_only(obj, col)


def _setup_hero_anchor(col) -> None:
    bpy.ops.object.empty_add(type="PLAIN_AXES", location=(0.0, 0.0, 0.0))
    obj = bpy.context.active_object
    obj.name = "HERO_ANCHOR"
    obj.empty_display_size = 0.5
    _link_only(obj, col)


def _setup_camera_rig(col) -> None:
    bpy.ops.object.empty_add(type="SPHERE", location=(0.0, 0.0, 1.8))
    target = bpy.context.active_object
    target.name = "CAM_TARGET"
    target.empty_display_size = 0.25
    _link_only(target, col)

    cam_data = bpy.data.cameras.new("CAM_MAIN_DATA")
    cam_data.lens = 38.0
    cam_data.sensor_width = 36.0
    cam_data.dof.use_dof = True
    cam_data.dof.focus_object = target
    cam_data.dof.aperture_fstop = 3.5
    cam_obj = bpy.data.objects.new("CAM_MAIN", cam_data)
    cam_obj.location = (0.0, -9.0, 2.4)
    col.objects.link(cam_obj)

    con = cam_obj.constraints.new("TRACK_TO")
    con.target = target
    con.track_axis = "TRACK_NEGATIVE_Z"
    con.up_axis = "UP_Y"

    bpy.context.scene.camera = cam_obj


def _add_light(col, name, data):
    obj = bpy.data.objects.new(name, data)
    col.objects.link(obj)
    return obj


def _setup_lights(col) -> None:
    # KEY_SUN_GOLDEN: sol rasante trasero, calido de amanecer
    sun_data = bpy.data.lights.new("KEY_SUN_GOLDEN_DATA", type="SUN")
    sun_data.energy = 4.5
    sun_data.color = (1.0, 0.72, 0.42)
    _try_set(sun_data, "angle", math.radians(3.0))
    sun = _add_light(col, "KEY_SUN_GOLDEN", sun_data)
    sun.location = (0.0, 12.0, 3.0)
    sun.rotation_euler = (math.radians(80.0), 0.0, math.radians(165.0))

    # FILL_SOFT_COOL: area suave fria
    fill_data = bpy.data.lights.new("FILL_SOFT_COOL_DATA", type="AREA")
    fill_data.energy = 55.0
    fill_data.color = (0.62, 0.78, 1.0)
    fill_data.size = 8.0
    fill = _add_light(col, "FILL_SOFT_COOL", fill_data)
    fill.location = (-5.0, -6.0, 5.0)
    fill.rotation_euler = (math.radians(62.0), 0.0, math.radians(-40.0))

    # EYE_CATCHLIGHT: area pequena frontal baja intensidad
    eye_data = bpy.data.lights.new("EYE_CATCHLIGHT_DATA", type="AREA")
    eye_data.energy = 6.0
    eye_data.color = (1.0, 0.96, 0.90)
    eye_data.size = 0.6
    eye = _add_light(col, "EYE_CATCHLIGHT", eye_data)
    eye.location = (0.35, -7.5, 2.1)
    eye.rotation_euler = (math.radians(88.0), 0.0, math.radians(4.0))


def build(out_path: Path) -> None:
    bpy.ops.wm.read_factory_settings(use_empty=True)
    _setup_scene()
    cols = _make_collections()
    _setup_world()
    _setup_mist(cols["01_LIGHTING_ATMO"])
    _setup_water(cols["02_ENV_BASE"])
    _setup_hero_anchor(cols["03_HERO_SLOT"])
    _setup_camera_rig(cols["00_RIG_CAMERA"])
    _setup_lights(cols["01_LIGHTING_ATMO"])

    out_path.parent.mkdir(parents=True, exist_ok=True)
    bpy.ops.wm.save_as_mainfile(filepath=str(out_path))
    print(f"[OK] Plantilla guardada en: {out_path}")
    if WARNINGS:
        print(f"[OK] Warnings ({len(WARNINGS)}):")
        for w in WARNINGS:
            print(f"  - {w}")
    else:
        print("[OK] Warnings: ninguno")


def main() -> None:
    out = _out_path()
    if out.suffix.lower() != ".blend":
        out = out.with_suffix(".blend")
    build(out)


if __name__ == "__main__":
    main()
