#!/usr/bin/env python3
"""verify_shots_v2.py - auditoria pre-render de los .blend vestidos con el estilo V2.2.

Abre cada .blend de un spec JSON y comprueba, sobre el archivo ya guardado en disco:
  * `frame_start == 1` y `frame_end` exacto segun el timing_manifest.json.
  * Driver del agua ACTIVO (valor del socket W del Noise Texture de MAT_WATER_DARK_GREEN
    distinto en frame 1 y frame 60) y su expresion.
  * Presupuesto de triangulos anadidos por el estilo: suma de triangulos de la coleccion
    `05_PROC_LIFE_V2` < 25,000.
  * (Opcional) Compuerta NDC de juncos foreground: ningun vertice de los racimos foreground
    puede invadir la zona central/rostro (|nx| < 0.72 y ny > -0.15) en los frames de compuerta.
  * Extra de auditoria: exposure y aperture_fstop de la camara.

Uso (Blender headless):
    blender -b --factory-startup -P scripts/verify_shots_v2.py -- <spec.json> <out.json>

spec.json = {"scene_01": {"blend": "...", "frames": 150, "foreground_juncos": 8}, ...}
"""
from __future__ import annotations

import json
import math
import sys

import bpy

PROC_COLLECTION = "05_PROC_LIFE_V2"
WATER_MATERIAL = "MAT_WATER_DARK_GREEN"
CAM = "CAM_MAIN"
# Compuerta NDC de juncos foreground (misma que scripts/apply_style_v2.py).
NDC_NX = 0.72
NDC_NY = -0.15
GATE_FRAMES = (100, 200)


def parse_paths():
    tail = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    if len(tail) < 2:
        raise SystemExit("Uso: blender -b -P scripts/verify_shots_v2.py -- <spec.json> <out.json>")
    return tail[0], tail[1]


def tri_count(ob) -> int:
    if ob.type != "MESH":
        return 0
    return sum(max(0, len(p.vertices) - 2) for p in ob.data.polygons)


def camera_basis(scene, frame=100):
    """(C, forward, right, up, tan_h, tan_v) en `frame` (misma matematica que apply_style_v2)."""
    scene.frame_set(frame)
    bpy.context.view_layer.update()
    cam = bpy.data.objects[CAM]
    mw = cam.matrix_world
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


def check_water(scene) -> dict:
    mat = bpy.data.materials.get(WATER_MATERIAL)
    res = {"material_present": mat is not None, "driver_expr": None,
           "w_frame_1": None, "w_frame_60": None, "driver_active": False}
    if mat is None or not mat.node_tree:
        return res
    nt = mat.node_tree
    ad = getattr(nt, "animation_data", None)
    if ad:
        for fc in ad.drivers:
            if "Noise Texture" in fc.data_path and fc.data_path.endswith("default_value"):
                res["driver_expr"] = fc.driver.expression
    node = next((n for n in nt.nodes if n.type == "TEX_NOISE"), None)
    if node is None or "W" not in node.inputs:
        return res
    vals = {}
    for f in (1, 60):
        scene.frame_set(f)
        bpy.context.view_layer.update()
        try:
            vals[f] = round(float(node.inputs["W"].default_value), 6)
        except Exception:  # noqa: BLE001
            vals[f] = None
    res["w_frame_1"] = vals[1]
    res["w_frame_60"] = vals[60]
    res["driver_active"] = (isinstance(vals[1], float) and isinstance(vals[60], float)
                            and vals[1] != vals[60])
    scene.frame_set(1)
    return res


def check_foreground_juncos(scene, count: int) -> dict:
    """Ningun vertice de los racimos foreground invade la zona central/rostro en NDC."""
    out = {"foreground_objects": count, "frames": {}}
    if count <= 0:
        out["skipped"] = "sin racimos foreground"
        out["pass"] = True
        return out
    names = [f"PROC_JUNCO_V2_{i:02d}" for i in range(count)]
    names = [n for n in names if n in bpy.data.objects]
    ok_all = True
    for frame in GATE_FRAMES:
        C, fwd, right, up, tan_h, tan_v = camera_basis(scene, frame)
        inv = bpy.data.objects[CAM].matrix_world.inverted()
        min_abs_nx = None
        max_ny = None
        worst = None
        for name in names:
            ob = bpy.data.objects[name]
            mw = ob.matrix_world
            for v in ob.data.vertices:
                loc = inv @ (mw @ v.co)
                z = -loc.z
                if z <= 1e-6:
                    continue
                nx = loc.x / z / tan_h
                ny = loc.y / z / tan_v
                if min_abs_nx is None or abs(nx) < min_abs_nx:
                    min_abs_nx = abs(nx)
                if max_ny is None or ny > max_ny:
                    max_ny = ny
                if abs(nx) < NDC_NX and ny > NDC_NY:
                    ok_all = False
                    if worst is None:
                        worst = {"object": name, "nx": round(nx, 4), "ny": round(ny, 4)}
        frame_ok = (min_abs_nx is not None and min_abs_nx >= NDC_NX
                    and max_ny is not None and max_ny <= NDC_NY)
        out["frames"][str(frame)] = {
            "min_abs_nx": round(min_abs_nx, 4) if min_abs_nx is not None else None,
            "max_ny": round(max_ny, 4) if max_ny is not None else None,
            "limit_abs_nx": NDC_NX, "limit_ny": NDC_NY,
            "no_vertex_in_central_zone": frame_ok,
            "first_intruding_vertex": worst,
        }
        ok_all = ok_all and frame_ok
    scene.frame_set(1)
    out["pass"] = bool(ok_all)
    return out


def audit(entry: dict) -> dict:
    blend = entry["blend"]
    expected_end = int(entry["frames"])
    bpy.ops.wm.open_mainfile(filepath=blend)
    scene = bpy.context.scene
    res = {"blend": blend, "expected_frames": expected_end,
           "frame_start": int(scene.frame_start), "frame_end": int(scene.frame_end)}
    res["frames_ok"] = (int(scene.frame_start) == 1 and int(scene.frame_end) == expected_end)

    col = bpy.data.collections.get(PROC_COLLECTION)
    tris = sum(tri_count(o) for o in col.objects) if col is not None else None
    res["triangles_added"] = tris
    res["triangles_under_budget"] = (tris is not None and tris < 25000)

    res["water"] = check_water(scene)

    fg = int(entry.get("foreground_juncos", 0) or 0)
    res["foreground_juncos"] = check_foreground_juncos(scene, fg)

    cam = bpy.data.objects.get(CAM)
    res["exposure"] = float(scene.view_settings.exposure)
    res["aperture_fstop"] = (float(cam.data.dof.aperture_fstop) if cam is not None else None)
    res["dof_use_dof"] = (bool(cam.data.dof.use_dof) if cam is not None else None)
    res["resolution"] = [scene.render.resolution_x, scene.render.resolution_y]
    res["fps"] = scene.render.fps
    res["objects_in_proc"] = len(col.objects) if col is not None else None
    res["all_pass"] = bool(res["frames_ok"] and res["triangles_under_budget"]
                           and res["water"]["driver_active"] and res["foreground_juncos"]["pass"])
    return res


def main() -> int:
    spec_path, out_path = parse_paths()
    spec = json.loads(open(spec_path, encoding="utf-8").read())
    report = {}
    for key in sorted(spec):
        print(f"[verify] === {key} : {spec[key]['blend']}")
        report[key] = audit(spec[key])
        print(f"[verify] {key} -> " + json.dumps(report[key]))
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
    bad = [k for k, v in report.items() if not v["all_pass"]]
    print(f"[verify] escenas OK: {len(report) - len(bad)}/{len(report)}  fallan={bad}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
