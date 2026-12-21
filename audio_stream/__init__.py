"""Audio stream (GMOA v2.1 + Hybrid Native Vorbis-in-WAV + NMR-gated OGG/MP3).

Implements Zero-Stub Direct-Path Mounting (empirically verified SP + dedicated server `sv_allowcslua 0`):
- Non-looped mono WAVs and always-`^`/`)`-prefixed non-looped stereo WAVs (when `SoundDuration` is
  unused) -> native OGG-Vorbis stored under their original `.wav` filename directly in `sound/`.
- Looped WAVs and unprefixed non-looped stereo WAVs -> C++17 GMOA v2.1 blobs in
  `data_static/gmoa/<slug>/<i><ext>`, decoded in LuaJIT into native PCM16 WAVs with exact RIFF `cue `
  loop chunks and mounted at their original `sound/<orig>.wav` paths via persistent `data/gmoa/` GMAs.
- Existing `.ogg` and `.mp3` files -> PEAQ-NMR gated re-encoding (only replaced when >=5% smaller and
  transparent).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Optional

from .codec import (
    DLL_NAME,
    PROFILES,
    WavInfo,
    available,
    encode_gmoa,
    encode_msadpcm_wav,
    encode_vorbis_in_wav,
    find_ffmpeg,
    lzma_gmod_compress,
    make_silence_wav,
    read_wav_pcm16,
    reencode_ogg_or_mp3_nmr_gated,
)

PACKAGE = Path(__file__).resolve().parent
CORE_VERSION = 4
BLOB_DIR = "data_static/gmoa"
SILENCE_REL = "sound/gmoa/_silence.wav"
MAX_INLINE_LUA_LZMA = 48 * 1024  # Safe margin under GMod AddCSLuaFile 64 KiB LZMA ceiling

CLASS_PRELOAD_SYNC = 0
CLASS_ONDEMAND_BG = 1
CLASS_PRELOAD_WARMUP = 2

_CLASS_PRIORITY = {
    CLASS_PRELOAD_SYNC: 0,
    CLASS_PRELOAD_WARMUP: 1,
    CLASS_ONDEMAND_BG: 2,
}

_PREFIX_CHARS = set("*#@><^)}!?$&~`+%( ")


def slug_for(addon_name: str) -> str:
    return hashlib.sha1(addon_name.lower().encode("utf-8")).hexdigest()[:10]


def runtime_path(root: Path, slug: str) -> Path:
    return Path(root) / "lua" / "autorun" / f"!gmoa_{slug}.lua"


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".gmoa_tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _strip_lua_comments(text: str) -> str:
    text = re.sub(r"--\[\[.*?\]\]", "", text, flags=re.S)
    text = re.sub(r"--[^\n]*", "", text)
    return text


def _norm_sound_ref(s: str) -> tuple[str, str]:
    s = s.replace("\\", "/")
    i = 0
    while i < len(s) and s[i] in _PREFIX_CHARS:
        i += 1
    pref = s[:i]
    rest = re.sub(r"/+", "/", s[i:].lstrip("/")).lower()
    if rest.startswith("sound/"):
        rest = rest[6:]
    return pref, rest


def _extract_balanced_sound_add(text: str) -> list[str]:
    """Extract table bodies of `sound.Add({ ... })` and `sound.Add { ... }` handling nested tables."""
    out: list[str] = []
    n = len(text)
    for m in re.finditer(r"\bsound\.Add\s*(?:\(\s*)?\{", text, flags=re.I):
        i = m.end()
        depth = 1
        in_str: Optional[str] = None
        start = i
        while i < n and depth > 0:
            ch = text[i]
            if in_str is not None:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == in_str:
                    in_str = None
            else:
                if ch in ("'", '"'):
                    in_str = ch
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        out.append(text[start:i])
                        break
            i += 1
    return out


_WEB_AUDIO_PROTECTED_TREES = (
    ("sound", "glide", "streams"),
    ("sound", "glide_experiments"),
    ("sound", "glide", "impulse_response"),
    ("sound", "glide", "webaudio"),
)
_JSON_WAV_RX = re.compile(r'"([^"]+?\.wav)"', re.I)
_LUA_DIRECT_PLAY_RX = re.compile(
    r"""(?:\bsound\.PlayFile\s*\(|\bStallHornSound\s*=|:AddLayer\s*\()[^)\r\n]*?["']([^"'\r\n]{1,260}\.wav)["']""",
    re.I,
)


def _find_subdir(parent: Path, name: str) -> Optional[Path]:
    direct = parent / name
    if direct.is_dir():
        return direct
    want = name.lower()
    try:
        for p in parent.iterdir():
            if p.is_dir() and p.name.lower() == want:
                return p
    except OSError:
        pass
    return None


def _find_subpath(root: Path, parts: tuple[str, ...]) -> Optional[Path]:
    cur: Optional[Path] = root
    for part in parts:
        if cur is None:
            return None
        cur = _find_subdir(cur, part)
    return cur


def find_web_audio_protected_wavs(root: Path, siblings: Optional[list[Path]] = None) -> set[str]:
    """Port of AudioWebSafetyClassifier.cs + WebAudio Convolver/BASS PlayFile protection.

    Returns normalized lowercase `sound/`-relative refs (e.g. `glide/streams/.../idle.wav`) that
    MUST remain untouched native uncompressed PCM in `sound/` (never GMOA-streamed or Vorbis-in-WAV).
    """
    root = Path(root)
    sound_dir = _find_subdir(root, "sound")
    if sound_dir is None:
        return set()

    # Build a case-insensitive index of every .wav under sound/ once (essential on Linux)
    wav_by_rel: set[str] = set()
    for wp in sound_dir.rglob("*"):
        if wp.is_file() and wp.suffix.lower() == ".wav":
            wav_by_rel.add(wp.relative_to(sound_dir).as_posix().lower())

    protected: set[str] = set()

    # 1. Protected trees in this addon (exact AudioWebSafetyClassifier.cs trees + Glide WebAudio IRs)
    protected_prefixes = tuple("/".join(parts[1:]).lower() + "/" for parts in _WEB_AUDIO_PROTECTED_TREES)
    for rel in wav_by_rel:
        if rel.startswith(protected_prefixes):
            protected.add(rel)

    # 2. Any .wav referenced in data_static/glide/stream_presets/**/*.json (this addon + siblings)
    scan_roots = [root] + [Path(s) for s in (siblings or []) if s and Path(s).is_dir()]
    for sroot in scan_roots:
        preset_root = _find_subpath(sroot, ("data_static", "glide", "stream_presets"))
        if preset_root is None:
            continue
        for jp in preset_root.rglob("*"):
            if not jp.is_file() or jp.suffix.lower() != ".json":
                continue
            try:
                content = jp.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for m in _JSON_WAV_RX.finditer(content):
                raw_path = m.group(1).strip()
                if not raw_path:
                    continue
                _, ref = _norm_sound_ref(raw_path)
                if ref in wav_by_rel:
                    protected.add(ref)

    # 3. Direct BASS sound.PlayFile / Glide StallHornSound / :AddLayer WAV literals in Lua
    for sroot in scan_roots:
        for lp in sroot.rglob("*"):
            if not lp.is_file() or lp.suffix.lower() != ".lua":
                continue
            if lp.name.lower().startswith("!gmoa_"):
                continue
            try:
                raw = lp.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if "PlayFile" not in raw and "StallHornSound" not in raw and "AddLayer" not in raw:
                continue
            clean = _strip_lua_comments(raw)
            for m in _LUA_DIRECT_PLAY_RX.finditer(clean):
                _, ref = _norm_sound_ref(m.group(1))
                if ref in wav_by_rel:
                    protected.add(ref)

    return protected


_LUA_BLOCK_TOK_RX = re.compile(
    r"""(?P<str>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\[\[.*?\]\]|\[=\[.*?\]=\])|"""
    r"""(?P<kw>\b(?:if|elseif|else|then|function|for|while|repeat|until|do|end|SERVER|CLIENT|not)\b)""",
    re.S,
)
_LUA_EMIT_OR_CS_WAV_RX = re.compile(
    r"""(?:\bCreateSound|\bEmitSound)\s*\([^)\r\n]*?["']([^"'\r\n]{1,260}\.wav)["']""",
    re.I,
)
_LUA_EMIT_OR_CS_PREFIX_RX = re.compile(
    r"""(?:\bCreateSound|\bEmitSound)\s*\([^)\r\n]*?["']([^"'\r\n]{3,200})["']\s*\.\.""",
    re.I,
)
_LUA_CS_PROP_RX = re.compile(
    r"""\bCreateSound\s*\([^,)\r\n]+,\s*(?:self|ent|[a-z_][a-z0-9_]*)\.(snd_[a-z0-9_]+|PolRadioSound)\b""",
    re.I,
)


def _extract_shared_server_blocks(clean: str) -> tuple[list[str], str]:
    """From a shared Lua file, return (server_only_blocks, shared_non_client_text).

    - `server_only_blocks`: contents of `if SERVER then ...`, `if not CLIENT then ...`,
      and the `else` branch of `if CLIENT then ... else ... end`.
    - `shared_non_client_text`: file text with `if CLIENT then ...` / `if not SERVER then ...`
      blocks stripped so shared `CreateSound`/`EmitSound` calls are caught without false positives
      from client-only blocks.
    """
    sv_blocks: list[str] = []
    cl_spans: list[tuple[int, int]] = []

    tokens = list(_LUA_BLOCK_TOK_RX.finditer(clean))
    n = len(tokens)
    depth = 0
    expect_do = False
    # Stack entries: (depth, kind, start_pos) where kind is "sv" or "cl"
    branch_stack: list[tuple[int, str, int]] = []
    i = 0
    while i < n:
        m = tokens[i]
        kw = m.group("kw")
        if not kw:
            i += 1
            continue
        if kw in ("for", "while"):
            depth += 1
            expect_do = True
        elif kw == "do":
            if expect_do:
                expect_do = False
            else:
                depth += 1
        elif kw == "function":
            depth += 1
        elif kw == "repeat":
            depth += 1
        elif kw == "until":
            depth = max(0, depth - 1)
        elif kw == "if":
            expect_do = False
            j = i + 1
            cond_kws: list[str] = []
            while j < n and j < i + 6:
                tk = tokens[j].group("kw")
                if tk == "then":
                    break
                if tk:
                    cond_kws.append(tk)
                j += 1
            kind: Optional[str] = None
            if j < n and tokens[j].group("kw") == "then":
                between = clean[m.end():tokens[j].start()].strip()
                while between.startswith("(") and between.endswith(")"):
                    between = between[1:-1].strip()
                if cond_kws == ["SERVER"] and between == "SERVER":
                    kind = "sv"
                elif cond_kws == ["not", "CLIENT"] and re.fullmatch(r"not\s*\(?\s*CLIENT\s*\)?", between):
                    kind = "sv"
                elif cond_kws == ["CLIENT"] and between == "CLIENT":
                    kind = "cl"
                elif cond_kws == ["not", "SERVER"] and re.fullmatch(r"not\s*\(?\s*SERVER\s*\)?", between):
                    kind = "cl"
            depth += 1
            if kind is not None:
                branch_stack.append((depth, kind, tokens[j].end()))
                i = j + 1
                continue
        elif kw == "else":
            if branch_stack and branch_stack[-1][0] == depth:
                d0, kind, st_pos = branch_stack.pop()
                if kind == "sv":
                    sv_blocks.append(clean[st_pos:m.start()])
                    branch_stack.append((d0, "cl", m.end()))
                else:
                    cl_spans.append((st_pos, m.start()))
                    branch_stack.append((d0, "sv", m.end()))
        elif kw == "elseif":
            if branch_stack and branch_stack[-1][0] == depth:
                _, kind, st_pos = branch_stack.pop()
                if kind == "sv":
                    sv_blocks.append(clean[st_pos:m.start()])
                else:
                    cl_spans.append((st_pos, m.start()))
        elif kw == "end":
            if branch_stack and branch_stack[-1][0] == depth:
                _, kind, st_pos = branch_stack.pop()
                if kind == "sv":
                    sv_blocks.append(clean[st_pos:m.start()])
                else:
                    cl_spans.append((st_pos, m.start()))
            depth = max(0, depth - 1)
        i += 1

    if not cl_spans:
        non_cl_text = clean
    else:
        cl_spans.sort()
        pieces: list[str] = []
        cur = 0
        for s0, s1 in cl_spans:
            if s0 > cur:
                pieces.append(clean[cur:s0])
            if s1 > cur:
                cur = s1
        if cur < len(clean):
            pieces.append(clean[cur:])
        non_cl_text = "\n".join(pieces)
    return sv_blocks, non_cl_text


def _scan_lua_corpus(roots: list[Path]) -> dict:
    """Scan Lua across addon + siblings for SoundDuration, sound.Add refs, server refs, and ^/) prefixes."""
    all_parts: list[str] = []
    sv_parts: list[str] = []
    shared_sv_call_refs: set[str] = set()
    sv_dyn_prefixes: set[str] = set()
    sv_prop_names: set[str] = set()
    sound_add_parts: list[str] = []
    has_sound_duration = False

    sd_rx = re.compile(r"\bSoundDuration\s*\(")

    for root in roots:
        if not root or not Path(root).is_dir():
            continue
        for p in sorted(q for q in Path(root).rglob("*") if q.is_file() and q.suffix.lower() == ".lua"):
            name_l = p.name.lower()
            if name_l.startswith("!gmoa_"):
                continue
            try:
                raw = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            clean = _strip_lua_comments(raw)
            if sd_rx.search(clean):
                has_sound_duration = True
            all_parts.append(clean)
            rel_l = "/" + p.relative_to(root).as_posix().lower()
            is_server_file = (
                name_l == "init.lua"
                or name_l.startswith("sv_")
                or "/server/" in rel_l
                or "/autorun/server/" in rel_l
            )
            is_client_file = (
                name_l == "cl_init.lua"
                or name_l.startswith("cl_")
                or "/client/" in rel_l
                or "/autorun/client/" in rel_l
            )
            if is_server_file:
                sv_parts.append(clean)
                non_cl = clean
            elif not is_client_file:
                # Shared Lua file (e.g. lua/entities/gmod_sent_vehicle_fphysics_wheel.lua, shared.lua, autorun/*.lua):
                # 1) All .wav refs inside `if SERVER then` / `if not CLIENT then` / `if CLIENT ... else` blocks
                # 2) Direct CreateSound/EmitSound .wav literals, dynamic prefixes & property names in non-client code
                if "SERVER" in clean or "CLIENT" in clean:
                    sv_blocks, non_cl = _extract_shared_server_blocks(clean)
                    if sv_blocks:
                        sv_parts.extend(sv_blocks)
                else:
                    non_cl = clean
                if "CreateSound" in non_cl or "EmitSound" in non_cl:
                    for m in _LUA_EMIT_OR_CS_WAV_RX.finditer(non_cl):
                        _, ref = _norm_sound_ref(m.group(1))
                        shared_sv_call_refs.add(ref)
            else:
                non_cl = ""
            if non_cl and ("CreateSound" in non_cl or "EmitSound" in non_cl):
                for m in _LUA_EMIT_OR_CS_PREFIX_RX.finditer(non_cl):
                    _, pref_path = _norm_sound_ref(m.group(1))
                    if len(pref_path) >= 3 and "/" in pref_path:
                        sv_dyn_prefixes.add(pref_path)
                for m in _LUA_CS_PROP_RX.finditer(non_cl):
                    sv_prop_names.add(m.group(1).lower())
            if "sound.Add" in clean or "sound.add" in clean.lower():
                sound_add_parts.extend(_extract_balanced_sound_add(clean))

    all_text = "\n".join(all_parts)
    sv_text = "\n".join(sv_parts)
    sa_text = "\n".join(sound_add_parts)

    # Extract all quoted strings referencing .wav paths once (O(N) instead of O(files * text)!)
    str_rx = re.compile(r"""["']([^"'\r\n]{1,260}\.wav)["']""", re.I)

    prefixes_by_ref: dict[str, list[str]] = {}
    for m in str_rx.finditer(all_text):
        pref, ref = _norm_sound_ref(m.group(1))
        prefixes_by_ref.setdefault(ref, []).append(pref)

    sound_add_refs: set[str] = set()
    for m in str_rx.finditer(sa_text):
        _pref, ref = _norm_sound_ref(m.group(1))
        sound_add_refs.add(ref)

    server_refs: set[str] = set(shared_sv_call_refs)
    for m in str_rx.finditer(sv_text):
        _pref, ref = _norm_sound_ref(m.group(1))
        server_refs.add(ref)

    # Resolve server-side entity sound properties (e.g. `snd_horn = "..."`, `snd_starter = "..."`)
    # into warmup refs so they decode smoothly right after connect without blocking join!
    server_warmup_refs: set[str] = set()
    if sv_prop_names:
        prop_alt = "|".join(re.escape(k) for k in sorted(sv_prop_names))
        prop_assign_rx = re.compile(
            rf"""\b(?:{prop_alt})\s*=\s*["']([^"'\r\n]{{1,260}}\.wav)["']""",
            re.I,
        )
        for m in prop_assign_rx.finditer(all_text):
            _pref, ref = _norm_sound_ref(m.group(1))
            server_warmup_refs.add(ref)

    return {
        "has_sound_duration": has_sound_duration,
        "prefixes_by_ref": prefixes_by_ref,
        "sound_add_refs": sound_add_refs,
        "server_refs": server_refs,
        "server_dyn_prefixes": tuple(sorted(sv_dyn_prefixes)),
        "server_warmup_refs": server_warmup_refs,
    }


def _is_always_spatial_prefixed(ref: str, prefixes_by_ref: dict[str, list[str]]) -> bool:
    prefs = prefixes_by_ref.get(ref)
    if not prefs:
        return False
    return all(len(p) > 0 and p[0] in ("^", ")") for p in prefs)


def compose_runtime(
    client_manifest: dict,
    server_manifest: dict,
    *,
    cl_manifest_path: Optional[str] = None,
    sv_manifest_path: Optional[str] = None,
) -> str:
    """Build `lua/autorun/!gmoa_<slug>.lua` with SERVER shim + CLIENT shared core + manifests.

    When `cl_manifest_path`/`sv_manifest_path` are provided, manifests are loaded from LZMA-packed
    `data_static/gmoa/<slug>/manifest*` files so `!gmoa_<slug>.lua` stays ~15 KiB LZMA regardless
    of addon sound count (always well under GMod AddCSLuaFile's hard 64 KiB LZMA ceiling).
    """
    server_shim = (PACKAGE / "server_shim.lua").read_text(encoding="utf-8")
    decoder = (PACKAGE / "decoder.lua").read_text(encoding="utf-8")
    runtime = (PACKAGE / "runtime.lua").read_text(encoding="utf-8")

    if sv_manifest_path:
        sv_loader = (
            f'    local _sv_raw = file.Read("{sv_manifest_path}", "GAME")\n'
            "    local SV_MANIFEST = _sv_raw and util.JSONToTable(util.Decompress(_sv_raw) or \"\") or nil\n"
        )
    else:
        sv_json = json.dumps(server_manifest, separators=(",", ":"), sort_keys=True)
        level = "=="
        while f"]{level}]" in sv_json:
            level += "="
        sv_loader = f"    local SV_MANIFEST = util.JSONToTable([{level}[{sv_json}]{level}])\n"

    if cl_manifest_path:
        cl_loader = (
            f'local _cl_raw = file.Read("{cl_manifest_path}", "GAME")\n'
            'local MANIFEST = _cl_raw and util.JSONToTable(util.Decompress(_cl_raw) or "") or nil\n'
        )
    else:
        cl_json = json.dumps(client_manifest, separators=(",", ":"), sort_keys=True)
        level = "=="
        while f"]{level}]" in cl_json:
            level += "="
        cl_loader = f"local MANIFEST = util.JSONToTable([{level}[{cl_json}]{level}])\n"

    return (
        "-- Audio stream of this addon (GMod Addon Optimizer GMOA v2.1): Zero-Stub Direct-Path Mounting.\n"
        "if SERVER then\n"
        "    AddCSLuaFile()\n"
        f"{sv_loader}"
        f"    if (_G.GMOA_SV and _G.GMOA_SV.CORE or 0) < {CORE_VERSION} then\n"
        f"{server_shim}\n"
        f"        _G.GMOA_SV.CORE = {CORE_VERSION}\n"
        "    end\n"
        "    _G.GMOA_SV.Register(SV_MANIFEST)\n"
        "    return\n"
        "end\n"
        f"{cl_loader}"
        f"if (_G.GMOA and _G.GMOA.CORE or 0) < {CORE_VERSION} then\n"
        f"{decoder}\n"
        f"{runtime}\n"
        f"    _G.GMOA.CORE = {CORE_VERSION}\n"
        "end\n"
        "_G.GMOA.Register(MANIFEST)\n"
    )


def _discover_siblings(root: Path, siblings: Optional[list[Path]]) -> list[Path]:
    if siblings is not None:
        return [Path(s) for s in siblings if Path(s).resolve() != root.resolve()]
    try:
        from texlab.density import sibling_roots
        return list(sibling_roots(root))
    except Exception:
        return []


def _choose_stream_extension(root: Path) -> tuple[str, bool]:
    try:
        from texlab.packing import stream_extension
        return stream_extension(str(root), BLOB_DIR)
    except Exception:
        return ".dat", True


def optimize_addon(
    root: Path,
    profile: str = "ultra_clean",
    *,
    jobs: int = 0,
    ffmpeg_exe: Optional[str] = None,
    siblings: Optional[list[Path]] = None,
    work_dir: Optional[Path] = None,
    allow_vorbis_in_wav: bool = True,
    reencode_ogg_mp3: bool = True,
    inline_lua_lzma_limit: int = MAX_INLINE_LUA_LZMA,
    emit: Optional[Callable] = None,
) -> dict:
    """Optimize all audio in addon `root` in-place using GMOA v2.1 + Hybrid Vorbis-in-WAV + NMR OGG/MP3."""
    t_start = time.perf_counter()
    root = Path(root)
    emit = emit or (lambda *a: None)
    if profile not in PROFILES:
        raise ValueError(f"Unknown audio profile {profile!r}; expected one of {sorted(PROFILES)}")
    if not available():
        raise RuntimeError(f"{DLL_NAME} is unavailable; build native/gmoa_cpp/build.ps1 or scripts/build_linux_native.sh first")

    p_cfg = PROFILES[profile]
    ff = find_ffmpeg(ffmpeg_exe)
    sound_dir = _find_subdir(root, "sound")
    slug_base = slug_for(root.name)
    ext, packed = _choose_stream_extension(root)

    summary = {
        "addon": root.name,
        "profile": profile,
        "slug": slug_base,
        "blob_ext": ext,
        "packed": packed,
        "ffmpeg": ff or "",
        "before_bytes": 0,
        "after_bytes": 0,
        "wav_before": 0,
        "wav_after": 0,
        "ogg_before": 0,
        "ogg_after": 0,
        "mp3_before": 0,
        "mp3_after": 0,
        "gmoa_blobs": 0,
        "gmoa_files": 0,
        "gmoa_unique_blobs": 0,
        "gmoa_dedup_saved": 0,
        "gmoa_class0": 0,
        "gmoa_class1": 0,
        "gmoa_class2": 0,
        "vorbis_in_wav_files": 0,
        "vorbis_in_wav_bytes": 0,
        "ogg_reencoded": 0,
        "mp3_reencoded": 0,
        "runtime_bytes": 0,
        "silence_bytes": 0,
        "web_audio_protected": 0,
        "kept": {},
        "has_sound_duration": False,
        "elapsed_s": 0.0,
        "rows": [],
    }

    if (root / BLOB_DIR).exists():
        summary["skipped"] = "already streamed"
        return summary
    if sound_dir is None or not sound_dir.is_dir():
        summary["skipped"] = "no sound directory"
        return summary

    sib_list = _discover_siblings(root, siblings)
    lua_info = _scan_lua_corpus([root] + sib_list)
    web_audio_protected = find_web_audio_protected_wavs(root, sib_list)
    summary["has_sound_duration"] = bool(lua_info["has_sound_duration"])
    can_vorbis_wav = allow_vorbis_in_wav and (ff is not None) and (not lua_info["has_sound_duration"])

    all_wavs = sorted(
        p for p in sound_dir.rglob("*")
        if p.is_file() and p.suffix.lower() == ".wav"
        and p.relative_to(root).as_posix().lower() != SILENCE_REL
    )
    all_oggs = sorted(p for p in sound_dir.rglob("*") if p.is_file() and p.suffix.lower() == ".ogg")
    all_mp3s = sorted(p for p in sound_dir.rglob("*") if p.is_file() and p.suffix.lower() == ".mp3")

    for p in all_wavs:
        summary["wav_before"] += p.stat().st_size
    for p in all_oggs:
        summary["ogg_before"] += p.stat().st_size
    for p in all_mp3s:
        summary["mp3_before"] += p.stat().st_size
    summary["before_bytes"] = summary["wav_before"] + summary["ogg_before"] + summary["mp3_before"]

    n_workers = jobs if jobs > 0 else max(1, min(8, (os.cpu_count() or 4)))

    # Phase A: Read all WAVs, detect exact PCM SHA-256 duplicates, and classify routing
    parsed_wavs: list[tuple[Path, str, Optional[WavInfo], Optional[str]]] = []
    for p in all_wavs:
        ref = p.relative_to(sound_dir).as_posix().lower()
        if ref in web_audio_protected:
            parsed_wavs.append((p, ref, None, "web_audio_protected"))
            summary["web_audio_protected"] += 1
            continue
        try:
            wi = read_wav_pcm16(p, ffmpeg_exe=ff)
            parsed_wavs.append((p, ref, wi, None))
        except Exception as e:
            parsed_wavs.append((p, ref, None, f"unreadable: {type(e).__name__}"))

    # Group WAVs by exact PCM SHA-256 for GMOA dedup (only dedup files that end up GMOA!)
    sha_primary: dict[str, str] = {}
    wav_tasks: list[dict] = []
    for p, ref, wi, err in parsed_wavs:
        if wi is None:
            summary["kept"][err or "unreadable"] = summary["kept"].get(err or "unreadable", 0) + 1
            summary["wav_after"] += p.stat().st_size
            summary["rows"].append({"ref": ref, "codec": "keep", "reason": err, "before": p.stat().st_size, "after": p.stat().st_size})
            continue
        is_safe_vorbis = (
            can_vorbis_wav
            and (not wi.has_loop)
            and (
                wi.channels == 1
                or _is_always_spatial_prefixed(ref, lua_info["prefixes_by_ref"])
            )
        )
        # 3-Tier Cold-Start Classification:
        #   Class 0 (preload_sync): server-referenced, non-weapon sound.Add, or small global stereo
        #     -> prioritized in <= 250 ms sync autorun preload, rest spills to fast c0_queue warmup
        #   Class 2 (preload_warmup): weapon/vehicle non-looped stereo & weapon sound.Add
        #     -> ZERO autorun connect block; immediate fast non-blocking c0_queue warmup + urgent on equip/spawn
        #   Class 1 (ondemand_bg): client-side loops (CreateSound / vehicle loops)
        #     -> Gotcha-B shielded, <= 40 KiB sync fast-path, CSoundPatch userdata upgrade, OnEntityCreated urgent
        in_sv = ref in lua_info["server_refs"] or (
            bool(lua_info["server_dyn_prefixes"]) and ref.startswith(lua_info["server_dyn_prefixes"])
        )
        in_sv_warmup = ref in lua_info["server_warmup_refs"]
        in_sa = ref in lua_info["sound_add_refs"]
        is_weapon_path = ref.startswith("weapons/")
        is_vehicle_path = ref.startswith(("vehicles/", "lvs/vehicles/", "glide/", "simulated_vehicles/", "gta3d/"))
        if wi.has_loop and (not in_sa) and (not in_sv) and (not in_sv_warmup):
            cls = CLASS_ONDEMAND_BG
        elif in_sv or (in_sa and not is_weapon_path) or (
            (not wi.has_loop) and (not is_weapon_path) and (not is_vehicle_path) and wi.orig_bytes <= 262144
        ):
            cls = CLASS_PRELOAD_SYNC
        else:
            cls = CLASS_PRELOAD_WARMUP
        wav_tasks.append({
            "path": p,
            "ref": ref,
            "wav": wi,
            "safe_vorbis": is_safe_vorbis,
            "cls": cls,
        })

    # Encode unique WAVs in parallel (C++ DLL releases GIL; ffmpeg runs in subprocesses)
    # Deduplicate GMOA encodes by pcm_sha256: only encode the first occurrence of each hash!
    gmoa_needed_hashes: dict[str, dict] = {}
    for t in wav_tasks:
        h = t["wav"].pcm_sha256
        # If vorbis_all_safe is True and file is safe_vorbis, we try Vorbis first; only encode GMOA on fallback
        if not (t["safe_vorbis"] and p_cfg["vorbis_all_safe"]):
            if h not in gmoa_needed_hashes:
                gmoa_needed_hashes[h] = t

    gmoa_cache: dict[str, tuple[bytes, bytes, dict]] = {}
    vorbis_cache: dict[str, Optional[tuple[bytes, dict]]] = {}

    def _encode_gmoa_hash(h: str, wi: WavInfo):
        try:
            lz_b, raw_b, st = encode_gmoa(wi, profile=profile)
            return h, (lz_b, raw_b, st)
        except Exception:
            return h, None

    def _encode_vorbis_task(ref: str, wi: WavInfo):
        try:
            res = encode_vorbis_in_wav(wi, ff, quality=p_cfg["vorbis_q"], nmr_gate=p_cfg["vorbis_nmr_gate"])
        except Exception:
            res = None
        return ref, res

    emit("PROGRESS", "audio_encode", 0, len(wav_tasks), "")
    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        futs_g = [pool.submit(_encode_gmoa_hash, h, t["wav"]) for h, t in gmoa_needed_hashes.items()]
        futs_v = [pool.submit(_encode_vorbis_task, t["ref"], t["wav"]) for t in wav_tasks if t["safe_vorbis"]]

        done_cnt = 0
        for fut in as_completed(futs_g):
            h, gval = fut.result()
            if gval is not None:
                gmoa_cache[h] = gval
            done_cnt += 1
            emit("PROGRESS", "audio_gmoa", done_cnt, len(futs_g), h[:8])
        for fut in as_completed(futs_v):
            ref, vres = fut.result()
            vorbis_cache[ref] = vres

    # Fallback: if any safe_vorbis file failed Vorbis or failed NMR gate, encode it with GMOA now
    fallback_hashes: dict[str, WavInfo] = {}
    for t in wav_tasks:
        if t["safe_vorbis"] and p_cfg["vorbis_all_safe"]:
            vres = vorbis_cache.get(t["ref"])
            h = t["wav"].pcm_sha256
            if vres is None and h not in gmoa_cache and h not in fallback_hashes:
                fallback_hashes[h] = t["wav"]
    if fallback_hashes:
        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            futs_fb = [pool.submit(_encode_gmoa_hash, h, wi) for h, wi in fallback_hashes.items()]
            for fut in as_completed(futs_fb):
                h, gval = fut.result()
                if gval is not None:
                    gmoa_cache[h] = gval

    # Phase B: Decide final winner per WAV (Vorbis-in-WAV vs GMOA vs Keep original)
    gmoa_groups: dict[str, dict] = {}  # pcm_sha256 -> group info
    vorbis_writes: list[tuple[Path, bytes, dict, dict]] = []

    for t in wav_tasks:
        p: Path = t["path"]
        ref: str = t["ref"]
        wi: WavInfo = t["wav"]
        h = wi.pcm_sha256
        vres = vorbis_cache.get(ref)
        gres = gmoa_cache.get(h)

        use_vorbis = False
        if vres is not None:
            v_bytes, v_met = vres
            if p_cfg["vorbis_all_safe"]:
                use_vorbis = True
            elif gres is None or len(v_bytes) <= len(gres[0]):
                use_vorbis = True

        if use_vorbis:
            v_bytes, v_met = vres
            vorbis_writes.append((p, v_bytes, v_met, t))
            continue

        if gres is None:
            summary["kept"]["encode_skipped"] = summary["kept"].get("encode_skipped", 0) + 1
            summary["wav_after"] += wi.orig_bytes
            summary["rows"].append({"ref": ref, "codec": "keep", "before": wi.orig_bytes, "after": wi.orig_bytes})
            continue

        lz_b, raw_b, st = gres
        if len(lz_b) >= wi.orig_bytes:
            summary["kept"]["no_gain"] = summary["kept"].get("no_gain", 0) + 1
            summary["wav_after"] += wi.orig_bytes
            summary["rows"].append({"ref": ref, "codec": "keep", "reason": "no_gain", "before": wi.orig_bytes, "after": wi.orig_bytes})
            continue

        grp = gmoa_groups.get(h)
        if grp is None:
            grp = {
                "sha": h,
                "lz_blob": lz_b,
                "raw_bytes": len(raw_b),
                "stats": st,
                "cls": t["cls"],
                "items": [],
            }
            gmoa_groups[h] = grp
        else:
            # Promote shared dedup blob to highest priority class (0 > 2 > 1)
            if _CLASS_PRIORITY.get(t["cls"], 2) < _CLASS_PRIORITY.get(grp["cls"], 2):
                grp["cls"] = t["cls"]
        grp["items"].append(t)

    # Phase C: NMR-gated re-encode for existing .ogg & .mp3
    ogg_mp3_writes: list[tuple[Path, bytes, dict]] = []
    if reencode_ogg_mp3 and ff is not None and (all_oggs or all_mp3s):
        def _do_comp(p: Path):
            try:
                return p, reencode_ogg_or_mp3_nmr_gated(p, ff, nmr_gate=p_cfg["ogg_mp3_nmr_gate"])
            except Exception:
                return p, None

        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            futs_c = [pool.submit(_do_comp, p) for p in (all_oggs + all_mp3s)]
            for fut in as_completed(futs_c):
                p, res = fut.result()
                if res is not None:
                    ogg_mp3_writes.append((p, res[0], res[1]))

    # Phase D: Commit all changes cleanly!
    # 1. Write Vorbis-in-WAV files in place
    for p, v_bytes, v_met, t in vorbis_writes:
        _write_atomic(p, v_bytes)
        summary["vorbis_in_wav_files"] += 1
        summary["vorbis_in_wav_bytes"] += len(v_bytes)
        summary["wav_after"] += len(v_bytes)
        summary["rows"].append({
            "ref": t["ref"],
            "codec": "vorbis_in_wav",
            "before": t["wav"].orig_bytes,
            "after": len(v_bytes),
            "coded_sr": v_met.get("coded_sr"),
            "nmr": v_met.get("nmr"),
            "snmr": v_met.get("snmr"),
            "sdr": v_met.get("sdr"),
        })

    # 2. Write NMR-gated OGG/MP3 replacements
    replaced_comp = {p: (b, m) for p, b, m in ogg_mp3_writes}
    for p in all_oggs:
        orig_sz = p.stat().st_size
        if p in replaced_comp:
            b, m = replaced_comp[p]
            _write_atomic(p, b)
            summary["ogg_after"] += len(b)
            summary["ogg_reencoded"] += 1
            summary["rows"].append({"ref": p.relative_to(sound_dir).as_posix().lower(), "codec": "ogg_reenc", "before": orig_sz, "after": len(b), **m})
        else:
            summary["ogg_after"] += orig_sz
    for p in all_mp3s:
        orig_sz = p.stat().st_size
        if p in replaced_comp:
            b, m = replaced_comp[p]
            _write_atomic(p, b)
            summary["mp3_after"] += len(b)
            summary["mp3_reencoded"] += 1
            summary["rows"].append({"ref": p.relative_to(sound_dir).as_posix().lower(), "codec": "mp3_reenc", "before": orig_sz, "after": len(b), **m})
        else:
            summary["mp3_after"] += orig_sz

    # 3. Commit GMOA blobs, remove original streamed WAVs (Zero-Stub Direct-Path!), write _silence.wav & autorun Lua
    ordered_groups = sorted(gmoa_groups.values(), key=lambda g: g["items"][0]["ref"])
    if ordered_groups:
        content_h = hashlib.sha1()
        for grp in ordered_groups:
            content_h.update(grp["items"][0]["ref"].encode("utf-8") + b"\0" + grp["sha"].encode("ascii"))
        slug = slug_base[:5] + content_h.hexdigest()[:7]
        summary["slug"] = slug

        blob_dir = root / BLOB_DIR / slug
        blob_dir.mkdir(parents=True, exist_ok=True)

        cl_sounds = []
        sv_refs: dict[str, float] = {}
        has_class1 = False

        for idx, grp in enumerate(ordered_groups, start=1):
            blob_path = blob_dir / f"{idx}{ext}"
            _write_atomic(blob_path, grp["lz_blob"])
            blob_sz = len(grp["lz_blob"])
            summary["gmoa_blobs"] += blob_sz
            summary["wav_after"] += blob_sz
            summary["gmoa_unique_blobs"] += 1
            if grp["cls"] == CLASS_PRELOAD_SYNC:
                summary["gmoa_class0"] += len(grp["items"])
            elif grp["cls"] == CLASS_PRELOAD_WARMUP:
                summary["gmoa_class2"] += len(grp["items"])
            else:
                summary["gmoa_class1"] += len(grp["items"])
                has_class1 = True

            refs = []
            for k, t in enumerate(grp["items"]):
                ref = t["ref"]
                refs.append(ref)
                sv_refs[ref] = round(t["wav"].duration, 4)
                # Remove original WAV so game.MountGMA supplies sound/<ref> directly (Gotcha A!)
                t["path"].unlink()
                summary["gmoa_files"] += 1
                if k > 0:
                    summary["gmoa_dedup_saved"] += blob_sz
                summary["rows"].append({
                    "ref": ref,
                    "codec": "gmoa_v2",
                    "blob_id": idx,
                    "cls": grp["cls"],
                    "dedup_alias": k > 0,
                    "before": t["wav"].orig_bytes,
                    "after": blob_sz if k == 0 else 0,
                    "raw_bytes": grp["raw_bytes"],
                    **{m: grp["stats"][m] for m in ("coded_sr", "ch_mode", "nmr", "nmr_p95", "snmr", "sdr", "lsd", "pct_pns")},
                })
            cl_sounds.append([idx, grp["raw_bytes"], grp["cls"], *refs])

        # Always write the 100-byte _silence.wav whenever any GMOA blob exists (shields both Class 1 & Class 0/2 async hits)
        sil_path = root / SILENCE_REL
        sil_bytes = make_silence_wav()
        _write_atomic(sil_path, sil_bytes)
        summary["silence_bytes"] = len(sil_bytes)

        client_manifest = {
            "slug": slug,
            "dir": f"{BLOB_DIR}/{slug}",
            "ext": ext,
            "sounds": cl_sounds,
        }
        server_manifest = {
            "slug": slug,
            "refs": sv_refs,
        }
        lua_file = runtime_path(root, slug)
        lua_file.parent.mkdir(parents=True, exist_ok=True)
        lua_text = compose_runtime(client_manifest, server_manifest)
        # Enforce GMod AddCSLuaFile 64 KiB LZMA ceiling: externalize manifests to LZMA-packed
        # data_static/gmoa/<slug>/manifest* whenever inline Lua LZMA size exceeds safe threshold.
        lua_lzma_sz = len(lzma_gmod_compress(lua_text.encode("utf-8")))
        if lua_lzma_sz > inline_lua_lzma_limit:
            cl_man_rel = f"{BLOB_DIR}/{slug}/manifest{ext}"
            sv_man_rel = f"{BLOB_DIR}/{slug}/manifest_sv{ext}"
            cl_man_lz = lzma_gmod_compress(json.dumps(client_manifest, separators=(",", ":"), sort_keys=True).encode("utf-8"))
            sv_man_lz = lzma_gmod_compress(json.dumps(server_manifest, separators=(",", ":"), sort_keys=True).encode("utf-8"))
            _write_atomic(root / cl_man_rel, cl_man_lz)
            _write_atomic(root / sv_man_rel, sv_man_lz)
            summary["gmoa_blobs"] += len(cl_man_lz) + len(sv_man_lz)
            summary["wav_after"] += len(cl_man_lz) + len(sv_man_lz)
            summary["external_manifest"] = True
            lua_text = compose_runtime(
                client_manifest,
                server_manifest,
                cl_manifest_path=cl_man_rel,
                sv_manifest_path=sv_man_rel,
            )
        lua_file.write_text(lua_text, encoding="utf-8", newline="\n")
        summary["runtime_bytes"] = lua_file.stat().st_size

    summary["after_bytes"] = (
        summary["wav_after"]
        + summary["ogg_after"]
        + summary["mp3_after"]
        + summary["runtime_bytes"]
        + summary["silence_bytes"]
    )
    summary["elapsed_s"] = round(time.perf_counter() - t_start, 2)
    return summary
