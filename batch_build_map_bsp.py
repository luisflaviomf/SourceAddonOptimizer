from __future__ import annotations

import argparse
import array
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import batch_scan_map_bsp
import bsp_repack
import map_fps


SUMMARY_NAME = "map_bsp_build_summary.json"
MAP_OUTPUT_SUFFIX = "_mapassets_optimized"


@dataclass
class RunConfig:
    root: Path
    work_dir: Path
    output_dir: Path
    cancel_file: Path | None = None
    compress: bool = True               # LZMA lumps and pakfile entries (the engine's own format, lossless)
    keep_vtx_variants: bool = False     # keep .dx80/.sw/.xbox/.360.vtx (the PC game only reads .dx90.vtx)
    gmad: Path | None = None            # also pack the output into <output>.gma with this gmad.exe
    jobs: int = 0                       # worker processes for the LZMA compression (0: automatic)
    fps: str = "none"                   # frame-rate edits (map_fps): none, balanced or max
    opt_models: bool = False            # optimize staged pakfile models (vvd_engine_exact + vcache/TRI_STRIP)
    opt_audio: bool = False             # optimize staged pakfile audio natively (MS-ADPCM/VorbisWAV/NMR-MP3)
    audio_profile: str = "balanced"     # native map audio quality profile (ultra_clean or balanced)


# Files the PC game never reads: model meshes for DirectX 8, software rendering and the consoles (only
# .dx90.vtx is loaded), and leftovers of the optimizers' own temporary files.
UNUSED_VTX = (".dx80.vtx", ".sw.vtx", ".xbox.vtx", ".360.vtx")
TEMP_PATTERNS = (
    ".texscreen.tmp", ".partial", "__split_vtf_tmp",
    ".vmtrepair.tmp", ".exact.tmp", ".modscreen.tmp",
    ".gmot_tmp", ".gmoa_tmp", ".mapopt.tmp",
)


def _is_temp(rel: str) -> bool:
    low = rel.lower()
    return any(p in low for p in TEMP_PATTERNS)


def _is_unused_vtx(rel: str, present: set[str]) -> bool:
    """an alternative mesh file of a model whose .dx90.vtx is there too"""
    low = rel.lower()
    for ext in UNUSED_VTX:
        if low.endswith(ext):
            return low[: -len(ext)] + ".dx90.vtx" in present
    return False


def _pak_key(name: str) -> str:
    """A pakfile name as the staging folder writes it: forward slashes, no leading or trailing slash, any case."""
    return name.replace("\\", "/").strip("/").lower()


def _collapse_slashes(name: str) -> str:
    return re.sub(r"/+", "/", _pak_key(name))


def _rebuilt_pak(original: list[tuple[str, bytes]], stage_dir: Path | None,
                 keep_vtx_variants: bool) -> tuple[list[tuple[str, bytes]], int]:
    """The pakfile to write: every entry of the original pakfile in its order, with the staged (optimized)
    bytes where the staging folder has the file and the original bytes where it does not (a name the scan
    could not stage keeps its bytes), then files the staging added. Temporary files of the optimizers and
    (unless kept) the model mesh files the PC game never reads are left out. -> (files, files left out)."""
    staged = {}
    if stage_dir is not None:
        for f in sorted(stage_dir.rglob("*"), key=lambda q: str(q).lower()):
            if f.is_file():
                staged[f.relative_to(stage_dir).as_posix().lower()] = f
    present = {_pak_key(n) for n, _d in original} | set(staged)
    out, seen, seen_collapsed, dropped = [], set(), set(), 0
    for name, data in original:
        key = _pak_key(name)
        if not keep_vtx_variants and _is_unused_vtx(key, present):
            dropped += 1
            continue
        f = staged.get(key) if key not in seen else None
        seen.add(key)
        seen_collapsed.add(_collapse_slashes(key))
        out.append((name, f.read_bytes() if f is not None else data))
    for key, f in staged.items():
        if key in seen or _collapse_slashes(key) in seen_collapsed:
            continue
        if _is_temp(key) or (not keep_vtx_variants and _is_unused_vtx(key, present)):
            dropped += 1
            continue
        out.append((f.relative_to(stage_dir).as_posix(), f.read_bytes()))
    return out, dropped


def _lost_entries(original: list[tuple[str, bytes]], rebuilt: list[tuple[str, bytes]],
                  keep_vtx_variants: bool) -> list[str]:
    """Names of the original pakfile missing from the rebuilt one, apart from the mesh files left out on
    purpose. Must be empty: a map is rebuilt only when nothing of its pakfile is lost (2026-11-14: a scan
    that stopped at a name it could not stage left 354 files of ttt_rio_triforce_a3 out)."""
    have = {_pak_key(n) for n, _d in rebuilt}
    present = {_pak_key(n) for n, _d in original}
    return [n for n, _d in original if _pak_key(n) not in have
            and (keep_vtx_variants or not _is_unused_vtx(_pak_key(n), present))]


def _drop_unused_files(root: Path, keep_vtx_variants: bool) -> tuple[int, int]:
    """Loose files of the output addon: the same rules as the pakfile. -> (files, bytes) removed."""
    present = {p.relative_to(root).as_posix().lower() for p in root.rglob("*") if p.is_file()}
    count = size = 0
    for p in list(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix().lower()
        if _is_temp(rel) or (not keep_vtx_variants and _is_unused_vtx(rel, present)):
            size += p.stat().st_size
            count += 1
            p.unlink()
    return count, size


def _find_native_vtx_lib(stem: str) -> Path | None:
    """Locate a meshoptimizer VTX shared library (`meshopt_stripify` or `meshopt_vcache`) on Windows/Linux."""
    repo = Path(__file__).resolve().parent
    roots = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            roots.append(Path(meipass))
        roots.append(Path(sys.executable).resolve().parent)
    roots += [repo / "tools" / "vtx", repo]
    if sys.platform == "win32":
        names = (f"{stem}.dll",)
    else:
        ext = ".dylib" if sys.platform == "darwin" else ".so"
        names = (f"lib{stem}{ext}", f"{stem}{ext}")
    for r in roots:
        for name in names:
            for cand in (r / name, r / "tools" / "vtx" / name):
                if cand.is_file():
                    return cand
    return None


def _make_vcache_stripifier(strip_lib: Path, vcache_lib: Path | None):
    """Wrap vtx_tristrip_optimizer._Stripifier so triangles pass through meshopt_optimizeVertexCacheStrip
    before meshopt_stripify: same oriented triangle multiset, shorter strips, better GPU post-transform cache."""
    import vtx_tristrip_optimizer

    base = vtx_tristrip_optimizer._Stripifier(strip_lib)
    if vcache_lib is None or not vcache_lib.is_file():
        return base, False
    try:
        vlib = ctypes.CDLL(str(vcache_lib.resolve()))
        u32p = ctypes.POINTER(ctypes.c_uint)
        vlib.probe_vcache_strip.argtypes = [u32p, u32p, ctypes.c_size_t, ctypes.c_size_t]
        vlib.probe_vcache_strip.restype = None
    except OSError:
        return base, False

    class _VCacheStripifier:
        def stripify(self, indices, vertex_count: int) -> tuple[int, ...]:
            if len(indices) >= 6 and len(indices) % 3 == 0:
                src_buf = array.array("I", indices)
                dst_buf = array.array("I", [0]) * len(src_buf)
                u32_arr = ctypes.c_uint * len(src_buf)
                vlib.probe_vcache_strip(
                    u32_arr.from_buffer(dst_buf),
                    u32_arr.from_buffer(src_buf),
                    len(src_buf),
                    vertex_count,
                )
                return base.stripify(dst_buf, vertex_count)
            return base.stripify(indices, vertex_count)

        def unstripify(self, indices) -> tuple[int, ...]:
            return base.unstripify(indices)

    return _VCacheStripifier(), True


def _optimize_one_vtx_vcache(args: tuple[str, str, str, str]) -> dict:
    """Worker helper: optimize a single .dx90.vtx with vcache + TRI_STRIP (preserving all LODs)."""
    path_s, root_s, strip_s, vcache_s = args
    import vtx_tristrip_optimizer

    path, root = Path(path_s), Path(root_s)
    strip_lib = Path(strip_s)
    vcache_lib = Path(vcache_s) if vcache_s else None
    rel = path.relative_to(root).as_posix()
    before = path.read_bytes()
    try:
        parsed = vtx_tristrip_optimizer.VtxReader(path, before).parse()
        strips = vtx_tristrip_optimizer._all_strips(parsed)
        if not strips:
            return {"path": rel, "status": "skipped", "before": len(before), "after": len(before)}
        if all(s.flags == vtx_tristrip_optimizer.TRI_STRIP for _g, s in strips):
            return {"path": rel, "status": "already_tristrip", "before": len(before), "after": len(before)}
        stripifier, used_vcache = _make_vcache_stripifier(strip_lib, vcache_lib)
        candidate, _rep = vtx_tristrip_optimizer.optimize_vtx_bytes(before, strip_lib, _stripifier=stripifier)
        vtx_tristrip_optimizer._write_atomic(path, candidate)
        return {
            "path": rel,
            "status": "optimized",
            "vcache": used_vcache,
            "before": len(before),
            "after": len(candidate),
        }
    except Exception as ex:  # noqa: BLE001 - keep original on any non-convertible VTX
        return {
            "path": rel,
            "status": "skipped",
            "reason": f"{type(ex).__name__}: {ex}",
            "before": len(before),
            "after": len(before),
        }


def optimize_map_models(
    root: Path,
    *,
    jobs: int = 1,
    keep_vtx_variants: bool = False,
) -> dict:
    """Losslessly optimize all models under `root` (staged pakfile OR loose map addon):
    - Drops obsolete .dx80/.sw/.xbox/.360.vtx variants (when .dx90.vtx exists)
    - Preserves EVERY author LOD (0..N) and 100% identical geometry/silhouettes (never uses GMOS on prop_static)
    - Snaps .vvd normals/tangents to Source's exact PackNormal_UBYTE4 steps (vvd_engine_exact)
    - Applies GPU vertex-cache optimization (meshopt_vcache) + exact TRI_STRIP (meshopt_stripify) on all .dx90.vtx
    """
    root = Path(root)
    models_dir = next((p for p in root.iterdir() if p.is_dir() and p.name.lower() == "models"), None)
    if models_dir is None:
        return {"skipped": "no_models_dir"}

    bytes_before = sum(p.stat().st_size for p in models_dir.rglob("*") if p.is_file())
    dropped_vtx_files, dropped_vtx_bytes = _drop_unused_files(models_dir, keep_vtx_variants)

    import vvd_engine_exact
    vvd_summary = vvd_engine_exact.optimize_tree(models_dir, jobs=max(1, jobs))

    vtx_paths = sorted(
        p for p in models_dir.rglob("*")
        if p.is_file() and p.name.lower().endswith(".dx90.vtx")
    )
    strip_lib = _find_native_vtx_lib("meshopt_stripify")
    vcache_lib = _find_native_vtx_lib("meshopt_vcache")
    vtx_opt = vtx_already = vtx_skipped = 0
    vtx_before = vtx_after = 0
    vcache_used = False
    if vtx_paths and strip_lib is not None:
        tasks = [(str(p), str(root), str(strip_lib), str(vcache_lib) if vcache_lib else "") for p in vtx_paths]
        if jobs > 1 and len(tasks) > 1:
            from texlab.jobs import process_pool
            with process_pool(min(jobs, len(tasks))) as pool:
                rows = list(pool.map(_optimize_one_vtx_vcache, tasks, chunksize=1))
        else:
            rows = [_optimize_one_vtx_vcache(t) for t in tasks]
        for r in rows:
            vtx_before += int(r.get("before", 0))
            vtx_after += int(r.get("after", 0))
            st = r.get("status")
            if st == "optimized":
                vtx_opt += 1
                vcache_used = vcache_used or bool(r.get("vcache"))
            elif st == "already_tristrip":
                vtx_already += 1
            else:
                vtx_skipped += 1

    bytes_after = sum(p.stat().st_size for p in models_dir.rglob("*") if p.is_file())
    return {
        "models_bytes_before": bytes_before,
        "models_bytes_after": bytes_after,
        "dropped_vtx_files": dropped_vtx_files,
        "dropped_vtx_bytes": dropped_vtx_bytes,
        "vvd_scanned": vvd_summary.scanned_files,
        "vvd_changed": vvd_summary.changed_files,
        "vtx_scanned": len(vtx_paths),
        "vtx_optimized": vtx_opt,
        "vtx_already_tristrip": vtx_already,
        "vtx_skipped": vtx_skipped,
        "vtx_vcache_used": vcache_used,
        "vtx_bytes_before": vtx_before,
        "vtx_bytes_after": vtx_after,
    }


def _atomic_write_mapopt(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".mapopt.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _decode_wav_bytes_via_ffmpeg(wav_bytes: bytes, target_sr: int, ch: int, ffmpeg_exe: str) -> bytes | None:
    """Decode WAV bytes (e.g. MS-ADPCM) back to PCM16 at `target_sr` Hz via ffmpeg."""
    from audio_stream.codec import parse_wav_header_and_loop

    cmd = [
        ffmpeg_exe, "-hide_banner", "-loglevel", "error",
        "-f", "wav", "-i", "pipe:0",
        "-ar", str(target_sr), "-ac", str(ch),
        "-map_metadata", "-1", "-fflags", "+bitexact",
        "-f", "wav", "-acodec", "pcm_s16le", "pipe:1",
    ]
    proc = subprocess.run(cmd, input=wav_bytes, capture_output=True)
    if proc.returncode != 0 or len(proc.stdout) < 44:
        return None
    meta = parse_wav_header_and_loop(proc.stdout)
    return proc.stdout[meta["data_off"]:meta["data_off"] + meta["data_size"]]


def _resample_wav_pcm16(wav, target_sr: int, ffmpeg_exe: str):
    """Resample PCM16 WavInfo to `target_sr` Hz via ffmpeg soxr (scaling loop_start proportionally)."""
    from audio_stream.codec import WavInfo, parse_wav_header_and_loop, write_pcm16_wav_bytes

    raw_wav = write_pcm16_wav_bytes(wav.pcm16, wav.sample_rate, wav.channels, has_loop=False)
    cmd = [
        ffmpeg_exe, "-hide_banner", "-loglevel", "error",
        "-f", "wav", "-i", "pipe:0",
        "-af", f"aresample={target_sr}:resampler=soxr:precision=28:internal_sample_fmt=dblp",
        "-ac", str(wav.channels),
        "-map_metadata", "-1", "-fflags", "+bitexact",
        "-f", "wav", "-acodec", "pcm_s16le", "pipe:1",
    ]
    proc = subprocess.run(cmd, input=raw_wav, capture_output=True)
    if proc.returncode != 0 or len(proc.stdout) < 44:
        return None
    meta = parse_wav_header_and_loop(proc.stdout)
    pcm = proc.stdout[meta["data_off"]:meta["data_off"] + meta["data_size"]]
    frames = len(pcm) // (2 * wav.channels)
    if frames < 4:
        return None
    loop_start = int(round(wav.loop_start * (target_sr / float(wav.sample_rate)))) if wav.has_loop else 0
    if loop_start >= frames:
        loop_start = max(0, frames - 1)
    return WavInfo(
        pcm16=pcm,
        frames=frames,
        channels=wav.channels,
        sample_rate=target_sr,
        has_loop=wav.has_loop,
        loop_start=loop_start,
        pcm_sha256="",
        orig_bytes=wav.orig_bytes,
    )


def _optimize_one_map_audio(task: tuple[str, str, str, str]) -> dict:
    """Optimize one map audio file (.wav/.mp3/.ogg) in-place using strictly native Source formats."""
    path_s, root_s, ffmpeg_exe, profile = task
    from audio_stream.codec import (
        PROFILES as AUDIO_PROFILES,
        available as gmoa_available,
        encode_msadpcm_wav,
        encode_vorbis_in_wav,
        eval_nmr_pcm16,
        parse_wav_header_and_loop,
        read_wav_pcm16,
        reencode_ogg_or_mp3_nmr_gated,
    )

    path, root = Path(path_s), Path(root_s)
    rel = path.relative_to(root).as_posix()
    ext = path.suffix.lower()
    before = path.stat().st_size
    if before < 4096:
        return {"path": rel, "status": "skipped", "reason": "small", "before": before, "after": before}

    p = AUDIO_PROFILES.get(profile, AUDIO_PROFILES["balanced"])
    try:
        if ext in (".mp3", ".ogg"):
            if not ffmpeg_exe or not gmoa_available():
                return {"path": rel, "status": "skipped", "reason": "no_tools", "before": before, "after": before}
            res = reencode_ogg_or_mp3_nmr_gated(path, ffmpeg_exe, nmr_gate=p["ogg_mp3_nmr_gate"])
            if res is None:
                return {"path": rel, "status": "kept", "before": before, "after": before}
            cand, metrics = res
            _atomic_write_mapopt(path, cand)
            return {
                "path": rel, "status": "optimized", "kind": ext[1:],
                "before": before, "after": len(cand), "nmr": metrics.get("nmr"),
            }

        if ext == ".wav":
            raw = path.read_bytes()
            if not raw.startswith(b"RIFF") or raw[8:12] != b"WAVE":
                return {"path": rel, "status": "skipped", "reason": "non_riff_wav", "before": before, "after": before}
            meta = parse_wav_header_and_loop(raw)
            if meta["sub_tag"] != 1:
                return {"path": rel, "status": "skipped", "reason": "already_compressed", "before": before, "after": before}
            wav = read_wav_pcm16(path, ffmpeg_exe or None)
            if wav.channels not in (1, 2) or wav.sample_rate not in (11025, 22050, 44100):
                return {"path": rel, "status": "skipped", "reason": "unsupported_format", "before": before, "after": before}

            # 1) Non-looped mono WAV -> native Vorbis-in-WAV (~10x smaller, C++ ambient_generic compatible)
            if not wav.has_loop and wav.channels == 1 and ffmpeg_exe and gmoa_available():
                vres = encode_vorbis_in_wav(wav, ffmpeg_exe, quality=p["vorbis_q"], nmr_gate=p["vorbis_nmr_gate"])
                if vres is not None and len(vres[0]) < int(before * 0.95):
                    _atomic_write_mapopt(path, vres[0])
                    return {
                        "path": rel, "status": "optimized", "kind": "vorbis_in_wav",
                        "before": before, "after": len(vres[0]), "nmr": vres[1].get("nmr"),
                    }

            # 2) Looped or stereo WAV (or mono fallback) -> C++17 7-predictor Source-loop-safe MS-ADPCM WAV
            if gmoa_available():
                ms_nmr_gate = p["vorbis_nmr_gate"] + 1.5
                candidates = []
                if wav.sample_rate == 44100 and ffmpeg_exe:
                    rs = _resample_wav_pcm16(wav, 22050, ffmpeg_exe)
                    if rs is not None:
                        candidates.append((rs, 22050))
                candidates.append((wav, wav.sample_rate))
                for cand_wav, coded_sr in candidates:
                    try:
                        ms_bytes = encode_msadpcm_wav(cand_wav, beam_width=8)
                    except Exception:
                        continue
                    if len(ms_bytes) >= int(before * 0.95):
                        continue
                    nmr_val = None
                    if ffmpeg_exe:
                        rec_pcm = _decode_wav_bytes_via_ffmpeg(ms_bytes, wav.sample_rate, wav.channels, ffmpeg_exe)
                        if rec_pcm is None:
                            continue
                        if len(rec_pcm) < len(wav.pcm16):
                            rec_pcm = rec_pcm + b"\x00" * (len(wav.pcm16) - len(rec_pcm))
                        else:
                            rec_pcm = rec_pcm[:len(wav.pcm16)]
                        metrics = eval_nmr_pcm16(wav.pcm16, rec_pcm, wav.channels, wav.sample_rate)
                        nmr_val = metrics["nmr"]
                        # Require stricter NMR gate for 22050 Hz downsampling; full-rate MS-ADPCM also passes
                        # when SDR >= 32 dB & LSD <= 0.8 (handles narrowband tones with empty Bark bands).
                        gate = ms_nmr_gate if coded_sr < wav.sample_rate else ms_nmr_gate + 4.0
                        nmr_ok = metrics["nmr"] <= gate and metrics["snmr"] <= gate + 5.0
                        sdr_ok = coded_sr == wav.sample_rate and metrics["sdr"] >= 32.0 and metrics["lsd"] <= 0.8
                        if not (nmr_ok or sdr_ok):
                            continue
                    _atomic_write_mapopt(path, ms_bytes)
                    return {
                        "path": rel, "status": "optimized", "kind": f"msadpcm_{coded_sr}",
                        "looped": wav.has_loop, "before": before, "after": len(ms_bytes), "nmr": nmr_val,
                    }
    except Exception as ex:  # noqa: BLE001 - never fail a map over one audio file
        return {"path": rel, "status": "error", "reason": f"{type(ex).__name__}: {ex}", "before": before, "after": before}

    return {"path": rel, "status": "kept", "before": before, "after": before}


def optimize_map_audio(
    root: Path,
    *,
    jobs: int = 1,
    ffmpeg_exe: str | None = None,
    profile: str = "balanced",
) -> dict:
    """Optimize audio under `root/sound/` (staged pakfile OR loose map addon) using strictly native Source
    formats (no Lua stubs / no Zero-Stub deletion, so C++ ambient_generic & soundscape always precache cleanly):
    - Non-looped mono WAV -> native Vorbis-in-WAV (PEAQ-NMR gated)
    - Looped / stereo WAV -> C++17 Source-compensated-loop 7-predictor MS-ADPCM WAV (PEAQ-NMR gated)
    - Existing .mp3 / .ogg -> PEAQ-NMR gated re-encode (Xing seekable for MP3)
    """
    root = Path(root)
    sound_dir = next((p for p in root.iterdir() if p.is_dir() and p.name.lower() == "sound"), None)
    if sound_dir is None:
        return {"skipped": "no_sound_dir"}

    from audio_stream.codec import find_ffmpeg
    ff = ffmpeg_exe or find_ffmpeg() or ""
    files = sorted(
        p for p in sound_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in (".wav", ".mp3", ".ogg")
    )
    if not files:
        return {"skipped": "no_audio_files"}

    tasks = [(str(p), str(root), ff, profile) for p in files]
    if jobs > 1 and len(tasks) > 1:
        with ThreadPoolExecutor(max_workers=min(jobs, len(tasks))) as pool:
            rows = list(pool.map(_optimize_one_map_audio, tasks))
    else:
        rows = [_optimize_one_map_audio(t) for t in tasks]

    before = sum(int(r["before"]) for r in rows)
    after = sum(int(r["after"]) for r in rows)
    by_kind: dict[str, int] = {}
    for r in rows:
        if r.get("status") == "optimized":
            k = str(r.get("kind", "other"))
            by_kind[k] = by_kind.get(k, 0) + 1
    return {
        "files_scanned": len(rows),
        "files_optimized": sum(1 for r in rows if r.get("status") == "optimized"),
        "bytes_before": before,
        "bytes_after": after,
        "by_kind": by_kind,
        "profile": profile,
    }


@dataclass
class BuildItem:
    relative_path: str
    source_bsp_path: str
    status: str
    reason: str
    eligible: bool = False
    reinjected: bool = False
    source_bsp_size: int = 0
    output_bsp_size: int = 0
    pak_offset: int = 0
    original_pak_size: int = 0
    rebuilt_pak_size: int = 0
    rebuilt_pak_path: str = ""
    rebuilt_pak_sha256: str = ""
    output_pak_sha256: str = ""
    pak_hash_match: bool = False
    pak_zip_valid_after: bool = False
    output_bsp_path: str = ""
    stage_dir: str = ""
    phase2_blockers: list[str] | None = None
    fps: dict | None = None                 # map_fps report: what the frame-rate edits changed
    staging_ok: bool = False                # the scan staged the whole pakfile (else it is kept as it is)


class MapBuildError(RuntimeError):
    pass


class CancelRequested(MapBuildError):
    pass


def _iso_now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _ts() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")


def _default_output_dir(root: Path) -> Path:
    parent = root.parent
    base = parent / f"{root.name}{MAP_OUTPUT_SUFFIX}"
    if not base.exists():
        return base
    return parent / f"{root.name}{MAP_OUTPUT_SUFFIX}_{_ts()}"


def _raise_if_cancelled(cancel_file: Path | None, *, context: str = "") -> None:
    if cancel_file and cancel_file.exists():
        message = "Cancelled by user"
        if context:
            message += f" during {context}"
        raise CancelRequested(message)


def _cleanup_cancel_file(cancel_file: Path | None) -> None:
    if not cancel_file:
        return
    try:
        if cancel_file.exists():
            cancel_file.unlink()
    except Exception:
        pass


def _load_scan_summary(config: RunConfig) -> dict:
    summary_path = config.work_dir / batch_scan_map_bsp.SUMMARY_NAME
    if not summary_path.exists():
        raise MapBuildError(f"Missing map scan summary: {summary_path}")

    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    root_from_summary = Path(summary.get("run", {}).get("root", "")).resolve()
    if root_from_summary != config.root.resolve():
        raise MapBuildError(
            f"Scan summary root does not match requested root. "
            f"Summary={root_from_summary} Requested={config.root.resolve()}"
        )
    return summary


def _hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()




def _sanitize_name(relative_path: str) -> str:
    return batch_scan_map_bsp._sanitize_stage_name(relative_path)












def _copy_root_to_temp_output(root: Path, temp_output_dir: Path) -> None:
    if temp_output_dir.exists():
        shutil.rmtree(temp_output_dir, ignore_errors=True)
    shutil.copytree(root, temp_output_dir, copy_function=shutil.copy2)


def _promote_output(temp_output_dir: Path, output_dir: Path) -> None:
    if output_dir.exists():
        raise MapBuildError(f"Final output directory already exists: {output_dir}")
    temp_output_dir.replace(output_dir)


def _revalidate_output_bsp(item: BuildItem, output_root: Path) -> None:
    final_bsp = output_root / Path(item.relative_path)
    if not final_bsp.exists():
        raise MapBuildError(f"Final output BSP missing after promotion: {final_bsp}")
    if _hash_file(final_bsp) != item.rebuilt_pak_sha256:
        raise MapBuildError(f"Final output BSP differs from the rebuilt one: {final_bsp.name}")
    item.output_bsp_path = str(final_bsp)
    item.output_bsp_size = final_bsp.stat().st_size


def _addon_folders(root: Path) -> list[Path]:
    """The addon folders under the output: root itself when it holds maps/ or addon.json, else every folder
    below (up to 3 levels) that does (an unpacked .gma lands in <archive>_extraido)."""
    def is_addon(p: Path) -> bool:
        return (p / "maps").is_dir() or (p / "addon.json").is_file()
    if is_addon(root):
        return [root]
    found, level = [], [root]
    for _ in range(3):
        nxt = []
        for d in level:
            for c in sorted(p for p in d.iterdir() if p.is_dir()):
                (found if is_addon(c) else nxt).append(c)
        level = nxt
    return found


def _pack_gma(folder: Path, gmad: Path) -> Path:
    """<folder>.gma made by gmad. A folder without addon.json gets one (title = folder name, type map):
    gmad will not pack without it."""
    import subprocess
    meta = folder / "addon.json"
    if not meta.exists():
        meta.write_text(json.dumps({"title": folder.name, "type": "map", "tags": [], "ignore": []}, indent=2),
                        encoding="utf-8")
        print("[BUILD] addon.json written (title = folder name, type map)")
    _thumbs_for_gma(folder)
    gma = folder.with_suffix(".gma") if folder.suffix == "" else folder.parent / (folder.name + ".gma")
    if gma.exists():
        gma.unlink()
    # -warninvalid: a file outside gmad's whitelist is left out of the .gma (the Workshop would refuse it
    # anyway) instead of failing the whole pack; the folder result keeps it.
    cmd = [str(gmad), "create", "-folder", str(folder), "-out", str(gma), "-warninvalid"]
    print("+ " + " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0 or not gma.exists():
        raise MapBuildError("gmad create failed: " + (proc.stdout + proc.stderr).strip()[-800:])
    left_out = _gmad_rejected(proc.stdout)
    if left_out:
        shown = ", ".join(left_out[:10]) + (f" (+{len(left_out) - 10})" if len(left_out) > 10 else "")
        print(f"[WARN] {len(left_out)} file(s) left out of {gma.name} (not allowed by gmad): {shown}")
    print(f"MAPBUILD_GMA: {gma}")
    return gma


def _thumbs_for_gma(folder: Path) -> None:
    """maps/<map>.png (old addons, mostly .bin) is not allowed in a .gma; the game shows the map icon from
    maps/thumb/<map>.png, so a copy goes there when the map has none."""
    maps = folder / "maps"
    if not maps.is_dir():
        return
    for png in sorted(maps.glob("*.png")):
        thumb = maps / "thumb" / png.name
        if (maps / (png.stem + ".bsp")).is_file() and not thumb.exists():
            thumb.parent.mkdir(exist_ok=True)
            shutil.copy2(png, thumb)
            print(f"[BUILD] map icon copied to maps/thumb/{png.name} (maps/{png.name} cannot go into a .gma)")


def _gmad_rejected(stdout: str) -> list[str]:
    """Files gmad -warninvalid skipped: each '[Not allowed by whitelist]' line follows the file's line."""
    lines = [line.strip() for line in stdout.splitlines()]
    return [lines[i - 1] for i, line in enumerate(lines) if i > 0 and line.startswith("[Not allowed")]


def _fps_edits(src: bytes, config: RunConfig) -> tuple[bytes, dict]:
    """map_fps.apply, with its report printed."""
    out, report = map_fps.apply(src, config.fps)
    changes = ", ".join(f"{k} {v}" for k, v in report.get("entities", {}).items() if v)
    print(f"[BUILD][FPS] {config.fps}: " + (changes or "nothing to change"))
    return out, report


def _load_stage_opt_summary(work_dir: Path) -> dict | None:
    path = work_dir / "map_stage_optimize_summary.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _build_item_from_scan(entry: dict) -> BuildItem:
    relative_path = str(entry.get("relative_path", "(unknown)"))
    blockers = [str(value) for value in entry.get("phase2_blockers", []) if str(value).strip()]
    eligible = bool(entry.get("phase2_candidate", False))

    if eligible:
        status = "pending"
        reason = "pending"
    else:
        status = "unsupported"
        reason = ", ".join(blockers) if blockers else str(entry.get("message", "not_eligible"))

    return BuildItem(
        relative_path=relative_path,
        source_bsp_path=str(entry.get("bsp_path", "")),
        status=status,
        reason=reason,
        eligible=eligible,
        source_bsp_size=int(entry.get("bsp_size", 0) or 0),
        pak_offset=int(entry.get("pak_offset", 0) or 0),
        original_pak_size=int(entry.get("pak_size", 0) or 0),
        stage_dir=str(entry.get("staging_dir", "")),
        staging_ok=str(entry.get("staging_status", "")) == "extracted",
        phase2_blockers=blockers,
    )


def _write_summary(summary_path: Path, summary: dict) -> None:
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")


def _scan_directory_bytes(root: Path) -> int:
    total, _ = batch_scan_map_bsp._scan_total_bytes(root, None)
    return total


def _build_summary(
    config: RunConfig,
    started_at: str,
    exit_code: int,
    cancelled: bool,
    scan_summary_path: Path,
    output_created: bool,
    output_temp_dir: Path,
    output_dir: Path,
    items: list[BuildItem],
) -> dict:
    finished_at = _iso_now()
    reinjected_items = [item for item in items if item.reinjected]
    output_exists = output_dir.exists()
    input_total = _scan_directory_bytes(config.root)
    output_total = _scan_directory_bytes(output_dir) if output_exists else 0
    original_bsp_total = sum(item.source_bsp_size for item in reinjected_items)
    output_bsp_total = sum(item.output_bsp_size for item in reinjected_items)
    original_pak_total = sum(item.original_pak_size for item in reinjected_items)
    rebuilt_pak_total = sum(item.rebuilt_pak_size for item in reinjected_items)
    addon_delta = output_total - input_total if output_exists else 0
    addon_delta_percent = round((addon_delta / input_total) * 100.0, 2) if output_exists and input_total > 0 else None

    return {
        "summary_version": 1,
        "run": {
            "root": str(config.root),
            "work_dir": str(config.work_dir),
            "scan_summary_path": str(scan_summary_path),
            "started_at": started_at,
            "finished_at": finished_at,
            "exit_code": exit_code,
            "cancelled": cancelled,
            "phase": "rebuild_whole_bsp",
            "output_created": output_created,
            "output_dir": str(output_dir) if output_exists else "",
            "temp_output_dir": str(output_temp_dir),
            "mode": "LZMA" if config.compress else "uncompressed",
        },
        "counts": {
            "bsp_total": len(items),
            "eligible_total": sum(1 for item in items if item.eligible),
            "reinjected_total": len(reinjected_items),
            "unsupported_total": sum(1 for item in items if item.status == "unsupported"),
            "failed_total": sum(1 for item in items if item.status == "failed"),
            "pending_total": sum(1 for item in items if item.status == "pending"),
        },
        "sizes": {
            "input_addon_total_bytes": input_total,
            "output_addon_total_bytes": output_total,
            "addon_delta_bytes": addon_delta,
            "addon_delta_percent": addon_delta_percent,
            "reinjected_source_bsp_total_bytes": original_bsp_total,
            "reinjected_output_bsp_total_bytes": output_bsp_total,
            "reinjected_source_pak_total_bytes": original_pak_total,
            "reinjected_output_pak_total_bytes": rebuilt_pak_total,
        },
        "items": [
            {
                "relative_path": item.relative_path,
                "source_bsp_path": item.source_bsp_path,
                "output_bsp_path": item.output_bsp_path,
                "status": item.status,
                "reason": item.reason,
                "eligible": item.eligible,
                "reinjected": item.reinjected,
                "source_bsp_size": item.source_bsp_size,
                "output_bsp_size": item.output_bsp_size,
                "pak_offset": item.pak_offset,
                "original_pak_size": item.original_pak_size,
                "rebuilt_pak_size": item.rebuilt_pak_size,
                "rebuilt_pak_path": item.rebuilt_pak_path,
                "rebuilt_pak_sha256": item.rebuilt_pak_sha256,
                "output_pak_sha256": item.output_pak_sha256,
                "pak_hash_match": item.pak_hash_match,
                "pak_zip_valid_after": item.pak_zip_valid_after,
                "stage_dir": item.stage_dir,
                "phase2_blockers": list(item.phase2_blockers or []),
                "fps": item.fps or {},
            }
            for item in items
        ],
    }


def run(config: RunConfig) -> int:
    started_at = _iso_now()
    scan_summary_path = config.work_dir / batch_scan_map_bsp.SUMMARY_NAME
    stage_opt_summary = _load_stage_opt_summary(config.work_dir)
    temp_output_dir = Path(str(config.output_dir) + ".__tmp")
    summary_path = config.work_dir / SUMMARY_NAME
    items: list[BuildItem] = []
    output_created = False

    print(f"MAPBUILD_WORK_DIR: {config.work_dir}")
    print(f"MAPBUILD_OUTPUT_DIR: {config.output_dir}")
    config.work_dir.mkdir(parents=True, exist_ok=True)

    try:
        print("== Step 1/6: Load summaries ==")
        scan_summary = _load_scan_summary(config)
        if stage_opt_summary is None:
            print("[WARN] No stage optimization summary: the pakfiles go back with the files as they were extracted")

        items = [_build_item_from_scan(entry) for entry in scan_summary.get("items", [])]
        eligible_items = [item for item in items if item.eligible]
        print(f"Eligible BSPs: {len(eligible_items)} / {len(items)}")
        if not eligible_items:
            summary = _build_summary(
                config=config,
                started_at=started_at,
                exit_code=0,
                cancelled=False,
                scan_summary_path=scan_summary_path,
                output_created=False,
                output_temp_dir=temp_output_dir,
                output_dir=config.output_dir,
                items=items,
            )
            _write_summary(summary_path, summary)
            print(f"MAPBUILD_SUMMARY: {summary_path}")
            return 0

        print("== Step 2/6: Prepare output copy ==")
        if temp_output_dir.exists():
            shutil.rmtree(temp_output_dir, ignore_errors=True)
        _copy_root_to_temp_output(config.root, temp_output_dir)

        print("== Step 3/6: Rebuild the BSPs (" + ("LZMA lumps and pakfile" if config.compress else "uncompressed") + ") ==")
        total = len(eligible_items)
        from texlab.jobs import auto_jobs, process_pool
        pool = process_pool(config.jobs or auto_jobs(0.4)) if config.compress else None
        map_fn = (lambda fn, items: pool.map(fn, items, chunksize=4)) if pool else map
        for index, item in enumerate(eligible_items, start=1):
            _raise_if_cancelled(config.cancel_file, context="BSP rebuild")
            print(f"=== ({index}/{total}) BSP: {item.relative_path}")

            source_bsp = Path(item.source_bsp_path)
            if not source_bsp.exists():
                item.status = "failed"
                item.reason = "source_bsp_missing"
                print(f"[BUILD][FAIL] {item.relative_path}: {item.reason}")
                continue

            stage_dir = Path(item.stage_dir) if item.stage_dir and item.staging_ok else None
            try:
                if stage_dir is not None and stage_dir.exists():
                    if config.opt_models:
                        mrep = optimize_map_models(
                            stage_dir,
                            jobs=config.jobs or 1,
                            keep_vtx_variants=config.keep_vtx_variants,
                        )
                        if not mrep.get("skipped"):
                            print(
                                f"[BUILD][MODELS] {item.relative_path}: "
                                f"{mrep['models_bytes_before']} -> {mrep['models_bytes_after']} bytes | "
                                f"vvd={mrep['vvd_changed']}/{mrep['vvd_scanned']} "
                                f"vtx={mrep['vtx_optimized']}/{mrep['vtx_scanned']} (vcache={mrep['vtx_vcache_used']})"
                            )
                    if config.opt_audio:
                        arep = optimize_map_audio(
                            stage_dir,
                            jobs=config.jobs or 1,
                            profile=config.audio_profile,
                        )
                        if not arep.get("skipped"):
                            print(
                                f"[BUILD][AUDIO] {item.relative_path}: "
                                f"{arep['bytes_before']} -> {arep['bytes_after']} bytes | "
                                f"opt={arep['files_optimized']}/{arep['files_scanned']} ({arep['by_kind']})"
                            )
                src_bytes = source_bsp.read_bytes()
                if item.stage_dir and not item.staging_ok:
                    print(f"[BUILD] {item.relative_path}: the staging did not finish; the pakfile keeps its files as they are")
                original = bsp_repack.pak_files(src_bytes)[0]
                pak, dropped = _rebuilt_pak(original, stage_dir if stage_dir is not None and stage_dir.exists() else None,
                                            config.keep_vtx_variants)
                lost = _lost_entries(original, pak, config.keep_vtx_variants)
                if lost:
                    raise MapBuildError(f"{len(lost)} file(s) of the pakfile would be lost: " + ", ".join(lost[:3]))
                if config.fps != "none":
                    src_bytes, fps_report = _fps_edits(src_bytes, config)
                    item.fps = fps_report
                out_bytes = bsp_repack.repack(src_bytes, pak, compress=config.compress, map_fn=map_fn)
                problems = bsp_repack.verify(src_bytes, out_bytes, pak)
                if problems:
                    raise MapBuildError("rebuilt BSP does not hold the expected content: " + ", ".join(problems[:5]))

                output_bsp = temp_output_dir / Path(item.relative_path)
                output_bsp.parent.mkdir(parents=True, exist_ok=True)
                tmp_out = output_bsp.with_name(output_bsp.name + ".partial")
                tmp_out.write_bytes(out_bytes)
                tmp_out.replace(output_bsp)

                lumps_out = bsp_repack.lumps(out_bytes)
                item.status = "reinjected"
                item.reason = "rebuilt_compressed" if config.compress else "rebuilt"
                item.reinjected = True
                item.rebuilt_pak_size = lumps_out[bsp_repack.LUMP_PAK][1]
                item.rebuilt_pak_sha256 = _hash_bytes(out_bytes)
                item.output_pak_sha256 = item.rebuilt_pak_sha256
                item.pak_hash_match = True
                item.pak_zip_valid_after = True
                item.output_bsp_path = str(output_bsp)
                item.output_bsp_size = len(out_bytes)

                print(
                    f"[BUILD][OK] {item.relative_path} | "
                    f"BSP {item.source_bsp_size} -> {item.output_bsp_size} | "
                    f"PAK {item.original_pak_size} -> {item.rebuilt_pak_size}"
                    + (f" | {dropped} unused file(s) left out of the pakfile" if dropped else "")
                )
            except Exception as ex:
                item.status = "failed"
                item.reason = f"{type(ex).__name__}: {ex}"
                item.output_bsp_path = str(temp_output_dir / Path(item.relative_path))
                print(f"[BUILD][FAIL] {item.relative_path}: {item.reason}")

        if pool is not None:
            pool.shutdown()
        removed, removed_bytes = _drop_unused_files(temp_output_dir, config.keep_vtx_variants)
        if removed:
            print(f"[BUILD] {removed} file(s) the PC game never reads removed from the addon ({removed_bytes} bytes)")

        print("== Step 4/6: Finalize output ==")
        if any(item.reinjected for item in items):
            if config.output_dir.exists():
                raise MapBuildError(f"Output directory already exists: {config.output_dir}")
            _promote_output(temp_output_dir, config.output_dir)
            output_created = True
            for item in items:
                if item.reinjected:
                    _revalidate_output_bsp(item, config.output_dir)
        else:
            shutil.rmtree(temp_output_dir, ignore_errors=True)

        gma_paths = []
        if output_created and config.gmad is not None:
            for addon in _addon_folders(config.output_dir):
                try:
                    gma_paths.append(_pack_gma(addon, config.gmad))
                except Exception as ex:  # noqa: BLE001 - the folder is the result; the .gma is a convenience
                    print(f"[WARN] .gma not created for {addon.name}: {ex}")

        print("== Step 5/6: Write summary ==")
        summary = _build_summary(
            config=config,
            started_at=started_at,
            exit_code=0,
            cancelled=False,
            scan_summary_path=scan_summary_path,
            output_created=output_created,
            output_temp_dir=temp_output_dir,
            output_dir=config.output_dir,
            items=items,
        )
        if gma_paths:
            summary["run"]["gma_paths"] = [str(p) for p in gma_paths]
            summary["sizes"]["gma_bytes"] = sum(p.stat().st_size for p in gma_paths)
        _write_summary(summary_path, summary)

        print("== Step 6/6: Complete ==")
        print(f"Reinjected BSPs: {summary['counts']['reinjected_total']}")
        print(f"Unsupported BSPs: {summary['counts']['unsupported_total']}")
        print(f"Failed BSPs: {summary['counts']['failed_total']}")
        print(f"MAPBUILD_SUMMARY: {summary_path}")
        return 0
    except CancelRequested:
        if temp_output_dir.exists():
            shutil.rmtree(temp_output_dir, ignore_errors=True)
        summary = _build_summary(
            config=config,
            started_at=started_at,
            exit_code=130,
            cancelled=True,
            scan_summary_path=scan_summary_path,
            output_created=False,
            output_temp_dir=temp_output_dir,
            output_dir=config.output_dir,
            items=items,
        )
        _write_summary(summary_path, summary)
        print(f"MAPBUILD_SUMMARY: {summary_path}")
        return 130
    except Exception as ex:
        if temp_output_dir.exists():
            shutil.rmtree(temp_output_dir, ignore_errors=True)
        summary = _build_summary(
            config=config,
            started_at=started_at,
            exit_code=1,
            cancelled=False,
            scan_summary_path=scan_summary_path,
            output_created=False,
            output_temp_dir=temp_output_dir,
            output_dir=config.output_dir,
            items=items,
        )
        summary["run"]["fatal_error"] = f"{type(ex).__name__}: {ex}"
        _write_summary(summary_path, summary)
        print(f"MAPBUILD_SUMMARY: {summary_path}")
        print(f"[ERROR] {type(ex).__name__}: {ex}")
        return 1
    finally:
        _cleanup_cancel_file(config.cancel_file)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Rebuild every BSP with its staged pakfile (whole file rewritten; "
                                             "LZMA lumps and pakfile entries, the engine's own lossless format).")
    ap.add_argument("root", help="Root folder that already contains extracted addon content")
    ap.add_argument("--work", required=True, help="Work dir that already contains map_bsp_scan_summary.json and staging")
    ap.add_argument("--out", default=None, help="Output addon folder (new folder, original is preserved)")
    ap.add_argument("--cancel-file", default=None, help="Optional cancel token file path")
    ap.add_argument("--no-compress", action="store_true", help="Write lumps and pakfile files uncompressed")
    ap.add_argument("--keep-vtx-variants", action="store_true",
                    help="Keep .dx80/.sw/.xbox/.360.vtx (the PC game only reads .dx90.vtx)")
    ap.add_argument("--gmad", default=None, help="Also pack the output folder into <output>.gma with this gmad.exe")
    ap.add_argument("--jobs", type=int, default=0, help="Worker processes for the compression (0: automatic)")
    ap.add_argument("--fps", choices=("none", "balanced", "max"), default="none",
                    help="Frame-rate edits of the map's entities (map_fps)")
    ap.add_argument("--opt-models", action="store_true",
                    help="Losslessly optimize staged pakfile models (vvd_engine_exact + meshopt vcache + TRI_STRIP)")
    ap.add_argument("--opt-audio", action="store_true",
                    help="Optimize staged pakfile audio natively (MS-ADPCM/Vorbis-in-WAV/NMR-gated MP3/OGG)")
    ap.add_argument("--audio-profile", choices=("ultra_clean", "balanced"), default="balanced",
                    help="Quality profile for --opt-audio (default: balanced)")
    args = ap.parse_args(argv)

    root = Path(args.root).expanduser().resolve()
    if not root.exists() or not root.is_dir():
        print(f"Root folder not found: {root}")
        return 2

    work_dir = Path(args.work).expanduser().resolve()
    output_dir = Path(args.out).expanduser().resolve() if args.out else _default_output_dir(root)
    cancel_file = Path(args.cancel_file).expanduser().resolve() if args.cancel_file else None
    config = RunConfig(root=root, work_dir=work_dir, output_dir=output_dir, cancel_file=cancel_file,
                       compress=not args.no_compress, keep_vtx_variants=args.keep_vtx_variants,
                       fps=args.fps, opt_models=args.opt_models, opt_audio=args.opt_audio,
                       audio_profile=args.audio_profile,
                       gmad=Path(args.gmad).expanduser().resolve() if args.gmad else None, jobs=args.jobs)
    return run(config)


def pack_main(argv: list[str] | None = None) -> int:
    """worker `mappack`: every addon folder under root (root itself when it is one) packed into
    <folder>.gma next to it. The Mapas tab runs it last, after the loose files were optimized too."""
    ap = argparse.ArgumentParser(description="Pack the addon folders under a folder into .gma files with gmad.")
    ap.add_argument("root")
    ap.add_argument("--gmad", required=True)
    args = ap.parse_args(argv)
    root = Path(args.root).expanduser().resolve()
    gmad = Path(args.gmad).expanduser().resolve()
    if not root.is_dir() or not gmad.is_file():
        print(f"[ERROR] folder or gmad.exe not found: {root} | {gmad}")
        return 2
    folders = _addon_folders(root)
    made = 0
    for folder in folders:
        try:
            _pack_gma(folder, gmad)
            made += 1
        except Exception as ex:  # noqa: BLE001
            print(f"[WARN] .gma not created for {folder.name}: {ex}")
    print(f"MAPPACK_DONE: {made}/{len(folders)}")
    return 0 if folders and made == len(folders) else 1


if __name__ == "__main__":
    raise SystemExit(main())
