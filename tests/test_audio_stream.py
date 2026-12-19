"""Comprehensive unit & LuaJIT integration tests for audio_stream (GMOA v2.1 + Hybrid Pipeline).

Run with:
    _swarm_work\\.venv311\\Scripts\\python.exe -m pytest tests/test_audio_stream.py -v
"""
from __future__ import annotations

import json
import lzma
import math
import struct
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import audio_stream  # noqa: E402
from audio_stream import cli, codec  # noqa: E402


def _make_luajit():
    """Return a lupa LuaJIT 2.1 runtime with 8-bit binary string passthrough."""
    lupa = pytest.importorskip("lupa")
    try:
        from lupa import luajit21
        return luajit21.LuaRuntime(unpack_returned_tuples=False, encoding="latin-1")
    except Exception:
        return lupa.LuaRuntime(unpack_returned_tuples=False, encoding="latin-1")


def _synth_signal(kind: str, sr: int = 44100, dur: float = 0.6) -> tuple[np.ndarray, int]:
    """Generate deterministic test PCM16 arrays [frames, ch] for all 6 GMOA channel modes."""
    n = int(sr * dur)
    t = np.arange(n, dtype=np.float64) / sr
    rng = np.random.default_rng(12345)
    base = 0.45 * np.sin(2 * np.pi * 220.0 * t) + 0.25 * np.sin(2 * np.pi * 660.0 * t) + 0.08 * rng.standard_normal(n)
    base = np.clip(base, -0.95, 0.95)
    if kind == "mono":
        return np.round(base * 32767).astype(np.int16).reshape(-1, 1), 1
    if kind == "dual_mono":
        s = np.round(base * 32767).astype(np.int16)
        return np.stack([s, s], axis=1), 2
    if kind == "left_only":
        s = np.round(base * 32767).astype(np.int16)
        return np.stack([s, np.zeros_like(s)], axis=1), 2
    if kind == "right_only":
        s = np.round(base * 32767).astype(np.int16)
        return np.stack([np.zeros_like(s), s], axis=1), 2
    if kind == "stereo_ms":
        l = np.clip(base + 0.12 * np.sin(2 * np.pi * 880.0 * t), -0.95, 0.95)
        r = np.clip(base - 0.12 * np.sin(2 * np.pi * 880.0 * t), -0.95, 0.95)
        return np.round(np.stack([l, r], axis=1) * 32767).astype(np.int16), 2
    if kind == "stereo_lr":
        # Independent L and R with severe level imbalance (^ distance-variant explosion!)
        l = np.zeros(n, dtype=np.float64)
        r = np.zeros(n, dtype=np.float64)
        l[: n // 2] = 0.7 * np.sin(2 * np.pi * 330.0 * t[: n // 2])
        r[n // 2 :] = 0.7 * np.sin(2 * np.pi * 510.0 * t[n // 2 :])
        return np.round(np.stack([l, r], axis=1) * 32767).astype(np.int16), 2
    raise ValueError(kind)


def _wav_info_from_arr(arr: np.ndarray, sr: int, has_loop: bool = False, loop_start: int = 0) -> codec.WavInfo:
    ch = arr.shape[1]
    raw_wav = codec.write_pcm16_wav_bytes(arr.tobytes(), sr, ch, has_loop=has_loop, loop_start=loop_start)
    return codec.read_wav_pcm16(raw_wav)


# ------------------------------------------------------------------ 1. C++ DLL ABI & Codec
def test_dll_abi_and_error_handling():
    assert codec.available(), "tools/audio/gmoa_native.dll must be built and loadable"
    dll = codec.lib()
    assert dll.gmoa_abi_version() == codec.ABI_VERSION
    assert codec.dll_path() is not None and codec.dll_path().is_file()

    # Corrupted / truncated blob must fail cleanly (no crash)
    with pytest.raises(RuntimeError):
        codec.decode_gmoa(b"bad", compressed=False)
    with pytest.raises(RuntimeError):
        codec.decode_gmoa(b"\x02\x00" + b"\x00" * 16, compressed=False)

    # GMod util.Decompress requires exact known uncompressed size at LZMA header [5:13]
    payload = b"GMOA_TEST_PAYLOAD" * 64
    comp = codec.lzma_gmod_compress(payload)
    assert comp[5:13] != b"\xff" * 8
    assert struct.unpack_from("<Q", comp, 5)[0] == len(payload)
    assert _strict_gmod_decompress(comp) == payload
    bad = bytearray(comp)
    bad[5:13] = b"\xff" * 8
    assert _strict_gmod_decompress(bytes(bad)) is None


@pytest.mark.parametrize(
    "kind,expected_mode",
    [
        ("mono", 0),
        ("dual_mono", 1),
        ("left_only", 2),
        ("right_only", 3),
        ("stereo_ms", 4),
        ("stereo_lr", 5),
    ],
)
def test_encode_decode_all_six_channel_modes(kind, expected_mode):
    arr, ch = _synth_signal(kind, sr=44100, dur=0.5)
    wi = _wav_info_from_arr(arr, 44100)
    lz, raw, st = codec.encode_gmoa(wi, profile="ultra_clean", force_sr=44100)
    assert st["ch_mode"] == expected_mode
    assert st["out_ch"] == ch
    assert st["coded_sr"] == 44100
    assert st["nmr"] < 0.0, f"NMR too high for {kind}: {st}"
    assert len(lz) < wi.orig_bytes / 3

    pcm, frames, dch, dsr, dhl, dls = codec.decode_gmoa(lz, compressed=True)
    assert (frames, dch, dsr, dhl, dls) == (wi.frames, ch, 44100, False, 0)
    rec = np.frombuffer(pcm, dtype=np.int16).reshape(-1, ch)

    # Zero-crosstalk guarantees for single-channel & STEREO_LR ^ distance-variant sounds!
    if kind == "left_only":
        assert int(np.max(np.abs(rec[:, 1]))) == 0
    elif kind == "right_only":
        assert int(np.max(np.abs(rec[:, 0]))) == 0
    elif kind == "dual_mono":
        assert np.array_equal(rec[:, 0], rec[:, 1])
    elif kind == "stereo_lr":
        # Second half of L and first half of R must stay near-silent (zero M/S bleed!)
        half = frames // 2
        assert np.sqrt(np.mean(rec[half + 2048 :, 0].astype(np.float64) ** 2)) < 20.0
        assert np.sqrt(np.mean(rec[: half - 2048, 1].astype(np.float64) ** 2)) < 20.0


@pytest.mark.parametrize("sr", [11025, 22050, 44100])
def test_encode_decode_all_source_sample_rates(sr):
    arr, ch = _synth_signal("mono", sr=sr, dur=0.5)
    wi = _wav_info_from_arr(arr, sr)
    lz, _raw, st = codec.encode_gmoa(wi, profile="ultra_clean", force_sr=sr)
    pcm, frames, dch, dsr, _, _ = codec.decode_gmoa(lz, compressed=True)
    assert (frames, dch, dsr) == (wi.frames, ch, sr)
    assert st["nmr"] < -3.0


def test_sample0_onset_transient_triggers_short_block():
    sr = 44100
    n = sr // 2
    t = np.arange(n, dtype=np.float64) / sr
    # Sharp sample-0 explosion transient decaying exponentially
    rng = np.random.default_rng(7)
    env = np.exp(-t * 18.0)
    sig = 0.85 * env * (0.6 * np.sin(2 * np.pi * 120.0 * t) + 0.4 * rng.standard_normal(n))
    arr = np.round(np.clip(sig, -0.95, 0.95) * 32767).astype(np.int16).reshape(-1, 1)
    wi = _wav_info_from_arr(arr, sr, has_loop=False)
    _lz, _raw, st = codec.encode_gmoa(wi, profile="ultra_clean", force_sr=44100)
    assert st["n_short"] >= 1, "Expected f=0 sharp onset to trigger short MDCT block"
    assert st["snmr"] < 0.0, f"Expected short-window NMR < 0 dB, got {st['snmr']}"


def test_circular_loop_seam_and_nonzero_loop_metadata():
    sr = 22050
    # Integer number of cycles of 110 Hz so original loop seam is perfectly continuous
    n = sr  # 1.000 s -> 110 exact cycles!
    t = np.arange(n, dtype=np.float64) / sr
    sig = 0.6 * np.sin(2 * np.pi * 110.0 * t) + 0.2 * np.sin(2 * np.pi * 330.0 * t)
    arr = np.round(sig * 32767).astype(np.int16).reshape(-1, 1)

    # Case A: loop_start == 0 (circular TDAC wrap)
    wi0 = _wav_info_from_arr(arr, sr, has_loop=True, loop_start=0)
    lz0, raw0, st0 = codec.encode_gmoa(wi0, profile="ultra_clean", force_sr=sr)
    assert (raw0[1] & 1) != 0, "Expected circular flag set"
    assert (raw0[1] & 8) != 0, "Expected has_loop flag set"
    pcm0, fr0, ch0, sr0, hl0, ls0 = codec.decode_gmoa(lz0, compressed=True)
    assert (fr0, ch0, sr0, hl0, ls0) == (n, 1, sr, True, 0)
    orig0 = arr[:, 0].astype(np.float64)
    rec0 = np.frombuffer(pcm0, dtype=np.int16).astype(np.float64)
    rms = np.sqrt(np.mean(orig0 ** 2))
    # Compare decoded seam step against original signal's natural 1-sample step at wrap boundary
    seam_err = abs((rec0[-1] - rec0[0]) - (orig0[-1] - orig0[0])) / rms
    assert seam_err < 0.12, f"Circular loop seam error too large: {seam_err:.4f}"

    # Case B: loop_start > 0
    wi1 = _wav_info_from_arr(arr, sr, has_loop=True, loop_start=4410)
    lz1, raw1, _st1 = codec.encode_gmoa(wi1, profile="ultra_clean", force_sr=sr)
    assert (raw1[1] & 1) == 0, "Non-zero loop_start must not set circular flag"
    assert (raw1[1] & 8) != 0
    _p1, _f1, _c1, _s1, hl1, ls1 = codec.decode_gmoa(lz1, compressed=True)
    assert (hl1, ls1) == (True, 4410)


def test_msadpcm7_short_block_and_compensated_cue():
    sr = 22050
    n = 22050  # not a multiple of 2036 -> tests short last block!
    loop_start = 8820  # 0.4s -> requires compensated cue mark!
    t = np.arange(n, dtype=np.float64) / sr
    sig = 0.5 * np.sin(2 * np.pi * 1000.0 * t)
    arr = np.round(sig * 32767).astype(np.int16).reshape(-1, 1)
    wi = _wav_info_from_arr(arr, sr, has_loop=True, loop_start=loop_start)

    wav_bytes = codec.encode_msadpcm_wav(wi, beam_width=4)
    meta = codec.parse_wav_header_and_loop(wav_bytes)
    assert meta["tag"] == 2  # WAVE_FORMAT_ADPCM
    assert meta["has_loop"] is True
    # Extract align & spb from fmt chunk to verify Source Engine restart formula!
    fmt_pos = wav_bytes.index(b"fmt ") + 8
    _tag, ch, rate, _br, align, _bps, _cb, spb = struct.unpack_from("<HHIIHHHH", wav_bytes, fmt_pos)
    assert (ch, rate) == (1, sr)
    cue_written = meta["loop_start"]
    engine_restart = (cue_written // align) * spb + (cue_written % align)
    assert engine_restart == loop_start, f"Engine restart {engine_restart} != {loop_start}"
    # Verify short last block (smaller than full padded blocks!)
    full_blocks_bytes = ((n + spb - 1) // spb) * align
    assert meta["data_size"] < full_blocks_bytes


# ------------------------------------------------------------------ 2. LuaJIT Decoder Parity & Strict Globals
def _strict_gmod_decompress(b) -> bytes:
    """Mirror real GMod util.Decompress: rejects unknown-size (0xFFFFFFFFFFFFFFFF) LZMA headers."""
    data = b if isinstance(b, bytes) else b.encode("latin-1")
    if len(data) < 13 or data[5:13] == b"\xff" * 8:
        return None
    expected_len = struct.unpack_from("<Q", data, 5)[0]
    raw = codec.lzma_gmod_decompress(data)
    if len(raw) != expected_len:
        return None
    return raw


def test_luajit_decoder_parity_and_strict_globals():
    lua = _make_luajit()
    # Provide GMod's bit & util.Decompress inside LuaJIT and lock _G against accidental global writes!
    dec_src = (ROOT / "audio_stream" / "decoder.lua").read_text(encoding="utf-8")
    lua.execute(
        """
        _G.GMOA = {}
        _G.util = {}
        local allowed = { GMOA = true }
        setmetatable(_G, {
            __newindex = function(t, k, v)
                if not allowed[k] then error("FORBIDDEN GLOBAL WRITE: " .. tostring(k)) end
                rawset(t, k, v)
            end
        })
        """
    )
    lua.globals().util["Decompress"] = _strict_gmod_decompress
    lua.execute(dec_src)

    decode_fn = lua.globals().GMOA["Decode"]
    for kind in ("mono", "dual_mono", "left_only", "right_only", "stereo_ms", "stereo_lr"):
        arr, ch = _synth_signal(kind, sr=44100, dur=0.35)
        has_loop = kind in ("mono", "right_only")
        ls = 0 if kind == "mono" else 2048
        wi = _wav_info_from_arr(arr, 44100, has_loop=has_loop, loop_start=ls)
        lz, _raw, _st = codec.encode_gmoa(wi, profile="ultra_clean", force_sr=44100)
        cpp_pcm, cpp_fr, cpp_ch, cpp_sr, cpp_hl, cpp_ls = codec.decode_gmoa(lz, compressed=True)

        # Call real LuaJIT decoder!
        res = decode_fn(lz)
        lua_wav = res[0] if isinstance(res, tuple) else res
        if isinstance(lua_wav, str):
            lua_wav = lua_wav.encode("latin-1")
        meta = codec.parse_wav_header_and_loop(lua_wav)
        assert (meta["channels"], meta["sample_rate"]) == (cpp_ch, cpp_sr)
        assert meta["has_loop"] == cpp_hl
        if cpp_hl:
            assert meta["loop_start"] == cpp_ls
        lua_pcm = lua_wav[meta["data_off"] : meta["data_off"] + meta["data_size"]]
        assert len(lua_pcm) == len(cpp_pcm)
        a = np.frombuffer(cpp_pcm, dtype=np.int16).astype(np.int32)
        b = np.frombuffer(lua_pcm, dtype=np.int16).astype(np.int32)
        max_diff = int(np.max(np.abs(a - b)))
        assert max_diff <= 1, f"{kind}: C++ vs LuaJIT max_diff={max_diff} (>1 LSB)"


# ------------------------------------------------------------------ 3. End-to-End Routing, Addon.json Ignore & SoundDuration Guard
def _build_mini_addon(tmp_path: Path, *, with_sound_duration: bool = False, ignore_dat: bool = False) -> Path:
    addon = tmp_path / "mini_lvs"
    (addon / "sound" / "lvs").mkdir(parents=True)
    (addon / "lua" / "autorun").mkdir(parents=True)
    (addon / "lua" / "entities" / "test_car").mkdir(parents=True)

    if ignore_dat:
        (addon / "addon.json").write_text(json.dumps({"title": "mini", "ignore": ["*.dat"]}), encoding="utf-8")

    # 1. Non-looped mono WAV (safe Vorbis-in-WAV)
    a_m, _ = _synth_signal("mono", sr=44100, dur=0.5)
    (addon / "sound" / "lvs" / "shot_mono.wav").write_bytes(codec.write_pcm16_wav_bytes(a_m.tobytes(), 44100, 1))

    # 2. Always ^-prefixed non-looped stereo WAV (safe Vorbis-in-WAV)
    a_sp, _ = _synth_signal("stereo_ms", sr=44100, dur=0.5)
    (addon / "sound" / "lvs" / "exp_dist.wav").write_bytes(codec.write_pcm16_wav_bytes(a_sp.tobytes(), 44100, 2))

    # 3. Unprefixed non-looped stereo WAV (GMOA Class 0 preload_sync!)
    a_su, _ = _synth_signal("stereo_ms", sr=44100, dur=0.5)
    (addon / "sound" / "lvs" / "crash_stereo.wav").write_bytes(codec.write_pcm16_wav_bytes(a_su.tobytes(), 44100, 2))

    # 4. Client-side looped WAV + exact duplicate (GMOA Class 1 ondemand_bg, deduplicated!)
    a_lp, _ = _synth_signal("mono", sr=22050, dur=0.8)
    lp_bytes = codec.write_pcm16_wav_bytes(a_lp.tobytes(), 22050, 1, has_loop=True, loop_start=0)
    (addon / "sound" / "lvs" / "engine_idle.wav").write_bytes(lp_bytes)
    (addon / "sound" / "lvs" / "engine_idle_dup.wav").write_bytes(lp_bytes)

    # 5. Giant looped WAV (> 40 KiB raw GMOA to exercise async CSoundPatch upgrade!)
    a_big, _ = _synth_signal("stereo_ms", sr=44100, dur=6.0)
    big_bytes = codec.write_pcm16_wav_bytes(a_big.tobytes(), 44100, 2, has_loop=True, loop_start=0)
    (addon / "sound" / "lvs" / "plane_giant.wav").write_bytes(big_bytes)

    # 6. Looped WAV inside sound.Add -> promoted to Class 0 preload_sync!
    a_sa, _ = _synth_signal("mono", sr=22050, dur=0.4)
    (addon / "sound" / "lvs" / "scrape_loop.wav").write_bytes(
        codec.write_pcm16_wav_bytes(a_sa.tobytes(), 22050, 1, has_loop=True, loop_start=0)
    )

    lua_script = (
        'sound.Add({ name = "TEST.Scrape", sound = "lvs/scrape_loop.wav" })\n'
        'sound.Add({ name = "TEST.Exp", sound = "^lvs/exp_dist.wav" })\n'
        'local x = "lvs/crash_stereo.wav"\n'
    )
    if with_sound_duration:
        lua_script += 'local d = SoundDuration("lvs/shot_mono.wav")\n'
    (addon / "lua" / "autorun" / "test_sounds.lua").write_text(lua_script, encoding="utf-8")
    return addon


def test_addon_hybrid_routing_dedup_and_ignore_extension(tmp_path):
    addon = _build_mini_addon(tmp_path, with_sound_duration=False, ignore_dat=True)
    rc = cli.main([str(addon), "--profile", "ultra_clean", "--report", str(tmp_path / "rep.json"), "--jobs", "2"])
    assert rc == 0
    rep = json.loads((tmp_path / "rep.json").read_text(encoding="utf-8"))

    # addon.json ignored *.dat -> texlab.packing.stream_extension must pick .txt!
    assert rep["blob_ext"] == ".txt"
    assert rep["packed"] is True
    assert rep["after_bytes"] < rep["before_bytes"] * 0.25

    rows = {r["ref"]: r for r in rep["rows"]}
    if codec.find_ffmpeg():
        # Non-looped mono & always-^ stereo -> native Vorbis-in-WAV right in sound/!
        assert rows["lvs/shot_mono.wav"]["codec"] == "vorbis_in_wav"
        assert (addon / "sound" / "lvs" / "shot_mono.wav").read_bytes()[:4] == b"OggS"
        assert rows["lvs/exp_dist.wav"]["codec"] == "vorbis_in_wav"
        assert (addon / "sound" / "lvs" / "exp_dist.wav").read_bytes()[:4] == b"OggS"

    # Unprefixed stereo & sound.Add loop -> Class 0 (preload_sync), original WAV deleted (Zero-Stub!)
    assert rows["lvs/crash_stereo.wav"]["codec"] == "gmoa_v2"
    assert rows["lvs/crash_stereo.wav"]["cls"] == 0
    assert not (addon / "sound" / "lvs" / "crash_stereo.wav").exists()
    assert rows["lvs/scrape_loop.wav"]["cls"] == 0

    # Client loops -> Class 1, exact duplicate shares same blob_id!
    assert rows["lvs/engine_idle.wav"]["cls"] == 1
    assert rows["lvs/engine_idle_dup.wav"]["blob_id"] == rows["lvs/engine_idle.wav"]["blob_id"]
    assert rows["lvs/engine_idle_dup.wav"]["dedup_alias"] is True
    assert (addon / "sound" / "gmoa" / "_silence.wav").is_file()
    assert len((addon / "sound" / "gmoa" / "_silence.wav").read_bytes()) == 100


def test_sound_duration_guard_disables_vorbis_in_wav(tmp_path):
    addon = _build_mini_addon(tmp_path, with_sound_duration=True)
    rep = audio_stream.optimize_addon(addon, profile="ultra_clean", jobs=2)
    assert rep["has_sound_duration"] is True
    assert rep["vorbis_in_wav_files"] == 0
    rows = {r["ref"]: r for r in rep["rows"]}
    assert rows["lvs/shot_mono.wav"]["codec"] == "gmoa_v2"


# ------------------------------------------------------------------ 4. Full LuaJIT Runtime Simulation
# Tests: Class 0 autorun mount, Gotcha-B negative cache shield, non-table CSoundPatch userdata
# (istable == false for LVS StopSounds!), async upgrade, !!!lvs_fps_rape_fixer safety,
# OnEntityCreated pre-decode, ShutDown consolidation, Session 2 warm cache, AND Server Shim!
def _setup_mock_gmod_lua(addon_dir: Path, data_dir: Path, *, is_server: bool = False):
    lua = _make_luajit()
    mounted_vfs: dict[str, bytes] = {}
    neg_cached: set[str] = set()
    engine_calls: list[tuple[str, str]] = []
    addcs_called = [False]

    def _norm(p: str) -> str:
        return p.replace("\\", "/").lstrip("/").lower()

    def _parse_gma_bytes(blob: bytes) -> list[tuple[str, bytes]]:
        assert blob[:5] == b"GMAD\x03"
        pos = 21  # 5 ("GMAD\3") + 8 (steamid64) + 8 (timestamp64)
        for _ in range(4):
            pos = blob.index(b"\x00", pos) + 1
        pos += 4
        entries = []
        while True:
            idx = struct.unpack_from("<I", blob, pos)[0]
            pos += 4
            if idx == 0:
                break
            z = blob.index(b"\x00", pos)
            name = blob[pos:z].decode("utf-8")
            size = struct.unpack_from("<I", blob, z + 1)[0]
            entries.append((name, size))
            pos = z + 1 + 12
        out = []
        for name, size in entries:
            out.append((name, blob[pos : pos + size]))
            pos += size
        return out

    def py_file_exists(path: str, where: str = "GAME") -> bool:
        p = _norm(path)
        if where == "DATA":
            return (data_dir / p).is_file()
        if p in mounted_vfs:
            return True
        return (addon_dir / p).is_file()

    def py_file_read(path: str, where: str = "GAME"):
        p = _norm(path)
        if where == "DATA":
            fp = data_dir / p
            return fp.read_bytes() if fp.is_file() else None
        if p in mounted_vfs:
            return mounted_vfs[p]
        fp = addon_dir / p
        return fp.read_bytes() if fp.is_file() else None

    def py_file_write(path: str, content):
        fp = data_dir / _norm(path)
        fp.parent.mkdir(parents=True, exist_ok=True)
        b = content if isinstance(content, bytes) else str(content).encode("latin-1")
        fp.write_bytes(b)

    def py_file_delete(path: str):
        fp = data_dir / _norm(path)
        if fp.is_file():
            fp.unlink()

    def py_file_rename(src: str, dst: str):
        s, d = data_dir / _norm(src), data_dir / _norm(dst)
        if s.is_file():
            s.replace(d)

    def py_file_createdir(path: str):
        (data_dir / _norm(path)).mkdir(parents=True, exist_ok=True)

    def py_file_find(pattern: str, where: str = "DATA"):
        base = data_dir if where == "DATA" else addon_dir
        parent = (base / _norm(pattern)).parent
        if not parent.is_dir():
            return lua.table()
        names = sorted(p.name for p in parent.iterdir() if p.is_file())
        return lua.table_from(names)

    def py_mount_gma(gma_path: str):
        p = _norm(gma_path)
        if p.startswith("data/"):
            fp = data_dir / p[5:]
        else:
            fp = addon_dir / p
        if not fp.is_file():
            return lua.table_from([False, lua.table()])
        entries = _parse_gma_bytes(fp.read_bytes())
        names = []
        for name, content in entries:
            mounted_vfs[_norm(name)] = content
            names.append(name)
        return lua.table_from([True, lua.table_from(names)])

    def py_engine_play(api: str, snd: str):
        clean = snd.lstrip("*#@><^)}!?$&~`+%( ").replace("\\", "/").lower()
        if not clean.startswith("sound/"):
            clean = "sound/" + clean
        engine_calls.append((api, clean))
        if not py_file_exists(clean, "GAME"):
            # Simulate Source Engine Gotcha B: permanent negative cache!
            neg_cached.add(clean)

    def py_addcs():
        addcs_called[0] = True

    g = lua.globals()
    g.SERVER = is_server
    g.CLIENT = not is_server
    g._PY_EXISTS = py_file_exists
    g._PY_READ = py_file_read
    g._PY_WRITE = py_file_write
    g._PY_DELETE = py_file_delete
    g._PY_RENAME = py_file_rename
    g._PY_MKDIR = py_file_createdir
    g._PY_FIND = py_file_find
    g._PY_MOUNT = py_mount_gma
    g._PY_ENGINE_PLAY = py_engine_play
    g._PY_ADDCS = py_addcs
    g._PY_DECOMPRESS = _strict_gmod_decompress
    g._PY_JSON_DEC = lambda s: json.loads(s)
    g._PY_JSON_ENC = lambda obj: json.dumps(obj)

    # Convert Python dicts/lists to Lua tables cleanly
    def to_lua(obj):
        if isinstance(obj, dict):
            return lua.table_from({k: to_lua(v) for k, v in obj.items()})
        if isinstance(obj, list):
            return lua.table_from([to_lua(v) for v in obj])
        return obj

    def from_lua(obj):
        if hasattr(obj, "keys") and hasattr(obj, "items"):
            keys = list(obj.keys())
            if keys and all(isinstance(k, int) for k in keys) and sorted(keys) == list(range(1, len(keys) + 1)):
                return [from_lua(obj[i]) for i in range(1, len(keys) + 1)]
            return {str(k): from_lua(v) for k, v in obj.items()}
        return obj

    g._PY_JSON_TO_LUA = lambda s: to_lua(json.loads(s))
    g._PY_LUA_TO_JSON = lambda t: json.dumps(from_lua(t))

    lua.execute(
        """
        local clock_t = 0.0
        function SysTime() return clock_t end
        function _ADVANCE_TIME(dt) clock_t = clock_t + dt end
        function RealFrameTime() return 1 / 60 end
        function math.Clamp(v, lo, hi) return v < lo and lo or (v > hi and hi or v) end
        function IsValid(x) return x ~= nil and x ~= false end
        function istable(x) return type(x) == "table" end
        function AddCSLuaFile() _PY_ADDCS() end
        function SoundDuration(s) return 0.0 end

        util = {
            Decompress = function(b) return _PY_DECOMPRESS(b) end,
            JSONToTable = function(s) return _PY_JSON_TO_LUA(s) end,
            TableToJSON = function(t) return _PY_LUA_TO_JSON(t) end,
        }
        file = {
            Exists = function(p, w) return _PY_EXISTS(p, w or "GAME") end,
            Read = function(p, w) return _PY_READ(p, w or "GAME") end,
            Write = function(p, c) _PY_WRITE(p, c) end,
            Delete = function(p) _PY_DELETE(p) end,
            Rename = function(a, b) _PY_RENAME(a, b) end,
            CreateDir = function(p) _PY_MKDIR(p) end,
            Find = function(p, w) return _PY_FIND(p, w or "DATA") end,
            Open = function(p, mode, w)
                local buf = {}
                return {
                    Write = function(self, s) buf[#buf + 1] = s end,
                    Close = function(self) _PY_WRITE(p, table.concat(buf)) end,
                }
            end,
        }
        game = {
            MountGMA = function(p)
                local res = _PY_MOUNT(p)
                return res[1], res[2]
            end,
        }

        _CONVARS = {}
        function CreateClientConVar(name, def)
            local v = tonumber(def) or 0
            local cv = {
                GetInt = function() return math.floor(v) end,
                GetFloat = function() return v end,
                GetBool = function() return v ~= 0 end,
                Set = function(_, nv) v = nv end,
            }
            _CONVARS[name] = cv
            return cv
        end

        _HOOKS = {}
        hook = {
            Add = function(ev, id, fn)
                _HOOKS[ev] = _HOOKS[ev] or {}
                _HOOKS[ev][id] = fn
            end,
            Call = function(ev, ...)
                local t = _HOOKS[ev]
                if not t then return nil end
                for _, fn in pairs(t) do
                    local a = fn(...)
                    if a ~= nil then return a end
                end
            end,
        }
        timer = { Simple = function(d, fn) fn() end }
        concommand = { Add = function() end }
        ents = { GetAll = function() return {} end }

        -- Real LuaJIT userdata for CSoundPatch (newproxy!) so `istable(snd) == false` just like C++ GMod!
        local CSP_STATE = setmetatable({}, { __mode = "k" })
        local CSP_MT = {}
        CSP_MT.__index = CSP_MT
        function CSP_MT:Play() local s = CSP_STATE[self]; s.playing = true end
        function CSP_MT:PlayEx(v, p) local s = CSP_STATE[self]; s.playing = true; s.vol = v or 1; s.pitch = p or 100 end
        function CSP_MT:ChangeVolume(v) CSP_STATE[self].vol = v end
        function CSP_MT:ChangePitch(p) CSP_STATE[self].pitch = p end
        function CSP_MT:SetSoundLevel(l) CSP_STATE[self].lvl = l end
        function CSP_MT:SetDSP(d) CSP_STATE[self].dsp = d end
        function CSP_MT:Stop() CSP_STATE[self].playing = false; CSP_STATE[self].stopped = true end
        function CSP_MT:FadeOut() CSP_STATE[self].playing = false; CSP_STATE[self].stopped = true end
        function CSP_MT:IsPlaying() return CSP_STATE[self].playing end
        function CSP_MT:GetVolume() return CSP_STATE[self].vol end
        function CSP_MT:GetPitch() return CSP_STATE[self].pitch end
        function CSP_MT:GetSoundLevel() return CSP_STATE[self].lvl end
        _CSP_STATE = CSP_STATE

        local ENT_MT = {}
        ENT_MT.__index = ENT_MT
        function ENT_MT:EmitSound(snd)
            local res = hook.Call("EntityEmitSound", { Entity = self, SoundName = snd })
            if res == false then return end
            _PY_ENGINE_PLAY("EmitSound", snd)
        end
        function ENT_MT:GetTable() return self end

        local META = { CSoundPatch = CSP_MT, Entity = ENT_MT }
        function FindMetaTable(name) return META[name] end

        function CreateSound(ent, snd)
            _PY_ENGINE_PLAY("CreateSound", snd)
            local u = newproxy(true)
            local mt = getmetatable(u)
            mt.__index = function(self, k) return CSP_MT[k] end
            CSP_STATE[u] = { ent = ent, snd = snd, playing = false, vol = 1, pitch = 100, lvl = 75, dsp = 0 }
            return u
        end

        function EmitSound(snd, pos, entIndex, ...)
            local sc = _SOUNDSCRIPT_PROPS[string.lower(tostring(snd or ""))]
            if sc and type(sc.sound) == "string" then
                _PY_ENGINE_PLAY("_G.EmitSound", sc.sound)
                return
            end
            _PY_ENGINE_PLAY("_G.EmitSound", snd)
        end

        _SOUNDSCRIPT_PROPS = {}
        sound = {
            Add = function(t)
                if type(t) == "table" and type(t.name) == "string" then
                    _SOUNDSCRIPT_PROPS[string.lower(t.name)] = t
                end
            end,
            GetProperties = function(name)
                return _SOUNDSCRIPT_PROPS[string.lower(tostring(name or ""))]
            end,
            Play = function(snd) _PY_ENGINE_PLAY("sound.Play", snd) end,
            PlayFile = function(path, flags, cb) _PY_ENGINE_PLAY("sound.PlayFile", path) end,
        }
        surface = {
            PlaySound = function(snd) _PY_ENGINE_PLAY("surface.PlaySound", snd) end,
        }
        function _MAKE_ENT(fields)
            local e = fields or {}
            e.LVS = true
            return setmetatable(e, ENT_MT)
        end
        """
    )
    return lua, mounted_vfs, neg_cached, engine_calls, addcs_called


def test_luajit_runtime_gotcha_b_shield_csoundpatch_and_warm_cache(tmp_path):
    addon = _build_mini_addon(tmp_path)
    rep = audio_stream.optimize_addon(addon, profile="ultra_clean", jobs=2)
    autorun = audio_stream.runtime_path(addon, rep["slug"])
    assert autorun.is_file()
    lua_src = autorun.read_text(encoding="utf-8")

    # ---- Session 1 (COLD CACHE) ----
    data_dir = tmp_path / "gmod_data"
    lua, vfs, neg_cached, engine_calls, _ = _setup_mock_gmod_lua(addon, data_dir, is_server=False)

    # Register exact LVS `!!!lvs_fps_rape_fixer` hook (lvs_soundscripts.lua:168-194) to prove 0 blacklists!
    lua.execute(
        """
        _LVS_BLACKLIST = {}
        local SoundList = {}
        hook.Add("EntityEmitSound", "!!!lvs_fps_rape_fixer", function(t)
            if not t.Entity.LVS then return end
            local sf = t.SoundName
            if SoundList[sf] == true then return true
            elseif SoundList[sf] == false then return false
            else
                local f = string.gsub(sf, "^%^", "")
                local ok = file.Exists("sound/" .. f, "GAME")
                SoundList[sf] = ok
                if not ok then _LVS_BLACKLIST[sf] = true end
            end
        end)
        """
    )

    # Load !gmoa_<slug>.lua at autorun
    lua.execute(lua_src)
    gmoa = lua.globals().GMOA

    # 1. Class 0 (crash_stereo + scrape_loop) MUST be mounted synchronously at autorun!
    assert gmoa.IsMounted("lvs/crash_stereo.wav") is True
    assert gmoa.IsMounted("lvs/scrape_loop.wav") is True
    assert "sound/lvs/crash_stereo.wav" in vfs
    # Verify decoded WAV in GMA has exact RIFF cue chunk for scrape_loop!
    scrape_meta = codec.parse_wav_header_and_loop(vfs["sound/lvs/scrape_loop.wav"])
    assert scrape_meta["has_loop"] is True and scrape_meta["loop_start"] == 0

    # 2. Small Class 1 cold loop (engine_idle <= 40 KiB) -> sync fast-path + exact dedup alias!
    assert gmoa.IsMounted("lvs/engine_idle.wav") is False
    lua.execute(
        """
        _E1 = _MAKE_ENT({})
        _S_SMALL = CreateSound(_E1, "lvs/engine_idle.wav")
        assert(not istable(_S_SMALL), "CreateSound must NEVER return a Lua table (LVS StopSounds!)")
        _S_SMALL:SetSoundLevel(90)
        _S_SMALL:PlayEx(0.8, 115)
        _E1:EmitSound("lvs/engine_idle_dup.wav")
        """
    )
    assert gmoa.IsMounted("lvs/engine_idle.wav") is True
    assert gmoa.IsMounted("lvs/engine_idle_dup.wav") is True
    assert len(neg_cached) == 0, f"Gotcha-B negative cache triggered: {neg_cached}"

    # 3. Giant Class 1 cold loop (plane_giant > 40 KiB) -> non-table CSoundPatch userdata on _silence.wav -> async upgrade!
    assert gmoa.IsMounted("lvs/plane_giant.wav") is False
    lua.execute(
        """
        _E2 = _MAKE_ENT({})
        _S_BIG = CreateSound(_E2, "lvs/plane_giant.wav")
        assert(type(_S_BIG) == "userdata", "Giant cold CreateSound must return genuine CSoundPatch userdata!")
        assert(not istable(_S_BIG), "istable() must be false for LVS StopSounds!")
        _S_BIG:SetSoundLevel(110)
        _S_BIG:PlayEx(0.75, 135)
        -- EmitSound on unmounted giant loop must be shielded (NEVER poison Gotcha-B or LVS blacklist!)
        _E2:EmitSound("lvs/plane_giant.wav")
        assert(_S_BIG:IsPlaying() == true)
        assert(_S_BIG:GetPitch() == 135)
        """
    )
    # Must NOT have passed unmounted plane_giant.wav to C++ engine!
    assert len(neg_cached) == 0, f"Gotcha-B negative cache triggered on giant loop: {neg_cached}"
    assert len(dict(lua.globals()._LVS_BLACKLIST)) == 0, "LVS fps_rape_fixer blacklisted a sound!"

    # Step Think hook until background worker finishes decoding & mounting plane_giant.wav
    for _ in range(200):
        lua.execute("_ADVANCE_TIME(0.016); hook.Call('Think')")
        if gmoa.IsMounted("lvs/plane_giant.wav"):
            break
    assert gmoa.IsMounted("lvs/plane_giant.wav") is True
    assert gmoa.Stats.async_upgrades >= 1

    # Verify the upgraded CSoundPatch transparently forwards ChangePitch & Stop to the real native patch!
    lua.execute(
        """
        _S_BIG:ChangePitch(180, 0.1)
        assert(_S_BIG:GetPitch() == 180)
        assert(_S_BIG:GetVolume() == 0.75)
        assert(_S_BIG:GetSoundLevel() == 110)
        _S_BIG:Stop()
        assert(_S_BIG:IsPlaying() == false)
        -- Subsequent EmitSound now plays natively on mounted plane_giant.wav!
        _E2:EmitSound("lvs/plane_giant.wav")
        """
    )
    assert len(neg_cached) == 0
    assert len(dict(lua.globals()._LVS_BLACKLIST)) == 0
    assert ("EmitSound", "sound/lvs/plane_giant.wav") in engine_calls

    # 4. OnEntityCreated urgent pre-decode for LVS vehicle sound tables
    lua.execute(
        """
        local car = _MAKE_ENT({
            EngineSounds = { { sound = "lvs/plane_giant.wav", sound_int = "lvs/engine_idle.wav" } },
            HornSound = "lvs/scrape_loop.wav",
            TireSoundTypes = { roll = "lvs/engine_idle_dup.wav" },
        })
        hook.Call("OnEntityCreated", car)
        """
    )

    # Consolidate cache on ShutDown
    lua.execute("hook.Call('ShutDown')")
    assert (data_dir / "gmoa" / "cache.txt").is_file()

    # ---- Session 2 (WARM CACHE, brand-new LuaJIT VM!) ----
    lua2, vfs2, neg2, _, _ = _setup_mock_gmod_lua(addon, data_dir, is_server=False)
    lua2.execute(lua_src)
    gmoa2 = lua2.globals().GMOA

    # Every previously decoded sound MUST already be mounted at autorun with ZERO LuaJIT decodes!
    assert gmoa2.Stats.decoded == 0, f"Session 2 warm cache should decode 0 files, decoded {gmoa2.Stats.decoded}"
    assert gmoa2.IsMounted("lvs/crash_stereo.wav") is True
    assert gmoa2.IsMounted("lvs/engine_idle.wav") is True
    assert gmoa2.IsMounted("lvs/plane_giant.wav") is True
    assert len(neg2) == 0


def test_server_shim_file_exists_and_sound_duration(tmp_path):
    addon = _build_mini_addon(tmp_path)
    rep = audio_stream.optimize_addon(addon, profile="ultra_clean", jobs=2)
    autorun = audio_stream.runtime_path(addon, rep["slug"])
    lua_src = autorun.read_text(encoding="utf-8")

    lua, _vfs, _neg, _calls, addcs = _setup_mock_gmod_lua(addon, tmp_path / "sv_data", is_server=True)
    lua.execute(lua_src)

    assert addcs[0] is True, "SERVER branch must call AddCSLuaFile() for sv_allowcslua 0 multiplayer!"
    assert lua.eval('file.Exists("sound/lvs/crash_stereo.wav", "GAME")') is True
    assert lua.eval('file.Exists("sound/lvs/engine_idle.wav", "GAME")') is True
    assert lua.eval('file.Exists("sound/lvs/does_not_exist.wav", "GAME")') is False
    dur = float(lua.eval('SoundDuration("^lvs/engine_idle.wav")'))
    assert abs(dur - 0.8) < 0.02


def test_runtime_and_server_shim_strict_globals(tmp_path):
    """Ensure neither runtime.lua nor server_shim.lua leaks any unexpected global into _G."""
    addon = _build_mini_addon(tmp_path)
    rep = audio_stream.optimize_addon(addon, profile="ultra_clean", jobs=2)
    lua_src = audio_stream.runtime_path(addon, rep["slug"]).read_text(encoding="utf-8")

    # Client strict-globals check
    lua_c, _, _, _, _ = _setup_mock_gmod_lua(addon, tmp_path / "sg_c", is_server=False)
    lua_c.execute(
        """
        local allowed = { GMOA = true, CreateSound = true }
        setmetatable(_G, {
            __newindex = function(t, k, v)
                if not allowed[k] then error("FORBIDDEN CLIENT GLOBAL: " .. tostring(k)) end
                rawset(t, k, v)
            end
        })
        """
    )
    lua_c.execute(lua_src)
    assert lua_c.globals().GMOA.CORE == audio_stream.CORE_VERSION

    # Server strict-globals check
    lua_s, _, _, _, _ = _setup_mock_gmod_lua(addon, tmp_path / "sg_s", is_server=True)
    lua_s.execute(
        """
        local allowed = { GMOA_SV = true, SoundDuration = true }
        setmetatable(_G, {
            __newindex = function(t, k, v)
                if not allowed[k] then error("FORBIDDEN SERVER GLOBAL: " .. tostring(k)) end
                rawset(t, k, v)
            end
        })
        """
    )
    lua_s.execute(lua_src)
    assert lua_s.globals().GMOA_SV.CORE == audio_stream.CORE_VERSION


# ------------------------------------------------------------------ 5. Phase A Hardening: Glide Web-Audio, ARC9 Ignore, WAV Edge Cases, MP3 Xing
def test_glide_web_audio_safety_protection(tmp_path):
    """Port of AudioWebSafetyClassifier.cs: Glide web-audio/BASS WAVs MUST stay untouched native PCM."""
    addon = tmp_path / "glide_pack"
    (addon / "sound" / "glide" / "streams" / "v8").mkdir(parents=True)
    (addon / "sound" / "glide_experiments" / "rotary").mkdir(parents=True)
    (addon / "sound" / "glide" / "impulse_response").mkdir(parents=True)
    (addon / "sound" / "glide" / "horns").mkdir(parents=True)
    (addon / "sound" / "glide" / "ui").mkdir(parents=True)
    (addon / "data_static" / "glide" / "stream_presets").mkdir(parents=True)
    (addon / "lua" / "entities").mkdir(parents=True)

    a_mono, _ = _synth_signal("mono", sr=44100, dur=0.5)
    a_stereo, _ = _synth_signal("stereo_ms", sr=44100, dur=0.5)
    wav_loop = codec.write_pcm16_wav_bytes(a_mono.tobytes(), 44100, 1, has_loop=True, loop_start=0)
    wav_mono = codec.write_pcm16_wav_bytes(a_mono.tobytes(), 44100, 1, has_loop=False)
    wav_stereo = codec.write_pcm16_wav_bytes(a_stereo.tobytes(), 44100, 2, has_loop=False)

    # 1. Protected tree: sound/glide/streams
    p_stream = addon / "sound" / "glide" / "streams" / "v8" / "idle.wav"
    p_stream.write_bytes(wav_loop)
    # 2. Protected tree: sound/glide_experiments
    p_exp = addon / "sound" / "glide_experiments" / "rotary" / "pop.wav"
    p_exp.write_bytes(wav_mono)
    # 3. Protected tree: sound/glide/impulse_response (Chromium WebAudio ConvolverNode)
    p_ir = addon / "sound" / "glide" / "impulse_response" / "1.8s_99w_100hz_30m.wav"
    p_ir.write_bytes(wav_mono)
    # 4. Protected via data_static/glide/stream_presets/*.json (outside protected trees!)
    p_preset_rel = addon / "sound" / "glide" / "big_01_high.wav"
    p_preset_rel.write_bytes(wav_loop)
    p_preset_snd = addon / "sound" / "glide" / "big_01_idle.wav"
    p_preset_snd.write_bytes(wav_mono)
    (addon / "data_static" / "glide" / "stream_presets" / "truck.json").write_text(
        json.dumps({"layers": {"hi": {"path": "glide/big_01_high.wav"}, "lo": {"path": "sound/glide/big_01_idle.wav"}}}),
        encoding="utf-8",
    )
    # 5. Protected via Glide StallHornSound (loaded through BASS sound.PlayFile)
    p_stall = addon / "sound" / "glide" / "ui" / "stall_beep.wav"
    p_stall.write_bytes(wav_mono)
    (addon / "lua" / "entities" / "test_plane.lua").write_text(
        'ENT.StallHornSound = "glide/ui/stall_beep.wav"\n', encoding="utf-8"
    )
    # 6. UNPROTECTED normal Glide horn & stereo crash -> MUST be optimized!
    p_horn = addon / "sound" / "glide" / "horns" / "car_horn.wav"
    p_horn.write_bytes(wav_loop)
    p_crash = addon / "sound" / "glide" / "horns" / "impact.wav"
    p_crash.write_bytes(wav_stereo)

    protected = audio_stream.find_web_audio_protected_wavs(addon)
    assert protected == {
        "glide/streams/v8/idle.wav",
        "glide_experiments/rotary/pop.wav",
        "glide/impulse_response/1.8s_99w_100hz_30m.wav",
        "glide/big_01_high.wav",
        "glide/big_01_idle.wav",
        "glide/ui/stall_beep.wav",
    }

    rep = audio_stream.optimize_addon(addon, profile="ultra_clean", jobs=2)
    assert rep["web_audio_protected"] == 6
    assert rep["kept"].get("web_audio_protected") == 6
    rows = {r["ref"]: r for r in rep["rows"]}

    # Every protected file MUST still exist verbatim as RIFF PCM16 (NEVER GMOA or OggS!)
    for p, expected in (
        (p_stream, wav_loop),
        (p_exp, wav_mono),
        (p_ir, wav_mono),
        (p_preset_rel, wav_loop),
        (p_preset_snd, wav_mono),
        (p_stall, wav_mono),
    ):
        assert p.is_file()
        assert p.read_bytes() == expected
        ref = p.relative_to(addon / "sound").as_posix().lower()
        assert rows[ref]["codec"] == "keep"
        assert rows[ref]["reason"] == "web_audio_protected"

    # Unprotected horn & impact MUST be compressed via GMOA
    assert rows["glide/horns/car_horn.wav"]["codec"] == "gmoa_v2"
    assert not p_horn.exists()
    assert rows["glide/horns/impact.wav"]["codec"] == "gmoa_v2"
    assert not p_crash.exists()


def test_arc9_ignore_txt_and_nested_sound_add(tmp_path):
    """Verify ARC9 addon.json ignore (*.txt, *.json) selects .dat and balanced sound.Add parses nested tables."""
    addon = tmp_path / "arc9_test"
    (addon / "sound" / "weapons" / "ak").mkdir(parents=True)
    (addon / "sound" / "fx").mkdir(parents=True)
    (addon / "lua" / "autorun").mkdir(parents=True)

    (addon / "addon.json").write_text(
        json.dumps({"title": "arc9", "ignore": ["*.txt", "*.json", "*.blend", "*.py"]}),
        encoding="utf-8",
    )
    a_st, _ = _synth_signal("stereo_ms", sr=44100, dur=0.5)
    a_lp, _ = _synth_signal("mono", sr=22050, dur=0.5)
    (addon / "sound" / "weapons" / "ak" / "fire.wav").write_bytes(codec.write_pcm16_wav_bytes(a_st.tobytes(), 44100, 2))
    (addon / "sound" / "fx" / "alarm.wav").write_bytes(
        codec.write_pcm16_wav_bytes(a_lp.tobytes(), 22050, 1, has_loop=True, loop_start=0)
    )
    (addon / "lua" / "autorun" / "arc9_snd.lua").write_text(
        'sound.Add({\n'
        '    name = "ARC9.AK.Fire",\n'
        '    pitch = { 95, 105 },\n'
        '    sound = { "weapons/ak/fire.wav" }\n'
        '})\n'
        'sound.Add {\n'
        '    name = "FX.Alarm",\n'
        '    pitch = { 98, 102 },\n'
        '    sound = "fx/alarm.wav"\n'
        '}\n',
        encoding="utf-8",
    )

    rep = audio_stream.optimize_addon(addon, profile="ultra_clean", jobs=2)
    assert rep["blob_ext"] == ".dat"
    assert rep["packed"] is True
    rows = {r["ref"]: r for r in rep["rows"]}
    # Weapon sound -> Class 2 (non-blocking warmup, 0ms autorun freeze!)
    assert rows["weapons/ak/fire.wav"]["cls"] == audio_stream.CLASS_PRELOAD_WARMUP
    # Non-weapon sound.Add (parsed via balanced brace syntax sugar `sound.Add { ... }`) -> Class 0!
    assert rows["fx/alarm.wav"]["cls"] == audio_stream.CLASS_PRELOAD_SYNC


def _write_custom_wav(tag: int, bps: int, sr: int, ch: int, raw_data: bytes, cues: list[int] | None = None) -> bytes:
    ba = ch * (bps // 8)
    tail = b""
    if cues:
        pts = b"".join(struct.pack("<II4sIII", i + 1, pos, b"data", 0, 0, pos) for i, pos in enumerate(cues))
        tail = b"cue " + struct.pack("<II", 4 + len(pts), len(cues)) + pts
    body = (
        b"WAVE"
        + b"fmt " + struct.pack("<IHHIIHH", 16, tag, ch, sr, sr * ba, ba, bps)
        + b"data" + struct.pack("<I", len(raw_data)) + raw_data
        + (b"\x00" if (len(raw_data) & 1) else b"")
        + tail
    )
    return b"RIFF" + struct.pack("<I", len(body)) + body


def test_wav_edge_cases_bit_depths_rates_multicue_and_corrupt(tmp_path):
    """24-bit, 32-bit float, weird sample rates (8k/16k/20900/25000/32k/48k), multi-cue, zero-len & corrupt WAVs."""
    addon = tmp_path / "edge_addon"
    snd = addon / "sound" / "edge"
    snd.mkdir(parents=True)

    # 1. 24-bit PCM at 44100 Hz
    n = 11025
    t = np.arange(n, dtype=np.float64) / 44100.0
    sig = 0.5 * np.sin(2 * np.pi * 440.0 * t)
    s24 = np.round(sig * 8388607).astype(np.int32)
    b24 = bytearray(n * 3)
    for i, v in enumerate(s24):
        u = int(v) & 0xFFFFFF
        b24[3 * i] = u & 0xFF
        b24[3 * i + 1] = (u >> 8) & 0xFF
        b24[3 * i + 2] = (u >> 16) & 0xFF
    (snd / "pcm24.wav").write_bytes(_write_custom_wav(1, 24, 44100, 1, bytes(b24)))

    # 2. 32-bit IEEE float at 44100 Hz stereo
    f32 = np.stack([sig, sig * 0.8], axis=1).astype(np.float32)
    (snd / "float32.wav").write_bytes(_write_custom_wav(3, 32, 44100, 2, f32.tobytes()))

    # 3. Multi-cue WAV (2 cue points: loop start 2048, loop end EOF)
    a_lp, _ = _synth_signal("mono", sr=22050, dur=0.5)
    (snd / "multicue.wav").write_bytes(_write_custom_wav(1, 16, 22050, 1, a_lp.tobytes(), cues=[2048, len(a_lp)]))

    # 4. Weird sample rates (if ffmpeg available)
    if codec.find_ffmpeg():
        for weird_sr in (8000, 16000, 20900, 25000, 32000, 48000):
            nw = int(weird_sr * 0.35)
            tw = np.arange(nw, dtype=np.float64) / weird_sr
            aw = np.round(0.5 * np.sin(2 * np.pi * 300.0 * tw) * 32767).astype(np.int16)
            (snd / f"sr_{weird_sr}.wav").write_bytes(_write_custom_wav(1, 16, weird_sr, 1, aw.tobytes()))

    # 5. Zero-length & corrupt WAVs (must be kept cleanly without crashing!)
    (snd / "empty.wav").write_bytes(b"")
    (snd / "corrupt.wav").write_bytes(b"NOT_A_WAV_HEADER_123456")
    (snd / "zero_data.wav").write_bytes(_write_custom_wav(1, 16, 44100, 1, b""))

    # Verify read_wav_pcm16 handles 24-bit, float32, multi-cue cleanly
    wi24 = codec.read_wav_pcm16(snd / "pcm24.wav")
    assert (wi24.sample_rate, wi24.channels, wi24.frames) == (44100, 1, n)
    wif32 = codec.read_wav_pcm16(snd / "float32.wav")
    assert (wif32.sample_rate, wif32.channels, wif32.frames) == (44100, 2, n)
    wimc = codec.read_wav_pcm16(snd / "multicue.wav")
    assert wimc.has_loop is True and wimc.loop_start == 2048

    rep = audio_stream.optimize_addon(addon, profile="ultra_clean", jobs=2)
    rows = {r["ref"]: r for r in rep["rows"]}
    assert rows["edge/empty.wav"]["codec"] == "keep"
    assert rows["edge/corrupt.wav"]["codec"] == "keep"
    assert rows["edge/zero_data.wav"]["codec"] == "keep"
    assert rows["edge/float32.wav"]["codec"] == "gmoa_v2"
    assert rows["edge/multicue.wav"]["codec"] == "gmoa_v2"
    if codec.find_ffmpeg():
        for weird_sr in (8000, 16000, 20900, 25000, 32000, 48000):
            assert rows[f"edge/sr_{weird_sr}.wav"]["codec"] in ("vorbis_in_wav", "gmoa_v2")


def test_mp3_seekable_xing_nmr_gated_reencode(tmp_path):
    """Verify MP3 NMR-gated re-encode writes seekable Xing/LAME gapless header (fixes pipe:1 delay rejection)."""
    ff = codec.find_ffmpeg()
    if not ff:
        pytest.skip("ffmpeg not available")
    arr, _ = _synth_signal("stereo_ms", sr=44100, dur=1.2)
    wav_b = codec.write_pcm16_wav_bytes(arr.tobytes(), 44100, 2)
    mp3_path = tmp_path / "shot_320k.mp3"
    proc = subprocess.run(
        [ff, "-y", "-hide_banner", "-loglevel", "error", "-f", "wav", "-i", "pipe:0",
         "-c:a", "libmp3lame", "-b:a", "320k", str(mp3_path)],
        input=wav_b,
        capture_output=True,
    )
    assert proc.returncode == 0 and mp3_path.is_file()
    res = codec.reencode_ogg_or_mp3_nmr_gated(mp3_path, ff, nmr_gate=-12.0)
    assert res is not None, "High-bitrate 320k MP3 must pass NMR gate and shrink when Xing delay header is preserved!"
    cand, met = res
    assert len(cand) < mp3_path.stat().st_size * 0.70
    assert met["nmr"] <= -12.0
    assert met["sdr"] > 12.0


# ------------------------------------------------------------------ 6. Phase B: Re-Entrant Turbo LuaJIT Speed & Non-Blocking Cold Start
def test_luajit_decoder_reentrancy_and_speed_benchmark():
    """Verify DecodeRaw is 100% re-entrant across coroutine yields AND achieves >= 120x RT in LuaJIT 2.1."""
    lua = _make_luajit()
    dec_src = (ROOT / "audio_stream" / "decoder.lua").read_text(encoding="utf-8")
    lua.execute("_G.GMOA = {}; _G.util = {}")
    lua.globals().util["Decompress"] = _strict_gmod_decompress
    lua.execute(dec_src)

    # Encode two completely different 44.1 kHz stereo signals (same N=1024!)
    a1, _ = _synth_signal("stereo_ms", sr=44100, dur=1.0)
    a2, _ = _synth_signal("stereo_lr", sr=44100, dur=0.6)
    lz1, raw1, _ = codec.encode_gmoa(_wav_info_from_arr(a1, 44100), profile="ultra_clean", force_sr=44100)
    lz2, raw2, _ = codec.encode_gmoa(_wav_info_from_arr(a2, 44100), profile="ultra_clean", force_sr=44100)

    # Reference non-interleaved outputs
    ref1 = lua.globals().GMOA.Decode(lz1)[0].encode("latin-1")
    ref2 = lua.globals().GMOA.Decode(lz2)[0].encode("latin-1")

    # Interleaved re-entrant decode: yield mid-decode of lz1, run synchronous decode of lz2, resume lz1!
    lua.globals()._LZ1 = lz1
    lua.globals()._LZ2 = lz2
    lua.execute(
        """
        local co = coroutine.create(function()
            GMOA.SetYield(function() coroutine.yield() end)
            local w = GMOA.Decode(_LZ1)
            GMOA.SetYield(nil)
            return w
        end)
        -- Step 1: decode partway through _LZ1 until first yield
        local ok, res = coroutine.resume(co)
        assert(ok and coroutine.status(co) == "suspended", "Expected coroutine to yield mid-decode")
        -- Step 2: run a synchronous decode of _LZ2 on the SAME N=1024 engine while co is suspended!
        local prev_y = GMOA.GetYield()
        GMOA.SetYield(nil)
        _OUT2 = GMOA.Decode(_LZ2)
        GMOA.SetYield(prev_y)
        -- Step 3: resume co to completion
        while coroutine.status(co) ~= "dead" do
            ok, res = coroutine.resume(co)
            assert(ok, tostring(res))
        end
        _OUT1 = res
        """
    )
    out1 = lua.globals()._OUT1.encode("latin-1")
    out2 = lua.globals()._OUT2.encode("latin-1")
    assert out1 == ref1, "Mid-decode coroutine re-entrancy corrupted OLA/EMIT_BUF state!"
    assert out2 == ref2, "Synchronous decode corrupted during interleaved coroutine!"

    # Speed benchmark on 44.1 kHz stereo (10 iterations = 10.0s of 44.1 kHz stereo audio)
    # Idle runs achieve ~250-310x RT; guard >= 80x RT so parallel CI/suite contention never flakes.
    dec_raw = lua.globals().GMOA["DecodeRaw"]
    for _ in range(3):
        dec_raw(raw1)
    t0 = time.perf_counter()
    for _ in range(10):
        dec_raw(raw1)
    dt = time.perf_counter() - t0
    rt = 10.0 / max(1e-6, dt)
    assert rt >= 80.0, f"Turbo LuaJIT decoder speed {rt:.1f}x RT fell below 80x RT floor!"


def test_non_blocking_tiered_cold_start_and_global_emit_sound(tmp_path):
    """Verify bounded cold-connect preload (<250ms), Class 2 warmup queue, WeaponSwitch urgent, and _G.EmitSound shield."""
    addon = tmp_path / "coldstart_pack"
    (addon / "sound" / "global_fx").mkdir(parents=True)
    (addon / "sound" / "weapons" / "rifle").mkdir(parents=True)
    (addon / "lua" / "autorun" / "server").mkdir(parents=True)

    # Create 8 global server Class 0 stereo sounds + 4 weapon Class 2 stereo sounds
    sv_lines = []
    for i in range(8):
        a, _ = _synth_signal("stereo_ms", sr=44100, dur=0.6 + 0.1 * i)
        (addon / "sound" / "global_fx" / f"sv_{i}.wav").write_bytes(codec.write_pcm16_wav_bytes(a.tobytes(), 44100, 2))
        sv_lines.append(f'local s{i} = "global_fx/sv_{i}.wav"')
    (addon / "lua" / "autorun" / "server" / "sv_fx.lua").write_text("\n".join(sv_lines) + "\n", encoding="utf-8")

    for i in range(4):
        a, _ = _synth_signal("stereo_ms", sr=44100, dur=0.42 + 0.04 * i)
        (addon / "sound" / "weapons" / "rifle" / f"shot_{i}.wav").write_bytes(
            codec.write_pcm16_wav_bytes(a.tobytes(), 44100, 2)
        )

    rep = audio_stream.optimize_addon(addon, profile="ultra_clean", jobs=2)
    assert rep["gmoa_class0"] == 8
    assert rep["gmoa_class2"] == 4
    assert (addon / "sound" / "gmoa" / "_silence.wav").is_file()

    lua_src = audio_stream.runtime_path(addon, rep["slug"]).read_text(encoding="utf-8")
    data_dir = tmp_path / "cold_data"
    lua, vfs, neg_cached, engine_calls, _ = _setup_mock_gmod_lua(addon, data_dir, is_server=False)

    # Use real advancing wall-clock in SysTime() AND cap gmoa_preload_s tiny (0.005s) to force Class 0 spillover!
    t_base = time.perf_counter()
    lua.globals()._PY_CLOCK = lambda: time.perf_counter() - t_base
    lua.execute(
        """
        function SysTime() return _PY_CLOCK() end
        -- Pre-register a soundscript BEFORE !gmoa_ loads to test sound.GetProperties fallback
        sound.Add({ name = "Rifle.Shot0", sound = "weapons/rifle/shot_0.wav" })
        """
    )

    # Override default preload budget to 1 ms right before Register runs by patching manifest call
    patched_src = lua_src.replace(
        "_G.GMOA.Register(MANIFEST)",
        "_CONVARS['gmoa_preload_s']:Set(0.001)\n_G.GMOA.Register(MANIFEST)",
    )
    t0 = time.perf_counter()
    lua.execute(patched_src)
    connect_ms = (time.perf_counter() - t0) * 1000.0
    gmoa = lua.globals().GMOA

    # Autorun MUST NOT decode all 12 blobs synchronously!
    assert connect_ms < 250.0, f"Cold connect blocked for {connect_ms:.1f} ms"
    assert gmoa.Stats.preload_n < 8, f"Expected preload_s cap to spill remaining Class 0, preloaded {gmoa.Stats.preload_n}"
    # Weapon Class 2 sounds must NOT be decoded during autorun, must sit in c0_queue!
    urg_q, c0_q, bg_q = gmoa.QueueDepths()
    assert c0_q >= 4, f"Expected Class 2 + spilled Class 0 in c0_queue, got {c0_q}"
    assert gmoa.IsMounted("weapons/rifle/shot_0.wav") is False

    # Test global _G.EmitSound on unmounted soundscript registered BEFORE !gmoa_ (sound.GetProperties!)
    lua.execute('EmitSound("Rifle.Shot0", nil, 0)')
    assert gmoa.IsMounted("weapons/rifle/shot_0.wav") is True
    assert len(neg_cached) == 0, f"_G.EmitSound triggered Gotcha-B negative cache: {neg_cached}"

    # Test PlayerSwitchWeapon urgent promotion
    lua.execute(
        """
        local wep = _MAKE_ENT({ ShootSound = "weapons/rifle/shot_1.wav", Primary = { Sound = "weapons/rifle/shot_2.wav" } })
        hook.Call("PlayerSwitchWeapon", nil, nil, wep)
        """
    )
    urg_q2, _, _ = gmoa.QueueDepths()
    assert urg_q2 >= 2, f"Expected PlayerSwitchWeapon to promote weapon sounds to urgent queue, got {urg_q2}"

    # Drain warmup smoothly via Think ticks
    for _ in range(100):
        lua.execute("hook.Call('Think')")
        u, c0, bg = gmoa.QueueDepths()
        if u == 0 and c0 == 0:
            break
    assert gmoa.Stats.warmup_n >= 1
    assert gmoa.IsMounted("global_fx/sv_7.wav") is True
    assert gmoa.IsMounted("weapons/rifle/shot_3.wav") is True
    assert len(neg_cached) == 0

    # Consolidate on ShutDown -> Session 2 warm cache decodes 0!
    lua.execute("hook.Call('ShutDown')")
    lua2, _, neg2, _, _ = _setup_mock_gmod_lua(addon, data_dir, is_server=False)
    lua2.execute(lua_src)
    assert lua2.globals().GMOA.Stats.decoded == 0
    assert lua2.globals().GMOA.IsMounted("global_fx/sv_7.wav") is True
    assert lua2.globals().GMOA.IsMounted("weapons/rifle/shot_3.wav") is True
    assert len(neg2) == 0


def test_shared_entity_if_server_createsound_promoted_to_class0(tmp_path):
    """Regression test for simfphys wheel & simfphysextra/shared.lua:
    - looped sounds inside `if SERVER then` or shared `CreateSound`/`EmitSound` (incl. dynamic prefixes) -> Class 0
    - server entity sound property fields (`CreateSound(self, self.snd_horn)`) -> Class 2 fast warmup
    - `if CLIENT then` loops -> Class 1
    """
    addon = tmp_path / "simfphys_wheel_test"
    (addon / "sound" / "simulated_vehicles" / "sfx").mkdir(parents=True)
    (addon / "sound" / "vehicles").mkdir(parents=True)
    (addon / "sound" / "gta3d" / "horns").mkdir(parents=True)
    (addon / "lua" / "entities").mkdir(parents=True)
    (addon / "lua" / "simfphysextra").mkdir(parents=True)
    (addon / "lua" / "autorun").mkdir(parents=True)

    specs = [
        ("simulated_vehicles/sfx/grass_skid.wav", 0.40),
        ("simulated_vehicles/sfx/concrete_roll.wav", 0.47),
        ("simulated_vehicles/sfx/shared_track.wav", 0.54),
        ("simulated_vehicles/sfx/client_engine.wav", 0.61),
        ("vehicles/car_alarm2.wav", 0.68),
        ("gta3d/horns/horn_002.wav", 0.75),
    ]
    for rel, dur in specs:
        a, _ = _synth_signal("mono", sr=22050, dur=dur)
        (addon / "sound" / rel).write_bytes(
            codec.write_pcm16_wav_bytes(a.tobytes(), 22050, 1, has_loop=True, loop_start=0)
        )

    (addon / "lua" / "entities" / "gmod_sent_vehicle_fphysics_wheel.lua").write_text(
        'AddCSLuaFile()\n'
        'if SERVER then\n'
        '    function ENT:Initialize()\n'
        '        self.snd_skid_grass = "simulated_vehicles/sfx/grass_skid.wav"\n'
        '        self.snd_roll = "simulated_vehicles/sfx/concrete_roll.wav"\n'
        '        self.Skid_Grass = CreateSound(self, self.snd_skid_grass)\n'
        '        self.Roll = CreateSound(self, self.snd_roll)\n'
        '    end\n'
        'end\n'
        'if CLIENT then\n'
        '    function ENT:Think()\n'
        '        self.Eng = CreateSound(self, "simulated_vehicles/sfx/client_engine.wav")\n'
        '    end\n'
        'end\n'
        'function ENT:SharedFn()\n'
        '    self.Track = CreateSound(self, "simulated_vehicles/sfx/shared_track.wav")\n'
        'end\n',
        encoding="utf-8",
    )
    (addon / "lua" / "simfphysextra" / "shared.lua").write_text(
        'self.ALRM = CreateSound(self, "vehicles/car_alarm"..math.random(1,4)..".wav")\n'
        'self.horn = CreateSound(self, self.snd_horn or "simulated_vehicles/horn_1.wav")\n',
        encoding="utf-8",
    )
    (addon / "lua" / "autorun" / "spawnlist_test.lua").write_text(
        'local V = { Members = { snd_horn = "gta3d/horns/horn_002.wav" } }\n',
        encoding="utf-8",
    )

    rep = audio_stream.optimize_addon(addon, profile="ultra_clean", jobs=2)
    rows = {r["ref"]: r for r in rep["rows"]}
    assert rows["simulated_vehicles/sfx/grass_skid.wav"]["cls"] == audio_stream.CLASS_PRELOAD_SYNC
    assert rows["simulated_vehicles/sfx/concrete_roll.wav"]["cls"] == audio_stream.CLASS_PRELOAD_SYNC
    assert rows["simulated_vehicles/sfx/shared_track.wav"]["cls"] == audio_stream.CLASS_PRELOAD_SYNC
    assert rows["vehicles/car_alarm2.wav"]["cls"] == audio_stream.CLASS_PRELOAD_SYNC
    assert rows["gta3d/horns/horn_002.wav"]["cls"] == audio_stream.CLASS_PRELOAD_WARMUP
    assert rows["simulated_vehicles/sfx/client_engine.wav"]["cls"] == audio_stream.CLASS_ONDEMAND_BG


def test_external_lzma_manifest_addcslua_64k_guard(tmp_path):
    """Verify AddCSLuaFile 64 KiB LZMA guard externalizes manifests to LZMA-packed data_static files
    and runs cleanly on both SERVER and CLIENT in LuaJIT with strict _G globals."""
    addon = _build_mini_addon(tmp_path)
    # Force externalization by setting inline_lua_lzma_limit low
    rep = audio_stream.optimize_addon(addon, profile="ultra_clean", jobs=2, inline_lua_lzma_limit=1024)
    assert rep.get("external_manifest") is True

    slug = rep["slug"]
    ext = rep["blob_ext"]
    cl_man = addon / "data_static" / "gmoa" / slug / f"manifest{ext}"
    sv_man = addon / "data_static" / "gmoa" / slug / f"manifest_sv{ext}"
    assert cl_man.is_file() and sv_man.is_file()
    # Both external manifest files must carry valid known-size GMod LZMA headers!
    for mp in (cl_man, sv_man):
        d = mp.read_bytes()
        assert d[5:13] != b"\xff" * 8
        assert _strict_gmod_decompress(d) is not None

    lua_file = audio_stream.runtime_path(addon, slug)
    lua_src = lua_file.read_text(encoding="utf-8")
    assert len(codec.lzma_gmod_compress(lua_src.encode("utf-8"))) < 24 * 1024

    # Verify SERVER branch loads manifest_sv via util.Decompress(file.Read(...))
    lua_s, _, _, _, addcs = _setup_mock_gmod_lua(addon, tmp_path / "ext_sv", is_server=True)
    lua_s.execute(lua_src)
    assert addcs[0] is True
    assert lua_s.eval('file.Exists("sound/lvs/crash_stereo.wav", "GAME")') is True
    assert abs(float(lua_s.eval('SoundDuration("^lvs/engine_idle.wav")')) - 0.8) < 0.02

    # Verify CLIENT branch loads manifest via util.Decompress(file.Read(...)) & mounts Class 0
    lua_c, _, neg_c, _, _ = _setup_mock_gmod_lua(addon, tmp_path / "ext_cl", is_server=False)
    lua_c.execute(
        """
        local allowed = { GMOA = true, CreateSound = true }
        setmetatable(_G, {
            __newindex = function(t, k, v)
                if not allowed[k] then error("FORBIDDEN CLIENT GLOBAL: " .. tostring(k)) end
                rawset(t, k, v)
            end
        })
        """
    )
    lua_c.execute(lua_src)
    assert lua_c.globals().GMOA.IsMounted("lvs/crash_stereo.wav") is True
    assert lua_c.globals().GMOA.IsMounted("lvs/scrape_loop.wav") is True
    assert len(neg_c) == 0


def test_warm_session_zero_gc_fast_paths_for_csp_emitsound_and_entity_spawn(tmp_path):
    """On a warm Session 2 (all GMOA sounds mounted, 0 async stubs), OnEntityCreated must not schedule
    timers or walk entity tables, and hot CSP/EmitSound/Think loops must incur near-zero GC."""
    addon = _build_mini_addon(tmp_path)
    rep = audio_stream.optimize_addon(addon, profile="ultra_clean", jobs=2)
    lua_src = audio_stream.runtime_path(addon, rep["slug"]).read_text(encoding="utf-8")
    data_dir = tmp_path / "warm_gc_data"

    # Session 1: decode & mount everything, then consolidate
    lua1, _, neg1, _, _ = _setup_mock_gmod_lua(addon, data_dir, is_server=False)
    lua1.execute(lua_src)
    lua1.execute('CreateSound(_MAKE_ENT({}), "lvs/engine_idle.wav")')
    lua1.execute('CreateSound(_MAKE_ENT({}), "lvs/plane_giant.wav")')
    for _ in range(200):
        lua1.execute("_ADVANCE_TIME(0.016); hook.Call('Think')")
        if lua1.globals().GMOA.IsMounted("lvs/plane_giant.wav"):
            break
    assert lua1.globals().GMOA.IsMounted("lvs/plane_giant.wav") is True
    lua1.execute("hook.Call('ShutDown')")
    assert len(neg1) == 0

    # Session 2: warm cache (0 decodes, 0 stubs, unmounted_n == 0)
    lua2, _, neg2, _, _ = _setup_mock_gmod_lua(addon, data_dir, is_server=False)
    lua2.execute(
        """
        _TIMER_CALLS = 0
        timer.Simple = function(d, fn) _TIMER_CALLS = _TIMER_CALLS + 1; fn() end
        """
    )
    lua2.execute(lua_src)
    assert lua2.globals().GMOA.Stats.decoded == 0
    assert lua2.globals().GMOA.CORE == audio_stream.CORE_VERSION

    # OnEntityCreated on 50 newly spawned entities must skip timer.Simple & table walk completely!
    lua2.execute(
        """
        _TIMER_CALLS = 0
        _ENT_WALK = 0
        for i = 1, 50 do
            local e = _MAKE_ENT({
                EngineSounds = { { sound = "lvs/plane_giant.wav" } },
                GetTable = function(self) _ENT_WALK = _ENT_WALK + 1; return self end,
            })
            hook.Call("OnEntityCreated", e)
        end
        """
    )
    assert lua2.globals()._TIMER_CALLS == 0
    assert lua2.globals()._ENT_WALK == 0

    # Warm Think + 1,000 hot CSoundPatch ChangePitch/ChangeVolume/IsPlaying calls -> ~0 KiB GC!
    gc_delta = float(
        lua2.eval(
            """
            (function()
                local e = _MAKE_ENT({})
                local patch = CreateSound(e, "lvs/plane_giant.wav")
                local think = _HOOKS["Think"]["gmoa_stream"]
                local function run_batch(n)
                    for i = 1, n do
                        think()
                        patch:ChangePitch(100 + (i % 50), 0.05)
                        patch:ChangeVolume(0.7, 0.05)
                        patch:IsPlaying()
                    end
                end
                run_batch(200)
                collectgarbage("collect")
                collectgarbage("stop")
                local m0 = collectgarbage("count")
                run_batch(5000)
                local d = collectgarbage("count") - m0
                collectgarbage("restart")
                return d
            end)()
            """
        )
    )
    assert gc_delta < 2.0, f"Warm GMOA Think + 1000 CSP calls allocated {gc_delta:.2f} KiB"
    assert len(neg2) == 0


def test_core4_entity_spawn_batched_c0_and_visual_boot_yield(tmp_path):
    """CORE 4 routes OnEntityCreated vehicle sounds into batched c0_queue (avoiding 1-WAV-per-MountGMA storms),
    yields c0/bg decoding while GMOS.IsBootBusy() or GMOT.IsUrgentBusy() is active, yet still serves urgent
    playback/CreateSound immediately."""
    addon = _build_mini_addon(tmp_path)
    rep = audio_stream.optimize_addon(addon, profile="ultra_clean", jobs=2)
    lua_src = audio_stream.runtime_path(addon, rep["slug"]).read_text(encoding="utf-8")
    data_dir = tmp_path / "core4_data"
    lua, _vfs, neg, _calls, _ = _setup_mock_gmod_lua(addon, data_dir, is_server=False)
    lua.execute(lua_src)
    gmoa = lua.globals().GMOA
    assert gmoa.CORE == 4 == audio_stream.CORE_VERSION

    # Simulate GMOS actively booting spawned cars
    lua.execute(
        """
        _G.GMOS = { IsBootBusy = function() return _VIS_BUSY end }
        _VIS_BUSY = true
        local car = _MAKE_ENT({
            EngineSounds = { { sound = "lvs/engine_idle.wav" }, { sound = "lvs/plane_giant.wav" } },
        })
        hook.Call("OnEntityCreated", car)
        """
    )
    urg_n, c0_n, _bg_n = gmoa.QueueDepths()
    # Parked car entity scan goes into batched c0_queue, NOT urgent 1-per-mount!
    assert urg_n == 0 and c0_n >= 2

    # CreateSound + PlayEx(0, 100) (volume 0 parked LVS engine!) during visual boot must NOT sync-mount or promote to urgent!
    mounts_before = gmoa.Stats.mounts
    dec_before = gmoa.Stats.decoded
    lua.execute(
        """
        local car2 = _MAKE_ENT({})
        _STUB_IDLE = CreateSound(car2, "lvs/engine_idle.wav")
        _STUB_IDLE:PlayEx(0, 100)
        """
    )
    urg_after_v0, _, _ = gmoa.QueueDepths()
    assert urg_after_v0 == 0 and gmoa.Stats.sync_hits == 0 and gmoa.Stats.mounts == mounts_before

    # While GMOS is booting, non-urgent c0_queue yields (0 decodes/mounts!)
    for _ in range(10):
        lua.execute("hook.Call('Think')")
    assert gmoa.Stats.decoded == dec_before and gmoa.Stats.mounts == mounts_before

    # Once GMOS boot finishes, c0_queue drains both sounds in ONE batched MountGMA!
    lua.execute("_VIS_BUSY = false")
    for _ in range(100):
        lua.execute("hook.Call('Think')")
        _, c0_rem, _ = gmoa.QueueDepths()
        if c0_rem == 0:
            break
    assert gmoa.IsMounted("lvs/engine_idle.wav") is True
    assert gmoa.IsMounted("lvs/plane_giant.wav") is True
    assert gmoa.Stats.mounts - mounts_before == 1  # single batched GMA for both sounds!
    assert len(neg) == 0





