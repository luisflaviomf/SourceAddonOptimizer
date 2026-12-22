"""GMOS v9 (with full v6/v7/v8 backward compatibility): compressed model geometry drawn by runtime.lua.

File container:
  b"GMOS" + u8 format (6, 7, 8, or 9):
  - formats 6, 7, 8: legacy triangle-strip + back-reference encoding (kept intact for older tests/streams).
  - format 9 (GMOS v9, C++17 native engine tools/models/gmos_v9_native.dll):
      u8 n_def_parts + n_def_parts * (u32 comp_len + LZMA-alone)   [shared component defs, <=512 KiB/part]
      u8 n_main_parts + n_main_parts * (u32 comp_len + LZMA-alone) [main model blob, <=1 MiB/part]
    Features:
      * Welded-position dual-graph DFS connectivity (C/E/L/R/LRU8/FAR/SEED/BND) + inline parallelogram pos
      * Single-pass directed-edge manifold pairing + Source-CW auto-weighted smoothing-fan continuous
        octahedral normals (0.000 deg bit-exact C++/LuaJIT parity at deadzone=0)
      * UV-free zeroing + 3D-guided conformal UV prediction + adaptive per-material UV quantization (<=0.25 px)
      * Adaptive position quantization (1/32 on >=30u models, 1/64 on small props/wheels)
      * Auto-gated bilateral mirror instancing (same/affine/tex-verified UV + paired bones)
      * Auto-gated N-fold wheel rotational instancing (same UV or 2D rotated UV around hub)
      * Owner-inline shared component pooling (intra-model + cross-model, preserving texlab/density.py!)
"""
from __future__ import annotations

import ctypes
import hashlib
import lzma
import math
import re
import struct
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

from model_screen.binary import mesh_arrays
from model_screen.mirror import read_bones
from texlab.source_model import _read_mdl

VERSION = 10               # 10: GMOS v10 (v9 + draw-call collapse + lazy m>0 alt + adaptive LOD1 + VMT tangent skip)
VERSIONS = (6, 7, 8, 9, 10)  # what the decoders read
ALWAYS_VISIBLE_BP = 0xFFFF   # canonical bodypart id for single-choice bodyparts (len(models) == 1)
LOD1_MIN_TRIS = 12000        # emit compact LOD1 section only on large models (>=12k m0 tris, multi-bone or >=24k)
LOD1_SINGLE_BONE_MIN_TRIS = 24000
LOD1_TARGET_RATIO = 0.22
LOD1_MAX_TRIS = 35000
LOD1_MIN_TARGET = 3000
LOD1_MIN_SLOT_TRIS = 64
LOD1_ABS_ERROR = 0.10        # 0.10 Source units (~2.5 mm) max geometric deviation -> zero interior/headliner poke-through
LOD1_HIDDEN_ABS_ERROR = 0.80 # interior/engine/underbody slots viewed at >550u (NO PRUNE -> zero missing panels)
LOD1_HIDDEN_TARGET_RATIO = 0.12
LOD1_POS_Q = 1.0 / 16.0      # 0.0625u (~1.6 mm) -> crisp curved panels, zero staircase wobble or sliver flips
LOD1_UV_Q = 1.0 / 512.0
LOD1_DEADZONE = 0            # exact octahedral normals -> zero normal-banding / glare corruption
PART_BYTES = 1 << 20         # max decompressed bytes of one v8/v9 main LZMA part (1 MiB)
DEF_PART_BYTES = 1 << 19     # max decompressed bytes of one v9 def LZMA part (512 KiB)
V10_PART_BYTES = 256 << 10   # max decompressed bytes of one v10 LZMA part (256 KiB -> <=6 ms unyielding decompress!)
CHUNK_TRIS = 20000
MAX_STRIP = 65534       # indices of one strip chunk: a game mesh takes 65535 vertices (runtime.lua MAX_STRIP)
POS_Q = 1.0 / 64.0      # 0.0156 units (~0.18 mm RMS) for small models/wheels and legacy v6-v8
POS_Q_ADAPTIVE = 1.0 / 32.0  # 0.03125 units (~0.36 mm RMS) for large models (>=30 units extent)
ADAPTIVE_MIN_EXTENT = 30.0
UV_Q = 1.0 / 4096.0     # finest UV step (<=0.25 texel of a 2048 texture)
WEIGHTED_LIMIT = 0.05   # models with more weighted (multi-bone) vertices are not streamed
POOL_MIN_TRIS = 24
MIRROR_COS_TOL = 0.9994  # <= ~1.98 deg normal tolerance for mirror / wheel-rot matching


def _zz(a) -> np.ndarray:
    a = np.asarray(a, np.int64)
    return ((a << 1) ^ (a >> 63)).astype(np.uint64)


def _planes(v) -> bytes:
    v = np.asarray(v, np.uint64)
    m = int(v.max()) if len(v) else 0
    nb = 1 if m < 1 << 8 else 2 if m < 1 << 16 else 3 if m < 1 << 24 else 4
    return struct.pack("<B", nb) + b"".join(((v >> np.uint64(8 * k)) & np.uint64(0xFF)).astype(np.uint8).tobytes()
                                            for k in range(nb))


def _compact_stream(v) -> bytes:
    """Escape-coded 1-byte stream: 0..254 direct, 255 -> byte-planed overflow."""
    v = np.asarray(v, np.uint64)
    if not len(v):
        return b"\x00"
    big = v >= 255
    if not big.any():
        return b"\x01" + v.astype(np.uint8).tobytes()
    lo = np.where(big, 255, v).astype(np.uint8)
    ov = v[big] - 255
    return b"\x02" + lo.tobytes() + struct.pack("<I", len(ov)) + _planes(ov)


def vvd_records(mdl: Path):
    """(floats (n,8) pos/normal/uv, has tangents, dominant bone per record, bone count, weights)."""
    raw = mdl.with_suffix(".vvd").read_bytes()
    n = int(np.frombuffer(raw, "<i4", 1, 16)[0])
    vstart = int(np.frombuffer(raw, "<i4", 1, 56)[0])
    tstart = int(np.frombuffer(raw, "<i4", 1, 60)[0])
    V = np.frombuffer(raw, np.uint8, n * 48, vstart).reshape(n, 48)
    f = V[:, 16:48].copy().view(np.float32).reshape(n, 8).astype(np.float64)
    # Sanitize non-finite / out-of-range VVD floats (seen in ARC9 & simfphys UVs) before int32 quantization
    if not np.isfinite(f).all() or np.abs(f[:, 6:8]).max(initial=0.0) > 1e4:
        f[:, 0:3] = np.clip(np.nan_to_num(f[:, 0:3], nan=0.0, posinf=0.0, neginf=0.0), -1e5, 1e5)
        n_bad = ~np.isfinite(f[:, 3:6]).all(axis=1)
        if n_bad.any():
            f[n_bad, 3:6] = (0.0, 0.0, 1.0)
        f[:, 6:8] = np.clip(np.nan_to_num(f[:, 6:8], nan=0.0, posinf=0.0, neginf=0.0), -1e4, 1e4)
    w = V[:, 0:12].copy().view(np.float32).reshape(n, 3)
    b3 = V[:, 12:15].astype(np.int64)
    nb = V[:, 15].astype(np.int64)
    wm = np.where(np.arange(3)[None, :] < nb[:, None], w, -1.0)
    dominant = b3[np.arange(n), wm.argmax(1)]
    return f, bool(tstart), dominant, nb, w


def eligible(mdl: Path) -> tuple[bool, str]:
    """Rigid non-flexed models only: IMeshes have no multi-bone skinning, facial flexes, or eyeballs."""
    from model_screen.binary import walk_mdl
    try:
        parts, nflexdesc = walk_mdl(mdl.read_bytes())
    except Exception:
        parts, nflexdesc = [], 0
    if nflexdesc > 0 or any(me.numflexes for ms in parts for mo in ms for me in mo.meshes):
        return False, "facial flexes"
    if any(getattr(mo, "eyeballs", 0) for ms in parts for mo in ms):
        return False, "eyeballs"
    _f, _t, _bone, nb, w = vvd_records(mdl)
    if not len(nb):
        return False, "no vertices"
    weighted = (nb > 1) & (w[:, 1] > 0)
    if weighted.mean() > WEIGHTED_LIMIT:
        return False, "weighted skinning"
    return True, ""


def material_paths(mdl: Path, resolver) -> list[str]:
    """Material of each texture slot (with |-joined candidates when unresolved)."""
    _v, _n, _c, textures, cdmats, _sk, _bp = _read_mdl(mdl)
    out = []
    for tex in textures:
        chosen = None
        cands = []
        for cd in cdmats:
            p = (cd.strip("/\\") + "/" + tex).replace("\\", "/").lstrip("/")
            cands.append(p)
            if resolver is None or resolver.material(p.lower()):
                chosen = p
                break
        out.append(chosen or "|".join(dict.fromkeys(cands)) or tex.replace("\\", "/"))
    return out


# ----------------------------------------------------------------------------- legacy strip helpers (v6-v8)

_strip_dll = None
_vcache_dll = None


def _strip_dll_path(name: str = "meshopt_stripify.dll") -> Path:
    if sys.platform == "win32":
        names = (name,)
    else:
        ext = ".dylib" if sys.platform == "darwin" else ".so"
        stem = name[:-4] if name.lower().endswith(".dll") else name
        if stem.endswith(ext):
            names = (stem,)
        elif stem.startswith("lib"):
            names = (f"{stem}{ext}", f"{stem[3:]}{ext}")
        else:
            names = (f"lib{stem}{ext}", f"{stem}{ext}")
    roots = []
    if getattr(sys, "frozen", False):
        roots.append(Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)))
        roots.append(Path(sys.executable).resolve().parent)
    repo = Path(__file__).resolve().parents[1]
    roots += [repo / "tools" / "vtx", repo]
    for root in roots:
        for cand in names:
            for p in (root / cand, root / "tools" / "vtx" / cand):
                if p.is_file():
                    return p
    raise FileNotFoundError(f"{names[0]} not found (tools/vtx)")


def strip_order(tris: np.ndarray, nverts: int) -> np.ndarray:
    global _vcache_dll
    if _vcache_dll is None:
        lib = ctypes.CDLL(str(_strip_dll_path("meshopt_vcache.dll")))
        u32p = ctypes.POINTER(ctypes.c_uint)
        lib.probe_vcache_strip.restype = None
        lib.probe_vcache_strip.argtypes = [u32p, u32p, ctypes.c_size_t, ctypes.c_size_t]
        _vcache_dll = lib
    idx = np.ascontiguousarray(tris, np.uint32).ravel()
    out = np.zeros_like(idx)
    if len(idx):
        _vcache_dll.probe_vcache_strip(out.ctypes.data_as(ctypes.POINTER(ctypes.c_uint)),
                                       idx.ctypes.data_as(ctypes.POINTER(ctypes.c_uint)), len(idx), nverts)
    return out.reshape(-1, 3)


def stripify(tris: np.ndarray, nverts: int) -> np.ndarray:
    global _strip_dll
    if _strip_dll is None:
        lib = ctypes.CDLL(str(_strip_dll_path()))
        u32p = ctypes.POINTER(ctypes.c_uint)
        lib.probe_stripify_bound.restype = ctypes.c_size_t
        lib.probe_stripify_bound.argtypes = [ctypes.c_size_t]
        lib.probe_stripify.restype = ctypes.c_size_t
        lib.probe_stripify.argtypes = [u32p, u32p, ctypes.c_size_t, ctypes.c_size_t]
        _strip_dll = lib
    idx = np.ascontiguousarray(strip_order(tris, nverts), np.uint32).ravel()
    out = np.zeros(_strip_dll.probe_stripify_bound(len(idx)), np.uint32)
    n = _strip_dll.probe_stripify(out.ctypes.data_as(ctypes.POINTER(ctypes.c_uint)),
                                  idx.ctypes.data_as(ctypes.POINTER(ctypes.c_uint)), len(idx), nverts)
    return out[:n].astype(np.int64)


def strips_for(tris: np.ndarray, nverts: int) -> list:
    def fit(part):
        strip = stripify(part, nverts)
        if len(strip) <= MAX_STRIP or len(part) <= 1:
            return [strip]
        half = len(part) // 2
        return fit(part[:half]) + fit(part[half:])
    out = []
    for c in range(0, len(tris), CHUNK_TRIS):
        out += fit(tris[c:c + CHUNK_TRIS])
    return out


def _refs(A: np.ndarray, delta: bool):
    last, refs, new = {}, [], []
    prev = np.zeros(A.shape[1], np.int64)
    for i, row in enumerate(map(tuple, A.tolist())):
        j = last.get(row)
        if j is not None:
            refs.append(i - j)
        else:
            refs.append(0)
            r = np.array(row, np.int64)
            new.append(r - prev if delta else r)
            if delta:
                prev = r
        last[row] = i
    return np.array(refs, np.int64), (np.array(new, np.int64).reshape(-1, A.shape[1]))


def _para_rows(A: np.ndarray, refs: np.ndarray, strip: np.ndarray, lens) -> np.ndarray:
    n = len(A)
    ids, first = np.unique(strip, return_index=True)
    if len(ids) != n or (n and ids[-1] != n - 1):
        raise ValueError("strip does not number every vertex by its first place")
    lens = np.asarray(lens, np.int64)
    start = np.repeat(np.concatenate([[0], np.cumsum(lens)[:-1]]), lens)
    c = first
    cc = np.maximum(c, 3)
    a, b, d = strip[cc - 1], strip[cc - 2], strip[cc - 3]
    ok = (c - 3 >= start[c]) & (a != b) & (b != d) & (a != d)
    new = np.flatnonzero(refs == 0)
    prev = np.vstack([np.zeros((1, A.shape[1]), np.int64), A[new[:-1]]])
    pred = np.where(ok[new][:, None], A[a[new]] + A[b[new]] - A[d[new]], prev)
    return A[new] - pred


# ----------------------------------------------------------------------------- GMOS v9 helpers

def _ubyte4_to_oct(cx: np.ndarray, cy: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    cx = cx.astype(np.int64)
    cy = cy.astype(np.int64)
    zs = (cx < 128).astype(np.int64)
    ts = (cy < 128).astype(np.int64)
    ax = np.abs(cx - 128) - zs
    ay = np.abs(cy - 128) - ts
    xs = (ax < 64).astype(np.int64)
    ys = (ay < 64).astype(np.int64)
    px = np.abs(ax - 64) - xs
    py = np.abs(ay - 64) - ys
    sx = np.where(xs == 1, -px, px)
    sy = np.where(ys == 1, -py, py)
    fx = np.where(xs == 1, -(63 - py), (63 - py))
    fy = np.where(ys == 1, -(63 - px), (63 - px))
    return np.where(zs == 1, fx, sx).astype(np.int32), np.where(zs == 1, fy, sy).astype(np.int32)


def _normals_to_oct(n: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    from vvd_engine_exact import pack_ubyte4
    with np.errstate(invalid="ignore", divide="ignore"):
        cx, cy, _, _ = pack_ubyte4(n.astype(np.float32))
    cx = np.where(np.isfinite(cx), cx, 192).astype(np.int64)
    cy = np.where(np.isfinite(cy), cy, 192).astype(np.int64)
    ox, oy = _ubyte4_to_oct(cx, cy)
    return ox, oy, np.stack([cx, cy], 1)


def _encode_group_cpp(Pq: np.ndarray, ox: np.ndarray, oy: np.ndarray, Uq: np.ndarray,
                      tris: np.ndarray, pos_q: float, uv_free: bool, deadzone: int = 0) -> dict | None:
    from ._native import load_v9
    lib = load_v9()
    u_orig, inv_orig = np.unique(tris, return_inverse=True)
    tris_l = inv_orig.reshape(-1, 3)
    P_l = Pq[u_orig]
    ox_l = np.ascontiguousarray(ox[u_orig], np.int32)
    oy_l = np.ascontiguousarray(oy[u_orig], np.int32)
    u_l = np.ascontiguousarray(Uq[u_orig, 0], np.int32)
    v_l = np.ascontiguousarray(Uq[u_orig, 1], np.int32)

    P_uniq, p_of_v = np.unique(P_l, axis=0, return_inverse=True)
    T_p = p_of_v[tris_l]
    good_t = (T_p[:, 0] != T_p[:, 1]) & (T_p[:, 1] != T_p[:, 2]) & (T_p[:, 0] != T_p[:, 2])
    T_p = np.ascontiguousarray(T_p[good_t], np.int32)
    T_v = np.ascontiguousarray(tris_l[good_t], np.int32)
    P_uniq = np.ascontiguousarray(P_uniq, np.int32)
    nT = len(T_p)
    if nT == 0:
        return None

    i32p = ctypes.POINTER(ctypes.c_int32)
    u32p = ctypes.POINTER(ctypes.c_uint32)
    u8p = ctypes.POINTER(ctypes.c_uint8)
    h = lib.gmos_v9_encode_group(
        len(P_uniq), P_uniq.ctypes.data_as(i32p),
        len(u_orig), ox_l.ctypes.data_as(i32p), oy_l.ctypes.data_as(i32p),
        u_l.ctypes.data_as(i32p), v_l.ctypes.data_as(i32p),
        nT, T_p.ctypes.data_as(i32p), T_v.ctypes.data_as(i32p),
        float(pos_q), 1 if uv_free else 0, int(deadzone),
    )
    try:
        sizes = np.zeros(9, np.int32)
        lib.gmos_v9_get_sizes(h, sizes.ctypes.data_as(i32p))
        nT_o, nP_o, nFans, nUVFans, norm_mode, n_op, n_ex, n_nb, n_ub = [int(x) for x in sizes]
        op = np.empty(n_op, np.uint8)
        ex = np.empty(n_ex, np.uint32)
        p_res = np.empty((nP_o, 3), np.int32)
        nb = np.empty(n_nb, np.uint8)
        nrx = np.empty(nFans, np.int32)
        nry = np.empty(nFans, np.int32)
        ub = np.empty(n_ub, np.uint8)
        uru = np.empty(nUVFans, np.int32)
        urv = np.empty(nUVFans, np.int32)
        lib.gmos_v9_copy_out(
            h,
            op.ctypes.data_as(u8p) if n_op else None,
            ex.ctypes.data_as(u32p) if n_ex else None,
            p_res.ctypes.data_as(i32p) if nP_o else None,
            nb.ctypes.data_as(u8p) if n_nb else None,
            nrx.ctypes.data_as(i32p) if nFans else None,
            nry.ctypes.data_as(i32p) if nFans else None,
            ub.ctypes.data_as(u8p) if n_ub else None,
            uru.ctypes.data_as(i32p) if nUVFans else None,
            urv.ctypes.data_as(i32p) if nUVFans else None,
        )
    finally:
        lib.gmos_v9_free(h)
    return {
        "nT": nT_o, "nP": nP_o, "nFans": nFans, "nUVFans": nUVFans, "norm_mode": norm_mode,
        "op": op, "ex": ex, "p_res": p_res, "nb": nb, "nrx": nrx, "nry": nry, "ub": ub, "uru": uru, "urv": urv,
    }


def _adaptive_mesh_uv_q(uv_free: list[bool], texs: list, resolver) -> list[float]:
    from model_screen.uvtol import _vtf_size
    out = []
    for mi, uvf in enumerate(uv_free):
        if uvf or resolver is None:
            out.append(UV_Q)
            continue
        mx = 0
        for item in texs[mi]:
            if item is None:
                mx = max(mx, 1024)
            else:
                found = resolver.find(item[0], "vtf")
                mx = max(mx, int(_vtf_size(found) * min(item[1], 4.0)) if found else 1024)
        denom = 512 if mx <= 256 else 1024 if mx <= 512 else 2048 if mx <= 1024 else 4096
        out.append(1.0 / denom)
    return out


def _detect_bilateral_mirror(P: np.ndarray, N: np.ndarray, U: np.ndarray, bone: np.ndarray,
                             meshes: list, uv_free: list[bool], texs: list, resolver,
                             pos_tol: float = 0.03):
    """Detect bilateral symmetry plane and pair right-half tris -> left-half partner with exact/affine/tex-verified UV."""
    from model_screen import remesh
    from model_screen.gridsearch import radius_pairs

    all_t_list = [np.asarray(t, np.int64) + st for _, st, _, t in meshes if len(t)]
    if not all_t_list:
        return None
    T_all = np.concatenate(all_t_list)
    if len(T_all) < 200:
        return None
    used = np.unique(T_all)
    frac, axis, c = remesh._plane(P, used, pos_tol)
    if frac < 0.14:
        return None

    n = len(P)
    mid = np.full(n, -1, np.int64)
    for mi, (_k, st, _cnt, t) in enumerate(meshes):
        if len(t):
            mid[np.asarray(t, np.int64).ravel() + st] = mi

    Pu = P[used]
    Q = Pu.copy()
    Q[:, axis] = 2.0 * c - Q[:, axis]
    Nm = N[used].copy()
    Nm[:, axis] = -Nm[:, axis]
    qi, pj, _d, rank = radius_pairs(Pu, Q, pos_tol, k=8)
    partner = np.full(n, -1, np.int64)
    # Pass 1: exact same UV + same mesh + mirrored normal
    for kk in range(8):
        sel = rank == kk
        u_i, cu_i = used[qi[sel]], used[pj[sel]]
        good = ((partner[u_i] < 0) & (mid[cu_i] == mid[u_i])
                & ((N[cu_i] * Nm[qi[sel]]).sum(1) > MIRROR_COS_TOL)
                & (np.abs(U[cu_i] - U[u_i]).max(1) <= 2e-4))
        partner[u_i[good]] = cu_i[good]
    # Pass 2: same mesh + mirrored normal (for exact affine UV or tex-verified UV)
    for kk in range(8):
        sel = rank == kk
        u_i, cu_i = used[qi[sel]], used[pj[sel]]
        good = ((partner[u_i] < 0) & (mid[cu_i] == mid[u_i])
                & ((N[cu_i] * Nm[qi[sel]]).sum(1) > MIRROR_COS_TOL))
        partner[u_i[good]] = cu_i[good]

    s = -(P[:, axis] - c)
    right = s > max(1e-3, pos_tol)
    plane = np.abs(s) <= max(1e-3, pos_tol)

    per_mesh = {}
    tot_removed = 0
    for mi, (_key, st, _cnt, t) in enumerate(meshes):
        if not len(t):
            continue
        Tm = np.asarray(t, np.int64) + st
        cand = (partner[Tm] >= 0).all(1) & (right[Tm] | plane[Tm]).all(1) & right[Tm].any(1)
        cand &= (bone[Tm[:, 0]] == bone[Tm[:, 1]]) & (bone[Tm[:, 0]] == bone[Tm[:, 2]])
        if not cand.any():
            per_mesh[mi] = (Tm, [])
            continue

        tri_map = {tuple(sorted(tri)): ti_l for ti_l, tri in enumerate(Tm.tolist())}
        cand_idx = np.flatnonzero(cand)
        lt = np.full(len(cand_idx), -1, np.int64)
        for k_i, ti in enumerate(cand_idx):
            p3 = partner[Tm[ti]].tolist()
            li = tri_map.get(tuple(sorted(p3)), -1)
            if li >= 0 and li != ti:
                b_l = bone[Tm[li]]
                if b_l[0] == b_l[1] == b_l[2]:
                    lt[k_i] = li
        ok_m = lt >= 0
        cand_idx = cand_idx[ok_m]
        lt = lt[ok_m]
        if not len(cand_idx):
            per_mesh[mi] = (Tm, [])
            continue

        uv_r = U[Tm[cand_idx]]
        uv_l = U[partner[Tm[cand_idx]]]
        tol_uv = 2.0 * UV_Q
        uv_key: list = [None] * len(cand_idx)

        same = np.abs(uv_r - uv_l).max((1, 2)) <= tol_uv
        if uv_free[mi]:
            for k_i in range(len(cand_idx)):
                uv_key[k_i] = (1, 1, 0, 0)
        else:
            for k_i in np.flatnonzero(same):
                uv_key[k_i] = (1, 1, 0, 0)
            rem = np.flatnonzero(~same)
            if len(rem):
                for su, sv in ((1, 1), (-1, 1), (1, -1), (-1, -1)):
                    still = np.array([k_i for k_i in rem if uv_key[k_i] is None], np.int64)
                    if not len(still):
                        break
                    tu = uv_r[still, :, 0] - su * uv_l[still, :, 0]
                    tv = uv_r[still, :, 1] - sv * uv_l[still, :, 1]
                    ok_aff = ((np.abs(tu - tu[:, :1]).max(1) <= tol_uv) &
                              (np.abs(tv - tv[:, :1]).max(1) <= tol_uv))
                    for loc_i in np.flatnonzero(ok_aff):
                        k_i = still[loc_i]
                        qtu = int(round(float(tu[loc_i].mean()) * 4096))
                        qtv = int(round(float(tv[loc_i].mean()) * 4096))
                        uv_key[k_i] = (su, sv, qtu, qtv)
                still = np.array([k_i for k_i in rem if uv_key[k_i] is None], np.int64)
                if len(still) and resolver is not None:
                    tl = texs[mi]
                    if tl and not any(x is None for x in tl):
                        uvr_s = np.einsum("pk,tkc->tpc", remesh.BARY, uv_r[still]).reshape(-1, 2)
                        uvl_s = np.einsum("pk,tkc->tpc", remesh.BARY, uv_l[still]).reshape(-1, 2)
                        good = np.ones(len(still), bool)
                        for ref, sc in tl:
                            img = remesh._image(resolver, ref)
                            if img is None:
                                good[:] = False
                                break
                            dd = np.abs(remesh._sample(img, uvr_s * sc) - remesh._sample(img, uvl_s * sc)).reshape(
                                len(still), len(remesh.BARY), -1)
                            good &= (dd.mean((1, 2)) <= 4.0) & (dd.max((1, 2)) <= 32.0)
                        for loc_i in np.flatnonzero(good):
                            uv_key[still[loc_i]] = (1, 1, 0, 0)

        by_spec = defaultdict(list)
        for k_i, uk in enumerate(uv_key):
            if uk is None:
                continue
            r_ti = int(cand_idx[k_i])
            l_ti = int(lt[k_i])
            lb = int(bone[Tm[l_ti, 0]])
            rb = int(bone[Tm[r_ti, 0]])
            by_spec[(lb, rb, uk)].append((r_ti, l_ti))

        drop_r = np.zeros(len(Tm), bool)
        drop_l = np.zeros(len(Tm), bool)
        mir_list = []
        for (lb, rb, (su, sv, qtu, qtv)), pairs_rl in by_spec.items():
            clean_l, clean_r = [], []
            for r_ti, l_ti in pairs_rl:
                if not drop_r[r_ti] and not drop_l[l_ti] and not drop_r[l_ti] and not drop_l[r_ti]:
                    clean_r.append(r_ti)
                    clean_l.append(l_ti)
            if len(clean_l) < 16:
                continue
            drop_r[clean_r] = True
            drop_l[clean_l] = True
            mir_list.append((lb, rb, su, sv, qtu / 4096.0, qtv / 4096.0, Tm[clean_l]))
            tot_removed += len(clean_r)
        keep_mask = ~(drop_r | drop_l)
        per_mesh[mi] = (Tm[keep_mask], mir_list)

    if tot_removed < 120:
        return None
    return axis, float(c), per_mesh, tot_removed


def _fit_uv_rot_center(u0: np.ndarray, v0: np.ndarray, u1: np.ndarray, v1: np.ndarray,
                       ang: float) -> tuple[float, float, float]:
    """Fit 2D UV rotation center (uc, vc) for (u1,v1)-c = R(ang)*((u0,v0)-c). Returns (uc, vc, max_err)."""
    ca, sa = math.cos(ang), math.sin(ang)
    d = 2.0 * (1.0 - ca)
    if abs(d) < 1e-9:
        return 0.0, 0.0, 1e9
    ru = u1 - (ca * u0 - sa * v0)
    rv = v1 - (sa * u0 + ca * v0)
    uc_arr = ((1.0 - ca) * ru - sa * rv) / d
    vc_arr = (sa * ru + (1.0 - ca) * rv) / d
    uc = float(np.median(uc_arr))
    vc = float(np.median(vc_arr))
    pu = uc + ca * (u0 - uc) - sa * (v0 - vc)
    pv = vc + sa * (u0 - uc) + ca * (v0 - vc)
    err = float(np.maximum(np.abs(pu - u1), np.abs(pv - v1)).max())
    return uc, vc, err


def _detect_wheel_rot(P: np.ndarray, N: np.ndarray, U: np.ndarray, meshes: list,
                      uv_free: list[bool], pos_tol: float = 0.04):
    """Detect N-fold rotational symmetry on a 1-bone wheel model (supports identical AND 2D rotated UVs!)."""
    from model_screen.gridsearch import radius_pairs

    all_t_list = [np.asarray(t, np.int64) + st for _, st, _, t in meshes if len(t)]
    if not all_t_list:
        return None
    all_t = np.concatenate(all_t_list)
    if len(all_t) < 200:
        return None
    used = np.unique(all_t)
    Pu = P[used]
    center = 0.5 * (Pu.min(0) + Pu.max(0))
    # Snap near-zero axle coordinates to exact 0.0 (Source wheels are centered at origin on their axle)
    for k in range(3):
        if abs(center[k]) < 0.05:
            center[k] = 0.0
    Pc = Pu - center
    rng = np.random.default_rng(0)
    S = Pc[rng.choice(len(Pc), min(len(Pc), 2500), replace=False)]

    best = (0.0, 0, 1)
    for ax in range(3):
        u_ax, v_ax = [i for i in range(3) if i != ax]
        for Nfold in (3, 4, 5, 6, 7, 8, 9, 10, 12, 15, 16, 18, 20):
            ang = 2.0 * math.pi / Nfold
            ca, sa = math.cos(ang), math.sin(ang)
            Q = S.copy()
            Q[:, u_ax] = ca * S[:, u_ax] - sa * S[:, v_ax]
            Q[:, v_ax] = sa * S[:, u_ax] + ca * S[:, v_ax]
            qi2, _, _, _ = radius_pairs(Pc, Q, pos_tol, k=1)
            fr = len(np.unique(qi2)) / len(S)
            score = fr * (1.0 - 1.0 / Nfold)
            if fr >= 0.55 and score > best[0]:
                best = (score, ax, Nfold)
    if best[2] <= 1:
        return None
    _, ax, Nfold = best
    u_ax, v_ax = [i for i in range(3) if i != ax]
    ang = 2.0 * math.pi / Nfold
    ca, sa = math.cos(ang), math.sin(ang)

    n = len(P)
    mid = np.full(n, -1, np.int64)
    for mi, (_k, st, _cnt, t) in enumerate(meshes):
        if len(t):
            mid[np.asarray(t, np.int64).ravel() + st] = mi

    Qr = Pc.copy()
    Qr[:, u_ax] = ca * Pc[:, u_ax] - sa * Pc[:, v_ax]
    Qr[:, v_ax] = sa * Pc[:, u_ax] + ca * Pc[:, v_ax]
    Nr = N[used].copy()
    Nr[:, u_ax] = ca * N[used, u_ax] - sa * N[used, v_ax]
    Nr[:, v_ax] = sa * N[used, u_ax] + ca * N[used, v_ax]
    qi, pj, _, rank = radius_pairs(Pc, Qr, pos_tol, k=8)

    # Pass 1: exact same UV; Pass 2: geometry+normal match (tested for 2D rotated UV per mesh)
    next_same = np.full(n, -1, np.int64)
    next_geo = np.full(n, -1, np.int64)
    for kk in range(8):
        sel = rank == kk
        u_i, cu_i = used[qi[sel]], used[pj[sel]]
        n_ok = (mid[cu_i] == mid[u_i]) & ((N[cu_i] * Nr[qi[sel]]).sum(1) > MIRROR_COS_TOL)
        g_same = (next_same[u_i] < 0) & n_ok & (np.abs(U[cu_i] - U[u_i]).max(1) <= 2.0 * UV_Q)
        next_same[u_i[g_same]] = cu_i[g_same]
        g_geo = (next_geo[u_i] < 0) & n_ok
        next_geo[u_i[g_geo]] = cu_i[g_geo]

    per_mesh = {}
    tot_saved = 0
    for mi, (_k, st, _cnt, t) in enumerate(meshes):
        if not len(t):
            continue
        Tm = np.asarray(t, np.int64) + st
        tri_map = {tuple(sorted(tri)): ti_l for ti_l, tri in enumerate(Tm.tolist())}

        def _extract_orbits(next_v: np.ndarray, uv_mode: int, uc: float = 0.0, vc: float = 0.0, usign: int = 1):
            visited = np.zeros(len(Tm), bool)
            seed_tris, rest_tris = [], []
            saved_here = 0
            cua, sua = math.cos(usign * ang), math.sin(usign * ang)
            for ti_l in range(len(Tm)):
                if visited[ti_l]:
                    continue
                orbit = [ti_l]
                cur_v = Tm[ti_l].copy()
                ok = True
                for _step in range(1, Nfold):
                    nxt_v = next_v[cur_v]
                    if (nxt_v < 0).any():
                        ok = False
                        break
                    if uv_mode == 1:
                        u0, v0 = U[cur_v, 0], U[cur_v, 1]
                        pu = uc + cua * (u0 - uc) - sua * (v0 - vc)
                        pv = vc + sua * (u0 - uc) + cua * (v0 - vc)
                        if (np.abs(pu - U[nxt_v, 0]).max() > 3.0 * UV_Q or
                                np.abs(pv - U[nxt_v, 1]).max() > 3.0 * UV_Q):
                            ok = False
                            break
                    nxt_ti = tri_map.get(tuple(sorted(nxt_v.tolist())), -1)
                    if nxt_ti < 0 or visited[nxt_ti] or nxt_ti in orbit:
                        ok = False
                        break
                    orbit.append(nxt_ti)
                    cur_v = nxt_v
                if ok and len(orbit) == Nfold:
                    for oi in orbit:
                        visited[oi] = True
                    seed_tris.append(Tm[ti_l])
                    saved_here += Nfold - 1
                else:
                    visited[ti_l] = True
                    rest_tris.append(Tm[ti_l])
            return (np.array(seed_tris, np.int64).reshape(-1, 3),
                    np.array(rest_tris, np.int64).reshape(-1, 3),
                    saved_here)

        # Try identical-UV (or uv_free) first
        best_res = _extract_orbits(next_geo if uv_free[mi] else next_same, 0)
        best_spec = (0, 0.0, 0.0, 1)

        # If textured and identical-UV missed most triangles, test 2D rotated UV around hub center!
        if not uv_free[mi] and best_res[2] < 0.5 * len(Tm):
            m_verts = np.unique(Tm)
            valid_g = next_geo[m_verts] >= 0
            if valid_g.sum() >= 20:
                mv = m_verts[valid_g]
                nv = next_geo[mv]
                # Exclude zero-radius UV pairs
                diff_uv = np.abs(U[nv] - U[mv]).max(1) > 1e-3
                if diff_uv.sum() >= 12:
                    mv, nv = mv[diff_uv], nv[diff_uv]
                    for usign in (1, -1):
                        uc, vc, _ = _fit_uv_rot_center(U[mv, 0], U[mv, 1], U[nv, 0], U[nv, 1], usign * ang)
                        cand_res = _extract_orbits(next_geo, 1, uc, vc, usign)
                        if cand_res[2] > best_res[2] + 32:
                            best_res = cand_res
                            best_spec = (1, uc, vc, usign)

        s_arr, r_arr, sv_cnt = best_res
        if len(s_arr) < 12:
            per_mesh[mi] = (Tm, None)
        else:
            per_mesh[mi] = (r_arr, (s_arr, *best_spec))
            tot_saved += sv_cnt

    if tot_saved < 100:
        return None
    return ax, center.tolist(), Nfold, per_mesh, tot_saved


# ----------------------------------------------------------------------------- VMT tangent check & mesh merging

_bump_flat_cache: dict = {}


def _bump_is_flat(resolver, ref: str) -> bool:
    """True when a normal map texture has uniform flat-blue RGB near (128, 128, 255)
    so the shader's tangent-space normal is (0, 0, 1) and T/B are multiplied by zero."""
    key = (id(resolver), ref)
    if key not in _bump_flat_cache:
        from model_screen import remesh
        img = remesh._decode(resolver, ref, 256)
        if img is None:
            _bump_flat_cache[key] = False
        else:
            sd_rgb = float(img[..., :3].std((0, 1)).max())
            mean_rgb = img[..., :3].mean((0, 1))
            _bump_flat_cache[key] = bool(
                sd_rgb < 1.5
                and abs(float(mean_rgb[0]) - 128.0) < 4.0
                and abs(float(mean_rgb[1]) - 128.0) < 4.0
                and float(mean_rgb[2]) > 248.0
            )
    return _bump_flat_cache[key]


def _slot_needs_tangents(mdl: Path, resolver) -> dict[int, bool]:
    """Per texture slot: True when at least one skin family uses a real (non-flat) bump/normal map
    or Refract shader (or material is unresolved). Slots returning False skip runtime tangent rebuild."""
    if resolver is None:
        return {}
    from texlab.materials import normalize_texture_ref
    _v, _n, _c, textures, cdmaterials, skins, _bp = _read_mdl(mdl)
    out: dict[int, bool] = {}
    for fam in skins or [list(range(len(textures)))]:
        for slot, ti in enumerate(fam):
            if out.get(slot) is True:
                continue
            mat = resolver.model_material(cdmaterials, textures[ti]) if 0 <= ti < len(textures) else None
            if mat is None or (mat.shader or "").lower() == "refract":
                out[slot] = True
                continue
            braw = mat.params.get("$bumpmap") or mat.params.get("$normalmap") or mat.params.get("$bumpmap2")
            if not braw or not isinstance(braw, str) or not braw.strip():
                out.setdefault(slot, False)
                continue
            bref = normalize_texture_ref(braw)
            if not bref or not _bump_is_flat(resolver, bref):
                out[slot] = True
            else:
                out.setdefault(slot, False)
    return out


def _merged_meshes(mdl: Path, resolver, merge_single_bp: bool = True, meshes_tris: dict | None = None):
    """Merge raw MDL meshes that share the same (effective bodypart, choice, material slot) into
    consolidated global-VVD-index arrays. Single-choice bodyparts (len(models) == 1) collapse to
    ALWAYS_VISIBLE_BP (0xFFFF) when merge_single_bp=True."""
    from model_screen import remesh
    _v, _n, _c, _textures, _cd, skins, bodyparts = _read_mdl(mdl)
    bp_single = [len(models) == 1 for _b, models in bodyparts]
    slots_raw = [mat for _b, models in bodyparts for _m, _nv, _vi, ms in models for mat, _x, _y in ms]
    meshes_raw = mesh_arrays(mdl)
    if meshes_tris is not None:
        meshes_raw = [(key, st, cnt, meshes_tris.get(key, np.zeros((0, 3), np.int64)))
                      for key, st, cnt, _t in meshes_raw]

    uv_free_raw = remesh.mesh_uv_free(mdl, resolver) if resolver is not None else [False] * len(meshes_raw)
    texs_raw = remesh._uv_textures(mdl, resolver) if resolver is not None else [[] for _ in meshes_raw]
    uv_qs_raw = _adaptive_mesh_uv_q(uv_free_raw, texs_raw, resolver)

    slot_uvf: dict[int, bool] = {}
    slot_texs: dict[int, list] = {}
    slot_uvq: dict[int, float] = {}
    buckets: dict[tuple[int, int, int], list[np.ndarray]] = defaultdict(list)
    for mi, (key, st, _cnt, t) in enumerate(meshes_raw):
        sl = slots_raw[mi]
        slot_uvf.setdefault(sl, uv_free_raw[mi])
        slot_texs.setdefault(sl, texs_raw[mi])
        slot_uvq.setdefault(sl, uv_qs_raw[mi])
        if not len(t):
            continue
        b_id, m_id, _k = key
        b_eff = ALWAYS_VISIBLE_BP if (merge_single_bp and b_id < len(bp_single) and bp_single[b_id]) else b_id
        buckets[(b_eff, m_id, sl)].append(np.asarray(t, np.int64) + st)

    merged = []
    merged_slots = []
    merged_uvf = []
    merged_texs = []
    merged_uvq = []
    for (b_eff, m_id, sl), tlist in sorted(buckets.items()):
        T_all = np.concatenate(tlist) if len(tlist) > 1 else tlist[0]
        merged.append(((b_eff, m_id, 0), 0, 0, T_all))
        merged_slots.append(sl)
        merged_uvf.append(slot_uvf[sl])
        merged_texs.append(slot_texs[sl])
        merged_uvq.append(slot_uvq[sl])
    return merged, merged_slots, merged_uvf, merged_texs, merged_uvq, skins, bodyparts


# ----------------------------------------------------------------------------- Owner-inline component pooling

def extract_components(mdl: Path, resolver) -> list[tuple[str, str, int]]:
    """Extract canonical component hashes (h_cross, h_local, ntris) for cross-model & intra-model pooling."""
    from model_screen.simplify import components
    f, _tan, bone, _nb, _w = vvd_records(mdl)
    paths = material_paths(mdl, resolver)
    meshes, slots, _uvf, _texs, _uvq, _skins, _bp = _merged_meshes(mdl, resolver, merge_single_bp=True)

    P, N, U = f[:, 0:3], f[:, 3:6], f[:, 6:8]
    Pq64 = np.round(P / POS_Q).astype(np.int64)
    Uq4k = np.round(U / UV_Q).astype(np.int64)
    _ox, _oy, Nc_a = _normals_to_oct(N)

    out = []
    for mi, (_key, st, _cnt, t) in enumerate(meshes):
        if not len(t):
            continue
        T = np.asarray(t, np.int64) + st
        u, inv = np.unique(T, return_inverse=True)
        Tl = inv.reshape(-1, 3)
        Pu, w_of_v = np.unique(Pq64[u], axis=0, return_inverse=True)
        Tw = w_of_v[Tl]
        edges = np.concatenate([Tw[:, [0, 1]], Tw[:, [1, 2]], Tw[:, [2, 0]]])
        lab = components(len(Pu), edges)
        tlab = lab[Tw[:, 0]]
        order = np.argsort(tlab, kind="stable")
        bounds = np.flatnonzero(np.r_[True, tlab[order][1:] != tlab[order][:-1], True])
        mat_name = (paths[slots[mi]] if slots[mi] < len(paths) else "").lower().encode("latin-1", "ignore")
        for a, b2 in zip(bounds[:-1], bounds[1:]):
            ct = T[order[a:b2]]
            nt = len(ct)
            if nt >= POOL_MIN_TRIS and (bone[ct[:, 0]] == bone[ct[:, 1]]).all() and (bone[ct[:, 0]] == bone[ct[:, 2]]).all():
                cu = np.unique(ct)
                Cp = Pq64[cu]; Cn = Nc_a[cu]; Cu = Uq4k[cu]
                Cp0 = Cp - Cp.min(0)
                ord1 = np.lexsort((Cu[:, 1], Cu[:, 0], Cn[:, 1], Cn[:, 0], Cp0[:, 2], Cp0[:, 1], Cp0[:, 0]))
                raw_h = Cp0[ord1].tobytes() + Cn[ord1].tobytes() + Cu[ord1].tobytes() + struct.pack("<I", nt)
                h_local = hashlib.sha1(raw_h).hexdigest()[:16]
                h_cross = hashlib.sha1(raw_h + b"|" + mat_name).hexdigest()[:16]
                out.append((h_cross, h_local, nt))
    return out


def build_pool_plans(model_comps: dict[str, tuple[str, list[tuple[str, str, int]]]]) -> dict[str, dict]:
    """Assign owner-inline cross-model & intra-model shared component pool plans.
    Input: {rel_lower: (stream_rel_path, [(h_cross, h_local, nt), ...])}
    Returns: {rel_lower: {"own_cross": {h_cross: def_id}, "own_local": {h_local: def_id},
                          "ext_cross": {h_cross: (owner_stream_rel, def_id)}}}"""
    # 1. Cross-model hashes appearing in >= 2 distinct models
    cross_models: dict[str, list[str]] = defaultdict(list)
    for rel in sorted(model_comps):
        _spath, comps = model_comps[rel]
        seen_here = set()
        for hc, _hl, _nt in comps:
            if hc not in seen_here:
                seen_here.add(hc)
                cross_models[hc].append(rel)

    model_tris = {rel: sum(nt for _, _, nt in comps) for rel, (_sp, comps) in model_comps.items()}
    cross_owner: dict[str, tuple[str, str, int]] = {}  # hc -> (owner_rel, owner_stream_path, def_id)
    own_cross: dict[str, dict[str, int]] = defaultdict(dict)
    for hc, mlist in sorted(cross_models.items()):
        if len(mlist) >= 2:
            owner_rel = min(mlist, key=lambda r: (-model_tris[r], r))
            def_id = len(own_cross[owner_rel])
            own_cross[owner_rel][hc] = def_id
            cross_owner[hc] = (owner_rel, model_comps[owner_rel][0], def_id)

    plans: dict[str, dict] = {}
    for rel in sorted(model_comps):
        _spath, comps = model_comps[rel]
        ext_cross: dict[str, tuple[str, int]] = {}
        local_counts: dict[str, int] = defaultdict(int)
        for hc, hl, _nt in comps:
            if hc in cross_owner:
                o_rel, o_spath, def_id = cross_owner[hc]
                if o_rel != rel:
                    ext_cross[hc] = (o_spath, def_id)
            else:
                local_counts[hl] += 1
        # Intra-model duplicates (assigned def_ids right after own_cross)
        own_local: dict[str, int] = {}
        next_id = len(own_cross[rel])
        for hl, cnt in sorted(local_counts.items()):
            if cnt >= 2:
                own_local[hl] = next_id
                next_id += 1
        plans[rel] = {
            "own_cross": dict(own_cross[rel]),
            "own_local": own_local,
            "ext_cross": ext_cross,
        }
    return plans


# ----------------------------------------------------------------------------- GMOS v9 serializer

def _pack_inst_ext(g: dict, is_def: bool) -> bytes:
    ikind = g.get("ikind", 0)
    if ikind == 1:
        if is_def:
            return struct.pack("<Bfbbff", g["m_ax"], g["m_c"], g["m_su"], g["m_sv"], g["m_tu"], g["m_tv"])
        return (struct.pack("<BfHbbff", g["m_ax"], g["m_c"], g["m_rb"], g["m_su"], g["m_sv"], g["m_tu"], g["m_tv"])
                + np.asarray(g["m_ptb"], np.float32).ravel().tobytes())
    if ikind == 2:
        uv_rot = int(g.get("r_uv_rot", 0))
        b = struct.pack("<BB3fB", g["r_ax"], g["r_N"], g["r_cx"], g["r_cy"], g["r_cz"], uv_rot)
        if uv_rot:
            b += struct.pack("<ffb", g["r_uc"], g["r_vc"], g["r_usign"])
        return b
    return b""


def _append_chunk_streams(blob: bytearray, chunks: list[dict]) -> None:
    S = defaultdict(list)
    for g in chunks:
        S["op"].append(g["op"]); S["ex"].append(g["ex"])
        S["px"].append(_zz(g["p_res"][:, 0])); S["py"].append(_zz(g["p_res"][:, 1])); S["pz"].append(_zz(g["p_res"][:, 2]))
        S["nb"].append(g["nb"]); S["nrx"].append(_zz(g["nrx"])); S["nry"].append(_zz(g["nry"]))
        S["ub"].append(g["ub"]); S["uru"].append(_zz(g["uru"])); S["urv"].append(_zz(g["urv"]))

    def _cat(k, dt):
        return np.concatenate(S[k]) if S[k] else np.zeros(0, dt)

    blob += _cat("op", np.uint8).tobytes()
    blob += _compact_stream(_cat("ex", np.uint32))
    for k in ("px", "py", "pz"):
        blob += _compact_stream(_cat(k, np.uint64))
    nb_a = _cat("nb", np.uint8)
    blob += np.packbits(nb_a).tobytes() if len(nb_a) else b""
    blob += _compact_stream(_cat("nrx", np.uint64))
    blob += _compact_stream(_cat("nry", np.uint64))
    ub_a = _cat("ub", np.uint8)
    blob += np.packbits(ub_a).tobytes() if len(ub_a) else b""
    blob += _compact_stream(_cat("uru", np.uint64))
    blob += _compact_stream(_cat("urv", np.uint64))


def _lzma_alone(raw: bytes, lc: int | None = None, pb: int | None = None) -> bytes:
    flt = {"id": lzma.FILTER_LZMA1, "preset": 9 | lzma.PRESET_EXTREME,
           "dict_size": min(1 << 24, max(4096, len(raw))) if lc is not None else (1 << 24)}
    if lc is not None:
        flt["lc"] = lc
    if pb is not None:
        flt["pb"] = pb
    comp = bytearray(lzma.compress(raw, format=lzma.FORMAT_ALONE, filters=[flt]))
    comp[5:13] = struct.pack("<Q", len(raw))
    return bytes(comp)


def _pack_parts_v9(blob: bytes, part_bytes: int) -> bytes:
    if not blob:
        return b"\x00"
    parts = [_lzma_alone(blob[i:i + part_bytes], lc=4, pb=0) for i in range(0, len(blob), part_bytes)]
    if len(parts) > 255:
        raise ValueError("GMOS v9: %d parts" % len(parts))
    return bytes([len(parts)]) + b"".join(struct.pack("<I", len(p)) + p for p in parts)


def pack(blob: bytes, version: int = VERSION) -> bytes:
    """Pack a raw blob into a GMOS container (legacy v6/v7/v8, v9, or v10 with empty def/alt/lod1)."""
    if version == 10:
        main_p = _pack_parts_v9(blob, PART_BYTES)
        return b"GMOS" + bytes([10]) + struct.pack("<4IH", 0, 23, 0, 0, 0) + main_p
    if version == 9:
        return b"GMOS" + bytes([9, 0]) + _pack_parts_v9(blob, PART_BYTES)
    if version < 8 or len(blob) <= PART_BYTES:
        return b"GMOS" + bytes([min(version, 7)]) + _lzma_alone(blob)
    parts = [_lzma_alone(blob[i:i + PART_BYTES]) for i in range(0, len(blob), PART_BYTES)]
    if len(parts) > 255:
        raise ValueError("GMOS v8: %d parts" % len(parts))
    return (b"GMOS" + bytes([8, len(parts)])
            + b"".join(struct.pack("<I", len(p)) + p for p in parts))


def _geom_boundary_locks(P_local: np.ndarray, lt: np.ndarray, pos_eps: float = 1.0 / 256.0) -> np.ndarray:
    """Return a uint8 vertex_lock mask locking true geometric open-boundary & non-manifold seam
    vertices (welded by 3D position) while letting interior UV/smooth-group seams simplify cleanly.
    Prevents sawtooth notches, wheel-arch gaps, and panel splits along trunk/door/pillar edges."""
    nV = len(P_local)
    if nV == 0 or len(lt) == 0:
        return np.zeros(nV, np.uint8)
    Pq = np.round(P_local / pos_eps).astype(np.int64)
    _, w_of_v = np.unique(Pq, axis=0, return_inverse=True)
    Tw = w_of_v[lt]
    edges = np.concatenate([
        np.sort(Tw[:, [0, 1]], axis=1),
        np.sort(Tw[:, [1, 2]], axis=1),
        np.sort(Tw[:, [2, 0]], axis=1),
    ], axis=0)
    edges = edges[edges[:, 0] != edges[:, 1]]
    if len(edges) == 0:
        return np.zeros(nV, np.uint8)
    nW = int(w_of_v.max()) + 1
    keys = edges[:, 0].astype(np.int64) * nW + edges[:, 1].astype(np.int64)
    ukeys, cnts = np.unique(keys, return_counts=True)
    bnd = ukeys[cnts != 2]
    locked_w = np.zeros(nW, dtype=np.uint8)
    if len(bnd):
        locked_w[bnd // nW] = 1
        locked_w[bnd % nW] = 1
    return locked_w[w_of_v]


_LOD1_EXT_GUARD_RE = re.compile(
    r"(?:^|[/_\-])("
    r"ext|exterior|glass|window|windshield|mirror|light|lamp|headlight|taillight|"
    r"cloth|ceiling|headliner|roof|livery|polizei|police|cop|decal|plate|badge|emblem|tire|tyre|rim"
    r")(?:$|[/_\-\d])",
    re.I,
)
_LOD1_HIDDEN_RE = re.compile(
    r"(?:^|[/_\-])("
    r"interior|int|interieur|cockpit|cabin|salon|dash|dashboard|gauges?|dials?|speedo|tacho|clocks?|"
    r"seats?|sitz|leather|alcantara|stitch|fabric|carpet|floor|pedal|pedals|steer|steering|shifter|console|"
    r"engine|motor|radiator|intercooler|exhaust|muffler|manifold|"
    r"underbody|undercarriage|unterboden|under_grill|chassis|susp|suspension|federung|axle|"
    r"brake|caliper|rotor|brakedisk|trunk_details|trunk_int|w123_niz"
    r")(?:$|[/_\-\d])",
    re.I,
)


def _is_hidden_lod1_slot(mat_path: str) -> bool:
    """Return True only for unambiguous interior/engine/undercarriage material slots (never exterior bodywork,
    windows, lights, trim, or roof headliners). Lets LOD1 shrink hidden cold-decode geometry without touching
    a single exterior pixel."""
    cand = (mat_path or "").split("|", 1)[0].replace("\\", "/").lower()
    leaf = cand.rsplit("/", 1)[-1]
    if not leaf or _LOD1_EXT_GUARD_RE.search(leaf):
        return False
    return bool(_LOD1_HIDDEN_RE.search(leaf))


def _build_lod1_blob(P: np.ndarray, N: np.ndarray, U: np.ndarray, ox: np.ndarray, oy: np.ndarray,
                     bone: np.ndarray, bones: list[dict], raw_mdl: bytes, paths: list[str], skins: list,
                     meshes: list, slots: list[int], uv_free: list[bool]) -> bytes:
    """Build a self-contained high-fidelity 1-bone rigid LOD1 blob: all m==0 geometry collapsed
    onto root_bone so each material slot draws in a single IMesh/push at >550u distance.
    Uses welded geometric-boundary vertex locking + tight ERROR_ABSOLUTE (0.20u, NEVER PRUNE)
    so roofs, trim, wheel arches, trunk seams, and curved hoods match LOD0 cleanly with zero
    sawtooth tears, zero deleted panels, and zero interior poke-through.
    Runtime REVISION 10+ automatically falls back to multi-bone LOD0 whenever an entity opens an
    exterior pose (doors/hood/trunk/turret) or manipulates non-root bones."""
    from model_screen import meshopt
    from . import coarse

    bone_tris: dict[int, int] = defaultdict(int)
    m0_total = 0
    for mi, (key, st, _cnt, t) in enumerate(meshes):
        _b, m_id, _k = key
        if m_id != 0 or not len(t):
            continue
        T = np.asarray(t, np.int64) + st
        m0_total += len(T)
        tb = bone[T[:, 0]]
        for bb in np.unique(tb):
            bone_tris[int(bb)] += int((tb == bb).sum())

    if m0_total < LOD1_MIN_TRIS:
        return b""
    # Single-bone props/wheels below 24k tris gain zero bone-collapse draw calls from LOD1 -> keep full LOD0
    if len(bone_tris) <= 1 and m0_total < LOD1_SINGLE_BONE_MIN_TRIS:
        return b""

    # Map each bone to its own independent skeleton root (parent == -1) so multi-root models
    # (e.g. Car + root with distinct rest/idle transforms on W123, Countach, Touareg) never shift
    # or detach parts when collapsed for LOD1! Tiny (<32 tri) orphan roots (e.g. digital clock
    # digits) merge into the major root with the closest pose-to-bone matrix.
    numbones, boneindex = struct.unpack_from("<ii", raw_mdl, 156)
    parents = [struct.unpack_from("<ii", raw_mdl, boneindex + i * 216)[1] for i in range(numbones)]

    def _root_of(b: int) -> int:
        seen = set()
        while 0 <= b < len(parents) and parents[b] >= 0 and b not in seen:
            seen.add(b)
            b = parents[b]
        return b if 0 <= b < len(bones) else 0

    root_tris: dict[int, int] = defaultdict(int)
    for bb, cnt in bone_tris.items():
        root_tris[_root_of(bb)] += cnt
    primary_root = max(root_tris, key=root_tris.get) if root_tris else 0
    major_roots = [r for r, c in root_tris.items() if c >= 32] or [primary_root]
    root_map: dict[int, int] = {}
    for r in root_tris:
        if r in major_roots:
            root_map[r] = r
        else:
            ptb_r = bones[r]["ptb"]
            root_map[r] = min(major_roots, key=lambda mr: float(np.abs(bones[mr]["ptb"] - ptb_r).max()))

    slot_uvf = {slots[mi]: uv_free[mi] for mi in range(len(meshes))}
    buckets: dict[tuple[int, int], list[np.ndarray]] = defaultdict(list)
    for mi, (key, st, _cnt, t) in enumerate(meshes):
        _b, m_id, _k = key
        if m_id != 0 or not len(t):
            continue
        T = np.asarray(t, np.int64) + st
        sl = slots[mi]
        if len(major_roots) == 1:
            buckets[(major_roots[0], sl)].append(T)
        else:
            tb = bone[T[:, 0]]
            for bb in np.unique(tb):
                rb = root_map[_root_of(int(bb))]
                buckets[(rb, sl)].append(T[tb == bb])

    target_total = min(LOD1_MAX_TRIS, max(LOD1_MIN_TARGET, int(round(m0_total * LOD1_TARGET_RATIO))))
    ratio = target_total / max(1, m0_total)
    lib = coarse._lib()
    wts_ext = np.array([0.4, 0.4, 0.4, 0.4, 0.4], np.float32)
    wts_hid = np.array([0.15, 0.15, 0.15, 0.15, 0.15], np.float32)

    Pq_l1 = np.round(P / LOD1_POS_Q).astype(np.int32)
    Uq_l1 = np.round(U / LOD1_UV_Q).astype(np.int32)

    chunks = []
    for (rb, sl), tlist in sorted(buckets.items()):
        T = np.concatenate(tlist) if len(tlist) > 1 else tlist[0]
        if len(T) > LOD1_MIN_SLOT_TRIS:
            verts = np.unique(T)
            lt = np.searchsorted(verts, T)
            P32 = np.ascontiguousarray(P[verts], np.float32)
            A32 = np.ascontiguousarray(np.c_[N[verts], U[verts]], np.float32)
            idx = np.ascontiguousarray(lt, np.uint32).ravel()
            dest = np.zeros_like(idx)
            err = ctypes.c_float(0)
            mat_name = paths[sl] if sl < len(paths) else ""
            if _is_hidden_lod1_slot(mat_name):
                tgt = max(LOD1_MIN_SLOT_TRIS, int(round(len(T) * min(ratio, LOD1_HIDDEN_TARGET_RATIO)))) * 3
                nidx = lib.meshopt_simplifyWithAttributes(
                    coarse._ptr(dest, ctypes.c_uint), coarse._ptr(idx, ctypes.c_uint), len(idx),
                    coarse._ptr(P32, ctypes.c_float), len(P32), 12,
                    coarse._ptr(A32, ctypes.c_float), 20, coarse._ptr(wts_hid, ctypes.c_float), 5,
                    None,
                    tgt, LOD1_HIDDEN_ABS_ERROR, meshopt.ERROR_ABSOLUTE, ctypes.byref(err),
                )
            else:
                locks = np.ascontiguousarray(_geom_boundary_locks(P[verts], lt), np.uint8)
                tgt = max(LOD1_MIN_SLOT_TRIS, int(round(len(T) * ratio))) * 3
                nidx = lib.meshopt_simplifyWithAttributes(
                    coarse._ptr(dest, ctypes.c_uint), coarse._ptr(idx, ctypes.c_uint), len(idx),
                    coarse._ptr(P32, ctypes.c_float), len(P32), 12,
                    coarse._ptr(A32, ctypes.c_float), 20, coarse._ptr(wts_ext, ctypes.c_float), 5,
                    locks.ctypes.data_as(ctypes.POINTER(ctypes.c_ubyte)),
                    tgt, LOD1_ABS_ERROR, meshopt.ERROR_ABSOLUTE, ctypes.byref(err),
                )
            r = dest[:nidx].reshape(-1, 3).astype(np.int64)
            T_s = verts[r] if len(r) else T
        else:
            T_s = T
        uvf = slot_uvf.get(sl, False)
        g_e = _encode_group_cpp(Pq_l1, ox, oy, Uq_l1, T_s, LOD1_POS_Q, uvf, deadzone=LOD1_DEADZONE)
        if g_e is None:
            continue
        # bit 0 (has_tan) = 0 on LOD1: skips tangent rebuild at >550u distance (uses unit orthogonal tangent)
        fl = (2 if uvf else 0) | ((g_e["norm_mode"] & 3) << 2)
        g_e.update(b=ALWAYS_VISIBLE_BP, m=0, slot=sl, bone=rb, flags=fl, uv_q=LOD1_UV_Q,
                   ptb=bones[rb]["ptb"], ikind=0)
        chunks.append(g_e)

    if not chunks:
        return b""

    # Exact main_blob header layout (n_ext=0, n_refs=0) so runtime.lua reuses V9.parse_main_header directly!
    lb = bytearray(raw_mdl[92:104])
    lb += struct.pack("<f", LOD1_POS_Q)
    lb += struct.pack("<I", len(paths))
    for p in paths:
        lb += p.encode("latin-1") + b"\0"
    nfam, nref = len(skins), (len(skins[0]) if skins else 0)
    lb += struct.pack("<II", nfam, nref)
    for fam in skins:
        lb += struct.pack(f"<{nref}H", *fam)
    lb += struct.pack("<II", 0, 0)  # n_ext=0, n_refs=0
    lb += struct.pack("<I", len(chunks))
    for g in chunks:
        lb += struct.pack("<4HBf8I", g["b"], g["m"], g["slot"], g["bone"], g["flags"], g["uv_q"],
                          g["nT"], g["nP"], g["nFans"], g["nUVFans"],
                          len(g["op"]), len(g["ex"]), len(g["nb"]), len(g["ub"]))
        lb += np.asarray(g["ptb"], np.float32).ravel().tobytes()
    _append_chunk_streams(lb, chunks)
    return bytes(lb)


def _encode_v9(mdl: Path, resolver, meshes_tris: dict | None = None,
               pool_plan: dict | None = None, deadzone: int = 0, version: int = 10) -> bytes:
    from model_screen.simplify import components

    is_v10 = (version >= 10)
    f, has_tan, bone, _nb, _w = vvd_records(mdl)
    raw_mdl = mdl.read_bytes()
    bones = read_bones(raw_mdl)
    paths = material_paths(mdl, resolver)
    meshes, slots, uv_free, texs, mesh_uv_qs, skins, bodyparts = _merged_meshes(
        mdl, resolver, merge_single_bp=is_v10, meshes_tris=meshes_tris)
    slot_tan = _slot_needs_tangents(mdl, resolver) if is_v10 else {}

    def _want_tan(sl: int) -> bool:
        if not has_tan:
            return False
        return slot_tan.get(sl, True) if is_v10 else True

    P, N, U = f[:, 0:3], f[:, 3:6], f[:, 6:8]
    ox, oy, Nc_a = _normals_to_oct(N)

    # Adaptive POS_Q: 1/32 (0.36mm RMS) on >=30u models (cars), 1/64 (0.18mm RMS) on small props/wheels
    all_pts_idx = [np.asarray(t, np.int64).ravel() + st for _, st, _, t in meshes if len(t)]
    if all_pts_idx:
        used_p = P[np.unique(np.concatenate(all_pts_idx))]
        extent = float((used_p.max(0) - used_p.min(0)).max())
    else:
        extent = 0.0
    pos_q = POS_Q_ADAPTIVE if extent >= ADAPTIVE_MIN_EXTENT else POS_Q
    Pq = np.round(P / pos_q).astype(np.int32)
    Pq64 = np.round(P / POS_Q).astype(np.int64)
    Uq4k = np.round(U / UV_Q).astype(np.int64)

    # Build compact LOD1 from full m==0 geometry (v10 only, skipped on small models & custom meshes_tris)
    lod1_blob = b""
    if is_v10 and meshes_tris is None:
        lod1_blob = _build_lod1_blob(P, N, U, ox, oy, bone, bones, raw_mdl, paths, skins,
                                     meshes, slots, uv_free)

    own_cross = pool_plan.get("own_cross", {}) if pool_plan else {}
    own_local = pool_plan.get("own_local", {}) if pool_plan else {}
    ext_cross = pool_plan.get("ext_cross", {}) if pool_plan else {}
    auto_intra = (pool_plan is None and meshes_tris is None)

    rem_meshes = []
    # Raw ref entries keep owner stream path directly (resolved per-section for m==0 vs m>0 in v10)
    refs_raw: list[tuple] = []  # (b, m, slot, bone, rflags, o_spath_or_None, def_id, dx, dy, dz, ptb)
    def_sources: dict[int, tuple] = {}  # def_id -> (ct, cmin, mi)
    def_needs_tan: dict[int, bool] = {}

    if auto_intra:
        counts_l: dict[str, int] = defaultdict(int)
        for _hc, hl, _nt in extract_components(mdl, resolver):
            counts_l[hl] += 1
        own_local = {hl: i for i, (hl, c) in enumerate(sorted(counts_l.items())) if c >= 2}

    want_any_pool = bool(own_cross or own_local or ext_cross)

    for mi, (key, st, cnt, t) in enumerate(meshes):
        if not len(t):
            rem_meshes.append((key, st, cnt, np.zeros((0, 3), np.int64)))
            continue
        T = np.asarray(t, np.int64) + st
        if not want_any_pool:
            rem_meshes.append((key, st, cnt, T - st))
            continue

        u, inv = np.unique(T, return_inverse=True)
        Tl = inv.reshape(-1, 3)
        Pu, w_of_v = np.unique(Pq64[u], axis=0, return_inverse=True)
        Tw = w_of_v[Tl]
        edges = np.concatenate([Tw[:, [0, 1]], Tw[:, [1, 2]], Tw[:, [2, 0]]])
        lab = components(len(Pu), edges)
        tlab = lab[Tw[:, 0]]
        order = np.argsort(tlab, kind="stable")
        bounds = np.flatnonzero(np.r_[True, tlab[order][1:] != tlab[order][:-1], True])
        mat_name = (paths[slots[mi]] if slots[mi] < len(paths) else "").lower().encode("latin-1", "ignore")
        b_id, m_id, _k = key
        sl_m = slots[mi]
        tan_m = _want_tan(sl_m)
        keep_parts = []
        for a, b2 in zip(bounds[:-1], bounds[1:]):
            ct = T[order[a:b2]]
            nt = len(ct)
            matched = False
            if nt >= POOL_MIN_TRIS and (bone[ct[:, 0]] == bone[ct[:, 1]]).all() and (bone[ct[:, 0]] == bone[ct[:, 2]]).all():
                cu = np.unique(ct)
                Cp = Pq64[cu]; Cn = Nc_a[cu]; Cu = Uq4k[cu]
                cmin = Cp.min(0)
                Cp0 = Cp - cmin
                ord1 = np.lexsort((Cu[:, 1], Cu[:, 0], Cn[:, 1], Cn[:, 0], Cp0[:, 2], Cp0[:, 1], Cp0[:, 0]))
                raw_h = Cp0[ord1].tobytes() + Cn[ord1].tobytes() + Cu[ord1].tobytes() + struct.pack("<I", nt)
                hl = hashlib.sha1(raw_h).hexdigest()[:16]
                hc = hashlib.sha1(raw_h + b"|" + mat_name).hexdigest()[:16]
                bb = int(bone[ct[0, 0]])
                off = cmin.astype(np.float64) * POS_Q
                rflags = 1 if tan_m else 0
                if hc in own_cross:
                    did = own_cross[hc]
                    if did not in def_sources:
                        def_sources[did] = (ct, cmin, mi)
                    def_needs_tan[did] = def_needs_tan.get(did, False) or tan_m
                    refs_raw.append((b_id, m_id, sl_m, bb, rflags, None, did, float(off[0]), float(off[1]), float(off[2]), bones[bb]["ptb"]))
                    matched = True
                elif hc in ext_cross:
                    o_spath, did = ext_cross[hc]
                    refs_raw.append((b_id, m_id, sl_m, bb, rflags, o_spath, did, float(off[0]), float(off[1]), float(off[2]), bones[bb]["ptb"]))
                    matched = True
                elif hl in own_local:
                    did = own_local[hl]
                    if did not in def_sources:
                        def_sources[did] = (ct, cmin, mi)
                    def_needs_tan[did] = def_needs_tan.get(did, False) or tan_m
                    refs_raw.append((b_id, m_id, sl_m, bb, rflags, None, did, float(off[0]), float(off[1]), float(off[2]), bones[bb]["ptb"]))
                    matched = True
            if not matched:
                keep_parts.append(ct)
        if keep_parts:
            rem_meshes.append((key, st, cnt, np.concatenate(keep_parts) - st))
        else:
            rem_meshes.append((key, st, cnt, np.zeros((0, 3), np.int64)))

    # Encode local def_blob (Part 0)
    def_blob = b""
    if def_sources:
        n_defs = max(def_sources) + 1
        def_chunks = []
        for did in range(n_defs):
            if did not in def_sources:
                def_chunks.append({"flags": 0, "uv_q": UV_Q, "nT": 0, "nP": 0, "nFans": 0, "nUVFans": 0,
                                   "norm_mode": 0, "ikind": 0,
                                   "op": np.zeros(0, np.uint8), "ex": np.zeros(0, np.uint32),
                                   "p_res": np.zeros((0, 3), np.int32), "nb": np.zeros(0, np.uint8),
                                   "nrx": np.zeros(0, np.int32), "nry": np.zeros(0, np.int32),
                                   "ub": np.zeros(0, np.uint8), "uru": np.zeros(0, np.int32), "urv": np.zeros(0, np.int32)})
                continue
            ct, cmin, mi = def_sources[did]
            P_rel = P - (cmin.astype(np.float64) * POS_Q)
            Pq_rel = np.round(P_rel / pos_q).astype(np.int32)
            uv_q_d = mesh_uv_qs[mi]
            Uq_d = np.round(U / uv_q_d).astype(np.int32)
            uvf_d = uv_free[mi]

            mir_meta = None
            ct_enc = ct
            if len(ct) >= 200:
                sub_m = [((0, 0, 0), 0, 0, ct)]
                mi_res = _detect_bilateral_mirror(P_rel, N, U, bone, sub_m, [uvf_d], [texs[mi]], resolver)
                if mi_res is not None:
                    ax_m, c_m, pm_d, rem_m = mi_res
                    unm_t, mir_list = pm_d[0]
                    if len(unm_t) == 0 and len(mir_list) == 1 and rem_m >= 0.4 * len(ct):
                        _lb, _rb, su, sv, tu, tv, l_tris = mir_list[0]
                        ct_enc = l_tris
                        mir_meta = dict(ikind=1, m_ax=ax_m, m_c=c_m, m_su=su, m_sv=sv, m_tu=tu, m_tv=tv)

            g_enc = _encode_group_cpp(Pq_rel, ox, oy, Uq_d, ct_enc, pos_q, uvf_d, deadzone=deadzone)
            if g_enc is None:
                g_enc = {"nT": 0, "nP": 0, "nFans": 0, "nUVFans": 0, "norm_mode": 0,
                         "op": np.zeros(0, np.uint8), "ex": np.zeros(0, np.uint32),
                         "p_res": np.zeros((0, 3), np.int32), "nb": np.zeros(0, np.uint8),
                         "nrx": np.zeros(0, np.int32), "nry": np.zeros(0, np.int32),
                         "ub": np.zeros(0, np.uint8), "uru": np.zeros(0, np.int32), "urv": np.zeros(0, np.int32)}
            ikind = 1 if mir_meta else 0
            d_tan = def_needs_tan.get(did, has_tan)
            fl = ((1 if d_tan else 0) | (2 if uvf_d else 0) | ((g_enc["norm_mode"] & 3) << 2) | (ikind << 4))
            g_enc["flags"] = fl
            g_enc["uv_q"] = uv_q_d
            g_enc["ikind"] = ikind
            if mir_meta:
                g_enc.update(mir_meta)
            def_chunks.append(g_enc)

        db = bytearray(struct.pack("<fI", pos_q, len(def_chunks)))
        for g in def_chunks:
            db += struct.pack("<Bf8I", g["flags"], g["uv_q"], g["nT"], g["nP"], g["nFans"], g["nUVFans"],
                              len(g["op"]), len(g["ex"]), len(g["nb"]), len(g["ub"]))
            db += _pack_inst_ext(g, is_def=True)
        _append_chunk_streams(db, def_chunks)
        def_blob = bytes(db)

    def _resolve_refs(raw_list: list[tuple]) -> tuple[list[str], list[tuple]]:
        ext_list: list[str] = []
        ext_map: dict[str, int] = {}
        out_r = []
        for b_id, m_id, sl, bb, rfl, o_sp, did, dx, dy, dz, ptb in sorted(raw_list, key=lambda r: (r[0], r[1], r[2], r[3])):
            if o_sp is None:
                ei = -1
            else:
                ei = ext_map.get(o_sp)
                if ei is None:
                    ei = len(ext_list)
                    ext_map[o_sp] = ei
                    ext_list.append(o_sp)
            out_r.append((b_id, m_id, sl, bb, rfl, ei, did, dx, dy, dz, ptb))
        return ext_list, out_r

    def _serialize_body(ext_l: list[str], refs_l: list[tuple], grps_l: list[dict], with_header: bool) -> bytes:
        mb = bytearray()
        if with_header:
            mb += raw_mdl[92:104]
            mb += struct.pack("<f", pos_q)
            mb += struct.pack("<I", len(paths))
            for p in paths:
                mb += p.encode("latin-1") + b"\0"
            nfam, nref = len(skins), (len(skins[0]) if skins else 0)
            mb += struct.pack("<II", nfam, nref)
            for fam in skins:
                mb += struct.pack(f"<{nref}H", *fam)
        mb += struct.pack("<I", len(ext_l))
        for ep in ext_l:
            mb += ep.encode("latin-1") + b"\0"
        mb += struct.pack("<I", len(refs_l))
        for b_id, m_id, sl, bb, rfl, ei, did, dx, dy, dz, ptb in refs_l:
            mb += struct.pack("<4HBhI3f", b_id, m_id, sl, bb, rfl, ei, did, dx, dy, dz)
            mb += np.asarray(ptb, np.float32).ravel().tobytes()
        grps_sorted = sorted(grps_l, key=lambda g: (g["b"], g["m"], g["slot"], g["bone"]))
        mb += struct.pack("<I", len(grps_sorted))
        for g in grps_sorted:
            mb += struct.pack("<4HBf8I", g["b"], g["m"], g["slot"], g["bone"], g["flags"], g["uv_q"],
                              g["nT"], g["nP"], g["nFans"], g["nUVFans"],
                              len(g["op"]), len(g["ex"]), len(g["nb"]), len(g["ub"]))
            mb += np.asarray(g["ptb"], np.float32).ravel().tobytes()
            mb += _pack_inst_ext(g, is_def=False)
        _append_chunk_streams(mb, grps_sorted)
        return bytes(mb)

    def _build_inline(mode: str):
        mir_info = rot_info = None
        if mode == "rot" and len(bones) == 1:
            rot_info = _detect_wheel_rot(P, N, U, rem_meshes, uv_free)
            if rot_info is None:
                return None
        elif mode == "mirror":
            mir_info = _detect_bilateral_mirror(P, N, U, bone, rem_meshes, uv_free, texs, resolver)
            if mir_info is None:
                return None

        groups = []
        for mi, (key, st, _cnt, t) in enumerate(rem_meshes):
            if not len(t):
                continue
            b_id, m_id, _k = key
            sl_m = slots[mi]
            uvf = uv_free[mi]
            uv_q_m = mesh_uv_qs[mi]
            tan_m = _want_tan(sl_m)
            Uq = np.round(U / uv_q_m).astype(np.int32)
            Tm = np.asarray(t, np.int64) + st

            def _emit_g(tri_sub, bb_id, ikind=0, ext_d=None):
                if not len(tri_sub):
                    return
                g_e = _encode_group_cpp(Pq, ox, oy, Uq, tri_sub, pos_q, uvf, deadzone=deadzone)
                if g_e is None:
                    return
                fl = ((1 if tan_m else 0) | (2 if uvf else 0) | ((g_e["norm_mode"] & 3) << 2) | (ikind << 4))
                g_e.update(b=b_id, m=m_id, slot=sl_m, bone=int(bb_id), flags=fl, uv_q=uv_q_m,
                           ptb=bones[int(bb_id)]["ptb"], ikind=ikind)
                if ext_d:
                    g_e.update(ext_d)
                groups.append(g_e)

            if rot_info is not None and mi in rot_info[3]:
                ax_r, ctr_r, Nfold, pm_r, _ = rot_info
                r_arr, seed_spec = pm_r[mi]
                if seed_spec is not None:
                    s_arr, uv_rot, uc, vc, usign = seed_spec
                    _emit_g(s_arr, 0, ikind=2, ext_d=dict(
                        r_ax=ax_r, r_N=Nfold, r_cx=ctr_r[0], r_cy=ctr_r[1], r_cz=ctr_r[2],
                        r_uv_rot=uv_rot, r_uc=uc, r_vc=vc, r_usign=usign,
                    ))
                if len(r_arr):
                    _emit_g(r_arr, 0, ikind=0)
            elif mir_info is not None and mi in mir_info[2]:
                ax_m, c_m, pm_m, _ = mir_info
                unm_t, mir_list = pm_m[mi]
                for lb, rb, su, sv, tu, tv, l_tris in mir_list:
                    _emit_g(l_tris, lb, ikind=1, ext_d=dict(
                        m_ax=ax_m, m_c=c_m, m_rb=rb, m_su=su, m_sv=sv, m_tu=tu, m_tv=tv,
                        m_ptb=bones[int(rb)]["ptb"],
                    ))
                if len(unm_t):
                    tb = bone[unm_t[:, 0]]
                    for bb in np.unique(tb):
                        _emit_g(unm_t[tb == bb], int(bb), ikind=0)
            else:
                tb = bone[Tm[:, 0]]
                for bb in np.unique(tb):
                    _emit_g(Tm[tb == bb], int(bb), ikind=0)

        saved = mir_info[3] if mir_info is not None else (rot_info[4] if rot_info is not None else 0)
        if not is_v10:
            ext_all, refs_all = _resolve_refs(refs_raw)
            return _serialize_body(ext_all, refs_all, groups, with_header=True), b"", saved

        # v10: separate m==0 (immediate boot) and m>0 (lazy on-demand bodygroups)
        refs_m0_raw = [r for r in refs_raw if r[1] == 0]
        refs_alt_raw = [r for r in refs_raw if r[1] > 0]
        grps_m0 = [g for g in groups if g["m"] == 0]
        grps_alt = [g for g in groups if g["m"] > 0]
        ext_m0, refs_m0 = _resolve_refs(refs_m0_raw)
        main_b = _serialize_body(ext_m0, refs_m0, grps_m0, with_header=True)
        if refs_alt_raw or grps_alt:
            ext_alt, refs_alt = _resolve_refs(refs_alt_raw)
            alt_b = _serialize_body(ext_alt, refs_alt, grps_alt, with_header=False)
        else:
            alt_b = b""
        return main_b, alt_b, saved

    p_bytes = V10_PART_BYTES if is_v10 else PART_BYTES
    d_bytes = V10_PART_BYTES if is_v10 else DEF_PART_BYTES

    def _pack_pair(main_b: bytes, alt_b: bytes) -> tuple[bytes, bytes]:
        return _pack_parts_v9(main_b, p_bytes), (_pack_parts_v9(alt_b, p_bytes) if alt_b else b"")

    rem_tris_tot = sum(len(t) for _, _, _, t in rem_meshes)
    best_pair = None
    if len(bones) == 1 and rem_tris_tot >= 200:
        mb_p, ab_p, _ = _build_inline("plain")
        best_pair = _pack_pair(mb_p, ab_p)
        res_rot = _build_inline("rot")
        if res_rot is not None:
            pair_r = _pack_pair(res_rot[0], res_rot[1])
            if len(pair_r[0]) + len(pair_r[1]) < len(best_pair[0]) + len(best_pair[1]):
                best_pair = pair_r
        else:
            res_mir = _build_inline("mirror")
            if res_mir is not None:
                pair_m = _pack_pair(res_mir[0], res_mir[1])
                if len(pair_m[0]) + len(pair_m[1]) < len(best_pair[0]) + len(best_pair[1]):
                    best_pair = pair_m
    elif rem_tris_tot >= 200:
        res_mir = _build_inline("mirror")
        if res_mir is not None:
            mb_m, ab_m, saved_m = res_mir
            pair_m = _pack_pair(mb_m, ab_m)
            if saved_m >= 0.20 * rem_tris_tot:
                best_pair = pair_m
            else:
                mb_p, ab_p, _ = _build_inline("plain")
                pair_p = _pack_pair(mb_p, ab_p)
                best_pair = pair_m if (len(pair_m[0]) + len(pair_m[1])) < (len(pair_p[0]) + len(pair_p[1])) else pair_p
        else:
            mb_p, ab_p, _ = _build_inline("plain")
            best_pair = _pack_pair(mb_p, ab_p)
    else:
        mb_p, ab_p, _ = _build_inline("plain")
        best_pair = _pack_pair(mb_p, ab_p)

    main_packed, alt_packed = best_pair
    def_packed = _pack_parts_v9(def_blob, d_bytes)
    if not is_v10:
        return b"GMOS" + bytes([9]) + def_packed + main_packed

    lod1_packed = _pack_parts_v9(lod1_blob, p_bytes) if lod1_blob else b""
    hdr_len = 5 + 18
    def_part_bytes = def_packed if def_blob else b""
    def_off = hdr_len if def_part_bytes else 0
    cur_off = hdr_len + len(def_part_bytes)
    main_off = cur_off
    cur_off += len(main_packed)
    alt_off = cur_off if alt_packed else 0
    cur_off += len(alt_packed)
    lod1_off = cur_off if lod1_packed else 0
    hdr = b"GMOS" + bytes([10]) + struct.pack("<4IH", def_off, main_off, alt_off, lod1_off, min(65535, len(bodyparts)))
    return hdr + def_part_bytes + main_packed + alt_packed + lod1_packed


def encode(mdl: Path, resolver, meshes_tris: dict | None = None, version: int = VERSION,
           pool_plan: dict | None = None, deadzone: int = 0) -> bytes:
    """GMOS bytes of a compiled model. Default version=10 (GMOS v10); versions 6/7/8/9 preserved for compatibility."""
    if version not in VERSIONS:
        raise ValueError("GMOS version %r" % version)
    if version in (9, 10):
        return _encode_v9(mdl, resolver, meshes_tris=meshes_tris, pool_plan=pool_plan,
                          deadzone=deadzone, version=version)

    from vvd_engine_exact import pack_ubyte4
    f, has_tan, bone, _nb, _w = vvd_records(mdl)
    _v, _n, _c, _textures, _cd, skins, bodyparts = _read_mdl(mdl)
    raw_mdl = mdl.read_bytes()
    bones = read_bones(raw_mdl)
    paths = material_paths(mdl, resolver)
    slots = [mat for _b, models in bodyparts for _m, _nv, _vi, ms in models for mat, _x, _y in ms]
    meshes = mesh_arrays(mdl)
    S = {k: [] for k in ("pref", "p", "nref", "n", "uvref", "uv", "idx")}
    groups = []
    for idx, (key, st, _cnt, t) in enumerate(meshes):
        if meshes_tris is not None:
            t = meshes_tris.get(key, np.zeros((0, 3), np.int64))
        if not len(t):
            continue
        T = np.asarray(t, np.int64) + st
        tb = bone[T[:, 0]]
        for bb in np.unique(tb):
            tri = T[tb == bb]
            ug = np.unique(tri)
            lt3 = np.searchsorted(ug, tri)
            strips = strips_for(lt3, len(ug))
            seq = np.concatenate(strips)
            uniq, first = np.unique(seq, return_index=True)
            order_local = uniq[np.argsort(first)]
            order = ug[order_local]
            remap = np.zeros(len(ug), np.int64)
            remap[order_local] = np.arange(len(order_local))
            lt = remap[seq]
            P = np.round(f[order, 0:3] / POS_Q).astype(np.int64)
            with np.errstate(invalid="ignore", divide="ignore"):
                cx, cy, _xb, _yb = pack_ubyte4(f[order, 3:6].astype(np.float32))
            N = np.stack([cx, cy], 1)
            N = np.where(np.isfinite(N), N, 192).astype(np.int64)
            UV = np.round(f[order, 6:8] / UV_Q).astype(np.int64)
            for name, A, delta in (("p", P, True), ("n", N, False), ("uv", UV, True)):
                r, new = _refs(A, delta)
                if delta and version >= 7:
                    new = _para_rows(A, r, lt, [len(x) for x in strips])
                S[name + "ref"].append(r)
                S[name].append(new)
            hwm = -1
            code = np.empty(len(lt), np.int64)
            for i, x in enumerate(lt.tolist()):
                if x == hwm + 1:
                    code[i] = 0
                    hwm += 1
                else:
                    code[i] = hwm + 1 - x
            S["idx"].append(code)
            b, m, _k = key
            groups.append((b, m, slots[idx], int(bb), 1 if has_tan else 0, len(order), [len(x) for x in strips],
                           bones[int(bb)]["ptb"]))
    blob = bytearray(raw_mdl[92:104])
    blob += struct.pack("<2f", POS_Q, UV_Q)
    blob += struct.pack("<I", len(paths))
    for p in paths:
        blob += p.encode("latin-1") + b"\0"
    nfam, nref = len(skins), (len(skins[0]) if skins else 0)
    blob += struct.pack("<II", nfam, nref)
    for fam in skins:
        blob += struct.pack(f"<{nref}H", *fam)
    blob += struct.pack("<I", len(groups))
    for b, m, slot, bb, fl, nv, chunk_lens, ptb in groups:
        blob += struct.pack("<4HBIH", b, m, slot, bb, fl, nv, len(chunk_lens))
        blob += struct.pack(f"<{len(chunk_lens)}I", *chunk_lens)
        blob += np.asarray(ptb, np.float32).ravel().tobytes()
    cat = {k: (np.concatenate(v) if v else np.zeros((0,), np.int64)) for k, v in S.items()}
    blob += struct.pack("<3I", len(cat["p"]), len(cat["n"]), len(cat["uv"]))
    blob += _planes(cat["pref"].astype(np.uint64))
    for j in range(3):
        blob += _planes(_zz(cat["p"][:, j]) if len(cat["p"]) else [])
    blob += _planes(cat["nref"].astype(np.uint64))
    for j in range(2):
        blob += _planes(cat["n"][:, j].astype(np.uint64) if len(cat["n"]) else [])
    blob += _planes(cat["uvref"].astype(np.uint64))
    for j in range(2):
        blob += _planes(_zz(cat["uv"][:, j]) if len(cat["uv"]) else [])
    blob += _planes(cat["idx"].astype(np.uint64))
    return pack(bytes(blob), version)


# ----------------------------------------------------------------------------- reference decoder

def unpack_ubyte4(cx: float, cy: float):
    zs = 1 if cx - 128 < 0 else 0
    ts = 1 if cy - 128 < 0 else 0
    ax, ay = abs(cx - 128) - zs, abs(cy - 128) - ts
    xs = 1 if ax - 64 < 0 else 0
    ys = 1 if ay - 64 < 0 else 0
    x, y = (abs(ax - 64) - xs) / 63, (abs(ay - 64) - ys) / 63
    z = 1 - x - y
    ln = (x * x + y * y + z * z) ** 0.5
    x, y, z = x / ln, y / ln, z / ln
    return (-x if xs else x), (-y if ys else y), (-z if zs else z), (-1 if ts else 1)


def predictor_places(C, lens):
    out = {}
    o = 0
    for ln in lens:
        for c in range(o, o + ln):
            v = int(C[c])
            if v not in out:
                if c - 3 >= o:
                    a, b, d = int(C[c - 1]), int(C[c - 2]), int(C[c - 3])
                    out[v] = (a, b, d) if a != b and b != d and a != d else None
                else:
                    out[v] = None
        o += ln
    return [out[i] for i in range(len(out))]


def decode(data: bytes, root: Path | None = None) -> dict:
    from .geometry import decode_v9_full, stream_blob
    if data[:4] == b"GMOS" and len(data) >= 6 and data[4] in (9, 10):
        from vvd_engine_exact import pack_ubyte4
        res = decode_v9_full(data, root=root, want_normals=True)
        for g in res["groups"]:
            Nn = g.get("normal")
            if Nn is not None and len(Nn):
                with np.errstate(invalid="ignore", divide="ignore"):
                    cx, cy, _, _ = pack_ubyte4(Nn.astype(np.float32))
                cx = np.where(np.isfinite(cx), cx, 192).astype(np.int64)
                cy = np.where(np.isfinite(cy), cy, 192).astype(np.int64)
                g["ncodes"] = np.stack([cx, cy], 1)
            else:
                g["ncodes"] = np.zeros((0, 2), np.int64)
        return res

    ver, blob = stream_blob(data)
    pos = 0

    def take(fmt):
        nonlocal pos
        v = struct.unpack_from(fmt, blob, pos)
        pos += struct.calcsize(fmt)
        return v

    illum = take("<3f")
    posq, uvq = take("<2f")
    (ntex,) = take("<I")
    mats = []
    for _ in range(ntex):
        e = blob.index(b"\0", pos)
        mats.append(blob[pos:e].decode("latin-1"))
        pos = e + 1
    nfam, nref = take("<II")
    skins = [list(take(f"<{nref}H")) for _ in range(nfam)]
    (ng,) = take("<I")
    groups = []
    for _ in range(ng):
        b, m, slot, bone, flags, nv, nch = take("<4HBIH")
        lens = list(take(f"<{nch}I"))
        ptb = take("<12f")
        groups.append(dict(b=b, m=m, slot=slot, bone=bone, flags=flags, nv=nv, lens=lens, ptb=ptb))
    np_, nn_, nu_ = take("<3I")
    nv_tot = sum(g["nv"] for g in groups)
    ni_tot = sum(sum(g["lens"]) for g in groups)

    def stream(count, signed=False):
        nonlocal pos
        (nb,) = take("<B")
        a = np.zeros(count, np.int64)
        for k in range(nb):
            a |= np.frombuffer(blob, np.uint8, count, pos + k * count).astype(np.int64) << (8 * k)
        pos += nb * count
        if signed:
            a = np.where(a % 2 == 0, a // 2, -(a + 1) // 2)
        return a

    pref, px, py, pz = stream(nv_tot), stream(np_, True), stream(np_, True), stream(np_, True)
    nref_, ncx, ncy = stream(nv_tot), stream(nn_), stream(nn_)
    uvref, uu, vv = stream(nv_tot), stream(nu_, True), stream(nu_, True)
    idx = stream(ni_tot)
    vb = ib = cp = cn = cu = 0
    for g in groups:
        nv = g["nv"]
        n3 = sum(g["lens"])
        C = np.zeros(n3, np.int64)
        hwm = -1
        for c in range(n3):
            code = idx[ib + c]
            if code == 0:
                hwm += 1
                C[c] = hwm
            else:
                C[c] = hwm + 1 - code
        para = predictor_places(C, g["lens"]) if ver >= 7 else [None] * nv
        X = np.zeros((nv, 3)); Nn = np.zeros((nv, 3)); U = np.zeros((nv, 2)); codes = np.zeros((nv, 2), np.int64)
        XI = np.zeros((nv, 3), np.int64); UI = np.zeros((nv, 2), np.int64)
        x = y = z = u = v = 0
        for i in range(nv):
            r = pref[vb + i]
            if r == 0:
                p3 = para[i]
                if p3 is not None:
                    x, y, z = (XI[p3[0]] + XI[p3[1]] - XI[p3[2]]).tolist()
                x += int(px[cp]); y += int(py[cp]); z += int(pz[cp]); cp += 1
                XI[i] = (x, y, z)
            else:
                XI[i] = XI[i - r]
            X[i] = XI[i] * posq
            r = nref_[vb + i]
            if r == 0:
                codes[i] = (ncx[cn], ncy[cn]); cn += 1
                Nn[i] = unpack_ubyte4(int(codes[i, 0]), int(codes[i, 1]))[:3]
            else:
                Nn[i] = Nn[i - r]; codes[i] = codes[i - r]
            r = uvref[vb + i]
            if r == 0:
                p3 = para[i]
                if p3 is not None:
                    u, v = (UI[p3[0]] + UI[p3[1]] - UI[p3[2]]).tolist()
                u += int(uu[cu]); v += int(vv[cu]); cu += 1
                UI[i] = (u, v)
            else:
                UI[i] = UI[i - r]
            U[i] = UI[i] * uvq
        tris, o = [], 0
        for ln in g["lens"]:
            for k in range(ln - 2):
                a, b2, c2 = C[o + k], C[o + k + 1], C[o + k + 2]
                if a != b2 and b2 != c2 and a != c2:
                    tris.append((a, b2, c2) if k % 2 == 0 else (b2, a, c2))
            o += ln
        g.update(pos=X, normal=Nn, uv=U, ncodes=codes, strip=C, tris=np.array(tris, np.int64).reshape(-1, 3))
        vb += nv
        ib += n3
    return dict(illum=illum, posq=posq, uvq=uvq, mats=mats, skins=skins, groups=groups)
