"""Tests for the texlab screen-aware VTF engine core (numpy-only modules shipped in the worker)."""
from __future__ import annotations

import os
import struct
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from texlab import bcnp, npsolve  # noqa: E402
from texlab.screen_compress import plan_addon, run  # noqa: E402
from texlab.vtf import image_bytes, read_vtf, truncate_mips, write_vtf, decode_level  # noqa: E402

VTFCMD = Path(os.environ.get("LOCALAPPDATA", "")) / "GmodAddonOptimizer/tools/VTFEdit/1/VTFEdit/VTFCmd.exe"


def random_blocks(rng, n, fmt):
    size = 8 if fmt == 13 else 16
    return rng.integers(0, 256, size=n * size, dtype=np.uint8).tobytes()


def make_vtf(width, height, fmt, rng, flags=0, mips=None):
    """Minimal VTF 7.2 with random BC blocks for every mip level."""
    mips = mips or (max(width, height).bit_length())
    header = bytearray(80)
    header[0:4] = b"VTF\0"
    struct.pack_into("<3I", header, 4, 7, 2, 80)
    struct.pack_into("<HHIHH", header, 16, width, height, flags, 1, 0)
    struct.pack_into("<f", header, 48, 1.0)
    struct.pack_into("<iBiBB", header, 52, fmt, mips, -1, 0, 0)
    struct.pack_into("<H", header, 63, 1)
    data = b""
    for level in reversed(range(mips)):
        w, h = max(1, width >> level), max(1, height >> level)
        nblocks = image_bytes(fmt, w, h) // (8 if fmt == 13 else 16)
        data += random_blocks(rng, nblocks, fmt)
    return bytes(header) + data


def test_bc1_decode_known_block():
    # c0 = pure red (0xF800), c1 = pure blue (0x001F), all indices = 0 then 1 then 2 then 3 per row
    block = struct.pack("<HHI", 0xF800, 0x001F, 0b11111111_10101010_01010101_00000000)
    img = bcnp.decode_bc(block, 4, 4, 13)
    assert tuple(img[0, 0]) == (255, 0, 0, 255)
    assert tuple(img[1, 0]) == (0, 0, 255, 255)
    assert tuple(img[2, 0]) == ((2 * 255 + 0) // 3, 0, (0 + 2 * 0 + 255) // 3, 255)
    assert tuple(img[3, 0]) == (255 // 3, 0, (2 * 255) // 3, 255)


def test_bc3_to_bc1_is_exact_for_rgb():
    rng = np.random.default_rng(1)
    data = random_blocks(rng, 4096, 15)
    # force some equal-endpoint blocks
    arr = bytearray(data)
    for i in range(0, len(arr), 16 * 7):
        arr[i + 10:i + 12] = arr[i + 8:i + 10]
    data = bytes(arr)
    rgb_bc3 = bcnp.decode_bc(data, 256, 64, 15)[..., :3]
    bc1 = bcnp.bc3_to_bc1(data)
    out = bcnp.decode_bc(bc1, 256, 64, 13)
    assert np.array_equal(out[..., :3], rgb_bc3)
    assert (out[..., 3] == 255).all()


def test_truncate_and_write_roundtrip():
    rng = np.random.default_rng(2)
    raw = make_vtf(64, 32, 15, rng)
    v = read_vtf(raw)
    assert (v.width, v.height, v.mip_count) == (64, 32, 7)
    t = read_vtf(truncate_mips(v, 2))
    assert (t.width, t.height, t.mip_count) == (16, 8, 5)
    for level in range(t.mip_count):
        assert t.level_data(level) == v.level_data(level + 2)
    levels = [bcnp.bc3_to_bc1(v.level_data(l)) for l in range(v.mip_count)]
    w = read_vtf(write_vtf(v, 13, v.width, v.height, levels, v.flags))
    assert w.fmt == 13 and w.mip_count == v.mip_count
    assert np.array_equal(decode_level(w, 0)[..., :3], decode_level(v, 0)[..., :3])


@pytest.mark.parametrize("factor", [2, 4, 8])
@pytest.mark.parametrize("wrap", [True, False])
def test_upsample_adjoint(factor, wrap):
    rng = np.random.default_rng(factor)
    x = rng.random((5, 7, 3)).astype(np.float32)
    y = rng.random((5 * factor, 7 * factor, 3)).astype(np.float32)
    lhs = float((npsolve.up(x, factor, wrap, wrap) * y).sum())
    rhs = float((x * npsolve.up_t(y, factor, wrap, wrap)).sum())
    assert abs(lhs - rhs) / abs(lhs) < 1e-5


def test_solver_improves_magnified_reconstruction():
    rng = np.random.default_rng(3)
    H = rng.random((64, 64, 4)).astype(np.float32)
    M1 = H.reshape(32, 2, 32, 2, 4).mean(axis=(1, 3))      # box mip
    L = npsolve.solve(H, M1, 2, alpha=4.0, beta=1.0)
    err_box = float(((npsolve.up(M1, 2, True, True) - H) ** 2).mean())
    err_opt = float(((npsolve.up(L, 2, True, True) - H) ** 2).mean())
    assert err_opt < err_box
    assert L.min() >= 0.0 and L.max() <= 1.0


def _material_only_addon(tmp_path: Path, rng) -> Path:
    root = tmp_path / "addon"
    mat = root / "materials" / "models" / "texlab_test"
    mat.mkdir(parents=True)
    (mat / "opaque.vtf").write_bytes(make_vtf(64, 64, 13, rng))
    (mat / "masked.vtf").write_bytes(make_vtf(64, 64, 15, rng))
    (mat / "plain.vtf").write_bytes(make_vtf(64, 64, 15, rng))
    (mat / "masked.vmt").write_text('"VertexLitGeneric" { "$basetexture" "models/texlab_test/masked" '
                                    '"$blendtintbybasealpha" "1" }')
    (mat / "plain.vmt").write_text('"VertexLitGeneric" { "$basetexture" "models/texlab_test/plain" }')
    (mat / "nomip.vtf").write_bytes(make_vtf(64, 64, 13, rng, flags=0x100, mips=1))
    return root


def test_plan_keeps_alpha_masks_and_routes_fallbacks(tmp_path):
    root = _material_only_addon(tmp_path, np.random.default_rng(4))
    plan = {Path(i.rel).stem: i for i in plan_addon(root)}
    assert plan["masked"].out_fmt == 15            # $blendtintbybasealpha reads the alpha
    assert plan["plain"].out_fmt == 13             # alpha unread -> DXT1
    assert plan["opaque"].drop == 1 and plan["opaque"].reason == "not_seen_by_models"
    # a model texture without mips no model draws: rebuilt alone at the default 2x of unused textures
    assert plan["nomip"].action == "reduce" and plan["nomip"].rebuild == "single" and plan["nomip"].drop == 1
    # outside materials/models/ (HUD, reticles, sprites): still the caller's regular path
    hud = root / "materials" / "vgui" / "hud_nomip.vtf"
    hud.parent.mkdir(parents=True)
    hud.write_bytes(make_vtf(64, 64, 13, np.random.default_rng(14), flags=0x100, mips=1))
    assert {Path(i.rel).stem: i for i in plan_addon(root)}["hud_nomip"].action == "fallback"


@pytest.mark.skipif(not VTFCMD.exists(), reason="VTFCmd not extracted on this machine")
def test_engine_rewrites_valid_smaller_vtfs(tmp_path):
    root = _material_only_addon(tmp_path, np.random.default_rng(5))
    # flagged NOMIP but stored with its mip chain (weapon icons of the 2026-11-10 server test)
    (root / "materials/models/texlab_test/nomip_chain.vtf").write_bytes(
        make_vtf(64, 64, 15, np.random.default_rng(15), flags=0x2100))
    # one level and no flag at all (particle textures of the same test)
    (root / "materials/models/texlab_test/bare_single.vtf").write_bytes(
        make_vtf(64, 64, 13, np.random.default_rng(16), flags=0, mips=1))
    before = {p.name: p.stat().st_size for p in root.rglob("*.vtf")}
    report = run(root, VTFCMD, "q50", jobs=2, report_path=tmp_path / "report.json")
    assert report["after"] < report["before"]
    for p in root.rglob("*.vtf"):
        v = read_vtf(p)
        if p.name in ("opaque.vtf", "plain.vtf", "masked.vtf"):
            assert v.width == 32 and p.stat().st_size < before[p.name]
    assert read_vtf(root / "materials/models/texlab_test/masked.vtf").fmt == 15
    nomip = read_vtf(root / "materials/models/texlab_test/nomip.vtf")
    assert nomip.mip_count == 1 and nomip.width == 32 and nomip.flags & 0x100
    # written as one level: NOLOD and NOMIP, or the game prints a notice and sets them at every load
    chain = read_vtf(root / "materials/models/texlab_test/nomip_chain.vtf")
    bare = read_vtf(root / "materials/models/texlab_test/bare_single.vtf")
    assert chain.mip_count == 1 and chain.width == 32 and bare.mip_count == 1 and bare.width == 32
    for v in (nomip, chain, bare):
        assert v.flags & 0x300 == 0x300
    # textures that keep a mip chain keep their flags
    assert not read_vtf(root / "materials/models/texlab_test/opaque.vtf").flags & 0x200


def test_magnified_map_stays_a_valid_weight_with_huge_pixel_weights():
    from texlab.density import ViewModel
    from texlab.screen_compress import magnified_map
    rng = np.random.default_rng(6)
    n = 5000
    s_eff = rng.uniform(0.5, 400.0, n)
    area = rng.uniform(1e-3, 5e4, n)          # mixes tiny and enormous triangles
    uv = rng.random((n, 2))
    m = magnified_map((s_eff, s_eff * 3.0), area, uv, 1, ViewModel(screen_height=1080), 256, 128, 0.5)
    assert m.shape == (256, 128)
    assert np.isfinite(m).all() and m.min() >= 0.0 and m.max() <= 1.0
    H = rng.random((512, 256, 4)).astype(np.float32)
    M = H.reshape(256, 2, 128, 2, 4).mean(axis=(1, 3))
    L = npsolve.solve(H, M, 2, m * 4.0, np.maximum(1.0 - m, 0.05), iters=10)
    assert np.isfinite(L).all()


def test_lanczos_top_level_has_the_reduced_size_and_valid_range():
    from texlab.screen_compress import lanczos_down
    rng = np.random.default_rng(7)
    H = rng.random((64, 32, 4)).astype(np.float32)
    for factor in (2, 4, 8):
        L = lanczos_down(H, factor)
        assert L.shape == (64 // factor, 32 // factor, 4)
        assert L.min() >= 0.0 and L.max() <= 1.0


# ----------------------------------------------------------------------------- profiles "exact" and "max"

class _SeenAt:
    """texlab.density.TextureUse stand-in: every triangle shows the texture at `s` texels per unit."""

    def __init__(self, s: float, n: int = 64):
        self.s, self.n = s, n
        self.uv = [np.random.default_rng(0).random((n, 2))]

    def arrays(self, anisotropy: float = 16.0):
        return np.full(self.n, float(self.s)), np.ones(self.n)


def _profiles_addon(tmp_path: Path, rng) -> Path:
    root = tmp_path / "addon"
    mat = root / "materials" / "models" / "t"
    mat.mkdir(parents=True)
    for name in ("body", "police_sign", "sign_nm", "skin_ao", "hud", "coarse"):
        (mat / f"{name}.vtf").write_bytes(make_vtf(64, 64, 13, rng))
    (mat / "small.vtf").write_bytes(make_vtf(32, 32, 13, rng))
    (mat / "tiny.vtf").write_bytes(make_vtf(16, 16, 13, rng))
    (mat / "paint.vtf").write_bytes(make_vtf(64, 64, 15, rng))          # DXT5, alpha read by no material
    (mat / "nomip.vtf").write_bytes(make_vtf(64, 64, 13, rng, flags=0x100, mips=1))
    (mat / "rgba.vtf").write_bytes(make_vtf(64, 64, 0, rng, mips=1))     # not DXT
    (mat / "broken.vtf").write_bytes(b"VTF\0 not really")
    (mat / "body.vmt").write_text('"VertexLitGeneric" { "$basetexture" "models/t/body" "$detail" "models/t/skin_ao" }')
    (mat / "paint.vmt").write_text('"VertexLitGeneric" { "$basetexture" "models/t/paint" }')
    return root


# s = 1000 texels/unit: the finest levels are never sampled, not even up close (the density logic alone
# would take these to 8x); s = 1: magnified up close, random blocks carry a lot of detail energy
_USES = {"models/t/body": 1000.0, "models/t/police_sign": 1000.0, "models/t/sign_nm": 1000.0,
         "models/t/skin_ao": 1000.0, "models/t/paint": 1000.0, "models/t/coarse": 1.0}


def _plan(root, profile, monkeypatch):
    from texlab import screen_compress as sc
    monkeypatch.setattr(sc, "collect_usage", lambda _root, **_kw: {k: _SeenAt(s) for k, s in _USES.items()})
    return {Path(i.rel).stem: i for i in plan_addon(root, profile)}


def test_exact_profile_never_reduces_and_never_falls_back(tmp_path, monkeypatch):
    from texlab import screen_compress as sc
    assert {"exact", "max"} <= set(sc.PROFILES)
    root = _profiles_addon(tmp_path, np.random.default_rng(8))
    plan = _plan(root, "exact", monkeypatch)
    assert all(i.drop == 0 for i in plan.values())
    assert not [i for i in plan.values() if i.action not in ("keep", "transcode")]
    assert plan["paint"].action == "transcode" and plan["paint"].out_fmt == 13
    assert {n for n, i in plan.items() if i.action == "transcode"} == {"paint"}
    assert plan["nomip"].reason == "nomip" and plan["rgba"].reason == "non_dxt_format"
    assert plan["broken"].reason.startswith("unreadable")
    # the default profile still routes those files to the regular path
    q50 = _plan(root, "q50", monkeypatch)
    assert {n for n, i in q50.items() if i.action == "fallback"} == {"broken"}
    assert q50["nomip"].rebuild == "single" and q50["rgba"].rebuild == "convert"   # unused model textures: 2x


def test_exact_profile_run_is_pixel_identical(tmp_path):
    root = _profiles_addon(tmp_path, np.random.default_rng(9))
    before = {p.name: p.read_bytes() for p in root.rglob("*.vtf")}
    # nothing is reduced, so VTFCmd is never started
    report = run(root, tmp_path / "VTFCmd-not-needed.exe", "exact", jobs=2, report_path=tmp_path / "report.json")
    assert report["fallback"] == [] and all(r["drop"] == 0 for r in report["rows"])
    for p in root.rglob("*.vtf"):
        if p.name != "paint.vtf":
            assert p.read_bytes() == before[p.name], p.name
    old, new = read_vtf(before["paint.vtf"]), read_vtf(root / "materials/models/t/paint.vtf")
    assert new.fmt == 13 and (new.width, new.height, new.mip_count) == (old.width, old.height, old.mip_count)
    for level in range(old.mip_count):     # alpha is read by no material: the colours are what matters
        assert np.array_equal(decode_level(new, level)[..., :3], decode_level(old, level)[..., :3])
    assert report["after"] < report["before"]


def test_max_profile_drops_at_least_two_levels_and_caps_text_and_detail(tmp_path, monkeypatch):
    root = _profiles_addon(tmp_path, np.random.default_rng(10))
    plan = _plan(root, "max", monkeypatch)
    drops = {n: i.drop for n, i in plan.items() if i.action in ("reduce", "transcode")}
    assert drops == {
        "body": 3, "sign_nm": 3, "paint": 3,      # never sampled up close: 8x
        "police_sign": 2,                          # lettering (file name) stops at 4x
        "skin_ao": 2,                              # used as $detail: stops at 4x
        "coarse": 2, "hud": 2,                     # detail lost up close / not seen by models: 4x
        "small": 2,                                # 32x32: 4x is as far as MIN_SIDE allows
        "tiny": 1,                                 # 16x16: only 2x is possible
        "nomip": 2,                                # unused model texture without mips, NOMIP flag: lettering cap
        "rgba": 2,                                 # unused uncompressed model texture: converted, at least 4x
    }
    assert plan["paint"].out_fmt == 13
    assert {n for n, i in plan.items() if i.action == "fallback"} == {"broken"}
    # same textures with the default profile: 2x unless the density logic proves more
    q50 = _plan(root, "q50", monkeypatch)
    assert q50["hud"].drop == 1 and q50["police_sign"].drop == 3 and q50["coarse"].drop == 1


# ----------------------------------------------------------------------------- texscreen v8 (2026-11-08 test bench)

def test_first_person_models_are_classified(tmp_path):
    from texlab.firstperson import classify
    root = tmp_path / "addon"
    for rel in ("models/weapons/v_gun.mdl", "models/weapons/w_gun.mdl", "models/weapons/acc/scope.mdl",
                "models/weapons/c_arms_test.mdl", "models/vehicles/v_car.mdl", "models/props/thing.mdl"):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"")
    lua = root / "lua" / "weapons" / "my_gun.lua"
    lua.parent.mkdir(parents=True)
    lua.write_text('SWEP.ViewModel = "models/weapons/arc9_x/rifles/ak.mdl"\nSWEP.WorldModel = "models/weapons/w_gun.mdl"\n')
    assert classify(root) == {"models/weapons/v_gun.mdl": "eye", "models/weapons/acc/scope.mdl": "near",
                              "models/weapons/c_arms_test.mdl": "eye", "models/weapons/arc9_x/rifles/ak.mdl": "eye"}


class _SeenFirstPerson(_SeenAt):
    first_person = True


def test_no_mip_and_uncompressed_textures_are_rebuilt_when_models_use_them(tmp_path, monkeypatch):
    from texlab import screen_compress as sc
    root = _profiles_addon(tmp_path, np.random.default_rng(11))
    uses = dict(_USES, **{"models/t/nomip": 1000.0, "models/t/rgba": 1000.0})
    monkeypatch.setattr(sc, "collect_usage", lambda _root, **_kw: {k: _SeenAt(s) for k, s in uses.items()})
    plan = {Path(i.rel).stem: i for i in plan_addon(root, "strong")}
    assert plan["nomip"].rebuild == "single" and plan["nomip"].action == "reduce" and plan["nomip"].drop >= 1
    assert plan["rgba"].rebuild == "convert" and plan["rgba"].out_fmt in (13, 15)
    assert plan["broken"].action == "fallback"
    if not VTFCMD.exists():
        return
    # jobs=1: the stubbed model usage only exists in this process
    report = run(root, VTFCMD, "strong", jobs=1, report_path=tmp_path / "report.json")
    nomip = read_vtf(root / "materials/models/t/nomip.vtf")
    rgba = read_vtf(root / "materials/models/t/rgba.vtf")
    assert nomip.mip_count == 1 and nomip.flags & 0x100 and nomip.width == 64 >> plan["nomip"].drop
    assert rgba.fmt in (13, 15) and rgba.mip_count == 1 and rgba.width == 64 >> plan["rgba"].drop
    assert "materials/models/t/nomip.vtf" not in report["fallback"]


def test_first_person_textures_get_no_forced_reduction(tmp_path, monkeypatch):
    from texlab import screen_compress as sc
    root = _profiles_addon(tmp_path, np.random.default_rng(12))
    for cls, expect in ((_SeenAt, 1), (_SeenFirstPerson, 0)):
        monkeypatch.setattr(sc, "collect_usage", lambda _root, cls=cls, **_kw: {k: cls(s) for k, s in _USES.items()})
        plan = {Path(i.rel).stem: i for i in plan_addon(root, "q50")}
        # "coarse": magnified up close with a lot of detail energy -> 2x for world models, kept in first person
        assert plan["coarse"].drop == expect, cls.__name__
        assert plan["body"].drop == 3                 # never sampled up close: still 8x


def test_planned_reduced_file_matches_what_the_engine_writes():
    """texlab.vtf.planned_reduced_vtf: the header, flags, level count and size of the reduced file, without
    its pixels (what the stream encoder needs from a texture that never became a DXT file)."""
    from texlab.vtf import bc3_blocks_to_bc1, one_level_flags, planned_reduced_vtf
    rng = np.random.default_rng(31)
    v = read_vtf(make_vtf(256, 128, 15, rng, flags=0x2000))
    for out_fmt in (15, 13):                      # a new top level over the original lower mips
        lower = [v.level_data(l) for l in range(2, v.mip_count)]
        if out_fmt == 13:
            lower = [bc3_blocks_to_bc1(b) for b in lower]
        flags = v.flags & ~0x2000 if out_fmt == 13 else v.flags
        real = write_vtf(v, out_fmt, 128, 64, [bytes(image_bytes(out_fmt, 128, 64))] + lower,
                         one_level_flags(flags, 1 + len(lower)))
        planned = planned_reduced_vtf(v, out_fmt, 1, "top")
        assert len(planned) == len(real)
        assert planned[:read_vtf(planned).highres_offset] == real[:read_vtf(real).highres_offset]
    one = read_vtf(make_vtf(64, 64, 13, rng, flags=0, mips=1))        # stored without mips: written alone
    alone = planned_reduced_vtf(one, 13, 1, "alone")
    assert alone == write_vtf(one, 13, 32, 32, [bytes(image_bytes(13, 32, 32))], one_level_flags(one.flags, 1))
    assert read_vtf(alone).mip_count == 1 and read_vtf(alone).flags & 0x300 == 0x300
    chain = read_vtf(planned_reduced_vtf(v, 15, 1, "chain"))          # VTFCmd writes the chain down to 1x1
    assert (chain.width, chain.height, chain.mip_count, chain.fmt) == (128, 64, 8, 15)


def test_vtfcmd_calls_cover_every_image_once_the_most_expensive_first(tmp_path):
    from PIL import Image

    from texlab.screen_compress import _encode_chunks
    sizes = [(1024, 1024)] * 3 + [(256, 256)] * 40 + [(64, 64)] * 100 + [(2048, 1024)]
    pngs = []
    for n, (w, h) in enumerate(sizes):
        p = tmp_path / f"i{n:03d}.png"
        Image.new("RGBA", (w, h)).save(p, compress_level=1)
        pngs.append((p, "DXT5" if n % 3 == 0 else "DXT1"))
    pixels = {p: w * h for (w, h), (p, _f) in zip(sizes, pngs)}
    fmt = dict(pngs)
    for jobs in (1, 4, 18):
        calls = _encode_chunks(pngs, jobs)
        files = [p for _f, _n, chunk in calls for p in chunk]
        assert sorted(files) == sorted(fmt) and len(set(files)) == len(files)
        assert all(1 <= len(chunk) <= 32 and all(fmt[p] == f for p in chunk) for f, _n, chunk in calls)
        assert [n for _f, n, _chunk in calls] == list(range(len(calls)))
        costs = [sum(pixels[p] for p in chunk) for _f, _n, chunk in calls]
        assert costs == sorted(costs, reverse=True)
    # with many processes the largest image runs alone and first; the split does not depend on the order given
    largest = pngs[-1][0]
    assert _encode_chunks(pngs, 18)[0][2] == [largest]
    assert _encode_chunks(pngs, 4) == _encode_chunks(list(reversed(pngs)), 4)


def test_stream_profile_picks_the_textures_that_skip_the_dxt_step(tmp_path):
    """_stream_direct: reduced textures the stream encoder takes go to it from the reduced image; the ones
    it would leave as a VTF, or whose reduced file is not smaller, keep the regular way."""
    from texlab.screen_compress import Item, _stream_direct
    rng = np.random.default_rng(41)

    def item(name, w, h, fmt, drop, out_fmt, **kw):
        path = tmp_path / name
        path.write_bytes(make_vtf(w, h, fmt, rng, **kw))
        return Item(name, name[:-4], path, drop=drop, out_fmt=out_fmt, action="reduce", before=path.stat().st_size)
    big = item("big.vtf", 256, 256, 15, 1, 13)
    small = item("small.vtf", 64, 64, 13, 1, 13)                       # 32 px once reduced: not a stream texture
    single = item("single.vtf", 256, 256, 13, 1, 13, flags=0x100, mips=1)
    chain = item("chain.vtf", 512, 256, 13, 1, 13)
    larger = item("larger.vtf", 128, 128, 13, 0, 15)                   # DXT1 -> DXT5 at the same size: no gain
    exact = item("exact.vtf", 256, 256, 13, 1, 13)
    png = lambda name: tmp_path / f"{name}.png"
    prepared = [(big, None, png("big")), (small, None, png("small")), (single, None, ("alone", png("single"))),
                (chain, None, ("chain", png("chain"))), (larger, None, png("larger")), (exact, None, "truncate"),
                (item("transcode.vtf", 256, 256, 15, 0, 13), None, None)]
    assert _stream_direct(prepared) == {big.path: (str(png("big")), 13, 1, "top"),
                                        single.path: (str(png("single")), 13, 1, "alone"),
                                        chain.path: (str(png("chain")), 13, 1, "chain")}


@pytest.mark.skipif(not VTFCMD.exists(), reason="VTFCmd not extracted on this machine")
def test_stream_profile_reduces_and_streams_in_one_go(tmp_path):
    """A stream profile end to end: every reduced texture is offered to the stream encoder as the reduced
    image; what it takes becomes a blob and a placeholder, what it leaves is written by VTFCmd after all."""
    from tests.test_texture_stream import make_dxt_vtf, smooth_image
    root = tmp_path / "addon"
    mat = root / "materials" / "models" / "texlab_stream"
    mat.mkdir(parents=True)
    (mat / "smooth.vtf").write_bytes(make_dxt_vtf(smooth_image(256, 256), 13))
    (mat / "noise.vtf").write_bytes(make_vtf(256, 256, 13, np.random.default_rng(51)))
    (mat / "tiny.vtf").write_bytes(make_dxt_vtf(smooth_image(64, 64, seed=2), 13))     # 32 px reduced: VTFCmd
    report = run(root, VTFCMD, "stream", jobs=2, report_path=tmp_path / "report.json")
    stream = report["stream"]
    rows = {Path(r["path"]).name: r for r in report["rows"]}
    assert stream["direct"] == 2 and rows["smooth.vtf"]["action"] == "stream"
    assert read_vtf(mat / "smooth.vtf").width <= 16                    # the placeholder
    blobs = sorted((root / "data_static" / "gmot" / stream["slug"]).iterdir())
    from texture_stream import codec
    decoded = [read_vtf(codec.lua_vtf(b.read_bytes())) for b in blobs]
    assert all((d.width, d.height, d.fmt, d.mip_count) == (128, 128, 13, 8) for d in decoded)
    # the noise texture: a blob, or the reduced VTF when the blob would not be smaller
    left = [Path(p).name for p in stream["direct_kept"]]
    assert len(blobs) + len(left) == 2
    if left:
        assert left == ["noise.vtf"] and rows["noise.vtf"]["action"] == "reduce"
        noise = read_vtf(mat / "noise.vtf")
        assert (noise.width, noise.fmt, noise.mip_count) == (128, 13, 8)
    tiny = read_vtf(mat / "tiny.vtf")
    assert (tiny.width, tiny.mip_count) == (32, 6) and rows["tiny.vtf"]["action"] == "reduce"
    # ("after" also counts the Lua runtime the stream adds, larger than this whole fixture)
    assert report["after"] - stream["runtime"] < report["before"]


def test_a_texture_that_fails_in_a_worker_is_prepared_again_alone(tmp_path):
    """A worker process that runs out of memory (or dies, failing the rest of the pool) does not stop the
    run: its textures come back and are prepared in the main process once the pool is gone."""
    from concurrent.futures import Future

    from texlab import screen_compress as sc
    rng = np.random.default_rng(61)
    items = []
    for n in range(4):
        p = tmp_path / f"t{n}.vtf"
        p.write_bytes(make_vtf(64, 64, 13, rng))
        items.append(sc.Item(p.name, p.stem, p, drop=1, out_fmt=13, action="reduce", before=p.stat().st_size))

    class Pool:
        def submit(self, fn, task):
            future = Future()
            if task[0] in (1, 3):
                future.set_exception(MemoryError())
            else:
                future.set_result(fn(task))
            return future
    results, (failed, progress) = sc._prepare_all(items, tmp_path, "lanczos", Pool())
    assert sorted(results) == [0, 2] and [task[0] for task in failed] == [1, 3]
    sc._prepare_rest(failed, progress)
    assert sorted(results) == [0, 1, 2, 3] and all(isinstance(r, Path) and r.is_file() for r in results.values())
    # without a pool everything is done in this process and nothing is left over
    alone, left = sc._prepare_all(items, tmp_path, "lanczos", None)
    assert sorted(alone) == [0, 1, 2, 3] and not left


def test_worker_processes_keep_the_numeric_library_on_one_thread(monkeypatch):
    """texlab.jobs.process_pool: OpenBLAS reserves ~32 MB per thread in every process that loads numpy
    (660 MB each on a 20-thread machine); the workers of a pool start with one."""
    from texlab import jobs
    for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        monkeypatch.delenv(name, raising=False)
    with jobs.process_pool(1) as pool:
        assert pool.submit(os.getenv, "OPENBLAS_NUM_THREADS").result() == "1"
        assert pool.submit(os.getenv, "OMP_NUM_THREADS").result() == "1"
    free = jobs.free_memory_gb()
    assert free is None or free > 0


def test_stream_resolution_codesign_protects_sparse_gauges(tmp_path):
    """_apply_stream_codesign promotes sparse crisp gauges/badges whose fine lines are destroyed by 2x downscale,
    while leaving dense non-gauge textures untouched."""
    from texlab.screen_compress import Item, _apply_stream_codesign
    from tests.test_texture_stream import make_dxt_vtf

    # Sparse crisp tachometer (dark dial + bright 1px white tick marks & rings: 2x downscale drops SSIM < 0.85)
    h, w = 512, 512
    gauge = np.zeros((h, w, 4), dtype=np.float64)
    gauge[..., 3] = 255.0
    for y in range(40, 470, 6):
        gauge[y, 60:450, :3] = 240.0
    for x in range(60, 450, 8):
        gauge[40:470, x, :3] = 240.0
    gauge_path = tmp_path / "tacho_e.vtf"
    gauge_path.write_bytes(make_dxt_vtf(gauge, 13))

    # Dense noisy non-gauge texture
    rng = np.random.default_rng(77)
    rust_path = tmp_path / "rust_skin.vtf"
    rust_path.write_bytes(make_vtf(512, 512, 13, rng))

    it_gauge = Item("materials/models/car/tacho_e.vtf", "models/car/tacho_e", gauge_path,
                    drop=1, out_fmt=13, action="reduce", before=gauge_path.stat().st_size)
    it_rust = Item("materials/models/car/rust_skin.vtf", "models/car/rust_skin", rust_path,
                   drop=1, out_fmt=13, action="reduce", before=rust_path.stat().st_size)
    promoted = _apply_stream_codesign([it_gauge, it_rust])
    assert promoted == 1
    assert it_gauge.drop == 0 and it_gauge.reason == "stream_codesign"
    assert it_rust.drop == 1 and it_rust.action == "reduce"


def test_stream_resolution_codesign_protects_sparse_alpha_reticle_and_nomip(tmp_path):
    """Sparse crisp reticle/scope textures (e.g. ARC9 NOMIP BGRA8888 reticles) stay native resolution
    and keep their uncompressed format (rebuild cleared) when 2x downscale would blur fine lines."""
    from texlab.screen_compress import Item, _apply_stream_codesign
    from tests.test_texture_stream import make_raw_vtf

    h, w = 512, 512
    ret = np.zeros((h, w, 4), dtype=np.float64)
    # Thin 1-2px bright red crosshair & chevron (<2% foreground area)
    ret[255:257, 180:332, :3] = [255.0, 20.0, 20.0]
    ret[180:332, 255:257, :3] = [255.0, 20.0, 20.0]
    ret[255:257, 180:332, 3] = 255.0
    ret[180:332, 255:257, 3] = 255.0
    # Write single-level NOMIP BGRA8888 VTF (fmt=12, flags=0x2300)
    raw = bytearray(make_raw_vtf(ret, 12))
    v = read_vtf(bytes(raw))
    vtf_bytes = write_vtf(v, 12, w, h, [v.level_data(0)], flags=0x2300)
    p = tmp_path / "reticle_chevron.vtf"
    p.write_bytes(vtf_bytes)

    it = Item("materials/models/weapons/optics/reticle_chevron.vtf",
              "models/weapons/optics/reticle_chevron", p,
              drop=1, out_fmt=15, action="reduce", rebuild="convert", before=p.stat().st_size)
    promoted = _apply_stream_codesign([it])
    assert promoted == 1
    assert it.drop == 0 and it.rebuild == "" and it.out_fmt == 12
    assert it.action == "keep" and it.reason == "stream_codesign"


def test_firstperson_detects_attachment_models_from_lua(tmp_path):
    """ATT.Model assignments in weapon attachment Lua files are classified as near first-person models."""
    from texlab import firstperson

    addon = tmp_path / "arc9_att_addon"
    lua_dir = addon / "lua" / "arc9" / "common" / "attachments"
    lua_dir.mkdir(parents=True)
    (lua_dir / "optic_acog.lua").write_text(
        'local ATT = {}\nATT.PrintName = "ACOG"\nATT.Model = "models/weapons/atts/acog.mdl"\n',
        encoding="utf-8",
    )
    classes = firstperson.classify(addon)
    assert classes.get("models/weapons/atts/acog.mdl") == "near"


def test_parse_keyvalues_preserves_double_slash_inside_quoted_texture_path():
    """Regression for ARC9 scope_awp.vmt: '//' inside double quotes is a path separator, NOT a comment."""
    from texlab.materials import parse_keyvalues, normalize_texture_ref

    vmt = (
        '"VertexLitGeneric"\n'
        '{\n'
        '    "$baseTexture" "models/csgo/shared/scope"\n'
        '    "$bumpMap" "models//csgo/shared/scope_normal" // real trailing comment\n'
        '    "$phong" "1"\n'
        '    "$envmap" "env_cubemap"\n'
        '}\n'
    )
    shader, params = parse_keyvalues(vmt)
    assert shader == "vertexlitgeneric"
    assert params["$bumpmap"] == "models//csgo/shared/scope_normal"
    assert normalize_texture_ref(params["$bumpmap"]) == "models/csgo/shared/scope_normal"
    assert params["$phong"] == "1"
    assert params["$envmap"] == "env_cubemap"


def test_vmt_brace_repair_fixes_unclosed_blocks_and_preserves_valid_and_latin1_files(tmp_path):
    """Python texscreen VMT repair mirrors C# VmtSyntaxRepairService: fixes ford_fairlane/chrome_rusty.vmt
    and nested unclosed blocks (simfphys), ignores braces in quotes/comments, refuses min_depth < 0,
    and preserves raw non-UTF-8 bytes verbatim."""
    from texlab.materials import repair_vmt_text, repair_vmt_under, vmt_brace_balance

    # Valid GoldSrc alpha texture with '{' inside quotes and comment with '{'
    valid = '"vertexlitgeneric"\r\n{\r\n\t// original: { x\r\n\t"$basetexture" "halflife/{grate2"\r\n}\r\n'
    assert vmt_brace_balance(valid) == (0, 0)
    assert repair_vmt_text(valid) == (valid, 0)

    # Earlier unmatched '}' (min_depth < 0) must NOT auto-repair even when final depth > 0
    assert vmt_brace_balance('"Shader" { } } {') == (0, -1)
    assert repair_vmt_text('"Shader" { } } { {') == ('"Shader" { } } { {', 0)

    addon = tmp_path / "vmt_addon"
    mat = addon / "materials" / "models" / "diggercars" / "ford_fairlane"
    mat.mkdir(parents=True)
    # Exact chrome_rusty.vmt pattern (missing outer '}')
    chrome_rusty = (
        '"VertexLitGeneric"\r\n{\r\n'
        '\t"$basetexture" "models/DiggerCars/ford_fairlane/chrome_rusty"\r\n'
        '\t"$phong" "1" // comment\r\n'
        '\t"$colorfix" "{255 255 255}"\r\n'
        '\t"Proxies"\r\n\t{\r\n\t\t"Equals"\r\n\t\t{\r\n'
        '\t\t\tsrcVar1 $colorfix\r\n\t\t\tresultVar\t$color\r\n'
        '\t\t}\r\n\t}\r\n\r\n'
    )
    (mat / "chrome_rusty.vmt").write_bytes(chrome_rusty.encode("latin-1"))
    # Nested missing 2 closing braces + non-UTF-8 Latin-1 byte in comment
    nested = (
        b'"VertexlitGeneric"\n{\n\t// coment\xe1rio\n'
        b'\t"$basetexture" "models/test/a"\n\tProxies {\n\t\t"ColorSlot2" { name "x" }\n'
    )
    (mat / "nested2.vmt").write_bytes(nested)
    (mat / "valid.vmt").write_bytes(valid.encode("latin-1"))
    # Include one valid VTF so screen_compress.run executes end-to-end under exact profile (no VTFCmd needed)
    (mat / "a.vtf").write_bytes(make_vtf(32, 32, 13, np.random.default_rng(99)))

    report = run(addon, tmp_path / "no_vtfcmd.exe", "exact", jobs=1, report_path=tmp_path / "rep.json")
    assert report["files"] == 1
    assert vmt_brace_balance((mat / "chrome_rusty.vmt").read_text(encoding="latin-1")) == (0, 0)
    repaired_nested = (mat / "nested2.vmt").read_bytes()
    assert b"\xe1" in repaired_nested
    assert vmt_brace_balance(repaired_nested.decode("latin-1")) == (0, 0)
    assert (mat / "valid.vmt").read_bytes() == valid.encode("latin-1")
    # Second pass is an idempotent no-op
    assert repair_vmt_under(addon) == 0


def test_repair_single_mip_nolod_fixes_unflagged_kept_vtfs_outside_exact(tmp_path):
    """Regression for simfphys spark.vtf: kept single-mip VTFs missing TEXTUREFLAGS_NOLOD (0x200)
    get patched in non-exact profiles while exact stays byte-identical."""
    from texlab.screen_compress import _repair_single_mip_nolod

    addon = tmp_path / "nolod_addon"
    fx = addon / "materials" / "effects" / "simfphys_armed"
    fx.mkdir(parents=True)
    spark = fx / "spark.vtf"
    raw = make_vtf(32, 64, 13, np.random.default_rng(77), flags=0x14C, mips=1)
    spark.write_bytes(raw)
    assert (read_vtf(spark).flags & 0x200) == 0

    # exact profile leaves untouched VTFs byte-identical
    run(addon, tmp_path / "no_vtfcmd.exe", "exact", jobs=1, report_path=tmp_path / "rep_exact.json")
    assert spark.read_bytes() == raw

    # repair helper sets NOLOD bit without altering dimensions/pixels/size
    assert _repair_single_mip_nolod(addon) == 1
    fixed = read_vtf(spark)
    assert (fixed.flags & 0x200) == 0x200 and fixed.flags == (0x14C | 0x200)
    assert spark.stat().st_size == len(raw)
    assert _repair_single_mip_nolod(addon) == 0


def test_builtin_dxt_fallback_runs_without_vtfcmd(tmp_path):
    """Cross-platform (Linux / no VTFCmd): run(..., vtfcmd=None) reduces DXT1, DXT5, NOMIP, and uncompressed VTFs."""
    root = _material_only_addon(tmp_path, np.random.default_rng(21))
    # Build a valid uncompressed RGBA8888 texture with full mip chain (exercises the "chain" fallback path)
    rng = np.random.default_rng(22)
    mips = 7  # 64 -> 1
    hdr = bytearray(80)
    hdr[0:4] = b"VTF\0"
    struct.pack_into("<3I", hdr, 4, 7, 2, 80)
    struct.pack_into("<HHIHH", hdr, 16, 64, 64, 0, 1, 0)
    struct.pack_into("<f", hdr, 48, 1.0)
    struct.pack_into("<iBiBB", hdr, 52, 0, mips, -1, 0, 0)
    struct.pack_into("<H", hdr, 63, 1)
    uncomp_data = b"".join(
        rng.integers(0, 256, size=image_bytes(0, max(1, 64 >> lv), max(1, 64 >> lv)), dtype=np.uint8).tobytes()
        for lv in reversed(range(mips))
    )
    (root / "materials/models/texlab_test/uncomp.vtf").write_bytes(bytes(hdr) + uncomp_data)
    before = {p.name: p.stat().st_size for p in root.rglob("*.vtf")}
    report = run(root, None, "q50", jobs=2, report_path=tmp_path / "nested" / "report.json")
    assert (tmp_path / "nested" / "report.json").is_file()
    assert report["after"] < report["before"]
    for name in ("opaque.vtf", "plain.vtf", "masked.vtf", "nomip.vtf", "uncomp.vtf"):
        p = root / "materials/models/texlab_test" / name
        v = read_vtf(p)
        assert v.width == 32 and v.height == 32 and p.stat().st_size < before[name], name
    assert read_vtf(root / "materials/models/texlab_test/masked.vtf").fmt == 15
    assert read_vtf(root / "materials/models/texlab_test/plain.vtf").fmt == 13
    uncomp = read_vtf(root / "materials/models/texlab_test/uncomp.vtf")
    assert uncomp.fmt in (13, 15) and uncomp.mip_count == 6
    nomip = read_vtf(root / "materials/models/texlab_test/nomip.vtf")
    assert nomip.mip_count == 1 and (nomip.flags & 0x300) == 0x300





