"""Coarse stand-in geometry of a streamed model: what the engine itself draws (RTT shadows, beyond the
stream distance, the first frames while a stream decodes, and everything if the runtime is off).

Silhouette-aware exterior-weighted stand-in (`v2_300`):
- Scores every (bodypart, choice, mesh) by surface area and outer-shell proximity so the triangle
  budget concentrates on large exterior panels (body shell, wheels, roof, hood) while collapsing
  hidden interior trim/bolts and non-default bodygroup choices (`m > 0`) to lean proxies.
- Every mesh that had triangles keeps at least one triangle so material slots, bounds, shadows, and
  bodygroup structure remain 100% engine-valid.
"""
from __future__ import annotations

import ctypes
from pathlib import Path

import numpy as np

from model_screen import meshopt
from model_screen.binary import mesh_arrays

DEFAULT_MAX_CAR_TRIS = 300
DEFAULT_ALT_BG_MAX = 2

_sloppy_ready = False


def _lib():
    global _sloppy_ready
    lib = meshopt._load()
    if not _sloppy_ready:
        u32p, f32p, u8p, sz = (ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_float),
                               ctypes.POINTER(ctypes.c_ubyte), ctypes.c_size_t)
        lib.meshopt_simplifySloppy.restype = sz
        lib.meshopt_simplifySloppy.argtypes = [u32p, u32p, sz, f32p, sz, sz, u8p, sz, ctypes.c_float, f32p]
        _sloppy_ready = True
    return lib


def _ptr(a, t):
    return a.ctypes.data_as(ctypes.POINTER(t))


def sloppy(tris: np.ndarray, pos: np.ndarray, target: int, error: float = 1.0) -> np.ndarray:
    lib = _lib()
    idx = np.ascontiguousarray(tris, np.uint32).ravel()
    P = np.ascontiguousarray(pos, np.float32)
    dest = np.zeros_like(idx)
    err = ctypes.c_float(0)
    n = lib.meshopt_simplifySloppy(_ptr(dest, ctypes.c_uint), _ptr(idx, ctypes.c_uint), len(idx),
                                   _ptr(P, ctypes.c_float), len(P), 12, None, max(3, target * 3), float(error),
                                   ctypes.byref(err))
    return dest[:n].reshape(-1, 3).astype(np.int64)


def _largest_tri(T: np.ndarray, P_all: np.ndarray, st: int) -> np.ndarray:
    Pm = P_all[T + st]
    areas = np.linalg.norm(np.cross(Pm[:, 1] - Pm[:, 0], Pm[:, 2] - Pm[:, 0]), axis=1)
    return T[[int(np.argmax(areas))]]


def coarse_tris(mdl: Path, ratio: float = 0.02, max_car_tris: int = DEFAULT_MAX_CAR_TRIS,
                alt_bg_max: int = DEFAULT_ALT_BG_MAX) -> dict:
    """{mesh key: (T,3) mesh-local record ids} for a silhouette-aware lean coarse stand-in."""
    raw = mdl.with_suffix(".vvd").read_bytes()
    n = int(np.frombuffer(raw, "<i4", 1, 16)[0])
    vstart = int(np.frombuffer(raw, "<i4", 1, 56)[0])
    V = np.frombuffer(raw, np.uint8, n * 48, vstart).reshape(n, 48)
    F = V[:, 16:48].copy().view(np.float32).reshape(n, 8)
    P_all = F[:, 0:3].astype(np.float64)
    bone = V[:, 12].astype(np.int64)
    lib = _lib()
    w = np.array([0.3, 0.3, 0.3, 0.1, 0.1], np.float32)

    meshes = mesh_arrays(mdl)
    m0_pts = [P_all[np.asarray(t, np.int64).ravel() + st] for (_b, m, _k), st, _, t in meshes if m == 0 and len(t)]
    if m0_pts:
        cat_p = np.concatenate(m0_pts)
        gmin, gmax = cat_p.min(0), cat_p.max(0)
        gext = np.maximum(gmax - gmin, 1e-3)
        gdiag = float(np.linalg.norm(gext))
    else:
        gmin, gmax, gext, gdiag = np.zeros(3), np.ones(3), np.ones(3), 1.0
    center = 0.5 * (gmin + gmax)

    mesh_info = []
    tot_ext_score = 0.0
    tot_orig_tris = 0
    for key, st, _cnt, t in meshes:
        if not len(t):
            mesh_info.append((key, st, np.zeros((0, 3), np.int64), 0.0))
            continue
        T = np.asarray(t, np.int64)
        tot_orig_tris += len(T)
        Pm = P_all[T + st]
        areas = 0.5 * np.linalg.norm(np.cross(Pm[:, 1] - Pm[:, 0], Pm[:, 2] - Pm[:, 0]), axis=1)
        area_sum = float(areas.sum())
        pts = Pm.reshape(-1, 3)
        diag_m = float(np.linalg.norm(pts.max(0) - pts.min(0)))
        rel_pos = np.abs((pts - center) / gext)
        outer_frac = float((rel_pos.max(1) > 0.32).mean())
        score = area_sum * (0.2 + outer_frac) * (1.0 if diag_m > 0.12 * gdiag else 0.15)
        mesh_info.append((key, st, T, score))
        if key[1] == 0:
            tot_ext_score += score

    # Scale total primary silhouette budget cleanly with model complexity (respecting ratio when smaller)
    if tot_orig_tris >= 40_000:
        budget = max_car_tris
    elif tot_orig_tris >= 3_000:
        budget = min(120, max(40, int(round(tot_orig_tris * min(0.01, max(0.002, ratio))))))
    else:
        budget = min(max_car_tris, max(16, int(round(tot_orig_tris * min(0.008, max(0.002, ratio))))))

    out = {}
    for key, st, T, score in mesh_info:
        if not len(T):
            out[key] = T
            continue
        _b, m, _k = key
        if m == 0:
            share = (score / tot_ext_score) if tot_ext_score > 0 else 0.0
            if share < 0.005:
                target_m = 1
            else:
                target_m = max(2, min(len(T), int(round(budget * share))))
        else:
            if tot_ext_score > 0 and score / tot_ext_score < 0.02:
                target_m = 1
            else:
                target_m = min(alt_bg_max, max(1, int(round(len(T) * 0.005))))

        if target_m <= 1 or len(T) <= 1:
            out[key] = _largest_tri(T, P_all, st)
            continue

        tb = bone[T[:, 0] + st]
        keep = []
        for bb in np.unique(tb):
            g = T[tb == bb]
            t_b = max(1, int(round(target_m * len(g) / len(T))))
            if t_b <= 1 or len(g) <= 2:
                keep.append(_largest_tri(g, P_all, st))
                continue
            verts = np.unique(g)
            lt = np.searchsorted(verts, g)
            P = np.ascontiguousarray(F[verts + st, 0:3], np.float32)
            A = np.ascontiguousarray(np.c_[F[verts + st, 3:6], F[verts + st, 6:8]], np.float32)
            idx = np.ascontiguousarray(lt, np.uint32).ravel()
            dest = np.zeros_like(idx)
            err = ctypes.c_float(0)
            nidx = lib.meshopt_simplifyWithAttributes(
                _ptr(dest, ctypes.c_uint), _ptr(idx, ctypes.c_uint), len(idx),
                _ptr(P, ctypes.c_float), len(P), 12,
                _ptr(A, ctypes.c_float), 20, _ptr(w, ctypes.c_float), 5,
                None, t_b * 3, 1.0, meshopt.PRUNE | meshopt.PERMISSIVE, ctypes.byref(err))
            r = dest[:nidx].reshape(-1, 3).astype(np.int64)
            if len(r) > max(4, t_b * 2):
                r2 = sloppy(lt, P, t_b)
                if len(r2):
                    r = r2
            if len(r):
                keep.append(verts[r])
        if not keep:
            keep.append(_largest_tri(T, P_all, st))
        out[key] = np.concatenate(keep)
    return out
