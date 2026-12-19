"""Perceptual rate-distortion parameter selection for GMOT v3 (HQ `stream` & Compact `stream_max`).

Reuses VMT alpha analysis from texture_stream.choose (alpha_uses, read_vmts) and selects:
- Native plane mode: YCbCr (4:2:0 or 4:4:4 adaptive), Grayscale Y-only, Hemisphere-Oct normal,
  or Full-Sphere-Oct normal (recovering nz < 0 normal maps).
- Perceptual quantization step via 4-step binary search on C++ AVX2 SSIM + PSNR + Normal angle.
- Anti-grain floor preventing pure stochastic noise maps from blowing up to near-lossless steps.
"""
from __future__ import annotations

import math
import re

import numpy as np

from . import choose as choose_v2
from . import codec as v2
from . import codec_v3 as v3

STEPS_V3 = (3.0, 4.0, 5.2, 6.8, 8.8, 11.2, 14.0, 17.5, 22.0, 27.5, 34.0, 42.0, 52.0, 64.0, 80.0, 100.0)
ALPHA_STEPS_V3 = (3.0, 4.5, 6.5, 9.0, 12.5, 17.0, 23.0, 31.0, 42.0, 56.0, 76.0, 100.0)
NORMAL_NAME_RE = re.compile(r"(_nm|_normal|_bump|_ddn)(?:\.vtf)?$", re.IGNORECASE)

MAX_MULTI_SLICES = 128


def eligible_v3(v) -> str | None:
    """None when GMOT v3 can encode this VTF, else the reason it stays a VTF."""
    if v.fmt not in choose_v2.STREAM_FORMATS:
        return "format"
    if v.depth > 1:
        return "volume"
    n_slices = v.frames * v.faces
    if n_slices > 1:
        if n_slices > MAX_MULTI_SLICES:
            return "animated"
        if min(v.width, v.height) < 32 or v.width * v.height * n_slices < 64 * 64:
            return "size"
        return None
    if min(v.width, v.height) < choose_v2.MIN_SIDE:
        return "size"
    return None


def _targets_for(target: float, is_raw: bool) -> tuple[float, float, float, float, float]:
    """Return (ssim_target, psnr_floor, normal_target_db, chroma_420_psnr, grain_step_floor)."""
    if is_raw:
        return 0.985, max(39.5, target), max(40.0, target), 38.0, 2.0
    if target >= 33.5:
        return 0.945, 31.5, 35.0, 35.0, 6.8
    if target <= 31.5:
        return 0.928, 29.8, 33.0, 33.5, 8.8
    t = (target - 31.5) / 2.0
    return (
        0.928 + t * (0.945 - 0.928),
        29.8 + t * (31.5 - 29.8),
        33.0 + t * (35.0 - 33.0),
        33.5 + t * (35.0 - 33.5),
        8.8 + t * (6.8 - 8.8),
    )


def _sparse_fg_mask_rgb(rgb: np.ndarray) -> np.ndarray | None:
    """When >=65% of pixels share a flat background (reticles, crosshairs, decals, HUD icons),
    return a boolean mask of foreground pixels so quality metrics are not diluted by empty background."""
    h, w = rgb.shape[:2]
    st = max(1, min(h, w) // 64)
    bg = np.median(rgb[::st, ::st].reshape(-1, 3), axis=0)
    fg = np.max(np.abs(rgb - bg), axis=-1) > 8.0
    cnt = int(np.count_nonzero(fg))
    if 8 <= cnt < int(fg.size * 0.35):
        return fg
    return None


def _sparse_fg_mask_plane(plane: np.ndarray) -> np.ndarray | None:
    """Boolean foreground mask for sparse single-channel planes (e.g. scope crosshair alpha)."""
    h, w = plane.shape
    st = max(1, min(h, w) // 64)
    bg = float(np.median(plane[::st, ::st]))
    fg = np.abs(plane - bg) > 8.0
    cnt = int(np.count_nonzero(fg))
    if 8 <= cnt < int(fg.size * 0.35):
        return fg
    return None


def detect_mode_v3(rgba: np.ndarray, use: dict | None, path_hint: str = "",
                   chroma_420_psnr: float = 35.0) -> tuple[int, bool]:
    """Choose (mode, sub_c) among YCbCr (4:2:0 / 4:4:4), Grayscale, HemiOct, and FullOct."""
    rgb = rgba[..., :3]
    roles = set(use["roles"]) if use else set()

    is_normal = roles == {"normal"}
    if not is_normal and not roles:
        is_normal = (v2.psnr(v2.normal_z(rgb[..., 0], rgb[..., 1]), rgb[..., 2]) >= 45.0
                     and float(rgb[..., 2].mean()) > 170.0)
    if not is_normal and path_hint and NORMAL_NAME_RE.search(path_hint) and "base" not in roles:
        n = rgb / 127.5 - 1.0
        mag = np.sqrt((n * n).sum(-1))
        if float(rgb[..., 2].mean()) > 155.0 and float(np.abs(mag - 1.0).mean()) < 0.16:
            is_normal = True

    if is_normal:
        n0 = v2.unit_normals_numpy(rgb)
        neg_z = float(np.mean(n0[..., 2] < 127.5))
        return (v3.MODE_FULLOCT if neg_z > 0.01 else v3.MODE_HEMIOCT), False

    # Pure / near-pure grayscale check (allows minor DXT1 RGB565 green-channel rounding noise,
    # while preserving sparse saturated accents like red reticle dots/chevrons or gauge needles!)
    rg = np.abs(rgb[..., 0] - rgb[..., 1])
    gb = np.abs(rgb[..., 1] - rgb[..., 2])
    rb = np.abs(rgb[..., 0] - rgb[..., 2])
    chroma_max = np.maximum(np.maximum(rg, gb), rb)
    if (float(chroma_max.mean()) < 2.2
            and float(np.percentile(chroma_max, 99.0)) < 12.0
            and int(np.count_nonzero(chroma_max >= 24.0)) < 4):
        return v3.MODE_GRAY, False

    h, w = rgb.shape[:2]
    if w < 16 or h < 16 or (w & 1) or (h & 1):
        return v3.MODE_YCBCR, False

    # Adaptive 4:2:0 vs 4:4:4: keep 4:4:4 when chroma subsampling blurs crisp colored details/reticles
    y, cb, cr = v3.rgb_to_ycbcr(rgb)
    cb_up = v3.upsample_2x_bilinear(v3.downsample_2x(cb), h, w)
    cr_up = v3.upsample_2x_bilinear(v3.downsample_2x(cr), h, w)
    rgb_420 = np.clip(v3.ycbcr_to_rgb(y, cb_up, cr_up), 0.0, 255.0)
    mse = float(np.mean((rgb - rgb_420) ** 2))
    fg = _sparse_fg_mask_rgb(rgb)
    if fg is not None:
        mse = max(mse, float(np.mean((rgb[fg] - rgb_420[fg]) ** 2)))
    p420 = 99.0 if mse <= 1e-12 else 10.0 * math.log10((255.0 * 255.0) / mse)
    return v3.MODE_YCBCR, (p420 >= chroma_420_psnr)


def _binsearch_largest(grid, predicate) -> tuple[float, object]:
    """Find largest step in ascending `grid` where predicate(step) returns (ok=True, info)."""
    lo, hi = -1, len(grid)
    best_info = None
    while hi - lo > 1:
        mid = (lo + hi) // 2
        ok, info = predicate(grid[mid])
        if ok:
            lo = mid
            best_info = info
        else:
            hi = mid
    if lo < 0:
        _, info = predicate(grid[0])
        return grid[0], info
    return grid[lo], best_info


def choose_v3(v, rgba: np.ndarray, use: dict | None, target: float, path_hint: str = "") -> dict:
    """Select GMOT v3 mode, chroma subsampling, quantization steps, and expected quality."""
    is_raw = v.fmt not in (13, 15, 14)
    ssim_tgt, psnr_flr, nrm_tgt, c420_thr, grain_floor = _targets_for(target, is_raw)

    aw = use["w"] if use else 1.0
    if isinstance(rgba, list):
        has_alpha = bool(v.fmt in choose_v2.ALPHA_FORMATS and aw is not None and
                         any(float(sl[..., 3].min()) < 255.0 for sl in rgba))
        # Pick highest-variance slice to drive step selection
        rep = max(rgba, key=lambda sl: float(np.var(sl[..., :3])))
    else:
        has_alpha = bool(v.fmt in choose_v2.ALPHA_FORMATS and aw is not None and float(rgba[..., 3].min()) < 255.0)
        rep = rgba

    mode, sub_c = detect_mode_v3(rep, use, path_hint=path_hint, chroma_420_psnr=c420_thr)
    rgb = rep[..., :3]
    h, w = rgb.shape[:2]

    if mode in (v3.MODE_HEMIOCT, v3.MODE_FULLOCT):
        full_oct = (mode == v3.MODE_FULLOCT)
        p0, p1 = v3.normals_to_fulloct(rgb) if full_oct else v3.normals_to_hemioct(rgb)
        n0_ref = v2.unit_normals_numpy(rgb)
        max_ang = 2.85 if target >= 33.5 else 3.35
        if is_raw:
            max_ang = 1.2

        def eval_norm(st: float):
            r0, _, _ = v3.encode_plane_intra8(p0, st, 2, 0.25)
            r1, _, _ = v3.encode_plane_intra8(p1, st, 2, 0.25)
            p_db, deg = v3.normal_error(n0_ref, r0, r1, full_oct=full_oct)
            return (p_db >= nrm_tgt and deg <= max_ang), (p_db, deg)

        step, (rgb_db, nrm_deg) = _binsearch_largest(STEPS_V3, eval_norm)
        chroma_step = step
        ssim_val = None
    elif mode == v3.MODE_GRAY:
        y = 0.299 * rgb[..., 0] + 0.587 * rgb[..., 1] + 0.114 * rgb[..., 2] - 128.0
        y_ref = y + 128.0
        fg_y = _sparse_fg_mask_plane(y_ref)
        # Detect stochastic micro-grain so noise-only detail maps don't blow up to step=3
        hf = float(np.mean(np.abs(2.0 * y[:, 1:-1] - y[:, :-2] - y[:, 2:]))) if w >= 4 else 0.0
        grid = tuple(s for s in STEPS_V3 if s >= grain_floor) if (hf > 14.0 and not is_raw and fg_y is None) else STEPS_V3
        if not grid:
            grid = STEPS_V3[-1:]

        def eval_gray(st: float):
            ry, _, _ = v3.encode_plane_intra8(y, st, 0, 0.25)
            rec_y = np.clip(ry + 128.0, 0.0, 255.0)
            p_db, ss = v3.ssim_psnr_plane(y_ref, rec_y)
            ok = (ss >= ssim_tgt and p_db >= psnr_flr) or (hf > 14.0 and not is_raw and fg_y is None and p_db >= psnr_flr + 1.0)
            if ok and fg_y is not None:
                fmse = float(np.mean((y_ref[fg_y] - rec_y[fg_y]) ** 2))
                fg_db = 99.0 if fmse <= 1e-12 else 10.0 * math.log10((255.0 * 255.0) / fmse)
                if fg_db < psnr_flr:
                    ok = False
            return ok, (p_db, ss)

        step, (rgb_db, ssim_val) = _binsearch_largest(grid, eval_gray)
        chroma_step = step
        nrm_deg = None
    else:
        y, cb, cr = v3.rgb_to_ycbcr(rgb)
        cb_in = v3.downsample_2x(cb) if sub_c else cb
        cr_in = v3.downsample_2x(cr) if sub_c else cr
        fg_rgb = _sparse_fg_mask_rgb(rgb)
        hf = float(np.mean(np.abs(2.0 * y[:, 1:-1] - y[:, :-2] - y[:, 2:]))) if w >= 4 else 0.0
        grid = tuple(s for s in STEPS_V3 if s >= grain_floor) if (hf > 14.0 and not is_raw and fg_rgb is None) else STEPS_V3
        if not grid:
            grid = STEPS_V3[-1:]
        c_mul = 1.45 if not is_raw else 1.15

        def eval_col(st: float):
            ry, _, _ = v3.encode_plane_intra8(y, st, 0, 0.25)
            rcb, _, _ = v3.encode_plane_intra8(cb_in, st * c_mul, 1, 0.25)
            rcr, _, _ = v3.encode_plane_intra8(cr_in, st * c_mul, 1, 0.25)
            if sub_c:
                rcb = v3.upsample_2x_bilinear(rcb, h, w)
                rcr = v3.upsample_2x_bilinear(rcr, h, w)
            rec_rgb = np.clip(v3.ycbcr_to_rgb(ry, rcb, rcr), 0.0, 255.0)
            p_db, ss = v3.ssim_psnr_rgb(rgb, rec_rgb)
            ok = (ss >= ssim_tgt and p_db >= psnr_flr) or (hf > 14.0 and not is_raw and fg_rgb is None and p_db >= psnr_flr + 1.0)
            if ok and fg_rgb is not None:
                fmse = float(np.mean((rgb[fg_rgb] - rec_rgb[fg_rgb]) ** 2))
                fg_db = 99.0 if fmse <= 1e-12 else 10.0 * math.log10((255.0 * 255.0) / fmse)
                if fg_db < psnr_flr:
                    ok = False
            return ok, (p_db, ss)

        step, (rgb_db, ssim_val) = _binsearch_largest(grid, eval_col)
        chroma_step = float(np.float32(step * c_mul))
        nrm_deg = None

    alpha_step = None
    alpha_db = None
    if has_alpha:
        a = rep[..., 3] - 128.0
        a_ref = rep[..., 3]
        fg_a = _sparse_fg_mask_plane(a_ref)
        a_tgt = max(30.0, (target if not is_raw else choose_v2.RAW_TARGET) + 20.0 * math.log10(max(aw, 0.05))) - choose_v2.ALPHA_RELIEF_DB

        def eval_a(ast: float):
            ra, _, _ = v3.encode_plane_intra8(a, ast, 2, 0.25)
            rec_a = np.clip(ra + 128.0, 0.0, 255.0)
            p_db, _ = v3.ssim_psnr_plane(a_ref, rec_a)
            ok = p_db >= a_tgt
            if ok and fg_a is not None:
                fmse = float(np.mean((a_ref[fg_a] - rec_a[fg_a]) ** 2))
                fg_db = 99.0 if fmse <= 1e-12 else 10.0 * math.log10((255.0 * 255.0) / fmse)
                if fg_db < a_tgt:
                    ok = False
            return ok, p_db

        alpha_step, alpha_db = _binsearch_largest(ALPHA_STEPS_V3, eval_a)

    return {
        "mode": mode,
        "sub_c": bool(sub_c),
        "normal": mode in (v3.MODE_HEMIOCT, v3.MODE_FULLOCT),
        "alpha": bool(has_alpha),
        "step": float(step),
        "chroma_step": float(chroma_step),
        "drop": 1 if sub_c else 0,
        "alpha_step": float(alpha_step) if alpha_step is not None else None,
        "rgb_db": round(float(rgb_db), 2),
        "alpha_db": round(float(alpha_db), 2) if alpha_db is not None else None,
        "ssim": round(float(ssim_val), 4) if ssim_val is not None else None,
        "normal_deg": round(float(nrm_deg), 2) if nrm_deg is not None else None,
    }
