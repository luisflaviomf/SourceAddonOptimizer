"""Native C++17 GMOA v2.1 + MS-ADPCM7 bindings, WAV RIFF I/O, LZMA packing, and ffmpeg helpers.

Loads `tools/audio/gmoa_native.dll` from both the repository tree and PyInstaller `_MEIPASS`.
All C++ calls release the Python GIL, allowing clean multi-threaded encoding via ThreadPoolExecutor.
"""
from __future__ import annotations

import ctypes
import hashlib
import lzma
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

ABI_VERSION = 1
DLL_NAME = (
    "gmoa_native.dll"
    if sys.platform == "win32"
    else ("libgmoa_native.dylib" if sys.platform == "darwin" else "libgmoa_native.so")
)
VALID_SOURCE_RATES = (11025, 22050, 44100)

# Profile presets benchmarked across all 411 LVS WAVs (see PHASE1_AUDIO_REPORT.md)
PROFILES: dict[str, dict] = {
    "pure_mdct": {
        "quality_db": 0.0,
        "pns_start_hz": 99999.0,
        "target_nmr": -11.0,
        "vorbis_q": 4.0,
        "vorbis_nmr_gate": -10.5,
        "ogg_mp3_nmr_gate": -12.0,
        "vorbis_all_safe": True,
    },
    "ultra_clean": {
        "quality_db": -1.0,
        "pns_start_hz": 5500.0,
        "target_nmr": -9.0,
        "vorbis_q": 4.0,
        "vorbis_nmr_gate": -9.0,
        "ogg_mp3_nmr_gate": -12.0,
        "vorbis_all_safe": True,
    },
    "sweet_spot": {
        "quality_db": 1.0,
        "pns_start_hz": 4500.0,
        "target_nmr": -7.5,
        "vorbis_q": 3.5,
        "vorbis_nmr_gate": -7.5,
        "ogg_mp3_nmr_gate": -10.0,
        "vorbis_all_safe": True,
    },
    "balanced": {
        "quality_db": 0.0,
        "pns_start_hz": 2200.0,
        "target_nmr": -4.5,
        "vorbis_q": 3.0,
        "vorbis_nmr_gate": -6.0,
        "ogg_mp3_nmr_gate": -9.0,
        "vorbis_all_safe": False,  # route safe mono/prefixed to min(Vorbis, GMOA) for max savings
    },
    "compact": {
        "quality_db": 3.0,
        "pns_start_hz": 1800.0,
        "target_nmr": -2.0,
        "vorbis_q": 2.0,
        "vorbis_nmr_gate": -4.5,
        "ogg_mp3_nmr_gate": -7.5,
        "vorbis_all_safe": False,
    },
}


class GmoaEncodeOpts(ctypes.Structure):
    _fields_ = [
        ("quality_db", ctypes.c_double),
        ("pns_start_hz", ctypes.c_double),
        ("pns_min_sfm", ctypes.c_double),
        ("is_start_hz", ctypes.c_double),
        ("is_min_corr", ctypes.c_double),
        ("target_nmr", ctypes.c_double),
        ("deadzone", ctypes.c_double),
        ("force_sr", ctypes.c_int32),
        ("use_short", ctypes.c_int32),
        ("eval_nmr", ctypes.c_int32),
    ]


class GmoaEncodeStats(ctypes.Structure):
    _fields_ = [
        ("raw_bytes", ctypes.c_uint32),
        ("coded_sr", ctypes.c_uint32),
        ("out_ch", ctypes.c_uint32),
        ("ch_mode", ctypes.c_uint32),
        ("out_frames", ctypes.c_uint32),
        ("n_frames", ctypes.c_uint32),
        ("n_short", ctypes.c_uint32),
        ("coded_loop_start", ctypes.c_uint32),
        ("pct_zero", ctypes.c_int32),
        ("pct_pns", ctypes.c_int32),
        ("pct_coded", ctypes.c_int32),
        ("pct_is", ctypes.c_int32),
        ("nmr", ctypes.c_double),
        ("nmr_p95", ctypes.c_double),
        ("snmr", ctypes.c_double),
        ("snmr_p95", ctypes.c_double),
        ("sdr", ctypes.c_double),
        ("segsnr", ctypes.c_double),
        ("lsd", ctypes.c_double),
    ]


class GmoaQualityMetrics(ctypes.Structure):
    _fields_ = [
        ("nmr", ctypes.c_double),
        ("nmr_p95", ctypes.c_double),
        ("snmr", ctypes.c_double),
        ("snmr_p95", ctypes.c_double),
        ("sdr", ctypes.c_double),
        ("segsnr", ctypes.c_double),
        ("lsd", ctypes.c_double),
    ]


_lock = threading.Lock()
_lib = None
_loaded = False
_loaded_path: Optional[Path] = None


def _lib_names() -> tuple[str, ...]:
    if sys.platform == "win32":
        return ("gmoa_native.dll",)
    if sys.platform == "darwin":
        return ("libgmoa_native.dylib", "gmoa_native.dylib")
    return ("libgmoa_native.so", "gmoa_native.so")


def _dll_candidates():
    env_path = os.environ.get("GMOA_DLL_PATH") or os.environ.get("GMOA_LIB_PATH")
    if env_path:
        yield Path(env_path)
    names = _lib_names()
    if getattr(sys, "frozen", False):
        meipass = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
        exe_dir = Path(sys.executable).parent
        for name in names:
            yield meipass / name
            yield meipass / "tools" / "audio" / name
            yield exe_dir / name
            yield exe_dir / "tools" / "audio" / name
    repo_root = Path(__file__).resolve().parents[1]
    for name in names:
        yield repo_root / "tools" / "audio" / name
        yield repo_root / "tools" / "native" / name
        if sys.platform != "win32":
            yield repo_root / "native" / "gmoa_cpp" / "build" / name


def lib():
    """Return the loaded gmoa_native.dll ctypes CDLL, or None if unavailable."""
    global _lib, _loaded, _loaded_path
    if _loaded:
        return _lib
    with _lock:
        if _loaded:
            return _lib
        if os.environ.get("GMOA_NATIVE", "1") != "0":
            for path in _dll_candidates():
                if not path.is_file():
                    continue
                try:
                    dll = ctypes.CDLL(str(path))
                    dll.gmoa_abi_version.argtypes = []
                    dll.gmoa_abi_version.restype = ctypes.c_uint32
                    if dll.gmoa_abi_version() != ABI_VERSION:
                        continue

                    dll.gmoa_free_buffer.argtypes = [ctypes.c_void_p]
                    dll.gmoa_free_buffer.restype = None

                    dll.gmoa_encode_pcm16.argtypes = [
                        ctypes.c_void_p,
                        ctypes.c_uint32,
                        ctypes.c_uint32,
                        ctypes.c_uint32,
                        ctypes.c_uint8,
                        ctypes.c_uint32,
                        ctypes.POINTER(GmoaEncodeOpts),
                        ctypes.POINTER(ctypes.c_void_p),
                        ctypes.POINTER(ctypes.c_size_t),
                        ctypes.POINTER(GmoaEncodeStats),
                    ]
                    dll.gmoa_encode_pcm16.restype = ctypes.c_int32

                    dll.gmoa_decode_mem.argtypes = [
                        ctypes.c_void_p,
                        ctypes.c_size_t,
                        ctypes.POINTER(ctypes.c_void_p),
                        ctypes.POINTER(ctypes.c_uint32),
                        ctypes.POINTER(ctypes.c_uint32),
                        ctypes.POINTER(ctypes.c_uint32),
                        ctypes.POINTER(ctypes.c_uint8),
                        ctypes.POINTER(ctypes.c_uint32),
                    ]
                    dll.gmoa_decode_mem.restype = ctypes.c_int32

                    dll.gmoa_eval_nmr_pcm16.argtypes = [
                        ctypes.c_void_p,
                        ctypes.c_uint32,
                        ctypes.c_void_p,
                        ctypes.c_uint32,
                        ctypes.c_uint32,
                        ctypes.c_uint32,
                        ctypes.POINTER(GmoaQualityMetrics),
                    ]
                    dll.gmoa_eval_nmr_pcm16.restype = ctypes.c_int32

                    dll.gmoa_encode_msadpcm_wav.argtypes = [
                        ctypes.c_void_p,
                        ctypes.c_uint32,
                        ctypes.c_uint32,
                        ctypes.c_uint32,
                        ctypes.c_uint8,
                        ctypes.c_uint32,
                        ctypes.c_int32,
                        ctypes.POINTER(ctypes.c_void_p),
                        ctypes.POINTER(ctypes.c_size_t),
                    ]
                    dll.gmoa_encode_msadpcm_wav.restype = ctypes.c_int32

                    _lib = dll
                    _loaded_path = path
                    break
                except (OSError, AttributeError):
                    continue
        _loaded = True
    return _lib


def available() -> bool:
    return lib() is not None


def dll_path() -> Optional[Path]:
    lib()
    return _loaded_path


def find_ffmpeg(explicit: Optional[str] = None) -> Optional[str]:
    """Locate ffmpeg executable from explicit path, env, bundled repo locations, or PATH."""
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return str(p)
        found = shutil.which(explicit)
        if found:
            return found
    env_ff = os.environ.get("FFMPEG_PATH") or os.environ.get("GMOA_FFMPEG")
    if env_ff and Path(env_ff).is_file():
        return env_ff
    repo_root = Path(__file__).resolve().parents[1]
    if sys.platform == "win32":
        cands = (
            repo_root / "tools" / "ffmpeg" / "ffmpeg.exe",
            repo_root / "GmodAddonCompressor-master" / "GmodAddonCompressor" / "Resources" / "ffmpeg.exe",
        )
    else:
        cands = (
            repo_root / "tools" / "ffmpeg" / "ffmpeg",
            Path.home() / "gmod-optimizer" / "bin" / "ffmpeg",
        )
    for cand in cands:
        if cand.is_file():
            return str(cand)
    return shutil.which("ffmpeg")


def nearest_source_rate(sr: int) -> int:
    if sr in VALID_SOURCE_RATES:
        return sr
    if sr > 30000:
        return 44100
    if sr > 15000:
        return 22050
    return 11025


@dataclass
class WavInfo:
    pcm16: bytes
    frames: int
    channels: int
    sample_rate: int
    has_loop: bool
    loop_start: int
    pcm_sha256: str
    orig_bytes: int
    audio_format: int = 1
    orig_sr: int = 44100

    @property
    def duration(self) -> float:
        return self.frames / float(self.sample_rate) if self.sample_rate > 0 else 0.0


def parse_wav_header_and_loop(data: bytes) -> dict:
    """Parse RIFF/WAVE fmt, data, cue, smpl chunks cleanly without external tools."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("Not a RIFF/WAVE file")
    info = {
        "tag": 0,
        "sub_tag": 0,
        "channels": 0,
        "sample_rate": 0,
        "bits_per_sample": 0,
        "data_off": 0,
        "data_size": 0,
        "has_loop": False,
        "loop_start": 0,
    }
    pos = 12
    n = len(data)
    while pos + 8 <= n:
        cid = data[pos:pos + 4]
        sz = struct.unpack_from("<I", data, pos + 4)[0]
        pay = pos + 8
        end = min(n, pay + sz)
        asz = end - pay
        if cid == b"fmt " and asz >= 16:
            tag, ch, sr, _br, _ba, bps = struct.unpack_from("<HHIIHH", data, pay)
            info["tag"] = tag
            info["sub_tag"] = tag
            info["channels"] = ch
            info["sample_rate"] = sr
            info["bits_per_sample"] = bps
            # WAVE_FORMAT_EXTENSIBLE (0xFFFE): extract actual subformat tag (1=PCM, 3=IEEE_FLOAT)
            if tag == 0xFFFE and asz >= 40:
                sub_guid = data[pay + 24:pay + 40]
                if sub_guid[2:] == b"\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71":
                    info["sub_tag"] = struct.unpack_from("<H", sub_guid, 0)[0]
        elif cid == b"data":
            info["data_off"] = pay
            info["data_size"] = asz
        elif cid == b"cue " and asz >= 28:
            ncue = struct.unpack_from("<I", data, pay)[0]
            if ncue > 0:
                info["has_loop"] = True
                sample_off = struct.unpack_from("<I", data, pay + 24)[0]
                pos_off = struct.unpack_from("<I", data, pay + 8)[0]
                info["loop_start"] = sample_off if sample_off > 0 else pos_off
        elif cid == b"smpl" and asz >= 60:
            nloops = struct.unpack_from("<I", data, pay + 28)[0]
            if nloops > 0 and not info["has_loop"]:
                info["has_loop"] = True
                info["loop_start"] = struct.unpack_from("<I", data, pay + 44)[0]
        pos = pay + sz + (sz & 1)
    return info


def _decode_via_ffmpeg(path_or_bytes: Path | bytes, target_sr: Optional[int], target_ch: Optional[int],
                       ffmpeg_exe: Optional[str]) -> tuple[bytes, int, int]:
    ff = find_ffmpeg(ffmpeg_exe)
    if not ff:
        raise RuntimeError("ffmpeg is required to decode non-PCM / non-standard-rate audio")
    if isinstance(path_or_bytes, (bytes, bytearray, memoryview)):
        in_arg = "pipe:0"
        stdin_bytes = bytes(path_or_bytes)
        label = "<bytes>"
    else:
        in_arg = str(path_or_bytes)
        stdin_bytes = None
        label = str(path_or_bytes)
    cmd = [ff, "-hide_banner", "-loglevel", "error", "-i", in_arg]
    if target_sr:
        cmd += ["-ar", str(target_sr)]
    if target_ch:
        cmd += ["-ac", str(target_ch)]
    cmd += ["-map_metadata", "-1", "-fflags", "+bitexact", "-f", "wav", "-acodec", "pcm_s16le", "pipe:1"]
    proc = subprocess.run(cmd, input=stdin_bytes, capture_output=True)
    if proc.returncode != 0 or len(proc.stdout) < 44:
        raise RuntimeError(f"ffmpeg decode failed for {label}: {proc.stderr.decode('utf-8', 'replace')[:200]}")
    meta = parse_wav_header_and_loop(proc.stdout)
    pcm = proc.stdout[meta["data_off"]:meta["data_off"] + meta["data_size"]]
    ch = meta["channels"]
    if ch > 0:
        usable = (len(pcm) // (2 * ch)) * (2 * ch)
        pcm = pcm[:usable]
    return pcm, ch, meta["sample_rate"]


def read_wav_pcm16(path_or_bytes: Path | bytes, ffmpeg_exe: Optional[str] = None) -> WavInfo:
    """Read any WAV file (PCM8/16/24/32, IEEE float32, or ADPCM/weird-SR via ffmpeg) into Source-valid PCM16."""
    if isinstance(path_or_bytes, (bytes, bytearray, memoryview)):
        data = bytes(path_or_bytes)
        src_path = None
    else:
        src_path = Path(path_or_bytes)
        data = src_path.read_bytes()

    orig_bytes = len(data)
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        # Might already be OGG/MP3 stored with a .wav extension
        raise ValueError("Non-RIFF WAV (likely already compressed OGG/MP3 in .wav)")

    meta = parse_wav_header_and_loop(data)
    tag = meta["tag"]
    sub_tag = meta.get("sub_tag", tag)
    ch = meta["channels"]
    orig_sr = meta["sample_rate"]
    bps = meta["bits_per_sample"]
    has_loop = bool(meta["has_loop"])
    loop_start = int(meta["loop_start"])

    if ch not in (1, 2) or orig_sr <= 0:
        raise ValueError(f"Unsupported WAV channel/rate: ch={ch}, sr={orig_sr}")
    if meta["data_off"] <= 0 or meta["data_size"] <= 0:
        raise ValueError("Empty WAV data chunk")

    target_sr = nearest_source_rate(orig_sr)
    pcm16: bytes
    sr = orig_sr

    if sub_tag == 1 and orig_sr in VALID_SOURCE_RATES and bps in (8, 16, 24, 32):
        raw = data[meta["data_off"]:meta["data_off"] + meta["data_size"]]
        if bps == 16:
            usable = (len(raw) // (2 * ch)) * (2 * ch)
            pcm16 = raw[:usable]
        elif bps == 8:
            usable = (len(raw) // ch) * ch
            out = bytearray(usable * 2)
            for i in range(usable):
                v = (raw[i] - 128) << 8
                struct.pack_into("<h", out, i * 2, v)
            pcm16 = bytes(out)
        elif bps == 24:  # 24-bit PCM -> 16-bit PCM (fixes Source Engine 24-bit loud-noise bug!)
            nsamp = (len(raw) // 3 // ch) * ch
            out = bytearray(nsamp * 2)
            for i in range(nsamp):
                b0, b1, b2 = raw[3 * i], raw[3 * i + 1], raw[3 * i + 2]
                v24 = b0 | (b1 << 8) | (b2 << 16)
                if v24 & 0x800000:
                    v24 -= 0x1000000
                v16 = max(-32768, min(32767, (v24 + 128) >> 8))
                struct.pack_into("<h", out, i * 2, v16)
            pcm16 = bytes(out)
        else:  # 32-bit int PCM -> 16-bit PCM
            nsamp = (len(raw) // 4 // ch) * ch
            out = bytearray(nsamp * 2)
            for i in range(nsamp):
                v32 = struct.unpack_from("<i", raw, i * 4)[0]
                v16 = max(-32768, min(32767, (v32 + 32768) >> 16))
                struct.pack_into("<h", out, i * 2, v16)
            pcm16 = bytes(out)
    elif sub_tag == 3 and orig_sr in VALID_SOURCE_RATES and bps == 32:
        # 32-bit IEEE float PCM -> 16-bit PCM
        raw = data[meta["data_off"]:meta["data_off"] + meta["data_size"]]
        nsamp = (len(raw) // 4 // ch) * ch
        out = bytearray(nsamp * 2)
        for i in range(nsamp):
            fv = struct.unpack_from("<f", raw, i * 4)[0]
            if not math.isfinite(fv):
                fv = 0.0
            v16 = int(math.floor(max(-1.0, min(1.0, fv)) * 32767.0 + 0.5))
            v16 = max(-32768, min(32767, v16))
            struct.pack_into("<h", out, i * 2, v16)
        pcm16 = bytes(out)
    else:
        pcm16, ch, sr = _decode_via_ffmpeg(src_path if src_path is not None else data, target_sr, ch, ffmpeg_exe)
        if ch not in (1, 2) or sr not in VALID_SOURCE_RATES:
            raise ValueError(f"Unexpected decoded WAV format: ch={ch}, sr={sr}")
        if has_loop and orig_sr != sr and orig_sr > 0:
            loop_start = int(round(loop_start * (sr / float(orig_sr))))

    frames = len(pcm16) // (2 * ch)
    if frames <= 0:
        raise ValueError("Empty WAV data chunk")
    if has_loop and (loop_start < 0 or loop_start >= frames):
        loop_start = 0

    h = hashlib.sha256()
    h.update(struct.pack("<IIBI", sr, ch, 1 if has_loop else 0, loop_start if has_loop else 0))
    h.update(pcm16)
    return WavInfo(
        pcm16=pcm16,
        frames=frames,
        channels=ch,
        sample_rate=sr,
        has_loop=has_loop,
        loop_start=loop_start if has_loop else 0,
        pcm_sha256=h.hexdigest(),
        orig_bytes=orig_bytes,
        audio_format=tag,
        orig_sr=orig_sr,
    )


def write_pcm16_wav_bytes(pcm16: bytes, sr: int, ch: int, has_loop: bool = False, loop_start: int = 0) -> bytes:
    """Build a standard Source-valid RIFF PCM16 WAV (with optional cue chunk for looping)."""
    data_sz = len(pcm16)
    tail = b""
    if has_loop:
        ls = max(0, int(loop_start))
        tail = b"cue " + struct.pack("<IIII4sIII", 28, 1, 1, ls, b"data", 0, 0, ls)
    body = (
        b"WAVE"
        + b"fmt " + struct.pack("<IHHIIHH", 16, 1, ch, sr, sr * ch * 2, ch * 2, 16)
        + b"data" + struct.pack("<I", data_sz) + pcm16
        + (b"\x00" if (data_sz & 1) else b"")
        + tail
    )
    return b"RIFF" + struct.pack("<I", len(body)) + body


def make_silence_wav() -> bytes:
    """Tiny 100-byte valid silent PCM16 WAV (11025 Hz mono, 28 samples) for async cold-start CSoundPatch."""
    return write_pcm16_wav_bytes(b"\x00" * 56, 11025, 1, has_loop=False)


def lzma_gmod_compress(raw: bytes) -> bytes:
    """Compress raw bytes into LZMA_ALONE with known uncompressed size (required by GMod util.Decompress)."""
    dict_sz = 1 << 12
    while dict_sz < len(raw) and dict_sz < (1 << 20):
        dict_sz <<= 1
    filt = [{"id": lzma.FILTER_LZMA1, "preset": 9 | lzma.PRESET_EXTREME, "dict_size": dict_sz}]
    comp = bytearray(lzma.compress(raw, format=lzma.FORMAT_ALONE, filters=filt))
    comp[5:13] = struct.pack("<Q", len(raw))
    return bytes(comp)


def lzma_gmod_decompress(blob: bytes) -> bytes:
    """Decompress GMod-compatible LZMA_ALONE (normalizing known-size header for Python lzma)."""
    if len(blob) < 13:
        raise ValueError("Truncated LZMA_ALONE header")
    d = bytearray(blob)
    d[5:13] = b"\xff" * 8
    return lzma.decompress(bytes(d), format=lzma.FORMAT_ALONE)


def encode_gmoa(
    wav: WavInfo,
    profile: str = "ultra_clean",
    *,
    quality_db: Optional[float] = None,
    pns_start_hz: Optional[float] = None,
    target_nmr: Optional[float] = None,
    force_sr: int = 0,
    use_short: bool = True,
    eval_nmr: bool = True,
) -> tuple[bytes, bytes, dict]:
    """Encode WavInfo to (lzma_blob, raw_blob, stats_dict) via C++17 gmoa_native.dll."""
    dll = lib()
    if dll is None:
        raise RuntimeError(f"{DLL_NAME} not found (build native/gmoa_cpp/build.ps1)")
    p = PROFILES.get(profile, PROFILES["ultra_clean"])
    opts = GmoaEncodeOpts(
        quality_db=p["quality_db"] if quality_db is None else float(quality_db),
        pns_start_hz=p["pns_start_hz"] if pns_start_hz is None else float(pns_start_hz),
        pns_min_sfm=0.22,
        is_start_hz=2000.0,
        is_min_corr=0.80,
        target_nmr=p["target_nmr"] if target_nmr is None else float(target_nmr),
        deadzone=0.4054,
        force_sr=int(force_sr),
        use_short=1 if use_short else 0,
        eval_nmr=1 if eval_nmr else 0,
    )
    out_ptr = ctypes.c_void_p()
    out_len = ctypes.c_size_t()
    stats = GmoaEncodeStats()
    buf = (ctypes.c_char * len(wav.pcm16)).from_buffer_copy(wav.pcm16)
    rc = dll.gmoa_encode_pcm16(
        ctypes.cast(buf, ctypes.c_void_p),
        wav.frames,
        wav.channels,
        wav.sample_rate,
        1 if wav.has_loop else 0,
        wav.loop_start,
        ctypes.byref(opts),
        ctypes.byref(out_ptr),
        ctypes.byref(out_len),
        ctypes.byref(stats),
    )
    if rc != 0 or not out_ptr.value:
        raise RuntimeError(f"gmoa_encode_pcm16 failed with code {rc}")
    try:
        raw_blob = ctypes.string_at(out_ptr.value, out_len.value)
    finally:
        dll.gmoa_free_buffer(out_ptr)

    lz_blob = lzma_gmod_compress(raw_blob)
    info = {
        "raw_bytes": int(stats.raw_bytes),
        "lzma_bytes": len(lz_blob),
        "coded_sr": int(stats.coded_sr),
        "out_ch": int(stats.out_ch),
        "ch_mode": int(stats.ch_mode),
        "out_frames": int(stats.out_frames),
        "n_frames": int(stats.n_frames),
        "n_short": int(stats.n_short),
        "coded_loop_start": int(stats.coded_loop_start),
        "pct_zero": int(stats.pct_zero),
        "pct_pns": int(stats.pct_pns),
        "pct_coded": int(stats.pct_coded),
        "pct_is": int(stats.pct_is),
        "nmr": round(float(stats.nmr), 3),
        "nmr_p95": round(float(stats.nmr_p95), 3),
        "snmr": round(float(stats.snmr), 3),
        "snmr_p95": round(float(stats.snmr_p95), 3),
        "sdr": round(float(stats.sdr), 3),
        "segsnr": round(float(stats.segsnr), 3),
        "lsd": round(float(stats.lsd), 3),
    }
    return lz_blob, raw_blob, info


def decode_gmoa(blob: bytes, *, compressed: bool = False) -> tuple[bytes, int, int, int, bool, int]:
    """Decode GMOA v2.1 blob via C++17 DLL -> (pcm16_bytes, frames, ch, sr, has_loop, loop_start)."""
    dll = lib()
    if dll is None:
        raise RuntimeError(f"{DLL_NAME} not found")
    raw = lzma_gmod_decompress(blob) if compressed else blob
    out_ptr = ctypes.c_void_p()
    out_frames = ctypes.c_uint32()
    out_ch = ctypes.c_uint32()
    out_sr = ctypes.c_uint32()
    out_hl = ctypes.c_uint8()
    out_ls = ctypes.c_uint32()
    rc = dll.gmoa_decode_mem(
        raw,
        len(raw),
        ctypes.byref(out_ptr),
        ctypes.byref(out_frames),
        ctypes.byref(out_ch),
        ctypes.byref(out_sr),
        ctypes.byref(out_hl),
        ctypes.byref(out_ls),
    )
    if rc != 0 or not out_ptr.value:
        raise RuntimeError(f"gmoa_decode_mem failed with code {rc}")
    try:
        nbytes = int(out_frames.value) * int(out_ch.value) * 2
        pcm = ctypes.string_at(out_ptr.value, nbytes)
    finally:
        dll.gmoa_free_buffer(out_ptr)
    return pcm, int(out_frames.value), int(out_ch.value), int(out_sr.value), bool(out_hl.value), int(out_ls.value)


def eval_nmr_pcm16(ref_pcm: bytes, test_pcm: bytes, ch: int, sr: int) -> dict:
    """Evaluate C++17 PEAQ-NMR + SDR/SegSNR/LSD between two PCM16 byte buffers."""
    dll = lib()
    if dll is None:
        raise RuntimeError(f"{DLL_NAME} not found")
    ref_frames = len(ref_pcm) // (2 * ch)
    test_frames = len(test_pcm) // (2 * ch)
    m = GmoaQualityMetrics()
    rc = dll.gmoa_eval_nmr_pcm16(ref_pcm, ref_frames, test_pcm, test_frames, ch, sr, ctypes.byref(m))
    if rc != 0:
        raise RuntimeError(f"gmoa_eval_nmr_pcm16 failed with code {rc}")
    return {
        "nmr": round(float(m.nmr), 3),
        "nmr_p95": round(float(m.nmr_p95), 3),
        "snmr": round(float(m.snmr), 3),
        "snmr_p95": round(float(m.snmr_p95), 3),
        "sdr": round(float(m.sdr), 3),
        "segsnr": round(float(m.segsnr), 3),
        "lsd": round(float(m.lsd), 3),
    }


def encode_msadpcm_wav(wav: WavInfo, beam_width: int = 8) -> bytes:
    """Encode WavInfo to Source-safe 7-predictor short-block + compensated-cue MS-ADPCM WAV."""
    dll = lib()
    if dll is None:
        raise RuntimeError(f"{DLL_NAME} not found")
    out_ptr = ctypes.c_void_p()
    out_len = ctypes.c_size_t()
    rc = dll.gmoa_encode_msadpcm_wav(
        wav.pcm16,
        wav.frames,
        wav.channels,
        wav.sample_rate,
        1 if wav.has_loop else 0,
        wav.loop_start,
        int(beam_width),
        ctypes.byref(out_ptr),
        ctypes.byref(out_len),
    )
    if rc != 0 or not out_ptr.value:
        raise RuntimeError(f"gmoa_encode_msadpcm_wav failed with code {rc}")
    try:
        return ctypes.string_at(out_ptr.value, out_len.value)
    finally:
        dll.gmoa_free_buffer(out_ptr)


def encode_vorbis_in_wav(
    wav: WavInfo,
    ffmpeg_exe: str,
    quality: float = 4.0,
    nmr_gate: float = -9.0,
) -> Optional[tuple[bytes, dict]]:
    """Encode non-looped mono or ^/)-prefixed stereo WAV into OGG-Vorbis bytes (named .wav).

    Uses smart SR selection gated by C++ PEAQ-NMR against the original PCM16!
    Returns (ogg_bytes, metrics_dict) or None if encoding fails or does not shrink.
    """
    if wav.frames < 64 or wav.orig_bytes < 512:
        return None
    raw_wav = write_pcm16_wav_bytes(wav.pcm16, wav.sample_rate, wav.channels, has_loop=False)
    # Candidate (sr, quality) ladder: try 22050 first on 44100 if NMR allows, then full SR, then higher q
    cands: list[tuple[int, float]] = []
    if wav.sample_rate == 44100:
        cands.append((22050, quality))
    cands.append((wav.sample_rate, quality))
    if quality < 6.0:
        cands.append((wav.sample_rate, min(6.0, quality + 2.0)))

    for sr, q in cands:
        cmd = [
            ffmpeg_exe, "-hide_banner", "-loglevel", "error",
            "-f", "wav", "-i", "pipe:0",
            "-ar", str(sr), "-ac", str(wav.channels),
            "-map_metadata", "-1",
            "-c:a", "libvorbis", "-q:a", f"{q:.1f}",
            "-f", "ogg", "pipe:1",
        ]
        proc = subprocess.run(cmd, input=raw_wav, capture_output=True)
        if proc.returncode != 0 or len(proc.stdout) < 64:
            continue
        ogg_bytes = proc.stdout
        if len(ogg_bytes) >= wav.orig_bytes:
            continue
        # Decode back at original SR to measure exact PEAQ-NMR against original PCM16
        dcmd = [
            ffmpeg_exe, "-hide_banner", "-loglevel", "error",
            "-f", "ogg", "-i", "pipe:0",
            "-ar", str(wav.sample_rate), "-ac", str(wav.channels),
            "-map_metadata", "-1", "-fflags", "+bitexact",
            "-f", "wav", "-acodec", "pcm_s16le", "pipe:1",
        ]
        dproc = subprocess.run(dcmd, input=ogg_bytes, capture_output=True)
        if dproc.returncode != 0 or len(dproc.stdout) < 44:
            continue
        try:
            meta = parse_wav_header_and_loop(dproc.stdout)
            rec_pcm = dproc.stdout[meta["data_off"]:meta["data_off"] + meta["data_size"]]
            if len(rec_pcm) < len(wav.pcm16):
                rec_pcm = rec_pcm + b"\x00" * (len(wav.pcm16) - len(rec_pcm))
            else:
                rec_pcm = rec_pcm[:len(wav.pcm16)]
            metrics = eval_nmr_pcm16(wav.pcm16, rec_pcm, wav.channels, wav.sample_rate)
        except Exception:
            continue
        metrics["coded_sr"] = sr
        if metrics["nmr"] <= nmr_gate and metrics["snmr"] <= nmr_gate + 4.0:
            return ogg_bytes, metrics
    return None


def reencode_ogg_or_mp3_nmr_gated(
    src_path: Path,
    ffmpeg_exe: str,
    nmr_gate: float = -12.0,
) -> Optional[tuple[bytes, dict]]:
    """NMR-gated re-encode for existing .ogg / .mp3 files. Replaces only if >=5% smaller & passes NMR."""
    ext = src_path.suffix.lower()
    if ext not in (".ogg", ".mp3"):
        return None
    orig_size = src_path.stat().st_size
    if orig_size < 4096:
        return None
    try:
        ref_pcm, ch, sr = _decode_via_ffmpeg(src_path, None, None, ffmpeg_exe)
    except Exception:
        return None
    if ch not in (1, 2) or sr <= 0 or len(ref_pcm) < 2 * ch:
        return None
    src_sr = nearest_source_rate(sr)
    if src_sr != sr:
        try:
            ref_pcm, ch, sr = _decode_via_ffmpeg(src_path, src_sr, ch, ffmpeg_exe)
        except Exception:
            return None
        if ch not in (1, 2) or sr not in VALID_SOURCE_RATES or len(ref_pcm) < 2 * ch:
            return None
    ref_wav = write_pcm16_wav_bytes(ref_pcm, sr, ch, has_loop=False)

    # Candidate quality ladder (smaller first, pick first that passes NMR gate)
    if ext == ".ogg":
        ladder = [
            (["-c:a", "libvorbis", "-q:a", "3.0", "-f", "ogg"], "ogg"),
            (["-c:a", "libvorbis", "-q:a", "4.0", "-f", "ogg"], "ogg"),
        ]
    else:
        ladder = [
            (["-c:a", "libmp3lame", "-q:a", "5", "-f", "mp3"], "mp3"),
            (["-c:a", "libmp3lame", "-q:a", "4", "-f", "mp3"], "mp3"),
            (["-c:a", "libmp3lame", "-q:a", "3", "-f", "mp3"], "mp3"),
        ]

    for codec_args, fmt in ladder:
        if fmt == "mp3":
            # libmp3lame requires a seekable output to write its Xing/Info gapless encoder-delay header;
            # piping MP3 to pipe:1 omits the Xing header and shifts decoded PCM by ~1105 samples!
            tf_path = None
            try:
                with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tf:
                    tf_path = Path(tf.name)
                cmd = [
                    ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "wav", "-i", "pipe:0",
                    "-ar", str(sr), "-ac", str(ch),
                    "-map_metadata", "-1",
                    *codec_args, str(tf_path),
                ]
                proc = subprocess.run(cmd, input=ref_wav, capture_output=True)
                if proc.returncode != 0 or not tf_path.is_file():
                    continue
                cand = tf_path.read_bytes()
                if len(cand) < 64 or len(cand) >= int(orig_size * 0.95):
                    continue
                rec_pcm, _, _ = _decode_via_ffmpeg(tf_path, sr, ch, ffmpeg_exe)
            except Exception:
                continue
            finally:
                if tf_path is not None:
                    tf_path.unlink(missing_ok=True)
        else:
            cmd = [
                ffmpeg_exe, "-hide_banner", "-loglevel", "error",
                "-f", "wav", "-i", "pipe:0",
                "-ar", str(sr), "-ac", str(ch),
                "-map_metadata", "-1",
                *codec_args, "pipe:1",
            ]
            proc = subprocess.run(cmd, input=ref_wav, capture_output=True)
            if proc.returncode != 0 or len(proc.stdout) < 64:
                continue
            cand = proc.stdout
            if len(cand) >= int(orig_size * 0.95):
                continue
            dcmd = [
                ffmpeg_exe, "-hide_banner", "-loglevel", "error",
                "-f", fmt, "-i", "pipe:0",
                "-ar", str(sr), "-ac", str(ch),
                "-map_metadata", "-1", "-fflags", "+bitexact",
                "-f", "wav", "-acodec", "pcm_s16le", "pipe:1",
            ]
            dproc = subprocess.run(dcmd, input=cand, capture_output=True)
            if dproc.returncode != 0 or len(dproc.stdout) < 44:
                continue
            try:
                meta = parse_wav_header_and_loop(dproc.stdout)
                rec_pcm = dproc.stdout[meta["data_off"]:meta["data_off"] + meta["data_size"]]
            except Exception:
                continue
        try:
            if len(rec_pcm) < len(ref_pcm):
                rec_pcm = rec_pcm + b"\x00" * (len(ref_pcm) - len(rec_pcm))
            else:
                rec_pcm = rec_pcm[:len(ref_pcm)]
            metrics = eval_nmr_pcm16(ref_pcm, rec_pcm, ch, sr)
        except Exception:
            continue
        if metrics["nmr"] <= nmr_gate and metrics["snmr"] <= nmr_gate + 4.0:
            metrics["coded_sr"] = sr
            return cand, metrics
    return None
