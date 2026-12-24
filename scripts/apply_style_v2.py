#!/usr/bin/env python3
"""apply_style_v2.py - modulo de produccion del estilo V2.2 ("Fabula Pictorica / Silueta Atmosferica").

Productiviza el laboratorio validado `scripts/build_style_lab_v2.py` (que se conserva intacto hasta
la auditoria) generalizando sus capas por PERFIL DE CAMARA, para poder vestir cualquier escena del
short sin volver a escribir un micro-fix por escena.

Cadena por escena (misma matematica validada del laboratorio V2.2):
    A - Base ortonormal de camara (colocacion exacta en espacio de PANTALLA, NDC).
    B - Shader pictorico del heroe (Facing^3.2 -> Emission dorada) + micro-pincelada en Roughness
        + niebla/contraste de vegetacion + DOF segun perfil.
    C - Juncos parametricos (laminas acintadas) con curvatura forzada hacia AFUERA y compuerta NDC.
    D - Fauna ambiental vectorial: bandada de aves + anillos de agua sutiles.
    E - Micro-atmosfera: polen dorado con deriva Lissajous 3D y exclusion facial.

Perfiles (lo que pide cada tipo de plano):
    wide   (Escenas 1, 4, 8): shader + aves lejanas + anillos de agua sutiles + polen dorado (con
           exclusion de rostro) + juncos bajos curvados hacia AFUERA (racimos foreground) con
           verificacion NDC de que no entran en la zona central.
    medium (Escenas 2, 3, 7): shader + polen suave + anillos sutiles reducidos + aves segun mood;
           SIN juncos intrusivos (solo los racimos de orilla/fondo, tambien verificados por NDC).
    macro  (Escenas 5, 6): shader + micro-polen ultra sutil; aves, juncos y anillos grandes se
           DESACTIVAN automaticamente para no ensuciar primeros planos ni chocar con los FX de
           sensores de la Escena 6.

Moods (paleta/atmosfera):
    warm (defecto): dorado calido, la paleta del laboratorio V2.2.
    cool: atenta el brillo calido (emision del heroe y del polen) y vuelve el polen mas tenue y
          azulado; en `medium` apaga las aves.
    intimate: amplitudes bajas, DOF mas cerrado y juncos foreground un 20% mas bajos; sin aves.

Uso (Blender headless, argumentos despues de `--`):
    blender -b --factory-startup -P scripts/apply_style_v2.py -- \
        --input-blend runs/<run>/shots/shot_01.blend \
        --output-blend runs/<run>/style_v2/shot_01_wide.blend \
        --profile wide [--mood warm|cool|intimate] \
        [--no-birds] [--no-reeds] [--no-ripples] [--no-pollen] \
        [--preview-frame 100 --preview-out runs/<run>/style_v2/shot_01_wide_f100.png]

Nunca modifica el .blend de entrada: abre el original y guarda una COPIA con `save_as_mainfile`.
"""
from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
import time
from pathlib import Path

import bpy
from mathutils import Vector

WARNINGS: list[str] = []
SUMMARY: dict = {}

PROC_COLLECTION = "05_PROC_LIFE_V2"
HERO_NAMES = ("Object_7", "Spinosaurus")
WATER_MATERIAL = "MAT_WATER_DARK_GREEN"

# --------------------------------------------------------------------------------------
# Perfiles de camara: cuantas capas se visten y con que intensidad
# --------------------------------------------------------------------------------------
# Polen: (motas, radio_min, radio_max, emision_base, paso_de_emision, excluye_rostro)
POLEN_FULL = (32, 0.004, 0.009, 0.45, 0.075, True)
POLEN_SOFT = (18, 0.003, 0.007, 0.32, 0.050, True)
POLEN_MICRO = (8, 0.002, 0.004, 0.18, 0.030, False)
# Anillos de agua: (spots NDC, opacidad pico, emision pico)
RINGS_FULL = ([(6.6, -0.88, -0.60), (7.4, 0.90, -0.58), (8.8, -0.76, -0.68),
               (9.8, 0.86, -0.68), (11.2, -0.24, -0.78)], 0.24, 0.35)
RINGS_SOFT = ([(6.6, -0.88, -0.60), (7.4, 0.90, -0.58), (9.8, 0.86, -0.68)], 0.16, 0.22)

PROFILES: dict[str, dict] = {
    "wide": {
        "reeds": "wide",            # racimos foreground (hacia afuera) + orilla/fondo
        "reed_frames": (100, 200),  # frames de la compuerta NDC de los juncos foreground
        "birds": 8,
        "rings": RINGS_FULL,
        "pollen": POLEN_FULL,
        "dof": 1.8,
    },
    "medium": {
        "reeds": "banks",           # solo orilla/fondo: sin juncos intrusivos en el encuadre
        "reed_frames": (100, 200),
        "birds": 5,
        "rings": RINGS_SOFT,
        "pollen": POLEN_SOFT,
        "dof": 2.0,
    },
    "macro": {
        "reeds": None,              # auto-desactivado
        "reed_frames": (100, 200),
        "birds": None,              # auto-desactivado
        "rings": None,              # auto-desactivado (anillos grandes ensucian el primer plano)
        "pollen": POLEN_MICRO,
        "dof": 1.4,
    },
}

MOODS: dict[str, dict] = {
    "warm": {
        "hero_emission_amp": 0.22, "hero_emission_color": (1.0, 0.62, 0.28, 1.0),
        "pollen_color": (1.0, 0.68, 0.25, 1.0), "pollen_emission_scale": 1.0,
        "ring_color": (0.55, 0.48, 0.30, 1.0),
        "fog": (0.055, 0.068, 0.072, 1.0),
        "dof_scale": 1.0, "birds": "profile", "reed_scale": 1.0,
    },
    "cool": {
        "hero_emission_amp": 0.12, "hero_emission_color": (0.72, 0.82, 0.98, 1.0),
        "pollen_color": (0.62, 0.74, 0.95, 1.0), "pollen_emission_scale": 0.6,
        "ring_color": (0.42, 0.52, 0.62, 1.0),
        "fog": (0.062, 0.074, 0.086, 1.0),
        "dof_scale": 1.0, "birds": "profile", "reed_scale": 1.0,
    },
    "intimate": {
        "hero_emission_amp": 0.16, "hero_emission_color": (1.0, 0.68, 0.40, 1.0),
        "pollen_color": (1.0, 0.72, 0.34, 1.0), "pollen_emission_scale": 0.8,
        "ring_color": (0.58, 0.50, 0.34, 1.0),
        "fog": (0.050, 0.062, 0.066, 1.0),
        "dof_scale": 0.78, "birds": "off", "reed_scale": 0.80,
    },
}


def warn(msg: str) -> None:
    WARNINGS.append(msg)
    print(f"[WARN] {msg}", file=sys.stderr)


def frac(x: float) -> float:
    """Parte fraccionaria positiva (0 <= r < 1)."""
    return x - math.floor(x)


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------
def parse_args(argv=None):
    if argv is None:
        argv = sys.argv
    tail = argv[argv.index("--") + 1:] if "--" in argv else []
    p = argparse.ArgumentParser(
        description="Aplica el estilo V2.2 (Fabula Pictorica) a una copia de un .blend, por perfil "
                    "de camara. No toca el .blend de entrada.")
    p.add_argument("--input-blend", required=True, help="shot_XX.blend de origen (solo lectura)")
    p.add_argument("--output-blend", required=True, help=".blend de salida (copia vestida)")
    p.add_argument("--profile", required=True, choices=sorted(PROFILES),
                   help="perfil de camara: wide (1,4,8) / medium (2,3,7) / macro (5,6)")
    p.add_argument("--mood", default="warm", choices=sorted(MOODS),
                   help="paleta/atmosfera (default warm)")
    p.add_argument("--no-birds", action="store_true", help="desactiva la bandada de aves")
    p.add_argument("--no-reeds", action="store_true", help="desactiva los juncos/canas")
    p.add_argument("--no-ripples", action="store_true", help="desactiva los anillos de agua")
    p.add_argument("--no-pollen", action="store_true", help="desactiva las motas de polen")
    p.add_argument("--preview-frame", type=int, default=None, action="append",
                   help="frame del preview HITL (repetible); guarda un PNG por frame")
    p.add_argument("--preview-out", default=None,
                   help="archivo .png del preview, o carpeta donde escribir <stem>_f<N>.png")
    p.add_argument("--summary-out", default=None,
                   help="ruta opcional donde escribir el resumen JSON de la corrida")
    return p.parse_args(tail)


# --------------------------------------------------------------------------------------
# Utilidades Blender
# --------------------------------------------------------------------------------------
def add_driver(idblock, data_path: str, expression: str, index: int = -1):
    """Crea un driver SCRIPTED sin variables (usa `frame` nativo). Devuelve la FCurve."""
    try:
        fc = idblock.driver_add(data_path, index) if index >= 0 else idblock.driver_add(data_path)
    except Exception as exc:  # noqa: BLE001
        warn(f"driver_add fallo en {data_path}: {exc}")
        return None
    drv = fc.driver
    drv.type = "SCRIPTED"
    drv.expression = expression
    for var in list(drv.variables):
        drv.variables.remove(var)
    return fc


def ensure_collection(name: str):
    col = bpy.data.collections.get(name)
    if col is None:
        col = bpy.data.collections.new(name)
        bpy.context.scene.collection.children.link(col)
    return col


def link_only(obj, collection) -> None:
    for c in list(obj.users_collection):
        c.objects.unlink(obj)
    collection.objects.link(obj)


def new_mesh_obj(name: str, verts, faces, col):
    me = bpy.data.meshes.new(name + "_MESH")
    me.from_pydata([tuple(v) for v in verts], [], [tuple(f) for f in faces])
    me.validate()
    me.update()
    ob = bpy.data.objects.new(name, me)
    col.objects.link(ob)
    return ob


def shade_smooth(ob) -> None:
    if ob.type != "MESH":
        return
    for p in ob.data.polygons:
        p.use_smooth = True


def tri_count(ob) -> int:
    if ob.type != "MESH":
        return 0
    return sum(max(0, len(p.vertices) - 2) for p in ob.data.polygons)


def set_principled_input(bsdf, name: str, value) -> bool:
    if name in bsdf.inputs:
        try:
            bsdf.inputs[name].default_value = value
            return True
        except Exception as exc:  # noqa: BLE001
            warn(f"No se pudo asignar BSDF.{name}={value!r}: {exc}")
    return False


def new_principled_material(name: str, base_color, roughness: float):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nt = mat.node_tree
    for n in list(nt.nodes):
        nt.nodes.remove(n)
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    set_principled_input(bsdf, "Base Color", base_color)
    set_principled_input(bsdf, "Roughness", roughness)
    return mat, nt, bsdf


# --------------------------------------------------------------------------------------
# CAPA A - Base ortonormal de camara + heroe
# --------------------------------------------------------------------------------------
def camera_basis(scene, frame: int = 100):
    """Devuelve (C, forward, right, up, tan_h, tan_v) evaluados en `frame`."""
    scene.frame_set(frame)
    dg = bpy.context.evaluated_depsgraph_get()
    cam = bpy.data.objects["CAM_MAIN"]
    mw = cam.evaluated_get(dg).matrix_world
    C = mw.translation.copy()
    forward = (-mw.col[2].xyz).normalized()
    right = mw.col[0].xyz.normalized()
    up = mw.col[1].xyz.normalized()

    res_x, res_y = scene.render.resolution_x, scene.render.resolution_y
    sensor, lens = cam.data.sensor_width, cam.data.lens
    fit = cam.data.sensor_fit
    if fit == "AUTO":
        if res_x >= res_y:
            tan_h = sensor / (2.0 * lens)
            tan_v = tan_h * (res_y / res_x)
        else:
            tan_v = sensor / (2.0 * lens)
            tan_h = tan_v * (res_x / res_y)
    elif fit == "HORIZONTAL":
        tan_h = sensor / (2.0 * lens)
        tan_v = tan_h * (res_y / res_x)
    else:
        tan_v = sensor / (2.0 * lens)
        tan_h = tan_v * (res_x / res_y)
    return C, forward, right, up, tan_h, tan_v


def find_hero():
    for cand in HERO_NAMES:
        o = bpy.data.objects.get(cand)
        if o is not None and o.type == "MESH":
            return o
    for o in bpy.data.objects:
        if o.type == "MESH" and any(
            ms.material and ms.material.name in ("Spino", "Spino_Eyes") for ms in o.material_slots
        ):
            return o
    return None


def hero_center(scene, frame: int = 100):
    """Centro del espinosaurio: bbox de su malla (y HERO_ANCHOR como referencia)."""
    scene.frame_set(frame)
    dg = bpy.context.evaluated_depsgraph_get()
    hero = find_hero()
    info = {"hero_object": hero.name if hero else None, "anchor": None, "bbox_center": None}
    anchor = bpy.data.objects.get("HERO_ANCHOR")
    if anchor is not None:
        info["anchor"] = tuple(round(v, 4) for v in anchor.matrix_world.translation)
    if hero is not None:
        ev = hero.evaluated_get(dg)
        bb = [hero.matrix_world @ Vector(c) for c in ev.bound_box]
        xs = [v.x for v in bb]
        ys = [v.y for v in bb]
        zs = [v.z for v in bb]
        info["bbox_center"] = (
            round((min(xs) + max(xs)) / 2, 4),
            round((min(ys) + max(ys)) / 2, 4),
            round((min(zs) + max(zs)) / 2, 4),
        )
    return info


def hero_head_rect(scene, frame, tan_h, tan_v):
    """Caja proyectada (NDC) de la cabeza/hocico del espinosaurio en `frame`.

    Se ancla en la malla del hero: se localiza el material `Spino_Eyes`, se toma el plano Y del
    ojo y se aisla la rebanada frontal (hocico + craneo + mandibula). Devuelve (xmin,xmax,ymin,ymax).
    """
    scene.frame_set(frame)
    dg = bpy.context.evaluated_depsgraph_get()
    cam = bpy.data.objects.get("CAM_MAIN")
    if cam is None:
        return None
    cam_mw = cam.evaluated_get(dg).matrix_world
    hero = find_hero()
    if hero is None:
        return None

    ev = hero.evaluated_get(dg)
    me = ev.to_mesh()
    mw = hero.matrix_world
    pts = [mw @ v.co for v in me.vertices]

    eye_idx = None
    for i, ms in enumerate(hero.material_slots):
        if ms.material and ms.material.name == "Spino_Eyes":
            eye_idx = i
            break
    eyepoly: set = set()
    if eye_idx is not None:
        for pgn in me.polygons:
            if pgn.material_index == eye_idx:
                eyepoly.update(pgn.vertices)
    if eyepoly:
        eye_pts = [pts[i] for i in eyepoly]
        ey = sum(p.y for p in eye_pts) / len(eye_pts)
    else:
        warn("hero_head_rect: sin material 'Spino_Eyes'; se usa el borde frontal de la malla")
        ey = min(p.y for p in pts) + 0.5

    head = [p for p in pts if p.y < ey + 0.25]
    if not head:
        head = pts
    ev.to_mesh_clear()

    xs = [p.x for p in head]
    ys = [p.y for p in head]
    zs = [p.z for p in head]
    m = 0.12
    inv = cam_mw.inverted()
    us, vs = [], []
    for x in (min(xs) - m, max(xs) + m):
        for y in (min(ys) - m, max(ys) + m):
            for z in (min(zs) - m, max(zs) + m):
                loc = inv @ Vector((x, y, z))
                zdepth = -loc.z
                if zdepth <= 1e-6:
                    continue
                us.append(loc.x / zdepth / tan_h)
                vs.append(loc.y / zdepth / tan_v)
    if len(us) < 2:
        return None
    rect = (min(us), max(us), min(vs), max(vs))
    print(f"[style_v2] head_rect frame={frame} x=[{rect[0]:.3f},{rect[1]:.3f}] "
          f"y=[{rect[2]:.3f},{rect[3]:.3f}]")
    return rect


# --------------------------------------------------------------------------------------
# CAPA B - Shader unificador "Fabula Pictorica" + vegetacion + DOF
# --------------------------------------------------------------------------------------
def unify_hero_shader(emission_amp: float, emission_color, fog):
    """Anade recorte pictorico (Facing^3.2 -> Emission) y micro-textura de pincelada en Roughness.

    NO toca el ojo (Spino_Eyes) ni las texturas originales. `emission_amp` y `emission_color` los
    fija el mood (warm = dorado fuerte, cool = azulado tenue, intimate = intermedio).
    """
    touched = []
    for mat_name in ("Spino",):
        mat = bpy.data.materials.get(mat_name)
        if mat is None or not mat.node_tree:
            warn(f"Material de heroe ausente: {mat_name}")
            continue
        nt = mat.node_tree
        bsdf = next((n for n in nt.nodes if n.bl_idname == "ShaderNodeBsdfPrincipled"), None)
        if bsdf is None:
            warn(f"{mat_name}: sin Principled BSDF")
            continue

        # --- Recorte pictorico: Layer Weight (Facing) -> POWER 3.2 -> * amp -> Emission Strength
        lw = nt.nodes.new("ShaderNodeLayerWeight")
        lw.name = lw.label = "PictorialFacing"
        lw.location = (bsdf.location.x - 600, bsdf.location.y - 500)
        set_principled_input(lw, "Blend", 0.5)

        pw = nt.nodes.new("ShaderNodeMath")
        pw.name = pw.label = "FacingPow3p2"
        pw.operation = "POWER"
        pw.location = (bsdf.location.x - 380, bsdf.location.y - 500)
        pw.inputs[1].default_value = 3.2

        amp = nt.nodes.new("ShaderNodeMath")
        amp.name = amp.label = "PictorialEmissionAmp"
        amp.operation = "MULTIPLY"
        amp.location = (bsdf.location.x - 200, bsdf.location.y - 500)
        amp.inputs[1].default_value = float(emission_amp)  # fuerza baja 0.18-0.28 (por mood)

        nt.links.new(lw.outputs["Facing"], pw.inputs[0])
        nt.links.new(pw.outputs[0], amp.inputs[0])
        nt.links.new(amp.outputs[0], bsdf.inputs["Emission Strength"])
        set_principled_input(bsdf, "Emission Color", emission_color)

        # --- Micro-textura organica de pincelada en Roughness (escala anisotropica 4,18,4)
        tc = nt.nodes.new("ShaderNodeTexCoord")
        tc.name = tc.label = "BrushTexCoord"
        tc.location = (bsdf.location.x - 900, bsdf.location.y - 900)
        mp = nt.nodes.new("ShaderNodeMapping")
        mp.name = mp.label = "BrushAnisoMapping"
        mp.location = (bsdf.location.x - 720, bsdf.location.y - 900)
        mp.inputs["Scale"].default_value = (4.0, 18.0, 4.0)
        ntex = nt.nodes.new("ShaderNodeTexNoise")
        ntex.name = ntex.label = "BrushNoise"
        ntex.location = (bsdf.location.x - 540, bsdf.location.y - 900)
        ntex.inputs["Scale"].default_value = 1.0
        ntex.inputs["Detail"].default_value = 6.0
        ntex.inputs["Roughness"].default_value = 0.6
        nt.links.new(tc.outputs["Object"], mp.inputs["Vector"])
        nt.links.new(mp.outputs["Vector"], ntex.inputs["Vector"])

        rough_src = bsdf.inputs["Roughness"]
        if rough_src.is_linked:
            src_socket = rough_src.links[0].from_socket
            nt.links.remove(rough_src.links[0])
        else:
            src_socket = None
        keep = nt.nodes.new("ShaderNodeMath")
        keep.name = keep.label = "RoughKeep"
        keep.operation = "MULTIPLY"
        keep.location = (bsdf.location.x - 200, bsdf.location.y - 900)
        keep.inputs[1].default_value = 0.85
        brush = nt.nodes.new("ShaderNodeMath")
        brush.name = brush.label = "RoughBrushMix"
        brush.operation = "MULTIPLY_ADD"
        brush.location = (bsdf.location.x - 380, bsdf.location.y - 900)
        brush.inputs[1].default_value = 0.15
        if src_socket is not None:
            nt.links.new(src_socket, keep.inputs[0])
        else:
            keep.inputs[0].default_value = bsdf.inputs["Roughness"].default_value
        nt.links.new(ntex.outputs["Fac"], brush.inputs[0])
        nt.links.new(keep.outputs[0], brush.inputs[2])
        nt.links.new(brush.outputs[0], bsdf.inputs["Roughness"])

        touched.append(mat_name)
    return touched


def soften_props(fog):
    """shade_smooth + Displace CLOUDS animado + mecido sutil + menor contraste en la vegetacion."""
    veg = ("JUNGLE_TREES_DRIFTWOOD", "TREE_FERN_TRUNKS", "PREHISTORIC_FERNS", "JUNGLE_CANOPY_BOUGHS")
    tex = bpy.data.textures.new("TEX_WIND_CLOUDS_V2", type="CLOUDS")
    tex.noise_scale = 0.6
    tex.noise_depth = 2
    add_driver(tex, "noise_scale", "0.60 + 0.15*sin(frame*0.045)")

    done = []
    for i, name in enumerate(veg):
        ob = bpy.data.objects.get(name)
        if ob is None or ob.type != "MESH":
            warn(f"Prop de vegetacion ausente: {name}")
            continue
        shade_smooth(ob)
        mod = ob.modifiers.new("PROC_WIND_DISPLACE_V2", "DISPLACE")
        mod.texture = tex
        mod.texture_coords = "GLOBAL"
        mod.direction = "NORMAL"
        mod.mid_level = 0.5
        mod.strength = 0.06
        add_driver(ob, 'modifiers["PROC_WIND_DISPLACE_V2"].strength',
                   f"0.06 + 0.02*sin(frame*0.05 + {i * 1.7:.3f})")
        add_driver(ob, "rotation_euler", f"0.012*sin(frame*0.040 + {i * 2.1:.3f})", index=1)
        done.append(name)

    for mat_name in ("MAT_JUNGLE_BARK", "MAT_FERN_FROND", "MAT_DARK_CANOPY"):
        mat = bpy.data.materials.get(mat_name)
        if mat is None or not mat.node_tree:
            continue
        nt = mat.node_tree
        bsdf = next((n for n in nt.nodes if n.bl_idname == "ShaderNodeBsdfPrincipled"), None)
        if bsdf is None:
            continue
        bc = bsdf.inputs["Base Color"]
        mix = nt.nodes.new("ShaderNodeMixRGB")
        mix.name = mix.label = "FogContrastV2"
        mix.blend_type = "MIX"
        mix.location = (bsdf.location.x - 260, bsdf.location.y + 160)
        mix.inputs["Fac"].default_value = 0.28
        mix.inputs["Color2"].default_value = fog
        if bc.is_linked:
            src = bc.links[0].from_socket
            nt.links.remove(bc.links[0])
            nt.links.new(src, mix.inputs["Color1"])
        else:
            mix.inputs["Color1"].default_value = tuple(bc.default_value)
        nt.links.new(mix.outputs["Color"], bc)
    return done


def set_dof(fstop: float):
    cam = bpy.data.objects.get("CAM_MAIN")
    if cam is None:
        warn("CAM_MAIN ausente")
        return None
    prev = cam.data.dof.aperture_fstop
    cam.data.dof.aperture_fstop = fstop
    cam.data.dof.use_dof = True
    return prev


# --------------------------------------------------------------------------------------
# CAPA C - Juncos y canas parametricas (laminas acintadas) con viento vectorial
# --------------------------------------------------------------------------------------
# (d, nx, ny, arc_len, bend_angle, roll, lean, out). `out` no-nulo = racimo FOREGROUND con la
# curvatura FORZADA hacia afuera (izquierda -1 / derecha +1): ninguna hoja cruza al centro.
REED_GROUPS_FOREGROUND = [
    [(1.10, -0.95, -1.06, 0.372, 0.55, 1.9, 0.0, -1.0),
     (1.22, -1.03, -1.10, 0.480, 0.95, 0.4, 0.0, -1.0),
     (1.34, -0.91, -1.14, 0.282, 0.35, 3.2, 0.0, -1.0),
     (1.44, -1.02, -1.18, 0.564, 1.20, 2.6, 0.0, -1.0)],
    [(1.12, 1.05, -1.06, 0.342, 0.50, 1.2, 0.0, 1.0),
     (1.24, 1.15, -1.10, 0.456, 0.88, 4.0, 0.0, 1.0),
     (1.36, 1.01, -1.14, 0.264, 0.30, 2.2, 0.0, 1.0),
     (1.45, 1.13, -1.18, 0.594, 1.25, 0.8, 0.0, 1.0)],
]
REED_GROUPS_BANKS = [
    [(6.6, -0.80, -0.58, 1.30, 0.85, 1.5, -1.0, None),
     (7.4, -0.90, -0.53, 1.55, 1.05, 3.0, -1.0, None),
     (8.2, -0.72, -0.62, 1.10, 0.70, 0.6, 1.0, None)],
    [(7.0, 0.84, -0.57, 1.40, 0.90, 2.4, 1.0, None),
     (7.9, 0.93, -0.52, 1.62, 1.10, 0.9, 1.0, None),
     (8.7, 0.74, -0.63, 1.15, 0.75, 3.6, -1.0, None)],
    [(10.4, -0.35, -0.70, 1.72, 1.15, 1.0, -1.0, None),
     (11.3, 0.24, -0.72, 1.50, 0.95, 2.8, 1.0, None)],
]


def make_blade_mesh(name, arc_len, base_w, tip_w, bend_angle, lean, col, segs_h=12):
    """Lamina acintada plana: nace ancha en la base, se afina a punta y se curva con un arco
    organico de cana de rio (`bend_angle` en radianes, `lean` = +-1). El arco ocurre en el plano X-Z.
    """
    verts, faces = [], []
    eps = 1e-4
    ang = bend_angle if abs(bend_angle) > eps else eps
    radius = arc_len / ang  # radio del arco de cana
    for i in range(segs_h + 1):
        t = i / segs_h
        a = ang * t
        cx = radius * (1.0 - math.cos(a)) * lean
        cz = radius * math.sin(a) * (1.0 - 0.10 * t)  # ligero peso hacia la punta
        w = (base_w + (tip_w - base_w) * t) * 0.5
        verts.append((cx, -w, cz))
        verts.append((cx, +w, cz))
    for i in range(segs_h):
        a0 = 2 * i
        b0 = 2 * i + 1
        a1 = 2 * (i + 1)
        b1 = 2 * (i + 1) + 1
        faces.append((a0, a1, b1, b0))
    tip = len(verts)
    verts.append((radius * (1.0 - math.cos(ang)) * lean, 0.0, radius * math.sin(ang) * 0.90))
    faces.append((2 * segs_h, tip, 2 * segs_h + 1))
    ob = new_mesh_obj(name, verts, faces, col)
    shade_smooth(ob)
    return ob


def build_juncos(col, C, fwd, right, up, tan_h, tan_v, *, groups, reed_scale=1.0):
    """Juncos parametricos. `groups` decide el perfil: wide = foreground hacia afuera + orilla;
    banks = solo orilla/fondo (sin juncos intrusivos). `reed_scale` acorta los racimos foreground.
    """
    mat, _, bsdf = new_principled_material("MAT_JUNCO_V2", (0.03, 0.045, 0.025, 1.0), 0.78)
    set_principled_input(bsdf, "Specular IOR Level", 0.15)
    set_principled_input(bsdf, "Metallic", 0.0)
    set_principled_input(bsdf, "Sheen Weight", 0.0)

    def place(d, nx, ny):
        return (C + fwd * d + right * (nx * d * tan_h) + up * (ny * d * tan_v))

    stalks = []
    placements = []
    idx = 0
    for g, group in enumerate(groups):
        foreground = any(item[7] is not None for item in group)
        for (d, nx, ny, h, bend, roll, lean, out) in group:
            # Curvatura forzada hacia AFUERA: el desplazamiento horizontal del vertice superior vale
            # radius*(1-cos(bend))*lean*cos(roll); para que su signo sea el de `out` se elige
            # lean = out cuando cos(roll) > 0 y -out en caso contrario.
            if out is not None:
                lean = out if math.cos(roll) >= 0.0 else -out
            base = place(d, nx, ny)
            hh = h * reed_scale if (foreground and out is not None) else h
            ob = make_blade_mesh(f"PROC_JUNCO_V2_{idx:02d}", hh, 0.028, 0.003, bend, lean, col)
            ob.location = base
            ob.rotation_euler = (0.0, 0.0, roll)
            ob.data.materials.append(mat)
            phase = idx * 0.7
            add_driver(ob, "rotation_euler", f"0.06*sin(frame*0.055 + {phase:.4f})", index=0)
            add_driver(ob, "rotation_euler", f"0.05*sin(frame*0.048 + {phase * 1.3:.4f})", index=1)
            stalks.append(ob)
            placements.append({"d": d, "nx": nx, "ny": ny, "arc_len": hh,
                               "lean": lean, "outward": out, "foreground": foreground})
            idx += 1
    SUMMARY["junco_placements"] = placements
    return stalks


# --------------------------------------------------------------------------------------
# CAPA D - Fauna ambiental vectorial (aves + anillos de agua)
# --------------------------------------------------------------------------------------
def make_bird_body(name, col):
    verts = [
        (0.16, 0.0, 0.0),      # 0 nariz
        (-0.18, 0.0, 0.012),   # 1 cola
        (0.0, 0.0, 0.035),     # 2 arriba
        (0.0, 0.0, -0.025),    # 3 abajo
        (0.0, 0.045, 0.0),     # 4 derecha
        (0.0, -0.045, 0.0),    # 5 izquierda
        (-0.22, 0.0, 0.055),   # 6 cresta cola
    ]
    faces = [
        (0, 2, 4), (0, 4, 3), (0, 3, 5), (0, 5, 2),
        (1, 4, 2), (1, 3, 4), (1, 5, 3), (1, 2, 5),
        (1, 2, 6), (1, 6, 3),
    ]
    ob = new_mesh_obj(name, verts, faces, col)
    shade_smooth(ob)
    return ob


def make_bird_wing(name, side, col):
    s = 1.0 if side == "R" else -1.0
    verts = [
        (0.03, 0.0, 0.012), (0.03, 0.0, -0.006),
        (0.01, s * 0.10, 0.018), (-0.01, s * 0.10, -0.006),
        (-0.02, s * 0.19, 0.016), (-0.04, s * 0.19, -0.006),
        (-0.06, s * 0.27, 0.010), (-0.08, s * 0.27, -0.006),
    ]
    faces = [(0, 2, 3, 1), (2, 4, 5, 3), (4, 6, 7, 5)]
    ob = new_mesh_obj(name, verts, faces, col)
    shade_smooth(ob)
    return ob


def build_birds(col, C, fwd, right, up, tan_h, tan_v, *, count: int, frames: int):
    """Bandada lejana que cruza el encuadre. La velocidad se calcula con los frames REALES del shot."""
    mat, _, bsdf = new_principled_material(
        "MAT_BIRD_SILHOUETTE_V2", (0.018, 0.020, 0.026, 1.0), 0.85)
    set_principled_input(bsdf, "Specular IOR Level", 0.10)

    def place(d, nx, ny):
        return C + fwd * d + right * (nx * d * tan_h) + up * (ny * d * tan_v)

    birds = []
    n = max(1, int(count))
    span = max(1.0, float(frames))
    for i in range(n):
        f = i / max(1, n - 1)
        d = 15.0 + 7.0 * f                       # 15..22 m
        nx_start = -1.15 + 0.85 * ((i * 0.37) % 1.0)   # entran desde la izquierda
        ny = 0.30 + 0.42 * ((i * 0.61) % 1.0)    # tercio superior
        base = place(d, nx_start, ny)
        base.z = 4.0 + 3.5 * ((i * 0.53) % 1.0)  # Z 4.0..7.5 m
        vx = (1.30 - nx_start) * tan_h * d / span

        body = make_bird_body(f"PROC_BIRD_V2_{i:02d}_BODY", col)
        body.location = base
        body.rotation_euler = (0.0, 0.0, math.radians(-6.0 + 12.0 * ((i * 0.29) % 1.0)))
        body.data.materials.append(mat)

        wings = []
        for side in ("R", "L"):
            w = make_bird_wing(f"PROC_BIRD_V2_{i:02d}_WING_{side}", side, col)
            w.parent = body
            w.matrix_parent_inverse = body.matrix_world.inverted()
            w.location = (0.0, 0.0, 0.0)
            w.data.materials.append(mat)
            wings.append(w)

        phase = i * 0.9
        add_driver(body, "location",
                   f"{base.x:.4f} + {vx:.5f}*frame + 0.35*sin(frame*0.06 + {phase:.4f})", index=0)
        add_driver(body, "location",
                   f"{base.y:.4f} + 0.30*sin(frame*0.045 + {phase * 1.7:.4f})", index=1)
        add_driver(body, "location",
                   f"{base.z:.4f} + 0.22*sin(frame*0.05 + {phase * 0.6:.4f})", index=2)
        add_driver(body, "rotation_euler", f"0.05*sin(frame*0.20 + {phase:.4f})", index=2)
        for side, w in zip(("R", "L"), wings):
            sign = 1.0 if side == "R" else -1.0
            add_driver(w, "rotation_euler", f"{sign:.1f} * 0.55*sin(frame*0.35 + {phase:.4f})",
                       index=0)
        birds.append(body)
    return birds


def make_ring_mesh(name, col, segments=48, r_outer=1.0, thickness=0.045):
    """Anillo fino: banda radial ~30% del grosor previo (0.045 vs 0.15) - nada de aro grueso."""
    r_inner = max(0.0, r_outer - thickness)
    verts, faces = [], []
    for j in range(segments):
        a = 2.0 * math.pi * j / segments
        verts.append((r_inner * math.cos(a), r_inner * math.sin(a), 0.0))
        verts.append((r_outer * math.cos(a), r_outer * math.sin(a), 0.0))
    for j in range(segments):
        j2 = (j + 1) % segments
        faces.append((2 * j, 2 * j + 1, 2 * j2 + 1, 2 * j2))
    ob = new_mesh_obj(name, verts, faces, col)
    shade_smooth(ob)
    return ob


def new_ring_material(name, color, r_inner=0.955, r_outer=1.0, opacity_peak=0.24,
                      emission_peak=0.35):
    """Material sutil de reflejo de agua: borde desvanecido por gradiente radial + Transparent."""
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nt = mat.node_tree
    for n in list(nt.nodes):
        nt.nodes.remove(n)
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    transp = nt.nodes.new("ShaderNodeBsdfTransparent")
    mix = nt.nodes.new("ShaderNodeMixShader")
    nt.links.new(transp.outputs["BSDF"], mix.inputs[1])
    nt.links.new(bsdf.outputs["BSDF"], mix.inputs[2])
    nt.links.new(mix.outputs["Shader"], out.inputs["Surface"])

    set_principled_input(bsdf, "Base Color", color)
    set_principled_input(bsdf, "Roughness", 0.12)
    set_principled_input(bsdf, "Specular IOR Level", 0.30)
    set_principled_input(bsdf, "Emission Color", color)
    set_principled_input(bsdf, "Emission Strength", emission_peak)

    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.name = tc.label = "RingTexCoord"
    tc.location = (-1000, -200)
    vec = nt.nodes.new("ShaderNodeVectorMath")
    vec.name = vec.label = "RingRadius"
    vec.operation = "LENGTH"
    vec.location = (-820, -200)
    nt.links.new(tc.outputs["Object"], vec.inputs[0])

    mrange = nt.nodes.new("ShaderNodeMapRange")
    mrange.name = mrange.label = "RingRadialFade"
    mrange.interpolation_type = "SMOOTHSTEP"
    mrange.location = (-640, -200)
    mrange.inputs["From Min"].default_value = r_inner
    mrange.inputs["From Max"].default_value = r_outer
    mrange.inputs["To Min"].default_value = 1.0
    mrange.inputs["To Max"].default_value = 0.0
    nt.links.new(vec.outputs["Value"], mrange.inputs["Value"])

    peak = nt.nodes.new("ShaderNodeValue")
    peak.name = peak.label = "RingOpacityPeak"
    peak.location = (-640, -420)
    peak.outputs[0].default_value = opacity_peak

    mul = nt.nodes.new("ShaderNodeMath")
    mul.name = mul.label = "RingOpacity"
    mul.operation = "MULTIPLY"
    mul.location = (-440, -280)
    nt.links.new(mrange.outputs["Result"], mul.inputs[0])
    nt.links.new(peak.outputs[0], mul.inputs[1])

    inv = nt.nodes.new("ShaderNodeMath")
    inv.name = inv.label = "RingMixFac"
    inv.operation = "SUBTRACT"
    inv.location = (-260, -280)
    inv.inputs[0].default_value = 1.0
    nt.links.new(mul.outputs[0], inv.inputs[1])
    nt.links.new(inv.outputs[0], mix.inputs[0])

    return mat, nt, bsdf, peak


def build_water_rings(col, C, fwd, right, up, tan_h, tan_v, *, spots, ring_color,
                      opacity_peak, emission_peak):
    """Anillos de vida en el agua, siempre fuera de la mandibula/cabeza del heroe (|nx| alto o
    ny claramente inferior)."""
    rings = []
    mat_data = []
    for i, (d, nx, ny) in enumerate(spots):
        p = C + fwd * d + right * (nx * d * tan_h) + up * (ny * d * tan_v)
        p.z = 0.015
        ob = make_ring_mesh(f"PROC_RING_V2_{i:02d}", col, segments=48,
                            r_outer=1.0, thickness=0.045)
        ob.location = p
        mat, nt, bsdf, peak = new_ring_material(
            f"MAT_RING_V2_{i:02d}", ring_color, r_inner=0.955, r_outer=1.0,
            opacity_peak=opacity_peak, emission_peak=emission_peak)
        ob.data.materials.append(mat)

        phase = i * 9.0
        prog = f"(((frame + {phase:.1f}) % 45.0) / 45.0)"
        for ax in range(3):
            add_driver(ob, "scale", f"0.05 + 1.15 * {prog}", index=ax)
        add_driver(nt, 'nodes["Principled BSDF"].inputs["Emission Strength"].default_value',
                   f"{emission_peak:.3f} * (1.0 - {prog})")
        add_driver(nt, 'nodes["RingOpacityPeak"].outputs[0].default_value',
                   f"{opacity_peak:.3f} * (1.0 - {prog})")
        rings.append(ob)
        mat_data.append((mat, nt, bsdf, peak))
    SUMMARY["ring_spots_ndc"] = [[round(nx, 3), round(ny, 3)] for _, nx, ny in spots]
    return rings


# --------------------------------------------------------------------------------------
# CAPA E - Micro-atmosfera (polen, Lissajous 3D) + exclusion facial opcional
# --------------------------------------------------------------------------------------
def build_pollen(col, C, fwd, right, up, tan_h, tan_v, *, count, radius_span, emission_base,
                 emission_step, color, head_rects=None, exclude_face=True):
    """Motas de polen dorado con deriva Lissajous 3D. Con `exclude_face` se reubica toda mota que
    caiga sobre la caja proyectada de la cabeza/hocico del heroe (frames 50 y 100)."""
    head_rects = head_rects or {}
    mats = []
    for k in range(5):
        strength = emission_base + emission_step * k
        mat, nt, bsdf = new_principled_material(f"MAT_POLLEN_V2_{k:02d}", color, 0.55)
        set_principled_input(bsdf, "Emission Color", color)
        set_principled_input(bsdf, "Emission Strength", strength)
        set_principled_input(bsdf, "Specular IOR Level", 0.20)
        # halo semitransparente: BSDF solo en el borde (Layer Weight Facing) + Transparent BSDF
        out = next(n for n in nt.nodes if n.bl_idname == "ShaderNodeOutputMaterial")
        nt.links.remove(bsdf.outputs["BSDF"].links[0])
        transp = nt.nodes.new("ShaderNodeBsdfTransparent")
        mix = nt.nodes.new("ShaderNodeMixShader")
        lw = nt.nodes.new("ShaderNodeLayerWeight")
        lw.name = lw.label = "PollenHaloFacing"
        set_principled_input(lw, "Blend", 0.5)
        pw = nt.nodes.new("ShaderNodeMath")
        pw.name = pw.label = "PollenHaloPow"
        pw.operation = "POWER"
        pw.inputs[1].default_value = 2.0
        nt.links.new(lw.outputs["Facing"], pw.inputs[0])
        nt.links.new(pw.outputs[0], mix.inputs[0])
        nt.links.new(transp.outputs["BSDF"], mix.inputs[1])
        nt.links.new(bsdf.outputs["BSDF"], mix.inputs[2])
        nt.links.new(mix.outputs["Shader"], out.inputs["Surface"])
        mats.append(mat)

    def project(P):
        rel = P - C
        z = rel.dot(fwd)
        if z <= 1e-6:
            return None
        return (rel.dot(right) / z / tan_h, rel.dot(up) / z / tan_v)

    def inside(rect, ndc):
        if rect is None or ndc is None:
            return False
        return rect[0] <= ndc[0] <= rect[1] and rect[2] <= ndc[1] <= rect[3]

    r_min, r_max = radius_span
    motes = []
    filtered = 0
    base_rect = head_rects.get(100) or head_rects.get(50)
    for i in range(int(count)):
        d = 2.2 + (10.5 - 2.2) * frac(i * 0.6180339887)
        nx = -1.0 + 2.0 * frac(i * 0.3819660113)
        ny = -1.0 + 2.0 * frac(i * 0.7548776662)
        radius = r_min + (r_max - r_min) * frac(i * 0.2360679)

        ax = 0.18 + 0.30 * ((i * 0.13) % 1.0)
        ay = 0.15 + 0.28 * ((i * 0.27) % 1.0)
        az = 0.10 + 0.22 * ((i * 0.19) % 1.0)
        wx = 0.020 + 0.030 * ((i * 0.07) % 1.0)
        wy = 0.025 + 0.030 * ((i * 0.11) % 1.0)
        wz = 0.018 + 0.028 * ((i * 0.05) % 1.0)
        px = 6.2831853 * ((i * 0.31) % 1.0)
        py = 6.2831853 * ((i * 0.47) % 1.0)
        pz = 6.2831853 * ((i * 0.59) % 1.0)
        vz = 0.0015 + 0.0025 * ((i * 0.17) % 1.0)

        def drift(fr):
            return Vector((ax * math.sin(fr * wx + px),
                           ay * math.cos(fr * wy + py),
                           az * math.sin(fr * wz + pz) + vz * fr))

        relocated = False
        for attempt in range(8):
            p = C + fwd * d + right * (nx * d * tan_h) + up * (ny * d * tan_v)
            clash = exclude_face and any(
                inside(head_rects.get(fr), project(p + drift(fr))) for fr in (50, 100))
            if not clash:
                break
            relocated = True
            rect = base_rect or (-0.3, 0.8, -0.35, 0.25)
            cx = 0.5 * (rect[0] + rect[1])
            if attempt >= 4:
                ny = max(-0.98, rect[2] - 0.14 - 0.05 * (attempt - 4))
            elif nx >= cx:
                nx = min(0.98, rect[1] + 0.12 + 0.05 * attempt)
            else:
                nx = max(-0.98, rect[0] - 0.12 - 0.05 * attempt)
        if relocated:
            filtered += 1
        p = C + fwd * d + right * (nx * d * tan_h) + up * (ny * d * tan_v)

        bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=1, radius=radius, location=(0, 0, 0))
        ob = bpy.context.active_object
        ob.name = f"PROC_POLLEN_V2_{i:03d}"
        ob.data.name = ob.name + "_MESH"
        link_only(ob, col)
        ob.scale = (1.0, 1.0, 0.75)  # mota ligeramente achatada, mas de polvo que de perla
        shade_smooth(ob)
        ob.data.materials.append(mats[i % len(mats)])
        ob.location = p
        add_driver(ob, "location", f"{p.x:.4f} + {ax:.4f}*sin(frame*{wx:.5f} + {px:.4f})", index=0)
        add_driver(ob, "location", f"{p.y:.4f} + {ay:.4f}*cos(frame*{wy:.5f} + {py:.4f})", index=1)
        add_driver(ob, "location",
                   f"{p.z:.4f} + {az:.4f}*sin(frame*{wz:.5f} + {pz:.4f}) + {vz:.5f}*frame", index=2)
        motes.append(ob)

    SUMMARY["motes_filtered_from_head"] = filtered
    SUMMARY["pollen_count"] = len(motes)
    SUMMARY["pollen_radius_span_m"] = [r_min, r_max]
    SUMMARY["pollen_excludes_face"] = bool(exclude_face)
    print(f"[style_v2] motas={len(motes)} filtradas_fuera_de_cabeza={filtered}")
    return motes


# --------------------------------------------------------------------------------------
# Verificaciones (drivers, encuadre NDC, compuerta de juncos)
# --------------------------------------------------------------------------------------
def verify_drivers(scene, col) -> dict:
    """Lee valores reales a varios frames para probar que los drivers mueven la escena."""
    out: dict = {}

    def snap(frame):
        scene.frame_set(frame)
        bpy.context.view_layer.update()
        data = {}
        water = bpy.data.materials.get(WATER_MATERIAL)
        if water and water.node_tree:
            nt = water.node_tree.nodes.get("Noise Texture")
            if nt is not None:
                data["water_noise_W"] = round(float(nt.inputs[1].default_value), 5)
        j = bpy.data.objects.get("PROC_JUNCO_V2_00")
        if j:
            data["junco00_rot"] = [round(v, 5) for v in j.rotation_euler]
        b = bpy.data.objects.get("PROC_BIRD_V2_00_BODY")
        if b:
            data["bird00_loc"] = [round(v, 5) for v in b.location]
        w = bpy.data.objects.get("PROC_BIRD_V2_00_WING_R")
        if w:
            data["bird00_wingR_rot_x"] = round(float(w.rotation_euler[0]), 5)
        m = bpy.data.objects.get("PROC_POLLEN_V2_000")
        if m:
            data["mote000_loc"] = [round(v, 5) for v in m.location]
        r = bpy.data.objects.get("PROC_RING_V2_00")
        if r:
            data["ring00_scale"] = [round(v, 5) for v in r.scale]
        return data

    out["frame_1"] = snap(1)
    out["frame_60"] = snap(60)
    out["frame_100"] = snap(100)
    scene.frame_set(1)
    return out


def verify_framing(scene, col, tan_h, tan_v) -> dict:
    """Proyecta cada objeto nuevo al plano de imagen para confirmar que cae dentro del frustum."""
    scene.frame_set(100)
    dg = bpy.context.evaluated_depsgraph_get()
    cam = bpy.data.objects["CAM_MAIN"]
    inv = cam.evaluated_get(dg).matrix_world.inverted()

    def ndc(P):
        loc = inv @ P
        z = -loc.z
        if z <= 1e-6:
            return None
        return (loc.x / z / tan_h, loc.y / z / tan_v)

    buckets: dict = {}
    for ob in col.objects:
        r = ndc(ob.matrix_world.translation.copy())
        key = ob.name.split("_V2_")[0].replace("PROC_", "")
        b = buckets.setdefault(key, {"in_frame": 0, "out": 0, "samples": []})
        if r is None or abs(r[0]) > 1.0 or abs(r[1]) > 1.0:
            b["out"] += 1
        else:
            b["in_frame"] += 1
        if len(b["samples"]) < 3:
            b["samples"].append([round(r[0], 3), round(r[1], 3)] if r else None)
    scene.frame_set(1)
    return buckets


def verify_foreground_juncos(scene, col, frames=(100, 200),
                             nx_limit: float = 0.72, ny_limit: float = -0.15) -> dict:
    """Compuerta NDC de los racimos foreground: TODO vertice de cada junco marcado como foreground
    debe quedar fuera de la zona central |nx| < 0.72 y por debajo de ny = -0.15 (cuerpo/hocico del
    espinosaurio). Si el perfil no tiene racimos foreground, la compuerta se reporta como n/a."""
    out: dict = {}
    for frame in frames:
        C, fwd, right, up, tan_h, tan_v = camera_basis(scene, frame)
        bpy.context.view_layer.update()
        dg = bpy.context.evaluated_depsgraph_get()
        cam = bpy.data.objects.get("CAM_MAIN")
        if cam is None:
            continue
        inv = cam.evaluated_get(dg).matrix_world.inverted()
        min_abs = None
        max_ny = None
        worst_nx = None
        worst_ny = None
        considered = 0
        for ob in col.objects:
            if not ob.name.startswith("PROC_JUNCO_V2_"):
                continue
            idx = int(ob.name.rsplit("_", 1)[-1])
            placements = SUMMARY.get("junco_placements", [])
            if idx >= len(placements) or not placements[idx].get("foreground"):
                continue  # solo los racimos foreground
            considered += 1
            ev = ob.evaluated_get(dg)
            me = ev.to_mesh()
            mw = ev.matrix_world
            for v in me.vertices:
                loc = inv @ (mw @ v.co)
                z = -loc.z
                if z <= 1e-6:
                    continue
                nx = loc.x / z / tan_h
                ny = loc.y / z / tan_v
                if min_abs is None or abs(nx) < min_abs:
                    min_abs = abs(nx)
                    worst_nx = [round(nx, 3), round(ny, 3), ob.name]
                if max_ny is None or ny > max_ny:
                    max_ny = ny
                    worst_ny = [round(nx, 3), round(ny, 3), ob.name]
            ev.to_mesh_clear()
        if considered == 0:
            out[str(frame)] = {"threshold_abs_nx": nx_limit, "threshold_ny": ny_limit,
                              "pass": True, "skipped": "sin racimos foreground en este perfil"}
            continue
        ok = (min_abs is not None and min_abs >= nx_limit and max_ny is not None
              and max_ny <= ny_limit)
        out[str(frame)] = {
            "min_abs_nx": round(min_abs, 4) if min_abs is not None else None,
            "max_ny": round(max_ny, 4) if max_ny is not None else None,
            "limit_abs_nx": nx_limit,
            "limit_ny": ny_limit,
            "worst_vertex_min_abs_nx": worst_nx,
            "worst_vertex_max_ny": worst_ny,
            "foreground_juncos": considered,
            "pass": bool(ok),
        }
        if ok:
            print(f"[style_v2] juncos foreground frame={frame} OK  "
                  f"min|nx|={min_abs:.3f}  max_ny={max_ny:.3f}")
        else:
            warn(f"juncos foreground fuera de la zona segura en frame {frame}: "
                 f"min|nx|={min_abs} (>= {nx_limit}), max_ny={max_ny} (<= {ny_limit})")
    scene.frame_set(1)
    return out


# --------------------------------------------------------------------------------------
# Salida / previews
# --------------------------------------------------------------------------------------
RENDER_KEYS = ("resolution_x", "resolution_y", "resolution_percentage", "fps", "fps_base",
               "use_file_extension", "filepath", "engine")
# frame_start/frame_end viven en Scene (no en RenderSettings): se guardan/restauran aparte.
SCENE_FRAME_KEYS = ("frame_start", "frame_end")


def snapshot_render(scene) -> dict:
    """Guarda los ajustes de render que el preview toca, para restaurarlos tal cual."""
    snap = {}
    for key in RENDER_KEYS:
        try:
            snap[key] = getattr(scene.render, key)
        except Exception as exc:  # noqa: BLE001
            warn(f"no se pudo leer render.{key}: {exc}")
    for key in SCENE_FRAME_KEYS:
        try:
            snap[f"scene_{key}"] = getattr(scene, key)
        except Exception as exc:  # noqa: BLE001
            warn(f"no se pudo leer scene.{key}: {exc}")
    img = scene.render.image_settings
    for key in ("media_type", "file_format", "color_mode"):
        if hasattr(img, key):
            try:
                snap[f"img_{key}"] = getattr(img, key)
            except Exception as exc:  # noqa: BLE001
                warn(f"no se pudo leer image_settings.{key}: {exc}")
    try:
        snap["view_transform"] = scene.view_settings.view_transform
    except Exception as exc:  # noqa: BLE001
        warn(f"no se pudo leer view_transform: {exc}")
    return snap


def restore_render(scene, snap: dict) -> None:
    """Restaura el snapshot. Solo pisa las claves presentes (nunca inventa valores)."""
    for key in RENDER_KEYS:
        if key in snap:
            try:
                setattr(scene.render, key, snap[key])
            except Exception as exc:  # noqa: BLE001
                warn(f"no se pudo restaurar render.{key}: {exc}")
    for key in SCENE_FRAME_KEYS:
        if f"scene_{key}" in snap:
            try:
                setattr(scene, key, snap[f"scene_{key}"])
            except Exception as exc:  # noqa: BLE001
                warn(f"no se pudo restaurar scene.{key}: {exc}")
    img = scene.render.image_settings
    # `media_type` primero: con media_type=VIDEO el enum de file_format solo contiene FFMPEG.
    if "img_media_type" in snap:
        try:
            img.media_type = snap["img_media_type"]
        except Exception as exc:  # noqa: BLE001
            warn(f"no se pudo restaurar image_settings.media_type: {exc}")
    for key in ("img_file_format", "img_color_mode"):
        if key in snap and hasattr(img, key.replace("img_", "")):
            try:
                setattr(img, key.replace("img_", ""), snap[key])
            except Exception as exc:  # noqa: BLE001
                warn(f"no se pudo restaurar image_settings.{key}: {exc}")
    if "view_transform" in snap:
        try:
            scene.view_settings.view_transform = snap["view_transform"]
        except Exception as exc:  # noqa: BLE001
            warn(f"no se pudo restaurar view_transform: {exc}")


def render_preview(scene, frame: int, png_path: Path) -> float:
    """Preview HITL: media_type=IMAGE ANTES de file_format=PNG (si no, el enum no tiene PNG)."""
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
    scene.render.filepath = str(png_path)
    t0 = time.perf_counter()
    bpy.ops.render.render(write_still=True)
    return time.perf_counter() - t0


# --------------------------------------------------------------------------------------
# Configuracion resuelta (perfil + mood + flags)
# --------------------------------------------------------------------------------------
def resolve_config(args) -> dict:
    """Resuelve que capas se visten y con que ajustes, dejando constancia de cada decision."""
    profile = PROFILES[args.profile]
    mood = MOODS[args.mood]
    reasons: dict[str, str] = {}

    reeds_mode = profile["reeds"]
    if args.no_reeds and reeds_mode is not None:
        reasons["reeds"] = "desactivado por --no-reeds"
        reeds_mode = None
    elif reeds_mode is None:
        reasons["reeds"] = f"desactivado por el perfil {args.profile}"

    birds = profile["birds"]
    if birds is None:
        reasons["birds"] = f"desactivado por el perfil {args.profile}"
    elif args.no_birds:
        birds = None
        reasons["birds"] = "desactivado por --no-birds"
    elif mood["birds"] == "off":
        birds = None
        reasons["birds"] = f"desactivado por el mood {args.mood}"
    elif mood["birds"] == "profile" and args.mood == "cool" and args.profile == "medium":
        birds = None
        reasons["birds"] = "desactivado por el mood cool en medium"

    rings = profile["rings"]
    if rings is None:
        reasons["ripples"] = f"desactivado por el perfil {args.profile}"
    elif args.no_ripples:
        rings = None
        reasons["ripples"] = "desactivado por --no-ripples"

    pollen = profile["pollen"]
    if args.no_pollen:
        pollen = None
        reasons["pollen"] = "desactivado por --no-pollen"

    count, r_min, r_max, e_base, e_step, exclude = pollen if pollen else (0, 0.0, 0.0, 0.0, 0.0,
                                                                         False)
    return {
        "profile": args.profile,
        "mood": args.mood,
        "reeds_mode": reeds_mode,
        "reed_frames": profile["reed_frames"],
        "birds": birds,
        "rings": rings,
        "pollen_count": count,
        "pollen_radius_span": [r_min, r_max],
        "pollen_emission_base": round(e_base * mood["pollen_emission_scale"], 4),
        "pollen_emission_step": round(e_step * mood["pollen_emission_scale"], 4),
        "pollen_color": list(mood["pollen_color"]),
        "pollen_excludes_face": exclude,
        "ring_color": list(mood["ring_color"]),
        "hero_emission_amp": mood["hero_emission_amp"],
        "hero_emission_color": list(mood["hero_emission_color"]),
        "fog": list(mood["fog"]),
        "dof_fstop": round(profile["dof"] * mood["dof_scale"], 3),
        "reed_scale": mood["reed_scale"],
        "disabled": reasons,
    }


def reed_groups_for(mode: str) -> list[list[tuple]]:
    if mode == "wide":
        return list(REED_GROUPS_FOREGROUND) + list(REED_GROUPS_BANKS)
    if mode == "banks":
        return list(REED_GROUPS_BANKS)
    return []


def resolve_preview_targets(scene, frames, preview_out) -> list[tuple[int, Path]]:
    """Empareja --preview-frame/--preview-out. `--preview-out` puede ser carpeta (un PNG por frame).

    Los PNG se resuelven a rutas ABSOLUTAS: un `render.filepath` relativo lo resuelve Blender
    contra su propio contexto y el archivo acaba fuera del proyecto.
    """
    if not frames and preview_out is None:
        return []
    if not frames:
        # sin --preview-frame: un frame representativo de la mitad del shot
        frames = [int((scene.frame_start + scene.frame_end) // 2)]
    out = Path(preview_out).expanduser().resolve() if preview_out else None
    is_folder = out is None or out.is_dir() or not out.suffix
    if is_folder:
        folder = out or (Path.cwd() / "previews")
        folder.mkdir(parents=True, exist_ok=True)
        return [(fr, (folder / f"preview_f{fr}.png").resolve()) for fr in frames]
    if len(frames) > 1:
        raise SystemExit("ERROR: --preview-out es un archivo pero se pidieron varios "
                         "--preview-frame; usa una carpeta.")
    return [(frames[0], out)]


# --------------------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------------------
def main() -> int:
    args = parse_args()
    input_blend = Path(args.input_blend).expanduser().resolve()
    output_blend = Path(args.output_blend).expanduser().resolve()
    if not input_blend.is_file():
        print(f"ERROR: no existe --input-blend: {input_blend}", file=sys.stderr)
        return 2
    if input_blend == output_blend:
        print("ERROR: --input-blend y --output-blend son el mismo archivo; el origen nunca se "
              "modifica (usa una copia de salida distinta).", file=sys.stderr)
        return 2
    output_blend.parent.mkdir(parents=True, exist_ok=True)
    cfg = resolve_config(args)

    print(f"[style_v2] abriendo (solo lectura): {input_blend}")
    bpy.ops.wm.open_mainfile(filepath=str(input_blend))
    scene = bpy.context.scene
    render_snapshot = snapshot_render(scene)
    SUMMARY["config"] = cfg
    SUMMARY["input_blend"] = str(input_blend)

    # --- Verificacion: MAT_WATER_DARK_GREEN y su driver intactos ---
    water = bpy.data.materials.get(WATER_MATERIAL)
    water_ok = water is not None and water.node_tree is not None
    driver_expr = None
    if water_ok:
        ad = getattr(water.node_tree, "animation_data", None)
        if ad:
            for fc in ad.drivers:
                if "Noise Texture" in fc.data_path and fc.data_path.endswith("default_value"):
                    driver_expr = fc.driver.expression
    SUMMARY["water_material_present"] = water_ok
    SUMMARY["water_driver_expression"] = driver_expr
    if driver_expr != "frame * 0.010":
        warn(f"Driver del agua inesperado: {driver_expr!r} (se esperaba 'frame * 0.010')")
    print(f"[style_v2] MAT_WATER_DARK_GREEN={water_ok} driver={driver_expr!r}")

    # --- CAPA A ---
    C, fwd, right, up, tan_h, tan_v = camera_basis(scene, 100)
    hero = hero_center(scene, 100)
    SUMMARY["camera_basis"] = {
        "C": [round(v, 4) for v in C],
        "forward": [round(v, 4) for v in fwd],
        "right": [round(v, 4) for v in right],
        "up": [round(v, 4) for v in up],
        "tan_h": round(tan_h, 5),
        "tan_v": round(tan_v, 5),
    }
    SUMMARY["hero"] = hero
    print(f"[style_v2] C={tuple(round(v, 3) for v in C)} hero_center={hero.get('bbox_center')}")

    # --- Cajas proyectadas cabeza/hocico (frames 50 y 100) solo si el polen excluye el rostro ---
    head_rects = {}
    if cfg["pollen_count"] and cfg["pollen_excludes_face"]:
        for fr in (50, 100):
            rect = hero_head_rect(scene, fr, tan_h, tan_v)
            if rect is None:
                warn(f"head_rect frame={fr} no disponible")
            head_rects[fr] = rect
    else:
        print("[style_v2] exclusion facial: no aplica (sin polen o perfil macro)")
    SUMMARY["head_rects_ndc"] = {str(k): ([round(c, 3) for c in v] if v else None)
                                 for k, v in head_rects.items()}
    scene.frame_set(100)

    col = ensure_collection(PROC_COLLECTION)

    # --- CAPA B ---
    touched = unify_hero_shader(cfg["hero_emission_amp"], tuple(cfg["hero_emission_color"]),
                                tuple(cfg["fog"]))
    props = soften_props(tuple(cfg["fog"]))
    prev_fstop = set_dof(cfg["dof_fstop"])
    SUMMARY["unified_materials"] = touched
    SUMMARY["softened_props"] = props
    SUMMARY["dof_fstop_prev"] = prev_fstop
    SUMMARY["dof_fstop_new"] = cfg["dof_fstop"]

    # --- CAPA C ---
    stalks = build_juncos(col, C, fwd, right, up, tan_h, tan_v,
                          groups=reed_groups_for(cfg["reeds_mode"]),
                          reed_scale=cfg["reed_scale"])
    # --- CAPA D ---
    frames_span = int(scene.frame_end - scene.frame_start + 1)
    birds = (build_birds(col, C, fwd, right, up, tan_h, tan_v,
                         count=cfg["birds"], frames=frames_span)
             if cfg["birds"] else [])
    rings = (build_water_rings(col, C, fwd, right, up, tan_h, tan_v,
                               spots=cfg["rings"][0], ring_color=tuple(cfg["ring_color"]),
                               opacity_peak=cfg["rings"][1], emission_peak=cfg["rings"][2])
             if cfg["rings"] else [])
    # --- CAPA E ---
    motes = (build_pollen(col, C, fwd, right, up, tan_h, tan_v,
                          count=cfg["pollen_count"], radius_span=cfg["pollen_radius_span"],
                          emission_base=cfg["pollen_emission_base"],
                          emission_step=cfg["pollen_emission_step"],
                          color=tuple(cfg["pollen_color"]), head_rects=head_rects,
                          exclude_face=cfg["pollen_excludes_face"])
             if cfg["pollen_count"] else [])

    # --- Conteo de triangulos ---
    tris = sum(tri_count(o) for o in col.objects)
    SUMMARY["objects"] = {
        "juncos": len(stalks), "aves": len(birds), "anillos": len(rings),
        "motas": len(motes), "total": len(col.objects),
    }
    SUMMARY["triangles_added"] = tris
    SUMMARY["triangles_under_budget"] = tris < 25000
    print(f"[style_v2] objetos={SUMMARY['objects']} tris={tris} (<25000: {tris < 25000})")

    # --- Integridad: shader del heroe ---
    SUMMARY["spino_shader_touched"] = touched == ["Spino"]
    spino = bpy.data.materials.get("Spino")
    SUMMARY["spino_pictorial_emission_amp"] = None
    if spino and spino.node_tree:
        amp = spino.node_tree.nodes.get("PictorialEmissionAmp")
        if amp is not None:
            SUMMARY["spino_pictorial_emission_amp"] = round(float(amp.inputs[1].default_value), 4)

    # --- Verificacion de drivers activos ---
    SUMMARY["driver_verification"] = verify_drivers(scene, col)
    print("[style_v2] drivers=" + json.dumps(SUMMARY["driver_verification"]))

    # --- Compuerta NDC de juncos foreground (si el perfil los tiene) ---
    SUMMARY["junco_foreground_ndc"] = verify_foreground_juncos(
        scene, col, frames=tuple(cfg["reed_frames"]))
    print("[style_v2] junco_foreground_ndc=" + json.dumps(SUMMARY["junco_foreground_ndc"]))

    # --- Verificacion de encuadre (NDC) ---
    SUMMARY["framing_ndc"] = verify_framing(scene, col, tan_h, tan_v)
    print("[style_v2] framing=" + json.dumps(SUMMARY["framing_ndc"]))

    # --- Previews PNG (compuerta HITL) ---
    notes: list[dict] = []
    for frame, png in resolve_preview_targets(scene, args.preview_frame, args.preview_out):
        if frame < scene.frame_start or frame > scene.frame_end:
            warn(f"preview frame {frame} fuera del rango del shot "
                 f"({scene.frame_start}..{scene.frame_end}); se omite")
            continue
        secs = render_preview(scene, frame, png)
        notes.append({"frame": frame, "png": str(png), "seconds": round(secs, 3)})
        print(f"[style_v2] preview f{frame} {png} ({secs:.2f}s)")
    SUMMARY["previews"] = notes

    # --- Restaurar la salida de video tal cual estaba y guardar la COPIA ---
    restore_render(scene, render_snapshot)
    scene.frame_set(1)
    bpy.ops.wm.save_as_mainfile(filepath=str(output_blend))
    SUMMARY["output_blend"] = str(output_blend)
    SUMMARY["output_blend_bytes"] = output_blend.stat().st_size if output_blend.is_file() else None
    SUMMARY["warnings"] = WARNINGS

    if args.summary_out:
        summary_path = Path(args.summary_out).expanduser().resolve()
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(json.dumps(SUMMARY, indent=2), encoding="utf-8")
        SUMMARY["summary_path"] = str(summary_path)

    print("[style_v2] RESUMEN=" + json.dumps(SUMMARY))
    print(f"[style_v2] OK -> {output_blend}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
