"""Regression and safety tests for Playermodels, NPCs, Ragdolls, c_hands, TFA Weapons,
VJ Base, MDL v49 VTX headers, and hybrid-map guards in SourceAddonOptimizer."""
from __future__ import annotations

import json
import shutil
import struct
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import bsp_repack
import texture_stream
import vtx_tristrip_optimizer
from model_screen import binary as ms_bin
from model_screen import lod as ms_lod
from model_screen.cli import _bsp_static_prop_models, main as modscreen_main
from model_screen.runtime_materials import kept_reasons, runtime_reason, _scan_lua_proxies
from model_stream import encoder as ms_enc
from texlab import firstperson, screen_compress as sc
from texlab.materials import MaterialResolver
from texlab.source_model import load_model
from texlab.vtf import read_vtf, write_vtf
from texture_stream import choose as ts_choose, codec as ts_codec


_STRIPIFIER_NAME = (
    "meshopt_stripify.dll"
    if sys.platform.startswith("win")
    else ("libmeshopt_stripify.dylib" if sys.platform == "darwin" else "libmeshopt_stripify.so")
)
STRIPIFIER_LIB = ROOT / "tools" / "vtx" / _STRIPIFIER_NAME


def _build_synthetic_character_model(
    out_dir: Path,
    stem: str = "char_test",
    *,
    mdl_version: int = 48,
    grid_n: int = 48,
    weighted: bool = True,
    with_flexes: bool = True,
    with_eyeball: bool = True,
    two_strips: bool = True,
    v49_vtx: bool = False,
) -> Path:
    """Build a valid synthetic compiled Source model (MDL + VVD + .dx90.vtx) on a grid mesh
    with configurable MDL version, multi-bone weights, facial flexes, eyeball mesh, multi-strip
    splits, and v49 33/35-byte VTX strip headers."""
    out_dir.mkdir(parents=True, exist_ok=True)
    checksum = 0x42424242

    # Grid mesh 0 (body/face): grid_n x grid_n quads -> 2*(grid_n-1)^2 tris
    xs = np.linspace(-10.0, 10.0, grid_n, dtype=np.float32)
    ys = np.linspace(0.0, 60.0, grid_n, dtype=np.float32)
    gx, gy = np.meshgrid(xs, ys)
    gz = (0.5 * np.sin(gx * 0.4) * np.cos(gy * 0.2)).astype(np.float32)
    n0 = grid_n * grid_n
    pos0 = np.stack([gx.ravel(), gy.ravel(), gz.ravel()], axis=1)
    nrm0 = np.tile(np.array([[0.0, 0.0, 1.0]], np.float32), (n0, 1))
    uv0 = np.stack([(gx.ravel() + 10.0) / 20.0, gy.ravel() / 60.0], axis=1)

    tris0_top = []
    tris0_bot = []
    mid_y = grid_n // 2
    for r in range(grid_n - 1):
        for c in range(grid_n - 1):
            a = r * grid_n + c
            b = a + 1
            d = a + grid_n
            e = d + 1
            bucket = tris0_bot if (two_strips and r < mid_y) else tris0_top
            bucket.append((a, b, d))
            bucket.append((b, e, d))

    # Optional tiny eyeball mesh 1 (24 verts, 12 tris, MESH_IS_EYES = 0x02)
    meshes_spec = [(n0, 0, 12 if with_flexes else 0, 0)]
    eye_verts = []
    eye_tris = []
    if with_eyeball:
        ne = 16
        th = np.linspace(0, 2 * np.pi, ne, endpoint=False, dtype=np.float32)
        ep = np.stack([np.cos(th), np.full(ne, 55.0, np.float32), np.sin(th)], axis=1)
        en = np.tile(np.array([[0.0, 1.0, 0.0]], np.float32), (ne, 1))
        eu = np.stack([0.5 + 0.4 * np.cos(th), 0.5 + 0.4 * np.sin(th)], axis=1)
        eye_verts = (ep, en, eu)
        eye_tris = [(0, i, i + 1) for i in range(1, ne - 1)]
        meshes_spec.append((ne, n0, 4 if with_flexes else 0, ms_lod.VTX_MESH_IS_EYES))
        n_total = n0 + ne
        pos_all = np.concatenate([pos0, ep], axis=0)
        nrm_all = np.concatenate([nrm0, en], axis=0)
        uv_all = np.concatenate([uv0, eu], axis=0)
    else:
        n_total = n0
        pos_all, nrm_all, uv_all = pos0, nrm0, uv0

    # ---- Build VVD (48-byte vertices + 16-byte Vector4D tangents)
    vvd_hdr = bytearray(64)
    vvd_hdr[0:4] = b"IDSV"
    struct.pack_into("<iii", vvd_hdr, 4, 4, checksum, 1)
    struct.pack_into("<8i", vvd_hdr, 16, *([n_total] * 8))
    vstart = 64
    tstart = vstart + n_total * 48
    struct.pack_into("<4i", vvd_hdr, 48, 0, 64, vstart, tstart)

    V = np.zeros((n_total, 48), np.uint8)
    w = np.zeros((n_total, 3), np.float32)
    b3 = np.zeros((n_total, 3), np.uint8)
    nb = np.ones(n_total, np.uint8)
    if weighted:
        # Smooth multi-bone blend across Y
        t_y = np.clip(pos_all[:, 1] / 60.0, 0.0, 1.0)
        w[:, 0] = 1.0 - t_y
        w[:, 1] = t_y
        b3[:, 0] = 0
        b3[:, 1] = 1
        nb[:] = 2
    else:
        w[:, 0] = 1.0
        b3[:, 0] = 0
        nb[:] = 1
    V[:, 0:12] = w.view(np.uint8).reshape(n_total, 12)
    V[:, 12:15] = b3
    V[:, 15] = nb
    f8 = np.concatenate([pos_all, nrm_all, uv_all], axis=1).astype(np.float32)
    V[:, 16:48] = f8.view(np.uint8).reshape(n_total, 32)
    T = np.zeros((n_total, 4), np.float32)
    T[:, 0] = 1.0
    T[:, 3] = 1.0
    vvd_bytes = bytes(vvd_hdr) + V.tobytes() + T.tobytes()

    # ---- Build minimal valid MDL (studiohdr_t + 2 bones + 1 texture + 1 cdmat + 1 skin + 1 bp + 1 model + meshes)
    mdl = bytearray(408)
    mdl[0:4] = b"IDST"
    struct.pack_into("<ii", mdl, 4, mdl_version, checksum)
    name_b = f"models/{stem}.mdl".encode("latin-1")
    mdl[12 : 12 + len(name_b)] = name_b
    struct.pack_into("<i", mdl, 152, 0x40)  # flags (USES_BUMPMAPPING)

    def alloc(n: int) -> int:
        while len(mdl) % 4:
            mdl.append(0)
        p = len(mdl)
        mdl.extend(b"\0" * n)
        return p

    # 2 bones (216 bytes each)
    bone_pos = alloc(2 * 216)
    struct.pack_into("<ii", mdl, 156, 2, bone_pos)
    for bi, bname in enumerate(("root", "spine")):
        bo = bone_pos + bi * 216
        np_off = alloc(len(bname) + 1)
        mdl[np_off : np_off + len(bname)] = bname.encode("latin-1")
        struct.pack_into("<i", mdl, bo, np_off - bo)
        struct.pack_into("<i", mdl, bo + 4, -1 if bi == 0 else 0)
        ptb = np.eye(3, 4, dtype=np.float32)
        struct.pack_into("<12f", mdl, bo + 96, *ptb.ravel().tolist())
        struct.pack_into("<i", mdl, bo + 160, 0x100)

    # 1 texture + 1 cdmaterial + 1 skin family
    tex_pos = alloc(64)
    tn_off = alloc(len("body") + 1)
    mdl[tn_off : tn_off + 4] = b"body"
    struct.pack_into("<i", mdl, tex_pos, tn_off - tex_pos)
    cd_pos = alloc(4)
    cd_str = alloc(len("models/test/") + 1)
    mdl[cd_str : cd_str + len("models/test/")] = b"models/test/"
    struct.pack_into("<i", mdl, cd_pos, cd_str)
    skin_pos = alloc(2)
    struct.pack_into("<h", mdl, skin_pos, 0)
    struct.pack_into("<7i", mdl, 204, 1, tex_pos, 1, cd_pos, 1, 1, skin_pos)

    # bodypart -> model -> meshes
    bp_pos = alloc(16)
    bp_name = alloc(5)
    mdl[bp_name : bp_name + 4] = b"body"
    m_pos = alloc(148)
    meshes_pos = alloc(len(meshes_spec) * 116)
    struct.pack_into("<ii", mdl, 232, 1, bp_pos)
    struct.pack_into("<4i", mdl, bp_pos, bp_name - bp_pos, 1, 1, m_pos - bp_pos)
    struct.pack_into("<5i", mdl, m_pos + 72, len(meshes_spec), meshes_pos - m_pos, n_total, 0, 0)
    if with_eyeball:
        struct.pack_into("<i", mdl, m_pos + 100, 2)
    for k, (mnv, mvo, nflex, _mflags) in enumerate(meshes_spec):
        kb = meshes_pos + k * 116
        struct.pack_into("<5i", mdl, kb, 0, 0, mnv, mvo, nflex)
        struct.pack_into("<8i", mdl, kb + 52, *([mnv] * 8))
    if with_flexes:
        struct.pack_into("<i", mdl, 260, 12)  # numflexdesc
    struct.pack_into("<i", mdl, 76, len(mdl))
    mdl_bytes = bytes(mdl)

    # ---- Build VTX (25/27 or v49 33/35)
    def make_vtx_verts(ids: list[int]) -> np.ndarray:
        arr = np.zeros((len(ids), 9), np.uint8)
        for i, oid in enumerate(ids):
            arr[i, 3] = 2 if weighted else 1
            arr[i, 4] = oid & 0xFF
            arr[i, 5] = (oid >> 8) & 0xFF
            arr[i, 6] = 0
            arr[i, 7] = 1 if weighted else 0
        return arr

    # Mesh 0 strips
    strips0 = []
    verts_parts = []
    idx_parts = []
    vc = ic = 0
    for tri_bucket, bchanges in (
        (tris0_bot, struct.pack("<iiii", 0, 0, 1, 1)),
        (tris0_top, struct.pack("<iiii", 0, 0, 1, 1)),
    ):
        if not tri_bucket:
            continue
        t_arr = np.array(tri_bucket, np.int64)
        u = np.unique(t_arr)
        rem = np.searchsorted(u, t_arr)
        verts_parts.append(make_vtx_verts(u.tolist()))
        idx_parts.append((rem.ravel() + vc).astype(np.uint16))
        strips0.append(
            ms_bin.Strip(
                2 if weighted else 1,
                1,
                bchanges,
                rem.size,
                ic,
                len(u),
                vc,
            )
        )
        vc += len(u)
        ic += rem.size

    sg_flags0 = 7 if with_flexes else 2
    vtx_meshes = [
        ms_bin.Mesh(
            0,
            [
                ms_bin.StripGroup(
                    sg_flags0,
                    np.concatenate(verts_parts, axis=0),
                    np.concatenate(idx_parts, axis=0),
                    strips0,
                )
            ],
        )
    ]
    if with_eyeball:
        et = np.array(eye_tris, np.int64)
        eu = np.unique(et)
        er = np.searchsorted(eu, et)
        vtx_meshes.append(
            ms_bin.Mesh(
                ms_lod.VTX_MESH_IS_EYES,
                [
                    ms_bin.StripGroup(
                        7 if with_flexes else 2,
                        make_vtx_verts(eu.tolist()),
                        er.ravel().astype(np.uint16),
                        [ms_bin.Strip(1, 1, struct.pack("<ii", 0, 0), er.size, 0, len(eu), 0)],
                    )
                ],
            )
        )

    vtx_hdr = bytearray(36)
    struct.pack_into("<iiHHiiiiii", vtx_hdr, 0, 7, 32, 53, 3, 3, checksum, 1, 0, 1, 36)
    vtx = ms_bin.Vtx(
        bytes(vtx_hdr),
        [[[ms_bin.Lod(0.0, vtx_meshes)]]],
        b"\0" * 8,
        sg_stride=33 if v49_vtx else 25,
        strip_stride=35 if v49_vtx else 27,
    )
    vtx_bytes = ms_bin.write_vtx(vtx)

    mdl_p = out_dir / f"{stem}.mdl"
    mdl_p.write_bytes(mdl_bytes)
    (out_dir / f"{stem}.vvd").write_bytes(vvd_bytes)
    (out_dir / f"{stem}.dx90.vtx").write_bytes(vtx_bytes)
    return mdl_p


def _make_vtf(w: int, h: int, fmt: int = 13, flags: int = 0, faces: int = 1, seed: int = 0) -> bytes:
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:h, 0:w] / max(w, h)
    r = 120.0 + 70.0 * np.sin(5.0 * xx + seed) * np.cos(4.0 * yy)
    g = 110.0 + 60.0 * np.cos(4.0 * xx + 2.0 * yy + seed)
    b = 95.0 + 65.0 * (xx * yy)
    a = 128.0 + 110.0 * np.sin(6.0 * xx + seed)
    img = np.clip(np.stack([r, g, b, a], axis=-1) + rng.normal(0.0, 2.0, (h, w, 4)), 0, 255)
    if fmt in (13, 15):
        mips = max(w, h).bit_length() if faces == 1 else 1
        hdr = bytearray(80)
        hdr[0:4] = b"VTF\0"
        struct.pack_into("<3I", hdr, 4, 7, 2, 80)
        struct.pack_into("<HHIHH", hdr, 16, w, h, flags | (0x4000 if faces > 1 else 0), 1, 0)
        struct.pack_into("<f", hdr, 48, 1.0)
        struct.pack_into("<iBiBB", hdr, 52, fmt, mips, -1, 0, 0)
        struct.pack_into("<H", hdr, 63, 1)
        template = read_vtf(bytes(hdr) + b"\0" * 10_000_000)
        if faces == 1:
            levels, cur, cw, ch = [], img, w, h
            for m in range(mips):
                cb = ts_codec.lua_dxt1(ts_codec.blocks(cur[..., :3], cw, ch))
                if fmt == 15:
                    ab = ts_codec.lua_alpha(ts_codec.blocks(cur[..., 3:4], cw, ch)[..., 0])
                    levels.append(np.concatenate([ab, cb], 1).tobytes())
                else:
                    levels.append(cb.tobytes())
                if m < mips - 1:
                    nxt = [ts_codec.down2(cur[..., c], cw, ch) for c in range(4)]
                    cur, cw, ch = np.stack([n[0] for n in nxt], -1), nxt[0][1], nxt[0][2]
            return write_vtf(template, fmt, w, h, levels, flags=flags)
        cb = ts_codec.lua_dxt1(ts_codec.blocks(img[..., :3], w, h)).tobytes()
        return bytes(hdr) + (cb * faces)
    # Uncompressed BGR888 (fmt=3) or BGRA8888 (fmt=12), 1 mip
    hdr = bytearray(80)
    hdr[0:4] = b"VTF\0"
    struct.pack_into("<3I", hdr, 4, 7, 2, 80)
    struct.pack_into("<HHIHH", hdr, 16, w, h, flags | 0x300, 1, 0)
    struct.pack_into("<f", hdr, 48, 1.0)
    struct.pack_into("<iBiBB", hdr, 52, fmt, 1, -1, 0, 0)
    struct.pack_into("<H", hdr, 63, 1)
    bpp = 3 if fmt == 3 else 4
    px = img[..., :bpp].astype(np.uint8).tobytes()
    return bytes(hdr) + px


# ------------------------------------------------------------------ 1. MDL v49 33/35-byte VTX support

def test_mdl_v49_vtx_parse_load_and_tristrip_roundtrip(tmp_path):
    mdl = _build_synthetic_character_model(
        tmp_path, "wolf_v49", mdl_version=49, grid_n=12, with_eyeball=False, two_strips=False, v49_vtx=True
    )
    vtx_p = tmp_path / "wolf_v49.dx90.vtx"
    # Even a single-mesh, single-strip v49 VTX must parse cleanly with mdl_version=49 and auto-detect
    parsed = ms_bin.parse_vtx(vtx_p.read_bytes(), mdl_version=49)
    assert parsed.sg_stride == 33 and parsed.strip_stride == 35
    sm = load_model(mdl)
    assert len(sm.meshes) == 1 and len(sm.meshes[0].triangles) == 2 * 11 * 11

    # Multi-mesh/multi-strip v49 VTX must auto-detect 33/35 without mdl_version, build multi-LODs
    # in TRI_LIST (0x01), and be skipped by vtx_tristrip_optimizer (since flag 0x02 means
    # STRIP_IS_QUADLIST_REG on v49 and causes invisible models in GMod x64!).
    mdl2 = _build_synthetic_character_model(
        tmp_path, "wolf_v49_multi", mdl_version=49, grid_n=40, with_eyeball=True, two_strips=True, v49_vtx=True
    )
    vtx2_p = tmp_path / "wolf_v49_multi.dx90.vtx"
    vtx2_raw = vtx2_p.read_bytes()
    parsed2 = ms_bin.parse_vtx(vtx2_raw)
    assert parsed2.sg_stride == 33 and parsed2.strip_stride == 35
    with pytest.raises(vtx_tristrip_optimizer.VtxOptimizeError, match="QUADLIST_REG"):
        vtx_tristrip_optimizer.optimize_vtx_bytes(vtx2_raw, STRIPIFIER_LIB)
    tree_sum = vtx_tristrip_optimizer.optimize_tree(tmp_path, STRIPIFIER_LIB)
    assert tree_sum.failed_files == 0 and tree_sum.skipped_files >= 2
    assert vtx2_p.read_bytes() == vtx2_raw

    # Skinned multi-LOD builder on MDL v49 must keep TRI_LIST (0x01), 33/35 strides, EOF topologyOffset, and 0x40 HASSHADOWLOD
    built = ms_lod.build_skinned_lods(mdl2, min_tris=1000)
    assert built is not None
    m_b, v_b, x_b, st = built
    assert struct.unpack_from("<i", m_b, 152)[0] & 0x00000040
    pv_v49 = ms_bin.parse_vtx(x_b, mdl_version=49)
    assert pv_v49.sg_stride == 33 and pv_v49.strip_stride == 35
    for ld in pv_v49.bodyparts[0][0]:
        for mesh in ld.meshes:
            for grp in mesh.groups:
                assert all(s.flags == 1 for s in grp.strips)
    out2 = tmp_path / "v49_out"
    out2.mkdir()
    (out2 / "wolf_v49_multi.mdl").write_bytes(m_b)
    (out2 / "wolf_v49_multi.vvd").write_bytes(v_b)
    (out2 / "wolf_v49_multi.dx90.vtx").write_bytes(x_b)
    sm2 = load_model(out2 / "wolf_v49_multi.mdl")
    assert len(sm2.meshes) == 2 and len(sm2.meshes[0].triangles) == 2 * 39 * 39


# ------------------------------------------------------------------ 2. Flex, Eyeball & Skinned LOD Builder

def test_gmos_rejects_flexed_and_eyeball_models_even_when_rigid(tmp_path):
    m_flex = _build_synthetic_character_model(
        tmp_path, "rigid_flex", grid_n=10, weighted=False, with_flexes=True, with_eyeball=False
    )
    ok, why = ms_enc.eligible(m_flex)
    assert not ok and "flex" in why

    m_eye = _build_synthetic_character_model(
        tmp_path, "rigid_eye", grid_n=10, weighted=False, with_flexes=False, with_eyeball=True
    )
    ok2, why2 = ms_enc.eligible(m_eye)
    assert not ok2 and "eyeball" in why2


def test_build_skinned_lods_preserves_lod0_flexes_weights_and_builds_shadow_lod(tmp_path):
    mdl = _build_synthetic_character_model(
        tmp_path, "survivor_pm", grid_n=50, weighted=True, with_flexes=True, with_eyeball=True, two_strips=True
    )
    orig_vvd = (tmp_path / "survivor_pm.vvd").read_bytes()
    orig_model = load_model(mdl)

    built = ms_lod.build_skinned_lods(mdl)
    assert built is not None
    mdl_b, vvd_b, vtx_b, st = built

    assert st["lods_built"] >= 3 and st["has_shadow_lod"] is True
    assert st["vertices_before"] == st["vertices_after"]
    # LOD0 triangle count untouched; LOD1..LOD3 strictly decreasing; Shadow LOD < 50% LOD0
    lt = st["lod_tris"]
    assert lt[0] == orig_model.triangle_count
    assert lt[1] < lt[0] and lt[-1] < lt[0] * 0.55

    # VVD vertex + tangent payload MUST be 100% byte-identical (flex delta indices preserved!)
    assert vvd_b[64:] == orig_vvd[64:]
    assert struct.unpack_from("<i", vvd_b, 12)[0] == 1 + st["lods_built"]
    # MDL HASSHADOWLOD flag (0x40 = bit 6 in Valve studio.h) set
    assert ms_lod.STUDIOHDR_FLAGS_HASSHADOWLOD == 0x00000040
    assert struct.unpack_from("<i", mdl_b, 152)[0] & 0x00000040

    # Parse generated VTX: LOD0 retains FLEXED|HWSKINNED|DELTA_FLEXED (7), LOD1+ clears flex bits -> HWSKINNED (2)
    vtx_tree = ms_bin.parse_vtx(vtx_b)
    lods = vtx_tree.bodyparts[0][0]
    assert len(lods) == 1 + st["lods_built"]
    assert lods[0].switch_point == 0.0 and lods[-1].switch_point == -1.0
    assert lods[0].meshes[0].groups[0].flags == 7
    assert all(ld.meshes[0].groups[0].flags == 2 for ld in lods[1:])
    # Eyeball mesh preserved intact across all LODs
    assert all(len(ld.meshes[1].groups[0].indices) == len(lods[0].meshes[1].groups[0].indices) for ld in lods)

    # Stripifying the multi-LOD VTX must succeed and keep load_model() geometry identical on LOD0
    cand_vtx, rep = vtx_tristrip_optimizer.optimize_vtx_bytes(vtx_b, STRIPIFIER_LIB)
    assert rep.saved_bytes > 0
    out_dir = tmp_path / "verify"
    out_dir.mkdir()
    (out_dir / "survivor_pm.mdl").write_bytes(mdl_b)
    (out_dir / "survivor_pm.vvd").write_bytes(vvd_b)
    (out_dir / "survivor_pm.dx90.vtx").write_bytes(cand_vtx)
    after_model = load_model(out_dir / "survivor_pm.mdl")
    assert len(after_model.meshes) == len(orig_model.meshes)
    for ma, mb in zip(orig_model.meshes, after_model.meshes):
        assert np.array_equal(ma.positions, mb.positions)
        assert len(ma.triangles) == len(mb.triangles)


# ------------------------------------------------------------------ 3. c_hands, Playermodels & BSP sprp Guard

def test_firstperson_detects_addvalidhands_and_character_models(tmp_path):
    addon = tmp_path / "pm_pack"
    (addon / "lua" / "autorun").mkdir(parents=True)
    (addon / "lua" / "autorun" / "pm.lua").write_text(
        'player_manager.AddValidModel("Gray Wolf", "models/kemono/gray_wolf_player.mdl")\n'
        'player_manager.AddValidHands("Gray Wolf", "models/kemono/gray_wolf_arms.mdl", 0, "00000000")\n'
        'list.Set("NPC", "npc_wolf", { Name = "Wolf", Class = "npc_citizen", Model = "models/kemono/gray_wolf_npc.mdl" })\n',
        encoding="utf-8",
    )
    fp = firstperson.classify(addon)
    assert fp.get("models/kemono/gray_wolf_arms.mdl") == "eye"
    chars = firstperson.character_models(addon)
    assert chars == {
        "models/kemono/gray_wolf_player.mdl",
        "models/kemono/gray_wolf_arms.mdl",
        "models/kemono/gray_wolf_npc.mdl",
    }


def test_modscreen_never_streams_playermodel_or_bsp_static_prop(tmp_path):
    addon = tmp_path / "hybrid_pack"
    _build_synthetic_character_model(
        addon / "models" / "chars", "rigid_pm", grid_n=50, weighted=False, with_flexes=False, with_eyeball=False
    )
    _build_synthetic_character_model(
        addon / "models" / "props", "tree", grid_n=12, weighted=False, with_flexes=False, with_eyeball=False, two_strips=False
    )
    (addon / "lua" / "autorun").mkdir(parents=True)
    (addon / "lua" / "autorun" / "pm.lua").write_text(
        'player_manager.AddValidModel("RigidPM", "models/chars/rigid_pm.mdl")\n',
        encoding="utf-8",
    )
    # Build minimal VBSP with lump 35 ("sprp") listing models/props/tree.mdl
    sprp_raw = struct.pack("<i", 1) + b"models/props/tree.mdl".ljust(128, b"\0")
    sprp_lz = bsp_repack.valve_lzma(sprp_raw)
    hdr_len = 8 + 64 * 16 + 4
    game_ofs = hdr_len
    sprp_ofs = game_ofs + 4 + 16
    bsp = bytearray(sprp_ofs + len(sprp_lz))
    bsp[0:4] = b"VBSP"
    struct.pack_into("<i", bsp, 4, 20)
    struct.pack_into("<iiii", bsp, 8 + 35 * 16, game_ofs, 20 + len(sprp_lz), 0, 0)
    struct.pack_into("<i", bsp, game_ofs, 1)
    struct.pack_into("<iHHii", bsp, game_ofs + 4, 1936749168, 1, 5, sprp_ofs, len(sprp_lz))
    bsp[sprp_ofs:] = sprp_lz
    (addon / "maps").mkdir(parents=True)
    (addon / "maps" / "test_map.bsp").write_bytes(bytes(bsp))

    assert _bsp_static_prop_models(addon) == {"models/props/tree.mdl"}
    assert modscreen_main([str(addon), "--suffix", "_opt", "--profile", "stream", "--stream-min-kb", "0", "--jobs", "1"]) == 0
    summary = json.loads((tmp_path / "hybrid_pack_opt_work" / "logs" / "modscreen_summary.json").read_text())
    assert summary["failed"] == 0
    assert summary["streamed"] == 0  # neither rigid playermodel nor BSP static prop may be GMOS-streamed!
    pm_row = next(r for r in summary["rows"] if r["model"].endswith("rigid_pm.mdl"))
    assert pm_row.get("lods_built", 0) >= 3


# ------------------------------------------------------------------ 4. TFA Dynamic Proxies

def test_runtime_materials_catches_tfa_dynamic_proxies_without_blocking_car_paint(tmp_path):
    addon = tmp_path / "tfa_pack"
    mat = addon / "materials" / "models" / "tfa"
    mat.mkdir(parents=True)
    (mat / "stat_digit.vmt").write_text(
        '"VertexLitGeneric" { "$basetexture" "models/tfa/d" "$alphatest" 1 "Proxies" { "TFA_CSGO_StatTrakDigit" { "resultVar" "$frame" } } }'
    )
    (mat / "rt_scope.vmt").write_text(
        '"VertexLitGeneric" { "$basetexture" "models/tfa/s" "Proxies" { "TFA_RTScope" { } } }'
    )
    (mat / "aug_glass.vmt").write_text(
        '"UnlitGeneric" { "$additive" 1 "Proxies" { "IronSightAmount" { "resultVar" "$alpha" } } }'
    )
    (mat / "car_paint.vmt").write_text(
        '"VertexLitGeneric" { "$basetexture" "models/tfa/p" "Proxies" { "CustomCarPaint" { "resultVar" "$color2" } } }'
    )
    lua = addon / "lua" / "autorun" / "client"
    lua.mkdir(parents=True)
    (lua / "proxies.lua").write_text(
        'matproxy.Add({ name = "TFA_CSGO_StatTrakDigit", bind = function(self, mat, ent) mat:SetInt(self.ResultVar, 3) end })\n'
        'matproxy.Add({ name = "TFA_RTScope", bind = function(self, mat, ent) mat:SetTexture("$basetexture", rt) end })\n'
        'matproxy.Add({ name = "CustomCarPaint", bind = function(self, mat, ent) mat:SetVector("$color2", col) end })\n'
    )
    res = MaterialResolver([addon])
    wanted = {"tfa_csgo_stattrakdigit", "tfa_rtscope", "ironsightamount", "customcarpaint"}
    all_p, dyn_p = _scan_lua_proxies([addon], wanted)
    assert "tfa_csgo_stattrakdigit" in dyn_p and "tfa_rtscope" in dyn_p
    assert "customcarpaint" in all_p and "customcarpaint" not in dyn_p

    assert runtime_reason(res.material("models/tfa/stat_digit"), all_p, dyn_p) is not None
    assert runtime_reason(res.material("models/tfa/rt_scope"), all_p, dyn_p) is not None
    assert runtime_reason(res.material("models/tfa/aug_glass"), all_p, dyn_p) is not None
    assert runtime_reason(res.material("models/tfa/car_paint"), all_p, dyn_p) is None


# ------------------------------------------------------------------ 5. Texture Safety (EyeRefract, LUT, Decals, Skybox/Maps, PlayerColor)

def test_texscreen_and_gmot_protect_eyerefract_luts_decals_and_map_cubemaps(tmp_path):
    addon = tmp_path / "pm_tex_pack"
    (addon / "maps").mkdir(parents=True)
    (addon / "maps" / "gm_test.bsp").write_bytes(b"VBSP" + b"\0" * 16)
    m = addon / "materials"
    (m / "models" / "pm").mkdir(parents=True)
    (m / "skybox").mkdir(parents=True)
    (m / "maps" / "gm_test").mkdir(parents=True)
    (m / "decals").mkdir(parents=True)

    # Protected textures
    (m / "models/pm/iris.vtf").write_bytes(_make_vtf(128, 128, fmt=15, seed=1))
    (m / "models/pm/cornea.vtf").write_bytes(_make_vtf(128, 128, fmt=12, seed=2))
    (m / "models/pm/lightwarp.vtf").write_bytes(_make_vtf(256, 16, fmt=3, seed=3))
    (m / "models/pm/eye_small.vtf").write_bytes(_make_vtf(128, 128, fmt=15, seed=4))
    (m / "skybox/sky_test.vtf").write_bytes(_make_vtf(256, 256, fmt=13, seed=5))
    (m / "maps/gm_test/cubemapdefault.vtf").write_bytes(_make_vtf(64, 64, fmt=13, faces=6, seed=6))
    (m / "decals/blood1.vtf").write_bytes(_make_vtf(256, 256, fmt=15, seed=7))
    # Regular body texture (should be streamed normally!)
    (m / "models/pm/body.vtf").write_bytes(_make_vtf(256, 256, fmt=13, seed=8))

    (m / "models/pm/eyeball.vmt").write_text(
        '"EyeRefract" { "$Iris" "models/pm/iris" "$CorneaTexture" "models/pm/cornea" }'
    )
    (m / "models/pm/skin.vmt").write_text(
        '"VertexLitGeneric" { "$basetexture" "models/pm/body" "$lightwarptexture" "models/pm/lightwarp" '
        '"$blendtintbybasealpha" "1" "Proxies" { "PlayerWeaponColorStatic" { "resultVar" "$color2" } } }'
    )
    (m / "models/pm/simple_eye.vmt").write_text(
        '"Eyes" { "$basetexture" "models/pm/eye_small" }'
    )
    (m / "decals/blood1.vmt").write_text(
        '"DecalModulate" { "$basetexture" "decals/blood1" "$decal" 1 "$decalscale" 0.15 }'
    )

    # 1. texscreen plan must NEVER reduce or DXT-convert protected textures or decals
    items = {it.ref: it for it in sc.plan_addon(addon, profile="stream", jobs=1)}
    for protected_ref in (
        "models/pm/iris",
        "models/pm/cornea",
        "models/pm/lightwarp",
        "models/pm/eye_small",
        "skybox/sky_test",
        "maps/gm_test/cubemapdefault",
        "decals/blood1",
    ):
        assert items[protected_ref].drop == 0, f"{protected_ref} was reduced!"
        assert items[protected_ref].rebuild == "", f"{protected_ref} was converted!"

    # 2. PlayerWeaponColorStatic proxy must preserve full blendtint alpha weight = 1.0
    res = MaterialResolver([addon])
    uses = ts_choose.alpha_uses(ts_choose.read_vmts(res), [addon], res)
    assert uses["models/pm/body"]["w"] == 1.0

    # 3. GMOT convert must skip skybox/, maps/, LUTs, EyeRefract, and small Eyes, while streaming body & decal
    before_bytes = {
        ref: (m / f"{ref}.vtf").read_bytes()
        for ref in (
            "models/pm/iris",
            "models/pm/cornea",
            "models/pm/lightwarp",
            "models/pm/eye_small",
            "skybox/sky_test",
            "maps/gm_test/cubemapdefault",
        )
    }
    summary = texture_stream.convert(addon, jobs=1, siblings=[])
    assert summary["kept"].get("map_sky") == 2
    assert summary["kept"].get("lut") == 2  # lightwarp + cornea
    assert summary["kept"].get("eye_refract") == 1  # iris
    assert summary["kept"].get("eye_small") == 1  # eye_small
    for ref, raw0 in before_bytes.items():
        assert (m / f"{ref}.vtf").read_bytes() == raw0, f"GMOT modified protected {ref}!"
    assert summary["streamed"] >= 1


def test_gmos_write_runtime_avoids_slug_collision_on_same_folder_name(tmp_path):
    """Two distinct addons that happen to share folder name 'addon' must get distinct GMOS slugs."""
    import model_stream
    a1 = tmp_path / "a1"
    a2 = tmp_path / "a2"
    f1 = model_stream.write_runtime(a1, {"models/pack_a/prop1.mdl": "data_static/gmo/aaaa.dat"}, "addon")
    f2 = model_stream.write_runtime(a2, {"models/pack_b/prop2.mdl": "data_static/gmo/bbbb.dat"}, "addon")
    lua1 = [p.name for p in f1 if p.suffix == ".lua"]
    lua2 = [p.name for p in f2 if p.suffix == ".lua"]
    assert set(lua1).isdisjoint(set(lua2)), f"GMOS Lua slug collision: {lua1} vs {lua2}"
    man1 = [p.name for p in f1 if p.name.startswith("m_")]
    man2 = [p.name for p in f2 if p.name.startswith("m_")]
    assert set(man1).isdisjoint(set(man2)), f"GMOS manifest collision: {man1} vs {man2}"
