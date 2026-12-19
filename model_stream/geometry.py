"""Read the geometry of streamed models back (numpy + C++ native DLL only, no model_screen/texlab imports).

A streamed model's .mdl only holds the coarse stand-in mesh; what players see up close is the GMOS
stream. Tools that measure the model geometry (the texscreen texel density, for one) read it here.
Supports GMOS v6, v7, v8, and v9 (including bilateral mirror instancing, N-fold wheel rotational
instancing, and local/external shared component pool defs).
"""
from __future__ import annotations

import json
import lzma
import math
import re
import struct
from pathlib import Path

import numpy as np

VERSION = 10                      # = encoder.VERSION (checked by tests)
VERSIONS = (6, 7, 8, 9, 10)       # = encoder.VERSIONS
_MANIFEST_START = "util.JSONToTable([["
_MANIFEST_PATH_RE = re.compile(r'GMOS_PENDING_MANIFEST_PATH\s*=\s*"([^"]+)"')
_KNOWN_ROOTS: list[Path] = []


def _lzma_alone(part: bytes) -> bytes:
    d = bytearray(part)
    d[5:13] = b"\xff" * 8                          # Python's decoder wants "unknown size" + end mark
    return lzma.decompress(bytes(d), format=lzma.FORMAT_ALONE)


def _read_parts(data: bytes, pos: int) -> tuple[bytes, int]:
    nparts = data[pos]
    pos += 1
    parts = []
    for _ in range(nparts):
        (size,) = struct.unpack_from("<I", data, pos)
        parts.append(_lzma_alone(data[pos + 4:pos + 4 + size]))
        pos += 4 + size
    return b"".join(parts), pos


def stream_blobs_v10(data: bytes) -> tuple[bytes, bytes, bytes, bytes]:
    """Return (def_blob, main_blob, alt_blob, lod1_blob) of a GMOS v10 file."""
    if data[:4] != b"GMOS" or len(data) < 23 or data[4] != 10:
        raise ValueError("not a GMOS v10 stream")
    def_off, main_off, alt_off, lod1_off = struct.unpack_from("<4I", data, 5)
    def_blob = _read_parts(data, def_off)[0] if def_off else b""
    main_blob = _read_parts(data, main_off)[0] if main_off else b""
    alt_blob = _read_parts(data, alt_off)[0] if alt_off else b""
    lod1_blob = _read_parts(data, lod1_off)[0] if lod1_off else b""
    return def_blob, main_blob, alt_blob, lod1_blob


def stream_blobs_v9(data: bytes) -> tuple[bytes, bytes]:
    """Return (def_blob, main_blob) of a GMOS v9 or v10 file."""
    if data[:4] != b"GMOS" or len(data) < 7 or data[4] not in (9, 10):
        raise ValueError("not a GMOS v9/v10 stream")
    if data[4] == 10:
        def_blob, main_blob, _alt, _lod1 = stream_blobs_v10(data)
        return def_blob, main_blob
    def_blob, pos = _read_parts(data, 5)
    main_blob, pos = _read_parts(data, pos)
    if pos != len(data):
        raise ValueError("GMOS v9: %d bytes after the last part" % (len(data) - pos))
    return def_blob, main_blob


def stream_def_blob_v9(data: bytes) -> bytes:
    """Return ONLY def_blob of a GMOS v9 or v10 file (without decompressing main/alt/lod1!)."""
    if data[:4] != b"GMOS" or len(data) < 7 or data[4] not in (9, 10):
        raise ValueError("not a GMOS v9/v10 stream")
    if data[4] == 10:
        (def_off,) = struct.unpack_from("<I", data, 5)
        return _read_parts(data, def_off)[0] if def_off else b""
    def_blob, _ = _read_parts(data, 5)
    return def_blob


def stream_blob(data: bytes) -> tuple[int, bytes]:
    """(format, decompressed blob) of a GMOS file.
    Formats 6 and 7: one LZMA-alone blob after the 5-byte header.
    Format 8: the same blob cut in parts (u8 count, then per part u32 size + LZMA-alone).
    Formats 9 and 10: returns (ver, main_blob); use stream_blobs_v9 / stream_blobs_v10 for all sections."""
    if data[:4] != b"GMOS" or len(data) < 6 or data[4] not in VERSIONS:
        raise ValueError("not a GMOS v%s stream" % "/".join(map(str, VERSIONS)))
    ver = data[4]
    if ver in (9, 10):
        _, main_blob = stream_blobs_v9(data)
        return ver, main_blob
    if ver != 8:
        return ver, _lzma_alone(data[5:])
    blob, pos = _read_parts(data, 5)
    if pos != len(data):
        raise ValueError("GMOS v8: %d bytes after the last part" % (len(data) - pos))
    return ver, blob


def _para_places(C: np.ndarray, lens: np.ndarray, nv: int):
    _ids, first = np.unique(C, return_index=True)
    start = np.repeat(np.concatenate([[0], np.cumsum(lens)[:-1]]), lens)
    cc = np.maximum(first, 3)
    a, b, d = C[cc - 1], C[cc - 2], C[cc - 3]
    ok = (first - 3 >= start[first]) & (a != b) & (b != d) & (a != d)
    return ok[:nv], a[:nv], b[:nv], d[:nv]


def _resolve_v7(refs, cols, start, places):
    ok, a, b, d = (x.tolist() for x in places)
    n = len(refs)
    k = int((refs == 0).sum())
    res = [c[start:start + k].tolist() for c in cols]
    refl = refs.tolist()
    if len(cols) == 3:
        rx, ry, rz = res
        X, Y, Z = [0] * n, [0] * n, [0] * n
        x = y = z = j = 0
        for i in range(n):
            r = refl[i]
            if r:
                X[i], Y[i], Z[i] = X[i - r], Y[i - r], Z[i - r]
                continue
            if ok[i]:
                p, q, s = a[i], b[i], d[i]
                x, y, z = X[p] + X[q] - X[s], Y[p] + Y[q] - Y[s], Z[p] + Z[q] - Z[s]
            x += rx[j]; y += ry[j]; z += rz[j]; j += 1
            X[i], Y[i], Z[i] = x, y, z
        return np.array([X, Y, Z], np.int64).T.reshape(n, 3), start + k
    ru, rv = res
    U, V = [0] * n, [0] * n
    u = v = j = 0
    for i in range(n):
        r = refl[i]
        if r:
            U[i], V[i] = U[i - r], V[i - r]
            continue
        if ok[i]:
            p, q, s = a[i], b[i], d[i]
            u, v = U[p] + U[q] - U[s], V[p] + V[q] - V[s]
        u += ru[j]; v += rv[j]; j += 1
        U[i], V[i] = u, v
    return np.array([U, V], np.int64).T.reshape(n, 2), start + k


def read_manifests(addon_root: Path) -> dict[str, Path]:
    """{model path (lower case, 'models/...mdl'): stream file} of every gmo_stream runtime in the addon."""
    addon_root = Path(addon_root)
    if addon_root not in _KNOWN_ROOTS:
        _KNOWN_ROOTS.append(addon_root)
    out: dict[str, Path] = {}
    lua_dir = addon_root / "lua" / "autorun" / "client"
    if not lua_dir.is_dir():
        return out
    for lua in sorted(lua_dir.glob("gmo_stream_*.lua")):
        try:
            text = lua.read_text(encoding="utf-8", errors="replace")
            m_ext = _MANIFEST_PATH_RE.search(text)
            if m_ext:
                mp = addon_root / m_ext.group(1)
                if not mp.is_file():
                    continue
                manifest = json.loads(mp.read_text(encoding="utf-8", errors="replace"))
            else:
                a = text.index(_MANIFEST_START) + len(_MANIFEST_START)
                manifest = json.loads(text[a:text.index("]])", a)])
        except (OSError, ValueError):
            continue
        for model, stream in manifest.items():
            path = addon_root / stream
            if path.is_file():
                out[model.replace("\\", "/").lower()] = path
    return out


# ----------------------------------------------------------------------------- GMOS v9 binary parsing

def _read_compact(blob: bytes, pos: int, count: int, signed: bool) -> tuple[np.ndarray, int]:
    mode = blob[pos]
    pos += 1
    if mode == 0 or count == 0:
        return np.zeros(0, np.int32 if signed else np.uint32), pos
    vals = np.frombuffer(blob, np.uint8, count, pos).astype(np.int64)
    pos += count
    if mode == 2:
        (nov,) = struct.unpack_from("<I", blob, pos)
        pos += 4
        nb = blob[pos]
        pos += 1
        ov = np.zeros(nov, np.int64)
        for k in range(nb):
            ov |= np.frombuffer(blob, np.uint8, nov, pos + k * nov).astype(np.int64) << (8 * k)
        pos += nb * nov
        big = vals == 255
        vals[big] = 255 + ov
    if signed:
        vals = np.where((vals & 1) == 0, vals >> 1, -((vals + 1) >> 1))
        return vals.astype(np.int32), pos
    return vals.astype(np.uint32), pos


def _unpack_bits(blob: bytes, pos: int, nbits: int) -> tuple[np.ndarray, int]:
    if nbits <= 0:
        return np.zeros(0, np.uint8), pos
    nbytes = (nbits + 7) // 8
    raw = np.frombuffer(blob, np.uint8, nbytes, pos)
    bits = np.unpackbits(raw)[:nbits].copy()
    return bits, pos + nbytes


def _parse_chunk_streams(blob: bytes, pos: int, metas: list[dict], pos_q: float, want_normals: bool):
    from ._native import decode_group_native

    tot_op = sum(g["nop"] for g in metas)
    tot_ex = sum(g["nex"] for g in metas)
    tot_P = sum(g["nP"] for g in metas)
    tot_F = sum(g["nF"] for g in metas)
    tot_UF = sum(g["nUF"] for g in metas)
    tot_nb = sum(g["nnb"] for g in metas)
    tot_ub = sum(g["nub"] for g in metas)

    op_all = np.frombuffer(blob, np.uint8, tot_op, pos)
    pos += tot_op
    ex_all, pos = _read_compact(blob, pos, tot_ex, False)
    px_all, pos = _read_compact(blob, pos, tot_P, True)
    py_all, pos = _read_compact(blob, pos, tot_P, True)
    pz_all, pos = _read_compact(blob, pos, tot_P, True)
    nb_all, pos = _unpack_bits(blob, pos, tot_nb)
    nrx_all, pos = _read_compact(blob, pos, tot_F, True)
    nry_all, pos = _read_compact(blob, pos, tot_F, True)
    ub_all, pos = _unpack_bits(blob, pos, tot_ub)
    uru_all, pos = _read_compact(blob, pos, tot_UF, True)
    urv_all, pos = _read_compact(blob, pos, tot_UF, True)

    o_op = o_ex = o_p = o_nb = o_f = o_ub = o_uf = 0
    decoded = []
    for g in metas:
        op_s = op_all[o_op:o_op + g["nop"]]; o_op += g["nop"]
        ex_s = ex_all[o_ex:o_ex + g["nex"]]; o_ex += g["nex"]
        px_s = px_all[o_p:o_p + g["nP"]]
        py_s = py_all[o_p:o_p + g["nP"]]
        pz_s = pz_all[o_p:o_p + g["nP"]]; o_p += g["nP"]
        nb_s = nb_all[o_nb:o_nb + g["nnb"]]; o_nb += g["nnb"]
        nrx_s = nrx_all[o_f:o_f + g["nF"]]
        nry_s = nry_all[o_f:o_f + g["nF"]]; o_f += g["nF"]
        ub_s = ub_all[o_ub:o_ub + g["nub"]]; o_ub += g["nub"]
        uru_s = uru_all[o_uf:o_uf + g["nUF"]]
        urv_s = urv_all[o_uf:o_uf + g["nUF"]]; o_uf += g["nUF"]

        flags = g["flags"]
        uv_free = bool(flags & 2)
        norm_mode = (flags >> 2) & 3
        P_u, T_u, N_c, U_c = decode_group_native(
            g["nT"], g["nP"], g["nF"], g["nUF"],
            norm_mode, uv_free, pos_q, g["uv_q"],
            op_s, ex_s, px_s, py_s, pz_s,
            nb_s, nrx_s, nry_s, ub_s, uru_s, urv_s,
            want_normals=want_normals,
        )
        decoded.append((g, P_u, T_u, N_c, U_c))
    return decoded, pos


def _read_inst_ext(blob: bytes, pos: int, ikind: int, is_def: bool) -> tuple[dict, int]:
    ext = {}
    if ikind == 1:
        if is_def:
            ax, c, su, sv, tu, tv = struct.unpack_from("<Bfbbff", blob, pos)
            pos += struct.calcsize("<Bfbbff")
            ext.update(m_ax=ax, m_c=c, m_su=su, m_sv=sv, m_tu=tu, m_tv=tv)
        else:
            ax, c, rb, su, sv, tu, tv = struct.unpack_from("<BfHbbff", blob, pos)
            pos += struct.calcsize("<BfHbbff")
            m_ptb = struct.unpack_from("<12f", blob, pos)
            pos += 48
            ext.update(m_ax=ax, m_c=c, m_rb=rb, m_su=su, m_sv=sv, m_tu=tu, m_tv=tv, m_ptb=m_ptb)
    elif ikind == 2:
        ax, N, cx, cy, cz, uv_rot = struct.unpack_from("<BB3fB", blob, pos)
        pos += struct.calcsize("<BB3fB")
        ext.update(r_ax=ax, r_N=N, r_cx=cx, r_cy=cy, r_cz=cz, r_uv_rot=uv_rot)
        if uv_rot:
            uc, vc, usign = struct.unpack_from("<ffb", blob, pos)
            pos += struct.calcsize("<ffb")
            ext.update(r_uc=uc, r_vc=vc, r_usign=usign)
    return ext, pos


def _decode_def_blob(def_blob: bytes, want_normals: bool = False) -> list[tuple]:
    if not def_blob:
        return []
    pos = 0
    (pos_q, n_defs) = struct.unpack_from("<fI", def_blob, pos)
    pos += 8
    metas = []
    for _ in range(n_defs):
        flags, uv_q, nT, nP, nF, nUF, nop, nex, nnb, nub = struct.unpack_from("<Bf8I", def_blob, pos)
        pos += struct.calcsize("<Bf8I")
        ikind = (flags >> 4) & 3
        ext, pos = _read_inst_ext(def_blob, pos, ikind, is_def=True)
        g = dict(flags=flags, uv_q=uv_q, nT=nT, nP=nP, nF=nF, nUF=nUF,
                 nop=nop, nex=nex, nnb=nnb, nub=nub, ikind=ikind, **ext)
        metas.append(g)
    decoded, _ = _parse_chunk_streams(def_blob, pos, metas, pos_q, want_normals)
    return decoded


def _corner_group(b: int, m: int, slot: int, bone: int, ptb, flags: int,
                  P_u: np.ndarray, T_u: np.ndarray, N_c: np.ndarray | None, U_c: np.ndarray,
                  flip: bool = False) -> dict:
    nT = len(T_u)
    if nT == 0:
        d = dict(b=b, m=m, slot=slot, bone=bone, flags=flags, ptb=ptb,
                 pos=np.zeros((0, 3), np.float32), uv=np.zeros((0, 2), np.float32),
                 tris=np.zeros((0, 3), np.int64))
        if N_c is not None:
            d["normal"] = np.zeros((0, 3), np.float32)
        return d
    if flip:
        T_f = T_u[:, [0, 2, 1]]
        P_c = P_u[T_f.ravel()].astype(np.float32)
        U_f = U_c.reshape(nT, 3, 2)[:, [0, 2, 1], :].reshape(nT * 3, 2).astype(np.float32)
        N_f = N_c.reshape(nT, 3, 3)[:, [0, 2, 1], :].reshape(nT * 3, 3).astype(np.float32) if N_c is not None else None
    else:
        P_c = P_u[T_u.ravel()].astype(np.float32)
        U_f = U_c.astype(np.float32)
        N_f = N_c.astype(np.float32) if N_c is not None else None
    tris_c = np.arange(nT * 3, dtype=np.int64).reshape(nT, 3)
    d = dict(b=b, m=m, slot=slot, bone=bone, flags=flags, ptb=ptb, pos=P_c, uv=U_f, tris=tris_c)
    if N_f is not None:
        d["normal"] = N_f
    return d


def _expand_instances(g_meta: dict, P_u: np.ndarray, T_u: np.ndarray, N_c: np.ndarray | None, U_c: np.ndarray,
                      b: int, m: int, slot: int, bone: int, ptb, flags: int,
                      offset: tuple[float, float, float] | None = None) -> list[dict]:
    if offset is not None and len(P_u):
        P_base = (P_u.astype(np.float64) + np.asarray(offset, np.float64)[None, :]).astype(np.float32)
    else:
        P_base = P_u
    out = [_corner_group(b, m, slot, bone, ptb, flags, P_base, T_u, N_c, U_c, flip=False)]
    ikind = g_meta["ikind"]
    uv_free = bool(g_meta["flags"] & 2)
    if ikind == 1 and len(T_u):
        ax = g_meta["m_ax"]
        c_val = g_meta["m_c"] + (offset[ax] if offset is not None else 0.0)
        PM = P_base.copy()
        PM[:, ax] = np.float32(2.0 * c_val) - PM[:, ax]
        NM = None
        if N_c is not None:
            NM = N_c.copy()
            NM[:, ax] = -NM[:, ax]
        UM = U_c.copy()
        if not uv_free:
            su, sv, tu, tv = g_meta["m_su"], g_meta["m_sv"], g_meta["m_tu"], g_meta["m_tv"]
            if su != 1 or sv != 1 or tu != 0.0 or tv != 0.0:
                UM[:, 0] = su * UM[:, 0] + tu
                UM[:, 1] = sv * UM[:, 1] + tv
        rb = g_meta.get("m_rb", bone)
        mptb = g_meta.get("m_ptb", ptb)
        out.append(_corner_group(b, m, slot, rb, mptb, flags, PM, T_u, NM, UM, flip=True))
    elif ikind == 2 and len(T_u):
        ax = g_meta["r_ax"]
        Nfold = g_meta["r_N"]
        cx0, cy0, cz0 = g_meta["r_cx"], g_meta["r_cy"], g_meta["r_cz"]
        if offset is not None:
            cx0 += offset[0]; cy0 += offset[1]; cz0 += offset[2]
        uv_rot = g_meta.get("r_uv_rot", 0)
        uc, vc, usign = g_meta.get("r_uc", 0.0), g_meta.get("r_vc", 0.0), g_meta.get("r_usign", 1)
        u_ax, v_ax = [i for i in range(3) if i != ax]
        ctr = np.array([cx0, cy0, cz0], np.float64)
        P64 = P_base.astype(np.float64)
        for step in range(1, Nfold):
            ang = 2.0 * math.pi * step / Nfold
            ca, sa = math.cos(ang), math.sin(ang)
            PR = P64.copy()
            du = P64[:, u_ax] - ctr[u_ax]
            dv = P64[:, v_ax] - ctr[v_ax]
            PR[:, u_ax] = ctr[u_ax] + ca * du - sa * dv
            PR[:, v_ax] = ctr[v_ax] + sa * du + ca * dv
            NR = None
            if N_c is not None:
                NR = N_c.copy()
                nu, nv = N_c[:, u_ax].copy(), N_c[:, v_ax].copy()
                NR[:, u_ax] = ca * nu - sa * nv
                NR[:, v_ax] = sa * nu + ca * nv
            UR = U_c.copy()
            if uv_rot and not uv_free:
                ua = usign * ang
                cua, sua = math.cos(ua), math.sin(ua)
                u0 = U_c[:, 0] - uc
                v0 = U_c[:, 1] - vc
                UR[:, 0] = uc + cua * u0 - sua * v0
                UR[:, 1] = vc + sua * u0 + cua * v0
            out.append(_corner_group(b, m, slot, bone, ptb, flags, PR.astype(np.float32), T_u, NR, UR, flip=False))
    return out


def _decode_body_section(blob: bytes, pos: int, pos_q: float, local_defs: list,
                         root: Path | None, want_normals: bool) -> tuple[list[str], list[dict]]:
    """Decode (ext_streams + refs + metas + chunk_streams) from either main_blob or alt_blob."""
    def take(fmt):
        nonlocal pos
        v = struct.unpack_from(fmt, blob, pos)
        pos += struct.calcsize(fmt)
        return v

    (n_ext,) = take("<I")
    ext_paths = []
    for _ in range(n_ext):
        e = blob.index(b"\0", pos)
        ext_paths.append(blob[pos:e].decode("latin-1"))
        pos = e + 1

    ext_defs_cache: dict[int, list] = {}
    if ext_paths:
        roots_to_try = [Path(root)] if root is not None else list(reversed(_KNOWN_ROOTS))
        for ei, ep in enumerate(ext_paths):
            for rdir in roots_to_try:
                p = rdir / ep
                if p.is_file():
                    ext_defs_cache[ei] = _decode_def_blob(stream_def_blob_v9(p.read_bytes()), want_normals=want_normals)
                    break

    (n_refs,) = take("<I")
    refs = []
    for _ in range(n_refs):
        b, m, slot, bone, rflags, ext_idx, def_id, dx, dy, dz = take("<4HBhI3f")
        ptb = take("<12f")
        refs.append((b, m, slot, bone, rflags, ext_idx, def_id, (dx, dy, dz), ptb))

    (ng,) = take("<I")
    metas = []
    for _ in range(ng):
        b, m, slot, bone, flags, uv_q, nT, nP, nF, nUF, nop, nex, nnb, nub = take("<4HBf8I")
        ptb = take("<12f")
        ikind = (flags >> 4) & 3
        ext, pos = _read_inst_ext(blob, pos, ikind, is_def=False)
        metas.append(dict(b=b, m=m, slot=slot, bone=bone, flags=flags, uv_q=uv_q,
                          nT=nT, nP=nP, nF=nF, nUF=nUF, nop=nop, nex=nex, nnb=nnb, nub=nub,
                          ptb=ptb, ikind=ikind, **ext))

    decoded_inline, _ = _parse_chunk_streams(blob, pos, metas, pos_q, want_normals)

    groups_out: list[dict] = []
    for b, m, slot, bone, rflags, ext_idx, def_id, offset, ptb in refs:
        dlist = local_defs if ext_idx < 0 else ext_defs_cache.get(ext_idx)
        if dlist is None or def_id >= len(dlist):
            continue
        dg, P_u, T_u, N_c, U_c = dlist[def_id]
        groups_out.extend(_expand_instances(dg, P_u, T_u, N_c, U_c, b, m, slot, bone, ptb, rflags, offset=offset))

    for g_meta, P_u, T_u, N_c, U_c in decoded_inline:
        groups_out.extend(_expand_instances(
            g_meta, P_u, T_u, N_c, U_c,
            g_meta["b"], g_meta["m"], g_meta["slot"], g_meta["bone"], g_meta["ptb"], g_meta["flags"],
        ))
    return ext_paths, groups_out


def decode_v9_full(data: bytes, root: Path | None = None, want_normals: bool = False, lod: int = 0) -> dict:
    """Full GMOS v9/v10 decoder (returns dict matching encoder.decode contract).
    lod=0 (default): decodes full LOD0 geometry (m==0 + m>0 alt section for v10).
    lod=1: decodes compact LOD1 section of a v10 stream (or empty groups if none)."""
    ver = data[4]
    if ver == 10:
        def_blob, main_blob, alt_blob, lod1_blob = stream_blobs_v10(data)
    else:
        def_blob, main_blob = stream_blobs_v9(data)
        alt_blob, lod1_blob = b"", b""

    if lod == 1:
        if not lod1_blob:
            return dict(illum=(0.0, 0.0, 0.0), posq=1.0 / 8.0, uvq=1.0 / 512.0, mats=[], skins=[],
                        ext_streams=[], groups=[], has_lod1=False, has_alt=bool(alt_blob))
        blob = lod1_blob
        local_defs = []
    else:
        blob = main_blob
        local_defs = _decode_def_blob(def_blob, want_normals=want_normals)

    pos = 0

    def take(fmt):
        nonlocal pos
        v = struct.unpack_from(fmt, blob, pos)
        pos += struct.calcsize(fmt)
        return v

    illum = take("<3f")
    (pos_q,) = take("<f")
    (ntex,) = take("<I")
    mats = []
    for _ in range(ntex):
        e = blob.index(b"\0", pos)
        mats.append(blob[pos:e].decode("latin-1"))
        pos = e + 1
    nfam, nref = take("<II")
    skins = [list(take(f"<{nref}H")) for _ in range(nfam)]

    ext_paths, groups_out = _decode_body_section(blob, pos, pos_q, local_defs, root, want_normals)
    if lod == 0 and alt_blob:
        ext_alt, groups_alt = _decode_body_section(alt_blob, 0, pos_q, local_defs, root, want_normals)
        for ep in ext_alt:
            if ep not in ext_paths:
                ext_paths.append(ep)
        groups_out.extend(groups_alt)

    return dict(illum=illum, posq=pos_q, uvq=1.0 / 4096.0, mats=mats, skins=skins,
                ext_streams=ext_paths, groups=groups_out, has_lod1=bool(lod1_blob), has_alt=bool(alt_blob))


def decode_geometry(data: bytes, root: Path | None = None) -> list[dict]:
    """Per group: b, m, slot (skin ref), bone, pos (V,3) float32, uv (V,2) float32, tris (T,3) int64."""
    if data[:4] == b"GMOS" and len(data) >= 6 and data[4] in (9, 10):
        full = decode_v9_full(data, root=root, want_normals=False, lod=0)
        return [dict(b=g["b"], m=g["m"], slot=g["slot"], bone=g["bone"],
                     pos=g["pos"], uv=g["uv"], tris=g["tris"]) for g in full["groups"]]

    ver, blob = stream_blob(data)
    pos = 0

    def take(fmt):
        nonlocal pos
        v = struct.unpack_from(fmt, blob, pos)
        pos += struct.calcsize(fmt)
        return v

    take("<3f")
    posq, uvq = take("<2f")
    (ntex,) = take("<I")
    for _ in range(ntex):
        pos = blob.index(b"\0", pos) + 1
    nfam, nref = take("<II")
    pos += 2 * nfam * nref
    (ng,) = take("<I")
    groups = []
    for _ in range(ng):
        b, m, slot, bone, _flags, nv, nch = take("<4HBIH")
        lens = np.array(take(f"<{nch}I"), np.int64)
        pos += 48
        groups.append(dict(b=b, m=m, slot=slot, bone=bone, nv=nv, lens=lens))
    np_, nn_, nu_ = take("<3I")
    nv_tot = sum(g["nv"] for g in groups)
    ni_tot = int(sum(int(g["lens"].sum()) for g in groups))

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
    stream(nv_tot), stream(nn_), stream(nn_)
    uvref, uu, vv = stream(nv_tot), stream(nu_, True), stream(nu_, True)
    idx = stream(ni_tot)

    def resolve(refs, cols, start):
        n = len(refs)
        new = refs == 0
        k = int(new.sum())
        vals = np.cumsum(np.stack([c[start:start + k] for c in cols], 1), 0)
        src = np.where(new, np.arange(n), np.arange(n) - refs)
        while True:
            nxt = src[src]
            if np.array_equal(nxt, src):
                break
            src = nxt
        rank = np.cumsum(new) - 1
        return vals[rank[src]], start + k

    out = []
    vb = ib = cp = cu = 0
    for g in groups:
        nv = g["nv"]
        lens = g["lens"]
        n3 = int(lens.sum())
        codes = idx[ib:ib + n3]
        z = np.cumsum(codes == 0)
        C = np.where(codes == 0, z - 1, z - codes)
        if ver >= 7:
            places = _para_places(C, lens, nv)
            P, cp = _resolve_v7(pref[vb:vb + nv], (px, py, pz), cp, places)
            U, cu = _resolve_v7(uvref[vb:vb + nv], (uu, vv), cu, places)
        else:
            P, cp = resolve(pref[vb:vb + nv], (px, py, pz), cp)
            U, cu = resolve(uvref[vb:vb + nv], (uu, vv), cu)
        offs = np.concatenate([[0], np.cumsum(lens)[:-1]])
        ks = [np.arange(max(0, int(ln) - 2)) for ln in lens]
        k = np.concatenate(ks) if ks else np.zeros(0, np.int64)
        base = np.concatenate([o + kk for o, kk in zip(offs, ks)]) if ks else np.zeros(0, np.int64)
        a, b2, c2 = C[base], C[base + 1], C[base + 2]
        keep = (a != b2) & (b2 != c2) & (a != c2)
        odd = (k % 2) == 1
        tris = np.stack([np.where(odd, b2, a), np.where(odd, a, b2), c2], 1)[keep]
        out.append(dict(b=g["b"], m=g["m"], slot=g["slot"], bone=g["bone"],
                        pos=(P * posq).astype(np.float32), uv=(U * uvq).astype(np.float32),
                        tris=tris.astype(np.int64)))
        vb += nv
        ib += n3
    return out
