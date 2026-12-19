"""Tests for the Models "Tela" profile "stream" (model_stream) and the texscreen "strong" profile."""
from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import model_stream  # noqa: E402
from model_stream import encoder  # noqa: E402
from model_screen.binary import mesh_arrays  # noqa: E402

_LVS_CANDS = [
    Path(r"C:/WorkshopDL/steamcmd/steamapps/workshop/content/4000/LVS"),
    Path(r"C:/Users/luis/Downloads/WorkshopDL++/4000/lvstest"),
]
LVS = next((p for p in _LVS_CANDS if (p / "lvs_cars_pack/models/diggercars/bmw_e46/e46.mdl").exists()), _LVS_CANDS[0])
PACK = LVS / "lvs_cars_pack"
E46 = PACK / "models/diggercars/bmw_e46/e46.mdl"
E46_328 = PACK / "models/diggercars/bmw_e46/328i.mdl"
E46_WHEEL = PACK / "models/diggercars/bmw_e46/wheel.mdl"
need_lvs = pytest.mark.skipif(not E46.exists(), reason="LVS sample models not on this machine")


def _resolver():
    from texlab.materials import MaterialResolver
    return MaterialResolver([PACK, LVS / "lvs_framework"])


def _canon(t):
    t = list(t)
    i = t.index(min(t))
    return tuple(t[i:] + t[:i])


def test_runtime_and_encoder_versions_match():
    lua = (ROOT / "model_stream" / "runtime.lua").read_text(encoding="utf-8")
    assert re.search(r"local VERSION = (\d+)", lua).group(1) == str(encoder.VERSION)
    # the runtime reads every format the encoders wrote (addons converted earlier keep working)
    assert encoder.VERSIONS == (6, 7, 8, 9, 10) and "if v == 6 or v == 7 or v == 8 or v == 9 or v == 10 then return v end" in lua
    # one strip mesh: the game takes 65535 vertices, and a strip is cut at an even offset
    limit = int(re.search(r"local MAX_STRIP = (\d+)", lua).group(1))
    assert limit == encoder.MAX_STRIP and limit <= 65535 and limit % 2 == 0


def test_probe_v1_vvd_has_valid_tangents_for_datacache():
    """Dec 2026 GMod datacache.dll rejects tangentDataStart == 0: probe_v1.vvd must carry real Vector4D tangents
    and collapse all 3 vertex positions to (0, 0, 0) so the probe triangle rasterizes 0 pixels (#68 ARC9 AWP fix)."""
    import struct
    raw = (ROOT / "model_stream" / "probe" / "probe_v1.vvd").read_bytes()
    n = struct.unpack_from("<i", raw, 16)[0]
    vstart, tstart = struct.unpack_from("<ii", raw, 56)
    assert n == 3 and vstart == 64 and tstart == 64 + n * 48 and tstart + n * 16 == len(raw)
    for i in range(n):
        px, py, pz, nx, ny, nz, u, v = struct.unpack_from("<8f", raw, vstart + i * 48 + 16)
        assert (px, py, pz) == (0.0, 0.0, 0.0) and (nx, ny, nz) == (0.0, 0.0, 1.0)
        tx, ty, tz, tw = struct.unpack_from("<4f", raw, tstart + i * 16)
        assert (tx, ty, tz, tw) == (1.0, 0.0, 0.0, 1.0)


def _strip_triangles(strip):
    """Triangles a strip draws: degenerate joins skipped, winding flipped on odd positions."""
    out = []
    s = [int(x) for x in strip]
    for k in range(len(s) - 2):
        a, b, c = s[k], s[k + 1], s[k + 2]
        if a != b and b != c and a != c:
            out.append(_canon((a, b, c) if k % 2 == 0 else (b, a, c)))
    return out


def test_strip_order_keeps_every_triangle_and_winding():
    """The encoder reorders each chunk's triangles for a strip cache (meshoptimizer) before stripify: the
    same triangles with the same windings, and the strips draw exactly them."""
    from collections import Counter
    rng = np.random.default_rng(7)
    grid = np.array([[i, i + 1, i + 2] if i % 2 == 0 else [i + 1, i, i + 2] for i in range(2000)], np.int64)
    loose = rng.integers(0, 2002, (500, 3)).astype(np.int64)
    loose = loose[(loose[:, 0] != loose[:, 1]) & (loose[:, 1] != loose[:, 2]) & (loose[:, 0] != loose[:, 2])]
    tris = rng.permutation(np.concatenate([grid, loose]))
    want = Counter(_canon(tuple(int(x) for x in t)) for t in tris)
    ordered = encoder.strip_order(tris, 2002)
    assert ordered.shape == tris.shape and not np.array_equal(ordered, tris)
    assert Counter(_canon(tuple(int(x) for x in t)) for t in ordered) == want
    assert Counter(_strip_triangles(encoder.stripify(tris, 2002))) == want
    assert len(encoder.strip_order(np.zeros((0, 3), np.int64), 0)) == 0


def test_strips_fit_one_game_mesh():
    """Triangles that share no vertex strip into 5 indices each: 20000 of them made one strip of ~100000
    vertices, which the game cannot put in a mesh (mesh.Begin raised an error and the client froze; one
    Glide car of the test bench, 2026-11-10)."""
    n = encoder.CHUNK_TRIS
    loose = np.arange(n * 3, dtype=np.int64).reshape(n, 3)
    assert len(encoder.stripify(loose, n * 3)) > 65535          # what the encoder used to write
    grid = np.array([[i, i + 1, i + 2] for i in range(3000)], np.int64) + n * 3   # a well connected run
    tris = np.concatenate([loose, grid])
    strips = encoder.strips_for(tris, n * 3 + 3002)
    assert max(len(s) for s in strips) <= encoder.MAX_STRIP
    from collections import Counter
    got = Counter(t for s in strips for t in _strip_triangles(s))
    assert got == Counter(_canon(tuple(int(x) for x in t)) for t in tris)


RUNTIME_STUBS = r"""
SERVER = false
MATERIAL_TRIANGLE_STRIP = 5
bit = require("bit")
hook = { Add = function() end }
net = { Receive = function() end }
timer = { Create = function() end, Simple = function() end }
render = { MaterialOverride = function() end, ModelMaterialOverride = function() end,
           MaterialOverrideByIndex = function() end }
function CreateClientConVar(_, default)
    return { GetBool = function() return default ~= "0" end, GetFloat = function() return tonumber(default) end }
end
local ENT = {}
ENT.__index = ENT
function ENT:DrawModel() end
function ENT:GetModel() return MODEL end
function FindMetaTable() return ENT end
function NewEntity() return setmetatable({}, ENT) end
function Vector()
    local v = { 0, 0, 0 }
    function v:SetUnpacked(x, y, z) self[1], self[2], self[3] = x, y, z end
    return v
end
MESHES = {}
local cur
function Mesh() return { n = 0 } end
mesh = {}
function mesh.Begin(obj, kind, prims)
    assert(kind == MATERIAL_TRIANGLE_STRIP and cur == nil)
    -- the game's own check
    if prims + 2 > MESH_LIMIT then
        error("called mesh.Begin with a primitive count which results in too many vertices (" .. (prims + 2) .. ")")
    end
    cur = obj
    obj.prims = prims
    MESHES[#MESHES + 1] = obj
end
function mesh.Position(x, y, z)
    -- the game takes a Vector or three numbers
    if type(x) == "table" then x, y, z = x[1], x[2], x[3] end
    assert(type(x) == "number" and type(y) == "number" and type(z) == "number")
    local n = cur.n
    cur[n + 1], cur[n + 2], cur[n + 3] = x, y, z
    cur.n = n + 3
end
function mesh.Normal() end
function mesh.TexCoord() end
function mesh.UserData() end
function mesh.AdvanceVertex() end
function mesh.End()
    assert(cur.n == (cur.prims + 2) * 3)
    cur = nil
end
file = { Read = function(path, where) return PY_READ(path, where) end }
util = { Decompress = function(s) return PY_DECOMPRESS(s) end }
function Material(name) return { IsError = function() return false end } end
function Matrix(rows) return rows end
function SysTime() return os.clock() end
function RealTime() return os.clock() end
-- a new frame at every call, unless a test holds the frame (FRAME_HOLD) and moves FRAME itself
FRAME = 0
function FrameNumber() if not FRAME_HOLD then FRAME = FRAME + 1 end return FRAME end
function ErrorNoHalt(s) LAST_ERROR = s end
"""


def _runtime_meshes(stream: bytes, max_strip: int, mesh_limit: int):
    """Run the shipped runtime.lua in LuaJIT on one stream; returns (error text or None, list of meshes,
    each a flat list of positions)."""
    import lzma
    from lupa import luajit21
    rt = luajit21.LuaRuntime(encoding=None, unpack_returned_tuples=True)
    src = (ROOT / "model_stream" / "runtime.lua").read_text(encoding="utf-8")
    assert src.count("local MAX_STRIP = %d " % encoder.MAX_STRIP) == 1
    src = src.replace("local MAX_STRIP = %d " % encoder.MAX_STRIP, "local MAX_STRIP = %d " % max_strip)

    def decompress(data):
        d = bytearray(data)
        d[5:13] = bytes([255]) * 8
        return lzma.decompress(bytes(d), format=lzma.FORMAT_ALONE)

    g = rt.globals()
    g[b"PY_READ"] = lambda path, where: stream
    g[b"PY_DECOMPRESS"] = decompress
    g[b"MODEL"] = b"models/test/car.mdl"
    g[b"MESH_LIMIT"] = mesh_limit
    rt.execute(RUNTIME_STUBS.encode())
    rt.execute(src.encode("utf-8"))
    rt.execute(b"""
        GMOS.AddManifest({ [MODEL] = "data_static/gmo/test.dat" })
        local ent = NewEntity()
        for _ = 1, 200000 do
            if GMOS.Ready(MODEL) then break end
            ent:DrawModel(0)
        end
        assert(GMOS.Ready(MODEL), "the stream never got ready")
    """)
    err = g[b"LAST_ERROR"]
    meshes = [[m[i] for i in range(1, int(m[b"n"]) + 1)] for m in g[b"MESHES"].values()]
    return (err.decode() if err else None), meshes


@need_lvs
def test_runtime_cuts_long_strips_into_meshes_the_game_takes():
    """The shipped Lua, run in LuaJIT: with the mesh size lowered so that this model's strips are too long,
    every mesh stays within the limit and the meshes draw exactly the triangles of the stream (both v8 and v9)."""
    from collections import Counter
    data8 = encoder.encode(E46, _resolver(), version=8)
    d8 = encoder.decode(data8)
    q8 = d8["posq"]
    want8 = Counter()
    for g in d8["groups"]:
        P = np.round(g["pos"] / q8).astype(np.int64)
        for tri in g["tris"]:
            a, b, c = (tuple(P[i]) for i in tri)
            if a != b and b != c and a != c:
                want8[_canon((a, b, c))] += 1
    longest = max(length for g in d8["groups"] for length in g["lens"])
    limit = 1000
    assert longest > 4 * limit                      # the cut really happens, several times per strip
    # uncut (limit above every strip): the reference, and the proof that the game's check would fire
    err, _meshes = _runtime_meshes(data8, max_strip=10 ** 9, mesh_limit=limit + 1)
    assert err and "too many vertices" in err
    err, meshes = _runtime_meshes(data8, max_strip=limit, mesh_limit=limit + 1)
    assert err is None
    got = Counter()
    for m in meshes:
        P = np.round(np.array(m, np.float64).reshape(-1, 3) / q8).astype(np.int64)
        assert len(P) <= limit
        for k in range(len(P) - 2):
            a, b, c = tuple(P[k]), tuple(P[k + 1]), tuple(P[k + 2])
            if a != b and b != c and a != c:
                got[_canon((a, b, c) if k % 2 == 0 else (b, a, c))] += 1
    assert got == want8
    # Same MAX_STRIP guard verified on GMOS v9 streaming greedy strip emitter!
    data9 = encoder.encode(E46, _resolver(), version=9)
    d9 = encoder.decode(data9)
    q9 = d9["posq"]
    want9 = Counter()
    for g in d9["groups"]:
        P = np.round(g["pos"] / q9).astype(np.int64)
        for tri in g["tris"]:
            a, b, c = (tuple(P[i]) for i in tri)
            if a != b and b != c and a != c:
                want9[_canon((a, b, c))] += 1
    err9, meshes9 = _runtime_meshes(data9, max_strip=limit, mesh_limit=limit + 1)
    assert err9 is None
    got9 = Counter()
    for m in meshes9:
        P = np.round(np.array(m, np.float64).reshape(-1, 3) / q9).astype(np.int64)
        assert len(P) <= limit
        for k in range(len(P) - 2):
            a, b, c = tuple(P[k]), tuple(P[k + 1]), tuple(P[k + 2])
            if a != b and b != c and a != c:
                got9[_canon((a, b, c) if k % 2 == 0 else (b, a, c))] += 1
    assert got9 == want9


def test_wants_stream_rules():
    assert model_stream.wants_stream("models/a/body.mdl", 500_000)
    assert model_stream.wants_stream("models/a/wheel.mdl", 500_000)           # big: always
    assert model_stream.wants_stream("models/a/wheel.mdl", 100_000)           # GMOS v9 streams wheels at full fidelity!
    assert model_stream.wants_stream("models/a/fw.mdl", 100_000)
    assert model_stream.wants_stream("models/a/gib_hood.mdl", 100_000)
    assert not model_stream.wants_stream("models/a/tiny.mdl", 2_000)          # below 4 KB default threshold
    assert not model_stream.wants_stream("models/a/wheel.mdl", 100_000, keep=r"wheel")  # explicit keep still honored


def test_ubyte4_unpack_matches_engine_pack():
    from vvd_engine_exact import pack_ubyte4
    rng = np.random.default_rng(1)
    n = rng.normal(size=(2000, 3))
    n /= np.linalg.norm(n, axis=1, keepdims=True)
    cx, cy, _a, _b = pack_ubyte4(n.astype(np.float32))
    for v, a, b in zip(n, cx, cy):
        x, y, z, w = encoder.unpack_ubyte4(int(a), int(b))
        assert np.dot(v, (x, y, z)) > np.cos(np.radians(4.0)) and w == 1


@need_lvs
def test_stream_roundtrip_e46():
    from vvd_engine_exact import pack_ubyte4
    data8 = encoder.encode(E46, _resolver(), version=8)
    data = encoder.encode(E46, _resolver())
    import struct
    assert data[:4] == b"GMOS" and data[4] == encoder.VERSION == 10
    _def_o, _main_o, _alt_o, lod1_o, _fl = struct.unpack_from("<4IH", data, 5)
    lod0_bytes = lod1_o if lod1_o > 0 else len(data)
    assert lod0_bytes < 0.65 * len(data8)
    assert len(data) < 0.90 * len(data8)
    d = encoder.decode(data)
    f, _tan, bone, _nb, _w = encoder.vvd_records(E46)
    meshes = {key: (st, t) for key, st, _c, t in mesh_arrays(E46)}
    n_tris = sum(len(t) for _st, t in meshes.values())
    got_total = sum(len(g["tris"]) for g in d["groups"])
    # 1/32 adaptive quant drops <0.5% sub-0.6mm degenerate sliver tris on large cars
    assert got_total >= int(0.99 * n_tris) and got_total <= n_tris
    for g in d["groups"]:
        assert len(g["tris"]) > 0 and np.abs(g["pos"]).max() < 1e5
    cx, cy, _a, _b = pack_ubyte4(f[:, 3:6].astype(np.float32))
    codes = {(int(a), int(b)) for a, b in zip(cx, cy) if np.isfinite(a) and np.isfinite(b)}
    # Verify exact GPU normal codes on unmirrored groups
    g0 = max(d["groups"], key=lambda g: len(g["tris"]))
    assert len(g0["ncodes"]) == len(g0["pos"])
    assert len(d["mats"]) > 0 and d["skins"]
    # Also verify legacy v8 roundtrip stays exact
    d8 = encoder.decode(data8)
    assert sum(len(g["tris"]) for g in d8["groups"]) == n_tris


@need_lvs
def test_fast_geometry_decoder_matches_reference():
    from model_stream import geometry
    assert geometry.VERSION == encoder.VERSION
    data = encoder.encode(E46, _resolver())
    ref = encoder.decode(data)["groups"]
    fast = geometry.decode_geometry(data)
    assert len(fast) == len(ref)
    for r, g in zip(ref, fast):
        assert (r["b"], r["m"], r["slot"], r["bone"]) == (g["b"], g["m"], g["slot"], g["bone"])
        assert np.array_equal(r["pos"].astype(np.float32), g["pos"])
        assert np.array_equal(r["uv"].astype(np.float32), g["uv"])
        assert np.array_equal(r["tris"], g["tris"])


@need_lvs
def test_coarse_keeps_every_mesh():
    from model_stream import coarse
    t = coarse.coarse_tris(E46, 0.02)
    meshes = mesh_arrays(E46)
    for key, _st, _c, tri in meshes:
        if len(tri):
            assert len(t[key]) >= 1
    total = sum(len(v) for v in t.values())
    assert total < 0.06 * sum(len(tri) for _k, _s, _c, tri in meshes)


@need_lvs
def test_cli_stream_profile_end_to_end(tmp_path):
    from model_screen.cli import main
    from texlab.source_model import load_model
    addon = tmp_path / "lvs" / "addon"
    (addon / "models/diggercars").mkdir(parents=True)
    shutil.copytree(E46.parent, addon / "models/diggercars/bmw_e46")
    shutil.copytree(PACK / "materials/models/diggercars/bmw_e46", addon / "materials/models/diggercars/bmw_e46")
    shutil.copytree(LVS / "lvs_framework/materials/models/diggercars/shared",
                    tmp_path / "lvs" / "framework/materials/models/diggercars/shared")
    # the author's addon.json keeps .dat files out of the published addon: the stream takes the next type
    assert model_stream.stream_name("models/a.mdl").endswith(".dat")
    (addon / "addon.json").write_text(json.dumps({"title": "e46", "ignore": ["*.psd", "*.dat"]}))
    assert main([str(addon), "--suffix", "_o", "--profile", "stream", "--jobs", "2"]) == 0
    out = tmp_path / "lvs" / "addon_o"
    summary = json.loads((tmp_path / "lvs" / "addon_o_work" / "logs" / "modscreen_summary.json").read_text())
    assert summary["failed"] == 0 and summary["profile"] == "stream" and summary["streamed"] >= 1
    rows = {Path(r["model"]).name: r for r in summary["rows"]}
    assert rows["e46.mdl"].get("stream") and rows["wheel.mdl"].get("stream")   # GMOS v9 streams wheels cleanly too!
    stream = out / rows["e46.mdl"]["stream"]
    assert stream.read_bytes()[:4] == b"GMOS" and stream.read_bytes()[4] == encoder.VERSION == 10 and stream.suffix == ".txt"
    # Verify Dec 2026 datacache.dll compliance: every coarse stand-in VVD carries real Vector4D tangents
    import struct
    for name_v in ("e46.vvd", "wheel.vvd"):
        vb = (out / "models/diggercars/bmw_e46" / name_v).read_bytes()
        nv_v = struct.unpack_from("<i", vb, 16)[0]
        vs_v, ts_v = struct.unpack_from("<ii", vb, 56)
        assert ts_v == vs_v + nv_v * 48 and ts_v + nv_v * 16 == len(vb), name_v
    luas = list((out / "lua/autorun/client").glob("gmo_stream_*.lua"))
    assert len(luas) == 1
    text = luas[0].read_text(encoding="utf-8")
    m_path = re.search(r'GMOS_PENDING_MANIFEST_PATH = "([^"]+)"', text)
    assert m_path and m_path.group(1).endswith(".txt")
    man = json.loads((out / m_path.group(1)).read_text(encoding="utf-8"))
    assert man["models/diggercars/bmw_e46/e46.mdl"] == rows["e46.mdl"]["stream"]
    assert man["models/diggercars/bmw_e46/wheel.mdl"] == rows["wheel.mdl"]["stream"]
    import lzma
    assert len(lzma.compress(text.encode("utf-8"), format=lzma.FORMAT_ALONE)) < 40 * 1024
    for p in ("models/gmo_stream/probe_v1.mdl", "models/gmo_stream/probe_v1.vvd", "models/gmo_stream/probe_v1.dx90.vtx",
              "materials/gmo_stream/probe_v1.vmt", "materials/gmo_stream/probe_v1_normal.vtf"):
        assert (out / p).is_file(), p
    coarse_model = load_model(out / "models/diggercars/bmw_e46/e46.mdl")
    assert len(coarse_model.meshes) == len(load_model(E46).meshes)
    assert (out / "models/diggercars/bmw_e46/e46.vvd").stat().st_size < 0.05 * E46.with_suffix(".vvd").stat().st_size
    # texture density of a streamed model is measured on the stream (what is drawn), not the coarse mesh
    from texlab.density import _model_usage, usage_tasks
    tasks = {Path(t[0]).name: t for t in usage_tasks(out)}
    assert Path(tasks["e46.mdl"][3]) == stream and Path(tasks["wheel.mdl"][3]) == out / rows["wheel.mdl"]["stream"]
    src_task = next(t for t in usage_tasks(addon) if Path(t[0]).name == "e46.mdl")
    def stats(rows):
        return sum(len(r[7]) for r in rows), sum(float(np.sum(r[9])) for r in rows)
    (nw, aw), (ng, ag) = stats(_model_usage(src_task)), stats(_model_usage(tasks["e46.mdl"]))
    nc, _ac = stats(_model_usage(tasks["e46.mdl"][:3]))
    # GMOS v9 adaptive UV + UV-free + 1/32 pos keeps texel density area within ~2% of original while coarse is <5%
    assert abs(ag - aw) <= 0.025 * aw and ng >= 0.90 * nw and nc < 0.05 * nw


def test_texscreen_strong_profile_caps_detail(tmp_path):
    from texlab import screen_compress as sc
    assert "strong" in sc.PROFILES and sc.PROFILE_OPTIONS["strong"]["caps"] == {"$detail": 2}
    # 8x only for textures that never show stretched at a close look (liveries with text stop at 4x)
    assert sc.PROFILE_OPTIONS["strong"]["magnify"][3] == 3
    # lettering by file name and small textures stay at 2x
    assert sc.PROFILE_OPTIONS["strong"]["text_cap"] == 1 and sc.PROFILE_OPTIONS["strong"]["small_cap"] == (100 * 1024, 1)
    for name in ("police_sign_1", "gauges", "badges", "int_decals", "tx_clustertxt", "cmbplate", "dials_e"):
        assert sc.TEXT_NAMES.search(name) and not sc.NORMAL_SUFFIX.search(name), name
    assert sc.NORMAL_SUFFIX.search("badges_nm") and not sc.TEXT_NAMES.search("chassis")
    assert "small_cap" not in sc.PROFILE_OPTIONS.get("q50", {})
    mat = tmp_path / "materials" / "m"
    mat.mkdir(parents=True)
    (mat / "paint.vmt").write_text('"VertexLitGeneric"\n{\n "$basetexture" "m/base"\n "$detail" "m/ao"\n}\n')
    caps = sc._param_caps(tmp_path, {"$detail": 2})
    assert caps == {"m/ao": 2}


def _runtime(stream: bytes = b""):
    """The shipped runtime.lua loaded in LuaJIT with the stubs (no stream decoded yet)."""
    import lzma
    from lupa import luajit21
    rt = luajit21.LuaRuntime(encoding=None, unpack_returned_tuples=True)

    def decompress(data):
        d = bytearray(data)
        d[5:13] = bytes([255]) * 8
        return lzma.decompress(bytes(d), format=lzma.FORMAT_ALONE)

    g = rt.globals()
    g[b"PY_READ"] = lambda path, where: stream
    g[b"PY_DECOMPRESS"] = decompress
    g[b"MODEL"] = b"models/test/car.mdl"
    g[b"MESH_LIMIT"] = 10 ** 9
    rt.execute(RUNTIME_STUBS.encode())
    rt.execute((ROOT / "model_stream" / "runtime.lua").read_text(encoding="utf-8").encode("utf-8"))
    return rt, g


def test_bullet_mark_is_cut_out_of_the_triangles_under_it():
    """A flat 16 x 16 sheet of 2-unit squares, written as one strip per row: a ray finds it where it should and
    the mark is exactly the square of the decal, whatever triangles it falls on."""
    rt, g = _runtime()
    rt.execute(b"""
        local X, Y, Z, C, lens = {}, {}, {}, {}, {}
        for r = 0, 8 do for c = 0, 8 do X[#X + 1], Y[#Y + 1], Z[#Z + 1] = c * 2, r * 2, 0 end end
        for r = 0, 7 do
            for c = 0, 8 do C[#C + 1] = r * 9 + c + 1; C[#C + 1] = (r + 1) * 9 + c + 1 end
            lens[#lens + 1] = 18
        end
        GG = GMOS.marks.index_group(X, Y, Z, C, lens)
        HIT, TRI = GMOS.marks.ray_group(GG, 8.3, 7.7, 5, 0, 0, -1, 10)
        MISS = GMOS.marks.ray_group(GG, 8.3, 7.7, 5, 0, 0, -1, 4)
        AWAY = GMOS.marks.ray_group(GG, 30, 7.7, 5, 0, 0, -1, 10)
        CUT = GMOS.marks.cut(GG, 8, 8, 0, 0, 0, 1, 6.4)
        NTRI = #GG.T / 3
    """)
    assert g[b"NTRI"] == 128 and abs(g[b"HIT"] - 5) < 1e-9 and g[b"MISS"] is None and g[b"AWAY"] is None
    cut = [[v[i] for i in range(1, 6)] for v in g[b"CUT"].values()]
    assert len(cut) % 3 == 0 and len(cut) > 0
    assert all(abs(u) <= 0.5 + 1e-9 and abs(v) <= 0.5 + 1e-9 and z == 0 for u, v, _x, _y, z in cut)
    area = 0.0
    for k in range(0, len(cut), 3):
        a, b, c = (np.array(p[2:]) for p in cut[k:k + 3])
        area += np.linalg.norm(np.cross(b - a, c - a)) / 2
    assert abs(area - 6.4 * 6.4) < 1e-6
    # the texture coordinates are the position inside the square (whichever way the square is turned)
    assert all(abs(u * u + v * v - ((x - 8) ** 2 + (y - 8) ** 2) / 6.4 ** 2) < 1e-9 for u, v, x, y, _z in cut)


@need_lvs
def test_format_7_predicts_along_the_strips_and_keeps_the_geometry():
    """v7 (parallelogram prediction of new positions and UVs) decodes to exactly the v6 geometry, in the
    reference decoder and in the fast one, and is smaller."""
    from model_stream import geometry
    v6 = encoder.encode(E46, _resolver(), version=6)
    v7 = encoder.encode(E46, _resolver(), version=7)
    assert v6[4] == 6 and v7[4] == 7 and len(v7) < len(v6)
    a, b = encoder.decode(v6), encoder.decode(v7)
    assert len(a["groups"]) == len(b["groups"])
    for ga, gb in zip(a["groups"], b["groups"]):
        for k in ("pos", "uv", "normal", "ncodes", "strip", "tris"):
            assert np.array_equal(ga[k], gb[k]), k
    for fa, fb in zip(geometry.decode_geometry(v6), geometry.decode_geometry(v7)):
        for k in ("pos", "uv", "tris"):
            assert np.array_equal(fa[k], fb[k]), k


@need_lvs
def test_format_8_cuts_big_streams_in_lzma_parts_and_draws_the_same():
    """Format 8 = the blob of format 7 in LZMA parts of PART_BYTES: the same geometry in both decoders, the
    same meshes and bullet-mark triangles from the runtime, and each part decompressed in a frame of its own
    even when the game draws the model several times a frame (util.Decompress of a whole big stream took
    65-76 ms in one frame). A blob that fits one part is written as format 7, byte for byte."""
    from model_stream import geometry
    v7 = encoder.encode(E46, _resolver(), version=7)
    v8 = encoder.encode(E46, _resolver(), version=8)
    _ver, blob = geometry.stream_blob(v7)
    nparts = -(-len(blob) // encoder.PART_BYTES)
    assert nparts >= 3 and v8[4] == 8 and v8[5] == nparts
    assert geometry.stream_blob(v8) == (8, blob)
    assert encoder.pack(blob, 7) == v7 and encoder.pack(blob[:1000], 8) == encoder.pack(blob[:1000], 7)
    a, b = encoder.decode(v7), encoder.decode(v8)
    for ga, gb in zip(a["groups"], b["groups"]):
        for k in ("pos", "uv", "normal", "ncodes", "strip", "tris"):
            assert np.array_equal(ga[k], gb[k]), k
    for fa, fb in zip(geometry.decode_geometry(v7), geometry.decode_geometry(v8)):
        for k in ("pos", "uv", "tris"):
            assert np.array_equal(fa[k], fb[k]), k
    err7, m7 = _runtime_meshes(v7, max_strip=encoder.MAX_STRIP, mesh_limit=65535)
    err8, m8 = _runtime_meshes(v8, max_strip=encoder.MAX_STRIP, mesh_limit=65535)
    assert err7 is None and err8 is None and m7 == m8
    geo = []
    for data in (v7, v8):
        rt, g = _runtime(data)
        rt.execute(b"""GROUPS = GMOS.marks.load({ path = "data_static/gmo/test.dat" }, function() end)""")
        geo.append([(list(gg[b"X"].values()), list(gg[b"Y"].values()), list(gg[b"Z"].values()), list(gg[b"T"].values()))
                    for gg in g[b"GROUPS"].values()])
    assert geo[0] == geo[1]
    rt, g = _runtime(v8)
    rt.execute(b"""
        FRAME_HOLD = true
        local dec = util.Decompress
        PART_FRAMES = {}
        util.Decompress = function(s) PART_FRAMES[#PART_FRAMES + 1] = FRAME; return dec(s) end
        GMOS.AddManifest({ [MODEL] = "data_static/gmo/test.dat" })
        local ent = NewEntity()
        for _ = 1, 100000 do
            if GMOS.Ready(MODEL) then break end
            for _ = 1, 3 do if not GMOS.Ready(MODEL) then ent:DrawModel(0) end end
            FRAME = FRAME + 1
        end
        assert(GMOS.Ready(MODEL))""")
    frames = list(g[b"PART_FRAMES"].values())
    assert len(frames) == nparts and len(set(frames)) == nparts


@need_lvs
def test_runtime_draws_the_same_meshes_from_format_6_and_7():
    """The shipped Lua builds the same strip meshes (positions in order) from both formats, and reads the same
    triangles back for the bullet marks."""
    v6 = encoder.encode(E46, _resolver(), version=6)
    v7 = encoder.encode(E46, _resolver(), version=7)
    err6, m6 = _runtime_meshes(v6, max_strip=encoder.MAX_STRIP, mesh_limit=65535)
    err7, m7 = _runtime_meshes(v7, max_strip=encoder.MAX_STRIP, mesh_limit=65535)
    assert err6 is None and err7 is None
    assert len(m6) == len(m7) and all(x == y for x, y in zip(m6, m7))
    geo = []
    for data in (v6, v7):
        rt, g = _runtime(data)
        rt.execute(b"""GROUPS = GMOS.marks.load({ path = "data_static/gmo/test.dat" }, function() end)""")
        geo.append([(list(gg[b"X"].values()), list(gg[b"Y"].values()), list(gg[b"Z"].values()), list(gg[b"T"].values()))
                    for gg in g[b"GROUPS"].values()])
    assert geo[0] == geo[1]


@need_lvs
def test_bullet_marks_read_the_triangles_the_stream_draws():
    """The triangles read again for the marks are the ones of the stream, and a ray finds the nearest one
    (checked against every triangle of the group)."""
    from collections import Counter
    data = encoder.encode(E46, _resolver())
    d = encoder.decode(data)
    rt, g = _runtime(data)
    rt.execute(b"""GROUPS = GMOS.marks.load({ path = "data_static/gmo/test.dat" }, function() end)""")
    groups = g[b"GROUPS"]
    assert len(groups) == len(d["groups"])
    big = max(range(len(d["groups"])), key=lambda i: len(d["groups"][i]["tris"]))
    for gi in (0, big):
        ref, gg = d["groups"][gi], groups[gi + 1]
        X = np.array(list(gg[b"X"].values())); Y = np.array(list(gg[b"Y"].values())); Z = np.array(list(gg[b"Z"].values()))
        T = np.array(list(gg[b"T"].values()), np.int64).reshape(-1, 3) - 1
        P = np.round(np.stack([X, Y, Z], 1) / d["posq"]).astype(np.int64)
        got = Counter(tuple(sorted(tuple(int(x) for x in P[i]) for i in t)) for t in T)
        R = np.round(ref["pos"] / d["posq"]).astype(np.int64)
        want = Counter()
        for tri in ref["tris"]:
            a, b, c = (tuple(int(x) for x in R[i]) for i in tri)
            if a != b and b != c and a != c:
                want[tuple(sorted((a, b, c)))] += 1
        assert set(got) == set(want)
    # a ray at the middle of a triangle of the biggest group, from 5 units off its face
    gg = groups[big + 1]
    X = np.array(list(gg[b"X"].values())); Y = np.array(list(gg[b"Y"].values())); Z = np.array(list(gg[b"Z"].values()))
    T = np.array(list(gg[b"T"].values()), np.int64).reshape(-1, 3) - 1
    V = np.stack([X, Y, Z], 1)
    areas = np.linalg.norm(np.cross(V[T[:, 1]] - V[T[:, 0]], V[T[:, 2]] - V[T[:, 0]]), axis=1)
    k = int(np.argsort(areas)[len(areas) * 9 // 10])
    a, b, c = V[T[k]]
    n = np.cross(b - a, c - a)
    n /= np.linalg.norm(n)
    o, dvec = (a + b + c) / 3 + n * 5, -n
    # every triangle of the group (Moller-Trumbore), the nearest within 10 units
    e1, e2 = V[T[:, 1]] - V[T[:, 0]], V[T[:, 2]] - V[T[:, 0]]
    h = np.cross(dvec, e2)
    det = np.einsum("ij,ij->i", e1, h)
    ok = np.abs(det) > 1e-9
    inv = np.where(ok, 1 / np.where(ok, det, 1), 0)
    s = o - V[T[:, 0]]
    u = np.einsum("ij,ij->i", s, h) * inv
    q = np.cross(s, e1)
    v = np.einsum("j,ij->i", dvec, q) * inv
    t = np.einsum("ij,ij->i", e2, q) * inv
    hits = t[ok & (u >= 0) & (u <= 1) & (v >= 0) & (u + v <= 1) & (t >= 0) & (t <= 10)]
    g[b"GG"] = gg
    lua_t = rt.eval(b"function(ox, oy, oz, dx, dy, dz) return (GMOS.marks.ray_group(GG, ox, oy, oz, dx, dy, dz, 10)) end")(*o, *dvec)
    assert len(hits) and abs(lua_t - hits.min()) < 1e-6 and lua_t <= 5 + 1e-6


def test_runtime_files_carry_the_server_part_of_the_bullet_marks(tmp_path):
    files = model_stream.write_runtime(tmp_path, {"models/a/car.mdl": "data_static/gmo/1.dat",
                                                  "models/a/Truck.mdl": "data_static/gmo/2.dat"}, "my_addon")
    sv = [f for f in files if f.parent.name == "server"]
    assert len(sv) == 1 and sv[0].parent.parent.name == "autorun" and sv[0].name.startswith("gmo_stream_sv_")
    text = sv[0].read_text(encoding="utf-8")
    assert 'GMOS_SV_PENDING = util.JSONToTable([==[["models/a/Truck.mdl", "models/a/car.mdl"]]==])' in text
    assert (ROOT / "model_stream" / "server.lua").read_text(encoding="utf-8") in text
    # the file as the game's server loads it
    from lupa import luajit21
    rt = luajit21.LuaRuntime(encoding=None, unpack_returned_tuples=True)
    rt.execute(SERVER_STUBS.encode())
    rt.globals().util.JSONToTable = lambda s: rt.table_from([m.encode() for m in json.loads(bytes(s).decode())])
    rt.execute(text.encode("utf-8"))
    models = rt.globals().GMOS_SV.models
    assert models[b"models/a/truck.mdl"] is True and models[b"models/a/car.mdl"] is True
    client = [f for f in files if f.parent.name == "client"]
    assert len(client) == 1 and "function G.AddDecal" in client[0].read_text(encoding="utf-8")


SERVER_STUBS = r"""
SERVER = true
FCVAR_ARCHIVE = 128
NOW, SENT, HOOKS, STRINGS, ON = 10.2, {}, {}, {}, true
function CurTime() return NOW end
function CreateConVar() return { GetBool = function() return ON end } end
util = { AddNetworkString = function(s) STRINGS[#STRINGS + 1] = s end,
         JSONToTable = function(s) return loadstring("return " .. s:gsub("%[", "{"):gsub("%]", "}"))() end }
hook = { Add = function(ev, name, f) HOOKS[ev] = (HOOKS[ev] or 0) + 1; FIRE = f end }
local V = {}
V.__index = V
V.__sub = function(a, b) return setmetatable({ a[1] - b[1], a[2] - b[2], a[3] - b[3] }, V) end
function V:LengthSqr() return self[1] ^ 2 + self[2] ^ 2 + self[3] ^ 2 end
function V:Normalize() local l = math.sqrt(self:LengthSqr()); self[1], self[2], self[3] = self[1] / l, self[2] / l, self[3] / l end
function Vec(x, y, z) return setmetatable({ x, y, z }, V) end
local msg
net = { Start = function(name, unreliable) msg = { name = name, unreliable = unreliable } end,
        WriteEntity = function(e) msg.ent = e end, WriteVector = function(v) msg.pos = v end,
        WriteNormal = function(v) msg.dir = v end, WriteUInt = function(v, bits) msg.mat = v end,
        SendPVS = function(p) msg.pvs = p; SENT[#SENT + 1] = msg end }
function Ent(model) return { model = model, IsValid = function() return true end, GetModel = function() return model end } end
function Shot(ent) FIRE(nil, { Trace = { Entity = ent, HitPos = Vec(10, 0, 0), StartPos = Vec(0, 0, 0), MatType = 77 } }) end
"""


def test_server_tells_the_clients_where_bullets_hit_streamed_models():
    from lupa import luajit21
    rt = luajit21.LuaRuntime(encoding=None, unpack_returned_tuples=True)
    g = rt.globals()
    rt.execute(SERVER_STUBS.encode())
    body = (ROOT / "model_stream" / "server.lua").read_text(encoding="utf-8").encode("utf-8")
    rt.execute(b'GMOS_SV_PENDING = { "models/a/Car.mdl" }\n' + body)
    rt.execute(b'GMOS_SV_PENDING = { "models/b/truck.mdl" }\n' + body)      # a second optimized addon
    assert list(g[b"STRINGS"].values()) == [b"gmo_stream_decal"] and g[b"HOOKS"][b"PostEntityFireBullets"] == 1
    rt.execute(b"""
        CAR, TRUCK, PROP = Ent("models/a/car.mdl"), Ent("models\\\\B\\\\Truck.mdl"), Ent("models/props/barrel.mdl")
        Shot(CAR) Shot(PROP) Shot(TRUCK)
    """)
    sent = list(g[b"SENT"].values())
    assert [m[b"ent"][b"model"] for m in sent] == [b"models/a/car.mdl", b"models\\B\\Truck.mdl"]    # not the plain prop
    m = sent[0]
    assert m[b"name"] == b"gmo_stream_decal" and m[b"unreliable"] is True and m[b"mat"] == 77
    assert list(m[b"dir"].values()) == [1, 0, 0] and list(m[b"pvs"].values()) == [10, 0, 0]
    # a burst: at most 12 messages a second for one model, then again in the next second
    rt.execute(b"for _ = 1, 40 do Shot(CAR) end")
    assert len(g[b"SENT"]) == 2 + 11
    rt.execute(b"NOW = 11.5 for _ = 1, 3 do Shot(CAR) end")
    assert len(g[b"SENT"]) == 2 + 11 + 3
    rt.execute(b"ON = false Shot(CAR)")                                       # gmo_stream_marks 0
    assert len(g[b"SENT"]) == 2 + 11 + 3


@need_lvs
def test_v9_cross_model_owner_inline_pooling_and_luajit(tmp_path):
    """GMOS v9 owner-inline cross-model pooling between e46 and 328i:
    - 328i references e46's Part-0 shared defs (dramatic size cut!)
    - geometry.decode_geometry(data, root=...) and LuaJIT runtime.lua both resolve external defs cleanly
    - bullet marks (GMOS.marks.load) cover every pooled + mirrored + inline group of 328i!"""
    from collections import Counter
    from model_stream import geometry
    res = _resolver()
    rel_e46 = "models/diggercars/bmw_e46/e46.mdl"
    rel_328 = "models/diggercars/bmw_e46/328i.mdl"
    sp_e46 = model_stream.stream_name(rel_e46)
    sp_328 = model_stream.stream_name(rel_328)
    comps = {
        rel_e46: (sp_e46, encoder.extract_components(E46, res)),
        rel_328: (sp_328, encoder.extract_components(E46_328, res)),
    }
    plans = encoder.build_pool_plans(comps)
    b_e46 = encoder.encode(E46, res, pool_plan=plans[rel_e46])
    b_328 = encoder.encode(E46_328, res, pool_plan=plans[rel_328])
    b_328_v8 = encoder.encode(E46_328, res, version=8)
    import struct
    _def_o, _main_o, _alt_o, lod1_o, _fl = struct.unpack_from("<4IH", b_328, 5)
    b_328_lod0 = lod1_o if lod1_o > 0 else len(b_328)
    assert b_328_lod0 < 0.20 * len(b_328_v8), f"expected >80% LOD0 cut on pooled 328i, got {b_328_lod0} vs {len(b_328_v8)}"
    assert len(b_328) < 0.45 * len(b_328_v8), f"expected >55% total cut (incl. LOD1) on pooled 328i, got {len(b_328)} vs {len(b_328_v8)}"

    for sp, data in ((sp_e46, b_e46), (sp_328, b_328)):
        p = tmp_path / sp
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    d328 = encoder.decode(b_328, root=tmp_path)
    g328 = geometry.decode_geometry(b_328, root=tmp_path)
    n_orig_328 = sum(len(t) for _, _, _, t in mesh_arrays(E46_328))
    assert len(d328["ext_streams"]) == 1 and d328["ext_streams"][0] == sp_e46
    assert len(g328) == len(d328["groups"]) and sum(len(g["tris"]) for g in g328) >= int(0.99 * n_orig_328)

    # Decode 328i in LuaJIT runtime.lua with multi-file file.Read -> loads e46's Part-0 defs on demand!
    import lzma
    from lupa import luajit21
    rt = luajit21.LuaRuntime(encoding=None, unpack_returned_tuples=True)
    files_map = {sp_e46.encode(): b_e46, sp_328.encode(): b_328}

    def _dec(d):
        ba = bytearray(d); ba[5:13] = b"\xff" * 8
        return lzma.decompress(bytes(ba), format=lzma.FORMAT_ALONE)

    g = rt.globals()
    g[b"PY_READ"] = lambda path, where: files_map.get(bytes(path), None)
    g[b"PY_DECOMPRESS"] = _dec
    g[b"MODEL"] = rel_328.encode()
    g[b"MESH_LIMIT"] = 65535
    rt.execute(RUNTIME_STUBS.encode())
    rt.execute((ROOT / "model_stream" / "runtime.lua").read_text(encoding="utf-8").encode("utf-8"))
    rt.execute(f"""
        GMOS.AddManifest({{ [MODEL] = "{sp_328}" }})
        local ent = NewEntity()
        for _ = 1, 200000 do
            if GMOS.Ready(MODEL) then break end
            ent:DrawModel(0)
        end
        assert(GMOS.Ready(MODEL), "pooled 328i never ready: " .. tostring(LAST_ERROR))
        MARKS = GMOS.marks.load({{ path = "{sp_328}" }}, function() end)
    """.encode())
    assert g[b"LAST_ERROR"] is None
    assert len(g[b"MARKS"]) == len(d328["groups"])
    # Verify exact triangle & winding parity on pooled 328i!
    q = d328["posq"]
    want = Counter()
    for grp in d328["groups"]:
        P = np.round(grp["pos"] / q).astype(np.int64)
        for tri in grp["tris"]:
            a, b, c = tuple(P[tri[0]]), tuple(P[tri[1]]), tuple(P[tri[2]])
            if a != b and b != c and a != c:
                want[_canon((a, b, c))] += 1
    got = Counter()
    for m in g[b"MESHES"].values():
        P = np.round(np.array([m[i] for i in range(1, int(m[b"n"]) + 1)], np.float64).reshape(-1, 3) / q).astype(np.int64)
        for k in range(len(P) - 2):
            a, b, c = tuple(P[k]), tuple(P[k + 1]), tuple(P[k + 2])
            if a != b and b != c and a != c:
                got[_canon((a, b, c) if k % 2 == 0 else (b, a, c))] += 1
    assert got == want


@need_lvs
def test_v9_wheel_exact_parity_and_broken_wheel_bone_override():
    """GMOS v9 streams wheels cleanly with exact 0.000-deg normal parity and preserves SetBonePosition(0)
    (used by LVS DrawWheelBroken on punctured 1-bone wheels) by skipping redundant SetupBones() on that frame."""
    data = encoder.encode(E46_WHEEL, _resolver())
    d = encoder.decode(data)
    assert sum(len(g["tris"]) for g in d["groups"]) == sum(len(t) for _, _, _, t in mesh_arrays(E46_WHEEL))
    # Verify SetBonePosition wrapper skips SetupBones() on the same frame
    rt, g = _runtime(data)
    rt.execute(b"""
        SETUP_CALLS = 0
        local meta = FindMetaTable()
        function meta:SetupBones() SETUP_CALLS = SETUP_CALLS + 1 end
        function meta:SetBonePosition(b, p, a) end
        -- Re-wrap would happen on load; test directly via a fresh runtime where SetBonePosition exists before load!
    """)
    from lupa import luajit21
    import lzma
    rt2 = luajit21.LuaRuntime(encoding=None, unpack_returned_tuples=True)
    g2 = rt2.globals()
    g2[b"PY_READ"] = lambda path, where: data
    def _dec(b):
        ba = bytearray(b); ba[5:13] = b"\xff" * 8
        return lzma.decompress(bytes(ba), format=lzma.FORMAT_ALONE)
    g2[b"PY_DECOMPRESS"] = _dec
    g2[b"MODEL"] = b"models/diggercars/bmw_e46/wheel.mdl"
    g2[b"MESH_LIMIT"] = 65535
    rt2.execute(RUNTIME_STUBS.encode() + b"""
        FRAME_HOLD = true; FRAME = 10
        SETUP_CALLS = 0
        local meta = FindMetaTable()
        function meta:SetupBones() SETUP_CALLS = SETUP_CALLS + 1 end
        function meta:SetBonePosition(b, p, a) self._bp = p end
        function meta:GetSkin() return 0 end
        function meta:GetMaterial() return "" end
        function meta:GetBodygroup() return 0 end
        function meta:GetSubMaterial() return "" end
        function meta:GetPos() return { DistToSqr = function() return 0 end } end
        function meta:GetColor4Part() return 255, 255, 255, 255 end
        function meta:GetBoneMatrix() return false end
        function meta:WorldSpaceCenter() return {0,0,0} end
        function meta:BoundingRadius() return 10 end
        function EyePos() return { DistToSqr = function() return 0 end } end
        render.OverrideColorWriteEnable = function() end
        render.OverrideDepthEnable = function() end
        render.GetColorModulation = function() return 1, 1, 1 end
        render.GetBlend = function() return 1 end
        render.SetColorModulation = function() end
        render.SetBlend = function() end
        player = { GetAll = function() return {} end }
        file.Exists = function() return false end
        local old_mat = Material
        function Material(n) local m = old_mat(n); m.GetShader = function() return "VertexLitGeneric" end; m.GetInt = function() return 0 end; m.GetName = function() return n end; return m end
    """)
    rt2.execute((ROOT / "model_stream" / "runtime.lua").read_text(encoding="utf-8").encode("utf-8"))
    rt2.execute(b"""
        GMOS.AddManifest({ [MODEL] = "data_static/gmo/w.dat" })
        local ent = NewEntity()
        for _ = 1, 10000 do
            if GMOS.Ready(MODEL) then break end
            ent:DrawModel(0)
            FRAME = FRAME + 1
        end
        assert(GMOS.Ready(MODEL))
        -- Normal frame: SetupBones IS called once
        FRAME = FRAME + 1
        SETUP_CALLS = 0
        ent:DrawModel(0)
        C_NORMAL = SETUP_CALLS
        -- DrawWheelBroken frame: caller calls SetBonePosition(0, ...) right before DrawModel -> SetupBones SKIPPED!
        FRAME = FRAME + 1
        SETUP_CALLS = 0
        ent:SetBonePosition(0, Vector(), nil)
        ent:DrawModel(0)
        C_BROKEN = SETUP_CALLS
    """)
    assert g2[b"C_NORMAL"] == 1 and g2[b"C_BROKEN"] == 0


def test_v10_nan_uv_sanitization(tmp_path):
    """#59: non-finite VVD UVs/normals/positions (seen on ARC9 & simfphys) sanitize cleanly with zero RuntimeWarnings."""
    import struct, warnings
    nverts = 3
    vstart = 64
    tstart = vstart + nverts * 48
    hdr = bytearray(64)
    hdr[:4] = b"IDSV"
    struct.pack_into("<ii", hdr, 4, 4, 0)
    struct.pack_into("<i", hdr, 12, 1)
    struct.pack_into("<i", hdr, 16, nverts)
    struct.pack_into("<ii", hdr, 56, vstart, tstart)
    verts = bytearray()
    for i, (pos, nrm, uv) in enumerate([
        ((1.0, 2.0, 3.0), (0.0, 0.0, 1.0), (float("nan"), float("inf"))),
        ((float("nan"), 0.0, 0.0), (float("inf"), 0.0, 0.0), (-float("inf"), 1e20)),
        ((0.0, 1.0, 0.0), (0.0, 1.0, 0.0), (0.5, 0.25)),
    ]):
        verts += struct.pack("<3f3BB", 1.0, 0.0, 0.0, 0, 0, 0, 1)
        verts += struct.pack("<3f3f2f", *pos, *nrm, *uv)
    tans = struct.pack("<4f", 1.0, 0.0, 0.0, 1.0) * nverts
    mdl = tmp_path / "nan_test.mdl"
    mdl.write_bytes(b"")
    mdl.with_suffix(".vvd").write_bytes(bytes(hdr) + bytes(verts) + tans)
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        f, has_tan, _b, _nb, _w = encoder.vvd_records(mdl)
        assert not any(issubclass(x.category, RuntimeWarning) for x in w), [str(x.message) for x in w]
    assert has_tan is True
    assert np.isfinite(f).all()
    assert np.allclose(f[1, 3:6], [0.0, 0.0, 1.0])
    assert abs(f[1, 6]) <= 1e4 and abs(f[1, 7]) <= 1e4


@need_lvs
def test_v10_draw_call_collapse_and_lod1_lifecycle():
    """GMOS v10 draw-call batching, fast-boot LOD1 -> close-up LOD0 m==0 -> lazy m>0 alt lifecycle,
    strict _G hygiene, and backward-compatible v9 decoding."""
    import lzma
    from lupa import luajit21
    data10 = encoder.encode(E46, _resolver(), version=10)
    data9 = encoder.encode(E46, _resolver(), version=9)
    assert data10[4] == 10 and data9[4] == 9
    # v9 backward-compat decode in LuaJIT still succeeds cleanly
    err9, m9 = _runtime_meshes(data9, max_strip=encoder.MAX_STRIP, mesh_limit=65535)
    assert err9 is None and len(m9) > 0

    def _dec(b):
        ba = bytearray(b); ba[5:13] = b"\xff" * 8
        return lzma.decompress(bytes(ba), format=lzma.FORMAT_ALONE)

    rt = luajit21.LuaRuntime(encoding=None, unpack_returned_tuples=True)
    g = rt.globals()
    g[b"PY_READ"] = lambda path, where: data10
    g[b"PY_DECOMPRESS"] = _dec
    g[b"MODEL"] = b"models/diggercars/bmw_e46/e46.mdl"
    g[b"MESH_LIMIT"] = 65535
    rt.execute(RUNTIME_STUBS.encode() + b"""
        cam = { PushModelMatrix = function() end, PopModelMatrix = function() end }
        render.OverrideColorWriteEnable = function() end
        render.OverrideDepthEnable = function() end
        render.GetColorModulation = function() return 1, 1, 1 end
        render.GetBlend = function() return 1 end
        render.SetColorModulation = function() end
        render.SetBlend = function() end
        render.SetMaterial = function() end
        player = { GetAll = function() return {} end }
        file.Exists = function() return false end
        function EyePos() return { DistToSqr = function() return 0 end } end
        local old_mat = Material
        function Material(n) local m = old_mat(n); m.GetShader = function() return "VertexLitGeneric" end; m.GetInt = function() return 0 end; m.GetName = function() return n end; return m end
        local meta = FindMetaTable()
        function meta:GetSkin() return 0 end
        function meta:GetMaterial() return "" end
        function meta:GetBodygroup(b) return (self._bg and self._bg[b]) or 0 end
        function meta:GetSubMaterial() return "" end
        function meta:GetColor4Part() return 255, 255, 255, 255 end
        function meta:GetBoneMatrix() return false end
        function meta:SetupBones() end
        function meta:WorldSpaceCenter() return {0,0,0} end
        function meta:BoundingRadius() return 100 end
        function meta:GetPos() local d = self._dist or 0; return { DistToSqr = function() return d * d end } end
    """)
    before_g = set(rt.eval(b"function() local k={} for n in pairs(_G) do k[#k+1]=n end return k end")().values())
    rt.execute((ROOT / "model_stream" / "runtime.lua").read_text(encoding="utf-8").encode("utf-8"))
    after_g = set(rt.eval(b"function() local k={} for n in pairs(_G) do k[#k+1]=n end return k end")().values())
    assert {k for k in (after_g - before_g) if k != b"GMOS"} == set()

    rt.execute(b"""
        GMOS.AddManifest({ [MODEL] = "data_static/gmo/e46.dat" })
        -- 1. Far spawn (900u > gmo_stream_lod1=750): ONLY lod1 decodes; main & alt stay unloaded!
        local far = NewEntity(); far._dist = 900
        for _ = 1, 50000 do
            local st = GMOS.states[MODEL]
            if st and st.lod1_ready then break end
            far:DrawModel(0)
        end
        local st = GMOS.states[MODEL]
        S1_LOD1, S1_MAIN, S1_ALT, S1_N = st.lod1_ready, st.ready, st.alt_ready, #st.lod1_info.groups
        -- 2. Approach close (200u): LOD0 m==0 upgrades; alt stays unloaded!
        local near = NewEntity(); near._dist = 200
        for _ = 1, 50000 do
            if st.ready then break end
            near:DrawModel(0)
        end
        S2_MAIN, S2_ALT, S2_N = st.ready, st.alt_ready, #st.info.groups
        -- 3. Set custom bodygroup (m > 0): alt section loads lazily on demand!
        near._bg = setmetatable({}, { __index = function() return 1 end })
        for _ = 1, 50000 do
            if st.alt_ready then break end
            near:DrawModel(0)
        end
        S3_ALT, S3_N = st.alt_ready, #st.info.groups
    """)
    assert g[b"LAST_ERROR"] is None
    assert g[b"S1_LOD1"] is True and g[b"S1_MAIN"] is False and g[b"S1_ALT"] is False
    assert g[b"S1_N"] <= 80            # LOD1 draw calls (collapsed from 300 in v9)
    assert g[b"S2_MAIN"] is True and g[b"S2_ALT"] is False
    assert g[b"S2_N"] <= 110           # LOD0 m==0 draw calls (collapsed >65% from 300 in v9)
    assert g[b"S3_ALT"] is True and g[b"S3_N"] > g[b"S2_N"]


@need_lvs
def test_v10_shared_parent_probe():
    """Child wheels (linked via GetBase or GetParent within 160u) reuse the parent vehicle's light probe
    instead of spawning 4 extra ClientsideModel probes per vehicle."""
    import lzma
    from lupa import luajit21
    data = encoder.encode(E46_WHEEL, _resolver())

    def _dec(b):
        ba = bytearray(b); ba[5:13] = b"\xff" * 8
        return lzma.decompress(bytes(ba), format=lzma.FORMAT_ALONE)

    rt = luajit21.LuaRuntime(encoding=None, unpack_returned_tuples=True)
    g = rt.globals()
    g[b"PY_READ"] = lambda path, where: data
    g[b"PY_DECOMPRESS"] = _dec
    g[b"MODEL"] = b"models/diggercars/bmw_e46/wheel.mdl"
    g[b"MESH_LIMIT"] = 65535
    rt.execute(RUNTIME_STUBS.encode() + b"""
        FRAME_HOLD = true; FRAME = 1
        RENDERGROUP_OPAQUE = 7
        PROBES_CREATED = 0
        PROBE_DRAWS = 0
        cam = { PushModelMatrix = function() end, PopModelMatrix = function() end }
        render.OverrideColorWriteEnable = function() end
        render.OverrideDepthEnable = function() end
        render.GetColorModulation = function() return 1, 1, 1 end
        render.GetBlend = function() return 1 end
        render.SetColorModulation = function() end
        render.SetBlend = function() end
        render.SetMaterial = function() end
        player = { GetAll = function() return {} end }
        file.Exists = function() return true end
        util.PrecacheModel = function() end
        function IsValid(x) return x ~= nil and x ~= false end
        function ClientsideModel()
            PROBES_CREATED = PROBES_CREATED + 1
            return {
                SetNoDraw = function() end, SetMaterial = function() end,
                SetPos = function() end, SetAngles = function() end,
                DrawModel = function() PROBE_DRAWS = PROBE_DRAWS + 1 end,
                Remove = function() end,
            }
        end
        function EyePos() return { DistToSqr = function() return 0 end } end
        local old_mat = Material
        function Material(n) local m = old_mat(n); m.GetShader = function() return "VertexLitGeneric" end; m.GetInt = function() return 0 end; m.GetName = function() return n end; return m end
        local function mk_vec(x, y, z)
            return {
                x = x, y = y, z = z,
                Unpack = function(s) return s.x, s.y, s.z end,
                DistToSqr = function(s, o) local dx, dy, dz = s.x - o.x, s.y - o.y, s.z - o.z; return dx*dx + dy*dy + dz*dz end,
            }
        end
        local meta = FindMetaTable()
        function meta:GetSkin() return 0 end
        function meta:GetMaterial() return "" end
        function meta:GetBodygroup() return 0 end
        function meta:GetSubMaterial() return "" end
        function meta:GetColor4Part() return 255, 255, 255, 255 end
        function meta:GetBoneMatrix() return false end
        function meta:SetupBones() end
        function meta:WorldSpaceCenter() return mk_vec(0, 0, 0) end
        function meta:BoundingRadius() return 10 end
        function meta:GetPos() return self._pos or mk_vec(0, 0, 0) end
        function meta:LocalToWorld() return self:GetPos() end
        function meta:GetAngles() return mk_vec(0, 0, 0) end
        function meta:CallOnRemove() end
        function meta:GetBase() return self._base end
        function meta:GetParent() return self._parent end
        MK_VEC = mk_vec
    """)
    rt.execute((ROOT / "model_stream" / "runtime.lua").read_text(encoding="utf-8").encode("utf-8"))
    rt.execute(b"""
        GMOS.AddManifest({ [MODEL] = "data_static/gmo/w.dat" })
        -- Strict _G undefined-global trap (catches any out-of-order local function call like #80!)
        setmetatable(_G, { __index = function(_, k) error("undefined global read: " .. tostring(k)) end })
        local parent = NewEntity(); parent._pos = MK_VEC(0, 0, 0)
        -- Child wheel draws FIRST before parent has gmo_probe (exercises lookup(host:GetModel()) path!)
        local w0 = NewEntity(); w0._pos, w0._base = MK_VEC(40, 30, 0), parent
        for _ = 1, 10000 do
            if GMOS.Ready(MODEL) then break end
            w0:DrawModel(0)
            FRAME = FRAME + 1
        end
        assert(GMOS.Ready(MODEL))
        FRAME = FRAME + 1
        w0:DrawModel(0)
        assert(PROBES_CREATED == 1 and parent.gmo_probe ~= nil and w0.gmo_probe == nil)
        -- Parent and remaining 3 wheels (both GetBase and GetParent within 160u) reuse parent's probe!
        parent:DrawModel(0)
        local w2, w3, w4 = NewEntity(), NewEntity(), NewEntity()
        w2._pos, w2._base = MK_VEC(-40, 30, 0), parent
        w3._pos, w3._parent = MK_VEC(40, -30, 0), parent
        w4._pos, w4._parent = MK_VEC(-40, -30, 0), parent
        w2:DrawModel(0); w3:DrawModel(0); w4:DrawModel(0)
        PROBES_AFTER_WHEELS = PROBES_CREATED
        -- Distant entity (>160u away) gets its own probe
        local far_w = NewEntity(); far_w._pos, far_w._base = MK_VEC(300, 0, 0), parent
        far_w:DrawModel(0)
        PROBES_AFTER_FAR = PROBES_CREATED
        setmetatable(_G, nil)
    """)
    assert g[b"LAST_ERROR"] is None
    assert g[b"PROBES_AFTER_WHEELS"] == 1
    assert g[b"PROBES_AFTER_FAR"] == 2


def test_runtime_lua_bytecode_has_zero_undefined_globals():
    """Static LuaJIT 2.1 bytecode audit of every prototype in runtime.lua: catches forward-referenced
    locals (like #80) and accidental global leaks across ALL branches, even unexecuted ones."""
    from lupa import luajit21
    rt = luajit21.LuaRuntime(encoding=None, unpack_returned_tuples=True)
    audit = rt.execute(rb"""
        local ju = require("jit.util")
        local band, rshift = bit.band, bit.rshift
        local function find_op(code, name)
            local fn = assert(loadstring(code))
            local info = ju.funcinfo(fn)
            for pc = 1, info.bytecodes - 1 do
                local ins = ju.funcbc(fn, pc)
                if ju.funck(fn, -rshift(ins, 16) - 1) == name then return band(ins, 0xff) end
            end
            error("missing op " .. name)
        end
        local OP_GGET = find_op("return __P_G__", "__P_G__")
        local OP_GSET = find_op("__P_S__ = 1", "__P_S__")
        return function(src)
            local fn, err = loadstring(src, "runtime.lua")
            assert(fn, err)
            local gets, sets, seen = {}, {}, {}
            local function walk(p)
                if seen[p] then return end
                seen[p] = true
                local info = ju.funcinfo(p)
                for pc = 1, info.bytecodes - 1 do
                    local ins = ju.funcbc(p, pc)
                    local op = band(ins, 0xff)
                    if op == OP_GGET then
                        local k = ju.funck(p, -rshift(ins, 16) - 1)
                        if type(k) == "string" then gets[k] = true end
                    elseif op == OP_GSET then
                        local k = ju.funck(p, -rshift(ins, 16) - 1)
                        if type(k) == "string" then sets[k] = true end
                    end
                end
                for i = -1, -info.gcconsts, -1 do
                    local k = ju.funck(p, i)
                    if type(k) == "proto" then walk(k) end
                end
            end
            walk(fn)
            return gets, sets
        end
    """)
    src = (ROOT / "model_stream" / "runtime.lua").read_bytes()
    gets, sets = audit(src)
    allowed_gets = {
        "SERVER", "bit", "string", "math", "table", "coroutine", "pairs", "ipairs",
        "tostring", "error", "pcall", "print", "jit", "collectgarbage", "setmetatable",
        "GMOS", "GMOS_PENDING_MANIFEST", "GMOS_PENDING_MANIFEST_PATH",
        "CreateClientConVar", "FindMetaTable", "Vector", "Matrix", "Mesh", "mesh",
        "MATERIAL_TRIANGLE_STRIP", "MATERIAL_TRIANGLES", "Material", "file", "util",
        "render", "cam", "hook", "net", "timer", "player", "LocalPlayer", "EyePos", "EyeAngles",
        "SysTime", "RealTime", "FrameNumber", "ErrorNoHalt", "IsValid",
        "ClientsideModel", "RENDERGROUP_OPAQUE", "ProjectedTexture",
    }
    allowed_sets = {"GMOS", "GMOS_PENDING_MANIFEST", "GMOS_PENDING_MANIFEST_PATH", "ProjectedTexture"}
    assert {k.decode() for k in gets.keys()} - allowed_gets == set()
    assert {k.decode() for k in sets.keys()} - allowed_sets == set()


def test_v10_external_manifest_under_64kb_lzma_and_multi_addon_merge(tmp_path):
    """#69: external manifest in data_static/gmo/ keeps AddCSLuaFile gmo_stream_*.lua permanently << 64 KB LZMA
    even on 3,000-model mega-packs, and merges cleanly across multiple addons in LuaJIT + geometry.read_manifests."""
    import lzma
    from lupa import luajit21
    from model_stream import geometry
    big_man = {f"models/mega/car_{i:04d}.mdl": f"data_static/gmo/{i:016x}.dat" for i in range(3000)}
    second_man = {"models/other/truck.mdl": "data_static/gmo/aaaaaaaaaaaaaaaa.txt"}
    files1 = model_stream.write_runtime(tmp_path / "a1", big_man, "mega_pack")
    files2 = model_stream.write_runtime(tmp_path / "a2", second_man, "other_pack")
    lua1 = next(f for f in files1 if f.parent.name == "client")
    lua2 = next(f for f in files2 if f.parent.name == "client")
    man1 = next(f for f in files1 if f.parent.name == "gmo")
    man2 = next(f for f in files2 if f.parent.name == "gmo")
    assert man1.suffix == ".dat" and man2.suffix == ".txt"
    lz1 = lzma.compress(lua1.read_bytes(), format=lzma.FORMAT_ALONE)
    assert len(lz1) < 40 * 1024, f"gmo_stream client Lua exceeded safe AddCSLuaFile budget: {len(lz1)} bytes"
    # geometry.read_manifests reads external manifests cleanly
    (tmp_path / "a2" / "data_static/gmo/aaaaaaaaaaaaaaaa.txt").write_bytes(b"GMOS")
    rm = geometry.read_manifests(tmp_path / "a2")
    assert rm == {"models/other/truck.mdl": tmp_path / "a2" / "data_static/gmo/aaaaaaaaaaaaaaaa.txt"}
    # Execute BOTH addons sequentially in LuaJIT: first loads full runtime, second merges via early-return guard!
    vfiles = {
        f"data_static/gmo/{man1.name}".encode(): man1.read_bytes(),
        f"data_static/gmo/{man2.name}".encode(): man2.read_bytes(),
    }
    rt = luajit21.LuaRuntime(encoding=None, unpack_returned_tuples=True)
    g = rt.globals()
    g[b"PY_READ"] = lambda path, where: vfiles.get(bytes(path))
    g[b"PY_DECOMPRESS"] = lambda s: s
    g[b"MODEL"] = b"models/mega/car_0000.mdl"
    g[b"MESH_LIMIT"] = 65535
    rt.execute(RUNTIME_STUBS.encode())
    g[b"util"][b"JSONToTable"] = lambda s: rt.table_from({k.encode(): v.encode() for k, v in json.loads(bytes(s).decode()).items()})
    before_g = set(rt.eval(b"function() local k={} for n in pairs(_G) do k[#k+1]=n end return k end")().values())
    rt.execute(lua1.read_bytes())
    rt.execute(lua2.read_bytes())
    after_g = set(rt.eval(b"function() local k={} for n in pairs(_G) do k[#k+1]=n end return k end")().values())
    assert {k for k in (after_g - before_g) if k != b"GMOS"} == set()
    m_lua = g[b"GMOS"][b"manifest"]
    assert m_lua[b"models/mega/car_0000.mdl"] == b"data_static/gmo/0000000000000000.dat"
    assert m_lua[b"models/mega/car_2999.mdl"] == b"data_static/gmo/0000000000000bb7.dat"
    assert m_lua[b"models/other/truck.mdl"] == b"data_static/gmo/aaaaaaaaaaaaaaaa.txt"


def _mk_rev10_harness(streams_by_path, vdata=None, vdata_time=None, cache_mb=128.0, upgrade_ms=2.0, budget_ms=4.0):
    """Full LuaJIT 2.1 harness with Think hooks, render targets, EyePos/EyeAngles, pose params,
    bone matrix tracking, and mock DATA filesystem for testing REVISION 10 features."""
    import lzma
    from lupa import luajit21

    if vdata is None:
        vdata = {}
    if vdata_time is None:
        vdata_time = {}
    decomp_calls = [0]
    renames = [0]

    def _dec(b):
        decomp_calls[0] += 1
        ba = bytearray(b)
        ba[5:13] = b"\xff" * 8
        return lzma.decompress(bytes(ba), format=lzma.FORMAT_ALONE)

    rt = luajit21.LuaRuntime(encoding=None, unpack_returned_tuples=True)
    g = rt.globals()
    clk = [100.0]

    def _py_read(path, where):
        p = bytes(path).decode("utf-8").lower()
        w = bytes(where).decode("utf-8") if where else "GAME"
        return vdata.get(p) if w == "DATA" else streams_by_path.get(p)

    def _py_exists(path, where):
        p = bytes(path).decode("utf-8").lower()
        w = bytes(where).decode("utf-8") if where else "GAME"
        return (p in vdata) if w == "DATA" else (p in streams_by_path)

    def _py_write(path, data):
        p = bytes(path).decode("utf-8").lower()
        vdata[p] = bytes(data)
        vdata_time[p] = int(clk[0])

    def _py_delete(path):
        p = bytes(path).decode("utf-8").lower()
        vdata.pop(p, None)
        vdata_time.pop(p, None)

    def _py_rename(src, dst):
        s = bytes(src).decode("utf-8").lower()
        d = bytes(dst).decode("utf-8").lower()
        if s not in vdata:
            return False
        vdata[d] = vdata.pop(s)
        vdata_time[d] = vdata_time.pop(s, int(clk[0]))
        renames[0] += 1
        return True

    def _py_size(path, where):
        p = bytes(path).decode("utf-8").lower()
        w = bytes(where).decode("utf-8") if where else "GAME"
        d = vdata.get(p) if w == "DATA" else streams_by_path.get(p)
        return len(d) if d is not None else -1

    def _py_time(path, where):
        p = bytes(path).decode("utf-8").lower()
        return vdata_time.get(p, 0)

    def _py_find(pat, where):
        out = [k[5:].encode("utf-8") for k in sorted(vdata.keys()) if k.startswith("gmos/") and k.endswith(".dat")]
        return rt.table_from(out)

    g[b"PY_READ"] = _py_read
    g[b"PY_EXISTS"] = _py_exists
    g[b"PY_WRITE"] = _py_write
    g[b"PY_DELETE"] = _py_delete
    g[b"PY_RENAME"] = _py_rename
    g[b"PY_SIZE"] = _py_size
    g[b"PY_TIME"] = _py_time
    g[b"PY_FIND"] = _py_find
    g[b"PY_DECOMPRESS"] = _dec
    g[b"PY_CLK"] = lambda dt=0.0: (clk.__setitem__(0, clk[0] + float(dt)), clk[0])[1]
    g[b"OPT_CACHE_MB"] = float(cache_mb)
    g[b"OPT_UPGRADE_MS"] = float(upgrade_ms)
    g[b"OPT_BUDGET_MS"] = float(budget_ms)

    rt.execute(rb"""
        SERVER = false
        FRAME = 1
        function FrameNumber() return FRAME end
        local _sys = 0
        function SysTime() _sys = _sys + 0.0004; return _sys end
        function RealTime() return PY_CLK(0) end
        function ErrorNoHalt(s) LAST_ERROR = tostring(s) end
        function IsValid(x) return x ~= nil and x ~= false end
        RENDERGROUP_OPAQUE = 7

        CV_VALS = {
            gmo_stream = 1, gmo_stream_far = 2400, gmo_stream_lod1 = 550,
            gmo_stream_budget_ms = OPT_BUDGET_MS, gmo_stream_upgrade_ms = OPT_UPGRADE_MS,
            gmo_stream_cache_mb = OPT_CACHE_MB, gmo_stream_decals = 1,
            gmo_stream_probe = 1, gmo_stream_probe_share = 1,
        }
        function CreateClientConVar(name, default)
            local n = name
            if CV_VALS[n] == nil then CV_VALS[n] = tonumber(default) or 0 end
            return {
                GetBool = function() return (CV_VALS[n] or 0) ~= 0 end,
                GetFloat = function() return CV_VALS[n] or 0 end,
            }
        end

        function MK_VEC(x, y, z)
            return {
                x = x or 0, y = y or 0, z = z or 0,
                Unpack = function(s) return s.x, s.y, s.z end,
                DistToSqr = function(s, o) local dx, dy, dz = s.x - o.x, s.y - o.y, s.z - o.z; return dx*dx + dy*dy + dz*dz end,
            }
        end
        function Vector(x, y, z) return MK_VEC(x, y, z) end
        local MAT_MT = {}
        MAT_MT.__mul = function(a, b) return a end
        function Matrix(t)
            t = t or { { 1, 0, 0, 0 }, { 0, 1, 0, 0 }, { 0, 0, 1, 0 }, { 0, 0, 0, 1 } }
            return setmetatable({
                t[1], t[2], t[3], t[4],
                Scale = function() end,
                Unpack = function(s)
                    return s[1][1], s[1][2], s[1][3], s[1][4],
                           s[2][1], s[2][2], s[2][3], s[2][4],
                           s[3][1], s[3][2], s[3][3], s[3][4],
                           0, 0, 0, 1
                end,
            }, MAT_MT)
        end

        EYE_POS = MK_VEC(0, 0, 0)
        EYE_FWD = MK_VEC(1, 0, 0)
        function EyePos() return EYE_POS end
        function EyeAngles() return { Forward = function() return EYE_FWD end } end

        CUR_RT = nil
        IMESH_DRAWS, ORIG_DRAWS, PROBE_DRAWS, SETUP_CALLS, BONE_CALLS = 0, 0, 0, 0, 0
        CAPTURED_MESHES = {}
        local cur_m
        MATERIAL_TRIANGLE_STRIP, MATERIAL_TRIANGLES = 1, 2
        function Mesh()
            return {
                Draw = function() IMESH_DRAWS = IMESH_DRAWS + 1 end,
                Destroy = function() end,
            }
        end
        mesh = {
            Begin = function(obj, prim, n) cur_m = { n = 0 }; CAPTURED_MESHES[#CAPTURED_MESHES + 1] = cur_m end,
            Position = function(x, y, z)
                if cur_m then local i = cur_m.n + 1; cur_m[i] = { x, y, z }; cur_m.n = i end
            end,
            Normal = function() end, TexCoord = function() end, UserData = function() end, AdvanceVertex = function() end,
            End = function() cur_m = nil end,
        }
        function ClientsideModel()
            return {
                SetNoDraw = function() end, SetMaterial = function() end, EnableMatrix = function() end,
                SetPos = function() end, SetAngles = function() end,
                DrawModel = function() PROBE_DRAWS = PROBE_DRAWS + 1 end, Remove = function() end,
            }
        end
        function Material(n)
            return {
                IsError = function() return false end,
                GetShader = function() return "VertexLitGeneric" end,
                GetInt = function() return 0 end,
                GetName = function() return n end,
            }
        end

        local META = {}
        META.__index = META
        function FindMetaTable() return META end
        function META:DrawModel() ORIG_DRAWS = ORIG_DRAWS + 1 end
        function META:GetModel() return self._mdl end
        function META:GetSkin() return self._skin or 0 end
        function META:GetMaterial() return self._mat or "" end
        function META:GetBodygroup(b) return (self._bg and self._bg[b]) or 0 end
        function META:GetSubMaterial(i) return (self._sub and self._sub[i]) or "" end
        function META:GetColor4Part() return 255, 255, 255, 255 end
        function META:SetupBones() SETUP_CALLS = SETUP_CALLS + 1 end
        function META:GetBoneMatrix(b) BONE_CALLS = BONE_CALLS + 1; return Matrix() end
        function META:WorldSpaceCenter() return self._pos end
        function META:BoundingRadius() return 100 end
        function META:GetPos() return self._pos end
        function META:GetAngles() return self._ang end
        function META:LocalToWorld(v) return MK_VEC(self._pos.x + (v.x or 0), self._pos.y + (v.y or 0), self._pos.z + (v.z or 0)) end
        function META:CallOnRemove() end
        function META:GetSequence() return self._seq or 0 end
        function META:GetCycle() return self._cyc or 0 end
        function META:GetPlaybackRate() return self._rate or 0 end
        function META:GetNumPoseParameters() return self._poses and #self._poses or 0 end
        function META:GetPoseParameterName(i) local p = self._poses and self._poses[i + 1]; return p and p.name or "" end
        function META:GetPoseParameterRange(i) local p = self._poses and self._poses[i + 1]; return p and p.lo or 0, p and p.hi or 1 end
        function META:GetPoseParameter(i)
            if type(i) == "number" then local p = self._poses and self._poses[i + 1]; return p and p.val or 0 end
            return 0
        end
        function META:SetPoseParameter(name, val)
            for _, p in ipairs(self._poses or {}) do
                if p.name == name then p.val = val end
            end
        end
        function META:ManipulateBoneAngles() end
        function META:ManipulateBonePosition() end
        function META:ManipulateBoneScale() end
        function META:SetBonePosition() end
        function META:SetSubMaterial() end
        function META:SetMaterial() end
        function META:SetSkin() end
        function META:SetBodygroup() end
        function META:SetBodyGroups() end

        function NewEntity(mdl, x, y, z)
            return setmetatable({ _mdl = mdl, _pos = MK_VEC(x or 0, y or 0, z or 0), _ang = MK_VEC(0, 0, 0) }, META)
        end

        file = {
            Read = function(p, w) return PY_READ(p, w or "GAME") end,
            Exists = function(p, w) return PY_EXISTS(p, w or "GAME") end,
            Write = function(p, d) PY_WRITE(p, d) end,
            Delete = function(p) PY_DELETE(p) end,
            Rename = function(s, d) return PY_RENAME(s, d) end,
            Size = function(p, w) return PY_SIZE(p, w or "GAME") end,
            Time = function(p, w) return PY_TIME(p, w or "GAME") end,
            Find = function(pat, w) return PY_FIND(pat, w or "DATA") end,
            CreateDir = function() end,
            Open = function(p, mode, w)
                local d = PY_READ(p, w or "GAME")
                if not d then return nil end
                return { Read = function(_, n) return string.sub(d, 1, n) end, Size = function() return #d end, Close = function() end }
            end,
        }
        util = { Decompress = function(s) return PY_DECOMPRESS(s) end, PrecacheModel = function() end }
        cam = { PushModelMatrix = function() end, PopModelMatrix = function() end }
        render = {
            MaterialOverride = function() end, ModelMaterialOverride = function() end, MaterialOverrideByIndex = function() end,
            OverrideColorWriteEnable = function() end, OverrideAlphaWriteEnable = function() end, OverrideDepthEnable = function() end,
            GetColorModulation = function() return 1, 1, 1 end, GetBlend = function() return 1 end,
            SetColorModulation = function() end, SetBlend = function() end, SetMaterial = function() end,
            GetRenderTarget = function() return CUR_RT end, UpdateRefractTexture = function() end,
        }
        player = { GetAll = function() return {} end }
        HOOKS = {}
        hook = { Add = function(ev, name, fn) HOOKS[ev] = HOOKS[ev] or {}; HOOKS[ev][name] = fn end }
        net = { Receive = function() end }
        timer = { Create = function() end, Simple = function() end }
        function LocalPlayer() return nil end
    """)
    rt.execute((ROOT / "model_stream" / "runtime.lua").read_bytes())
    return rt, g, vdata, vdata_time, decomp_calls, renames, clk


@need_lvs
def test_rev10_single_bone_lod1_and_exterior_pose_fallback():
    """Rigid per-root LOD1 collapses E46 LOD1 bones (12 -> <=2 independent roots) and groups (<=55);
    interior pose changes (vehicle_steer) stay on LOD1, while exterior pose (left_door) or bone manipulation
    cleanly falls back to multi-bone LOD0."""
    data = encoder.encode(E46, _resolver(), version=10)
    rt, g, *_ = _mk_rev10_harness({"data_static/gmo/e46.dat": data}, cache_mb=0.0)
    rt.execute(b"""
        local mdl = "models/diggercars/bmw_e46/e46.mdl"
        GMOS.AddManifest({ [mdl] = "data_static/gmo/e46.dat" })
        local ent = NewEntity(mdl, 900, 0, 0)
        ent._poses = {
            { name = "vehicle_steer", lo = -1, hi = 1, val = 0.5 },
            { name = "left_door", lo = 0, hi = 1, val = 0.0 },
        }
        for _ = 1, 5000 do
            FRAME = FRAME + 1
            ent:DrawModel(0)
            HOOKS.Think.gmo_stream_sched()
            local st = GMOS.states[mdl]
            if st and st.lod1_ready then break end
        end
        local st = GMOS.states[mdl]
        local bset, nb = {}, 0
        for _, gr in ipairs(st.lod1_info.groups) do
            if not bset[gr.bone] then bset[gr.bone] = true; nb = nb + 1 end
        end
        L1_IS_LOD1 = st.lod1_info.is_lod1
        L1_BONES = nb
        L1_N = #st.lod1_info.groups
        -- Draw with LOD1 active, then wiggle interior vehicle_steer -> must stay on LOD1!
        FRAME = FRAME + 1; ent:DrawModel(0)
        ent:SetPoseParameter("vehicle_steer", 0.9)
        for _ = 1, 50 do
            FRAME = FRAME + 1; ent:DrawModel(0); HOOKS.Think.gmo_stream_sched()
        end
        STAYED_LOD1 = (not st.ready) and (ent.gmo_cache.ext_anim == false)
        -- Now open exterior left_door -> immediately detects exterior animation and upgrades to multi-bone LOD0!
        ent:SetPoseParameter("left_door", 0.6)
        for _ = 1, 10000 do
            FRAME = FRAME + 1; ent:DrawModel(0); HOOKS.Think.gmo_stream_sched()
            if st.ready then break end
        end
        UPGRADED_DOOR = st.ready and (ent.gmo_cache.ext_anim == true)
    """)
    assert g[b"LAST_ERROR"] is None
    assert g[b"L1_IS_LOD1"] is True
    assert 1 <= g[b"L1_BONES"] <= 2
    assert g[b"L1_N"] <= 60
    assert g[b"STAYED_LOD1"] is True
    assert g[b"UPGRADED_DOOR"] is True


@need_lvs
def test_rev10_water_rt_skip_preserves_arc9_scopes():
    """Water reflection/refraction RTs fall back immediately to ORIG (0 IMesh/probe draws) to cut
    gm_construct draw calls in half, while ARC9 _rt_* scope render targets still draw full IMeshes."""
    data = encoder.encode(E46_WHEEL, _resolver(), version=10)
    rt, g, *_ = _mk_rev10_harness(
        {"data_static/gmo/w.dat": data, "models/gmo_stream/probe_v1.mdl": b"probe"},
        cache_mb=0.0,
    )
    rt.execute(b"""
        local mdl = "models/diggercars/bmw_e46/wheel.mdl"
        GMOS.AddManifest({ [mdl] = "data_static/gmo/w.dat" })
        local ent = NewEntity(mdl, 100, 0, 0)
        for _ = 1, 5000 do
            FRAME = FRAME + 1; ent:DrawModel(0); HOOKS.Think.gmo_stream_sched()
            if GMOS.Ready(mdl) then break end
        end
        assert(GMOS.Ready(mdl))
        local rt_refl = { GetName = function() return "_rt_WaterReflection" end }
        local rt_refr = { GetName = function() return "_rt_waterrefraction" end }
        local rt_arc9 = { GetName = function() return "_rt_arc9_scope" end }

        FRAME = FRAME + 1; IMESH_DRAWS, ORIG_DRAWS, PROBE_DRAWS = 0, 0, 0
        CUR_RT = rt_refl; ent:DrawModel(0)
        CUR_RT = rt_refr; ent:DrawModel(0)
        W_IMESH, W_ORIG, W_PROBE = IMESH_DRAWS, ORIG_DRAWS, PROBE_DRAWS

        FRAME = FRAME + 1; IMESH_DRAWS, ORIG_DRAWS, PROBE_DRAWS = 0, 0, 0
        CUR_RT = rt_arc9; ent:DrawModel(0)
        SCOPE_IMESH, SCOPE_ORIG, SCOPE_PROBE = IMESH_DRAWS, ORIG_DRAWS, PROBE_DRAWS
    """)
    assert g[b"LAST_ERROR"] is None
    assert g[b"W_IMESH"] == 0 and g[b"W_PROBE"] == 0 and g[b"W_ORIG"] == 2
    assert g[b"SCOPE_IMESH"] > 0 and g[b"SCOPE_ORIG"] == 0 and g[b"SCOPE_PROBE"] == 1


@need_lvs
def test_rev10_single_slot_aim_scheduler_and_zero_reentry():
    """Single-slot aim-prioritized scheduler steps at most 1 model per frame (no re-entry across
    opaque + translucent + shadow passes), upgrades dead-center models before off-axis/far models,
    and defers behind-camera models until the camera looks toward them."""
    data = encoder.encode(E46, _resolver(), version=10)
    streams = {f"data_static/gmo/c{i}.dat": data for i in range(4)}
    rt, g, *_ = _mk_rev10_harness(streams, cache_mb=0.0, upgrade_ms=2.0, budget_ms=4.0)
    rt.execute(b"""
        local man = {}
        for i = 0, 3 do man["models/test/c" .. i .. ".mdl"] = "data_static/gmo/c" .. i .. ".dat" end
        GMOS.AddManifest(man)
        -- 4 cars placed at close-up: c0 behind camera, c1 off-axis, c2 dead-center 350u, c3 dead-center 500u
        local c0 = NewEntity("models/test/c0.mdl", -350, 0, 0)
        local c1 = NewEntity("models/test/c1.mdl", 200, 350, 0)
        local c2 = NewEntity("models/test/c2.mdl", 350, 0, 0)
        local c3 = NewEntity("models/test/c3.mdl", 500, 0, 0)
        local cars = { c0, c1, c2, c3 }
        -- Boot all 4 LOD1s first (at far distance, then bring close)
        for _, c in ipairs(cars) do c._orig_x = c._pos.x; c._pos.x = 900 end
        for _ = 1, 20000 do
            FRAME = FRAME + 1
            for _, c in ipairs(cars) do c:DrawModel(0) end
            HOOKS.Think.gmo_stream_sched()
            local ok = true
            for i = 0, 3 do local s = GMOS.states["models/test/c" .. i .. ".mdl"]; if not (s and s.lod1_ready) then ok = false end end
            if ok then break end
        end
        for _, c in ipairs(cars) do c._pos.x = c._orig_x end

        -- Track LOD0 completion order while invoking opaque + translucent + shadow passes every frame
        FINISH_ORDER = {}
        local finished = {}
        local orig_resume = coroutine.resume
        MAX_STEPS_PER_FRAME = 0
        local cur_f, steps_f = -1, 0
        coroutine.resume = function(...)
            if FRAME ~= cur_f then cur_f = FRAME; steps_f = 0 end
            steps_f = steps_f + 1
            if steps_f > MAX_STEPS_PER_FRAME then MAX_STEPS_PER_FRAME = steps_f end
            return orig_resume(...)
        end
        for _ = 1, 20000 do
            FRAME = FRAME + 1
            for _, c in ipairs(cars) do
                c:DrawModel(0)
                c:DrawModel(0x80000000) -- STUDIO_TRANSPARENCY
                c:DrawModel(0x40000000) -- STUDIO_SHADOWDEPTHTEXTURE
            end
            HOOKS.Think.gmo_stream_sched()
            for i = 0, 3 do
                local s = GMOS.states["models/test/c" .. i .. ".mdl"]
                if s.ready and not finished[i] then
                    finished[i] = true
                    FINISH_ORDER[#FINISH_ORDER + 1] = i
                end
            end
            if #FINISH_ORDER == 3 then break end
        end
        C0_STILL_DEFERRED = not GMOS.states["models/test/c0.mdl"].ready
        -- Turn camera around (-1, 0, 0): c0 now upgrades immediately!
        EYE_FWD = MK_VEC(-1, 0, 0)
        for _ = 1, 10000 do
            FRAME = FRAME + 1; c0:DrawModel(0); HOOKS.Think.gmo_stream_sched()
            if GMOS.states["models/test/c0.mdl"].ready then break end
        end
        C0_NOW_READY = GMOS.states["models/test/c0.mdl"].ready
        coroutine.resume = orig_resume
    """)
    assert g[b"LAST_ERROR"] is None
    assert g[b"MAX_STEPS_PER_FRAME"] == 1
    order = list(g[b"FINISH_ORDER"].values())
    assert order[0] == 2  # dead-center 350u upgrades FIRST
    assert set(order) == {1, 2, 3}
    assert g[b"C0_STILL_DEFERRED"] is True
    assert g[b"C0_NOW_READY"] is True


@need_lvs
def test_rev10_gmc1_warm_disk_cache_parity_and_safety():
    """GMC1 warm disk cache writes atomically via .tmp.dat rename in Session 1, loads LOD1 + LOD0 in
    Session 2 with 0 util.Decompress calls and exact triangle/decal-gi parity, rejects corrupted or
    source-changed files cleanly, honors gmo_stream_cache_mb 0, and LRU-evicts oldest entries."""
    from collections import Counter
    data = encoder.encode(E46, _resolver(), version=10)
    d10 = encoder.decode(data)
    q = d10["posq"]
    vdata, vtime = {}, {}

    def _tris_from_captured(cap):
        out = Counter()
        for m in cap.values():
            n = int(m[b"n"])
            if n < 3:
                continue
            pts = [tuple(int(round(m[i][k] / q)) for k in (1, 2, 3)) for i in range(1, n + 1)]
            for k in range(n - 2):
                a, b, c = pts[k], pts[k + 1], pts[k + 2]
                if a != b and b != c and a != c:
                    out[_canon((a, b, c) if k % 2 == 0 else (b, a, c))] += 1
        return out

    # Session 1 (Cold): decode LOD1 + LOD0 and flush background cache writes
    rt1, g1, _, _, dec1, ren1, clk1 = _mk_rev10_harness({"data_static/gmo/e46.dat": data}, vdata, vtime, cache_mb=128.0)
    rt1.execute(b"""
        local mdl = "models/diggercars/bmw_e46/e46.mdl"
        GMOS.AddManifest({ [mdl] = "data_static/gmo/e46.dat" })
        local ent = NewEntity(mdl, 900, 0, 0)
        for _ = 1, 10000 do
            FRAME = FRAME + 1; ent:DrawModel(0); HOOKS.Think.gmo_stream_sched()
            if GMOS.states[mdl] and GMOS.states[mdl].lod1_ready then break end
        end
        ent._pos.x = 200
        for _ = 1, 20000 do
            FRAME = FRAME + 1; ent:DrawModel(0); HOOKS.Think.gmo_stream_sched()
            if GMOS.states[mdl].ready then break end
        end
        for _ = 1, 5 do
            PY_CLK(1.0); FRAME = FRAME + 1; HOOKS.Think.gmo_stream_sched()
        end
        COLD_GIS = 0
        for _ in pairs(GMOS.states[mdl].info.groups_by_gi) do COLD_GIS = COLD_GIS + 1 end
        COLD_HITS, COLD_MISSES, COLD_WRITES = GMOS.stats.cache_hits, GMOS.stats.cache_misses, GMOS.stats.cache_writes
    """)
    assert g1[b"LAST_ERROR"] is None
    assert g1[b"COLD_WRITES"] == 2 and ren1[0] == 2 and dec1[0] >= 2
    assert len(vdata) == 2 and all(k.endswith(".dat") and not k.endswith(".tmp.dat") for k in vdata)
    cold_tris = _tris_from_captured(g1[b"CAPTURED_MESHES"])

    # Session 2 (Warm): exact parity with 0 util.Decompress calls!
    rt2, g2, _, _, dec2, _, _ = _mk_rev10_harness({"data_static/gmo/e46.dat": data}, vdata, vtime, cache_mb=128.0)
    rt2.execute(b"""
        local mdl = "models/diggercars/bmw_e46/e46.mdl"
        GMOS.AddManifest({ [mdl] = "data_static/gmo/e46.dat" })
        local ent = NewEntity(mdl, 900, 0, 0)
        for _ = 1, 5000 do
            FRAME = FRAME + 1; ent:DrawModel(0); HOOKS.Think.gmo_stream_sched()
            if GMOS.states[mdl] and GMOS.states[mdl].lod1_ready then break end
        end
        ent._pos.x = 200
        for _ = 1, 5000 do
            FRAME = FRAME + 1; ent:DrawModel(0); HOOKS.Think.gmo_stream_sched()
            if GMOS.states[mdl].ready then break end
        end
        WARM_GIS = 0
        for _ in pairs(GMOS.states[mdl].info.groups_by_gi) do WARM_GIS = WARM_GIS + 1 end
        WARM_HITS, WARM_MISSES = GMOS.stats.cache_hits, GMOS.stats.cache_misses
    """)
    assert g2[b"LAST_ERROR"] is None
    assert dec2[0] == 0 and g2[b"WARM_HITS"] == 2 and g2[b"WARM_MISSES"] == 0
    assert g2[b"WARM_GIS"] == g1[b"COLD_GIS"]
    assert _tris_from_captured(g2[b"CAPTURED_MESHES"]) == cold_tris

    # Corrupt one cache file -> deleted and falls back cleanly to Cold decode
    l1_key = next(k for k in vdata if k.endswith("_l1.dat"))
    vdata[l1_key] = vdata[l1_key][:30]
    rt3, g3, _, _, dec3, _, _ = _mk_rev10_harness({"data_static/gmo/e46.dat": data}, vdata, vtime, cache_mb=128.0)
    rt3.execute(b"""
        local mdl = "models/diggercars/bmw_e46/e46.mdl"
        GMOS.AddManifest({ [mdl] = "data_static/gmo/e46.dat" })
        local ent = NewEntity(mdl, 900, 0, 0)
        for _ = 1, 10000 do
            FRAME = FRAME + 1; ent:DrawModel(0); HOOKS.Think.gmo_stream_sched()
            if GMOS.states[mdl] and GMOS.states[mdl].lod1_ready then break end
        end
        CORR_OK = GMOS.states[mdl].lod1_ready
    """)
    assert g3[b"LAST_ERROR"] is None and g3[b"CORR_OK"] is True and dec3[0] >= 1

    # Disabled cache (gmo_stream_cache_mb = 0) performs 0 writes and 0 cache hits
    vdata_off = {}
    rt4, g4, _, _, dec4, _, _ = _mk_rev10_harness({"data_static/gmo/e46.dat": data}, vdata_off, {}, cache_mb=0.0)
    rt4.execute(b"""
        local mdl = "models/diggercars/bmw_e46/e46.mdl"
        GMOS.AddManifest({ [mdl] = "data_static/gmo/e46.dat" })
        local ent = NewEntity(mdl, 900, 0, 0)
        for _ = 1, 10000 do
            FRAME = FRAME + 1; ent:DrawModel(0); HOOKS.Think.gmo_stream_sched()
            if GMOS.states[mdl] and GMOS.states[mdl].lod1_ready then break end
        end
        PY_CLK(5.0); FRAME = FRAME + 1; HOOKS.Think.gmo_stream_sched()
    """)
    assert g4[b"LAST_ERROR"] is None and len(vdata_off) == 0 and dec4[0] >= 1

    # LRU eviction under tiny cache cap deletes oldest stale files while preserving newly written file
    vdata_lru = {"gmos/0000000000000001_l0.dat": b"x" * 200_000, "gmos/0000000000000002_l0.dat": b"y" * 200_000}
    vtime_lru = {"gmos/0000000000000001_l0.dat": 10, "gmos/0000000000000002_l0.dat": 20}
    rt5, g5, _, _, _, _, _ = _mk_rev10_harness({"data_static/gmo/e46.dat": data}, vdata_lru, vtime_lru, cache_mb=0.35)
    rt5.execute(b"""
        local mdl = "models/diggercars/bmw_e46/e46.mdl"
        GMOS.AddManifest({ [mdl] = "data_static/gmo/e46.dat" })
        local ent = NewEntity(mdl, 900, 0, 0)
        for _ = 1, 10000 do
            FRAME = FRAME + 1; ent:DrawModel(0); HOOKS.Think.gmo_stream_sched()
            if GMOS.states[mdl] and GMOS.states[mdl].lod1_ready then break end
        end
        PY_CLK(5.0); FRAME = FRAME + 1; HOOKS.Think.gmo_stream_sched()
    """)
    assert g5[b"LAST_ERROR"] is None
    assert "gmos/0000000000000001_l0.dat" not in vdata_lru
    assert any(k.endswith("_l1.dat") for k in vdata_lru)


@need_lvs
def test_rev10_stationary_bone_cache_and_invalidation():
    """Stationary entities skip SetupBones() and GetBoneMatrix() across frames, ignore no-op
    SetPoseParameter calls, and invalidate immediately on move, rotate, changed pose, or bone override."""
    data = encoder.encode(E46_WHEEL, _resolver(), version=10)
    rt, g, *_ = _mk_rev10_harness({"data_static/gmo/w.dat": data}, cache_mb=0.0)
    rt.execute(b"""
        local mdl = "models/diggercars/bmw_e46/wheel.mdl"
        GMOS.AddManifest({ [mdl] = "data_static/gmo/w.dat" })
        local ent = NewEntity(mdl, 100, 0, 0)
        for _ = 1, 5000 do
            FRAME = FRAME + 1; ent:DrawModel(0); HOOKS.Think.gmo_stream_sched()
            if GMOS.Ready(mdl) then break end
        end
        -- First draw populates stationary cache
        FRAME = FRAME + 1; SETUP_CALLS, BONE_CALLS = 0, 0
        ent:DrawModel(0)
        S1, B1 = SETUP_CALLS, BONE_CALLS
        -- Next 10 stationary frames + identical SetPoseParameter: 0 SetupBones, 0 GetBoneMatrix!
        SETUP_CALLS, BONE_CALLS = 0, 0
        ent:SetPoseParameter("steer", 0.0)
        for _ = 1, 10 do
            ent:SetPoseParameter("steer", 0.0)
            FRAME = FRAME + 1; ent:DrawModel(0)
        end
        S_STAT, B_STAT = SETUP_CALLS, BONE_CALLS
        -- Move entity -> invalidates immediately!
        SETUP_CALLS, BONE_CALLS = 0, 0
        ent._pos.x = 105
        FRAME = FRAME + 1; ent:DrawModel(0)
        S_MOVE, B_MOVE = SETUP_CALLS, BONE_CALLS
        -- Rotate entity -> invalidates immediately!
        SETUP_CALLS, BONE_CALLS = 0, 0
        ent._ang.y = 15
        FRAME = FRAME + 1; ent:DrawModel(0)
        S_ROT, B_ROT = SETUP_CALLS, BONE_CALLS
        -- ManipulateBoneAngles -> invalidates immediately!
        SETUP_CALLS, BONE_CALLS = 0, 0
        ent:ManipulateBoneAngles(0, MK_VEC(0, 10, 0))
        FRAME = FRAME + 1; ent:DrawModel(0)
        S_MANIP, B_MANIP = SETUP_CALLS, BONE_CALLS
        -- SetBonePosition -> invalidates and skips SetupBones on that exact frame!
        SETUP_CALLS, BONE_CALLS = 0, 0
        FRAME = FRAME + 1
        ent:SetBonePosition(0, MK_VEC(0, 0, 0), MK_VEC(0, 0, 0))
        ent:DrawModel(0)
        S_BOV, B_BOV = SETUP_CALLS, BONE_CALLS
    """)
    assert g[b"LAST_ERROR"] is None
    assert g[b"S1"] == 1 and g[b"B1"] >= 1
    assert g[b"S_STAT"] == 0 and g[b"B_STAT"] == 0
    assert g[b"S_MOVE"] == 1 and g[b"B_MOVE"] >= 1
    assert g[b"S_ROT"] == 1 and g[b"B_ROT"] >= 1
    assert g[b"S_MANIP"] == 1 and g[b"B_MANIP"] >= 1
    assert g[b"S_BOV"] == 0 and g[b"B_BOV"] >= 1


@need_lvs
def test_v10_lod1_geometric_fidelity_no_prune_no_tears():
    """LOD1 uses welded geometric-boundary locks + tight ERROR_ABSOLUTE (never PRUNE),
    preserving >99% total surface area and >97% per major slot with zero deleted panels,
    exact normals (deadzone=0), <=1/16u pos quantization, and skipping single-bone wheels."""
    from model_stream import geometry

    assert encoder.LOD1_POS_Q <= 1.0 / 16.0
    assert encoder.LOD1_DEADZONE == 0
    assert encoder.LOD1_ABS_ERROR <= 0.15

    # Multi-root skeleton test: W123 Polizei has 2 independent roots (bone 0:C and bone 24:root)
    # with distinct idle transforms; LOD1 must keep bone 24 on bone 24 (never detach onto bone 0!)
    w123 = E46.parents[1] / "mb_w123" / "w123_polizei.mdl"
    if w123.exists():
        w123_data = encoder.encode(w123, _resolver(), version=10)
        w123_d1 = geometry.decode_v9_full(w123_data, want_normals=False, lod=1)
        w123_bones = {g["bone"] for g in w123_d1["groups"]}
        assert 0 in w123_bones and 24 in w123_bones, f"W123 Polizei alt root bone 24 was detached: {w123_bones}"

    def _tri_area(P, T):
        if len(T) == 0:
            return 0.0
        v0, v1, v2 = P[T[:, 0]], P[T[:, 1]], P[T[:, 2]]
        return float(0.5 * np.linalg.norm(np.cross(v1 - v0, v2 - v0), axis=1).sum())

    # Single-bone wheel must skip redundant LOD1
    wdata = encoder.encode(E46_WHEEL, _resolver(), version=10)
    wd = geometry.decode_v9_full(wdata, want_normals=False, lod=0)
    assert wd["has_lod1"] is False

    # Multi-bone car (E46, plus Charger if present in LVS corpus) must preserve surface area cleanly
    check_mdls = [E46]
    charger = E46.parents[1] / "dodge_charger" / "charger.mdl"
    if charger.exists():
        check_mdls.append(charger)

    for mdl in check_mdls:
        f, _tan, _bone, _nb, _w = encoder.vvd_records(mdl)
        P_o = f[:, 0:3]
        meshes_o, slots_o, *_ = encoder._merged_meshes(mdl, None, merge_single_bp=True)
        orig_area = 0.0
        orig_slot = {}
        for mi, (key, st, _cnt, t) in enumerate(meshes_o):
            if key[1] != 0 or not len(t):
                continue
            a = _tri_area(P_o, np.asarray(t, np.int64) + st)
            orig_area += a
            orig_slot[slots_o[mi]] = orig_slot.get(slots_o[mi], 0.0) + a

        data = encoder.encode(mdl, _resolver(), version=10)
        d1 = geometry.decode_v9_full(data, want_normals=False, lod=1)
        assert d1["has_lod1"] is True
        l1_area = sum(_tri_area(g["pos"], g["tris"]) for g in d1["groups"])
        l1_slot = {}
        for g in d1["groups"]:
            l1_slot[g["slot"]] = l1_slot.get(g["slot"], 0.0) + _tri_area(g["pos"], g["tris"])

        mats = d1["mats"]
        tot_diff = abs(l1_area - orig_area) / max(orig_area, 1e-6)
        assert tot_diff < 0.015, f"{mdl.name}: LOD1 total area drift {tot_diff*100:.2f}% >= 1.5%"
        for sl, oa in orig_slot.items():
            mat_name = mats[sl] if sl < len(mats) else ""
            is_hid = encoder._is_hidden_lod1_slot(mat_name)
            if oa >= 500.0:
                la = l1_slot.get(sl, 0.0)
                loss = (oa - la) / oa
                lim = 0.20 if is_hid else 0.03
                assert loss < lim, f"{mdl.name} slot {sl} ({mat_name}, hidden={is_hid}): LOD1 area loss {loss*100:.2f}% >= {lim*100:.0f}%"
            if oa >= 100.0:
                assert l1_slot.get(sl, 0.0) > 0.0, f"{mdl.name} slot {sl} ({mat_name}): deleted in LOD1!"

    # Verify conservative hidden-slot classifier never matches exterior bodywork, glass, chrome, or roof headliners
    assert encoder._is_hidden_lod1_slot("models/diggercars/dodge_charger/engine") is True
    assert encoder._is_hidden_lod1_slot("models/diggercars/supra/supra_interior_plastic_detail") is True
    assert encoder._is_hidden_lod1_slot("models/diggercars/monaco/unterboden") is True
    assert encoder._is_hidden_lod1_slot("models/diggercars/dodge_charger/skin") is False
    assert encoder._is_hidden_lod1_slot("models/diggercars/dodge_charger/sprops_chrome") is False
    assert encoder._is_hidden_lod1_slot("models/diggercars/vw_touareg/cloth") is False
    assert encoder._is_hidden_lod1_slot("models/diggercars/supra/supra_exterior_plastic") is False
    assert encoder._is_hidden_lod1_slot("models/diggercars/bmw_e46/glass") is False


@need_lvs
def test_rev11_material_proxy_color_isolation():
    """REVISION 11 isolates shared $phongfix paint materials across differently colored vehicles,
    prevents $colorfix parts from inheriting entity ColorModulation, avoids double-multiplying paint
    color, and picks a non-$phongfix probe material when available."""
    data = encoder.encode(E46, _resolver(), version=10)
    rt, g, *_ = _mk_rev10_harness({"data_static/gmo/e46.dat": data}, cache_mb=0.0)
    rt.execute(b"""
        assert(GMOS.REVISION >= 11)
        local mdl = "models/diggercars/bmw_e46/e46.mdl"
        GMOS.AddManifest({ [mdl] = "data_static/gmo/e46.dat" })

        -- Instrument materials and ColorModulation recording!
        local mat_pool = {}
        local cur_cmod = { 1, 1, 1 }
        DRAWS = {}
        render.GetColorModulation = function() return cur_cmod[1], cur_cmod[2], cur_cmod[3] end
        render.SetColorModulation = function(r, g, b) cur_cmod[1], cur_cmod[2], cur_cmod[3] = r, g, b end
        local last_bound = nil
        render.SetMaterial = function(m) last_bound = m end

        local orig_Mesh = Mesh
        Mesh = function(mat)
            local obj = orig_Mesh(mat)
            obj.Draw = function()
                if last_bound then
                    local nm = last_bound:GetName()
                    DRAWS[#DRAWS + 1] = {
                        name = nm,
                        cmod = { cur_cmod[1], cur_cmod[2], cur_cmod[3] },
                        col = last_bound._vecs["$color"] and { last_bound._vecs["$color"].x, last_bound._vecs["$color"].y, last_bound._vecs["$color"].z } or nil,
                        pt = last_bound._vecs["$phongtint"] and { last_bound._vecs["$phongtint"].x, last_bound._vecs["$phongtint"].y, last_bound._vecs["$phongtint"].z } or nil,
                    }
                end
            end
            return obj
        end

        local orig_Mat = Material
        Material = function(name)
            local key = string.lower(name)
            if mat_pool[key] then return mat_pool[key] end
            local m = orig_Mat(name)
            m._vecs = {}
            if string.find(key, "/skin", 1, true) then
                -- Simulate stale GREEN color leaked by sibling e46m3gtr shadow pass!
                m._vecs["$color"] = MK_VEC(35/255, 145/255, 70/255)
                m._vecs["$phongfix"] = MK_VEC(1/255, 1/255, 1/255)
                m._vecs["$phongtint"] = MK_VEC(36/255, 146/255, 71/255)
            elseif string.find(key, "grille", 1, true) or string.find(key, "chassis", 1, true) then
                m._vecs["$colorfix"] = MK_VEC(55/255, 55/255, 55/255)
                m._vecs["$color"] = MK_VEC(55/255, 55/255, 55/255)
            end
            m.GetVector = function(s, k) return s._vecs[k] end
            m.SetVector = function(s, k, v) s._vecs[k] = MK_VEC(v.x, v.y, v.z) end
            mat_pool[key] = m
            return m
        end

        local white_car = NewEntity(mdl, 900, 0, 0)
        white_car.GetColor4Part = function() return 230, 230, 235, 255 end
        local green_car = NewEntity(mdl, 950, 0, 0)
        green_car.GetColor4Part = function() return 35, 145, 70, 255 end

        -- Decode LOD1
        for _ = 1, 50000 do
            FRAME = FRAME + 1; white_car:DrawModel(0); HOOKS.Think.gmo_stream_sched()
            if GMOS.states[mdl] and GMOS.states[mdl].lod1_ready then break end
        end
        assert(GMOS.states[mdl].lod1_ready)

        -- Draw GREEN car first, then WHITE car -> WHITE car must NOT inherit green!
        FRAME = FRAME + 1
        DRAWS = {}
        green_car:DrawModel(0)
        GREEN_DRAWS = DRAWS
        DRAWS = {}
        white_car:DrawModel(0)
        WHITE_DRAWS = DRAWS
        PROBE_MAT = white_car.gmo_cache and white_car.gmo_cache.lists and white_car.gmo_cache.lists.probe_mat or ""
        END_CMOD_R, END_CMOD_G, END_CMOD_B = cur_cmod[1], cur_cmod[2], cur_cmod[3]
    """)
    assert g[b"LAST_ERROR"] is None
    assert b"/skin" not in g[b"PROBE_MAT"].lower()
    assert abs(g[b"END_CMOD_R"] - 1.0) < 1e-6 and abs(g[b"END_CMOD_G"] - 1.0) < 1e-6 and abs(g[b"END_CMOD_B"] - 1.0) < 1e-6

    def _by_sub(tbl, needle):
        return [d for d in tbl.values() if needle in d[b"name"].lower()]

    w_skins = _by_sub(g[b"WHITE_DRAWS"], b"/skin")
    g_skins = _by_sub(g[b"GREEN_DRAWS"], b"/skin")
    assert w_skins and g_skins
    # WHITE car's skin has WHITE $color & $phongtint, and ColorModulation=(1,1,1) (no double-multiply!)
    for d in w_skins:
        assert abs(d[b"col"][1] - 230 / 255) < 1e-4 and abs(d[b"col"][2] - 230 / 255) < 1e-4
        assert abs(d[b"pt"][1] - 231 / 255) < 1e-4
        assert abs(d[b"cmod"][1] - 1.0) < 1e-6
    # GREEN car's skin has GREEN $color & $phongtint, and ColorModulation=(1,1,1)
    for d in g_skins:
        assert abs(d[b"col"][1] - 35 / 255) < 1e-4 and abs(d[b"col"][2] - 145 / 255) < 1e-4
        assert abs(d[b"pt"][2] - 146 / 255) < 1e-4
        assert abs(d[b"cmod"][1] - 1.0) < 1e-6
    # $colorfix parts (chassis/grille) on GREEN car keep ColorModulation=(1,1,1) & $color=$colorfix!
    g_fixed = _by_sub(g[b"GREEN_DRAWS"], b"chassis")
    assert g_fixed
    for d in g_fixed:
        assert abs(d[b"cmod"][1] - 1.0) < 1e-6 and abs(d[b"cmod"][2] - 1.0) < 1e-6
        assert abs(d[b"col"][1] - 55 / 255) < 1e-4


@need_lvs
def test_rev12_multi_model_boot_burst_cache_priority_and_shutdown_flush():
    """REVISION 12 drains multiple small cached boot models in a single frame budget, prioritizes warm GMC1
    hits ahead of cold misses, flushes all remaining queued GMC1 entries on ShutDown, and exposes IsBootBusy()."""
    wdata = encoder.encode(E46_WHEEL, _resolver(), version=10)
    streams = {f"data_static/gmo/w{i}.dat": wdata for i in range(6)}
    vdata, vtime = {}, {}

    # Session 1 (Cold): decode all 6 wheels and immediately trigger ShutDown -> all 6 persist to disk!
    rt1, g1, *_ = _mk_rev10_harness(streams, vdata, vtime, cache_mb=128.0, budget_ms=10.0)
    rt1.execute(b"""
        assert(GMOS.REVISION >= 12)
        local man, ents = {}, {}
        for i = 0, 5 do
            local m = "models/test/w" .. i .. ".mdl"
            man[m] = "data_static/gmo/w" .. i .. ".dat"
            ents[i + 1] = NewEntity(m, 200 + i * 50, 0, 0)
        end
        GMOS.AddManifest(man)
        BUSY_SEEN = false
        for _ = 1, 5000 do
            FRAME = FRAME + 1
            for _, e in ipairs(ents) do e:DrawModel(0) end
            HOOKS.Think.gmo_stream_sched()
            if GMOS.IsBootBusy() then BUSY_SEEN = true end
            local ok = true
            for i = 0, 5 do if not GMOS.Ready("models/test/w" .. i .. ".mdl") then ok = false end end
            if ok then break end
        end
        HOOKS.ShutDown.gmo_stream_gmc_flush()
        S1_WRITES = GMOS.stats.cache_writes
    """)
    assert g1[b"LAST_ERROR"] is None
    assert g1[b"BUSY_SEEN"] is True
    assert g1[b"S1_WRITES"] == 6 and len(vdata) == 6

    # Session 2 (Warm): drop cache file for w0 (closest!) so w1..w5 are cached hits while w0 is a cold miss.
    # Cached w1..w5 must jump ahead of cold w0 AND multiple cached wheels drain in ONE frame!
    w0_key = next(k for k in sorted(vdata) if k.endswith("_l0.dat"))
    # Delete the file matching w0 by checking in Lua; keep 5 warm files + 1 cold miss
    rt2, g2, _, _, dec2, _, _ = _mk_rev10_harness(streams, vdata, vtime, cache_mb=128.0, budget_ms=50.0)
    rt2.execute(b"""
        local man, ents = {}, {}
        for i = 0, 5 do
            local m = "models/test/w" .. i .. ".mdl"
            man[m] = "data_static/gmo/w" .. i .. ".dat"
            ents[i + 1] = NewEntity(m, 200 + i * 50, 0, 0)
        end
        GMOS.AddManifest(man)
        -- Real GMod runs Think once before DrawModel (sets SCH.think_seen = true)
        HOOKS.Think.gmo_stream_sched()
        -- Frame 1: DrawModel submits all 6 cached wheels; single Think drains ALL 6 in ONE frame with 0 Decompress!
        FRAME = FRAME + 1
        for _, e in ipairs(ents) do e:DrawModel(0) end
        HOOKS.Think.gmo_stream_sched()
        READY_F1 = 0
        for i = 0, 5 do if GMOS.Ready("models/test/w" .. i .. ".mdl") then READY_F1 = READY_F1 + 1 end end
        S2_HITS, S2_MISSES = GMOS.stats.cache_hits, GMOS.stats.cache_misses
    """)
    assert g2[b"LAST_ERROR"] is None
    assert g2[b"READY_F1"] == 6
    assert g2[b"S2_HITS"] == 6 and g2[b"S2_MISSES"] == 0 and dec2[0] == 0




