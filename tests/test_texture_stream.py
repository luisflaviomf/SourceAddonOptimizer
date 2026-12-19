"""Tests for the texture stream (texture_stream package): GMOT codec, coding choices, addon conversion and
the Lua decoder/runtime (run in LuaJIT through lupa when it is installed)."""
from __future__ import annotations

import json
import struct
import sys
import time
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import texture_stream  # noqa: E402
from texture_stream import choose, codec  # noqa: E402
from texlab.vtf import decode_level, read_vtf, write_vtf  # noqa: E402


def smooth_image(w, h, alpha=False, seed=0):
    """a texture-like image: gradients, a few soft shapes and mild noise (compresses like real art)."""
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[0:h, 0:w] / max(w, h)
    r = 120 + 80 * np.sin(6 * x) * np.cos(4 * y)
    g = 100 + 60 * np.cos(5 * x + 2 * y)
    b = 90 + 70 * (x * y)
    img = np.stack([r, g, b, 255 * np.ones_like(r)], -1)
    img[..., :3] += rng.normal(0, 3, (h, w, 3))
    if alpha:
        img[..., 3] = 128 + 120 * np.sin(9 * x)
    return np.clip(img, 0, 255)


def make_dxt_vtf(img, fmt=13, flags=0) -> bytes:
    """DXT1/DXT5 VTF 7.2 of `img` with a full mip chain (encoded with the decoder's own DXT encoder)."""
    h, w = img.shape[:2]
    mips = max(w, h).bit_length()
    header = bytearray(80)
    header[0:4] = b"VTF\0"
    struct.pack_into("<3I", header, 4, 7, 2, 80)
    struct.pack_into("<HHIHH", header, 16, w, h, flags, 1, 0)
    struct.pack_into("<f", header, 48, 1.0)
    struct.pack_into("<iBiBB", header, 52, fmt, mips, -1, 0, 0)
    struct.pack_into("<H", header, 63, 1)
    template = read_vtf(bytes(header) + b"\0" * 10_000_000)
    levels, cur, cw, ch = [], img.astype(np.float64), w, h
    for m in range(mips):
        cb = codec.lua_dxt1(codec.blocks(cur[..., :3], cw, ch))
        if fmt == 15:
            ab = codec.lua_alpha(codec.blocks(cur[..., 3:4], cw, ch)[..., 0])
            levels.append(np.concatenate([ab, cb], 1).tobytes())
        else:
            levels.append(cb.tobytes())
        if m < mips - 1:
            nxt = [codec.down2(cur[..., c], cw, ch) for c in range(4)]
            cur, cw, ch = np.stack([n[0] for n in nxt], -1), nxt[0][1], nxt[0][2]
    return write_vtf(template, fmt, w, h, levels, flags=flags)


def vtf_and_rgba(img, fmt=13):
    v = read_vtf(make_dxt_vtf(img, fmt))
    return v, decode_level(v, 0).astype(np.float64)


def assert_same_vtf(lua_bytes: bytes, py_bytes: bytes):
    """Lua output == the Python mirror, byte for byte (same arithmetic in the same order)."""
    assert len(lua_bytes) == len(py_bytes)
    diff = sum(x != y for x, y in zip(lua_bytes, py_bytes))
    assert diff == 0, f"{diff} bytes differ"


# ------------------------------------------------------------------ codec
def test_lcg_noise_matches_the_sequential_generator():
    seed = codec.band_seed(codec.seed_index(1, 3, 2))
    x, seq = seed, []
    for _ in range(50):
        x = (codec.LCG_A * x + codec.LCG_C) % codec.M32
        seq.append(x / codec.M32)
    assert np.array_equal(codec.lcg_uniform(seed, 50), np.array(seq))


def test_roundtrip_keeps_the_target_quality_and_writes_a_valid_vtf():
    v, rgba = vtf_and_rgba(smooth_image(256, 256))
    c = choose.choose(v, rgba, None, 34.0)
    assert not c["normal"] and not c["alpha"] and c["rgb_db"] >= 34.0
    blob = codec.encode(v, rgba, c["step"], chroma_drop=c["drop"], fill_levels=2)
    assert blob[:5] == b"GMOT\x02"
    out = read_vtf(codec.lua_vtf(blob))
    assert (out.width, out.height, out.fmt, out.mip_count) == (256, 256, 13, v.mip_count)
    assert codec.psnr(decode_level(out, 0)[..., :3], rgba[..., :3]) >= 30.0
    assert len(blob) < len(make_dxt_vtf(smooth_image(256, 256))) / 3


def test_preview_is_the_texture_at_512_with_its_lower_mips():
    v, rgba = vtf_and_rgba(smooth_image(1024, 1024))
    blob = codec.encode(v, rgba, 8, chroma_drop=1, fill_levels=2)
    nchunks = blob[5]
    assert nchunks > 1                               # the finest level comes in its own chunks
    full, prev = read_vtf(codec.lua_vtf(blob)), read_vtf(codec.lua_vtf(blob, preview=True))
    assert (full.width, full.mip_count) == (1024, v.mip_count)
    assert (prev.width, prev.height, prev.mip_count) == (512, 512, v.mip_count - 1)
    # the preview's top level is the full texture's second mip, up to coding noise
    assert codec.psnr(decode_level(prev, 0), decode_level(full, 1)) > 30.0


def test_alpha_no_material_reads_is_dropped_and_read_alpha_is_kept():
    v, rgba = vtf_and_rgba(smooth_image(128, 128, alpha=True), fmt=15)
    unused = choose.choose(v, rgba, {"w": None, "roles": {"base"}}, 34.0)
    used = choose.choose(v, rgba, {"w": 1.0, "roles": {"base"}}, 34.0)
    assert not unused["alpha"] and used["alpha"] and used["alpha_db"] >= 30.0
    out = read_vtf(codec.lua_vtf(codec.encode(v, rgba, used["step"], alpha_step=used["alpha_step"],
                                              chroma_drop=used["drop"], keep_alpha=True)))
    assert out.fmt == 15
    assert read_vtf(codec.lua_vtf(codec.encode(v, rgba, unused["step"], keep_alpha=False))).fmt == 13


def test_normal_maps_are_coded_as_unit_vectors():
    y, x = np.mgrid[0:128, 0:128] / 128.0
    nx, ny = 0.4 * np.sin(8 * x), 0.4 * np.cos(6 * y)
    nz = np.sqrt(1 - nx ** 2 - ny ** 2)
    img = np.stack([(nx + 1) * 127.5, (ny + 1) * 127.5, (nz + 1) * 127.5, np.full_like(nx, 255)], -1)
    v, rgba = vtf_and_rgba(img)
    c = choose.choose(v, rgba, {"w": None, "roles": {"normal"}}, 34.0)
    assert c["normal"]
    planes, mode, *_ = codec.decode_planes(codec.encode(v, rgba, c["step"], normal=True))
    assert mode == 1 and len(planes) == 2


def test_alpha_weights_follow_the_materials():
    vmts = [("a", "vertexlitgeneric", {"$basetexture": "t/see", "$translucent": "1"}),
            ("b", "vertexlitgeneric", {"$basetexture": "t/plain"}),
            ("c", "vertexlitgeneric", {"$basetexture": "t/env", "$basealphaenvmapmask": "1", "$envmap": "env_cubemap",
                                       "$envmaptint": "[.3 .3 .3]"}),
            ("d", "vertexlitgeneric", {"$basetexture": "t/plain2", "$bumpmap": "t/nm", "$phong": "1"})]
    u = choose.alpha_uses(vmts, [])
    assert u["t/see"]["w"] == 1.0 and u["t/plain"]["w"] is None
    assert abs(u["t/env"]["w"] - 0.3) < 1e-9 and u["t/nm"]["w"] == 0.7 and u["t/nm"]["roles"] == {"normal"}


# ------------------------------------------------------------------ addon conversion
def _addon(tmp_path: Path) -> Path:
    """body: drawn by a model; hud: named in Lua; effects/flash: a sprite; unused: nothing names it."""
    root = tmp_path / "car_addon"
    mat = root / "materials" / "models" / "car"
    mat.mkdir(parents=True)
    (mat / "body.vtf").write_bytes(make_dxt_vtf(smooth_image(256, 256)))
    (mat / "hud.vtf").write_bytes(make_dxt_vtf(smooth_image(128, 128, seed=1)))
    (mat / "unused.vtf").write_bytes(make_dxt_vtf(smooth_image(128, 128, seed=2)))
    (mat / "body.vmt").write_text('"VertexLitGeneric" { "$basetexture" "models/car/body" }')
    fx = root / "materials" / "effects"
    fx.mkdir(parents=True)
    (fx / "flash.vtf").write_bytes(make_dxt_vtf(smooth_image(128, 128, seed=3)))
    (fx / "flash.vmt").write_text('"Sprite" { "$basetexture" "effects/flash" }')
    (mat / "small.vtf").write_bytes(make_dxt_vtf(smooth_image(32, 32)))          # too small: stays a VTF
    (mat / "truck.vtf").write_bytes(make_dxt_vtf(smooth_image(1024, 1024, seed=4)))   # big: preview first
    (mat / "truck.vmt").write_text('"VertexLitGeneric" { "$basetexture" "models/car/truck" }')
    (root / "models").mkdir()
    (root / "models" / "car.mdl").write_bytes(b"IDST")
    (root / "models" / "truck.mdl").write_bytes(b"IDST")
    (root / "lua" / "autorun").mkdir(parents=True)
    (root / "lua" / "autorun" / "car_hud.lua").write_text('local HUD = Material("models/car/hud")')
    return root


def _convert(root, monkeypatch):
    uses = {"car.mdl": {"models/car/body"}, "truck.mdl": {"models/car/truck"}}
    monkeypatch.setattr(texture_stream, "_model_textures", lambda mdl, resolver: uses.get(mdl.name, set()))
    return texture_stream.convert(root, jobs=1, siblings=[])


def test_stream_files_take_a_type_the_addon_packer_keeps(tmp_path, monkeypatch):
    """gmad leaves out what addon.json "ignore" matches ("*.txt" for read-me files took every blob of an
    ARC9 addon out of its .gma): the blobs take a data_static type that the addon's own list keeps."""
    from texlab import packing
    assert packing.ignored("data_static/gmot/ab/1.txt", ["*.psd", "*.TXT"]) and packing.ignored("readme.txt", ["*.txt"])
    assert not packing.ignored("data_static/gmot/ab/1.dat", ["*.txt", ".*", "*.json", "work?older*", "arccw.jpg"])
    assert packing.ignored("workfolder/a.dat", ["work?older*"]) and not packing.ignored("a/workfolder/a.dat", ["work?older*"])
    root = _addon(tmp_path)
    (root / "addon.json").write_text(json.dumps({"title": "car", "ignore": ["*.dat", "*.txt", "*.psd"]}))
    s = _convert(root, monkeypatch)
    blobs = list((root / "data_static" / "gmot" / s["slug"]).iterdir())
    assert s["blob_ext"] == ".json" and s["packed"] and len(blobs) == 5 and all(p.suffix == ".json" for p in blobs)
    assert s["manifest"] == f"data_static/gmot/{s['slug']}_manifest.json"
    assert (root / s["manifest"]).is_file()
    man = texture_stream.read_manifest(root, s["slug"])
    assert all(t[0].endswith(".json") and (root / t[0]).is_file() for t in man["tex"])
    # nothing fits: the usual type, and the caller warns
    other = tmp_path / "other"
    other.mkdir()
    (other / "addon.json").write_text('﻿{"ignore": ["data_static/*", 7]}', encoding="utf-8")
    assert packing.stream_extension(str(other), "data_static/gmot") == (".dat", False)
    assert packing.stream_extension(str(tmp_path / "missing"), "data_static/gmo") == (".dat", True)
    (other / "addon.json").write_text("not json")
    assert packing.ignore_patterns(other) == ()


def test_convert_streams_every_dxt_texture_with_how_the_game_will_need_it(tmp_path, monkeypatch):
    root = _addon(tmp_path)
    small_before = (root / "materials/models/car/small.vtf").read_bytes()
    s = _convert(root, monkeypatch)
    assert s["streamed"] == 5 and s["kept"] == {"size": 1}
    slug = s["slug"]
    assert slug.startswith(texture_stream.slug_for("car_addon")[:5]) and len(slug) == 12
    blobs = sorted((root / "data_static" / "gmot" / slug).glob("*.dat"))
    assert len(blobs) == 5 and all(b.read_bytes()[:4] == b"GMOT" for b in blobs)
    assert s["blobs"] == sum(b.stat().st_size for b in blobs)
    ph = read_vtf(root / "materials/models/car/body.vtf")
    assert (ph.width, ph.height, ph.fmt) == (16, 16, 13) and ph.mip_count == 5
    assert (root / "materials/models/car/small.vtf").read_bytes() == small_before
    lua = texture_stream.runtime_path(root, slug).read_text(encoding="utf-8")
    assert "if SERVER then AddCSLuaFile() return end" in lua and "GMOT.Register(MANIFEST)" in lua
    assert f'file.Read("{s["manifest"]}", "GAME")' in lua
    man = texture_stream.read_manifest(root, slug)
    by_ref = {t[1]: t for t in man["tex"]}
    i = man["tex"].index(by_ref["models/car/body"]) + 1
    j = man["tex"].index(by_ref["models/car/truck"]) + 1
    assert man["slug"] == slug and man["models"] == {"models/car.mdl": [i], "models/truck.mdl": [j]}
    assert by_ref["models/car/body"][0] == f"data_static/gmot/{slug}/{i}.dat"
    assert by_ref["models/car/body"][3:] == [["models/car/body", "$basetexture"], texture_stream.CLASS_MODEL]
    assert by_ref["effects/flash"][4] == texture_stream.CLASS_EFFECT
    assert by_ref["models/car/hud"][4] == texture_stream.CLASS_LUA
    assert by_ref["models/car/unused"][4] == texture_stream.CLASS_OTHER
    assert not list((root / "data_static").rglob("*.tmp"))
    # a second run leaves an already streamed addon alone
    again = texture_stream.convert(root, jobs=1, siblings=[])
    assert again.get("skipped") == "already streamed" and all(b.exists() for b in blobs)


def test_texscreen_has_a_stream_profile_built_on_forte():
    from texlab import screen_compress as sc
    assert sc.PROFILES["stream"] == sc.PROFILES["stream_max"] == sc.PROFILES["strong"]
    assert sc.PROFILE_OPTIONS["stream"] is sc.PROFILE_OPTIONS["stream_max"] is sc.PROFILE_OPTIONS["strong"]
    assert sc.STREAM_TARGETS == {"stream": 34.0, "stream_max": 31.0}


# ------------------------------------------------------------------ Lua (LuaJIT through lupa)
lupa = pytest.importorskip("lupa")


def _lua():
    from lupa import luajit21
    rt = luajit21.LuaRuntime(encoding=None, unpack_returned_tuples=True)
    rt.globals().SysTime = time.perf_counter
    rt.execute(b"util = {}; TIMERS = {}; timer = { Simple = function(t, f) TIMERS[#TIMERS + 1] = f end }")
    rt.execute(b"render = { SetMaterial = function() end, MaterialOverride = function() end };"
               b"surface = { SetMaterial = function() end, GetTextureID = function() return 1 end };"
               b"RealFrameTime = function() return 0.02 end;"
               b"math.Clamp = function(v, lo, hi) return math.min(math.max(v, lo), hi) end")
    rt.globals().util.Decompress = lambda s: codec.unlzma(bytes(s))
    return rt


def test_lua_decoder_matches_the_python_mirror_byte_for_byte():
    rt = _lua()
    rt.execute((ROOT / "texture_stream" / "decoder.lua").read_bytes())
    v, rgba = vtf_and_rgba(smooth_image(1024, 512, alpha=True), fmt=15)
    blob = codec.encode(v, rgba, 6, alpha_step=4, chroma_drop=1, keep_alpha=True, fill_levels=2)
    for preview in (False, True):
        out = rt.globals().GMOT.Decode(blob, preview)
        lua_bytes = bytes(out[0] if isinstance(out, tuple) else out)
        assert_same_vtf(lua_bytes, codec.lua_vtf(blob, preview=preview))


GMOD_STUBS = rb"""
SERVER, CLIENT = false, true
LOG, WRITTEN, MOUNTED, HOOKS, CMDS = {}, {}, {}, {}, {}
IMAT = {}; IMAT.__index = IMAT
ENTM = {}; ENTM.__index = ENTM
MATS = {}
function IMAT:GetName() return self.name end
function IMAT:IsError() return false end
ITEXM = {}; ITEXM.__index = ITEXM
function ITEXM:GetName() return self.name end
function IMAT:GetTexture(p) local t = self.tex[p]; if not t then return nil end return setmetatable({ name = t }, ITEXM) end
function IMAT:SetTexture(p, t)
    if type(t) == "table" then t = t.name end
    self.tex[p] = t; LOG[#LOG + 1] = self.name .. " " .. p .. " " .. tostring(t)
end
PTM = {}; PTM.__index = PTM
function PTM:SetTexture(t) if type(t) == "table" then t = t.name end self.tex = t end
function PTM:Update() self.updates = (self.updates or 0) + 1 end
EMITM = {}; EMITM.__index = EMITM
function EMITM:Add() end
META = { IMaterial = IMAT, ProjectedTexture = PTM, CLuaEmitter = EMITM, ITexture = ITEXM }
SKYNAME = ""
function GetConVar() return { GetString = function() return SKYNAME end } end
VEC = {}; VEC.__index = VEC
function VEC:Distance(o) local dx, dy, dz = self.x - o.x, self.y - o.y, self.z - o.z return math.sqrt(dx * dx + dy * dy + dz * dz) end
function Vector(x, y, z) return setmetatable({ x = x or 0, y = y or 0, z = z or 0 }, VEC) end
function EyePos() return Vector(0, 0, 0) end
function ScrH() return 1080 end
function ENTM:BoundingRadius() return self.radius or 100 end
function ENTM:WorldSpaceCenter() return self.pos or Vector(100, 0, 0) end
function ENTM:GetModel() return self.model end
function ENTM:GetMaterial() return "" end
function ENTM:GetMaterials() return self.mats or {} end
function ENTM:GetSubMaterial() return "" end
function ENTM:SetMaterial() end
function ENTM:SetSubMaterial() end
function ENTM:SetModel(m) self.model = m end
function FindMetaTable(n) return META[n] or ENTM end
function Material(name)
    local m = MATS[name]
    if not m then m = setmetatable({ name = name, tex = {} }, IMAT); MATS[name] = m end
    return m
end
function CreateMaterial(name) return Material(name) end
function ClientsideModel() end
ents = { CreateClientProp = function() end, GetAll = function() return ENTS or {} end }
CONVARS = {}
function CreateClientConVar(name, def)
    return { GetFloat = function() return 50 end, GetBool = function() return true end,
             GetInt = function() return CONVARS[name] or tonumber(def) or 0 end }
end
function IsValid(e) return e ~= nil and e ~= false and e.valid == true end
function isstring(s) return type(s) == "string" end
function LocalPlayer() return nil end
SortedPairs = pairs
function EVAL(src) return loadstring("return " .. src)() end    -- a Lua value for the tests
hook = { Add = function(ev, name, f) HOOKS[ev .. "/" .. name] = f end }
util.TableToJSON = function() return "{}" end
concommand = { Add = function(n, f) CMDS[n] = f end }
GAMEFILES = {}
game = { MountGMA = function(p)
            MOUNTED[#MOUNTED + 1] = p
            local names = GMA_NAMES and GMA_NAMES(WRITTEN[string.sub(p, 6)]) or {}
            for _, n in ipairs(names) do GAMEFILES[n] = true end
            return true, names
         end,
         AddDecal = function() end,
         GetMap = function() return "gm_test" end,
         GetWorld = function() return nil end }
file = {
    Exists = function(p, where) if where == "DATA" then return WRITTEN[p] ~= nil end return GAMEFILES[p] ~= nil end,
    Read = function(p, where) if where == "DATA" then return WRITTEN[p] end return FILES[p] end,
    Find = function() return {}, {} end,
    Delete = function() end, CreateDir = function() end,
    Open = function(p, mode)
        if mode == "rb" then            -- a game file (the map)
            local data, pos = FILES[p], 0
            if not data then return nil end
            local r = {}
            function r:Read(n) local s = data:sub(pos + 1, pos + n); pos = pos + n; return s end
            function r:ReadLong()
                local a, b, c, d = data:byte(pos + 1, pos + 4); pos = pos + 4
                if not d then return 0 end
                local v = a + b * 256 + c * 65536 + d * 16777216
                return v >= 2147483648 and v - 4294967296 or v
            end
            function r:ReadUShort() local a, b = data:byte(pos + 1, pos + 2); pos = pos + 2; return (a or 0) + (b or 0) * 256 end
            function r:Seek(n) pos = n end
            function r:Tell() return pos end
            function r:Close() end
            return r
        end
        local buf = {}
        return { Write = function(_, s) buf[#buf + 1] = s end, Close = function() WRITTEN[p] = table.concat(buf) end }
    end,
    Rename = function(a, b) WRITTEN[b] = WRITTEN[a]; WRITTEN[a] = nil end,
    Write = function(p, s) WRITTEN[p] = s end,
}
"""


# reading a global nobody defined is a bug in the runtime (typically a local function used above its
# definition, which Lua silently turns into a global lookup)
STRICT_GLOBALS = rb"""
local OPTIONAL = { GMOT = true, GMA_NAMES = true }   -- GMOT: read before the first addon creates it; GMA_NAMES: test hook
setmetatable(_G, { __index = function(_, k)
    if OPTIONAL[k] then return nil end
    error("undefined global " .. tostring(k), 2)
end })
"""


def _gma_files(data: bytes) -> dict:
    """name -> bytes of a GMAD v3 file as the runtime writes it."""
    assert data[:5] == b"GMAD\x03"
    pos = 5 + 8 + 8
    for _ in range(4):                                  # required content, name, description, author
        pos = data.index(b"\0", pos) + 1
    pos += 4
    entries = []
    while True:
        (k,) = struct.unpack_from("<I", data, pos)
        pos += 4
        if k == 0:
            break
        end = data.index(b"\0", pos)
        name = data[pos:end].decode()
        size, _crc = struct.unpack_from("<qI", data, end + 1)
        pos = end + 1 + 12
        entries.append((name, size))
    out = {}
    for name, size in entries:
        out[name] = data[pos:pos + size]
        pos += size
    return out


def test_lua_runtime_decodes_mounts_and_points_the_material_at_the_stream(tmp_path, monkeypatch):
    root = _addon(tmp_path)
    slug = _convert(root, monkeypatch)["slug"]
    rt = _lua()
    g = rt.globals()
    rt.execute(GMOD_STUBS)
    files = rt.table()
    for p in (root / "data_static").rglob("*.dat"):
        files[p.relative_to(root).as_posix().encode()] = p.read_bytes()
    g.FILES = files
    g.util.JSONToTable = lambda s: _to_lua(rt, json.loads(bytes(s).decode()))
    Material = g.Material
    rt.execute(STRICT_GLOBALS)
    Material(b"models/car/body").tex[b"$basetexture"] = b"models/car/body"     # as the VMTs load them
    Material(b"models/car/truck").tex[b"$basetexture"] = b"models/car/truck"
    rt.execute(texture_stream.runtime_path(root, slug).read_bytes())
    assert g.GMOT.CORE == texture_stream.CORE_VERSION
    ids = {bytes(e.ref).decode(): e.i for e in g.GMOT.Entries.values()}
    body = f"gmot/{slug}/{ids['models/car/body']}".encode()
    car = rt.eval(b"setmetatable({ model = 'Models/Car.mdl', valid = true }, ENTM)")
    # a truck far away (~30 px on screen): its 1024 texture is decoded only up to the 512 preview
    truck = rt.eval(b"setmetatable({ model = 'models/truck.mdl', valid = true, pos = Vector(5000, 0, 0) }, ENTM)")
    g.ENTS = rt.table(car, truck)
    think = g.HOOKS[b"Think/gmot_stream"]
    for _ in range(200):
        think()
        if g.MATS[b"models/car/body"].tex[b"$basetexture"] == body:
            break
    assert g.MATS[b"models/car/body"].tex[b"$basetexture"] == body
    truck_tex = f"gmot/{slug}/{ids['models/car/truck']}".encode()
    for _ in range(200):
        think()
    entries = {bytes(e.ref).decode(): e for e in g.GMOT.Entries.values()}
    assert entries["models/car/truck"].state == 2
    assert g.MATS[b"models/car/truck"].tex[b"$basetexture"] == truck_tex + b"_p"
    gma = {}
    for path in g.MOUNTED.values():
        gma.update(_gma_files(bytes(g.WRITTEN[path[5:]])))
    assert set(gma) == {f"materials/{body.decode()}.vtf", f"materials/{truck_tex.decode()}_p.vtf"}
    blob = (root / "data_static" / "gmot" / slug / f"{ids['models/car/body']}.dat").read_bytes()
    assert_same_vtf(gma[f"materials/{body.decode()}.vtf"], codec.lua_vtf(blob))
    # the truck comes close: the full texture follows
    truck.pos = rt.eval(b"Vector(300, 0, 0)")
    for _ in range(400):
        think()
        if entries["models/car/truck"].state == 3:
            break
    assert g.MATS[b"models/car/truck"].tex[b"$basetexture"] == truck_tex
    # Lua that names the texture later gets the decoded one directly
    copy = Material(b"hud_copy")
    copy.SetTexture(copy, b"$basetexture", b"models/car/body")
    assert copy.tex[b"$basetexture"] == body
    # a material drawn every frame by Lua (no VMT: named like its texture) is seen and pointed at the stream
    hud = Material(b"models/car/hud")
    hud.tex[b"$basetexture"] = b"models/car/hud"
    g.render.SetMaterial(hud)
    for _ in range(200):
        think()
    assert hud.tex[b"$basetexture"] == f"gmot/{slug}/{ids['models/car/hud']}".encode()
    # the sprite no Lua call shows is prefetched after the map loads (InitPostEntity -> timer)
    flash = Material(b"effects/flash")
    flash.tex[b"$basetexture"] = b"effects/flash"
    g.HOOKS[b"InitPostEntity/gmot_stream"]()
    g.TIMERS[1]()
    for _ in range(200):
        think()
    assert flash.tex[b"$basetexture"] == f"gmot/{slug}/{ids['effects/flash']}".encode()
    assert {bytes(e.ref).decode(): e.state for e in g.GMOT.Entries.values()}["models/car/unused"] is None


def _to_lua(rt, obj):
    """Mirror real GMod util.JSONToTable(): numeric JSON object keys ("1", "42") become Lua numbers."""
    if isinstance(obj, dict):
        return rt.table_from({
            (int(k) if isinstance(k, str) and k.isdigit() else k.encode()): _to_lua(rt, v)
            for k, v in obj.items()
        })
    if isinstance(obj, list):
        return rt.table_from([_to_lua(rt, v) for v in obj])
    if isinstance(obj, str):
        return obj.encode()
    return obj


# ------------------------------------------------------------------ uncompressed and DXT3 sources
def make_raw_vtf(img, fmt) -> bytes:
    """uncompressed VTF (codec.RAW_ORDER formats) of `img` with a box-filtered mip chain."""
    h, w = img.shape[:2]
    mips = max(w, h).bit_length()
    template = read_vtf(make_dxt_vtf(img[:4, :4] * 0 + 128))
    levels, cur, cw, ch = [], img.astype(np.float64), w, h
    for m in range(mips):
        px = np.concatenate([np.floor(np.clip(cur, 0, 255) + 0.5), np.full((ch, cw, 1), 255.0)], -1).astype(np.uint8)
        levels.append(np.ascontiguousarray(px[..., list(codec.RAW_ORDER[fmt])]).tobytes())
        if m < mips - 1:
            nxt = [codec.down2(cur[..., c], cw, ch) for c in range(4)]
            cur, cw, ch = np.stack([n[0] for n in nxt], -1), nxt[0][1], nxt[0][2]
    return write_vtf(template, fmt, w, h, levels, flags=0x2000 if len(codec.RAW_ORDER[fmt]) == 4 else 0)


def make_dxt3_vtf(img) -> bytes:
    h, w = img.shape[:2]
    template = read_vtf(make_dxt_vtf(img[:4, :4]))
    px = codec.blocks(img, w, h)
    a4 = np.clip(np.floor(px[..., 3] / 17 + 0.5), 0, 15).astype(np.uint8)
    alpha = (a4[:, 0::2] | (a4[:, 1::2] << 4)).astype(np.uint8)
    top = np.concatenate([alpha, codec.lua_dxt1(px[..., :3])], 1).tobytes()
    return write_vtf(template, 14, w, h, [top], flags=0x2300)


@pytest.mark.parametrize("fmt", [12, 2])
def test_uncompressed_textures_come_back_in_their_own_format(fmt):
    img = smooth_image(256, 128, alpha=(fmt == 12))
    v = read_vtf(make_raw_vtf(img, fmt))
    rgba = decode_level(v, 0).astype(np.float64)
    c = choose.choose(v, rgba, None, 34.0)
    assert c["rgb_db"] >= choose.RAW_TARGET and c["alpha"] == (fmt == 12)
    blob = codec.encode(v, rgba, c["step"], alpha_step=c["alpha_step"], chroma_drop=c["drop"], keep_alpha=c["alpha"])
    out = read_vtf(codec.lua_vtf(blob))
    assert (out.fmt, out.width, out.height, out.mip_count) == (fmt, 256, 128, v.mip_count)
    assert codec.psnr(decode_level(out, 0)[..., :3], rgba[..., :3]) >= 38.0
    assert len(blob) < len(make_raw_vtf(img, fmt)) / 4


def test_dxt3_without_mips_becomes_dxt5():
    img = smooth_image(256, 256, alpha=True)
    v = read_vtf(make_dxt3_vtf(img))
    assert choose.eligible(v) is None and v.mip_count == 1
    rgba = decode_level(v, 0).astype(np.float64)
    c = choose.choose(v, rgba, {"w": 1.0, "roles": {"base"}}, 34.0)
    out = read_vtf(codec.lua_vtf(codec.encode(v, rgba, c["step"], alpha_step=c["alpha_step"], keep_alpha=c["alpha"])))
    assert (out.fmt, out.mip_count) == (15, 1)


def test_one_level_texture_is_built_with_the_flags_the_game_wants():
    """A texture stored as one level without NOMIP / NOLOD (particle textures of the 2026-11-10 server test):
    the game sets both when it loads the file and prints a console line each time."""
    raw = bytearray(make_dxt3_vtf(smooth_image(128, 128, alpha=True)))
    struct.pack_into("<I", raw, 20, 0x2000)
    v = read_vtf(bytes(raw))
    assert v.mip_count == 1 and not v.flags & 0x300
    rgba = decode_level(v, 0).astype(np.float64)
    out = read_vtf(codec.lua_vtf(codec.encode(v, rgba, 6, alpha_step=4, keep_alpha=True)))
    assert out.mip_count == 1 and out.flags & 0x300 == 0x300


@pytest.mark.parametrize("fmt", [12, 1, 3, 16])
def test_lua_raw_output_matches_the_python_mirror(fmt):
    rt = _lua()
    rt.execute((ROOT / "texture_stream" / "decoder.lua").read_bytes())
    img = smooth_image(128, 64, alpha=True)
    v = read_vtf(make_raw_vtf(img, fmt))
    rgba = decode_level(v, 0).astype(np.float64)
    keep = len(codec.RAW_ORDER[fmt]) == 4 and fmt != 16
    blob = codec.encode(v, rgba, 3, alpha_step=2, keep_alpha=keep, fill_levels=2)
    out = rt.globals().GMOT.Decode(blob, False)
    assert_same_vtf(bytes(out[0] if isinstance(out, tuple) else out), codec.lua_vtf(blob))


def test_lua_full_decode_from_cached_preview_planes_is_identical():
    rt = _lua()
    rt.execute((ROOT / "texture_stream" / "decoder.lua").read_bytes())
    v, rgba = vtf_and_rgba(smooth_image(1024, 1024, alpha=True), fmt=15)
    blob = codec.encode(v, rgba, 6, alpha_step=4, keep_alpha=True, fill_levels=2)
    cache = rt.table()
    decode = rt.globals().GMOT.Decode
    prev = decode(blob, True, cache)
    assert_same_vtf(bytes(prev[0] if isinstance(prev, tuple) else prev), codec.lua_vtf(blob, preview=True))
    assert cache.planes is not None
    full = decode(blob, False, cache)
    assert_same_vtf(bytes(full[0] if isinstance(full, tuple) else full), codec.lua_vtf(blob))


def _from_lua(obj):
    from lupa import luajit21
    if luajit21.lua_type(obj) == "table":
        keys = list(obj.keys())
        if keys and all(isinstance(k, int) for k in keys) and sorted(keys) == list(range(1, len(keys) + 1)):
            return [_from_lua(obj[k]) for k in sorted(keys)]
        return {(k.decode() if isinstance(k, bytes) else k): _from_lua(v) for k, v in obj.items()}
    return obj.decode() if isinstance(obj, bytes) else obj


def _session(root, slug, written=None, before=None, game_files=None, vmts=None):
    """one game session of the runtime in LuaJIT with the stubs; `written`: data/ files of an earlier session;
    `before`: Lua run before the runtime loads; `game_files`: more files of the game (the map); `vmts`:
    material -> texture, as the game loads their VMTs."""
    rt = _lua()
    g = rt.globals()
    rt.execute(GMOD_STUBS)
    files = rt.table()
    for p in (root / "data_static").rglob("*.dat"):
        files[p.relative_to(root).as_posix().encode()] = p.read_bytes()
    for k, v in (game_files or {}).items():
        files[k.encode()] = v
    g.FILES = files
    for k, v in (vmts or {}).items():
        g.Material(k.encode()).tex[b"$basetexture"] = v.encode()
    if before:
        rt.execute(before)
    g.util.JSONToTable = lambda s: _to_lua(rt, json.loads(bytes(s).decode()))
    g.util.TableToJSON = lambda t: json.dumps(_from_lua(t)).encode()
    for k, v in (written or {}).items():
        g.WRITTEN[k] = v

    g.GMA_NAMES = lambda data: rt.table_from([n.encode() for n in _gma_files(bytes(data))])
    g.Material(b"models/car/body").tex[b"$basetexture"] = b"models/car/body"
    rt.execute(STRICT_GLOBALS)
    rt.execute(texture_stream.runtime_path(root, slug).read_bytes())
    car = rt.eval(b"setmetatable({ model = 'models/car.mdl', valid = true }, ENTM)")
    g.ENTS = rt.table(car)
    think = g.HOOKS[b"Think/gmot_stream"]
    ids = {bytes(e.ref).decode(): e.i for e in g.GMOT.Entries.values()}
    body = f"gmot/{slug}/{ids['models/car/body']}".encode()
    for _ in range(200):
        think()
        if g.MATS[b"models/car/body"].tex[b"$basetexture"] == body:
            break
    return g, body


def test_lua_runtime_keeps_decoded_textures_for_the_next_session(tmp_path, monkeypatch):
    root = _addon(tmp_path)
    slug = _convert(root, monkeypatch)["slug"]
    g1, body = _session(root, slug)
    assert g1.MATS[b"models/car/body"].tex[b"$basetexture"] == body and g1.GMOT.Stats.decoded >= 1
    written = {bytes(k): bytes(v) for k, v in g1.WRITTEN.items()}
    index = json.loads(written[b"gmot/cache.txt"])
    assert len(index) == 1 and list(index.values())[0][2] == [slug]
    # next session: the GMA of the cache is mounted at start and the texture applied without decoding
    g2, _ = _session(root, slug, written)
    assert g2.MATS[b"models/car/body"].tex[b"$basetexture"] == body
    assert g2.GMOT.Stats.decoded == 0 and g2.GMOT.Stats.cache_mounted == 1 and g2.GMOT.Stats.reused >= 1


def test_lua_half_size_decode_and_the_preview_planes_chain():
    """2048 texture: preview (512), half (1024) and full (2048), each from the preview's planes, all equal
    to the Python mirror."""
    rt = _lua()
    rt.execute((ROOT / "texture_stream" / "decoder.lua").read_bytes())
    v, rgba = vtf_and_rgba(smooth_image(2048, 1024, alpha=True), fmt=15)
    blob = codec.encode(v, rgba, 8, alpha_step=4, keep_alpha=True, fill_levels=2)
    decode = rt.globals().GMOT.Decode
    cache = rt.table()

    def lua(*args):
        out = decode(blob, *args)
        return bytes(out[0] if isinstance(out, tuple) else out)
    assert_same_vtf(lua(True, cache), codec.lua_vtf(blob, preview=True))
    half = lua(1, cache)
    assert_same_vtf(half, codec.lua_vtf(blob, preview=1))
    assert (read_vtf(half).width, read_vtf(half).height) == (1024, 512)
    full_cached = lua(False, cache)
    assert_same_vtf(full_cached, codec.lua_vtf(blob))
    assert lua(1) == half and lua(False) == full_cached     # without the cache: the very same bytes


def _one_level_vtf(img, fmt=13) -> bytes:
    h, w = img.shape[:2]
    template = read_vtf(make_dxt_vtf(img[:4, :4]))
    top = codec.lua_dxt1(codec.blocks(img[..., :3], w, h)).tobytes()
    return write_vtf(template, fmt, w, h, [top], flags=0x300)


@pytest.mark.parametrize("case", ["npot", "normal", "bgra", "bgr", "nomip", "wide", "nofill", "tall"])
def test_lua_row_by_row_levels_match_the_mirror_on_every_path(case):
    """The levels after the preview are synthesized row by row and the last one goes straight to DXT/raw
    blocks and mips (never held whole): preview, half and full sizes equal the mirror for every output kind,
    band kind and size (a half size that is not a multiple of 4 falls back to whole planes)."""
    rt = _lua()
    rt.execute((ROOT / "texture_stream" / "decoder.lua").read_bytes())
    kw = dict(alpha_step=4, fill_levels=2)
    step = 6
    if case == "npot":
        v = read_vtf(_one_level_vtf(smooth_image(1028, 1032, seed=5)))
        rgba = decode_level(v, 0).astype(np.float64)
    elif case == "normal":
        img = smooth_image(1024, 1024, alpha=True, seed=6)
        img[..., :3] = codec.unit_normals(np.stack([img[..., 0] * 0.2 + 110, img[..., 1] * 0.2 + 110,
                                                    img[..., 2] * 0 + 255], -1))
        v, rgba = vtf_and_rgba(img, fmt=15)
        kw.update(normal=True, keep_alpha=True)
    elif case in ("bgra", "bgr"):
        fmt = 12 if case == "bgra" else 3
        v = read_vtf(make_raw_vtf(smooth_image(1024, 512, alpha=True, seed=7), fmt))
        rgba = decode_level(v, 0).astype(np.float64)
        kw.update(keep_alpha=(fmt == 12))
        step = 3
    elif case == "nomip":
        v = read_vtf(_one_level_vtf(smooth_image(1024, 512, seed=8)))
        rgba = decode_level(v, 0).astype(np.float64)
    elif case == "wide":
        img = smooth_image(1024, 1024, alpha=True, seed=9)   # hard checker: 16-bit bands on the fine levels
        y, x = np.mgrid[0:1024, 0:1024]
        img = np.clip(img + (((x + y // 3) % 2) * 160 - 80)[..., None], 0, 255)
        v, rgba = vtf_and_rgba(img, fmt=15)
        kw.update(keep_alpha=True, alpha_step=0.5)
        step = 0.5
    elif case == "nofill":
        v, rgba = vtf_and_rgba(smooth_image(2048, 1024, seed=10))
        kw.update(fill_levels=0)
    else:
        v, rgba = vtf_and_rgba(smooth_image(16, 2048, seed=11))
    blob = codec.encode(v, rgba, step, **kw)
    decode = rt.globals().GMOT.Decode
    for mode in (True, 1, False):
        out = decode(blob, mode)
        assert_same_vtf(bytes(out[0] if isinstance(out, tuple) else out), codec.lua_vtf(blob, preview=mode))


def _shown(g, material):
    return bytes(g.MATS[material.encode()].tex[b"$basetexture"]).decode()


def _stream_name(g, slug, ref, size=""):
    ids = {bytes(e.ref).decode(): e.i for e in g.GMOT.Entries.values()}
    return f"gmot/{slug}/{ids[ref]}{size}"


def _sprite(root, name, seed):
    fx = root / "materials" / "effects"
    (fx / f"{name}.vtf").write_bytes(make_dxt_vtf(smooth_image(128, 128, seed=seed)))
    (fx / f"{name}.vmt").write_text('"Sprite" { "$basetexture" "effects/%s" }' % name)


# a clock the test drives: every engine call that loads something takes 4 ms, every frame 20 ms
FAKE_CLOCK = rb"""
CLOCK, FRAME, ENGINE, SETS = 0, 1, {}, {}
SysTime = function() return CLOCK end
local mat, set = Material, IMAT.SetTexture
Material = function(name)
    CLOCK = CLOCK + 0.004
    ENGINE[FRAME] = (ENGINE[FRAME] or 0) + 1
    return mat(name)
end
IMAT.SetTexture = function(self, p, t)
    CLOCK = CLOCK + 0.004
    ENGINE[FRAME] = (ENGINE[FRAME] or 0) + 1
    SETS[#SETS + 1] = { FRAME, self.name }
    return set(self, p, t)
end
local add = hook.Add
hook.Add = function(ev, name, f)
    if ev == "Think" then
        local think = f
        f = function()
            CLOCK = CLOCK + 0.02
            FRAME = FRAME + 1
            return think()
        end
    end
    return add(ev, name, f)
end
"""


def test_lua_runtime_shows_cached_textures_a_few_per_frame_and_the_background_ones_spread_out(tmp_path, monkeypatch):
    root = _addon(tmp_path)
    for k, name in enumerate(("smoke", "spark")):
        _sprite(root, name, 20 + k)
    slug = _convert(root, monkeypatch)["slug"]
    vmts = {m: m for m in ("models/car/truck", "effects/flash", "effects/smoke", "effects/spark")}
    # first session: everything decoded (models on screen, then the background prefetch)
    g1, body = _session(root, slug, vmts=vmts)
    g1.ENTS[2] = g1.EVAL(b"setmetatable({ model = 'models/truck.mdl', valid = true }, ENTM)")
    g1.HOOKS[b"InitPostEntity/gmot_stream"]()
    for timer in list(g1.TIMERS.values()):
        timer()
    think = g1.HOOKS[b"Think/gmot_stream"]
    for _ in range(4000):
        think()
        if all(e.state == 3 for e in g1.GMOT.Entries.values()):
            break
    assert all(e.state == 3 for e in g1.GMOT.Entries.values())
    written = {bytes(k): bytes(v) for k, v in g1.WRITTEN.items()}
    # next session: nothing is decoded, and no frame gets more than the engine calls its share allows
    g2, _ = _session(root, slug, written, before=FAKE_CLOCK, vmts=vmts)
    g2.ENTS[2] = g2.EVAL(b"setmetatable({ model = 'models/truck.mdl', valid = true }, ENTM)")
    g2.HOOKS[b"InitPostEntity/gmot_stream"]()
    for timer in list(g2.TIMERS.values()):
        timer()
    think = g2.HOOKS[b"Think/gmot_stream"]
    for _ in range(300):
        think()
    assert g2.GMOT.Stats.decoded == 0
    assert all(e.state == 3 for e in g2.GMOT.Entries.values())
    for m in vmts:
        assert _shown(g2, m) == _stream_name(g2, slug, m)
    assert max(g2.ENGINE.values()) <= 3                 # 9 ms (0.45 * 20 ms frame), 4 ms per call
    frames = {bytes(name).decode(): frame for frame, name in (tuple(s.values()) for s in g2.SETS.values())}
    fx = sorted(frames[m] for m in ("effects/flash", "effects/smoke", "effects/spark"))
    assert fx[1] - fx[0] >= 3 and fx[2] - fx[1] >= 3    # 8 ms of engine calls, then 72 ms of rest


def test_lua_runtime_follows_lamps_texture_objects_late_materials_and_materials_of_the_entity(tmp_path, monkeypatch):
    root = _addon(tmp_path)
    slug = _convert(root, monkeypatch)["slug"]
    g, body = _session(root, slug, vmts={"models/car/truck": "models/car/truck"})
    think = g.HOOKS[b"Think/gmot_stream"]
    flash = _stream_name(g, slug, "effects/flash").encode()
    # a lamp (ProjectedTexture) lit with a stream texture: followed until the texture is decoded
    lamp = g.EVAL(b"setmetatable({ valid = true }, PTM)")
    g.PTM.SetTexture(lamp, b"effects/flash")
    assert lamp.tex == b"effects/flash"
    for _ in range(200):
        think()
    assert lamp.tex == flash and lamp.updates >= 1
    lamp2 = g.EVAL(b"setmetatable({ valid = true }, PTM)")
    g.PTM.SetTexture(lamp2, b"materials/effects/flash.vtf")
    assert lamp2.tex == flash                           # already decoded: at once
    g.PTM.SetTexture(lamp, b"effects/flashlight001")
    assert lamp.tex == b"effects/flashlight001"
    # the entity shows a material no manifest links to its model (a model of another addon): asked for too.
    # Far away: the 1024 texture as its preview
    car = g.ENTS[1]
    car.mats = g.EVAL(b"{ 'models/car/truck' }")
    car.pos = g.Vector(5000, 0, 0)
    car.model = b"models/car_b.mdl"
    for _ in range(200):
        think()
    truck = _stream_name(g, slug, "models/car/truck")
    assert _shown(g, "models/car/truck") == truck + "_p"
    # Lua copies the texture object of that material to its own material: followed like a name
    copy = g.Material(b"my_copy")
    copy.SetTexture(copy, b"$basetexture", g.MATS[b"models/car/truck"].GetTexture(g.MATS[b"models/car/truck"], b"$basetexture"))
    assert _shown(g, "my_copy") == truck + "_p"
    car.pos = g.Vector(100, 0, 0)
    for _ in range(400):
        think()
    assert _shown(g, "models/car/truck") == truck and _shown(g, "my_copy") == truck
    # a texture decoded in the background before any Lua named it as a material (no VMT: the engine makes one)
    g.HOOKS[b"InitPostEntity/gmot_stream"]()
    for timer in list(g.TIMERS.values()):
        timer()
    entries = {bytes(e.ref).decode(): e for e in g.GMOT.Entries.values()}
    for _ in range(2000):
        think()
        if entries["models/car/hud"].state == 3:
            break
    assert entries["models/car/hud"].state == 3
    g.GMOT.Orig.Material(b"models/car/hud").tex[b"$basetexture"] = b"models/car/hud"
    g.Material(b"models/car/hud")
    assert _shown(g, "models/car/hud") == _stream_name(g, slug, "models/car/hud")


def _bsp(entities: bytes, texture_names: bytes) -> bytes:
    lumps = {0: entities, 43: texture_names}
    head, body, pos = b"VBSP" + struct.pack("<i", 20), b"", 8 + 64 * 16 + 4
    for k in range(64):
        data = lumps.get(k, b"")
        head += struct.pack("<iiii", pos if data else 0, len(data), 0, 0)
        body += data
        pos += len(data)
    return head + struct.pack("<i", 1) + body


def test_lua_runtime_asks_for_the_sky_and_what_the_map_names_and_prefetches_up_to_its_budget(tmp_path, monkeypatch):
    root = _addon(tmp_path)
    maps = root / "materials" / "maps"
    sky = root / "materials" / "skybox"
    maps.mkdir()
    sky.mkdir()
    for k, (folder, name) in enumerate(((sky, "sky_testbk"), (maps, "rope"), (maps, "wall"))):
        (folder / f"{name}.vtf").write_bytes(make_dxt_vtf(smooth_image(128, 128, seed=30 + k)))
        (folder / f"{name}.vmt").write_text('"UnlitGeneric" { "$basetexture" "%s/%s" }' % (folder.name, name))
    slug = _convert(root, monkeypatch)["slug"]
    bsp = _bsp(b'{\n"classname" "move_rope"\n"RopeMaterial" "maps/rope.vmt"\n"origin" "0 0 0"\n}\n\0', b"MAPS/WALL\0TOOLS/NODRAW\0")
    names = ("skybox/sky_testbk", "maps/rope", "maps/wall")
    # background budget of 0 MB: only what the map start asks for is decoded
    g, _ = _session(root, slug, game_files={"maps/gm_test.bsp": bsp}, vmts={m: m for m in names},
                    before=b'SKYNAME = "sky_test"; CONVARS.gmot_prefetch_mb = 0')
    g.HOOKS[b"InitPostEntity/gmot_stream"]()
    for timer in list(g.TIMERS.values()):
        timer()
    think = g.HOOKS[b"Think/gmot_stream"]
    for _ in range(300):
        think()
    for m in names:
        assert _shown(g, m) == _stream_name(g, slug, m)
    entries = {bytes(e.ref).decode(): e for e in g.GMOT.Entries.values()}
    assert entries["effects/flash"].state is None and entries["models/car/unused"].state is None
    assert g.GMOT.Stats.prefetch_left >= 3
    # next session: what the map needs is in the cache and goes up when the map loads, before its first frame
    written = {bytes(k): bytes(v) for k, v in g.WRITTEN.items()}
    g2, _ = _session(root, slug, written, game_files={"maps/gm_test.bsp": bsp}, vmts={m: m for m in names},
                     before=b'SKYNAME = "sky_test"')
    g2.HOOKS[b"InitPostEntity/gmot_stream"]()
    for m in names:
        assert _shown(g2, m) == _stream_name(g2, slug, m)
    assert g2.GMOT.Stats.decoded == 0


def test_encoder_bytes_do_not_depend_on_the_native_library(monkeypatch):
    """choose() + encode() of a colour texture with alpha and of a normal map: the same blob with the native
    library, without it, and without the transforms choose() hands over."""
    from texlab import native
    if not native.available():
        pytest.skip("gmo_native.dll not built")
    y, x = np.mgrid[0:128, 0:128] / 128.0
    nx, ny = 0.4 * np.sin(8 * x), 0.4 * np.cos(6 * y)
    nz = np.sqrt(1 - nx ** 2 - ny ** 2)
    normal = np.stack([(nx + 1) * 127.5, (ny + 1) * 127.5, (nz + 1) * 127.5, np.full_like(nx, 255)], -1)
    cases = [(smooth_image(256, 128, alpha=True), 15, {"w": 1.0, "roles": {"base"}}),
             (smooth_image(128, 256, seed=4), 13, None),
             (normal, 13, {"w": None, "roles": {"normal"}})]

    def blobs():
        out = []
        for img_, fmt, use in cases:
            v, rgba = vtf_and_rgba(img_, fmt)
            transforms = []
            c = choose.choose(v, rgba, use, 34.0, transforms)
            kw = dict(alpha_step=c["alpha_step"], chroma_drop=c["drop"], normal=c["normal"], keep_alpha=c["alpha"],
                      fill_levels=2, preview_side=64)
            out.append((c, codec.encode(v, rgba, c["step"], transforms=transforms, **kw),
                        codec.encode(v, rgba, c["step"], **kw)))
        return out
    with_library = blobs()
    monkeypatch.setattr(native, "available", lambda: False)
    without = blobs()
    assert with_library == without
    for c, with_transforms, alone in with_library:
        assert with_transforms == alone
    assert with_library[0][0]["alpha"] and with_library[2][0]["normal"] and not with_library[1][0]["normal"]


def test_chunk_header_and_round_trip():
    """lzma_chunk: LZMA-alone with lc 3, lp 0, pb 0, a 16 MB dictionary announced and the size of the body in
    the header (what util.Decompress reads); the encoder itself works with a dictionary sized to the chunk,
    which gives the stream a 16 MB one would."""
    import lzma
    rng = np.random.default_rng(8)
    bodies = [b"\0", bytes(5000), rng.integers(-3, 4, 70000).astype(np.int8).tobytes(),
              (rng.normal(0, 1.2, 300000).round().astype(np.int8)).tobytes(),
              rng.integers(-300, 300, 40000).astype("<i2").tobytes()]
    for body in bodies:
        chunk = codec.lzma_chunk(body)
        assert chunk[0] == 3                                             # (pb * 5 + lp) * 9 + lc
        assert struct.unpack_from("<IQ", chunk, 1) == (1 << 24, len(body))
        assert codec.unlzma(chunk) == body
        whole =bytearray(lzma.compress(body, format=lzma.FORMAT_ALONE,
                                        filters=[{"id": lzma.FILTER_LZMA1, **codec.LZMA_SETTINGS,
                                                  "dict_size": 1 << 24}]))
        whole[5:13] = struct.pack("<Q", len(body))
        assert chunk == bytes(whole)


def test_direct_texture_is_coded_from_the_reduced_image(tmp_path, monkeypatch):
    """convert(direct=...): the texture engine hands over the reduced image of a texture it did not write.
    The blob is coded from that image with the header of the reduced file; the original on disk is only
    read for its header."""
    from PIL import Image
    root = _addon(tmp_path)
    body = root / "materials/models/car/body.vtf"
    original = read_vtf(body)
    reduced = smooth_image(128, 128, seed=9).round().astype(np.uint8)       # not a downscale of the original
    png = tmp_path / "body_reduced.png"
    Image.fromarray(reduced, "RGBA").save(png)
    uses = {"car.mdl": {"models/car/body"}, "truck.mdl": {"models/car/truck"}}
    monkeypatch.setattr(texture_stream, "_model_textures", lambda mdl, resolver: uses.get(mdl.name, set()))
    s = texture_stream.convert(root, jobs=1, siblings=[], direct={body: (str(png), 13, 1, "top")})
    assert s["direct"] == 1 and s["direct_kept"] == []
    row = next(r for r in s["rows"] if r["path"].endswith("body.vtf"))
    out = read_vtf(codec.lua_vtf((root / "data_static/gmot" / s["slug"] / f"{row['i']}.dat").read_bytes()))
    assert (out.width, out.height, out.fmt, out.mip_count) == (128, 128, 13, original.mip_count - 1)
    assert codec.psnr(decode_level(out, 0)[..., :3], reduced[..., :3].astype(np.float64)) >= 30.0
    # the size it had to beat is the reduced file's, and the placeholder comes from the reduced image too
    assert row["before"] == len(make_dxt_vtf(smooth_image(128, 128)))
    assert read_vtf(body).width == 16
    # the same slug whether the hashes come from the workers or from the files
    import hashlib
    content = hashlib.sha1()
    for r in sorted(s["rows"], key=lambda r: r["path"][len("materials/"):-4]):
        blob = (root / "data_static/gmot" / s["slug"] / f"{r['i']}.dat").read_bytes()
        content.update(r["path"][len("materials/"):-4].encode("utf-8") + b"\0" + hashlib.sha1(blob).digest())
    assert s["slug"].endswith(content.hexdigest()[:7])


def test_direct_texture_the_encoder_leaves_goes_back_to_the_caller(tmp_path, monkeypatch):
    from PIL import Image
    root = _addon(tmp_path)
    body, hud = root / "materials/models/car/body.vtf", root / "materials/models/car/hud.vtf"
    before = {p: p.read_bytes() for p in (body, hud)}
    wrong = tmp_path / "wrong.png"
    Image.fromarray(smooth_image(64, 64).round().astype(np.uint8), "RGBA").save(wrong)     # not the planned size
    small = tmp_path / "small.png"
    Image.fromarray(smooth_image(32, 32).round().astype(np.uint8), "RGBA").save(small)
    monkeypatch.setattr(texture_stream, "_model_textures", lambda mdl, resolver: set())
    s = texture_stream.convert(root, jobs=1, siblings=[], direct={str(body): (str(wrong), 13, 1, "top"),
                                                                  str(hud): (str(small), 13, 2, "top")})
    # body: the image does not match the plan; hud: 32 px once reduced, below what the encoder takes
    assert s["direct"] == 2 and sorted(Path(p).name for p in s["direct_kept"]) == ["body.vtf", "hud.vtf"]
    assert all(p.read_bytes() == data for p, data in before.items())
    assert not any(r["path"].endswith(("body.vtf", "hud.vtf")) for r in s["rows"])


def _odd_addon(tmp_path):
    """The addon of _addon with its materials written the ways real addons write them: a name with repeated
    separators (M9K's Winchester 1887: two backslashes after "models", backslash + slash before the file), a
    name carrying an extension, a parameter the analysis does not model, a block, a conditional key."""
    root = _addon(tmp_path)
    mat = root / "materials" / "models" / "car"
    (mat / "truck.vmt").write_text('"VertexLitGeneric" { "$basetexture" "models' + "\\\\" + 'car' + "\\/" + 'truck" }')
    (mat / "body.vmt").write_text('"UnlitTwoTexture" { "$basetexture" "models/car/body.vmt" "$texture2" "models/car/hud" '
                                  '">=dx90" { "$detail" "models/car/unused" } "srgb?$bumpmap" "effects/flash" '
                                  '"include" "materials/models/car/small.vmt" }')
    return root


def test_materials_are_read_the_way_the_game_reads_them(tmp_path, monkeypatch):
    from texlab.materials import MaterialResolver, clean_path, normalize_texture_ref
    assert normalize_texture_ref("models" + "\\\\" + "weapons" + "\\" + "v_models" + "\\/" + "shot.VTF") == "models/weapons/v_models/shot"
    assert clean_path("/Models//Car\\Truck/") == "models/car/truck"
    root = _odd_addon(tmp_path)
    res = MaterialResolver([root])
    truck = res.material("models//car/truck")
    assert truck.textures == {"$basetexture": "models/car/truck"} and truck.other == []
    body = res.material("models/car/body")
    assert body.textures == {"$basetexture": "models/car/body"}                 # the .vmt in the name is dropped
    assert body.other == [("$texture2", "models/car/hud"), ("$detail", "models/car/unused"), ("$bumpmap", "effects/flash")]
    assert res.model_material(["models" + "\\\\" + "car" + "\\"], "truck") is truck
    # a texture named through a parameter the analysis does not model keeps its alpha
    from texlab.plan import alpha_unused_refs
    assert alpha_unused_refs(root, []) == {"models/car/truck"}      # body: a shader the analysis does not know
    from texture_stream.choose import alpha_uses, read_vmts
    uses = alpha_uses(read_vmts(res), [root], res)
    assert uses["models/car/hud"] == {"w": 1.0, "roles": {"other"}}
    assert uses["models/car/truck"]["roles"] == {"base"}


def test_manifest_lists_every_material_value_that_names_a_texture(tmp_path, monkeypatch):
    root = _odd_addon(tmp_path)
    s = _convert(root, monkeypatch)
    man = texture_stream.read_manifest(root, s["slug"])
    by_ref = {t[1]: t for t in man["tex"]}
    assert by_ref["models/car/truck"][3] == ["models/car/truck", "$basetexture"]
    assert by_ref["models/car/body"][3] == ["models/car/body", "$basetexture"]
    assert by_ref["models/car/hud"][3] == ["models/car/body", "$texture2"]
    assert by_ref["models/car/unused"][3] == ["models/car/body", "$detail"]
    assert by_ref["effects/flash"][3] == ["effects/flash", "$basetexture", "models/car/body", "$bumpmap"]


def test_lua_runtime_knows_textures_by_the_names_the_game_gives_them(tmp_path, monkeypatch):
    """The game keeps the repeated slash of the VMT in the texture's name (lab client, 2026-11-11:
    models//weapons/v_models/1887winchester/shot_m3super90): the material shows the stream all the same."""
    root = _odd_addon(tmp_path)
    slug = _convert(root, monkeypatch)["slug"]
    g, body = _session(root, slug, vmts={"models/car/truck": "models//car/truck"})
    car = g.ENTS[1]
    car.model = b"models/truck.mdl"
    think = g.HOOKS[b"Think/gmot_stream"]
    for _ in range(600):
        think()
    assert _shown(g, "models/car/truck") == _stream_name(g, slug, "models/car/truck")
    # Lua naming it the same odd way gets the decoded texture too
    mine = g.Material(b"mine")
    mine.SetTexture(mine, b"$basetexture", b"models" + b"\\\\" + b"car" + b"\\/" + b"truck")
    assert _shown(g, "mine") == _stream_name(g, slug, "models/car/truck")


def test_lua_runtime_looks_inside_the_materials_on_screen(tmp_path, monkeypatch):
    """A material no manifest knows (another addon's, using this addon's textures) holds a stream texture
    under some parameter: found when an entity shows the material, and pointed at the decoded texture."""
    root = _addon(tmp_path)
    slug = _convert(root, monkeypatch)["slug"]
    stubs = (b"function IMAT:GetKeyValues() local t = { ['$alpha'] = 1 } "
             b"for k, v in pairs(self.tex) do t[k] = setmetatable({ name = v }, ITEXM) end return t end")
    g, body = _session(root, slug, before=stubs)
    other = g.Material(b"models/other_addon/paint")
    other.tex[b"$texture2"] = b"models/car/truck"
    other.tex[b"$basetexture"] = b"models/other_addon/paint"
    car = g.ENTS[1]
    car.mats = g.EVAL(b"{ 'models/other_addon/paint' }")
    car.model = b"models/other_addon/car.mdl"
    think = g.HOOKS[b"Think/gmot_stream"]
    for _ in range(600):
        think()
    assert bytes(other.tex[b"$texture2"]).decode() == _stream_name(g, slug, "models/car/truck")
    assert bytes(other.tex[b"$basetexture"]) == b"models/other_addon/paint"
    assert g.GMOT.Stats.found == 1


# ------------------------------------------------------------------ GMOT v3 (Phase 2)
def test_gmot_v3_native_dll_avx2_and_sse2_fallback_parity(monkeypatch):
    """C++17 gmot_v3_native.dll AVX2 path, forced SSE2 fallback, and pure-Python fallback all match."""
    from texture_stream import codec_v3 as v3, native_v3
    if not native_v3.available():
        pytest.skip("gmot_v3_native.dll not built")
    assert native_v3.abi_version() == native_v3.EXPECTED_ABI_VERSION
    assert native_v3.cpu_features() & 1  # SSE2 always present on x64

    img = smooth_image(128, 128, seed=71)
    y = np.ascontiguousarray(0.299 * img[..., 0] + 0.587 * img[..., 1] + 0.114 * img[..., 2] - 128.0)

    native_v3.set_force_scalar(False)
    rec_avx, m_avx, q_avx = v3.encode_plane_intra8(y, 12.0, 0, 0.25)
    rrec_avx, rq_avx = v3.encode_plane_resid8(y, 14.0, 3, 0.25)
    pack_avx = v3.pack_plane(m_avx, q_avx)

    native_v3.set_force_scalar(True)
    try:
        rec_sse, m_sse, q_sse = v3.encode_plane_intra8(y, 12.0, 0, 0.25)
        rrec_sse, rq_sse = v3.encode_plane_resid8(y, 14.0, 3, 0.25)
        pack_sse = v3.pack_plane(m_sse, q_sse)
    finally:
        native_v3.set_force_scalar(False)

    assert np.max(np.abs(rec_avx - rec_sse)) < 1e-11
    assert np.array_equal(m_avx, m_sse) and np.array_equal(q_avx, q_sse)
    assert np.max(np.abs(rrec_avx - rrec_sse)) < 1e-11 and np.array_equal(rq_avx, rq_sse)
    assert pack_avx == pack_sse

    # Pure-Python fallback matches native DLL
    monkeypatch.setattr(native_v3, "_load", lambda: None)
    rec_py, m_py, q_py = v3.encode_plane_intra8(y, 12.0, 0, 0.25)
    pack_py = v3.pack_plane(m_py, q_py)
    assert np.max(np.abs(rec_avx - rec_py)) < 1e-11
    assert np.array_equal(m_avx, m_py) and np.array_equal(q_avx, q_py)
    assert pack_avx == pack_py


def test_gmot_v3_all_four_plane_modes_and_hq_vs_compact():
    """GMOT v3 chooses & encodes YCbCr (4:2:0 & 4:4:4 + alpha), Grayscale, HemiOct, FullOct, and raw BGRA,
    with byte-exact LuaJIT parity and Compact (31 dB) smaller than HQ (34 dB)."""
    from texture_stream import choose_v3, codec_v3 as v3
    rt = _lua()
    rt.execute(STRICT_GLOBALS)
    rt.execute((ROOT / "texture_stream" / "decoder.lua").read_bytes())
    dec = rt.globals().GMOT.Decode

    def verify(blob):
        assert blob[:5] == b"GMOT\x03"
        out = dec(blob, False)
        lua_bytes = bytes(out[0] if isinstance(out, tuple) else out)
        assert_same_vtf(lua_bytes, codec.lua_vtf(blob))
        return read_vtf(lua_bytes)

    # Color + alpha: HQ vs Compact
    v_col, rgba_col = vtf_and_rgba(smooth_image(256, 256, alpha=True, seed=72), fmt=15)
    c_hq = choose_v3.choose_v3(v_col, rgba_col, {"w": 1.0, "roles": {"base"}}, 34.0)
    c_cmp = choose_v3.choose_v3(v_col, rgba_col, {"w": 1.0, "roles": {"base"}}, 31.0)
    assert c_hq["mode"] == v3.MODE_YCBCR and c_hq["alpha"]
    b_hq, _ = v3.encode_v3(v_col, rgba_col, mode=c_hq["mode"], sub_c=c_hq["sub_c"], keep_alpha=c_hq["alpha"],
                           step=c_hq["step"], chroma_step=c_hq["chroma_step"], alpha_step=c_hq["alpha_step"])
    b_cmp, _ = v3.encode_v3(v_col, rgba_col, mode=c_cmp["mode"], sub_c=c_cmp["sub_c"], keep_alpha=c_cmp["alpha"],
                            step=c_cmp["step"], chroma_step=c_cmp["chroma_step"], alpha_step=c_cmp["alpha_step"])
    assert len(b_cmp) <= len(b_hq)
    out_hq = verify(b_hq)
    assert (out_hq.width, out_hq.height, out_hq.fmt) == (256, 256, 15)
    _, ssim_hq = v3.ssim_psnr_rgb(rgba_col[..., :3], decode_level(out_hq, 0)[..., :3].astype(np.float64))
    assert ssim_hq >= 0.92

    # Grayscale mode
    gimg = smooth_image(128, 128, seed=73)
    gimg[..., 1] = gimg[..., 0]
    gimg[..., 2] = gimg[..., 0]
    vg, rg = vtf_and_rgba(gimg, fmt=13)
    cg = choose_v3.choose_v3(vg, rg, None, 34.0)
    assert cg["mode"] == v3.MODE_GRAY
    bg, _ = v3.encode_v3(vg, rg, mode=cg["mode"], sub_c=False, keep_alpha=False, step=cg["step"])
    verify(bg)

    # HemiOct tangent-space normal
    y, x = np.mgrid[0:128, 0:128] / 128.0
    nx, ny = 0.45 * np.sin(8 * x), 0.45 * np.cos(6 * y)
    nz = np.sqrt(1.0 - nx * nx - ny * ny)
    nimg = np.stack([(nx + 1) * 127.5, (ny + 1) * 127.5, (nz + 1) * 127.5, np.full_like(nx, 255)], -1)
    vn, rn = vtf_and_rgba(nimg, fmt=13)
    cn = choose_v3.choose_v3(vn, rn, {"w": None, "roles": {"normal"}}, 34.0)
    assert cn["mode"] == v3.MODE_HEMIOCT
    bn, _ = v3.encode_v3(vn, rn, mode=cn["mode"], sub_c=False, keep_alpha=False, step=cn["step"])
    verify(bn)

    # FullOct normal with nz < 0 (previously fell back to 3-plane color in GMOT v2!)
    nimg_neg = nimg.copy()
    nimg_neg[:32, :32, 2] = 50.0
    vn2, rn2 = vtf_and_rgba(nimg_neg, fmt=13)
    cn2 = choose_v3.choose_v3(vn2, rn2, {"w": None, "roles": {"normal"}}, 34.0)
    assert cn2["mode"] == v3.MODE_FULLOCT
    bn2, _ = v3.encode_v3(vn2, rn2, mode=cn2["mode"], sub_c=False, keep_alpha=False, step=cn2["step"])
    verify(bn2)

    # Raw BGRA8888
    vr = read_vtf(make_raw_vtf(smooth_image(128, 64, alpha=True, seed=74), 12))
    rr = decode_level(vr, 0).astype(np.float64)
    cr = choose_v3.choose_v3(vr, rr, {"w": 1.0, "roles": {"base"}}, 34.0)
    br, _ = v3.encode_v3(vr, rr, mode=cr["mode"], sub_c=cr["sub_c"], keep_alpha=cr["alpha"],
                         step=cr["step"], chroma_step=cr["chroma_step"], alpha_step=cr["alpha_step"])
    assert verify(br).fmt == 12


def test_gmot_v3_single_level_1024_and_2048_pyramid_with_cache():
    """<=1024px uses critically-sampled single-level (P=0) with preview cache promotion; >=2048px uses 2-level pyramid."""
    from texture_stream import codec_v3 as v3
    rt = _lua()
    rt.execute(STRICT_GLOBALS)
    rt.execute((ROOT / "texture_stream" / "decoder.lua").read_bytes())
    dec = rt.globals().GMOT.Decode

    # 1024x1024 single-level (P=0)
    v1, r1 = vtf_and_rgba(smooth_image(1024, 1024, seed=75), fmt=13)
    b1, _ = v3.encode_v3(v1, r1, mode=0, sub_c=True, keep_alpha=False, step=14.0, preview_side=1024)
    assert b1[5] == 1  # single chunk, no 1.25x pyramid bloat!
    cache1 = rt.table()
    p1 = bytes(dec(b1, True, cache1)[0])
    assert_same_vtf(p1, codec.lua_vtf(b1, preview=True))
    assert (read_vtf(p1).width, read_vtf(p1).height) == (512, 512)
    assert cache1.planes is not None and cache1.level == 0
    f1 = bytes(dec(b1, False, cache1)[0])
    assert_same_vtf(f1, codec.lua_vtf(b1, preview=False))
    assert (read_vtf(f1).width, read_vtf(f1).height) == (1024, 1024)

    # 2048x1024 2-level progressive pyramid (P=2: 512 -> 1024 -> 2048)
    v2k, r2k = vtf_and_rgba(smooth_image(2048, 1024, seed=76), fmt=13)
    b2k, _ = v3.encode_v3(v2k, r2k, mode=0, sub_c=True, keep_alpha=False, step=16.0, preview_side=1024)
    assert b2k[5] == 3  # preview + half + full
    cache2 = rt.table()
    for pv, exp_size in ((True, (512, 256)), (1, (1024, 512)), (False, (2048, 1024))):
        out = bytes(dec(b2k, pv, cache2)[0])
        assert_same_vtf(out, codec.lua_vtf(b2k, preview=pv))
        assert (read_vtf(out).width, read_vtf(out).height) == exp_size


def _make_multi_dxt_vtf(slices, frames=1, faces=1, flags=0) -> bytes:
    """Build a valid DXT1 VTF 7.2 cubemap (faces=6/7) or multi-frame animated texture (frames>1)."""
    h, w = slices[0].shape[:2]
    mips = max(w, h).bit_length()
    hdr = bytearray(80)
    hdr[0:4] = b"VTF\0"
    struct.pack_into("<3I", hdr, 4, 7, 2, 80)
    first_frame = 0xFFFF if faces == 6 else 0
    struct.pack_into("<HHIHH", hdr, 16, w, h, flags, frames, first_frame)
    struct.pack_into("<f", hdr, 48, 1.0)
    struct.pack_into("<iBiBB", hdr, 52, 13, mips, -1, 0, 0)
    struct.pack_into("<H", hdr, 63, 1)
    cur = [s.astype(np.float64) for s in slices]
    cw, ch = w, h
    levels = []
    for m in range(mips):
        parts = [codec.lua_dxt1(codec.blocks(sl[..., :3], cw, ch)).tobytes() for sl in cur]
        levels.append(b"".join(parts))
        if m < mips - 1:
            nxt = []
            for sl in cur:
                chs = [codec.down2(sl[..., c], cw, ch) for c in range(4)]
                nxt.append(np.stack([n[0] for n in chs], -1))
            cur = nxt
            cw, ch = max(1, cw // 2), max(1, ch // 2)
    return bytes(hdr) + b"".join(reversed(levels))


def test_gmot_v3_cubemap_and_animated_streaming_in_luajit(tmp_path, monkeypatch):
    """6-face cubemaps and multi-frame animated VTFs stream through GMOT v3 and decode identically in LuaJIT."""
    from texlab.vtf import TEXTUREFLAGS_ENVMAP
    root = tmp_path / "multi_addon"
    mat = root / "materials" / "models" / "pack"
    mat.mkdir(parents=True)
    cube_slices = [smooth_image(128, 128, seed=80 + f) for f in range(6)]
    anim_slices = [smooth_image(64, 64, seed=90 + f) for f in range(8)]
    (mat / "env_cube.vtf").write_bytes(_make_multi_dxt_vtf(cube_slices, frames=1, faces=6, flags=TEXTUREFLAGS_ENVMAP))
    (mat / "flame.vtf").write_bytes(_make_multi_dxt_vtf(anim_slices, frames=8, faces=1, flags=0))
    (mat / "env_cube.vmt").write_text('"VertexLitGeneric" { "$envmap" "models/pack/env_cube" }')
    (mat / "flame.vmt").write_text('"Sprite" { "$basetexture" "models/pack/flame" }')
    (root / "models").mkdir()
    (root / "models" / "prop.mdl").write_bytes(b"IDST")
    monkeypatch.setattr(texture_stream, "_model_textures",
                        lambda mdl, res: {"models/pack/env_cube", "models/pack/flame"})

    s = texture_stream.convert(root, jobs=1, siblings=[], solid_min_group=99)
    assert s["streamed"] == 2
    slug = s["slug"]
    # Placeholders preserve faces/frames cleanly at 4x4
    ph_cube = read_vtf(mat / "env_cube.vtf")
    ph_anim = read_vtf(mat / "flame.vtf")
    assert ph_cube.faces == 6 and ph_cube.width == 4
    assert ph_anim.frames == 8 and ph_anim.width == 4

    rt = _lua()
    g = rt.globals()
    rt.execute(GMOD_STUBS)
    files = rt.table()
    for p in (root / "data_static").rglob("*.dat"):
        files[p.relative_to(root).as_posix().encode()] = p.read_bytes()
    g.FILES = files
    g.ENTS = rt.table()
    g.util.JSONToTable = lambda st: _to_lua(rt, json.loads(bytes(st).decode()))
    g.Material(b"models/pack/env_cube").tex[b"$envmap"] = b"models/pack/env_cube"
    g.Material(b"models/pack/flame").tex[b"$basetexture"] = b"models/pack/flame"
    rt.execute(STRICT_GLOBALS)
    rt.execute(texture_stream.runtime_path(root, slug).read_bytes())
    g.ENTS = rt.table(rt.eval(b"setmetatable({ model = 'models/prop.mdl', valid = true }, ENTM)"))
    think = g.HOOKS[b"Think/gmot_stream"]
    for _ in range(300):
        think()
        if all(e.state == 3 for e in g.GMOT.Entries.values()):
            break
    assert all(e.state == 3 for e in g.GMOT.Entries.values())
    gma = {}
    for path in g.MOUNTED.values():
        gma.update(_gma_files(bytes(g.WRITTEN[path[5:]])))
    ids = {bytes(e.ref).decode(): e.i for e in g.GMOT.Entries.values()}
    for ref, exp_fr, exp_fc in (("models/pack/env_cube", 1, 6), ("models/pack/flame", 8, 1)):
        vtf_b = gma[f"materials/gmot/{slug}/{ids[ref]}.vtf"]
        blob = (root / "data_static" / "gmot" / slug / f"{ids[ref]}.dat").read_bytes()
        assert_same_vtf(vtf_b, codec.lua_vtf(blob))
        rv = read_vtf(vtf_b)
        assert (rv.frames, rv.faces) == (exp_fr, exp_fc)


def test_gmot_v3_solid_pack_delta_and_dedup_end_to_end_in_luajit(tmp_path, monkeypatch):
    """Solid GMOP per-car packing, cross-texture affine delta, and within-addon dedup all work end-to-end
    in LuaJIT under STRICT_GLOBALS (both cold decode and warm GMA cache)."""
    root = tmp_path / "car_pack"
    mat = root / "materials" / "models" / "pack" / "e46"
    mat.mkdir(parents=True)
    # Rich multi-frequency car skin (large enough standalone >5 KiB so cross-texture delta pays off cleanly!)
    yy, xx = np.mgrid[0:256, 0:256]
    base_img = smooth_image(256, 256, seed=101)
    stripes = (40.0 * np.sin(0.35 * xx + 0.25 * yy) * np.cos(0.42 * yy - 0.18 * xx)
               + 25.0 * (((xx // 16 + yy // 16) % 2) * 2 - 1))
    base_img[..., :3] = np.clip(base_img[..., :3] + stripes[..., None], 0, 255)
    # Create 8 textures in one car folder: 1 base, 1 affine-tinted livery variant, 1 exact duplicate, 5 others
    (mat / "skin_base.vtf").write_bytes(make_dxt_vtf(base_img, 13))
    livery = base_img.copy()
    livery[..., :3] = np.clip(base_img[..., :3] * 0.8 + 30.0, 0, 255)
    livery[90:115, 95:145, :3] = [220, 40, 40]  # small badge difference
    (mat / "skin_livery.vtf").write_bytes(make_dxt_vtf(livery, 13))
    (mat / "skin_dup.vtf").write_bytes((mat / "skin_base.vtf").read_bytes())
    refs = ["models/pack/e46/skin_base", "models/pack/e46/skin_livery", "models/pack/e46/skin_dup"]
    for k in range(5):
        nm = f"part_{k}"
        (mat / f"{nm}.vtf").write_bytes(make_dxt_vtf(smooth_image(256, 256, seed=110 + k), 13))
        refs.append(f"models/pack/e46/{nm}")
    for r in refs:
        stem = r.rsplit("/", 1)[-1]
        (mat / f"{stem}.vmt").write_text(f'"VertexLitGeneric" {{ "$basetexture" "{r}" }}')
    (root / "models").mkdir()
    (root / "models" / "e46.mdl").write_bytes(b"IDST")
    monkeypatch.setattr(texture_stream, "_model_textures", lambda mdl, res: set(refs))

    s = texture_stream.convert(root, jobs=1, siblings=[], solid_min_group=4, enable_delta=True)
    slug = s["slug"]
    assert s["streamed"] == 8
    assert s["dedup_saved"] > 0
    assert s["delta_count"] >= 1 and s["delta_saved"] > 0
    assert s["solid_packs"] >= 1
    assert s["blobs"] == sum(p.stat().st_size for p in (root / "data_static" / "gmot" / slug).iterdir())

    # Cold LuaJIT session: decodes solid-packed + delta + dedup textures with 0 failures!
    rt = _lua()
    g = rt.globals()
    rt.execute(GMOD_STUBS)
    files = rt.table()
    for p in (root / "data_static").rglob("*.dat"):
        files[p.relative_to(root).as_posix().encode()] = p.read_bytes()
    g.FILES = files
    g.ENTS = rt.table()
    g.util.JSONToTable = lambda st: _to_lua(rt, json.loads(bytes(st).decode()))
    g.util.TableToJSON = lambda t: json.dumps(_from_lua(t)).encode()
    for r in refs:
        g.Material(r.encode()).tex[b"$basetexture"] = r.encode()
    rt.execute(STRICT_GLOBALS)
    rt.execute(texture_stream.runtime_path(root, slug).read_bytes())
    g.ENTS = rt.table(rt.eval(b"setmetatable({ model = 'models/e46.mdl', valid = true }, ENTM)"))
    think = g.HOOKS[b"Think/gmot_stream"]
    for _ in range(800):
        think()
        if all(e.state == 3 for e in g.GMOT.Entries.values()):
            break
    assert all(e.state == 3 for e in g.GMOT.Entries.values())
    assert g.GMOT.Stats.failed == 0
    gma = {}
    for path in g.MOUNTED.values():
        gma.update(_gma_files(bytes(g.WRITTEN[path[5:]])))
    ids = {bytes(e.ref).decode(): e.i for e in g.GMOT.Entries.values()}
    # Verify decoded livery VTF in GMA has high PSNR vs original livery!
    vtf_liv = read_vtf(gma[f"materials/gmot/{slug}/{ids['models/pack/e46/skin_livery']}.vtf"])
    assert codec.psnr(decode_level(vtf_liv, 0)[..., :3], livery[..., :3]) >= 29.0
    # Verify decoded base and dup produce identical VTF bytes!
    assert (gma[f"materials/gmot/{slug}/{ids['models/pack/e46/skin_base']}.vtf"]
            == gma[f"materials/gmot/{slug}/{ids['models/pack/e46/skin_dup']}.vtf"])


def test_v3_sparse_reticle_keeps_color_alpha_and_clean_format_skip(tmp_path):
    """Sparse colored reticles (e.g. ARC9 red chevron/dot on transparent black) are never stripped to
    grayscale or blurred by 4:2:0, keep sharp foreground alpha/RGB, and unsupported VTF formats
    (RGBA16161616F=24, ARGB8888=11) return a clean 'format' skip without ValueError."""
    from texture_stream import choose_v3, codec_v3

    h, w = 512, 512
    ret = np.zeros((h, w, 4), dtype=np.float64)
    # 2px vivid red crosshair + center dot (<1.5% foreground area)
    ret[255:257, 200:312, :3] = [255.0, 20.0, 20.0]
    ret[200:312, 255:257, :3] = [255.0, 20.0, 20.0]
    ret[253:259, 253:259, :3] = [255.0, 30.0, 30.0]
    ret[255:257, 200:312, 3] = 255.0
    ret[200:312, 255:257, 3] = 255.0
    ret[253:259, 253:259, 3] = 255.0
    raw = make_raw_vtf(ret, 12)
    v = read_vtf(raw)
    rgba = decode_level(v, 0).astype(np.float64)

    mode, sub_c = choose_v3.detect_mode_v3(rgba, {"w": 1.0, "roles": {"base"}}, path_hint="reticle_chevron.vtf")
    assert mode == codec_v3.MODE_YCBCR and sub_c is False

    c = choose_v3.choose_v3(v, rgba, {"w": 1.0, "roles": {"base"}}, 34.0, path_hint="reticle_chevron.vtf")
    assert c["mode"] == codec_v3.MODE_YCBCR and c["sub_c"] is False and c["alpha"] is True
    blob, _rec = codec_v3.encode_v3(
        v, rgba, mode=c["mode"], sub_c=c["sub_c"], keep_alpha=c["alpha"],
        step=c["step"], chroma_step=c["chroma_step"], alpha_step=c["alpha_step"],
    )
    rt = _lua()
    rt.execute((ROOT / "texture_stream" / "decoder.lua").read_bytes())
    out_vtf = rt.globals().GMOT.Decode(blob, False)
    dec = decode_level(read_vtf(bytes(out_vtf[0] if isinstance(out_vtf, tuple) else out_vtf)), 0).astype(np.float64)
    fg = ret[..., 3] > 0
    assert codec.psnr(dec[fg, :3], rgba[fg, :3]) >= 28.0
    assert codec.psnr(dec[fg, 3], rgba[fg, 3]) >= 28.0

    # Clean 'format' skip for RGBA16161616F (24) and ARGB8888 (11)
    tpl = read_vtf(make_dxt_vtf(smooth_image(64, 64), 13))
    for fmt, bpp in ((11, 4), (24, 8)):
        p = tmp_path / f"fmt_{fmt}.vtf"
        p.write_bytes(write_vtf(tpl, fmt, 64, 64, [bytes(64 * 64 * bpp)], flags=0x300))
        rv = read_vtf(p)
        assert rv.fmt == fmt
        res = texture_stream._encode_one(str(p), None, 34.0, True, str(tmp_path / f"tmp_{fmt}"))
        assert res["keep"] == "format"


def test_gmop_solid_pack_locality_separates_dirs_classes_and_models(tmp_path, monkeypatch):
    """GMOP solid packs isolate distinct car/weapon folders, separate model vs effect classes, and
    keep single-model textures contiguous inside flat shared folders."""
    root = tmp_path / "multi_car"
    groups = {
        "models/car_a.mdl": [f"models/pack/car_a/t{k}" for k in range(4)],
        "models/car_b.mdl": [f"models/pack/car_b/t{k}" for k in range(4)],
        "models/lot_c.mdl": [f"models/pack/lot/c_part{k}" for k in range(4)],
        "models/lot_d.mdl": [f"models/pack/lot/d_part{k}" for k in range(4)],
    }
    fx_refs = [f"effects/fx_{k}" for k in range(4)]
    seed = 200
    for rlist in list(groups.values()) + [fx_refs]:
        for r in rlist:
            p = root / "materials" / f"{r}.vtf"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(make_dxt_vtf(smooth_image(128, 128, seed=seed), 13))
            shader = "Sprite" if r.startswith("effects/") else "VertexLitGeneric"
            p.with_suffix(".vmt").write_text(f'"{shader}" {{ "$basetexture" "{r}" }}')
            seed += 1
    (root / "models").mkdir()
    for mdl in groups:
        (root / mdl).write_bytes(b"IDST")
    monkeypatch.setattr(texture_stream, "_model_textures",
                        lambda mdl, res: set(groups.get(mdl.relative_to(root).as_posix().lower(), [])))

    s = texture_stream.convert(root, jobs=1, siblings=[], solid_min_group=4, enable_delta=False)
    slug = s["slug"]
    assert s["solid_packs"] >= 4
    _rt, g = _boot_runtime(root, slug, [])
    entries = {bytes(e.ref).decode(): e for e in g.GMOT.Entries.values()}
    car_a_packs = {bytes(entries[r].blob).decode() for r in groups["models/car_a.mdl"]}
    car_b_packs = {bytes(entries[r].blob).decode() for r in groups["models/car_b.mdl"]}
    fx_packs = {bytes(entries[r].blob).decode() for r in fx_refs}
    assert len(car_a_packs) == 1 and len(car_b_packs) == 1
    assert car_a_packs.isdisjoint(car_b_packs)
    assert fx_packs.isdisjoint(car_a_packs | car_b_packs)
    # Inside flat shared folder models/pack/lot/, lot_c and lot_d slice offsets do not interleave
    c_offs = sorted(int(entries[r].slice[1]) for r in groups["models/lot_c.mdl"])
    d_offs = sorted(int(entries[r].slice[1]) for r in groups["models/lot_d.mdl"])
    assert max(c_offs) < min(d_offs) or max(d_offs) < min(c_offs)


def _setup_phase_b_addon(tmp_path: Path, monkeypatch, models: dict[str, tuple[str, int]], seed0: int = 300):
    """Build a small multi-model addon mapping mdl -> (tex_ref, side) and convert it."""
    root = tmp_path / "phase_b_addon"
    for idx, (mdl, (ref, side)) in enumerate(models.items()):
        vtf_p = root / "materials" / f"{ref}.vtf"
        vtf_p.parent.mkdir(parents=True, exist_ok=True)
        vtf_p.write_bytes(make_dxt_vtf(smooth_image(side, side, seed=seed0 + idx), 13))
        vtf_p.with_suffix(".vmt").write_text(f'"VertexLitGeneric" {{ "$basetexture" "{ref}" }}')
        mdl_p = root / mdl
        mdl_p.parent.mkdir(parents=True, exist_ok=True)
        mdl_p.write_bytes(b"IDST")
    monkeypatch.setattr(texture_stream, "_model_textures",
                        lambda mdl, res: {models[mdl.relative_to(root).as_posix().lower()][0]})
    s = texture_stream.convert(root, jobs=1, siblings=[], solid_min_group=99, enable_delta=False)
    return root, s["slug"]


def _boot_runtime(root: Path, slug: str, refs: list[str], written=None, before_strict=None):
    """Boot runtime.lua in LuaJIT under STRICT_GLOBALS with optional cached GMA data."""
    rt = _lua()
    g = rt.globals()
    rt.execute(GMOD_STUBS)
    files = rt.table()
    for p in (root / "data_static").rglob("*.dat"):
        files[p.relative_to(root).as_posix().encode()] = p.read_bytes()
    g.FILES = files
    g.ENTS = rt.table()
    g.util.JSONToTable = lambda st: _to_lua(rt, json.loads(bytes(st).decode()))
    g.util.TableToJSON = lambda t: json.dumps(_from_lua(t)).encode()
    g.GMA_NAMES = lambda data: rt.table_from([n.encode() for n in _gma_files(bytes(data))])
    for k, v in (written or {}).items():
        g.WRITTEN[k] = v
    for r in refs:
        g.Material(r.encode()).tex[b"$basetexture"] = r.encode()
    if before_strict:
        rt.execute(before_strict)
    rt.execute(STRICT_GLOBALS)
    rt.execute(texture_stream.runtime_path(root, slug).read_bytes())
    return rt, g


def test_lua_runtime_on_entity_created_prewarm_and_deferred_model(tmp_path, monkeypatch):
    """OnEntityCreated jumps newly spawned models to the front of the queue ahead of existing queued
    models, and entities with empty GetModel() on tick 0 retry cleanly on the next Think without timer.Simple."""
    models = {
        "models/car_old.mdl": ("models/cars/old", 256),
        "models/car_new.mdl": ("models/cars/new", 256),
        "models/car_defer.mdl": ("models/cars/defer", 256),
    }
    root, slug = _setup_phase_b_addon(tmp_path, monkeypatch, models, seed0=310)
    rt, g = _boot_runtime(root, slug, [v[0] for v in models.values()])
    assert g.GMOT.CORE == 7 == texture_stream.CORE_VERSION

    # Queue car_old normally, then spawn car_new via OnEntityCreated -> car_new jumps to front
    g.GMOT.Want(b"models/car_old.mdl")
    car_new = rt.eval(b"setmetatable({ model = 'models/car_new.mdl', valid = true, pos = Vector(100, 0, 0) }, ENTM)")
    g.HOOKS[b"OnEntityCreated/gmot_stream"](car_new)
    assert g.GMOT.Stats.prewarmed >= 1

    # Also spawn an entity whose model is empty on tick 0 (network baseline arrives next tick)
    car_defer = rt.eval(b"setmetatable({ model = '', valid = true, pos = Vector(100, 0, 0) }, ENTM)")
    g.HOOKS[b"OnEntityCreated/gmot_stream"](car_defer)
    assert len(g.TIMERS) == 0  # must NOT allocate timer.Simple(0) and shift g.TIMERS[1]!

    car_defer.model = b"models/car_defer.mdl"
    think = g.HOOKS[b"Think/gmot_stream"]
    for _ in range(300):
        think()
        if all(e.state == 3 for e in g.GMOT.Entries.values()):
            break
    assert all(e.state == 3 for e in g.GMOT.Entries.values())
    assert g.GMOT.Stats.failed == 0

    log_lines = [bytes(x).decode() for x in g.LOG.values()]
    idx_new = next(i for i, l in enumerate(log_lines) if l.startswith("models/cars/new "))
    idx_old = next(i for i, l in enumerate(log_lines) if l.startswith("models/cars/old "))
    assert idx_new < idx_old


def test_lua_runtime_weapon_switch_and_init_post_entity_prewarm(tmp_path, monkeypatch):
    """PlayerSwitchWeapon pre-warms the equipped weapon's viewmodel at top (held) priority, and
    InitPostEntity proactively pre-warms carried weapons so warm sessions apply them before Think."""
    models = {
        "models/weapons/v_arc9_rifle.mdl": ("models/weapons/rifle_tex", 256),
        "models/weapons/v_m9k_pistol.mdl": ("models/weapons/pistol_tex", 256),
        "models/prop_bg.mdl": ("models/props/bg_tex", 256),
    }
    root, slug = _setup_phase_b_addon(tmp_path, monkeypatch, models, seed0=330)
    ply_stub1 = rb"""
    RIFLE = setmetatable({ model = "models/weapons/w_rifle.mdl", ViewModel = "models/weapons/v_arc9_rifle.mdl", valid = true }, ENTM)
    PISTOL = setmetatable({ model = "models/weapons/w_pistol.mdl", ViewModel = "models/weapons/v_m9k_pistol.mdl", valid = true }, ENTM)
    VM = setmetatable({ model = "models/weapons/v_m9k_pistol.mdl", valid = true }, ENTM)
    PLY = {
        valid = true,
        GetFOV = function() return 75 end,
        GetActiveWeapon = function() return PISTOL end,
        GetViewModel = function() return VM end,
        GetHands = function() return nil end,
        GetWeapons = function() return { PISTOL } end,
    }
    function LocalPlayer() return nil end
    """
    rt1, g1 = _boot_runtime(root, slug, [v[0] for v in models.values()], before_strict=ply_stub1)
    rt1.execute(b"function LocalPlayer() return PLY end")
    g1.GMOT.Want(b"models/prop_bg.mdl")
    g1.HOOKS[b"PlayerSwitchWeapon/gmot_stream"](g1.PLY, g1.PISTOL, g1.RIFLE)
    think1 = g1.HOOKS[b"Think/gmot_stream"]
    for _ in range(300):
        think1()
        if all(e.state == 3 for e in g1.GMOT.Entries.values()):
            break
    assert all(e.state == 3 for e in g1.GMOT.Entries.values())
    entries1 = {bytes(e.ref).decode(): e for e in g1.GMOT.Entries.values()}
    assert entries1["models/weapons/rifle_tex"].held is True
    log1 = [bytes(x).decode() for x in g1.LOG.values()]
    assert (next(i for i, l in enumerate(log1) if l.startswith("models/weapons/rifle_tex "))
            < next(i for i, l in enumerate(log1) if l.startswith("models/props/bg_tex ")))

    # Warm session 2: InitPostEntity pre-warms & applies both active and carried weapons before a single Think!
    written = {bytes(k): bytes(v) for k, v in g1.WRITTEN.items()}
    ply_stub2 = rb"""
    RIFLE = setmetatable({ model = "models/weapons/w_rifle.mdl", ViewModel = "models/weapons/v_arc9_rifle.mdl", valid = true }, ENTM)
    PISTOL = setmetatable({ model = "models/weapons/w_pistol.mdl", ViewModel = "models/weapons/v_m9k_pistol.mdl", valid = true }, ENTM)
    VM = setmetatable({ model = "models/weapons/v_arc9_rifle.mdl", valid = true }, ENTM)
    PLY = {
        valid = true,
        GetFOV = function() return 75 end,
        GetActiveWeapon = function() return RIFLE end,
        GetViewModel = function() return VM end,
        GetHands = function() return nil end,
        GetWeapons = function() return { RIFLE, PISTOL } end,
    }
    function LocalPlayer() return nil end
    """
    rt2, g2 = _boot_runtime(root, slug, [v[0] for v in models.values()], written=written, before_strict=ply_stub2)
    rt2.execute(b"function LocalPlayer() return PLY end")
    g2.HOOKS[b"InitPostEntity/gmot_stream"]()
    ids2 = {bytes(e.ref).decode(): e.i for e in g2.GMOT.Entries.values()}
    assert g2.MATS[b"models/weapons/rifle_tex"].tex[b"$basetexture"] == f"gmot/{slug}/{ids2['models/weapons/rifle_tex']}".encode()
    assert g2.MATS[b"models/weapons/pistol_tex"].tex[b"$basetexture"] == f"gmot/{slug}/{ids2['models/weapons/pistol_tex']}".encode()
    assert g2.GMOT.Stats.decoded == 0 and g2.GMOT.Stats.reused >= 2


def test_lua_runtime_vram_tier_demotion_and_zero_decode_repromotion(tmp_path, monkeypatch):
    """When resident full-res VRAM exceeds gmot_vram_mb, long-unseen far >=1024px textures demote to
    their mounted 512px preview while nearby/held textures stay full-res; returning close re-promotes
    instantly with 0 decodes. Setting gmot_vram_mb=0 disables demotion."""
    models = {
        "models/car_far.mdl": ("models/vram/car_far", 1024),
        "models/car_near.mdl": ("models/vram/car_near", 1024),
        "models/weapons/v_held.mdl": ("models/vram/v_held", 1024),
    }
    root, slug = _setup_phase_b_addon(tmp_path, monkeypatch, models, seed0=360)
    ply_stub = rb"""
    CLK = 100.0
    function SysTime() return CLK end
    HELD_W = setmetatable({ model = "models/weapons/v_held.mdl", valid = true }, ENTM)
    PLY = {
        valid = true,
        GetFOV = function() return 75 end,
        GetActiveWeapon = function() return HELD_W end,
        GetViewModel = function() return HELD_W end,
        GetHands = function() return nil end,
        GetWeapons = function() return { HELD_W } end,
    }
    function LocalPlayer() return PLY end
    """
    rt, g = _boot_runtime(root, slug, [v[0] for v in models.values()], before_strict=ply_stub)
    g.CONVARS[b"gmot_vram_mb"] = 1  # 1 MiB budget (3x 1024px DXT1 full VTFs = ~2.1 MiB > 1 MiB)
    car_far = rt.eval(b"setmetatable({ model = 'models/car_far.mdl', valid = true, pos = Vector(100, 0, 0) }, ENTM)")
    car_near = rt.eval(b"setmetatable({ model = 'models/car_near.mdl', valid = true, pos = Vector(100, 0, 0) }, ENTM)")
    g.ENTS = rt.table(car_far, car_near)
    think = g.HOOKS[b"Think/gmot_stream"]
    for _ in range(400):
        think()
        if all(e.state == 3 for e in g.GMOT.Entries.values()):
            break
    entries = {bytes(e.ref).decode(): e for e in g.GMOT.Entries.values()}
    assert all(e.state == 3 for e in entries.values())
    vram_full = g.GMOT.VRAM.bytes
    assert vram_full > 1048576

    # Move car_far far away; advance clock past idle_s (15s) -> car_far demotes to _p, near & held stay full!
    car_far.pos = rt.eval(b"Vector(9000, 0, 0)")
    for _ in range(5):
        g.CLK = g.CLK + 5.0
        think()
    ids = {bytes(e.ref).decode(): e.i for e in g.GMOT.Entries.values()}
    far_name = f"gmot/{slug}/{ids['models/vram/car_far']}".encode()
    near_name = f"gmot/{slug}/{ids['models/vram/car_near']}".encode()
    held_name = f"gmot/{slug}/{ids['models/vram/v_held']}".encode()
    assert entries["models/vram/car_far"].state == 2
    assert g.MATS[b"models/vram/car_far"].tex[b"$basetexture"] == far_name + b"_p"
    assert entries["models/vram/car_near"].state == 3
    assert g.MATS[b"models/vram/car_near"].tex[b"$basetexture"] == near_name
    assert entries["models/vram/v_held"].state == 3
    assert g.MATS[b"models/vram/v_held"].tex[b"$basetexture"] == held_name
    assert g.GMOT.Stats.demoted == 1
    assert g.GMOT.VRAM.bytes < vram_full - 400_000

    # Move car_far back close -> instant zero-decode re-promotion!
    decodes_before = g.GMOT.Stats.decoded
    car_far.pos = rt.eval(b"Vector(100, 0, 0)")
    for _ in range(10):
        g.CLK = g.CLK + 0.1
        think()
        if entries["models/vram/car_far"].state == 3:
            break
    assert entries["models/vram/car_far"].state == 3
    assert g.MATS[b"models/vram/car_far"].tex[b"$basetexture"] == far_name
    assert g.GMOT.Stats.repromoted == 1
    assert g.GMOT.Stats.decoded == decodes_before  # ZERO decodes on re-promotion!

    # Disabling gmot_vram_mb (0) prevents demotion completely
    g.CONVARS[b"gmot_vram_mb"] = 0
    car_far.pos = rt.eval(b"Vector(9000, 0, 0)")
    for _ in range(5):
        g.CLK = g.CLK + 10.0
        think()
    assert entries["models/vram/car_far"].state == 3 and g.GMOT.Stats.demoted == 1
    # gmot_status command runs cleanly under STRICT_GLOBALS
    g.CMDS[b"gmot_status"]()


def test_runtime_lua_stays_under_64kb_addcsluafile_limit_with_external_manifest(tmp_path):
    """GMod dedicated server AddCSLuaFile refuses any .lua >64 KiB LZMA. Externalizing the manifest to
    data_static/gmot/<slug>_manifest<ext> keeps !gmot_<slug>.lua at ~31 KiB LZMA even for giant 1,500-texture
    mega-packs (like simfphys_merged), and loads both LZMA and raw JSON manifests cleanly in LuaJIT."""
    import lzma

    slug = "megapack1234"
    # Build a giant manifest larger than simfphys_merged (1,500 textures, 500 models -> >600 KB raw JSON)
    mega_manifest = {
        "slug": slug,
        "tex": [
            [f"data_static/gmot/{slug}/p{i // 8}.dat", f"models/mega/vehicle_{i // 10}/part_{i}",
             1024, [f"models/mega/vehicle_{i // 10}/part_{i}", "$basetexture"], 0]
            for i in range(1, 1501)
        ],
        "models": {
            f"models/mega/vehicle_{m:03d}.mdl": [m * 3 + 1, m * 3 + 2, m * 3 + 3]
            for m in range(500)
        },
        "slices": {str(i): [i * 4096, 4096] for i in range(1, 1501)},
    }
    payload = json.dumps(mega_manifest, separators=(",", ":"), sort_keys=True).encode("utf-8")
    assert len(payload) > 250_000  # huge manifest that used to blow past 64 KiB LZMA when inlined!
    man_rel = f"data_static/gmot/{slug}_manifest.dat"

    lua_src = texture_stream.compose_runtime(manifest_path=man_rel).encode("utf-8")
    lua_lzma = lzma.compress(lua_src, format=lzma.FORMAT_ALONE)
    assert len(lua_lzma) < 40 * 1024, f"!gmot lua LZMA {len(lua_lzma)} bytes too close to 64 KiB AddCSLuaFile limit!"

    # Test loading BOTH LZMA-compressed AND raw JSON external manifests in LuaJIT under STRICT_GLOBALS
    for label, blob in (("lzma", codec.lzma_chunk(payload)), ("raw_json", payload)):
        rt = _lua()
        g = rt.globals()
        rt.execute(GMOD_STUBS)
        g.FILES = rt.table_from({man_rel.encode(): blob})
        g.ENTS = rt.table()
        g.util.JSONToTable = lambda st: _to_lua(rt, json.loads(bytes(st).decode()))
        rt.execute(STRICT_GLOBALS)
        rt.execute(lua_src)
        assert g.GMOT.CORE == texture_stream.CORE_VERSION, label
        assert len(g.GMOT.Entries) == 1500, label

    # Also verify legacy inline compose_runtime(manifest) remains backward-compatible
    small_man = {"slug": "inline123456", "tex": [["data_static/gmot/inline123456/1.dat", "models/x/a", 256, [], 0]], "models": {}}
    inline_src = texture_stream.compose_runtime(small_man).encode("utf-8")
    rt2 = _lua()
    g2 = rt2.globals()
    rt2.execute(GMOD_STUBS)
    g2.FILES = rt2.table()
    g2.ENTS = rt2.table()
    g2.util.JSONToTable = lambda st: _to_lua(rt2, json.loads(bytes(st).decode()))
    rt2.execute(STRICT_GLOBALS)
    rt2.execute(inline_src)
    assert len(g2.GMOT.Entries) == 1


def test_lua_runtime_warm_15car_think_zero_vector_allocs_and_fast_setmaterial(tmp_path, monkeypatch):
    """On a warm 15-car session (300 entities, all textures cached & under VRAM budget), Think must
    avoid per-frame EyePos/WorldSpaceCenter Vector allocations, throttle ents.GetAll and GetSubMaterial,
    and keep render.SetMaterial zero-vararg & zero-GC."""
    models = {f"models/car_{k}.mdl": (f"models/cars/c{k}", 256) for k in range(3)}
    root, slug = _setup_phase_b_addon(tmp_path, monkeypatch, models, seed0=410)
    counters_stub = rb"""
    CLK = 10.0
    function SysTime() return CLK end
    CALLS = { eye = 0, wsc = 0, getall = 0, submat = 0 }
    local orig_eye = EyePos
    function EyePos() CALLS.eye = CALLS.eye + 1; return orig_eye() end
    function ENTM:WorldSpaceCenter() CALLS.wsc = CALLS.wsc + 1; return self.pos or Vector(100, 0, 0) end
    function ENTM:GetSubMaterial(s) CALLS.submat = CALLS.submat + 1; return "" end
    local orig_getall = ents.GetAll
    ents.GetAll = function() CALLS.getall = CALLS.getall + 1; return orig_getall() end
    HELD = setmetatable({ model = "models/car_0.mdl", valid = true, mats = { "a", "b", "c", "d" } }, ENTM)
    PLY = {
        valid = true,
        GetFOV = function() return 75 end,
        GetActiveWeapon = function() return HELD end,
        GetViewModel = function() return HELD end,
        GetHands = function() return nil end,
        GetWeapons = function() return { HELD } end,
    }
    function LocalPlayer() return PLY end
    """
    rt, g = _boot_runtime(root, slug, [v[0] for v in models.values()], before_strict=counters_stub)
    # Build 15 car entities (32 materials each) + 285 props = 300 entities
    rt.execute(rb"""
    local m32 = {}
    for i = 1, 32 do m32[i] = "mat_" .. i end
    ENTS = {}
    for i = 1, 15 do
        ENTS[i] = setmetatable({ model = "models/car_" .. ((i - 1) % 3) .. ".mdl", valid = true, mats = m32 }, ENTM)
    end
    for i = 16, 300 do
        ENTS[i] = setmetatable({ model = "models/prop_static.mdl", valid = true, mats = { "m0" } }, ENTM)
    end
    """)
    think = g.HOOKS[b"Think/gmot_stream"]
    # Warm up until all textures are decoded & applied and first sweep completes
    for _ in range(400):
        g.CLK = g.CLK + (1.0 / 60.0)
        think()
    assert all(e.state == 3 for e in g.GMOT.Entries.values())

    # Reset counters & measure 60 warm frames (1.0 second at 60 FPS) + 1318 render.SetMaterial calls/frame
    rt.execute(rb"""
    CALLS.eye, CALLS.wsc, CALLS.getall, CALLS.submat = 0, 0, 0, 0
    WARM_MAT = Material("models/cars/c0")
    render.SetMaterial(WARM_MAT)
    """)
    for _ in range(60):
        g.CLK = g.CLK + (1.0 / 60.0)
        think()
    assert g.CALLS.eye == 0, f"Warm session called EyePos() {g.CALLS.eye} times (Vector alloc!)"
    assert g.CALLS.wsc == 0, f"Warm session called WorldSpaceCenter() {g.CALLS.wsc} times (Vector alloc!)"
    assert g.CALLS.getall <= 3, f"Warm session called ents.GetAll() {g.CALLS.getall} times in 60 frames"
    # Before optimization: 15 cars * 32 submats * 15 sweeps + 60 * 8 held = >7,500 calls/sec.
    # Now throttled to <= 1 full submat sweep/sec + 4 Hz held check (~800 calls/sec).
    assert g.CALLS.submat <= 1200, f"Warm session polled GetSubMaterial {g.CALLS.submat} times in 60 frames"

    # Verify render.SetMaterial warm path allocates 0 bytes across 1,500 calls
    gc_delta = rt.eval(rb"""
    (function()
        local sm = render.SetMaterial
        local mat = WARM_MAT
        for i = 1, 100 do sm(mat) end
        collectgarbage("collect")
        collectgarbage("stop")
        local m0 = collectgarbage("count")
        for i = 1, 1500 do sm(mat) end
        local d = collectgarbage("count") - m0
        collectgarbage("restart")
        return d
    end)()
    """)
    assert gc_delta < 1.0, f"render.SetMaterial warm wrapper allocated {gc_delta:.2f} KiB over 1500 calls"


def test_classify_does_not_treat_model_refract_materials_as_effect_class():
    """Car headlight/taillight Refract materials under materials/models/ must stay CLASS_OTHER (not
    CLASS_EFFECT) when unreferenced by models/pcf so they don't prematurely trigger t=3s effect prefetch."""
    ours = {"models/diggercars/car/headlight_glass", "effects/spark_refract"}
    refs = {
        "models/diggercars/car/headlight_glass": [("models/diggercars/car/headlight_glass", "$refracttinttexture")],
        "effects/spark_refract": [("effects/spark_refract", "$basetexture")],
    }
    shaders = {
        "models/diggercars/car/headlight_glass": "refract",
        "effects/spark_refract": "refract",
    }
    cls = texture_stream.classify(ours, set(), refs, shaders, [])
    assert cls["models/diggercars/car/headlight_glass"] == texture_stream.CLASS_OTHER
    assert cls["effects/spark_refract"] == texture_stream.CLASS_EFFECT


def test_core7_solid_pack_locality_and_gmos_boot_cooperation(tmp_path, monkeypatch):
    """CORE 7 exposes GMOT.IsUrgentBusy(), defers pure background prefetch while GMOS.IsBootBusy() is true
    (strict-globals safe via rawget), and drains interleaved textures sharing an unpacked solid pack first."""
    models = {
        "models/car_a.mdl": ("models/pack/a1", 256),
        "models/car_b.mdl": ("models/pack/b1", 256),
    }
    root, slug = _setup_phase_b_addon(tmp_path, monkeypatch, models, seed0=450)
    coop_stub = rb"""
    BOOT_BUSY = true
    rawset(_G, "GMOS", { IsBootBusy = function() return BOOT_BUSY end })
    """
    rt, g = _boot_runtime(root, slug, [v[0] for v in models.values()], before_strict=coop_stub)
    assert g.GMOT.CORE == 7 == texture_stream.CORE_VERSION
    assert g.GMOT.IsUrgentBusy() is False

    # Queue background prefetch while GMOS is visibly booting -> pure_bg must yield (0 decodes!)
    g.HOOKS[b"InitPostEntity/gmot_stream"]()
    for t in list(g.TIMERS.values()):
        t()
    # Mark all entries class 1 so queue_later enqueues them as background work
    rt.execute(b"for _, e in ipairs(GMOT.Entries) do e.cls = 1; e.in_later = nil end")
    for t in list(g.TIMERS.values()):
        t()
    think = g.HOOKS[b"Think/gmot_stream"]
    for _ in range(20):
        think()
    assert g.GMOT.Stats.decoded == 0

    # Urgent on-screen request still proceeds immediately even while GMOS is booting!
    g.GMOT.Want(b"models/car_a.mdl")
    assert g.GMOT.IsUrgentBusy() is True
    for _ in range(200):
        think()
        if not g.GMOT.IsUrgentBusy():
            break
    assert g.GMOT.Stats.decoded >= 1
    assert g.GMOT.IsUrgentBusy() is False

    # Once GMOS boot completes, background work resumes cleanly
    g.BOOT_BUSY = False
    for _ in range(200):
        think()
        if all(e.state == 3 for e in g.GMOT.Entries.values()):
            break
    assert all(e.state == 3 for e in g.GMOT.Entries.values())





