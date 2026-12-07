"""USD files for the preview, read by Blender's importer exactly as a render reads them.

Browsers can't read USD's binary crate format, so the preview server imports the
files here and hands the page plain arrays: each mesh's triangles, where it is on
every frame, and its vertices on every frame when the mesh itself deforms.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import bpy
import numpy as np

from .assets import import_file, is_animated
from .blender import reset, world_corners

NO_MATERIAL = (0.8, 0.8, 0.8)  # what Cycles shows for a mesh without a material


@dataclass
class Part:
    """One mesh of a USD file, in the file's own units after Blender's axis conversion."""
    name: str
    color: tuple[float, float, float]  # linear RGB of its material, for --color original
    triangles: np.ndarray  # (T, 3) uint32
    positions: np.ndarray  # (F, V, 3) float32: every frame when it deforms, else one
    matrices: np.ndarray  # (F, 4, 4) float32 object-to-file transforms per frame, row-major
    texture: str | None = None  # image file of its material's base colour, for --color original
    texcoords: np.ndarray | None = None  # (V, 2) float32 where each vertex is in `texture`


@dataclass
class UsdFile:
    parts: list[Part]
    corners: np.ndarray  # (K, 3) parts' bounding box corners after the first frame, as
                         # scene.build_scene adds them, so the preview frames the same way;
                         # none with fit "first"


def load_usd(paths: list[str], every: int, fit: str = "all") -> tuple[list[int], list[UsdFile]]:
    """The frames a video would play (empty when nothing moves) and each file's meshes.

    The files share one Blender scene, as in a render, so the last one imported
    sets the frame range."""
    reset()
    imported = [import_file(path) for path in paths]
    animated = [any(is_animated(obj) for obj in objects) for objects in imported]
    meshes = [[obj for obj in objects if obj.type == 'MESH'] for objects in imported]
    timeline = bpy.context.scene
    frames = (list(range(timeline.frame_start, timeline.frame_end + 1, every))
              if any(animated) else [])

    depsgraph = bpy.context.evaluated_depsgraph_get()
    triangles, matrices, positions, textures = {}, {}, {}, {}
    corners = [[] for _ in paths]
    for i, frame in enumerate(frames or [timeline.frame_current]):
        timeline.frame_set(frame)
        for objects, moving, file_corners in zip(meshes, animated, corners):
            for obj in objects:
                matrices.setdefault(obj, []).append(np.array(obj.matrix_world, dtype=np.float32))
                if i == 0:
                    triangles[obj], first = evaluated_mesh(obj, depsgraph)
                    positions[obj] = [first]
                    if texture := texture_file(obj):
                        textures[obj] = texture, *split_at_seams(triangles[obj], corner_uv(obj, depsgraph))
                elif moving and obj.modifiers:  # a mesh cache or a skeleton deforms it
                    positions[obj].append(evaluated_mesh(obj, depsgraph)[1])
                if i > 0 and moving and fit == "all":
                    file_corners.append(world_corners(obj))

    files = [UsdFile([part(obj, triangles[obj], steady(obj.name, positions[obj]),
                           np.stack(matrices[obj]), textures.get(obj))
                      for obj in objects],
                     np.concatenate(file_corners or [np.empty((0, 3))]))
             for objects, file_corners in zip(meshes, corners)]
    if frames:
        timeline.frame_set(frames[0])
    return frames, files


def part(obj: bpy.types.Object, triangles: np.ndarray, positions: np.ndarray,
         matrices: np.ndarray, texture: tuple | None) -> Part:
    """The object's Part; `texture` is None or its image file with split_at_seams' result."""
    if texture is None:
        return Part(obj.name, material_color(obj), triangles, positions, matrices)
    path, triangles, original, texcoords = texture
    return Part(obj.name, material_color(obj), triangles, positions[:, original], matrices,
                path, texcoords)


def texture_file(obj: bpy.types.Object) -> str | None:
    """The image file on disk that colours the base of the object's material, if any."""
    material = obj.active_material
    if not obj.data.uv_layers or material is None or material.node_tree is None:
        return None
    for node in material.node_tree.nodes:
        if node.type == 'BSDF_PRINCIPLED' and node.inputs["Base Color"].links:
            source = node.inputs["Base Color"].links[0].from_node
            if source.type == 'TEX_IMAGE' and source.image and source.image.source == 'FILE':
                path = Path(source.image.filepath_from_user())
                return str(path) if path.is_file() else None
    return None


def corner_uv(obj: bpy.types.Object, depsgraph) -> np.ndarray:
    """(T, 3, 2) texture coordinates of each triangle's corners, after modifiers."""
    evaluated = obj.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh()
    try:
        mesh.calc_loop_triangles()
        loops = np.empty(len(mesh.loop_triangles) * 3, dtype=np.int32)
        mesh.loop_triangles.foreach_get("loops", loops)
        uv = np.empty(len(mesh.loops) * 2, dtype=np.float32)
        mesh.uv_layers.active.data.foreach_get("uv", uv)
    finally:
        evaluated.to_mesh_clear()
    return uv.reshape(-1, 2)[loops].reshape(-1, 3, 2)


def split_at_seams(triangles: np.ndarray, uv: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Triangles over vertices of one texture coordinate each, copying a vertex whose corners
    differ in `uv`; the original vertex of each, and its texture coordinates."""
    corners = np.c_[triangles.reshape(-1), uv.reshape(-1, 2)].astype(np.float64)
    unique, inverse = np.unique(corners, axis=0, return_inverse=True)
    return (inverse.reshape(-1, 3).astype(np.uint32), unique[:, 0].astype(np.int64),
            unique[:, 1:].astype(np.float32))


def evaluated_mesh(obj: bpy.types.Object, depsgraph) -> tuple[np.ndarray, np.ndarray]:
    """(T, 3) triangle vertex indices and (V, 3) vertices, after modifiers."""
    evaluated = obj.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh()
    try:
        co = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
        mesh.vertices.foreach_get("co", co)
        mesh.calc_loop_triangles()
        indices = np.empty(len(mesh.loop_triangles) * 3, dtype=np.uint32)
        mesh.loop_triangles.foreach_get("vertices", indices)
    finally:
        evaluated.to_mesh_clear()
    return indices.reshape(-1, 3), co.reshape(-1, 3)


def steady(name: str, positions: list[np.ndarray]) -> np.ndarray:
    """Every frame's vertices, or just the first when they never move or the vertex
    count changes, which the preview can't follow."""
    if any(len(p) != len(positions[0]) for p in positions):
        print(f"[!] {name}: its vertex count changes over time; the preview shows it unmoving")
        return positions[0][None]
    stacked = np.stack(positions)
    return stacked[:1] if (stacked == stacked[0]).all() else stacked


def material_color(obj: bpy.types.Object) -> tuple[float, float, float]:
    """The importer stores USD's display colour as the material's viewport colour."""
    material = obj.active_material
    return tuple(material.diffuse_color[:3]) if material else NO_MATERIAL
