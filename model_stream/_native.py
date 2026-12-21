"""Loader and ctypes bindings for the GMOS v9 C++17 native engine.

Loads tools/models/gmos_v9_native.dll on Windows and tools/models/libgmos_v9_native.so on Linux.
Zero imports from model_screen or texlab so model_stream.geometry stays lightweight.
Resolves the library from GMOS_V9_LIB/GMOS_V9_DLL, PyInstaller _MEIPASS, and repo tools/models/.
"""
from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

import numpy as np

EXPECTED_ABI = 1
_DLL = None


def _lib_names(name: str) -> tuple[str, ...]:
    if sys.platform == "win32":
        return (name,)
    ext = ".dylib" if sys.platform == "darwin" else ".so"
    stem = name[:-4] if name.lower().endswith(".dll") else name
    if stem.endswith(ext):
        return (stem,)
    if stem.startswith("lib"):
        return (f"{stem}{ext}", f"{stem[3:]}{ext}")
    return (f"lib{stem}{ext}", f"{stem}{ext}")


def dll_path(name: str = "gmos_v9_native.dll") -> Path:
    env = os.environ.get("GMOS_V9_LIB") or os.environ.get("GMOS_V9_DLL")
    if env and Path(env).is_file():
        return Path(env)
    names = _lib_names(name)
    roots = []
    if getattr(sys, "frozen", False):
        roots.append(Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)))
        roots.append(Path(sys.executable).resolve().parent)
    repo = Path(__file__).resolve().parents[1]
    roots += [repo / "tools" / "models", repo]
    if sys.platform != "win32":
        roots.append(repo / "native" / "gmos_v9_cpp" / "build")
    for root in roots:
        for cand_name in names:
            for p in (root / cand_name, root / "tools" / "models" / cand_name):
                if p.is_file():
                    return p
    raise FileNotFoundError(f"{names[0]} not found (tools/models)")


def load_v9():
    global _DLL
    if _DLL is not None:
        return _DLL
    path = dll_path()
    lib = ctypes.CDLL(str(path))
    i32 = ctypes.c_int32
    f64 = ctypes.c_double
    i32p = ctypes.POINTER(ctypes.c_int32)
    u32p = ctypes.POINTER(ctypes.c_uint32)
    u8p = ctypes.POINTER(ctypes.c_uint8)
    f32p = ctypes.POINTER(ctypes.c_float)

    lib.gmos_v9_abi_version.restype = i32
    lib.gmos_v9_abi_version.argtypes = []
    abi = int(lib.gmos_v9_abi_version())
    if abi != EXPECTED_ABI:
        raise RuntimeError(f"{path.name} ABI mismatch: got {abi}, expected {EXPECTED_ABI}")

    lib.gmos_v9_encode_group.restype = ctypes.c_void_p
    lib.gmos_v9_encode_group.argtypes = [
        i32, i32p,
        i32, i32p, i32p, i32p, i32p,
        i32, i32p, i32p,
        f64, i32, i32,
    ]
    lib.gmos_v9_get_sizes.restype = None
    lib.gmos_v9_get_sizes.argtypes = [ctypes.c_void_p, i32p]
    lib.gmos_v9_copy_out.restype = None
    lib.gmos_v9_copy_out.argtypes = [
        ctypes.c_void_p, u8p, u32p, i32p, u8p, i32p, i32p, u8p, i32p, i32p,
    ]
    lib.gmos_v9_free.restype = None
    lib.gmos_v9_free.argtypes = [ctypes.c_void_p]

    lib.gmos_v9_decode_group.restype = ctypes.c_void_p
    lib.gmos_v9_decode_group.argtypes = [
        i32, i32, i32, i32,
        i32, i32, f64, f64,
        i32, u8p,
        i32, u32p,
        i32p, i32p, i32p,
        i32, u8p,
        i32p, i32p,
        i32, u8p,
        i32p, i32p,
        i32,
    ]
    lib.gmos_v9_decode_copy.restype = None
    lib.gmos_v9_decode_copy.argtypes = [ctypes.c_void_p, f32p, i32p, f32p, f32p]
    lib.gmos_v9_decode_free.restype = None
    lib.gmos_v9_decode_free.argtypes = [ctypes.c_void_p]

    _DLL = lib
    return lib


def decode_group_native(
    nT: int, nP: int, nF: int, nUF: int,
    norm_mode: int, uv_free: bool, pos_q: float, uv_q: float,
    op: np.ndarray, ex: np.ndarray,
    px_r: np.ndarray, py_r: np.ndarray, pz_r: np.ndarray,
    nb: np.ndarray, nrx: np.ndarray, nry: np.ndarray,
    ub: np.ndarray, uru: np.ndarray, urv: np.ndarray,
    want_normals: bool = False,
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None, np.ndarray]:
    """Decode one GMOS v9 chunk in C++17.
    Returns (pos (nP,3) f32, tris (nT,3) i64, nrm_corners (nT*3,3) f32 or None, uv_corners (nT*3,2) f32)."""
    if nT <= 0 or nP <= 0:
        z_p = np.zeros((0, 3), np.float32)
        z_t = np.zeros((0, 3), np.int64)
        z_n = np.zeros((0, 3), np.float32) if want_normals else None
        z_u = np.zeros((0, 2), np.float32)
        return z_p, z_t, z_n, z_u

    lib = load_v9()
    u8p = ctypes.POINTER(ctypes.c_uint8)
    u32p = ctypes.POINTER(ctypes.c_uint32)
    i32p = ctypes.POINTER(ctypes.c_int32)
    f32p = ctypes.POINTER(ctypes.c_float)

    op_c = np.ascontiguousarray(op, np.uint8)
    ex_c = np.ascontiguousarray(ex, np.uint32)
    px_c = np.ascontiguousarray(px_r, np.int32)
    py_c = np.ascontiguousarray(py_r, np.int32)
    pz_c = np.ascontiguousarray(pz_r, np.int32)
    nb_c = np.ascontiguousarray(nb, np.uint8)
    nrx_c = np.ascontiguousarray(nrx, np.int32)
    nry_c = np.ascontiguousarray(nry, np.int32)
    ub_c = np.ascontiguousarray(ub, np.uint8)
    uru_c = np.ascontiguousarray(uru, np.int32)
    urv_c = np.ascontiguousarray(urv, np.int32)

    def _p(arr, ptr_t):
        return arr.ctypes.data_as(ptr_t) if len(arr) else None

    h = lib.gmos_v9_decode_group(
        nT, nP, nF, nUF,
        int(norm_mode), 1 if uv_free else 0, float(pos_q), float(uv_q),
        len(op_c), _p(op_c, u8p),
        len(ex_c), _p(ex_c, u32p),
        _p(px_c, i32p), _p(py_c, i32p), _p(pz_c, i32p),
        len(nb_c), _p(nb_c, u8p),
        _p(nrx_c, i32p), _p(nry_c, i32p),
        len(ub_c), _p(ub_c, u8p),
        _p(uru_c, i32p), _p(urv_c, i32p),
        1 if want_normals else 0,
    )
    try:
        pos_out = np.empty((nP, 3), np.float32)
        tris_out = np.empty((nT, 3), np.int32)
        nrm_out = np.empty((nT * 3, 3), np.float32) if want_normals else None
        uv_out = np.empty((nT * 3, 2), np.float32)
        lib.gmos_v9_decode_copy(
            h,
            pos_out.ctypes.data_as(f32p),
            tris_out.ctypes.data_as(i32p),
            nrm_out.ctypes.data_as(f32p) if want_normals else None,
            uv_out.ctypes.data_as(f32p),
        )
    finally:
        lib.gmos_v9_decode_free(h)
    return pos_out, tris_out.astype(np.int64), nrm_out, uv_out
