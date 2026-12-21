"""C++17 AVX2/SSE2 native library loader for GMOT v3 (tools/textures/gmot_v3_native.dll).

Resolves the DLL from GMOT_V3_DLL, PyInstaller _MEIPASS, repo tools/textures/, or local build/.
Verifies ABI version == 1 and gracefully falls back to pure NumPy if absent.
"""
from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

import numpy as np

EXPECTED_ABI_VERSION = 1

_DLL = None
_LOADED = False


def _lib_names() -> tuple[str, ...]:
    if sys.platform == "win32":
        return ("gmot_v3_native.dll",)
    if sys.platform == "darwin":
        return ("libgmot_v3_native.dylib", "gmot_v3_native.dylib")
    return ("libgmot_v3_native.so", "gmot_v3_native.so")


def find_dll() -> Path | None:
    env = os.environ.get("GMOT_V3_DLL") or os.environ.get("GMOT_V3_LIB")
    if env and Path(env).is_file():
        return Path(env)
    names = _lib_names()
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
        for name in names:
            candidates += [
                meipass / "tools" / "textures" / name,
                meipass / name,
                Path(sys.executable).parent / "tools" / "textures" / name,
            ]
    repo = Path(__file__).resolve().parents[1]
    for name in names:
        candidates += [
            repo / "tools" / "textures" / name,
            repo / "native" / "gmot_v3_cpp" / "build" / name,
            repo / "native" / "gmot_v3_cpp" / "build" / "Release" / name,
        ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _load():
    global _DLL, _LOADED
    if _LOADED:
        return _DLL
    _LOADED = True
    path = find_dll()
    if path is None:
        return None
    try:
        dll = ctypes.CDLL(str(path))
        vp = ctypes.c_void_p
        ci = ctypes.c_int
        cf = ctypes.c_float
        cd = ctypes.c_double

        dll.gmot3_abi_version.argtypes = []
        dll.gmot3_abi_version.restype = ci
        if dll.gmot3_abi_version() != EXPECTED_ABI_VERSION:
            return None

        dll.gmot3_cpu_features.argtypes = []
        dll.gmot3_cpu_features.restype = ci

        dll.gmot3_set_force_scalar.argtypes = [ci]
        dll.gmot3_set_force_scalar.restype = None

        dll.gmot3_encode_intra8.argtypes = [vp, ci, ci, cf, ci, cd, vp, vp, vp]
        dll.gmot3_encode_intra8.restype = ci

        dll.gmot3_encode_resid8.argtypes = [vp, ci, ci, cf, ci, cd, vp, vp]
        dll.gmot3_encode_resid8.restype = ci

        dll.gmot3_deblock_8x8.argtypes = [vp, ci, ci, cf]
        dll.gmot3_deblock_8x8.restype = ci

        dll.gmot3_pack_plane.argtypes = [vp, vp, ci, ci, ci, vp, ci]
        dll.gmot3_pack_plane.restype = ci

        dll.gmot3_ssim_psnr_rgb.argtypes = [vp, vp, ci, ci, vp, vp]
        dll.gmot3_ssim_psnr_rgb.restype = ci

        dll.gmot3_ssim_psnr_plane.argtypes = [vp, vp, ci, ci, vp, vp]
        dll.gmot3_ssim_psnr_plane.restype = ci

        dll.gmot3_normal_error.argtypes = [vp, vp, vp, ci, ci, ci, vp, vp]
        dll.gmot3_normal_error.restype = ci

        _DLL = dll
    except OSError:
        _DLL = None
    return _DLL


def available() -> bool:
    return _load() is not None


def abi_version() -> int | None:
    dll = _load()
    return int(dll.gmot3_abi_version()) if dll is not None else None


def cpu_features() -> int:
    dll = _load()
    return int(dll.gmot3_cpu_features()) if dll is not None else 0


def set_force_scalar(force: bool) -> None:
    dll = _load()
    if dll is not None:
        dll.gmot3_set_force_scalar(1 if force else 0)


def encode_intra8(plane: np.ndarray, qstep: float, qmat_id: int, lam_scale: float = 0.25):
    dll = _load()
    if dll is None:
        return None
    h, w = plane.shape
    if (h & 7) != 0 or (w & 7) != 0:
        return None
    pl = np.ascontiguousarray(plane, dtype=np.float64)
    rec = np.empty((h, w), dtype=np.float64)
    modes = np.empty((h // 8, w // 8), dtype=np.uint8)
    qzz = np.empty((h // 8, w // 8, 64), dtype=np.int16)
    rc = dll.gmot3_encode_intra8(
        pl.ctypes.data, h, w, float(np.float32(qstep)), int(qmat_id), float(lam_scale),
        rec.ctypes.data, modes.ctypes.data, qzz.ctypes.data,
    )
    if rc != 0:
        return None
    return rec, modes, qzz


def encode_resid8(plane: np.ndarray, qstep: float, qmat_id: int, lam_scale: float = 0.25):
    dll = _load()
    if dll is None:
        return None
    h, w = plane.shape
    if (h & 7) != 0 or (w & 7) != 0:
        return None
    pl = np.ascontiguousarray(plane, dtype=np.float64)
    rec = np.empty((h, w), dtype=np.float64)
    qzz = np.empty((h // 8, w // 8, 64), dtype=np.int16)
    rc = dll.gmot3_encode_resid8(
        pl.ctypes.data, h, w, float(np.float32(qstep)), int(qmat_id), float(lam_scale),
        rec.ctypes.data, qzz.ctypes.data,
    )
    if rc != 0:
        return None
    return rec, qzz


def pack_plane(qzz: np.ndarray, modes: np.ndarray | None) -> bytes | None:
    dll = _load()
    if dll is None:
        return None
    bh, bw = qzz.shape[:2]
    q16 = np.ascontiguousarray(qzz, dtype=np.int16)
    has_modes = 1 if modes is not None else 0
    m8 = np.ascontiguousarray(modes, dtype=np.uint8) if modes is not None else None
    cap = max(4096, bh * bw * 128 + 1024)
    buf = np.empty(cap, dtype=np.uint8)
    n = dll.gmot3_pack_plane(
        q16.ctypes.data, m8.ctypes.data if m8 is not None else 0,
        bh, bw, has_modes, buf.ctypes.data, cap,
    )
    if n < 0:
        cap = -n + 64
        buf = np.empty(cap, dtype=np.uint8)
        n = dll.gmot3_pack_plane(
            q16.ctypes.data, m8.ctypes.data if m8 is not None else 0,
            bh, bw, has_modes, buf.ctypes.data, cap,
        )
    if n < 0:
        return None
    return bytes(buf[:n])


def ssim_psnr_rgb(ref_rgb: np.ndarray, rec_rgb: np.ndarray) -> tuple[float, float] | None:
    dll = _load()
    if dll is None or ref_rgb.shape != rec_rgb.shape or ref_rgb.ndim != 3 or ref_rgb.shape[2] != 3:
        return None
    h, w = ref_rgb.shape[:2]
    a = np.ascontiguousarray(ref_rgb, dtype=np.float64)
    b = np.ascontiguousarray(rec_rgb, dtype=np.float64)
    p, s = ctypes.c_double(), ctypes.c_double()
    if dll.gmot3_ssim_psnr_rgb(a.ctypes.data, b.ctypes.data, h, w, ctypes.byref(p), ctypes.byref(s)) != 0:
        return None
    return float(p.value), float(s.value)


def ssim_psnr_plane(ref_p: np.ndarray, rec_p: np.ndarray) -> tuple[float, float] | None:
    dll = _load()
    if dll is None or ref_p.shape != rec_p.shape or ref_p.ndim != 2:
        return None
    h, w = ref_p.shape[:2]
    a = np.ascontiguousarray(ref_p, dtype=np.float64)
    b = np.ascontiguousarray(rec_p, dtype=np.float64)
    p, s = ctypes.c_double(), ctypes.c_double()
    if dll.gmot3_ssim_psnr_plane(a.ctypes.data, b.ctypes.data, h, w, ctypes.byref(p), ctypes.byref(s)) != 0:
        return None
    return float(p.value), float(s.value)


def normal_error(ref_rgb: np.ndarray, rec_u: np.ndarray, rec_v: np.ndarray, full_oct: bool = False) -> tuple[float, float] | None:
    dll = _load()
    if dll is None:
        return None
    h, w = ref_rgb.shape[:2]
    a = np.ascontiguousarray(ref_rgb, dtype=np.float64)
    u = np.ascontiguousarray(rec_u, dtype=np.float64)
    v = np.ascontiguousarray(rec_v, dtype=np.float64)
    p, deg = ctypes.c_double(), ctypes.c_double()
    if dll.gmot3_normal_error(a.ctypes.data, u.ctypes.data, v.ctypes.data, h, w, 1 if full_oct else 0,
                              ctypes.byref(p), ctypes.byref(deg)) != 0:
        return None
    return float(p.value), float(deg.value)
