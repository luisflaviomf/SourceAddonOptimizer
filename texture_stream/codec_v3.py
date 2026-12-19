"""GMOT v3: 8x8 Closed-Loop 6-Mode Directional Intra-DCT + Perceptual CSF + EOB-RDOQ + Deblocking.

Supports:
- 4 native plane modes:
  * 0 (YCbCr): adaptive 4:2:0 or 4:4:4 colour
  * 1 (HemiOct): tangent-space normal maps (hemisphere octahedral, full [-1,1]^2 square)
  * 2 (Gray): 1-plane Y-only grayscale
  * 3 (FullOct): full-sphere octahedral normal maps (handles nz < 0 cleanly)
- Optional Alpha plane (+A) with adaptive 6/8-level DXT5 alpha encoding
- Single-level critically-sampled coding for <=1024px (P=0) + 2-level progressive pyramid for >=2048px
- Multi-slice textures (6/7-face cubemaps and multi-frame animated VTFs, FLAG_MULTI)
- Cross-texture affine + sparse residual delta coding (pred = a * Base + b + resid, FLAG_DELTA)
- Solid per-car LZMA packs (GMOP v1 container holding FLAG_RAW_CHUNKS GMOT v3 entries)
- Exact bit-for-bit Python mirror (lua_vtf_v3) matching texture_stream/decoder.lua
"""
from __future__ import annotations

import math
import struct

import numpy as np

from texlab.vtf import TEXTUREFLAGS_ENVMAP, one_level_flags

from . import codec as v2
from . import native_v3

VERSION = 3
SOLID_MAGIC = b"GMOP\x01"

MODE_YCBCR = 0
MODE_HEMIOCT = 1
MODE_GRAY = 2
MODE_FULLOCT = 3

FLAG_SUB_C = 1
FLAG_ALPHA = 2
FLAG_RAW_CHUNKS = 4
FLAG_DELTA = 8
FLAG_MULTI = 16

SINGLE_LEVEL_MAX = 1024
PYRAMID_PREVIEW_SIDE = 512

# Orthonormal 8-point DCT-II constants (identical to C++ & LuaJIT!)
C0 = 0.35355339059327376220
C1 = 0.49039264020161522456
C2 = 0.46193976625564337806
C3 = 0.41573480615127261854
C5 = 0.27778511650980111237
C6 = 0.19134171618254488586
C7 = 0.09754516100806413392

CENTROID = 0.14
DZ = 0.36

ZZ8 = np.array([
    0,  1,  8, 16,  9,  2,  3, 10,
   17, 24, 32, 25, 18, 11,  4,  5,
   12, 19, 26, 33, 40, 48, 41, 34,
   27, 20, 13,  6,  7, 14, 21, 28,
   35, 42, 49, 56, 57, 50, 43, 36,
   29, 22, 15, 23, 30, 37, 44, 51,
   58, 59, 52, 45, 38, 31, 39, 46,
   53, 60, 61, 54, 47, 55, 62, 63,
], dtype=np.int64)
INV_ZZ8 = np.empty(64, dtype=np.int64)
INV_ZZ8[ZZ8] = np.arange(64)

_u, _v = np.mgrid[0:8, 0:8]
QMAT_LUMA = 0.60 + 0.20 * (_u + _v) + 0.035 * (_u * _u + _v * _v)
QMAT_LUMA[0, 0] = 0.50
QMAT_CHROMA = 0.80 + 0.22 * (_u + _v) + 0.030 * (_u * _u + _v * _v)
QMAT_FLAT = 0.70 + 0.12 * (_u + _v) + 0.015 * (_u * _u + _v * _v)
QMAT_RESID = 0.75 + 0.24 * (_u + _v) + 0.040 * (_u * _u + _v * _v)
QMATS = (QMAT_LUMA, QMAT_CHROMA, QMAT_FLAT, QMAT_RESID)

_GAUSS11 = np.array([
    0.0010283801257022876,
    0.0075987581352375021,
    0.036000772128430439,
    0.10936068950970002,
    0.21300553771127084,
    0.26601172477931779,
    0.21300553771127084,
    0.10936068950970002,
    0.036000772128430439,
    0.0075987581352375021,
    0.0010283801257022876,
], dtype=np.float64)

_DCT8 = np.empty((8, 8), dtype=np.float64)
for _k in range(8):
    _sc = math.sqrt(1.0 / 8.0) if _k == 0 else math.sqrt(2.0 / 8.0)
    for _n in range(8):
        _DCT8[_k, _n] = _sc * math.cos(math.pi * (2 * _n + 1) * _k / 16.0)


def base_plane_count(mode: int) -> int:
    if mode == MODE_YCBCR:
        return 3
    if mode in (MODE_HEMIOCT, MODE_FULLOCT):
        return 2
    if mode == MODE_GRAY:
        return 1
    raise ValueError(f"unknown GMOT v3 mode {mode}")


# ------------------------------------------------------------------ Color & Normal transforms
def rgb_to_ycbcr(rgb: np.ndarray) -> list[np.ndarray]:
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    y = 0.299 * r + 0.587 * g + 0.114 * b - 128.0
    cb = -0.168736 * r - 0.331264 * g + 0.5 * b
    cr = 0.5 * r - 0.418688 * g - 0.081312 * b
    return [y, cb, cr]


def ycbcr_to_rgb(y: np.ndarray, cb: np.ndarray, cr: np.ndarray) -> np.ndarray:
    yy = y + 128.0
    return np.stack([
        yy + 1.402 * cr,
        yy - 0.344136 * cb - 0.714136 * cr,
        yy + 1.772 * cb,
    ], axis=-1)


def normals_to_hemioct(rgb: np.ndarray) -> list[np.ndarray]:
    n = v2.unit_normals_numpy(rgb) / 127.5 - 1.0
    nx, ny, nz = n[..., 0], n[..., 1], np.maximum(n[..., 2], 0.0)
    l1 = np.abs(nx) + np.abs(ny) + nz
    ox, oy = nx / np.maximum(l1, 1e-6), ny / np.maximum(l1, 1e-6)
    return [(ox + oy) * 127.5, (ox - oy) * 127.5]


def hemioct_to_normals(p0: np.ndarray, p1: np.ndarray) -> np.ndarray:
    u = np.clip(p0 / 127.5, -1.0, 1.0)
    v = np.clip(p1 / 127.5, -1.0, 1.0)
    ox, oy = 0.5 * (u + v), 0.5 * (u - v)
    oz = np.maximum(1.0 - np.abs(ox) - np.abs(oy), 0.0)
    inv = 127.5 / np.sqrt(ox * ox + oy * oy + oz * oz + 1e-12)
    return np.stack([ox * inv + 127.5, oy * inv + 127.5, oz * inv + 127.5], axis=-1)


def normals_to_fulloct(rgb: np.ndarray) -> list[np.ndarray]:
    n = v2.unit_normals_numpy(rgb) / 127.5 - 1.0
    nx, ny, nz = n[..., 0], n[..., 1], n[..., 2]
    l1 = np.abs(nx) + np.abs(ny) + np.abs(nz)
    ox, oy = nx / np.maximum(l1, 1e-6), ny / np.maximum(l1, 1e-6)
    neg = nz < 0
    if neg.any():
        sx = np.where(ox >= 0, 1.0, -1.0)
        sy = np.where(oy >= 0, 1.0, -1.0)
        ox, oy = np.where(neg, (1.0 - np.abs(oy)) * sx, ox), np.where(neg, (1.0 - np.abs(ox)) * sy, oy)
    return [ox * 127.5, oy * 127.5]


def fulloct_to_normals(p0: np.ndarray, p1: np.ndarray) -> np.ndarray:
    ox = np.clip(p0 / 127.5, -1.0, 1.0)
    oy = np.clip(p1 / 127.5, -1.0, 1.0)
    oz = 1.0 - np.abs(ox) - np.abs(oy)
    neg = oz < 0.0
    if neg.any():
        sx = np.where(ox >= 0.0, 1.0, -1.0)
        sy = np.where(oy >= 0.0, 1.0, -1.0)
        nox = (1.0 - np.abs(oy)) * sx
        noy = (1.0 - np.abs(ox)) * sy
        ox = np.where(neg, nox, ox)
        oy = np.where(neg, noy, oy)
    inv = 127.5 / np.sqrt(ox * ox + oy * oy + oz * oz + 1e-12)
    return np.stack([ox * inv + 127.5, oy * inv + 127.5, oz * inv + 127.5], axis=-1)


def rgba_to_planes(rgba: np.ndarray, mode: int, keep_alpha: bool) -> list[np.ndarray]:
    rgb = rgba[..., :3]
    if mode == MODE_YCBCR:
        pls = rgb_to_ycbcr(rgb)
    elif mode == MODE_HEMIOCT:
        pls = normals_to_hemioct(rgb)
    elif mode == MODE_GRAY:
        pls = [0.299 * rgb[..., 0] + 0.587 * rgb[..., 1] + 0.114 * rgb[..., 2] - 128.0]
    elif mode == MODE_FULLOCT:
        pls = normals_to_fulloct(rgb)
    else:
        raise ValueError(f"unknown mode {mode}")
    if keep_alpha:
        pls.append(rgba[..., 3] - 128.0)
    return pls


def planes_to_rgb(planes: list[np.ndarray], mode: int) -> np.ndarray:
    if mode == MODE_YCBCR:
        return np.clip(ycbcr_to_rgb(planes[0], planes[1], planes[2]), 0.0, 255.0)
    if mode == MODE_HEMIOCT:
        return hemioct_to_normals(planes[0], planes[1])
    if mode == MODE_GRAY:
        yy = np.clip(planes[0] + 128.0, 0.0, 255.0)
        return np.stack([yy, yy, yy], axis=-1)
    if mode == MODE_FULLOCT:
        return fulloct_to_normals(planes[0], planes[1])
    raise ValueError(f"unknown mode {mode}")


# ------------------------------------------------------------------ Fast SSIM / PSNR (C++ or pure NumPy)
def _gauss11_np(a: np.ndarray) -> np.ndarray:
    p = np.pad(a, ((0, 0), (5, 5)), mode="reflect")
    h = sum(_GAUSS11[k] * p[:, k:k + a.shape[1]] for k in range(11))
    p = np.pad(h, ((5, 5), (0, 0)), mode="reflect")
    return sum(_GAUSS11[k] * p[k:k + a.shape[0], :] for k in range(11))


def ssim_psnr_plane(ref: np.ndarray, rec: np.ndarray) -> tuple[float, float]:
    res = native_v3.ssim_psnr_plane(ref, rec)
    if res is not None:
        return res
    mse = float(np.mean((ref - rec) ** 2))
    psnr = 99.0 if mse <= 1e-12 else 10.0 * math.log10((255.0 * 255.0) / mse)
    mu1, mu2 = _gauss11_np(ref), _gauss11_np(rec)
    v1 = np.maximum(0.0, _gauss11_np(ref * ref) - mu1 * mu1)
    v2 = np.maximum(0.0, _gauss11_np(rec * rec) - mu2 * mu2)
    v12 = _gauss11_np(ref * rec) - mu1 * mu2
    c1, c2 = (0.01 * 255.0) ** 2, (0.03 * 255.0) ** 2
    ssim = float(np.mean(((2.0 * mu1 * mu2 + c1) * (2.0 * v12 + c2)) /
                         ((mu1 * mu1 + mu2 * mu2 + c1) * (v1 + v2 + c2))))
    return psnr, ssim


def ssim_psnr_rgb(ref_rgb: np.ndarray, rec_rgb: np.ndarray) -> tuple[float, float]:
    res = native_v3.ssim_psnr_rgb(ref_rgb, rec_rgb)
    if res is not None:
        return res
    mse = float(np.mean((ref_rgb - rec_rgb) ** 2))
    psnr = 99.0 if mse <= 1e-12 else 10.0 * math.log10((255.0 * 255.0) / mse)
    y0 = 0.299 * ref_rgb[..., 0] + 0.587 * ref_rgb[..., 1] + 0.114 * ref_rgb[..., 2]
    y1 = 0.299 * rec_rgb[..., 0] + 0.587 * rec_rgb[..., 1] + 0.114 * rec_rgb[..., 2]
    _, ssim = ssim_psnr_plane(y0, y1)
    return psnr, ssim


def normal_error(ref_rgb: np.ndarray, rec_u: np.ndarray, rec_v: np.ndarray, full_oct: bool = False) -> tuple[float, float]:
    res = native_v3.normal_error(ref_rgb, rec_u, rec_v, full_oct=full_oct)
    if res is not None:
        return res
    rec_rgb = fulloct_to_normals(rec_u, rec_v) if full_oct else hemioct_to_normals(rec_u, rec_v)
    mse = float(np.mean((ref_rgb - rec_rgb) ** 2))
    psnr = 99.0 if mse <= 1e-12 else 10.0 * math.log10((255.0 * 255.0) / mse)
    rn = v2.unit_normals_numpy(ref_rgb) / 127.5 - 1.0
    tn = rec_rgb / 127.5 - 1.0
    tn /= np.maximum(np.sqrt((tn * tn).sum(-1, keepdims=True)), 1e-6)
    ang = np.degrees(np.arccos(np.clip((rn * tn).sum(-1), -1.0, 1.0)))
    return psnr, float(np.mean(ang))


# ------------------------------------------------------------------ Resampling & Pad/Crop
def pad8(p: np.ndarray) -> np.ndarray:
    h, w = p.shape
    ph, pw = ((h + 7) // 8) * 8, ((w + 7) // 8) * 8
    if ph == h and pw == w:
        return np.ascontiguousarray(p, dtype=np.float64)
    return np.ascontiguousarray(np.pad(p, ((0, ph - h), (0, pw - w)), mode="edge"), dtype=np.float64)


def downsample_2x(p: np.ndarray) -> np.ndarray:
    h, w = p.shape
    nh, nw = max(1, h // 2), max(1, w // 2)
    if h >= 2 and w >= 2:
        return 0.25 * (p[0:2 * nh:2, 0:2 * nw:2] + p[0:2 * nh:2, 1:2 * nw:2] +
                       p[1:2 * nh:2, 0:2 * nw:2] + p[1:2 * nh:2, 1:2 * nw:2])
    if h >= 2:
        return 0.5 * (p[0:2 * nh:2, :] + p[1:2 * nh:2, :])
    if w >= 2:
        return 0.5 * (p[:, 0:2 * nw:2] + p[:, 1:2 * nw:2])
    return p.copy()


def upsample_2x_bilinear(p: np.ndarray, out_h: int | None = None, out_w: int | None = None) -> np.ndarray:
    h, w = p.shape
    pl = np.concatenate([p[:, :1], p[:, :-1]], axis=1)
    pr = np.concatenate([p[:, 1:], p[:, -1:]], axis=1)
    h_out = np.empty((h, 2 * w), dtype=np.float64)
    h_out[:, 0::2] = 0.75 * p + 0.25 * pl
    h_out[:, 1::2] = 0.75 * p + 0.25 * pr
    pu = np.concatenate([h_out[:1, :], h_out[:-1, :]], axis=0)
    pd = np.concatenate([h_out[1:, :], h_out[-1:, :]], axis=0)
    out = np.empty((2 * h, 2 * w), dtype=np.float64)
    out[0::2, :] = 0.75 * h_out + 0.25 * pu
    out[1::2, :] = 0.75 * h_out + 0.25 * pd
    if out_h is not None and out_w is not None and (out.shape[0] != out_h or out.shape[1] != out_w):
        # Crop or edge-extend if odd parent dimension
        if out.shape[0] < out_h or out.shape[1] < out_w:
            out = np.pad(out, ((0, max(0, out_h - out.shape[0])), (0, max(0, out_w - out.shape[1]))), mode="edge")
        out = out[:out_h, :out_w]
    return out


# ------------------------------------------------------------------ Deblocking & Pure-Python Encoder Fallback
def deblock_8x8(plane: np.ndarray, qstep: float) -> np.ndarray:
    out = plane.copy()
    h, w = out.shape
    thr = max(4.0, qstep * 0.55)
    thr2 = thr * 0.5
    tc = max(1.5, qstep * 0.25)
    if w >= 16:
        xs = np.arange(8, w, 8)
        p1, p0, q0, q1 = out[:, xs - 2], out[:, xs - 1], out[:, xs], out[:, xs + 1]
        cond = (np.abs(q0 - p0) < thr) & (np.abs(p1 - p0) < thr2) & (np.abs(q1 - q0) < thr2)
        d = np.clip((4.0 * (q0 - p0) + (p1 - q1)) / 12.0, -tc, tc) * cond
        out[:, xs - 1] += d
        out[:, xs] -= d
        out[:, xs - 2] += d * 0.35
        out[:, xs + 1] -= d * 0.35
    if h >= 16:
        ys = np.arange(8, h, 8)
        p1, p0, q0, q1 = out[ys - 2, :], out[ys - 1, :], out[ys, :], out[ys + 1, :]
        cond = (np.abs(q0 - p0) < thr) & (np.abs(p1 - p0) < thr2) & (np.abs(q1 - q0) < thr2)
        d = np.clip((4.0 * (q0 - p0) + (p1 - q1)) / 12.0, -tc, tc) * cond
        out[ys - 1, :] += d
        out[ys, :] -= d
        out[ys - 2, :] += d * 0.35
        out[ys + 1, :] -= d * 0.35
    return out


def _rdoq_quant_8x8(coeff: np.ndarray, Q: np.ndarray, lam_scale: float = 0.25):
    m = coeff.shape[0]
    q = (np.sign(coeff) * np.floor(np.abs(coeff) / Q + DZ)).astype(np.int64)
    q[:, 0, 0] = np.rint(coeff[:, 0, 0] / Q[:, 0, 0]).astype(np.int64)
    c_zz = coeff.reshape(m, 64)[:, ZZ8]
    Q_zz = np.broadcast_to(Q, (m, 8, 8)).reshape(m, 64)[:, ZZ8]
    q_zz = np.clip(q.reshape(m, 64)[:, ZZ8], -32768, 32767)
    qf = q_zz.astype(np.float64)
    dq_zz = np.where(q_zz == 0, 0.0, (qf - np.sign(qf) * CENTROID) * Q_zz)
    dq_zz[:, 0] = qf[:, 0] * Q_zz[:, 0]
    if lam_scale > 0.0:
        d_zero = dq_zz * (2.0 * c_zz - dq_zz)
        d_zero[:, 0] = np.maximum(d_zero[:, 0], 0.0)
        absq = np.abs(q_zz)
        bits = np.where(absq == 0, 0.55, np.where(absq == 1, 2.5, 4.5 + np.log2(np.maximum(absq, 1))))
        lam = lam_scale * (Q_zz[:, 1:2] ** 2)
        cum_gain = np.cumsum(d_zero - lam * bits, axis=1)
        best_pos = np.argmax(cum_gain, axis=1)
        best_val = cum_gain[np.arange(m), best_pos]
        skip_blk = best_val < (lam[:, 0] * 2.0)
        eob = np.where(skip_blk, 0, best_pos + 1)
        cut = np.arange(64)[None, :] >= eob[:, None]
        q_zz[cut] = 0
        dq_zz[cut] = 0.0
    dq = dq_zz[:, INV_ZZ8].reshape(m, 8, 8)
    return q_zz.astype(np.int16), dq


_GR_Y, _GR_X = np.mgrid[0:8, 0:8]
_PW_L = (7 - _GR_X)[None, :, :]
_PW_TR = (_GR_X + 1)[None, :, :]
_PW_T = (7 - _GR_Y)[None, :, :]
_PW_BL = (_GR_Y + 1)[None, :, :]
_DDR_IDX = (8 + _GR_X - _GR_Y)
_DDL_IDX = np.minimum(_GR_X + _GR_Y + 1, 15)


def encode_plane_intra8(plane: np.ndarray, qstep: float, qmat_id: int, lam_scale: float = 0.25):
    """Closed-loop 6-mode Intra-DCT8 (returns rec_cropped, modes, qzz). Pads to mult of 8 internally."""
    h0, w0 = plane.shape
    padded = pad8(plane)
    h, w = padded.shape
    qstep = float(np.float32(qstep))
    res = native_v3.encode_intra8(padded, qstep, qmat_id, lam_scale)
    if res is not None:
        rec, modes, qzz = res
        return rec[:h0, :w0], modes, qzz

    qmat = QMATS[qmat_id]
    bh, bw = h // 8, w // 8
    rec = np.zeros((h, w), dtype=np.float64)
    modes = np.zeros((bh, bw), dtype=np.uint8)
    qzz = np.zeros((bh, bw, 64), dtype=np.int16)
    blocks = padded.reshape(bh, 8, bw, 8).transpose(0, 2, 1, 3)
    base_q = (qstep * qmat)[None, :, :]
    off8 = np.arange(8)

    for d in range(2 * (bh - 1) + (bw - 1) + 1):
        y0 = max(0, (d - (bw - 1) + 1) // 2)
        y1 = min(bh - 1, d // 2)
        ys = np.arange(y0, y1 + 1)
        xs = d - 2 * ys
        m = len(ys)
        if m == 0:
            continue
        blk = blocks[ys, xs]
        has_t, has_l = ys > 0, xs > 0
        T = np.zeros((m, 8), dtype=np.float64)
        L = np.zeros((m, 8), dtype=np.float64)
        TL = np.zeros(m, dtype=np.float64)
        TR = np.zeros((m, 8), dtype=np.float64)
        if has_t.any():
            ty = ys[has_t] * 8 - 1
            tx = xs[has_t, None] * 8 + off8[None, :]
            T[has_t] = rec[ty[:, None], tx]
            trx = np.minimum(xs[has_t, None] * 8 + 8 + off8[None, :], w - 1)
            TR[has_t] = rec[ty[:, None], trx]
        if has_l.any():
            ly = ys[has_l, None] * 8 + off8[None, :]
            lx = xs[has_l] * 8 - 1
            L[has_l] = rec[ly, lx[:, None]]
        both = has_t & has_l
        if both.any():
            TL[both] = rec[ys[both] * 8 - 1, xs[both] * 8 - 1]
        only_l = (~has_t) & has_l
        if only_l.any():
            T[only_l] = L[only_l, 0:1]
            TR[only_l] = L[only_l, 0:1]
            TL[only_l] = L[only_l, 0]
        only_t = has_t & (~has_l)
        if only_t.any():
            L[only_t] = T[only_t, 0:1]
            TL[only_t] = T[only_t, 0]

        dc = np.where(both, 0.5 * (T.mean(1) + L.mean(1)),
                      np.where(has_t, T.mean(1), np.where(has_l, L.mean(1), 0.0)))
        p0 = np.broadcast_to(dc[:, None, None], (m, 8, 8))
        p1 = np.broadcast_to(T[:, None, :], (m, 8, 8))
        p2 = np.broadcast_to(L[:, :, None], (m, 8, 8))
        p3 = (_PW_L * L[:, :, None] + _PW_TR * T[:, 7:8, None] + _PW_T * T[:, None, :] + _PW_BL * L[:, 7:8, None]) * 0.0625
        ref_ddr = np.concatenate([L[:, ::-1], TL[:, None], T], axis=1)
        p4 = ref_ddr[:, _DDR_IDX]
        ref_ddl = np.concatenate([T, TR], axis=1)
        p5 = ref_ddl[:, _DDL_IDX]

        preds = np.stack([p0, p1, p2, p3, p4, p5], axis=1)
        sads = np.abs(blk[:, None, :, :] - preds).sum(axis=(2, 3))
        sads *= np.array([0.93, 0.98, 0.98, 0.96, 1.03, 1.03])[None, :]
        best_m = np.argmin(sads, axis=1)
        best_p = preds[np.arange(m), best_m]

        res_blk = blk - best_p
        coeff = np.einsum("ij,mjk,lk->mil", _DCT8, res_blk, _DCT8)
        qb, dq = _rdoq_quant_8x8(coeff, base_q, lam_scale)
        rec_blk = best_p + np.einsum("ji,mjk,kl->mil", _DCT8, dq, _DCT8)

        modes[ys, xs] = best_m.astype(np.uint8)
        qzz[ys, xs] = qb
        gy = ys[:, None, None] * 8 + off8[None, :, None]
        gx = xs[:, None, None] * 8 + off8[None, None, :]
        rec[gy, gx] = rec_blk

    rec = deblock_8x8(rec, qstep)
    return rec[:h0, :w0], modes, qzz


def encode_plane_resid8(plane: np.ndarray, qstep: float, qmat_id: int, lam_scale: float = 0.25):
    """8x8 Residual DCT8 (no intra prediction). Pads to mult of 8 internally."""
    h0, w0 = plane.shape
    padded = pad8(plane)
    h, w = padded.shape
    qstep = float(np.float32(qstep))
    res = native_v3.encode_resid8(padded, qstep, qmat_id, lam_scale)
    if res is not None:
        rec, qzz = res
        return rec[:h0, :w0], qzz

    qmat = QMATS[qmat_id]
    bh, bw = h // 8, w // 8
    blocks = padded.reshape(bh, 8, bw, 8).transpose(0, 2, 1, 3).reshape(bh * bw, 8, 8)
    coeff = np.einsum("ij,mjk,lk->mil", _DCT8, blocks, _DCT8)
    qb, dq = _rdoq_quant_8x8(coeff, (qstep * qmat)[None, :, :], lam_scale)
    rec = np.einsum("ji,mjk,kl->mil", _DCT8, dq, _DCT8).reshape(bh, bw, 8, 8).transpose(0, 2, 1, 3).reshape(h, w)
    rec = deblock_8x8(rec, qstep)
    return rec[:h0, :w0], qb.reshape(bh, bw, 64)


def pack_plane(modes: np.ndarray | None, qzz: np.ndarray) -> bytes:
    native_bytes = native_v3.pack_plane(qzz, modes)
    if native_bytes is not None:
        return native_bytes

    bh, bw, _ = qzz.shape
    qf = qzz.reshape(bh * bw, 64)
    any_nz = np.any(qf != 0, axis=1)
    if not any_nz.any() and modes is None:
        return b"\x02"
    out = bytearray()
    out.append(1 if modes is not None else 0)
    if modes is not None:
        mf = modes.ravel().astype(np.uint8)
        if len(mf) & 1:
            mf = np.append(mf, 0)
        out += (mf[0::2] | (mf[1::2] << 4)).tobytes()
    nb = len(any_nz)
    nbytes = (nb + 7) // 8
    padded = np.zeros(nbytes * 8, dtype=np.uint8)
    padded[:nb] = any_nz.astype(np.uint8)
    bits = (padded.reshape(nbytes, 8) * (1 << np.arange(8, dtype=np.uint8))[None, :]).sum(1).astype(np.uint8)
    out += bits.tobytes()

    toks = bytearray()
    escs = []
    for b_idx in np.flatnonzero(any_nz):
        row = qf[b_idx]
        pos = np.flatnonzero(row)
        prev = -1
        for p in pos:
            run = int(p) - prev - 1
            prev = int(p)
            while run >= 15:
                toks.append(0xF0)
                run -= 15
            v = int(row[p])
            av = abs(v)
            if av <= 7:
                code = (av * 2 - 1) if v > 0 else (av * 2)
                toks.append((run << 4) | code)
            else:
                toks.append((run << 4) | 15)
                escs.append(v)
        if prev < 63:
            toks.append(0x00)
    out += struct.pack("<I", len(toks))
    out += toks
    if escs:
        ev = np.array(escs, dtype=np.int64)
        ez = 2 * (np.abs(ev) - 8) + (ev < 0).astype(np.int64)
        big = ez >= 255
        if not big.any():
            out.append(1)
            out += ez.astype(np.uint8).tobytes()
        else:
            out.append(2)
            out += np.where(big, 255, ez).astype(np.uint8).tobytes()
            out += struct.pack("<I", int(big.sum()))
            out += ev[big].astype("<i2").tobytes()
    else:
        out.append(0)
    return bytes(out)


# ------------------------------------------------------------------ Exact LuaJIT IDCT & Plane Decoder Mirror
def _idct8_1d(y0, y1, y2, y3, y4, y5, y6, y7):
    t0 = C0 * (y0 + y4)
    t1 = C0 * (y0 - y4)
    t2 = C2 * y2 + C6 * y6
    t3 = C6 * y2 - C2 * y6
    e0, e3 = t0 + t2, t0 - t2
    e1, e2 = t1 + t3, t1 - t3
    o0 = C1 * y1 + C3 * y3 + C5 * y5 + C7 * y7
    o1 = C3 * y1 - C7 * y3 - C1 * y5 - C5 * y7
    o2 = C5 * y1 - C1 * y3 + C7 * y5 + C3 * y7
    o3 = C7 * y1 - C5 * y3 + C3 * y5 - C1 * y7
    return (e0 + o0, e1 + o1, e2 + o2, e3 + o3, e3 - o3, e2 - o2, e1 - o1, e0 - o0)


def _idct8x8_exact(blk: np.ndarray) -> np.ndarray:
    """Exact same arithmetic order as decoder.lua idct8x8_block."""
    tmp = np.empty((8, 8), dtype=np.float64)
    for r in range(8):
        y = blk[r]
        tmp[r] = _idct8_1d(y[0], y[1], y[2], y[3], y[4], y[5], y[6], y[7])
    out = np.empty((8, 8), dtype=np.float64)
    for c in range(8):
        y = tmp[:, c]
        out[:, c] = _idct8_1d(y[0], y[1], y[2], y[3], y[4], y[5], y[6], y[7])
    return out


def unpack_and_decode_plane(buf: bytes, pos: int, h0: int, w0: int, qstep: float, qmat_id: int) -> tuple[np.ndarray, int]:
    """Exact Python mirror of decoder.lua's decode_plane_v3."""
    h, w = ((h0 + 7) // 8) * 8, ((w0 + 7) // 8) * 8
    qstep = float(qstep)
    qmat = QMATS[qmat_id]
    bh, bw = h // 8, w // 8
    nb = bh * bw
    flags = buf[pos]; pos += 1
    if flags & 2:
        return np.zeros((h0, w0), dtype=np.float64), pos

    has_modes = bool(flags & 1)
    modes = None
    if has_modes:
        mbytes = (nb + 1) // 2
        mb = np.frombuffer(buf, np.uint8, mbytes, pos); pos += mbytes
        mf = np.empty(mbytes * 2, dtype=np.uint8)
        mf[0::2] = mb & 15
        mf[1::2] = mb >> 4
        modes = mf[:nb].reshape(bh, bw)

    sbytes = (nb + 7) // 8
    sb = np.frombuffer(buf, np.uint8, sbytes, pos); pos += sbytes
    active = ((sb[:, None] >> np.arange(8, dtype=np.uint8)[None, :]) & 1).ravel()[:nb].astype(bool)

    tlen = struct.unpack_from("<I", buf, pos)[0]; pos += 4
    toks = buf[pos:pos + tlen]; pos += tlen
    ekind = buf[pos]; pos += 1
    esc_vals = []
    if ekind in (1, 2):
        n_esc = sum(1 for b in toks if (b & 15) == 15)
        ez = np.frombuffer(buf, np.uint8, n_esc, pos); pos += n_esc
        big_vals = None
        if ekind == 2:
            nbig = struct.unpack_from("<I", buf, pos)[0]; pos += 4
            big_vals = np.frombuffer(buf, "<i2", nbig, pos); pos += 2 * nbig
        bi = 0
        for z in ez:
            zi = int(z)
            if zi == 255 and big_vals is not None:
                esc_vals.append(int(big_vals[bi])); bi += 1
            else:
                av = (zi >> 1) + 8
                esc_vals.append(-av if (zi & 1) else av)

    rec = np.zeros((h, w), dtype=np.float64)
    Q = qstep * qmat
    Q_zz = Q.ravel()[ZZ8]
    tp = 0
    ep = 0
    for by in range(bh):
        for bx in range(bw):
            bidx = by * bw + bx
            if has_modes:
                m = int(modes[by, bx])
                if by > 0:
                    T = rec[by * 8 - 1, bx * 8:bx * 8 + 8]
                    trx = np.minimum(bx * 8 + 8 + np.arange(8), w - 1)
                    TR = rec[by * 8 - 1, trx]
                else:
                    T = TR = None
                L = rec[by * 8:by * 8 + 8, bx * 8 - 1] if bx > 0 else None
                if T is None and L is None:
                    T = np.zeros(8); L = np.zeros(8); TL = 0.0; TR = np.zeros(8); dc = 0.0
                elif T is None:
                    T = np.full(8, L[0]); TR = T; TL = float(L[0]); dc = float(L.sum()) * 0.125
                elif L is None:
                    L = np.full(8, T[0]); TL = float(T[0]); dc = float(T.sum()) * 0.125
                else:
                    TL = float(rec[by * 8 - 1, bx * 8 - 1])
                    dc = (float(T.sum()) + float(L.sum())) * 0.0625
                if m == 0:
                    pred = np.full((8, 8), dc)
                elif m == 1:
                    pred = np.broadcast_to(T[None, :], (8, 8))
                elif m == 2:
                    pred = np.broadcast_to(L[:, None], (8, 8))
                elif m == 3:
                    pred = (_PW_L[0] * L[:, None] + _PW_TR[0] * T[7] + _PW_T[0] * T[None, :] + _PW_BL[0] * L[7]) * 0.0625
                elif m == 4:
                    ref_ddr = np.concatenate([L[::-1], [TL], T])
                    pred = ref_ddr[_DDR_IDX]
                else:
                    ref_ddl = np.concatenate([T, TR])
                    pred = ref_ddl[_DDL_IDX]
            else:
                pred = None

            if not active[bidx]:
                if pred is not None:
                    rec[by * 8:by * 8 + 8, bx * 8:bx * 8 + 8] = pred
                continue

            dq = np.zeros(64, dtype=np.float64)
            k = 0
            last_k = -1
            while k < 64:
                tok = toks[tp]; tp += 1
                if tok == 0x00:
                    break
                if tok == 0xF0:
                    k += 15
                    continue
                run = tok >> 4
                code = tok & 15
                k += run
                if code == 15:
                    val = esc_vals[ep]; ep += 1
                else:
                    val = ((code + 1) >> 1) if (code & 1) else -(code >> 1)
                if k == 0:
                    dq[0] = val * Q_zz[0]
                else:
                    dq[ZZ8[k]] = (val - (CENTROID if val > 0 else -CENTROID)) * Q_zz[k]
                last_k = k
                k += 1

            if last_k == 0:
                rblk = dq[0] * 0.125
            else:
                rblk = _idct8x8_exact(dq.reshape(8, 8))
            rec[by * 8:by * 8 + 8, bx * 8:bx * 8 + 8] = (pred + rblk) if pred is not None else rblk

    rec = deblock_8x8(rec, qstep)
    return rec[:h0, :w0], pos


# ------------------------------------------------------------------ Stripped VTF Header & Placeholders
def stripped_vtf_header(v, out_fmt: int, w: int, h: int, mips: int,
                        flags: int | None = None, frames: int | None = None, faces: int | None = None) -> bytes:
    """Minimal 80-byte VTF 7.2 header (zero lowres thumbnail / VTF 7.3 resource bloat)."""
    hdr = bytearray(80)
    hdr[0:4] = b"VTF\0"
    struct.pack_into("<3I", hdr, 4, 7, 2, 80)
    fl = v.flags if flags is None else flags
    fl = one_level_flags(fl, mips)
    fr = v.frames if frames is None else frames
    fc = v.faces if faces is None else faces
    first_frame = v.first_frame
    if fc == 6 and (fl & TEXTUREFLAGS_ENVMAP):
        first_frame = 0xFFFF
    elif fc == 7 and (fl & TEXTUREFLAGS_ENVMAP):
        first_frame = 0
    struct.pack_into("<HHIHH", hdr, 16, w, h, fl, fr, first_frame)
    # Preserve reflectivity (bytes 32..44) and bumpmap_scale (48..52) if present in original header
    if len(v.raw) >= 52:
        hdr[32:44] = v.raw[32:44]
        hdr[48:52] = v.raw[48:52]
    else:
        struct.pack_into("<f", hdr, 48, 1.0)
    struct.pack_into("<iBiBB", hdr, 52, out_fmt, mips, -1, 0, 0)
    struct.pack_into("<H", hdr, 63, max(1, v.depth))
    return bytes(hdr)


def _out_fmt_mips(v, keep_alpha: bool) -> tuple[int, int, int]:
    """Return (out_fmt, mips, out_flags) for the decoded VTF."""
    if v.fmt in v2.RAW_ORDER:
        out_fmt = v.fmt
        flags = v.flags
    else:
        out_fmt = 15 if keep_alpha else 13
        flags = v.flags if keep_alpha else (v.flags & ~0x2000)
    mips = 1 if v.mip_count <= 1 else max(v.width, v.height).bit_length()
    return out_fmt, mips, one_level_flags(flags, mips)


def placeholder_v3(v, rgba, side: int = 16) -> bytes:
    """Stripped minimal VTF 7.2 placeholder (identical pixels, ~35% smaller than VTF 7.3+lowres)."""
    fmt = 15 if v.fmt in (15, 14, 0, 1, 12) else 13
    flags = v.flags & ~0x100
    if fmt != 15:
        flags &= ~0x2000

    # Multi-face cubemap or multi-frame animated: compact 4x4 placeholder preserving exact faces/frames!
    if v.faces > 1 or v.frames > 1:
        slices = rgba if isinstance(rgba, list) else [rgba]
        ps = 4
        mips = 1
        flags = one_level_flags(flags, 1)
        blocks_all = bytearray()
        for sl in slices:
            img = np.asarray(sl, np.float64)
            while img.shape[0] > ps and img.shape[1] > ps:
                img = 0.25 * (img[0::2, 0::2] + img[1::2, 0::2] + img[0::2, 1::2] + img[1::2, 1::2])
            while img.shape[0] > ps:
                img = 0.5 * (img[0::2] + img[1::2])
            while img.shape[1] > ps:
                img = 0.5 * (img[:, 0::2] + img[:, 1::2])
            h0, w0 = img.shape[:2]
            cb = v2.lua_dxt1(v2.blocks(img[..., :3], w0, h0))
            if fmt == 15:
                ab = v2.lua_alpha(v2.blocks(img[..., 3:4], w0, h0)[..., 0])
                blocks_all += np.concatenate([ab, cb], 1).tobytes()
            else:
                blocks_all += cb.tobytes()
        hdr = stripped_vtf_header(v, fmt, ps, ps, mips, flags=flags, frames=v.frames, faces=v.faces)
        return hdr + bytes(blocks_all)

    img = np.asarray(rgba, np.float64)
    while img.shape[0] > side and img.shape[1] > side:
        img = 0.25 * (img[0::2, 0::2] + img[1::2, 0::2] + img[0::2, 1::2] + img[1::2, 1::2])
    h0, w0 = img.shape[:2]
    h, w = h0, w0
    levels = []
    while True:
        cb = v2.lua_dxt1(v2.blocks(img[..., :3], w, h))
        if fmt == 15:
            ab = v2.lua_alpha(v2.blocks(img[..., 3:4], w, h)[..., 0])
            levels.append(np.concatenate([ab, cb], 1).tobytes())
        else:
            levels.append(cb.tobytes())
        if w == 1 and h == 1:
            break
        if w > 1 and h > 1:
            img = 0.25 * (img[0::2, 0::2] + img[1::2, 0::2] + img[0::2, 1::2] + img[1::2, 1::2])
        elif h > 1:
            img = 0.5 * (img[0::2] + img[1::2])
        else:
            img = 0.5 * (img[:, 0::2] + img[:, 1::2])
        w, h = max(1, w // 2), max(1, h // 2)
    hdr = stripped_vtf_header(v, fmt, w0, h0, len(levels), flags=flags, frames=1, faces=1)
    return hdr + b"".join(reversed(levels))


# ------------------------------------------------------------------ Enhanced DXT1 & DXT5 (bit-exact mirror of decoder.lua)
def _q5(v: np.ndarray) -> np.ndarray:
    return np.clip(np.floor(v * 31.0 / 255.0 + 0.5), 0, 31).astype(np.int64)


def _q6(v: np.ndarray) -> np.ndarray:
    return np.clip(np.floor(v * 63.0 / 255.0 + 0.5), 0, 63).astype(np.int64)


def _seq_sum16(a: np.ndarray) -> np.ndarray:
    """Sequential left-to-right 16-element sum matching Lua's `for k = 1, 16` float order bit-for-bit."""
    s = a[:, 0].copy()
    for k in range(1, 16):
        s += a[:, k]
    return s


def lua_dxt1_v3(px: np.ndarray, is_normal: bool = False) -> np.ndarray:
    """Enhanced luma-weighted DXT1 (0.30, 0.59, 0.11 for color; 1,1,1 for normal) + 2-iter LS.
    Matches decoder.lua encode_level_v3 bit for bit."""
    px = np.clip(px, 0.0, 255.0)
    r, g, b = px[..., 0], px[..., 1], px[..., 2]
    mnr, mxr = r.min(1), r.max(1)
    mng, mxg = g.min(1), g.max(1)
    mnb, mxb = b.min(1), b.max(1)
    mr, mg, mb = _seq_sum16(r) * 0.0625, _seq_sum16(g) * 0.0625, _seq_sum16(b) * 0.0625
    dg0 = g - mg[:, None]
    crg = _seq_sum16((r - mr[:, None]) * dg0)
    cbg = _seq_sum16((b - mb[:, None]) * dg0)
    hr = np.where(crg < 0, mnr, mxr)
    lr = np.where(crg < 0, mxr, mnr)
    hg, lg = mxg, mng
    hb = np.where(cbg < 0, mnb, mxb)
    lb = np.where(cbg < 0, mxb, mnb)
    ir, ig, ib = (hr - lr) * 0.0625, (hg - lg) * 0.0625, (hb - lb) * 0.0625
    hr, hg, hb = hr - ir, hg - ig, hb - ib
    lr, lg, lb = lr + ir, lg + ig, lb + ib
    c0 = _q5(hr) * 2048 + _q6(hg) * 32 + _q5(hb)
    c1 = _q5(lr) * 2048 + _q6(lg) * 32 + _q5(lb)

    wr, wg, wb = (1.0, 1.0, 1.0) if is_normal else (0.30, 0.59, 0.11)
    n = px.shape[0]
    done = np.zeros(n, dtype=bool)
    s0 = np.zeros(n, dtype=np.int64)
    s1 = np.zeros(n, dtype=np.int64)
    s2 = np.zeros(n, dtype=np.int64)
    s3 = np.zeros(n, dtype=np.int64)
    pow4 = np.array([1, 4, 16, 64] * 4, dtype=np.int64)

    for it in (0, 1):
        act = ~done
        if not act.any():
            break
        swap = act & (c0 < c1)
        c0_n = np.where(swap, c1, c0)
        c1_n = np.where(swap, c0, c1)
        c0, c1 = c0_n, c1_n

        r0 = (c0 // 2048); g0 = (c0 // 32) % 64; b0 = c0 % 32
        r1 = (c1 // 2048); g1 = (c1 // 32) % 64; b1 = c1 % 32
        r0 = (r0 * 8 + r0 // 4).astype(np.float64)
        g0 = (g0 * 4 + g0 // 16).astype(np.float64)
        b0 = (b0 * 8 + b0 // 4).astype(np.float64)
        r1 = (r1 * 8 + r1 // 4).astype(np.float64)
        g1 = (g1 * 4 + g1 // 16).astype(np.float64)
        b1 = (b1 * 8 + b1 // 4).astype(np.float64)

        dr, dg, db = r1 - r0, g1 - g0, b1 - b0
        wdr, wdg, wdb = wr * dr, wg * dg, wb * db
        dd = wdr * dr + wdg * dg + wdb * db
        flat = act & ((c0 == c1) | (dd < 1e-6))
        if flat.any():
            s0[flat] = s1[flat] = s2[flat] = s3[flat] = 0
            done |= flat
        go = act & (~flat)
        if not go.any():
            break

        sc = np.where(go, 3.0 / np.where(go, dd, 1.0), 0.0)
        proj = ((r - r0[:, None]) * wdr[:, None] + (g - g0[:, None]) * wdg[:, None] +
                (b - b0[:, None]) * wdb[:, None]) * sc[:, None]
        t = np.clip(np.floor(proj + 0.5), 0, 3).astype(np.int64)
        ix = np.where(t == 0, 0, np.where(t == 3, 1, t + 1))
        vv = ix * pow4[None, :]
        s0[go] = vv[go, 0:4].sum(1)
        s1[go] = vv[go, 4:8].sum(1)
        s2[go] = vv[go, 8:12].sum(1)
        s3[go] = vv[go, 12:16].sum(1)

        if it == 1:
            break
        wt = 1.0 - t.astype(np.float64) / 3.0
        wu = 1.0 - wt
        a11 = _seq_sum16(wt * wt)
        a22 = _seq_sum16(wu * wu)
        a12 = _seq_sum16(wt * wu)
        det = a11 * a22 - a12 * a12
        ok_det = go & ((det > 1e-6) | (det < -1e-6))
        if ok_det.any():
            x1r = _seq_sum16(wt * r); x1g = _seq_sum16(wt * g); x1b = _seq_sum16(wt * b)
            x2r = _seq_sum16(wu * r); x2g = _seq_sum16(wu * g); x2b = _seq_sum16(wu * b)
            dsafe = np.where(ok_det, det, 1.0)
            nc0 = (_q5((a22 * x1r - a12 * x2r) / dsafe) * 2048 +
                   _q6((a22 * x1g - a12 * x2g) / dsafe) * 32 +
                   _q5((a22 * x1b - a12 * x2b) / dsafe))
            nc1 = (_q5((a11 * x2r - a12 * x1r) / dsafe) * 2048 +
                   _q6((a11 * x2g - a12 * x1g) / dsafe) * 32 +
                   _q5((a11 * x2b - a12 * x1b) / dsafe))
            c0 = np.where(ok_det, nc0, c0)
            c1 = np.where(ok_det, nc1, c1)
        done |= (go & (~ok_det))

    out = np.empty((n, 8), dtype=np.uint8)
    out[:, 0] = c0 & 255
    out[:, 1] = c0 >> 8
    out[:, 2] = c1 & 255
    out[:, 3] = c1 >> 8
    out[:, 4] = s0
    out[:, 5] = s1
    out[:, 6] = s2
    out[:, 7] = s3
    return out


def lua_alpha_v3(a: np.ndarray) -> np.ndarray:
    """Adaptive 6/8-level DXT5 alpha block encoder matching decoder.lua encode_alpha_v3 bit for bit."""
    al = np.clip(a, 0.0, 255.0)
    mna, mxa = al.min(1), al.max(1)
    a0 = np.floor(mxa + 0.5).astype(np.int64)
    a1 = np.floor(mna + 0.5).astype(np.int64)
    n = al.shape[0]
    out = np.zeros((n, 8), dtype=np.uint8)
    out[:, 0] = a0
    out[:, 1] = a1

    active = a0 > a1
    if not active.any():
        return out

    idx_act = np.flatnonzero(active)
    al_a = al[idx_act]
    a0_a = a0[idx_act].astype(np.float64)
    a1_a = a1[idx_act].astype(np.float64)
    diff8 = a0_a - a1_a
    sc8 = 7.0 / diff8
    step8 = diff8 / 7.0
    p8 = np.clip(np.floor((a0_a[:, None] - al_a) * sc8[:, None] + 0.5), 0, 7).astype(np.int64)
    ix8 = np.where(p8 == 0, 0, np.where(p8 == 7, 1, p8 + 1))
    err8 = ((al_a - (a0_a[:, None] - p8 * step8[:, None])) ** 2).sum(1)

    is_in = (al_a > 0.5) & (al_a < 254.5)
    has_in = is_in.any(1)
    has_ext = (~is_in).any(1)
    in_lo = np.where(is_in, al_a, 255.0).min(1)
    in_hi = np.where(is_in, al_a, 0.0).max(1)
    try6 = has_in & has_ext & ((in_hi - in_lo) < 0.78 * (mxa[idx_act] - mna[idx_act]))

    final_a0 = a0[idx_act].copy()
    final_a1 = a1[idx_act].copy()
    final_ix = ix8.copy()

    if try6.any():
        t6 = np.flatnonzero(try6)
        v6 = al_a[t6]
        a0_6 = np.floor(in_lo[t6] + 0.5).astype(np.int64)
        a1_6 = np.floor(in_hi[t6] + 0.5).astype(np.int64)
        a0_6 = np.minimum(a0_6, a1_6)
        f0 = a0_6.astype(np.float64)
        f1 = a1_6.astype(np.float64)
        diff6 = f1 - f0
        sc6 = np.where(diff6 > 0, 5.0 / np.where(diff6 > 0, diff6, 1.0), 0.0)
        step6 = diff6 * 0.2

        lo_ext = v6 <= (f0[:, None] * 0.5)
        hi_ext = (~lo_ext) & (v6 >= ((f1[:, None] + 255.0) * 0.5))
        mid = (~lo_ext) & (~hi_ext)
        p6 = np.clip(np.floor((v6 - f0[:, None]) * sc6[:, None] + 0.5), 0, 5).astype(np.int64)
        ix6_mid = np.where(diff6[:, None] == 0, 0, np.where(p6 == 0, 0, np.where(p6 == 5, 1, p6 + 1)))
        d6_mid = np.where(diff6[:, None] == 0, v6 - f0[:, None], v6 - (f0[:, None] + p6 * step6[:, None]))
        ix6 = np.where(lo_ext, 6, np.where(hi_ext, 7, ix6_mid))
        bd6 = np.where(lo_ext, v6 * v6, np.where(hi_ext, (v6 - 255.0) ** 2, d6_mid * d6_mid))
        err6 = bd6.sum(1)
        win = err6 < err8[t6]
        if win.any():
            wt = t6[win]
            final_a0[wt] = a0_6[win]
            final_a1[wt] = a1_6[win]
            final_ix[wt] = ix6[win]

    mul = (8 ** np.arange(8, dtype=np.int64))[None, :]
    acc0 = (final_ix[:, 0:8] * mul).sum(1)
    acc1 = (final_ix[:, 8:16] * mul).sum(1)
    out[idx_act, 0] = final_a0
    out[idx_act, 1] = final_a1
    out[idx_act, 2] = acc0 & 255
    out[idx_act, 3] = (acc0 >> 8) & 255
    out[idx_act, 4] = (acc0 >> 16) & 255
    out[idx_act, 5] = acc1 & 255
    out[idx_act, 6] = (acc1 >> 8) & 255
    out[idx_act, 7] = (acc1 >> 16) & 255
    return out


# ------------------------------------------------------------------ Container Framing & Solid Packing
def _wrap_chunks(chunks: list[bytes], raw_chunks: bool) -> bytes:
    if raw_chunks:
        cbytes = chunks
    else:
        cbytes = [v2.lzma_chunk(c) for c in chunks]
    head = bytearray(b"GMOT" + bytes([VERSION, len(cbytes)]))
    for cb in cbytes:
        head += struct.pack("<I", len(cb))
    return bytes(head) + b"".join(cbytes)


def strip_blob_to_raw(blob: bytes) -> bytes:
    """Convert a standalone compressed GMOT v3 blob to FLAG_RAW_CHUNKS for solid GMOP packing."""
    assert blob[:5] == b"GMOT\x03"
    nch = blob[5]
    sizes = struct.unpack_from(f"<{nch}I", blob, 6)
    pos = 6 + 4 * nch
    raw_chunks = []
    for sz in sizes:
        raw_chunks.append(v2.unlzma(blob[pos:pos + sz]))
        pos += sz
    # Set FLAG_RAW_CHUNKS (bit 2) in chunk 0 flags byte (offset 6 in chunk 0 header: HHBBBBBB -> flags is byte 6)
    c0 = bytearray(raw_chunks[0])
    c0[6] |= FLAG_RAW_CHUNKS
    raw_chunks[0] = bytes(c0)
    return _wrap_chunks(raw_chunks, raw_chunks=True)


def pack_solid_gmop(raw_blobs: list[bytes]) -> tuple[bytes, list[tuple[int, int]]]:
    """Concatenate raw GMOT v3 blobs into one LZMA-alone GMOP v1 pack. Returns (pack_bytes, [(off, len), ...])."""
    slices: list[tuple[int, int]] = []
    buf = bytearray()
    for rb in raw_blobs:
        slices.append((len(buf), len(rb)))
        buf += rb
    return SOLID_MAGIC + v2.lzma_chunk(bytes(buf)), slices


def unpack_solid_gmop(pack_bytes: bytes) -> bytes:
    assert pack_bytes[:5] == SOLID_MAGIC, "not GMOP v1"
    return v2.unlzma(pack_bytes[5:])


# ------------------------------------------------------------------ Encoders (Single, Multi, Delta)
def encode_v3(
    v,
    rgba: np.ndarray,
    *,
    mode: int,
    sub_c: bool,
    keep_alpha: bool,
    step: float,
    chroma_step: float | None = None,
    alpha_step: float | None = None,
    preview_side: int = SINGLE_LEVEL_MAX,
    raw_chunks: bool = False,
) -> tuple[bytes, list[np.ndarray]]:
    """Encode a single-frame, single-face VTF to GMOT v3. Returns (blob, reconstructed_full_planes)."""
    h, w = rgba.shape[:2]
    if mode != MODE_YCBCR:
        sub_c = False
    if sub_c and (w < 16 or h < 16 or (w & 1) or (h & 1)):
        sub_c = False
    planes = rgba_to_planes(rgba, mode, keep_alpha)
    n_planes = len(planes)
    base_n = base_plane_count(mode)

    step_f = float(np.float32(step))
    cstep_f = float(np.float32(chroma_step if chroma_step is not None else step_f * 1.45))
    astep_f = float(np.float32(alpha_step if alpha_step is not None else max(4.0, step_f * 0.85)))

    steps = []
    qmats = []
    for pi in range(n_planes):
        if pi == 0:
            steps.append(step_f)
            qmats.append(0 if mode in (MODE_YCBCR, MODE_GRAY) else 2)
        elif mode == MODE_YCBCR and pi in (1, 2):
            steps.append(cstep_f)
            qmats.append(1)
        elif pi < base_n:
            steps.append(step_f)
            qmats.append(2)
        else:
            steps.append(astep_f)
            qmats.append(2)

    # Single-level <= 1024px (P=0), 2-level progressive pyramid for >= 2048px (down to 512px preview)
    P = 0
    if max(w, h) > preview_side:
        sw, sh = w, h
        while max(sw, sh) > PYRAMID_PREVIEW_SIDE and min(sw, sh) >= 16 and (sw % 2 == 0) and (sh % 2 == 0):
            sw //= 2
            sh //= 2
            P += 1

    out_fmt, mips, out_flags = _out_fmt_mips(v, keep_alpha)
    hdr = stripped_vtf_header(v, out_fmt, w, h, mips, flags=out_flags, frames=1, faces=1)

    flags_byte = (FLAG_SUB_C if sub_c else 0) | (FLAG_ALPHA if keep_alpha else 0) | (FLAG_RAW_CHUNKS if raw_chunks else 0)

    c0 = bytearray()
    c0 += struct.pack("<HHBBBBBB", w, h, n_planes, mode, flags_byte, P, 1, 1)
    for st in steps:
        c0 += struct.pack("<f", st)
    c0 += struct.pack("<I", len(hdr)) + hdr
    c0 += struct.pack("<BB", out_fmt, mips)

    # Build pyramid inputs (if P > 0)
    pyr = [[p] for p in planes]
    for _ in range(P):
        for pi in range(n_planes):
            pyr[pi].append(downsample_2x(pyr[pi][-1]))
    # pyr[pi][P] is coarsest (preview)

    cur_rec: list[np.ndarray] = []
    for pi in range(n_planes):
        pl = pyr[pi][P]
        if mode == MODE_YCBCR and sub_c and pi in (1, 2):
            pl = downsample_2x(pl)
        qstep_lvl = steps[pi] * (0.85 if P > 0 else 1.0)
        rec, modes, qzz = encode_plane_intra8(pl, qstep_lvl, qmats[pi], 0.25)
        c0 += pack_plane(modes, qzz)
        if mode == MODE_YCBCR and sub_c and pi in (1, 2):
            rec = upsample_2x_bilinear(rec, pyr[pi][P].shape[0], pyr[pi][P].shape[1])
        cur_rec.append(rec)

    chunks = [bytes(c0)]
    for lvl in range(P - 1, -1, -1):
        clvl = bytearray()
        for pi in range(n_planes):
            target_pl = pyr[pi][lvl]
            pred_up = upsample_2x_bilinear(cur_rec[pi], target_pl.shape[0], target_pl.shape[1])
            resid = target_pl - pred_up
            if mode == MODE_YCBCR and sub_c and pi in (1, 2):
                resid_s = downsample_2x(resid)
                rec_r, qzz_r = encode_plane_resid8(resid_s, steps[pi], 3, 0.28)
                clvl += pack_plane(None, qzz_r)
                cur_rec[pi] = pred_up + upsample_2x_bilinear(rec_r, target_pl.shape[0], target_pl.shape[1])
            else:
                qmid = 3 if (mode in (MODE_YCBCR, MODE_GRAY) and pi < base_n) else 2
                rec_r, qzz_r = encode_plane_resid8(resid, steps[pi], qmid, 0.28)
                clvl += pack_plane(None, qzz_r)
                cur_rec[pi] = pred_up + rec_r
        chunks.append(bytes(clvl))

    return _wrap_chunks(chunks, raw_chunks=raw_chunks), cur_rec


def encode_multi_v3(
    v,
    slices_rgba: list[np.ndarray],
    *,
    mode: int,
    sub_c: bool,
    keep_alpha: bool,
    step: float,
    chroma_step: float | None = None,
    alpha_step: float | None = None,
    raw_chunks: bool = False,
) -> bytes:
    """Encode a cubemap (faces in 6..7) or animated multi-frame (frames > 1) VTF into GMOT v3."""
    h, w = slices_rgba[0].shape[:2]
    if mode != MODE_YCBCR:
        sub_c = False
    if sub_c and (w < 16 or h < 16 or (w & 1) or (h & 1)):
        sub_c = False
    base_n = base_plane_count(mode)
    n_planes = base_n + (1 if keep_alpha else 0)

    step_f = float(np.float32(step))
    cstep_f = float(np.float32(chroma_step if chroma_step is not None else step_f * 1.45))
    astep_f = float(np.float32(alpha_step if alpha_step is not None else max(4.0, step_f * 0.85)))
    steps, qmats = [], []
    for pi in range(n_planes):
        if pi == 0:
            steps.append(step_f); qmats.append(0 if mode in (MODE_YCBCR, MODE_GRAY) else 2)
        elif mode == MODE_YCBCR and pi in (1, 2):
            steps.append(cstep_f); qmats.append(1)
        elif pi < base_n:
            steps.append(step_f); qmats.append(2)
        else:
            steps.append(astep_f); qmats.append(2)

    out_fmt, mips, out_flags = _out_fmt_mips(v, keep_alpha)
    hdr = stripped_vtf_header(v, out_fmt, w, h, mips, flags=out_flags, frames=v.frames, faces=v.faces)

    flags_byte = (FLAG_MULTI | (FLAG_SUB_C if sub_c else 0) |
                  (FLAG_ALPHA if keep_alpha else 0) | (FLAG_RAW_CHUNKS if raw_chunks else 0))

    c0 = bytearray()
    c0 += struct.pack("<HHBBBBBB", w, h, n_planes, mode, flags_byte, 0, v.frames, v.faces)
    for st in steps:
        c0 += struct.pack("<f", st)
    c0 += struct.pack("<I", len(hdr)) + hdr
    c0 += struct.pack("<BB", out_fmt, mips)

    for sl in slices_rgba:
        pls = rgba_to_planes(sl, mode, keep_alpha)
        for pi in range(n_planes):
            pl = pls[pi]
            if mode == MODE_YCBCR and sub_c and pi in (1, 2):
                pl = downsample_2x(pl)
            _rec, modes, qzz = encode_plane_intra8(pl, steps[pi], qmats[pi], 0.25)
            c0 += pack_plane(modes, qzz)

    return _wrap_chunks([bytes(c0)], raw_chunks=raw_chunks)


def encode_delta_v3(
    v,
    rgba: np.ndarray,
    base_planes: list[np.ndarray],
    *,
    mode: int,
    sub_c: bool,
    keep_alpha: bool,
    step: float,
    chroma_step: float | None = None,
    alpha_step: float | None = None,
    raw_chunks: bool = False,
) -> tuple[bytes, list[np.ndarray]]:
    """Encode target VTF as affine + sparse residual delta from reconstructed base_planes."""
    h, w = rgba.shape[:2]
    if mode != MODE_YCBCR:
        sub_c = False
    if sub_c and (w < 16 or h < 16 or (w & 1) or (h & 1)):
        sub_c = False
    tgt_planes = rgba_to_planes(rgba, mode, keep_alpha)
    n_planes = len(tgt_planes)
    assert len(base_planes) == n_planes and base_planes[0].shape == (h, w)
    base_n = base_plane_count(mode)

    step_f = float(np.float32(step))
    cstep_f = float(np.float32(chroma_step if chroma_step is not None else step_f * 1.45))
    astep_f = float(np.float32(alpha_step if alpha_step is not None else max(4.0, step_f * 0.85)))
    steps, qmats = [], []
    for pi in range(n_planes):
        if pi == 0:
            steps.append(step_f); qmats.append(0 if mode in (MODE_YCBCR, MODE_GRAY) else 2)
        elif mode == MODE_YCBCR and pi in (1, 2):
            steps.append(cstep_f); qmats.append(1)
        elif pi < base_n:
            steps.append(step_f); qmats.append(2)
        else:
            steps.append(astep_f); qmats.append(2)

    # Fit per-plane optimal linear affine pred = a * base + b
    scales, biases = [], []
    for pi in range(n_planes):
        bp = base_planes[pi]
        tp = tgt_planes[pi]
        bm, tm = float(bp.mean()), float(tp.mean())
        bv = float(np.mean((bp - bm) ** 2))
        if bv > 1.0:
            cov = float(np.mean((bp - bm) * (tp - tm)))
            a = max(-2.0, min(2.0, cov / bv))
        else:
            a = 0.0
        b = tm - a * bm
        scales.append(float(np.float32(a)))
        biases.append(float(np.float32(b)))

    out_fmt, mips, out_flags = _out_fmt_mips(v, keep_alpha)
    hdr = stripped_vtf_header(v, out_fmt, w, h, mips, flags=out_flags, frames=1, faces=1)
    flags_byte = (FLAG_DELTA | (FLAG_SUB_C if sub_c else 0) |
                  (FLAG_ALPHA if keep_alpha else 0) | (FLAG_RAW_CHUNKS if raw_chunks else 0))

    c0 = bytearray()
    c0 += struct.pack("<HHBBBBBB", w, h, n_planes, mode, flags_byte, 0, 1, 1)
    for st in steps:
        c0 += struct.pack("<f", st)
    for a, b in zip(scales, biases):
        c0 += struct.pack("<ff", a, b)
    c0 += struct.pack("<I", len(hdr)) + hdr
    c0 += struct.pack("<BB", out_fmt, mips)

    rec_planes = []
    for pi in range(n_planes):
        pred = scales[pi] * base_planes[pi] + biases[pi]
        resid = tgt_planes[pi] - pred
        if mode == MODE_YCBCR and sub_c and pi in (1, 2):
            rs = downsample_2x(resid)
            rec_r, qzz_r = encode_plane_resid8(rs, steps[pi], qmats[pi], 0.25)
            c0 += pack_plane(None, qzz_r)
            rec_planes.append(pred + upsample_2x_bilinear(rec_r, h, w))
        else:
            rec_r, qzz_r = encode_plane_resid8(resid, steps[pi], qmats[pi], 0.25)
            c0 += pack_plane(None, qzz_r)
            rec_planes.append(pred + rec_r)

    return _wrap_chunks([bytes(c0)], raw_chunks=raw_chunks), rec_planes


# ------------------------------------------------------------------ Decoder Mirror (bit-exact with decoder.lua)
def _read_chunks(blob: bytes) -> tuple[list[bytes], bool]:
    assert blob[:5] == b"GMOT\x03", "not GMOT v3"
    nch = blob[5]
    sizes = struct.unpack_from(f"<{nch}I", blob, 6)
    pos = 6 + 4 * nch
    raw_c = []
    for sz in sizes:
        raw_c.append(blob[pos:pos + sz])
        pos += sz
    # Peek chunk 0: if not LZMA (i.e. raw chunks), detect by trying unlzma? No: check if raw_chunks flag is known!
    # Wait: an LZMA-alone header ALWAYS has byte 0 == 0x03 (lc=3,lp=0,pb=0) and bytes 1..5 == dict_size (0x01000000)!
    # Whereas raw chunk 0 has w,h (bytes 0..4, >= 16) and flags (byte 6) with FLAG_RAW_CHUNKS (4)!
    # Even cleaner: check if first chunk is raw by verifying struct header + FLAG_RAW_CHUNKS!
    is_raw = False
    if len(raw_c[0]) >= 10:
        w0, h0, npl, md, flg, p_lvl, fr, fc = struct.unpack_from("<HHBBBBBB", raw_c[0], 0)
        if (flg & FLAG_RAW_CHUNKS) and 4 <= w0 <= 16384 and 4 <= h0 <= 16384 and 1 <= npl <= 4 and md <= 3 and fr >= 1 and fc >= 1:
            is_raw = True
    if is_raw:
        return raw_c, True
    return [v2.unlzma(c) for c in raw_c], False


def decode_planes_v3(blob: bytes, preview=False, base_planes: list[np.ndarray] | None = None):
    """Decode GMOT v3 blob to planes and metadata.
    Returns (slices_planes, meta_dict) where slices_planes is list of plane-lists (len = frames * faces).
    """
    chunks, _ = _read_chunks(blob)
    s = chunks[0]
    w, h, n_planes, mode, flags, P, frames, faces = struct.unpack_from("<HHBBBBBB", s, 0)
    pos = 10
    steps = list(struct.unpack_from(f"<{n_planes}f", s, pos)); pos += 4 * n_planes
    sub_c = bool(flags & FLAG_SUB_C)
    has_alpha = bool(flags & FLAG_ALPHA)
    is_delta = bool(flags & FLAG_DELTA)
    is_multi = bool(flags & FLAG_MULTI)
    scales, biases = None, None
    if is_delta:
        ab = struct.unpack_from(f"<{2 * n_planes}f", s, pos); pos += 8 * n_planes
        scales = [ab[2 * i] for i in range(n_planes)]
        biases = [ab[2 * i + 1] for i in range(n_planes)]
    hlen = struct.unpack_from("<I", s, pos)[0]; pos += 4
    header = s[pos:pos + hlen]; pos += hlen
    out_fmt, mips = struct.unpack_from("<BB", s, pos); pos += 2

    base_n = base_plane_count(mode)
    qmats = []
    for pi in range(n_planes):
        if pi == 0:
            qmats.append(0 if mode in (MODE_YCBCR, MODE_GRAY) else 2)
        elif mode == MODE_YCBCR and pi in (1, 2):
            qmats.append(1)
        else:
            qmats.append(2)

    # Determine target drop
    if preview is True:
        if P > 0:
            drop = P
        elif max(w, h) > PYRAMID_PREVIEW_SIDE and not is_multi:
            drop = 0
            sw, sh = w, h
            while max(sw, sh) > PYRAMID_PREVIEW_SIDE and min(sw, sh) >= 8:
                sw //= 2; sh //= 2; drop += 1
        else:
            drop = 0
    elif isinstance(preview, (int, float)) and not isinstance(preview, bool):
        drop = max(0, int(preview))
        while drop > 0 and (w >> drop < 4 or h >> drop < 4):
            drop -= 1
    else:
        drop = 0

    n_slices = frames * faces if is_multi else 1
    all_slices = []
    for _sl in range(n_slices):
        hw_p = (max(1, h >> P), max(1, w >> P))
        cur = []
        for pi in range(n_planes):
            qstep_lvl = steps[pi] * (0.85 if P > 0 else 1.0)
            ph, pw = hw_p
            if mode == MODE_YCBCR and sub_c and pi in (1, 2):
                ch, cw = ph // 2, pw // 2
                pl, pos = unpack_and_decode_plane(s, pos, ch, cw, qstep_lvl, qmats[pi])
                pl = upsample_2x_bilinear(pl, ph, pw)
            else:
                pl, pos = unpack_and_decode_plane(s, pos, ph, pw, qstep_lvl, qmats[pi])
            if is_delta:
                assert base_planes is not None, "delta blob requires base_planes"
                pl = scales[pi] * base_planes[pi] + biases[pi] + pl
            cur.append(pl)

        # Pyramid refinements (if P > 0 and drop < P)
        stop_lvl = min(drop, P)
        for cidx, lvl in enumerate(range(P - 1, stop_lvl - 1, -1), start=1):
            sc = chunks[cidx]
            cpos = 0
            lh, lw = max(1, h >> lvl), max(1, w >> lvl)
            for pi in range(n_planes):
                pred_up = upsample_2x_bilinear(cur[pi], lh, lw)
                if mode == MODE_YCBCR and sub_c and pi in (1, 2):
                    rpl, cpos = unpack_and_decode_plane(sc, cpos, lh // 2, lw // 2, steps[pi], 3)
                    cur[pi] = pred_up + upsample_2x_bilinear(rpl, lh, lw)
                else:
                    qmid = 3 if (mode in (MODE_YCBCR, MODE_GRAY) and pi < base_n) else 2
                    rpl, cpos = unpack_and_decode_plane(sc, cpos, lh, lw, steps[pi], qmid)
                    cur[pi] = pred_up + rpl

        # If drop > P (e.g. single-level 1024 preview downsample to 512), box-downsample
        extra_drop = max(0, drop - P)
        for _ in range(extra_drop):
            cur = [downsample_2x(p) for p in cur]
        all_slices.append(cur)

    out_w, out_h = max(1, w >> drop), max(1, h >> drop)
    out_mips = mips if (drop == 0 or mips <= 1) else max(1, mips - drop)
    if drop > 0:
        hb = bytearray(header)
        struct.pack_into("<HH", hb, 16, out_w, out_h)
        struct.pack_into("<B", hb, 56, out_mips)
        header = bytes(hb)

    meta = {
        "w": out_w, "h": out_h, "full_w": w, "full_h": h, "n_planes": n_planes,
        "mode": mode, "flags": flags, "P": P, "drop": drop,
        "frames": frames, "faces": faces, "has_alpha": has_alpha,
        "out_fmt": out_fmt, "mips": out_mips, "header": header,
    }
    return all_slices, meta


def _encode_slice_level(planes: list[np.ndarray], w: int, h: int, mode: int, has_alpha: bool, out_fmt: int) -> bytes:
    rgb = planes_to_rgb(planes, mode)
    if out_fmt in v2.RAW_ORDER:
        a = np.clip(planes[-1] + 128.0, 0.0, 255.0) if has_alpha else np.full((h, w), 255.0)
        rgba = np.concatenate([rgb, a[..., None], np.full((h, w, 1), 255.0)], axis=-1)
        order = list(v2.RAW_ORDER[out_fmt])
        return np.floor(np.clip(rgba[..., order], 0.0, 255.0) + 0.5).astype(np.uint8).tobytes()
    cb = lua_dxt1_v3(v2.blocks(rgb, w, h), is_normal=(mode in (MODE_HEMIOCT, MODE_FULLOCT)))
    if has_alpha:
        a = np.clip(planes[-1] + 128.0, 0.0, 255.0)
        ab = lua_alpha_v3(v2.blocks(a[..., None], w, h)[..., 0])
        return np.concatenate([ab, cb], axis=1).tobytes()
    return cb.tobytes()


def lua_vtf_v3(blob: bytes, preview=False, base_planes: list[np.ndarray] | None = None) -> bytes:
    """Exact bit-for-bit Python mirror of decoder.lua's GMOT v3 output VTF."""
    all_slices, meta = decode_planes_v3(blob, preview=preview, base_planes=base_planes)
    w, h = meta["w"], meta["h"]
    mode, has_alpha, out_fmt, mips = meta["mode"], meta["has_alpha"], meta["out_fmt"], meta["mips"]

    levels = []
    cur_slices = [list(sl) for sl in all_slices]
    cw, ch = w, h
    for m in range(mips):
        parts = [_encode_slice_level(sl, cw, ch, mode, has_alpha, out_fmt) for sl in cur_slices]
        levels.append(b"".join(parts))
        if m < mips - 1:
            nw, nh = max(1, cw // 2), max(1, ch // 2)
            for si in range(len(cur_slices)):
                cur_slices[si] = [v2.down2(p, cw, ch)[0] for p in cur_slices[si]]
            cw, ch = nw, nh

    return meta["header"] + b"".join(reversed(levels))
