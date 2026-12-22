"""Map frame-rate edits (map_fps.py): spawnflags of the entities measured as expensive, per level; every other
byte of the map stays as it was, and the rebuilt map passes the byte-for-byte check."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import batch_build_map_bsp  # noqa: E402
import batch_scan_map_bsp  # noqa: E402
import bsp_repack  # noqa: E402
import map_fps  # noqa: E402
from test_map_compress import make_bsp  # noqa: E402

ENTS = (b'{\n"classname" "worldspawn"\n}\n'
        b'{\n"classname" "point_spotlight"\n"spawnflags" "1"\n}\n'
        b'{\n"classname" "point_spotlight"\n"spawnflags" "3"\n}\n'
        b'{\n"classname" "point_spotlight"\n}\n'
        b'{\n"classname" "prop_physics"\n"model" "models/props/crate.mdl"\n}\n\x00')


def test_spotlights_lose_their_dynamic_light_and_nothing_else_changes():
    src = make_bsp({}, entities=ENTS)
    out, report = map_fps.apply(src, "max")
    assert report["entities"]["spotlights_dynamic_light_off"] == 2
    L = bsp_repack.lumps(out)
    e = bsp_repack.lump_data(out, L, 0)
    assert e.count(b'"spawnflags" "3"') == 2 and e.count(b'"spawnflags" "2"') == 1
    assert e.replace(b'"spawnflags" "3"', b"").replace(b'\n"spawnflags" "2"\n', b"\n").count(b"point_spotlight") == 3
    A = bsp_repack.lumps(src)
    for i in range(64):
        if i not in (0, 35):                        # 35: same data, its absolute offsets moved with it
            assert bsp_repack.lump_data(src, A, i) == bsp_repack.lump_data(out, L, i), i
    assert bsp_repack.verify(out, bsp_repack.repack(out)) == []


def test_no_level_or_nothing_to_change_leaves_the_map_byte_for_byte():
    src = make_bsp({}, entities=ENTS)
    assert map_fps.apply(src, "none")[0] == src
    once = map_fps.apply(src, "balanced")[0]
    again, report = map_fps.apply(once, "balanced")
    assert again == once and report["entities"]["spotlights_dynamic_light_off"] == 0


class _Contents:
    """Stand-in for PointContents: solid below z = 0."""
    def solid(self, p):
        return p[2] < 0


def test_world_glow_sprites_become_additive_unless_embedded_or_parented():
    """Render mode 9 -> 5 for a sprite in open air; kept for one whose centre is inside solid world brushes
    (ttt_minecraft_haven's glowstone: an additive sprite there disappears), one with a parent, and the
    screen-sized "Glow" mode 3."""
    ents = (b'{\n"classname" "env_sprite"\n"origin" "0 0 64"\n"rendermode" "9"\n}\n'
            b'{\n"classname" "env_sprite"\n"origin" "0 0 -8"\n"rendermode" "9"\n}\n'
            b'{\n"classname" "env_sprite"\n"origin" "0 0 64"\n"rendermode" "9"\n"parentname" "door"\n}\n'
            b'{\n"classname" "env_sprite"\n"origin" "0 0 64"\n"rendermode" "3"\n}\n\x00')
    out, report = map_fps.plan_entities(ents, "balanced", _Contents())
    assert report["sprites_glow_to_additive"] == 1 and report["sprites_kept_inside_solid"] == 1
    assert report["sprites_kept_parented"] == 1
    blocks = out.split(b"}\n")
    assert b'"rendermode" "5"' in blocks[0]
    assert b'"rendermode" "9"' in blocks[1] and b'"rendermode" "9"' in blocks[2] and b'"rendermode" "3"' in blocks[3]
    assert map_fps.plan_entities(ents, "none", _Contents())[0] is None


def test_mapbuild_applies_the_fps_level_and_reports_it(tmp_path):
    root = tmp_path / "in"
    (root / "mymap" / "maps").mkdir(parents=True)
    (root / "mymap" / "maps" / "mymap.bsp").write_bytes(make_bsp({"materials/x.vmt": b"x"}, entities=ENTS))
    work, out = tmp_path / "work", tmp_path / "out"
    assert batch_scan_map_bsp.main([str(root), "--work", str(work)]) == 0
    assert batch_build_map_bsp.main([str(root), "--work", str(work), "--out", str(out), "--jobs", "1",
                                     "--fps", "max"]) == 0
    built = (out / "mymap" / "maps" / "mymap.bsp").read_bytes()
    ents = bsp_repack.lump_data(built, bsp_repack.lumps(built), 0)
    assert b'"spawnflags" "1"' not in ents
    summary = json.loads((work / "map_bsp_build_summary.json").read_text(encoding="utf-8"))
    item = summary["items"][0]
    assert item["status"] == "reinjected" and item["fps"]["entities"]["spotlights_dynamic_light_off"] == 2


def test_custo_beneficio_converts_only_glows_with_nothing_near_them():
    """A lamp glow next to a wall or inside a lamp shade is cut by them once additive (ttt_rio_triforce_a3):
    Custo-benefício keeps those, Máximo converts every glow that is not inside solid."""
    ents = (b'{\n"classname" "env_sprite"\n"origin" "0 0 100"\n"rendermode" "9"\n}\n'
            b'{\n"classname" "env_sprite"\n"origin" "500 0 100"\n"rendermode" "9"\n}\n'
            b'{\n"classname" "env_sprite"\n"origin" "900 0 20"\n"rendermode" "9"\n}\n\x00')
    props = [(510.0, 0.0, 110.0)]                       # a lamp model next to the second glow
    out, report = map_fps.plan_entities(ents, "balanced", _Contents(), props)
    assert report["sprites_glow_to_additive"] == 1 and report["sprites_kept_near_geometry"] == 2
    assert out.split(b"}\n")[0].count(b'"rendermode" "5"') == 1    # the first one: nothing near it
    out_max, report_max = map_fps.plan_entities(ents, "max", _Contents(), props)
    assert report_max["sprites_glow_to_additive"] == 3


def test_small_scale_glow_and_env_glow_respect_scaled_solid_clearance():
    """Small indicator sprites (scale=0.2, ~6u radius) sitting 16u clear of a wall are safely converted in
    balanced, while a small sprite only 4u from solid or near a prop stays kept. env_glow follows the same rule."""
    ents = (b'{\n"classname" "env_sprite"\n"origin" "0 0 16"\n"rendermode" "9"\n"scale" "0.2"\n}\n'
            b'{\n"classname" "env_sprite"\n"origin" "100 0 4"\n"rendermode" "9"\n"scale" "0.2"\n}\n'
            b'{\n"classname" "env_glow"\n"origin" "200 0 100"\n"rendermode" "9"\n}\n\x00')
    out, report = map_fps.plan_entities(ents, "balanced", _Contents(), ())
    assert report["sprites_glow_to_additive"] == 2
    assert report["sprites_kept_near_geometry"] == 1
    blocks = out.split(b"}\n")
    assert b'"rendermode" "5"' in blocks[0]
    assert b'"rendermode" "9"' in blocks[1]
    assert b'"rendermode" "5"' in blocks[2]


def test_prop_origins_reads_valve_lzma_compressed_sprp_and_extracts_landmarks():
    """prop_origins decompresses LZMA-compressed sprp game lumps (flags & 1) so balanced sprite clearance
    still sees static props on already-compressed BSPs; extract_landmarks reports spawns and skyname."""
    import struct

    sprp_plain = (
        struct.pack("<i", 1) + b"models/lamp.mdl".ljust(128, b"\x00")
        + struct.pack("<i", 0)
        + struct.pack("<i", 1) + struct.pack("<3f3fHHHBBiff3f", 500.0, 0.0, 100.0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0.0, 0.0, 0, 0, 0)
    )
    sprp_lzma = bsp_repack.valve_lzma(sprp_plain)
    ents = (
        b'{\n"classname" "worldspawn"\n"skyname" "sky_day01_01"\n}\n'
        b'{\n"classname" "info_player_start"\n"origin" "10 20 30"\n"angles" "0 90 0"\n}\n\x00'
    )
    base = bytearray(make_bsp({}, entities=ents))
    L = bsp_repack.lumps(bytes(base))
    # Replace lump 35 cleanly by appending a new game lump with flags=1 (compressed sprp)
    g_start = len(base)
    while g_start % 4:
        base.append(0)
        g_start += 1
    g_hdr = struct.pack("<i", 1) + struct.pack("<iHHii", int.from_bytes(b"sprp", "big"), 1, 5, g_start + 20, len(sprp_plain))
    base += g_hdr + sprp_lzma
    struct.pack_into("<iiii", base, 8 + 35 * 16, g_start, len(g_hdr) + len(sprp_lzma), 0, 0)

    data = bytes(base)
    origins = map_fps.prop_origins(data, bsp_repack.lumps(data), ents)
    assert origins == [(500.0, 0.0, 100.0)]
    lm = map_fps.extract_landmarks(data)
    assert lm["skyname"] == "sky_day01_01"
    assert len(lm["spawns"]) == 1 and lm["spawns"][0]["origin"] == "10 20 30"
    assert lm["static_prop_origins_count"] == 1
