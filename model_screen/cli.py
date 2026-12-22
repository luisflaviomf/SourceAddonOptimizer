"""Worker command `modscreen`: Models "Tela" mode.

    modscreen <addon> [--work DIR] [--suffix _optimized]
              [--profile balanced|strong|strong_mirror|stream|exact] [--jobs N]

Copies the addon to <addon><suffix> (next to it), simplifies every compiled model in the copy
straight in the binaries (strong_mirror: whole-part remesh + mirror instancing, see remesh.py and
mirror.py), snaps VVD normals/tangents to the engine's own steps, removes
.dx80/.sw/.xbox VTX files (the PC game only reads .dx90.vtx) and strips every .dx90.vtx. A model that
fails (unsupported structure, validation error) is left exactly as it was. Progress lines follow the
Models runner format.
Profile "exact" ("Sem perda") skips the per-model step: the models stay byte for byte as copied
and only the packaging steps (dx80/sw/xbox removal, engine-exact normals, strips) change them.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import struct
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

PROGRESS_MODEL = "=== ({i}/{n}) MDL: {path}"
DONE = ">>> DONE ({i}/{n}) {path}"


_RESOLVERS: dict = {}


def _find_subdir(parent: Path, name: str) -> Path | None:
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


def _sibling_roots(addon_root: str, folder: str = "materials") -> list[Path]:
    """Other addons next to this one (e.g. lvs_framework beside lvs_cars_pack) that have `folder`:
    models often use materials (and Lua) another addon ships. Our own outputs (<addon><suffix>,
    work folders) are skipped, and so are the folders a merged addon was made from (same files)."""
    from texlab import packing
    src = Path(addon_root)
    out = []
    try:
        for d in sorted(src.parent.iterdir(), key=lambda q: q.name.lower()):
            if d.is_dir() and d != src and not d.name.lower().startswith(src.name.lower()) \
                    and _find_subdir(d, folder) is not None and not packing.copies_of_each_other(src, d):
                out.append(d)
    except OSError:
        pass
    return out


def _resolver(addon_root: str, siblings: bool = False):
    """One material index per worker process and addon: building it walks every file under
    materials/ (about a quarter of the per-model time). Only models/ changes during this step,
    so the index and the parsed materials stay valid for every model. siblings=True also looks in
    the addons beside this one, after the addon itself (remesh engine only)."""
    from texlab.materials import MaterialResolver
    key = (addon_root, siblings)
    res = _RESOLVERS.get(key)
    if res is None:
        roots = [Path(addon_root)] + (_sibling_roots(addon_root) if siblings else [])
        res = _RESOLVERS[key] = MaterialResolver(roots)
    return res


def _bsp_static_prop_models(addon_root: Path) -> set[str]:
    """Lowercase model paths referenced by BSP lump 35 (`sprp` static props) under addon_root/maps/.
    Source's CStaticPropMgr renders static props directly without Lua RenderOverride, so they must
    never be GMOS-streamed (otherwise they would appear as 2% coarse stand-in meshes)."""
    from texlab.size_bound import map_bsps
    bsps = map_bsps(Path(addon_root))
    if not bsps:
        return set()
    import bsp_repack
    out: set[str] = set()
    for bsp_path in bsps:
        try:
            data = Path(bsp_path).read_bytes()
            L = bsp_repack.lumps(data)
            ofs, length = L[bsp_repack.LUMP_GAME][0], L[bsp_repack.LUMP_GAME][1]
            if length < 4 or ofs < 0 or ofs + length > len(data):
                continue
            count = struct.unpack_from("<i", data, ofs)[0]
            if count <= 0 or count > 64:
                continue
            for idx in range(count):
                eo = ofs + 4 + idx * 16
                if eo + 16 > len(data):
                    break
                gid, gflags, _gver, gofs, glen = struct.unpack_from("<iHHii", data, eo)
                if gid != 1936749168 or glen < 4:  # "sprp"
                    continue
                if gofs < 0 or gofs + glen > len(data):
                    continue
                raw_sprp = data[gofs : gofs + glen]
                if gflags & 1:
                    raw_sprp = bsp_repack.valve_unlzma(raw_sprp)
                if len(raw_sprp) < 4:
                    continue
                ndict = struct.unpack_from("<i", raw_sprp, 0)[0]
                if ndict <= 0 or ndict > 32768 or 4 + ndict * 128 > len(raw_sprp):
                    continue
                for k in range(ndict):
                    entry = raw_sprp[4 + k * 128 : 4 + (k + 1) * 128]
                    name = entry.split(b"\0", 1)[0].decode("latin-1", errors="ignore").strip()
                    if name:
                        out.add(name.replace("\\", "/").lstrip("/").lower())
        except Exception:
            continue
    return out


def _inspect_skinned(mdl: Path) -> tuple[bool, float]:
    """Return `(has_flexes_or_eyeballs, weighted_vertex_fraction)` without mutating files."""
    from .binary import walk_mdl
    from model_stream.encoder import vvd_records
    has_fe = False
    try:
        parts, nflexdesc = walk_mdl(mdl.read_bytes())
        has_fe = (
            nflexdesc > 0
            or any(me.numflexes for ms in parts for mo in ms for me in mo.meshes)
            or any(getattr(mo, "eyeballs", 0) for ms in parts for mo in ms)
        )
    except Exception:
        pass
    w_frac = 0.0
    try:
        _f, _t, _b, nb, w = vvd_records(mdl)
        if len(nb):
            w_frac = float(((nb > 1) & (w[:, 1] > 0)).mean())
    except Exception:
        pass
    return has_fe, w_frac


def _prescan_stream(args):
    """Pre-scan one stream candidate: check eligibility BEFORE mutating LODs, extract component hashes."""
    mdl_path, addon_root, out_root_str, ext = args
    mdl = Path(mdl_path)
    out_root = Path(out_root_str)
    rel = mdl.relative_to(out_root).as_posix()
    rel_l = rel.lower()
    try:
        from .binary import flatten_lods
        import model_stream
        from model_stream import encoder
        has_fe, w_frac = _inspect_skinned(mdl)
        if has_fe or w_frac > encoder.WEIGHTED_LIMIT:
            return rel_l, None
        flatten_lods(mdl)
        ok, _why = encoder.eligible(mdl)
        if not ok:
            return rel_l, None
        resolver = _resolver(addon_root, siblings=True)
        comps = encoder.extract_components(mdl, resolver)
        return rel_l, (model_stream.stream_name(rel, ext), comps)
    except Exception:
        return rel_l, None


def _process_one(args):
    mdl_path, addon_root, profile_name = args[:3]
    mode = args[3] if len(args) > 3 else None          # "stream" for models the stream profile streams
    out_root = Path(args[4]) if len(args) > 4 else None
    fp_kind = args[5] if len(args) > 5 else None       # first-person model (texlab.firstperson)
    kept = args[6] if len(args) > 6 else None          # material made at run time (runtime_materials)
    pool_plan = args[7] if len(args) > 7 else None     # owner-inline GMOS v9 cross/intra-model pool plan
    is_char = bool(args[8]) if len(args) > 8 else False  # Playermodel / c_hands / NPC registered in Lua
    from texlab.source_model import load_model
    from .binary import rewrite_model_bytes
    from .lod import build_skinned_lods, vcache_optimize_model_bytes
    from .simplify import PROFILES, first_person, simplify_model
    from .uvtol import mesh_uv_tolerance
    from model_stream.encoder import WEIGHTED_LIMIT
    import vvd_engine_exact
    mdl = Path(mdl_path)
    p = PROFILES[profile_name]
    if fp_kind:
        p = first_person(p, fp_kind)
    sizes0 = {ext: _size(mdl, ext) for ext in (".mdl", ".vvd", ".dx90.vtx")}
    if kept:
        # the game makes this model's look at run time (render-target picture, Lua-driven see-through
        # surface, dynamic proxy): neither streamed nor simplified, see runtime_materials.py
        return {"model": str(mdl), "ok": True, "skipped": f"material made at run time (kept): {kept}",
                "vertices_before": 0, "vertices_after": 0, "bytes_before": sum(sizes0.values()),
                "bytes_after": sum(sizes0.values())}
    mirror_stats = {}
    orig_backup: dict[str, bytes] | None = None
    try:
        has_fe, w_frac = _inspect_skinned(mdl)
        is_skinned_or_char = has_fe or is_char or (w_frac > WEIGHTED_LIMIT)
        if p.engine != "copy" and not is_skinned_or_char:
            # models with LODs (VVD fixups, several VTX LODs): their LOD0 alone, then simplified like
            # any model (never flatten flexed, eyeball, weighted-skinned, or character models!)
            from .binary import flatten_lods
            stem_p = Path(str(mdl.with_suffix("")))
            orig_backup = {e: Path(str(stem_p) + e).read_bytes() for e in (".vvd", ".dx90.vtx")}
            if flatten_lods(mdl):
                mirror_stats["lods_flattened"] = True
            else:
                orig_backup = None
        streamed = None
        if p.engine == "stream" and mode == "stream" and not is_skinned_or_char:
            # original geometry -> data_static/gmo stream; the model keeps a coarse stand-in mesh
            import model_stream
            from texlab.packing import stream_extension
            resolver = _resolver(addon_root, siblings=True)
            rel = mdl.relative_to(out_root).as_posix()
            # a file type the addon's own addon.json "ignore" list keeps in the published package
            ext = stream_extension(str(addon_root), model_stream.STREAM_DIR)[0]
            name = model_stream.stream_name(rel, ext)
            try:
                mdl_b, vvd_b, vtx_b, sbytes = model_stream.stream_model(
                    mdl, rel, out_root, resolver, ext=ext, pool_plan=pool_plan)
                st = {"vertices_before": _vvd_count(mdl), "vertices_after": _vvd_count_bytes(vvd_b)}
                streamed = {"stream": name, "stream_bytes": sbytes}
            except Exception as why:       # not streamable (weighted skinning...): Forte + espelho
                (out_root / name).unlink(missing_ok=True)
                mirror_stats = {"stream_skipped": f"{type(why).__name__}: {why}"}
        if streamed is not None:
            mirror_stats.update(streamed)
        elif is_skinned_or_char:
            # Playermodels, NPCs, ragdolls, flexed/eyeball models, and weighted c_hands:
            # NEVER alter LOD0 vertices/flexes/weights! Build native Source multi-tier LODs +
            # Shadow LOD on third-person high-poly models, and lossless GPU vcache on c_hands / small models.
            built = None
            if not fp_kind:
                built = build_skinned_lods(mdl)
            if built is None:
                built = vcache_optimize_model_bytes(mdl)
            if built is None:
                return {"model": str(mdl), "ok": True, "skipped": "skinned/character kept exact",
                        "vertices_before": _vvd_count(mdl), "vertices_after": _vvd_count(mdl),
                        "bytes_before": sum(sizes0.values()), "bytes_after": sum(sizes0.values())}
            mdl_b, vvd_b, vtx_b, st = built
            mirror_stats["skinned_lod"] = True
            if st.get("lods_built"):
                mirror_stats["lods_built"] = st["lods_built"]
                mirror_stats["lod_tris"] = st.get("lod_tris", [])
                mirror_stats["has_shadow_lod"] = bool(st.get("has_shadow_lod"))
        elif p.engine in ("remesh", "stream"):
            from . import mirror, remesh
            resolver = _resolver(addon_root, siblings=True)
            uvt = mesh_uv_tolerance(mdl, resolver)
            # no mirror instancing on first-person models: extra bones on view models/hands for a small gain
            plan = remesh.build(mdl, p, uvt, remesh.mesh_uv_free(mdl, resolver), resolver, mirror=not fp_kind)
            if plan is None:
                raise ValueError("model has no triangles")
            st = plan["stats"]
            mdl_b, vvd_b, vtx_b, rst = rewrite_model_bytes(mdl, plan["main"], drop_tangents=p.drop_tangents)
            mdl_b, vtx_b, nbones = mirror.apply(mdl_b, vtx_b, plan)
            mirror_stats = {"mirrored_triangles": st["mirrored_out"], "mirror_bones": nbones}
        else:
            resolver = _resolver(addon_root)
            uvt = mesh_uv_tolerance(mdl, resolver)
            new, st = simplify_model(mdl, p, uvt)
            mdl_b, vvd_b, vtx_b, rst = rewrite_model_bytes(mdl, new, drop_tangents=p.drop_tangents)
        vvd_b, _ = vvd_engine_exact.snap_vvd(vvd_b)
        stem = Path(str(mdl.with_suffix("")))
        staged = {}
        for ext, data in ((".mdl", mdl_b), (".vvd", vvd_b), (".dx90.vtx", vtx_b)):
            tmp = Path(str(stem) + ext + ".modscreen.tmp")
            tmp.write_bytes(data)
            staged[ext] = tmp
        # validate the new files before replacing anything: same structure, readable geometry
        check_dir = stem.parent / (stem.name + ".modscreen_check")
        check_dir.mkdir(exist_ok=True)
        try:
            for ext, tmp in staged.items():
                shutil.copyfile(tmp, check_dir / (stem.name + ext))
            a = load_model(mdl)
            b = load_model(check_dir / (stem.name + ".mdl"))
            if len(a.meshes) != len(b.meshes) or any(len(mb.triangles) == 0 and len(ma.triangles) > 0
                                                        for ma, mb in zip(a.meshes, b.meshes)):
                raise ValueError("validation: a mesh lost all its triangles")
        finally:
            shutil.rmtree(check_dir, ignore_errors=True)
        for ext, tmp in staged.items():
            tmp.replace(Path(str(stem) + ext))
        return {"model": str(mdl), "ok": True, "vertices_before": st["vertices_before"],
                "vertices_after": st["vertices_after"], "bytes_before": sum(sizes0.values()),
                "bytes_after": sum(_size(mdl, e) for e in sizes0), **mirror_stats}
    except Exception as exc:
        if orig_backup is not None:
            stem_p = Path(str(mdl.with_suffix("")))
            for e, raw_b in orig_backup.items():
                Path(str(stem_p) + e).write_bytes(raw_b)
        for tmp in Path(str(mdl.with_suffix(""))).parent.glob(mdl.stem + ".*.modscreen.tmp"):
            tmp.unlink(missing_ok=True)
        if mirror_stats.get("stream") and out_root is not None:      # the model stays as it was
            (out_root / mirror_stats["stream"]).unlink(missing_ok=True)
        if str(exc) == "model has no triangles":
            # animation/attachment-only models (ARC9 hold_*): nothing to simplify, not a failure
            return {"model": str(mdl), "ok": True, "skipped": "no triangles", "vertices_before": 0,
                    "vertices_after": 0, "bytes_before": sum(sizes0.values()), "bytes_after": sum(sizes0.values())}
        return {"model": str(mdl), "ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _vvd_count(mdl: Path) -> int:
    with open(mdl.with_suffix(".vvd"), "rb") as fh:     # the header is enough (numLODVertexes[0])
        raw = fh.read(20)
    return struct.unpack_from("<i", raw, 16)[0]


def _vvd_count_bytes(raw: bytes) -> int:
    return struct.unpack_from("<i", raw, 16)[0]


def _size(mdl: Path, ext: str) -> int:
    p = Path(str(mdl.with_suffix("")) + ext)
    return p.stat().st_size if p.exists() else 0


def _kept_rows(models: list[Path], out: Path) -> list[dict]:
    """Profile "exact": no per-model step (nothing is parsed or rewritten). Same progress lines and
    report rows as the other profiles; only the file sizes and the VVD header are read."""
    rows = []
    n = len(models)
    for i, mdl in enumerate(models, 1):
        size = sum(_size(mdl, e) for e in (".mdl", ".vvd", ".dx90.vtx"))
        try:
            nv = _vvd_count(mdl)
        except (OSError, struct.error):
            nv = 0
        rel = mdl.relative_to(out).as_posix()
        print(PROGRESS_MODEL.format(i=i, n=n, path=rel), flush=True)
        print(DONE.format(i=i, n=n, path=rel), flush=True)
        rows.append({"model": str(mdl), "ok": True, "vertices_before": nv, "vertices_after": nv,
                     "bytes_before": size, "bytes_after": size})
    return rows


def _copy_tree(src: Path, dst: Path, threads: int = 8, skip_top: tuple[str, ...] = ()) -> None:
    """shutil.copytree(src, dst) with the file copies (copy2) spread over threads: the same files
    and bytes, several times faster on SSDs. `skip_top`: top-level folder names left out."""
    from concurrent.futures import ThreadPoolExecutor
    pairs = []
    for dirpath, dirnames, filenames in os.walk(src, followlinks=True):
        rel = Path(dirpath).relative_to(src)
        if rel == Path(".") and skip_top:
            dirnames[:] = [d for d in dirnames if d not in skip_top]
        (dst / rel).mkdir(parents=True, exist_ok=True)
        pairs += [(Path(dirpath) / name, dst / rel / name) for name in filenames]
    pairs.sort(key=lambda pair: -pair[0].stat().st_size)  # big files first: better balance
    with ThreadPoolExecutor(max_workers=max(1, threads)) as pool:
        for _ in pool.map(lambda pair: shutil.copy2(*pair), pairs):
            pass


def _auto_jobs() -> int:
    # a model is worked on alone, so the count changes the time and never the files; about 1 GB at the
    # peak of the biggest models of the test bench
    from texlab.jobs import auto_jobs
    return auto_jobs(1.0)


def _dll(name_dir: str, name: str) -> Path:
    roots = []
    if getattr(sys, "frozen", False):
        roots.append(Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)))
    repo = Path(__file__).resolve().parents[1]
    roots += [repo / "tools" / name_dir, repo]
    if sys.platform.startswith("win"):
        names = (name,)
    elif name.lower().endswith(".dll"):
        stem = name[:-4]
        ext = ".dylib" if sys.platform == "darwin" else ".so"
        names = (f"lib{stem}{ext}", f"{stem}{ext}", name)
    else:
        names = (name,)
    for r in roots:
        for cand in names:
            if (r / cand).is_file():
                return r / cand
    raise FileNotFoundError(names[0])


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="modscreen")
    ap.add_argument("addon")
    ap.add_argument("--work", default=None)
    ap.add_argument("--suffix", default="_optimized")
    from .simplify import PROFILES
    ap.add_argument("--profile", choices=tuple(PROFILES), default="balanced")
    ap.add_argument("--jobs", type=int, default=0, help="worker processes (0 = automatic)")
    ap.add_argument("--stream-min-kb", type=int, default=4, help="stream profile: smallest model streamed")
    ap.add_argument("--in-place", action="store_true", help="process the given folder itself (no copy)")
    ap.add_argument("--overwrite", action="store_true", help="replace an existing output folder")
    args = ap.parse_args(argv)
    src = Path(args.addon).resolve()
    src_models = _find_subdir(src, "models")
    if src_models is None:
        print(f"[ERROR] no models folder in {src} (select one addon folder that contains models/)", flush=True)
        return 2
    out = src if args.in_place else src.parent / (src.name + args.suffix)
    if not args.in_place and out.exists() and not args.overwrite:
        print(f"[ERROR] output already exists: {out} (enable Overwrite to replace it)", flush=True)
        return 2
    work = Path(args.work).resolve() if args.work else out.parent / (out.name + "_work")
    work.mkdir(parents=True, exist_ok=True)
    print(f"Work dir: {work}", flush=True)
    t0 = time.time()
    rest = copier = None
    if not args.in_place:
        print("== Step 1/3: Copy addon ==", flush=True)
        if out.exists():
            shutil.rmtree(out)
        # models/ first (needed now). Everything else is copied in the background while the models
        # are simplified; the material lookups read the source, which holds the same bytes.
        models_dir = src_models.name
        out.mkdir(parents=True)
        _copy_tree(src / models_dir, out / models_dir)
        copier = ThreadPoolExecutor(max_workers=1)
        rest = copier.submit(_copy_tree, src, out, 4, (models_dir,))
    out_models = _find_subdir(out, "models") or (out / "models")
    models = sorted(p for p in out_models.rglob("*")
                    if p.is_file() and p.suffix.lower() == ".mdl"
                    and Path(str(p.with_suffix("")) + ".dx90.vtx").exists() and p.with_suffix(".vvd").exists())
    bytes_before = sum(p.stat().st_size for p in out_models.rglob("*") if p.is_file())
    from .simplify import PROFILES as _P
    copy_only = _P[args.profile].engine == "copy"
    if copy_only:
        print(f"== Step 2/3: Keep models byte for byte ({args.profile}) ==", flush=True)
    else:
        print(f"== Step 2/3: Simplify models ({args.profile}) ==", flush=True)
    n = len(models)
    # Models are independent; the biggest go first so no large one is left running alone at the end.
    # Results are put back in path order, so the files and the report do not depend on scheduling.
    order = sorted(range(n), key=lambda i: -models[i].with_suffix(".vvd").stat().st_size)
    by_index = {}
    done = 0
    jobs = args.jobs if args.jobs > 0 else _auto_jobs()
    modes = [None] * n
    # first-person models (weapon view models, hands, attachments): limits of the view-model camera when
    # simplified. Streamed when rigid like any model: the runtime draws view models through a RenderOverride
    # set in PreDrawViewModel (runtime.lua) and decodes the carried weapons ahead of their first draw
    from texlab.firstperson import character_models, classify
    fp = classify(src)
    fp_kinds = [fp.get(m.relative_to(out).as_posix().lower()) for m in models]
    lua_roots = [src] + _sibling_roots(str(src), "lua")
    char_set = character_models(lua_roots) if not copy_only else set()
    is_chars = [m.relative_to(out).as_posix().lower() in char_set for m in models]
    bsp_static_props = _bsp_static_prop_models(src) if (_P[args.profile].engine == "stream") else set()
    # models whose look the game makes at run time (render-target pictures, Lua-driven see-through
    # surfaces: scopes, sight lenses, screens, StatTrak/label proxies) stay as authored, whatever the addon
    kept = [None] * n
    if not copy_only:
        from texlab.materials import MaterialResolver
        from .runtime_materials import kept_reasons
        # a fresh index (not the per-process _resolver cache: this runs in the calling process)
        kept = kept_reasons(models, MaterialResolver([src] + _sibling_roots(str(src))), lua_roots)
    if _P[args.profile].engine == "stream":
        import model_stream
        for i, m in enumerate(models):
            if kept[i] or is_chars[i]:
                continue
            rel = m.relative_to(out).as_posix()
            if rel.lower() in bsp_static_props:
                continue
            size = sum(_size(m, e) for e in (".mdl", ".vvd", ".dx90.vtx"))
            if model_stream.wants_stream(rel, size, args.stream_min_kb * 1024):
                modes[i] = "stream"
    from texlab.jobs import process_pool
    with process_pool(jobs) as ex:
        if copy_only:
            rows = _kept_rows(models, out)
        else:
            pool_plans: dict = {}
            stream_indices = [i for i in order if modes[i] == "stream"]
            if len(stream_indices) >= 2:
                import model_stream
                from texlab.packing import stream_extension
                s_ext = stream_extension(str(src), model_stream.STREAM_DIR)[0]
                pre_futs = [ex.submit(_prescan_stream, (str(models[i]), str(src), str(out), s_ext))
                            for i in stream_indices]
                comp_map = {}
                for fut in pre_futs:
                    rel_l, info = fut.result()
                    if info is not None:
                        comp_map[rel_l] = info
                if len(comp_map) >= 2:
                    from model_stream import encoder as _ms_enc
                    pool_plans = _ms_enc.build_pool_plans(comp_map)
            futures = {ex.submit(_process_one, (
                str(models[i]), str(src), args.profile, modes[i], str(out),
                fp_kinds[i], kept[i], pool_plans.get(models[i].relative_to(out).as_posix().lower()),
                is_chars[i])): i
                for i in order}
            for fut in as_completed(futures):
                res = fut.result()
                by_index[futures[fut]] = res
                done += 1
                rel = Path(res["model"]).relative_to(out).as_posix()
                print(PROGRESS_MODEL.format(i=done, n=n, path=rel), flush=True)
                if not res["ok"]:
                    print(f"[WARN] kept original: {rel}: {res['error']}", flush=True)
                print(DONE.format(i=done, n=n, path=rel), flush=True)
            rows = [by_index[i] for i in range(n)]
            # Safety guard: if any owner model failed, re-encode consumers that referenced it without ext refs
            if pool_plans:
                failed_streams = set()
                for i, r in enumerate(rows):
                    if modes[i] == "stream" and not (r.get("ok") and r.get("stream")):
                        rel_l = models[i].relative_to(out).as_posix().lower()
                        import model_stream
                        from texlab.packing import stream_extension
                        s_ext = stream_extension(str(src), model_stream.STREAM_DIR)[0]
                        failed_streams.add(model_stream.stream_name(rel_l, s_ext))
                if failed_streams:
                    for i, m in enumerate(models):
                        rel_l = m.relative_to(out).as_posix().lower()
                        plan = pool_plans.get(rel_l)
                        if plan and any(sp in failed_streams for sp, _ in plan.get("ext_cross", {}).values()):
                            # Re-copy original from src before re-encoding standalone
                            rel_p = m.relative_to(out)
                            stem_src = Path(str((src / rel_p).with_suffix("")))
                            stem_out = Path(str(m.with_suffix("")))
                            for e_c in (".mdl", ".vvd", ".dx90.vtx"):
                                shutil.copyfile(str(stem_src) + e_c, str(stem_out) + e_c)
                            rows[i] = _process_one((str(m), str(src), args.profile, modes[i], str(out),
                                                    fp_kinds[i], kept[i], None, is_chars[i]))
        manifest = {Path(r["model"]).relative_to(out).as_posix().lower(): r["stream"]
                    for r in rows if r.get("ok") and r.get("stream")}
        if manifest:
            import model_stream
            print(f"== Packaging: geometry streams ({len(manifest)} models) + Lua runtime ==", flush=True)
            model_stream.write_runtime(out, manifest, src.name)
            from texlab import packing
            if not packing.stream_extension(str(src), model_stream.STREAM_DIR)[1]:
                print(packing.IGNORED_WARNING.format(folder=model_stream.STREAM_DIR), flush=True)
        if rest is not None:
            rest.result()   # the rest of the addon is in place (raises if a copy failed)
            copier.shutdown()
        print("== Step 3/3: Packaging ==", flush=True)
        # the PC game only reads .dx90.vtx; .xbox.vtx is the original Xbox variant some old packs still ship
        print("== Packaging: Remove obsolete dx80/sw/xbox vtx ==", flush=True)
        for p in out_models.rglob("*"):
            if p.is_file() and p.name.lower().endswith((".dx80.vtx", ".sw.vtx", ".xbox.vtx")):
                p.unlink(missing_ok=True)
        print("== Packaging: VVD engine-exact normals ==", flush=True)
        import vvd_engine_exact
        vvd_engine_exact.optimize_tree(out_models, report_path=work / "logs" / "vvd_engine_exact_summary.json",
                                       executor=ex)
        print("== Packaging: VTX TRI_STRIP exact-topology compression ==", flush=True)
        try:
            import vtx_tristrip_optimizer
            vtx_tristrip_optimizer.optimize_tree(out_models, _dll("vtx", "meshopt_stripify.dll"),
                                                 report_path=work / "logs" / "vtx_tristrip_summary.json",
                                                 executor=ex)
        except Exception as exc:  # strips are optional: files stay as written
            print(f"[WARN] VTX strips skipped: {exc}", flush=True)
    bytes_after = sum(p.stat().st_size for p in out_models.rglob("*") if p.is_file())
    stream_bytes = sum(r.get("stream_bytes", 0) for r in rows if r.get("ok"))
    report = {"profile": args.profile, "models": n, "failed": sum(1 for r in rows if not r["ok"]),
              "models_bytes_before": bytes_before, "models_bytes_after": bytes_after,
              "vertices_before": sum(r.get("vertices_before", 0) for r in rows if r["ok"]),
              "vertices_after": sum(r.get("vertices_after", 0) for r in rows if r["ok"]),
              "streamed": sum(1 for r in rows if r.get("ok") and r.get("stream")), "stream_bytes": stream_bytes,
              "seconds": round(time.time() - t0, 1), "rows": rows}
    (work / "logs").mkdir(parents=True, exist_ok=True)
    (work / "logs" / "modscreen_summary.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    if stream_bytes:
        print(f"[MODSCREEN] streamed={report['streamed']} stream_bytes={stream_bytes} (data_static/gmo, drawn by "
              f"lua/autorun/client/gmo_stream_*.lua)", flush=True)
    print(f"[MODSCREEN] models={n} failed={report['failed']} bytes={bytes_before}->{bytes_after} "
          f"vertices={report['vertices_before']}->{report['vertices_after']} seconds={report['seconds']}", flush=True)
    print(f"Output addon: {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
