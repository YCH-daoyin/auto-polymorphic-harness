# coding: utf-8
"""生成一个程序化的墨小鱼风格 3D 胸像 VRM 1.0（GLB）。

用途：给可回退 3D 侧栏插件提供开箱试用的占位 VRM 模型（带 aa/ih/ou/ee/oh/blink 口型）。
注意：这是 stylized 低模占位，不是写实/精细美术模型；正式形象可替换为外部 VRM 文件。
"""
from __future__ import annotations

import json
import math
import struct
from pathlib import Path

import numpy as np

OUT = Path(__file__).resolve().parents[1] / "examples/mo-xiaoyu/assets/mozi-xiaoyu.vrm"


def ellipsoid(center, radii, color, lat=14, lon=20):
    cx, cy, cz = center
    rx, ry, rz = radii
    verts = []
    for i in range(lat + 1):
        theta = math.pi * i / lat
        for j in range(lon):
            phi = 2 * math.pi * j / lon
            x = cx + rx * math.sin(theta) * math.cos(phi)
            y = cy + ry * math.cos(theta)
            z = cz + rz * math.sin(theta) * math.sin(phi)
            verts.append((x, y, z))
    faces = []
    for i in range(lat):
        for j in range(lon):
            a = i * lon + j
            b = i * lon + (j + 1) % lon
            c = (i + 1) * lon + j
            d = (i + 1) * lon + (j + 1) % lon
            faces.append((a, c, b))
            faces.append((b, c, d))
    v = np.array(verts, dtype=np.float32)
    cols = np.tile(np.array([*color, 1.0], dtype=np.float32), (len(v), 1))
    return v, np.array(faces, dtype=np.uint32), cols


def build():
    verts_parts, faces_parts, color_parts = [], [], []
    offset = 0
    marks = {}

    def add(name, center, radii, color, lat=14, lon=20):
        nonlocal offset
        v, f, c = ellipsoid(center, radii, color, lat, lon)
        marks[name] = (offset, offset + len(v))
        verts_parts.append(v); faces_parts.append(f + offset); color_parts.append(c)
        offset += len(v)

    skin = (1.0, 0.86, 0.78)
    pink = (0.96, 0.62, 0.76)
    pink_dark = (0.88, 0.46, 0.64)
    white = (1.0, 0.98, 0.96)
    violet = (0.32, 0.22, 0.42)
    rose = (0.86, 0.34, 0.46)
    gold = (0.95, 0.78, 0.48)

    # 身体/胸像
    add("dress", (0, 0.86, 0), (0.46, 0.32, 0.26), pink)
    add("inner", (0, 0.98, 0.08), (0.22, 0.16, 0.18), white)
    add("collar", (0, 1.16, 0.02), (0.26, 0.07, 0.20), white)
    add("neck", (0, 1.25, 0), (0.13, 0.14, 0.13), skin)
    # 头
    add("head", (0, 1.62, 0), (0.42, 0.46, 0.38), skin, 18, 24)
    # 头发：后发帽 + 刘海 + 双发髻 + 侧发
    add("hair_back", (0, 1.72, -0.14), (0.47, 0.50, 0.36), pink_dark, 16, 22)
    add("fringe_l", (-0.20, 1.98, 0.18), (0.18, 0.12, 0.13), pink)
    add("fringe_m", (0.02, 2.03, 0.20), (0.17, 0.11, 0.12), pink)
    add("fringe_r", (0.23, 1.96, 0.17), (0.17, 0.12, 0.12), pink)
    add("bun_l", (-0.47, 1.95, -0.02), (0.16, 0.16, 0.16), pink)
    add("bun_r", (0.47, 1.95, -0.02), (0.16, 0.16, 0.16), pink)
    add("lock_l", (-0.39, 1.55, 0.08), (0.09, 0.28, 0.10), pink)
    add("lock_r", (0.39, 1.55, 0.08), (0.09, 0.28, 0.10), pink)
    # 发饰
    add("bow_l", (-0.30, 2.16, 0.06), (0.10, 0.06, 0.05), gold)
    add("bow_r", (0.30, 2.16, 0.06), (0.10, 0.06, 0.05), gold)
    # 眼睛（白/瞳/高光）
    for side, x in (("l", -0.16), ("r", 0.16)):
        add(f"eye_white_{side}", (x, 1.64, 0.335), (0.095, 0.115, 0.035), white, 10, 14)
        add(f"eye_iris_{side}", (x, 1.64, 0.365), (0.060, 0.080, 0.028), violet, 10, 14)
        add(f"eye_hi_{side}", (x - 0.02, 1.68, 0.388), (0.022, 0.028, 0.012), (1, 1, 1), 8, 10)
        add(f"brow_{side}", (x, 1.80, 0.325), (0.10, 0.018, 0.02), pink_dark, 8, 10)
    # 腮红
    add("blush_l", (-0.26, 1.49, 0.30), (0.075, 0.035, 0.02), (1.0, 0.62, 0.66), 8, 10)
    add("blush_r", (0.26, 1.49, 0.30), (0.075, 0.035, 0.02), (1.0, 0.62, 0.66), 8, 10)
    # 嘴
    add("mouth", (0, 1.42, 0.352), (0.085, 0.032, 0.028), rose, 10, 14)

    verts = np.concatenate(verts_parts, axis=0)
    faces = np.concatenate(faces_parts, axis=0)
    colors = np.concatenate(color_parts, axis=0)
    n = len(verts)

    # 平滑法线
    normals = np.zeros_like(verts)
    tri = verts[faces]
    fn = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    for k in range(3):
        np.add.at(normals, faces[:, k], fn)
    ln = np.linalg.norm(normals, axis=1, keepdims=True)
    normals = (normals / np.maximum(ln, 1e-8)).astype(np.float32)

    def morph(deltas):
        d = np.zeros((n, 3), dtype=np.float32)
        for (i0, i1), fn_delta in deltas.items():
            pts = verts[i0:i1]
            d[i0:i1] = fn_delta(pts)
        return d

    mi0, mi1 = marks["mouth"]
    mouth_c = verts[mi0:mi1].mean(axis=0)
    eye_ranges = [marks[k] for k in marks if k.startswith("eye_")]
    eye_cy = 1.64

    def mouth_fn(sx, sy, sz):
        def f(pts):
            out = np.zeros_like(pts)
            out[:, 0] = (pts[:, 0] - mouth_c[0]) * (sx - 1.0)
            out[:, 1] = (pts[:, 1] - mouth_c[1]) * (sy - 1.0)
            out[:, 2] = (pts[:, 2] - mouth_c[2]) * (sz - 1.0) + max(0.0, sz - 1.0) * 0.05
            return out
        return f

    def blink_fn(pts):
        out = np.zeros_like(pts)
        out[:, 1] = -(pts[:, 1] - eye_cy) * 0.94
        return out

    morphs = [
        morph({(mi0, mi1): mouth_fn(1.12, 2.35, 1.5)}),  # aa
        morph({(mi0, mi1): mouth_fn(1.85, 1.10, 1.0)}),  # ih
        morph({(mi0, mi1): mouth_fn(0.62, 1.35, 1.9)}),  # ou
        morph({(mi0, mi1): mouth_fn(1.5, 1.35, 1.1)}),   # ee
        morph({(mi0, mi1): mouth_fn(0.95, 1.9, 1.7)}),   # oh
    ]
    blink_d = np.zeros((n, 3), dtype=np.float32)
    for i0, i1 in eye_ranges:
        blink_d[i0:i1] = blink_fn(verts[i0:i1])
    morphs.append(blink_d)

    # 组装 GLB
    bin_parts = bytearray()
    buffer_views = []
    accessors = []

    def add_view(data: bytes, target=None):
        while len(bin_parts) % 4:
            bin_parts.append(0)
        off = len(bin_parts)
        bin_parts.extend(data)
        bv = {"buffer": 0, "byteOffset": off, "byteLength": len(data)}
        if target is not None:
            bv["target"] = target
        buffer_views.append(bv)
        return len(buffer_views) - 1

    def add_acc(array, comp_type, type_str, count, minmax=False, target=None):
        data = array.tobytes()
        bv = add_view(data, target)
        acc = {"bufferView": bv, "componentType": comp_type, "count": int(count), "type": type_str}
        if minmax:
            if array.ndim == 1:
                acc["min"] = [float(array.min())]; acc["max"] = [float(array.max())]
            else:
                acc["min"] = [float(x) for x in array.min(axis=0)]
                acc["max"] = [float(x) for x in array.max(axis=0)]
        accessors.append(acc)
        return len(accessors) - 1

    pos_acc = add_acc(verts, 5126, "VEC3", n, True, 34962)
    nrm_acc = add_acc(normals, 5126, "VEC3", n, True, 34962)
    col_acc = add_acc(colors, 5126, "VEC4", n, False, 34962)
    idx_acc = add_acc(faces.reshape(-1), 5125, "SCALAR", faces.size, True, 34963)
    targets = []
    for m in morphs:
        acc = add_acc(m, 5126, "VEC3", n, True, 34962)
        targets.append({"POSITION": acc})

    gltf = {
        "asset": {"version": "2.0", "generator": "mozi-stylized-vrm-generator"},
        "extensionsUsed": ["VRMC_vrm"],
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [
            {"name": "Hips", "children": [1, 5, 8]},
            {"name": "Spine", "children": [2]},
            {"name": "Chest", "children": [3, 11, 14]},
            {"name": "Neck", "children": [4]},
            {"name": "Head", "mesh": 0, "translation": [0, 0, 0]},
            {"name": "LeftUpperLeg", "children": [6]},
            {"name": "LeftLowerLeg", "children": [7]},
            {"name": "LeftFoot"},
            {"name": "RightUpperLeg", "children": [9]},
            {"name": "RightLowerLeg", "children": [10]},
            {"name": "RightFoot"},
            {"name": "LeftUpperArm", "children": [12]},
            {"name": "LeftLowerArm", "children": [13]},
            {"name": "LeftHand"},
            {"name": "RightUpperArm", "children": [15]},
            {"name": "RightLowerArm", "children": [16]},
            {"name": "RightHand"},
        ],
        "meshes": [{
            "name": "MoziBust",
            "primitives": [{
                "attributes": {"POSITION": pos_acc, "NORMAL": nrm_acc, "COLOR_0": col_acc},
                "indices": idx_acc,
                "material": 0,
                "targets": targets,
            }],
            "weights": [0, 0, 0, 0, 0, 0],
        }],
        "materials": [{
            "name": "MoziVertexColor",
            "pbrMetallicRoughness": {"baseColorFactor": [1, 1, 1, 1], "metallicFactor": 0.0, "roughnessFactor": 0.75},
            "doubleSided": True,
        }],
        "buffers": [{"byteLength": 0}],
        "bufferViews": buffer_views,
        "accessors": accessors,
        "extensions": {
            "VRMC_vrm": {
                "specVersion": "1.0",
                "meta": {
                    "name": "Mozi Xiaoyu (stylized placeholder)",
                    "version": "0.1.0",
                    "authors": ["YCH-daoyin"],
                    "copyrightInformation": "Original procedural placeholder for personal avatar experiment",
                    "licenseUrl": "https://vrm.dev/licenses/1.0/",
                    "avatarPermission": "everyone",
                    "allowExcessivelyViolentUsage": False,
                    "allowExcessivelySexualUsage": False,
                    "commercialUsage": "personalNonProfit",
                    "allowPoliticalOrReligiousUsage": False,
                    "allowAntisocialOrHateUsage": False,
                    "creditNotation": "required",
                    "allowRedistribution": True,
                    "modification": "allowModificationRedistribution",
                },
                "humanoid": {
                    "humanBones": {
                        "hips": {"node": 0},
                        "spine": {"node": 1},
                        "chest": {"node": 2},
                        "neck": {"node": 3},
                        "head": {"node": 4},
                        "leftUpperLeg": {"node": 5},
                        "leftLowerLeg": {"node": 6},
                        "leftFoot": {"node": 7},
                        "rightUpperLeg": {"node": 8},
                        "rightLowerLeg": {"node": 9},
                        "rightFoot": {"node": 10},
                        "leftUpperArm": {"node": 11},
                        "leftLowerArm": {"node": 12},
                        "leftHand": {"node": 13},
                        "rightUpperArm": {"node": 14},
                        "rightLowerArm": {"node": 15},
                        "rightHand": {"node": 16},
                    }
                },
                "expressions": {
                    "preset": {
                        "aa": {"morphTargetBinds": [{"node": 4, "index": 0, "weight": 1.0}]},
                        "ih": {"morphTargetBinds": [{"node": 4, "index": 1, "weight": 1.0}]},
                        "ou": {"morphTargetBinds": [{"node": 4, "index": 2, "weight": 1.0}]},
                        "ee": {"morphTargetBinds": [{"node": 4, "index": 3, "weight": 1.0}]},
                        "oh": {"morphTargetBinds": [{"node": 4, "index": 4, "weight": 1.0}]},
                        "blink": {"morphTargetBinds": [{"node": 4, "index": 5, "weight": 1.0}]},
                    }
                },
            }
        },
    }
    while len(bin_parts) % 4:
        bin_parts.append(0)
    gltf["buffers"][0]["byteLength"] = len(bin_parts)
    js = json.dumps(gltf, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    while len(js) % 4:
        js += b" "
    total = 12 + 8 + len(js) + 8 + len(bin_parts)
    out = bytearray()
    out += struct.pack("<4sII", b"glTF", 2, total)
    out += struct.pack("<I4s", len(js), b"JSON") + js
    out += struct.pack("<I4s", len(bin_parts), b"BIN\x00") + bytes(bin_parts)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_bytes(out)
    print("wrote", OUT, len(out), "bytes; verts", n, "tris", len(faces))


if __name__ == "__main__":
    build()
