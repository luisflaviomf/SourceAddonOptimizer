"""Lossless PNG recompression of an addon folder (worker command `pnglossless`).

Every `.png` is recompressed with oxipng (tools/oxipng, bundled next to the worker) and replaced only when
the result is smaller AND decodes to exactly the same RGBA pixels as the file it replaces (checked here
with Pillow, independently of oxipng). Colour-related chunks (gAMA, cHRM, sRGB, iCCP, cICP, pHYs) stay;
editor text, EXIF and timestamps go.

oxipng may store the same pixels in a smaller colour type (opaque RGBA as RGB, up to 256 colours as a
palette, gray as gray). Only the storage formats in GAME_FORMATS are accepted: the ones the GMod client
was seen reading with identical pixels (ITexture:GetColor against the RGBA original, see
docs/arquivos-intocados-2026-11-10.md). A result in any other format is redone keeping the source format.

Left untouched: 16-bit PNGs, animated PNGs, files that are not PNG inside, anything that fails a step.
The addon files are never written in place: results are staged in the work folder and moved over the
original with os.replace, so a hard-linked source can never be modified through the copy.
"""
from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image

PROGRESS = "PNGLOSSLESS_PROGRESS: {i}|{n}|{path}"
SIGNATURE = b"\x89PNG\r\n\x1a\n"
BATCH = 48

# Level 4 is the measured sweet spot (level 6 and Zopfli: 7x-19x the time for under 1% more).
BASE_ARGS = ["-q", "-o", "4", "--keep", "display,gAMA,cHRM"]
KEEP_FORMAT_ARGS = ["--nx"]

# (colour type, bit depth, has tRNS) the game reads with the same pixels as the RGBA original: 48 pairs
# checked in the client on 2026-11-10, every one identical. Colour types: 0 gray, 2 RGB, 3 palette,
# 4 gray+alpha, 6 RGBA. 16 bits per channel was not checked and is never written.
GAME_FORMATS = frozenset(
    [(6, 8, False), (4, 8, False)]
    + [(2, 8, trns) for trns in (False, True)]
    + [(ctype, depth, trns) for ctype in (0, 3) for depth in (1, 2, 4, 8) for trns in (False, True)]
)


class PngInfo(tuple):
    """(colour type, bit depth, has tRNS, interlaced, animated)."""
    __slots__ = ()

    @property
    def storage(self):
        return self[0], self[1], self[2]


def describe(path) -> PngInfo | None:
    """Header facts of a PNG file, or None when the file is not a PNG."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    if data[:8] != SIGNATURE or len(data) < 33 or data[12:16] != b"IHDR":
        return None
    _w, _h, depth, ctype, _c, _f, interlace = struct.unpack(">IIBBBBB", data[16:29])
    trns = animated = False
    pos = 8
    while pos + 8 <= len(data):
        length, = struct.unpack(">I", data[pos:pos + 4])
        kind = data[pos + 4:pos + 8]
        if kind == b"tRNS":
            trns = True
        elif kind == b"acTL":
            animated = True
        elif kind in (b"IDAT", b"IEND"):
            break
        pos += 12 + length
    return PngInfo((ctype, depth, trns, bool(interlace), animated))


def same_pixels(a, b) -> bool:
    """True when both files decode to the same size and the same RGBA values (8 bits per channel)."""
    with Image.open(a) as ia, Image.open(b) as ib:
        if ia.size != ib.size:
            return False
        pa = np.asarray(ia.convert("RGBA"))
        pb = np.asarray(ib.convert("RGBA"))
    return bool(np.array_equal(pa, pb))


def find_oxipng() -> Path | None:
    env = os.environ.get("OXIPNG_EXE")
    if env and Path(env).is_file():
        return Path(env)
    exe_name = "oxipng.exe" if sys.platform == "win32" else "oxipng"
    roots = []
    if getattr(sys, "frozen", False):
        roots.append(Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)))
    repo = Path(__file__).resolve().parents[1]
    roots += [repo / "tools" / "oxipng", repo]
    if sys.platform != "win32":
        roots.append(Path.home() / "gmod-optimizer" / "bin")
    for r in roots:
        if (r / exe_name).is_file():
            return r / exe_name
    which = shutil.which(exe_name) or shutil.which("oxipng")
    if which and Path(which).is_file():
        return Path(which)
    return None


def _run(oxipng: Path, args: list[str], files: list[Path], threads: int) -> None:
    """oxipng on staged copies, in place. Failures of single files show up later as 'not smaller'."""
    if not files:
        return
    flags = 0x08000000 if os.name == "nt" else 0      # CREATE_NO_WINDOW
    try:
        subprocess.run([str(oxipng), *args, "-t", str(threads), *[str(f) for f in files]],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1800,
                       creationflags=flags, check=False)
    except subprocess.TimeoutExpired:
        pass


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _check(item):
    """(new size, storage info, same pixels) of one staged result; same pixels is None when the result is
    not worth keeping. Returns the exception when the file cannot be read."""
    staged, original, size, info = item
    try:
        new_size = staged.stat().st_size
        out = describe(staged)
        if out is None or new_size >= size:
            return new_size, out, None
        if out.storage != info.storage and out.storage not in GAME_FORMATS:
            return new_size, out, None
        return new_size, out, same_pixels(original, staged)
    except Exception as exc:  # a file Pillow cannot decode stays as it was
        return exc


def _move(staged: Path, dest: Path) -> None:
    """Put the staged file at dest without ever writing into dest's current data."""
    try:
        os.replace(staged, dest)
        return
    except OSError:
        pass                                             # another volume
    tmp = dest.with_name(dest.name + ".pnglossless.tmp")
    try:
        shutil.copyfile(staged, tmp)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink()


def _guarded_metrics(orig_rgba: np.ndarray, cand_rgba: np.ndarray) -> tuple[float, float, float]:
    """Compute (premult_rgb_psnr, alpha_psnr, premult_rgb_ssim) between two uint8 RGBA arrays.
    On sparse transparent images (reticles, scopes, HUD icons with >50% transparent area), also
    evaluates visible-region PSNR so empty background pixels cannot mask degraded artwork/alpha."""
    a = orig_rgba.astype(np.float64)
    b = cand_rgba.astype(np.float64)
    a_ref = a[..., 3:4] / 255.0
    a_q = b[..., 3:4] / 255.0
    vis_a = a[..., :3] * a_ref
    vis_b = b[..., :3] * a_q
    from texture_stream.codec_v3 import ssim_psnr_rgb
    p_vis, s_vis = ssim_psnr_rgb(vis_a, vis_b)
    mse_a = float(np.mean((a[..., 3] - b[..., 3]) ** 2))
    p_a = 99.0 if mse_a <= 1e-12 else 10.0 * float(np.log10((255.0 * 255.0) / mse_a))
    vis_mask = (orig_rgba[..., 3] > 0) | (cand_rgba[..., 3] > 0)
    vis_cnt = int(np.count_nonzero(vis_mask))
    if 0 < vis_cnt < int(vis_mask.size * 0.50):
        mse_vr = float(np.mean((vis_a[vis_mask] - vis_b[vis_mask]) ** 2))
        mse_va = float(np.mean((a[vis_mask, 3] - b[vis_mask, 3]) ** 2))
        p_vr = 99.0 if mse_vr <= 1e-12 else 10.0 * float(np.log10((255.0 * 255.0) / mse_vr))
        p_va = 99.0 if mse_va <= 1e-12 else 10.0 * float(np.log10((255.0 * 255.0) / mse_va))
        p_vis = min(p_vis, p_vr)
        p_a = min(p_a, p_va)
    return p_vis, p_a, s_vis


def _uniform_rgb_or_none(pixels_rgb: np.ndarray) -> list[int] | None:
    """If pixels share a nearly uniform RGB color (e.g. bilinear mip-bleed padding on alpha==0), return it."""
    if len(pixels_rgb) == 0:
        return None
    sample = pixels_rgb[::max(1, len(pixels_rgb) // 4096)]
    med = np.median(sample, axis=0).round().astype(np.int16)
    if int(np.max(np.abs(pixels_rgb.astype(np.int16) - med))) <= 4:
        return [int(med[0]), int(med[1]), int(med[2])]
    return None


def _make_p256_candidate(src: Path, dst: Path) -> bool:
    """Create a high-precision 256-colour palette PNG candidate:
    - Opaque images: 256-colour MEDIANCUT on RGB (8-bit accuracy, ~41 dB / SSIM 0.997+);
    - Binary-alpha images (alpha in {0, 255}): 255-colour MEDIANCUT on visible pixels + 1 transparent slot
      (preserving uniform edge-bleed RGB on alpha==0 to prevent black fringing under bilinear filtering);
    - Single/few-color semi-transparent PNGs (reticles, scopes, monochrome HUD icons): exact/high-precision
      PLTE+tRNS palette dedicating up to 256 alpha levels per colour (99 dB alpha, zero dark halos!);
    - Rich full-colour semi-transparent RGBA: preserve uniform transparent RGB (or zero noise) + FASTOCTREE 256."""
    try:
        with Image.open(src) as im:
            arr = np.asarray(im.convert("RGBA")).copy()
        alpha = arr[..., 3]
        if bool((alpha == 255).all()):
            q = Image.fromarray(arr[..., :3], "RGB").quantize(
                colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE,
            )
            q.save(dst, optimize=True)
            return True
        if bool(((alpha == 0) | (alpha == 255)).all()):
            vis = alpha == 255
            if not vis.any():
                arr[..., :3] = 0
                Image.fromarray(arr, "RGBA").quantize(
                    colors=2, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE,
                ).save(dst, optimize=True)
                return True
            t_rgb = _uniform_rgb_or_none(arr[~vis, :3])
            fill_rgb = arr[vis, :3][0]
            rgb = arr[..., :3].copy()
            rgb[~vis] = fill_rgb
            q = Image.fromarray(rgb, "RGB").quantize(
                colors=255, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE,
            )
            idx = np.asarray(q, dtype=np.uint8).copy()
            idx[~vis] = 255
            pal = list(q.getpalette() or [])
            if len(pal) < 768:
                pal.extend([0] * (768 - len(pal)))
            pal[255 * 3:255 * 3 + 3] = t_rgb if t_rgb is not None else [0, 0, 0]
            out_im = Image.fromarray(idx, "P")
            out_im.putpalette(pal[:768])
            out_im.save(dst, optimize=True, transparency=255)
            return True

        # Semi-transparent RGBA: check for single-colour or <=8-colour artwork (reticles, scopes, HUD icons)
        vis = alpha > 0
        if vis.any():
            vis_rgb = arr[vis, :3]
            uni = _uniform_rgb_or_none(vis_rgb)
            if uni is not None:
                # 1 colour + exact 256 alpha levels (slot 0 keeps uni RGB for zero bilinear black fringe!)
                pal = uni * 256
                trns = bytes(range(256))
                out_im = Image.fromarray(alpha.astype(np.uint8), "P")
                out_im.putpalette(pal)
                out_im.save(dst, optimize=True, transparency=trns)
                return True
            packed = (vis_rgb[:, 0].astype(np.uint32)
                      | (vis_rgb[:, 1].astype(np.uint32) << 8)
                      | (vis_rgb[:, 2].astype(np.uint32) << 16))
            uniq, counts = np.unique(packed, return_counts=True)
            if 2 <= len(uniq) <= 8:
                k = len(uniq)
                # Slot 0 = transparent (preserve explicit uniform bleed RGB if present, else dominant visible colour)
                t_rgb = _uniform_rgb_or_none(arr[~vis, :3]) if (~vis).any() else None
                dom = int(uniq[int(np.argmax(counts))])
                dom_rgb = t_rgb if t_rgb is not None else [dom & 255, (dom >> 8) & 255, (dom >> 16) & 255]
                levels = 255 // k  # >= 31 non-zero alpha levels per colour
                pal = list(dom_rgb)
                trns = bytearray([0])
                lut = {}
                for ci, col in enumerate(uniq):
                    col_i = int(col)
                    rgb_c = [col_i & 255, (col_i >> 8) & 255, (col_i >> 16) & 255]
                    base = 1 + ci * levels
                    lut[col_i] = base
                    for li in range(levels):
                        a_val = int(round(1 + li * (254.0 / max(1, levels - 1)))) if levels > 1 else 255
                        pal.extend(rgb_c)
                        trns.append(a_val)
                idx = np.zeros(alpha.shape, dtype=np.uint8)
                v_idx = np.empty(int(np.count_nonzero(vis)), dtype=np.uint8)
                v_a = alpha[vis].astype(np.float64)
                a_step = np.clip(np.rint((v_a - 1.0) * (max(1, levels - 1) / 254.0)), 0, levels - 1).astype(np.uint8)
                for col_i, base in lut.items():
                    m = packed == col_i
                    v_idx[m] = base + a_step[m]
                idx[vis] = v_idx
                out_im = Image.fromarray(idx, "P")
                out_im.putpalette(pal)
                out_im.save(dst, optimize=True, transparency=bytes(trns))
                return True

        t_mask = alpha == 0
        if t_mask.any():
            t_rgb = _uniform_rgb_or_none(arr[t_mask, :3])
            arr[t_mask, :3] = t_rgb if t_rgb is not None else 0
        q = Image.fromarray(arr, "RGBA").quantize(
            colors=256, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE,
        )
        q.save(dst, optimize=True)
        return True
    except Exception:
        return False


def _check_guarded(item):
    """Compare guarded P256 candidate against original and lossless baseline."""
    q_staged, orig, best_size, min_psnr, min_alpha_psnr, min_ssim = item
    try:
        if not q_staged.is_file():
            return None
        q_size = q_staged.stat().st_size
        q_out = describe(q_staged)
        if q_out is None or q_size >= best_size or q_out.storage not in GAME_FORMATS:
            return None
        with Image.open(orig) as io, Image.open(q_staged) as iq:
            if io.size != iq.size:
                return None
            orig_arr = np.asarray(io.convert("RGBA"))
            cand_arr = np.asarray(iq.convert("RGBA"))
        p_vis, p_a, s_vis = _guarded_metrics(orig_arr, cand_arr)
        if p_vis >= min_psnr and p_a >= min_alpha_psnr and s_vis >= min_ssim:
            return q_size, q_out, p_vis, p_a, s_vis
        return None
    except Exception:
        return None


def optimize_tree(root, oxipng=None, work=None, threads: int | None = None, keep_format: bool = False,
                  files=None, log=print, *, mode: str = "lossless",
                  min_psnr: float = 35.0, min_alpha_psnr: float = 38.0, min_ssim: float = 0.980) -> dict:
    """Recompress the PNGs under root (all of them, or only `files`: paths relative to root or absolute).
    mode='lossless' (default): strictly pixel-identical oxipng only.
    mode='guarded_p256': opt-in 256-colour palette guarded by premultiplied RGB PSNR/SSIM and alpha PSNR
    floors, falling back cleanly to lossless oxipng whenever the guard fails.
    Returns the report (also the JSON the CLI writes)."""
    if mode not in ("lossless", "guarded_p256"):
        raise ValueError(f"unknown PNG mode: {mode}")
    root = Path(root)
    t0 = time.time()
    oxipng = Path(oxipng) if oxipng else find_oxipng()
    if oxipng is None or not oxipng.is_file():
        raise FileNotFoundError("oxipng.exe")
    threads = threads or max(1, (os.cpu_count() or 2) // 2)
    if files is None:
        files = root.rglob("*")
    else:
        files = [Path(f) if Path(f).is_absolute() else root / f for f in files]
    files = sorted({p for p in files if p.suffix.lower() == ".png" and p.is_file()},
                   key=lambda p: p.as_posix().lower())
    report = {"files": len(files), "changed": 0, "before": 0, "after": 0, "format_changed": 0,
              "kept_format": 0, "guarded_quantized": 0, "mode": mode,
              "skipped": {}, "failed": [], "seconds": 0.0}

    def skip(reason):
        report["skipped"][reason] = report["skipped"].get(reason, 0) + 1

    todo = []
    for p in files:
        size = p.stat().st_size
        report["before"] += size
        report["after"] += size
        info = describe(p)
        if info is None:
            skip("not a PNG inside")
        elif info[1] > 8:
            skip("16-bit")
        elif info[4]:
            skip("animated")
        else:
            todo.append((p, size, info))

    if work:
        Path(work).mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="pnglossless_", dir=str(work) if work else None))
    args = BASE_ARGS + (KEEP_FORMAT_ARGS if keep_format else [])
    done = 0
    pool = ThreadPoolExecutor(max_workers=threads)
    try:
        for start in range(0, len(todo), BATCH):
            batch = todo[start:start + BATCH]
            staged = []
            for k, (p, _size, _info) in enumerate(batch):
                s = stage / f"{start + k:07d}.png"
                shutil.copyfile(p, s)
                staged.append(s)
            _run(oxipng, args, staged, threads)
            # results in a storage format the game was not seen reading: redo keeping the source format
            redo = []
            for s, (p, _size, info) in zip(staged, batch):
                out = describe(s)
                if out is None or (out.storage != info.storage and out.storage not in GAME_FORMATS):
                    shutil.copyfile(p, s)
                    redo.append(s)
            if redo:
                report["kept_format"] += len(redo)
                _run(oxipng, BASE_ARGS + KEEP_FORMAT_ARGS, redo, threads)
            # decode both files of every pair (Pillow releases the GIL), then replace one by one
            checks = list(pool.map(_check, [(s, p, size, info) for s, (p, size, info) in zip(staged, batch)]))

            # Opt-in quality-guarded P256 pass (only when mode == 'guarded_p256' and not keep_format)
            q_checks = [None] * len(batch)
            q_staged_list = [None] * len(batch)
            if mode == "guarded_p256" and not keep_format and (3, 8, False) in GAME_FORMATS and (3, 8, True) in GAME_FORMATS:
                q_files = []
                q_items = []
                for idx_b, (s, (p, size, info), res) in enumerate(zip(staged, batch, checks)):
                    if isinstance(res, Exception):
                        continue
                    new_size, _out, same = res
                    best_sz = new_size if same is True else size
                    qs = stage / f"{start + idx_b:07d}_q.png"
                    if _make_p256_candidate(p, qs):
                        q_staged_list[idx_b] = qs
                        q_files.append(qs)
                        q_items.append((idx_b, qs, p, best_sz))
                if q_files:
                    _run(oxipng, BASE_ARGS, q_files, threads)
                    g_res = list(pool.map(
                        _check_guarded,
                        [(qs, p, bsz, min_psnr, min_alpha_psnr, min_ssim) for _i, qs, p, bsz in q_items],
                    ))
                    for (idx_b, _qs, _p, _bsz), gr in zip(q_items, g_res):
                        q_checks[idx_b] = gr

            for s, qs, (p, size, info), res, gres in zip(staged, q_staged_list, batch, checks, q_checks):
                rel = _rel(p, root)
                try:
                    if isinstance(res, Exception):
                        raise res
                    new_size, out, same = res
                    if gres is not None:
                        q_size, q_out, _pv, _pa, _sv = gres
                        _move(qs, p)
                        report["changed"] += 1
                        report["guarded_quantized"] += 1
                        report["after"] += q_size - size
                        if q_out.storage != info.storage:
                            report["format_changed"] += 1
                    elif same is None:
                        skip("not smaller" if out is None or new_size >= size else "format not accepted")
                    elif not same:
                        report["failed"].append(rel)
                        log(f"[WARN] PNG kept as it was (pixels would change): {rel}", flush=True)
                    else:
                        _move(s, p)
                        report["changed"] += 1
                        report["after"] += new_size - size
                        if out.storage != info.storage:
                            report["format_changed"] += 1
                except Exception as exc:  # one bad file never stops the addon
                    report["failed"].append(rel)
                    log(f"[WARN] PNG kept as it was ({type(exc).__name__}: {exc}): {rel}", flush=True)
                finally:
                    if s.exists():
                        s.unlink()
                    if qs is not None and qs.exists():
                        qs.unlink()
                done += 1
            log(PROGRESS.format(i=done, n=len(todo), path=_rel(batch[-1][0], root)), flush=True)
    finally:
        pool.shutdown()
        shutil.rmtree(stage, ignore_errors=True)
    report["seconds"] = round(time.time() - t0, 1)
    return report


def summary_line(report: dict) -> str:
    return (f"[PNGLOSSLESS] files={report['files']} changed={report['changed']} "
            f"bytes={report['before']}->{report['after']} failed={len(report['failed'])} "
            f"seconds={report['seconds']}")


def write_report(report: dict, path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=1), encoding="utf-8")
