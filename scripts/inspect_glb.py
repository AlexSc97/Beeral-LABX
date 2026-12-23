#!/usr/bin/env python3
"""Inspector determinista de .glb para Blender headless.

Uso:
    blender -b --factory-startup -P scripts/inspect_glb.py -- <ruta.glb>

Imprime un JSON por stdout y lo guarda en `<ruta.glb>.meta.json` (UTF-8).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import bpy


def _reset_scene() -> None:
    bpy.ops.wm.read_factory_settings(use_empty=True)


def _glb_arg() -> Path:
    args = sys.argv
    if "--" in args:
        tail = args[args.index("--") + 1:]
        if tail:
            return Path(tail[0]).expanduser().resolve()
    raise SystemExit("Falta la ruta del .glb: blender -b --factory-startup -P scripts/inspect_glb.py -- <ruta.glb>")


def _import_glb(path: Path) -> None:
    bpy.ops.import_scene.gltf(filepath=str(path))


def _world_bounds(mesh_objs):
    import mathutils
    mins = [float("inf")] * 3
    maxs = [float("-inf")] * 3
    for obj in mesh_objs:
        mw = obj.matrix_world
        for corner in obj.bound_box:
            v = mw @ mathutils.Vector(corner)
            for i in range(3):
                if v[i] < mins[i]:
                    mins[i] = v[i]
                if v[i] > maxs[i]:
                    maxs[i] = v[i]
    if mins[0] == float("inf"):
        return None, None
    return mins, maxs


def inspect(path: Path) -> dict:
    _reset_scene()
    _import_glb(path)

    mesh_objs = [o for o in bpy.data.objects if o.type == "MESH"]
    total_vertices = 0
    total_triangles = 0
    for obj in mesh_objs:
        mesh = obj.data
        total_vertices += len(mesh.vertices)
        mesh.calc_loop_triangles()
        total_triangles += len(mesh.loop_triangles)

    mins, maxs = _world_bounds(mesh_objs)
    if mins is not None:
        dims = {
            "x": round(float(maxs[0] - mins[0]), 6),
            "y": round(float(maxs[1] - mins[1]), 6),
            "z": round(float(maxs[2] - mins[2]), 6),
        }
        bounds_z = {"min": round(float(mins[2]), 6), "max": round(float(maxs[2]), 6)}
    else:
        dims = {"x": 0.0, "y": 0.0, "z": 0.0}
        bounds_z = {"min": 0.0, "max": 0.0}

    armatures = []
    for obj in bpy.data.objects:
        if obj.type == "ARMATURE":
            bones = [b.name for b in obj.data.bones]
            armatures.append({
                "name": obj.name,
                "bone_count": len(bones),
                "bones_sample": bones[:40],
            })
    has_rig = len(armatures) > 0

    actions = []
    for act in bpy.data.actions:
        fr = act.frame_range
        actions.append({
            "name": act.name,
            "frame_start": round(float(fr[0]), 4),
            "frame_end": round(float(fr[1]), 4),
        })

    materials = []
    for mat in bpy.data.materials:
        has_img = False
        if getattr(mat, "node_tree", None) is not None:
            for node in mat.node_tree.nodes:
                if node.type == "TEX_IMAGE" and getattr(node, "image", None) is not None:
                    has_img = True
                    break
        materials.append({"name": mat.name, "has_image_textures": bool(has_img)})

    scale_to_4m = round(4.0 / dims["z"], 6) if dims["z"] > 0.01 else None

    return {
        "file": str(path).replace("\\", "/"),
        "file_size_mb": round(path.stat().st_size / (1024.0 * 1024.0), 4),
        "mesh_count": len(mesh_objs),
        "total_vertices": total_vertices,
        "total_triangles": total_triangles,
        "dimensions_m": dims,
        "bounds_z_m": bounds_z,
        "has_rig": has_rig,
        "armatures": armatures,
        "embedded_actions": actions,
        "materials": materials,
        "recommended_scale_to_4m_height": scale_to_4m,
    }


def main() -> None:
    path = _glb_arg()
    if not path.is_file():
        raise SystemExit(f"No existe el archivo: {path}")
    data = inspect(path)
    out = Path(str(path) + ".meta.json")
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    out.write_text(payload, encoding="utf-8")
    print(payload)


if __name__ == "__main__":
    main()
