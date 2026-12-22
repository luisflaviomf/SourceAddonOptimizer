"""Texture stream: VTFs stored as GMOT v3 (8x8 Intra-DCT) blobs, decoded by a Lua runtime in game.

convert() turns eligible textures of an addon (DXT1/DXT3/DXT5, uncompressed 8-bit, 6/7-face cubemaps,
and multi-frame animated VTFs) into:
- data_static/gmot/<slug>/<i>.dat (or solid per-car GMOP packs p<k>.dat): GMOT v3 blobs (codec_v3.py),
  chosen perceptually via SSIM/PSNR/normal-angle (choose_v3.py), with exact within-addon dedup and
  optional cross-texture affine/sparse delta coding;
- a stripped minimal VTF 7.2 placeholder at the original path (<= 16 px with full mips for standard
  textures, 4 px preserving faces/frames for cubemaps & animated textures);
- lua/autorun/!gmot_<slug>.lua: manifest + shared GMOT v2/v3 LuaJIT runtime (decoder.lua + runtime.lua,
  CORE_VERSION = 6).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from concurrent.futures import as_completed
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
CORE_VERSION = 7
DEFAULT_TARGET_DB = 34.0
DEFAULT_FILL_LEVELS = 2
PLACEHOLDER_SIDE = 16
PREVIEW_SIDE = 512
SINGLE_LEVEL_MAX = 1024
SOLID_MAX_RAW = 512 * 1024
SOLID_MIN_GROUP = 6
DELTA_MIN_SIDE = 256
DELTA_MIN_GAIN_BYTES = 2048
DELTA_MAX_RATIO = 0.78
BLOB_DIR = "data_static/gmot"


def slug_for(addon_name: str) -> str:
    return hashlib.sha1(addon_name.lower().encode("utf-8")).hexdigest()[:10]


def runtime_path(root: Path, slug: str) -> Path:
    return Path(root) / "lua" / "autorun" / f"!gmot_{slug}.lua"


def manifest_path(root: Path, slug: str, ext: str = ".dat") -> Path:
    return Path(root) / BLOB_DIR / f"{slug}_manifest{ext}"


def read_manifest(root: Path, slug: str, ext: str | None = None) -> dict:
    """Read an addon's GMOT manifest from data_static/gmot/<slug>_manifest<ext> (LZMA or raw JSON),
    falling back to legacy inline manifest in lua/autorun/!gmot_<slug>.lua."""
    from .codec import unlzma

    root = Path(root)
    exts = (ext,) if ext else (".dat", ".json", ".txt")
    for e in exts:
        p = manifest_path(root, slug, e)
        if p.is_file():
            raw = p.read_bytes()
            if raw and raw[:1] != b"{":
                raw = unlzma(raw)
            return json.loads(raw.decode("utf-8"))
    lua = runtime_path(root, slug).read_text(encoding="utf-8")
    m = re.search(r"util\.JSONToTable\(\[(=*)\[(.*?)\]\1\]\)", lua, re.S)
    if m:
        return json.loads(m.group(2))
    raise FileNotFoundError(f"GMOT manifest not found for {slug} in {root}")


def placeholder(v, rgba, side=PLACEHOLDER_SIDE) -> bytes:
    """Stripped minimal VTF 7.2 placeholder (<= side texels, full mip chain; 4 px for multi-slice)."""
    from .codec_v3 import placeholder_v3
    return placeholder_v3(v, rgba, side=side)


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".gmot_tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def encode_one(task) -> dict:
    """worker process: choose + encode one VTF to GMOT v3; writes blob to tmp_blob."""
    try:
        return _encode_one(*task)
    except Exception as e:  # one bad file keeps its VTF, the rest goes on
        return {"path": task[0], "keep": f"error: {type(e).__name__}: {e}"[:200]}


def direct_key(path) -> str:
    """One spelling per file for the `direct` textures of convert()."""
    return os.path.normcase(os.path.abspath(str(path)))


def _luma_thumb16(rgba) -> bytes:
    """16x16 zero-mean unit-norm luma fingerprint (float32[256] bytes) for fast cross-texture matching."""
    import numpy as np
    from PIL import Image
    rgb = rgba[..., :3]
    y = (0.299 * rgb[..., 0] + 0.587 * rgb[..., 1] + 0.114 * rgb[..., 2]).astype(np.float32)
    t = np.asarray(Image.fromarray(y, "F").resize((16, 16), Image.BILINEAR), dtype=np.float32).ravel()
    t = t - float(t.mean())
    nrm = float(np.linalg.norm(t))
    if nrm > 1e-4:
        t = t / nrm
    return t.tobytes()


def _load_rgba_for_vtf(path: str, direct=None, check_eligible=False):
    """Load VTF header, effective original byte size, and RGBA (single array or list of slices).
    When `check_eligible=True`, checks `eligible_v3(v)` before decoding pixel data so unsupported
    VTF formats (e.g. RGBA16161616F, ARGB8888) return a clean skip reason without decode errors."""
    import numpy as np
    from texlab.vtf import decode_level, read_vtf

    p = Path(path)
    size = p.stat().st_size
    v = read_vtf(p)
    if direct is not None:
        from PIL import Image
        from texlab.vtf import planned_reduced_vtf
        png, out_fmt, drop, kind = direct
        planned = planned_reduced_vtf(v, out_fmt, drop, kind)
        v, size = read_vtf(planned), len(planned)
        if check_eligible:
            from .choose_v3 import eligible_v3
            why = eligible_v3(v)
            if why:
                return v, size, None, why
        rgba = np.asarray(Image.open(png).convert("RGBA")).astype("float64")
        if rgba.shape[:2] != (v.height, v.width):
            raise ValueError("the reduced image does not have the planned size")
        return (v, size, rgba, None) if check_eligible else (v, size, rgba)
    if check_eligible:
        from .choose_v3 import eligible_v3
        why = eligible_v3(v)
        if why:
            return v, size, None, why
    if v.frames * v.faces > 1:
        slices = [
            decode_level(v, 0, frame=fr, face=fc).astype("float64")
            for fr in range(v.frames)
            for fc in range(v.faces)
        ]
        return (v, size, slices, None) if check_eligible else (v, size, slices)
    rgba = decode_level(v, 0).astype("float64")
    return (v, size, rgba, None) if check_eligible else (v, size, rgba)


def _encode_one(path, use, target, fill, tmp_blob, direct=None) -> dict:
    from .choose_v3 import choose_v3
    from .codec_v3 import encode_multi_v3, encode_v3, placeholder_v3

    p = Path(path)
    try:
        v, size, rgba, why = _load_rgba_for_vtf(path, direct=direct, check_eligible=True)
    except ValueError as exc:
        return {"path": path, "keep": f"error: ValueError: {exc}"[:200]}
    except Exception:
        return {"path": path, "keep": "unreadable"}

    if why:
        return {"path": path, "keep": why}

    multi = isinstance(rgba, list)
    c = choose_v3(v, rgba, use, target, path_hint=p.name)
    if multi:
        data = encode_multi_v3(
            v, rgba,
            mode=c["mode"], sub_c=c["sub_c"], keep_alpha=c["alpha"],
            step=c["step"], chroma_step=c["chroma_step"], alpha_step=c["alpha_step"],
        )
    else:
        data, _rec = encode_v3(
            v, rgba,
            mode=c["mode"], sub_c=c["sub_c"], keep_alpha=c["alpha"],
            step=c["step"], chroma_step=c["chroma_step"], alpha_step=c["alpha_step"],
            preview_side=SINGLE_LEVEL_MAX,
        )
    ph = placeholder_v3(v, rgba)
    if len(data) + len(ph) >= size:
        return {"path": path, "keep": "no_gain"}
    _write_atomic(Path(tmp_blob), data)

    thumb = None
    if not multi and DELTA_MIN_SIDE <= max(v.width, v.height) <= SINGLE_LEVEL_MAX and min(v.width, v.height) >= 64:
        thumb = _luma_thumb16(rgba)

    return {
        "path": path,
        "blob": len(data),
        "nchunks": data[5],
        "sha1": hashlib.sha1(data).digest(),
        "placeholder": ph,
        "before": size,
        "w": v.width,
        "h": v.height,
        "side": max(v.width, v.height),
        "multi": multi,
        "mode": c["mode"],
        "sub_c": c["sub_c"],
        "chroma_step": c["chroma_step"],
        "thumb": thumb,
        "direct": direct,
        "tmp_blob": tmp_blob,
        "target": target,
        **{k: c[k] for k in ("normal", "alpha", "step", "drop", "alpha_step", "rgb_db", "alpha_db", "ssim")},
    }


def _try_delta_one(task) -> dict | None:
    """Worker task: attempt cross-texture affine + sparse residual delta encoding for (target, base)."""
    tgt_ref, base_ref, tgt_info, base_blob_path = task
    try:
        import numpy as np
        from .codec_v3 import (MODE_FULLOCT, MODE_GRAY, MODE_HEMIOCT, decode_planes_v3,
                               encode_delta_v3, normal_error, planes_to_rgb, ssim_psnr_plane, ssim_psnr_rgb)

        base_blob = Path(base_blob_path).read_bytes()
        base_slices, _meta = decode_planes_v3(base_blob, preview=False)
        base_planes = base_slices[0]

        v_tgt, _sz, rgba_tgt = _load_rgba_for_vtf(tgt_info["path"], direct=tgt_info["direct"])
        if isinstance(rgba_tgt, list):
            return None
        delta_blob, rec_planes = encode_delta_v3(
            v_tgt, rgba_tgt, base_planes,
            mode=tgt_info["mode"], sub_c=tgt_info["sub_c"], keep_alpha=tgt_info["alpha"],
            step=tgt_info["step"], chroma_step=tgt_info["chroma_step"], alpha_step=tgt_info["alpha_step"],
        )
        old_len = tgt_info["blob"]
        if len(delta_blob) > int(old_len * DELTA_MAX_RATIO) or (old_len - len(delta_blob)) < DELTA_MIN_GAIN_BYTES:
            return None

        # Verify delta reconstruction matches quality floor!
        mode = tgt_info["mode"]
        rgb_ref = rgba_tgt[..., :3]
        if mode in (MODE_HEMIOCT, MODE_FULLOCT):
            from .codec import unit_normals_numpy
            p_db, _deg = normal_error(unit_normals_numpy(rgb_ref), rec_planes[0], rec_planes[1],
                                      full_oct=(mode == MODE_FULLOCT))
            if p_db < tgt_info["rgb_db"] - 1.0:
                return None
        elif mode == MODE_GRAY:
            y_ref = 0.299 * rgb_ref[..., 0] + 0.587 * rgb_ref[..., 1] + 0.114 * rgb_ref[..., 2]
            p_db, ss = ssim_psnr_plane(y_ref, np.clip(rec_planes[0] + 128.0, 0.0, 255.0))
            if p_db < tgt_info["rgb_db"] - 1.0 or (tgt_info["ssim"] is not None and ss < tgt_info["ssim"] - 0.008):
                return None
        else:
            rec_rgb = planes_to_rgb(rec_planes, mode)
            p_db, ss = ssim_psnr_rgb(rgb_ref, rec_rgb)
            if p_db < tgt_info["rgb_db"] - 1.0 or (tgt_info["ssim"] is not None and ss < tgt_info["ssim"] - 0.008):
                return None

        _write_atomic(Path(tgt_info["tmp_blob"]), delta_blob)
        return {
            "tgt_ref": tgt_ref,
            "base_ref": base_ref,
            "blob": len(delta_blob),
            "sha1": hashlib.sha1(delta_blob).digest(),
        }
    except Exception:
        return None


def _select_delta_pairs(streamed_refs: list[str], results: dict) -> list[tuple[str, str]]:
    """Fast O(N) within-group cosine-similarity pairing for cross-texture affine delta candidates."""
    import numpy as np

    groups: dict[tuple, list[str]] = {}
    seen_sha: set[bytes] = set()
    for ref in streamed_refs:
        r = results[ref]
        if r.get("thumb") is None or r.get("multi") or r.get("nchunks", 1) != 1:
            continue
        if r["sha1"] in seen_sha:
            continue  # exact duplicate handled by dedup directly!
        seen_sha.add(r["sha1"])
        key = (r["w"], r["h"], r["mode"], r["alpha"], r["sub_c"])
        groups.setdefault(key, []).append(ref)

    def folder_of(ref: str) -> str:
        return ref.rsplit("/", 1)[0] if "/" in ref else ""

    locked_bases: set[str] = set()
    chosen_targets: set[str] = set()
    pairs: list[tuple[str, str]] = []

    for _key, refs in groups.items():
        if len(refs) < 2:
            continue
        # Sort descending by blob size so largest targets get matched cleanly
        refs.sort(key=lambda x: (-results[x]["blob"], x))
        mat = np.stack([np.frombuffer(results[x]["thumb"], dtype=np.float32) for x in refs], axis=0)
        sim = np.abs(mat @ mat.T)
        np.fill_diagonal(sim, -1.0)
        folders = [folder_of(x) for x in refs]

        for i, tgt in enumerate(refs):
            if tgt in locked_bases or tgt in chosen_targets:
                continue
            if results[tgt]["blob"] < DELTA_MIN_GAIN_BYTES * 2:
                continue
            row = sim[i]
            # Find highest-similarity valid base (preferring same folder)
            best_j = -1
            best_score = 0.0
            for j in range(len(refs)):
                if j == i:
                    continue
                cand = refs[j]
                if cand in chosen_targets:
                    continue  # no depth-2 chains!
                same_dir = (folders[i] == folders[j])
                thr = 0.72 if same_dir else 0.88
                sc = float(row[j])
                if sc >= thr:
                    adj = sc + (0.08 if same_dir else 0.0)
                    if adj > best_score:
                        best_score = adj
                        best_j = j
            if best_j >= 0:
                base = refs[best_j]
                locked_bases.add(base)
                chosen_targets.add(tgt)
                pairs.append((tgt, base))
    return pairs


def _model_textures(mdl: Path, resolver) -> set[str]:
    from texlab.source_model import _read_mdl
    try:
        _v, _n, _c, textures, cdmaterials, _s, _b = _read_mdl(mdl)
    except Exception:
        return set()
    out = set()
    for tex in textures:
        m = resolver.model_material(cdmaterials, tex)
        if m:
            out.update(ref for _key, ref in m.all_textures())
    return out


# How the runtime finds out a texture is needed (manifest field 5).
CLASS_MODEL, CLASS_EFFECT, CLASS_LUA, CLASS_OTHER = 0, 1, 2, 3
EFFECT_DIRS = ("effects/", "particle/", "particles/", "sprites/", "decals/", "overlays/", "trails/", "fx/")
EFFECT_SHADERS = {"sprite", "spritecard", "splinecard", "splinerope", "unlittwotexture", "refract", "cable"}


def _texts(roots, pattern, binary=False) -> str:
    out = []
    suffix = pattern[1:].lower() if pattern.startswith("*.") else None
    for root in roots:
        it = (p for p in Path(root).rglob("*") if p.is_file() and p.name.lower().endswith(suffix)) if suffix else Path(root).rglob(pattern)
        for p in it:
            try:
                data = p.read_bytes()
            except OSError:
                continue
            out.append(data.decode("latin-1" if binary else "utf-8", errors="replace").lower().replace("\\", "/"))
    return "\n".join(out)


def classify(ours, reached, refs, shaders, roots) -> dict:
    """texture ref -> CLASS_*, from the models, VMT shaders, particle files and Lua text of the roots."""
    lua = _texts(roots, "*.lua")
    pcf = _texts(roots, "*.pcf", binary=True)
    out = {}
    for ref in ours:
        vmts = [v for v, _p in refs.get(ref, [])]
        if ref in reached:
            out[ref] = CLASS_MODEL
        elif ref.startswith(EFFECT_DIRS) or any(
            v in pcf or (not ref.startswith("models/") and shaders.get(v) in EFFECT_SHADERS)
            for v in vmts
        ):
            out[ref] = CLASS_EFFECT
        elif ref in lua or any(v in lua for v in vmts):
            out[ref] = CLASS_LUA
        else:
            out[ref] = CLASS_OTHER
    return out


def auto_jobs(minimum: int = 1) -> int:
    """worker processes for the encoder."""
    from texlab.jobs import auto_jobs as shared
    return shared(0.8, minimum)


def _run_tasks(tasks, order, jobs, root, emit) -> dict:
    """encode_one over the tasks in worker processes."""
    from concurrent.futures.process import BrokenProcessPool

    from texlab.jobs import process_pool
    emit("PROGRESS", "stream", 0, len(tasks), "")
    results, done = {}, 0
    todo = list(range(len(tasks)))
    workers = max(1, jobs)
    while todo:
        broken = False
        with process_pool(workers) as ex:
            futures = {ex.submit(encode_one, tasks[k]): k for k in todo}
            for fut in as_completed(futures):
                k = futures[fut]
                try:
                    r = fut.result()
                except BrokenProcessPool:
                    broken = True
                    continue
                except Exception as e:  # noqa: BLE001
                    r = {"path": tasks[k][0], "keep": f"error: {type(e).__name__}"}
                results[order[k]] = r
                done += 1
                emit("PROGRESS", "stream", done, len(tasks), Path(r["path"]).relative_to(root).as_posix())
        todo = [k for k in todo if order[k] not in results]
        if not todo or not broken:
            break
        if workers == 1:
            k = todo.pop(0)
            results[order[k]] = {"path": tasks[k][0], "keep": "error: worker died"}
            done += 1
        workers = 1
    return results


def compose_runtime(manifest: dict | None = None, *, manifest_path: str | None = None) -> str:
    """The addon's autorun file: manifest loader + shared runtime (loaded once, newest core wins).
    When `manifest_path` is provided, the JSON/LZMA manifest is loaded from `data_static/gmot/` via
    `file.Read(..., "GAME")` so `!gmot_<slug>.lua` stays ~31 KiB LZMA — well under GMod's 64 KiB
    `AddCSLuaFile` dedicated-server limit regardless of addon size."""
    decoder = (PACKAGE / "decoder.lua").read_text(encoding="utf-8")
    runtime = (PACKAGE / "runtime.lua").read_text(encoding="utf-8")
    if manifest_path:
        mp = manifest_path.replace("\\", "/").replace('"', '\\"')
        loader = (
            "local MANIFEST\n"
            "do\n"
            f'    local _raw = file.Read("{mp}", "GAME")\n'
            '    if _raw and _raw ~= "" then\n'
            "        if string.byte(_raw, 1) ~= 123 then _raw = util.Decompress(_raw) end\n"
            '        if _raw and _raw ~= "" then MANIFEST = util.JSONToTable(_raw) end\n'
            "    end\n"
            f'    if not MANIFEST then print("[GMOT] missing manifest: {mp}") end\n'
            "end\n"
        )
    else:
        payload = json.dumps(manifest or {}, separators=(",", ":"), sort_keys=True)
        level = "=="
        while f"]{level}]" in payload:
            level += "="
        loader = f"local MANIFEST = util.JSONToTable([{level}[{payload}]{level}])\n"
    return ("-- Texture stream of this addon (GMod Addon Optimizer): textures decoded in game, see the runtime below.\n"
            "if SERVER then AddCSLuaFile() return end\n"
            f"{loader}"
            f"if (GMOT and GMOT.CORE or 0) < {CORE_VERSION} then\n"
            f"{decoder}\n{runtime}\nGMOT.CORE = {CORE_VERSION}\nend\n"
            "GMOT.Register(MANIFEST)\n")


def _folder_group(ref: str) -> str:
    """Exact parent directory for tight per-car / per-weapon GMOP solid pack locality."""
    return ref.rsplit("/", 1)[0] if "/" in ref else ""


def _order_delta_adjacent(members: list[str], delta_dep: dict[str, str]) -> list[str]:
    """Place delta targets right after their same-group base so they land in the same GMOP pack."""
    mset = set(members)
    children: dict[str, list[str]] = {}
    deferred: set[str] = set()
    for m in members:
        b = delta_dep.get(m)
        if b and b in mset and b != m:
            children.setdefault(b, []).append(m)
            deferred.add(m)
    out: list[str] = []
    for m in members:
        if m in deferred:
            continue
        out.append(m)
        if m in children:
            out.extend(children[m])
    return out


def convert(
    root: Path,
    jobs: int = 4,
    target: float = DEFAULT_TARGET_DB,
    fill: int = DEFAULT_FILL_LEVELS,
    siblings: list[Path] | None = None,
    emit=None,
    direct: dict | None = None,
    *,
    solid_min_group: int = SOLID_MIN_GROUP,
    enable_delta: bool = True,
) -> dict:
    """Stream the textures of the addon folder `root` in place using GMOT v3."""
    from texlab.density import sibling_roots
    from texlab.materials import MaterialResolver, repair_vmt_under
    from texlab.packing import stream_extension

    from .choose import alpha_uses, read_vmts
    from .codec_v3 import pack_solid_gmop, strip_blob_to_raw

    root = Path(root)
    emit = emit or (lambda *a: None)
    slug = slug_for(root.name)
    ext, packed = stream_extension(str(root), BLOB_DIR)
    summary = {
        "slug": slug, "version": 3, "target_db": target, "fill_levels": fill,
        "streamed": 0, "before": 0, "blobs": 0, "placeholders": 0, "runtime": 0,
        "dedup_saved": 0, "delta_count": 0, "delta_saved": 0, "solid_packs": 0, "solid_saved": 0,
        "kept": {}, "rows": [],
    }
    def _find_dir(base: Path, name: str) -> Path | None:
        direct = base / name
        if direct.is_dir():
            return direct
        want = name.lower()
        try:
            return next((q for q in base.iterdir() if q.is_dir() and q.name.lower() == want), None)
        except OSError:
            return None

    mat_dir = _find_dir(root, "materials")
    if (root / BLOB_DIR).exists() or mat_dir is None:
        summary["skipped"] = "already streamed" if (root / BLOB_DIR).exists() else "no materials"
        return summary
    repair_vmt_under(root)
    if siblings is None:
        siblings = sibling_roots(root)
    roots = [root] + list(siblings)
    resolver = MaterialResolver(roots)
    vmts = read_vmts(resolver)
    uses = alpha_uses(vmts, roots, resolver)
    ours = {}
    for p in sorted(mat_dir.rglob("*")):
        if p.is_file() and p.suffix.lower() == ".vtf":
            ours[p.relative_to(mat_dir).as_posix().lower()[:-4]] = p

    from texlab.size_bound import size_bound_refs
    from texlab.vtf import read_vtf_size
    bound = size_bound_refs(root) & ours.keys()
    for ref in bound:
        del ours[ref]
    if bound:
        summary["kept"]["size_bound"] = len(bound)

    # In hybrid map addons (maps/*.bsp present), never stream engine skybox/ or maps/
    # textures (static BSP texture refs + frame-0 skybox draw without GMOT proxy/stub).
    maps_dir = _find_dir(root, "maps")
    has_bsp = bool(
        maps_dir is not None
        and any(p.is_file() and p.suffix.lower() == ".bsp" for p in maps_dir.rglob("*"))
    )
    if has_bsp:
        map_sky = {ref for ref in ours if ref.startswith(("skybox/", "maps/"))}
        for ref in map_sky:
            del ours[ref]
        if map_sky:
            summary["kept"]["map_sky"] = len(map_sky)

    # Protect lighting LUTs ($lightwarptexture/$phongwarptexture/...), EyeRefract textures
    # ($iris/$corneatexture/$ambientoccltexture/$envmap), and small (<=256px) Eyes/Teeth textures
    lut_params = ("$lightwarptexture", "$phongwarptexture", "$fresnelwarptexture", "$ramptexture")
    lut_refs: set[str] = set()
    eyerefract_refs: set[str] = set()
    eye_teeth_refs: set[str] = set()
    for vref, sh, _params in vmts:
        m = resolver.material(vref)
        if m is None:
            continue
        sh_l = (sh or "").lower()
        all_t = m.all_textures()
        if sh_l == "eyerefract":
            eyerefract_refs.update(tref for _p, tref in all_t if tref in ours)
        elif sh_l in ("eyes", "teeth"):
            eye_teeth_refs.update(tref for _p, tref in all_t if tref in ours)
        for param, tref in all_t:
            if tref in ours and (param in lut_params or param == "$corneatexture"):
                lut_refs.add(tref)

    for reason, group in (("lut", lut_refs), ("eye_refract", eyerefract_refs - lut_refs)):
        hit = group & ours.keys()
        for ref in hit:
            del ours[ref]
        if hit:
            summary["kept"][reason] = len(hit)

    eye_small: set[str] = set()
    for ref in list(eye_teeth_refs & ours.keys()):
        try:
            w, h, _m = read_vtf_size(ours[ref])
            if max(w, h) <= 256:
                eye_small.add(ref)
        except Exception:
            pass
    for ref in eye_small:
        del ours[ref]
    if eye_small:
        summary["kept"]["eye_small"] = len(eye_small)

    refs = {}
    for vref, _sh, params in vmts:
        m = resolver.material(vref)
        for param, tref in (m.all_textures() if m else ()):
            if tref in ours:
                refs.setdefault(tref, [])
                if (vref, param) not in refs[tref]:
                    refs[tref].append((vref, param))

    model_tex = {}
    models_dir = _find_dir(root, "models")
    own_mdls = sorted(p for p in models_dir.rglob("*") if p.is_file() and p.suffix.lower() == ".mdl") if models_dir else []
    for mdl in own_mdls:
        t = _model_textures(mdl, resolver) & ours.keys()
        if t:
            model_tex[mdl.relative_to(root).as_posix().lower()] = t
    for sib in siblings:
        sres = MaterialResolver([sib, root])
        sib_models = _find_dir(Path(sib), "models")
        sib_mdls = sorted(p for p in sib_models.rglob("*") if p.is_file() and p.suffix.lower() == ".mdl") if sib_models else []
        for mdl in sib_mdls:
            t = _model_textures(mdl, sres) & ours.keys()
            if t:
                key = mdl.relative_to(sib).as_posix().lower()
                model_tex[key] = model_tex.get(key, set()) | t
    reached = set().union(*model_tex.values()) if model_tex else set()
    classes = classify(ours, reached, refs, {vref: sh for vref, sh, _p in vmts}, roots)

    order = sorted(ours)
    tmp_dir = root / BLOB_DIR / ("tmp_" + slug)
    direct = {direct_key(p): d for p, d in (direct or {}).items()}
    tasks = [
        (str(ours[ref]), uses.get(ref), target, fill, str(tmp_dir / f"{k}.tmp"), direct.get(direct_key(ours[ref])))
        for k, ref in enumerate(order)
    ]
    results = _run_tasks(tasks, order, jobs, root, emit)
    summary["direct"] = sum(1 for t in tasks if t[5] is not None)
    summary["direct_kept"] = [
        tasks[k][0] for k, ref in enumerate(order)
        if tasks[k][5] is not None and "keep" in results[ref]
    ]

    streamed_refs = [ref for ref in order if "keep" not in results[ref]]

    for ref in order:
        r = results[ref]
        if "keep" in r:
            summary["kept"][r["keep"]] = summary["kept"].get(r["keep"], 0) + 1

    if not streamed_refs:
        if tmp_dir.is_dir():
            for leftover in tmp_dir.glob("*"):
                leftover.unlink()
            tmp_dir.rmdir()
        return summary

    # Pass 2A: Exact within-addon dedup FIRST (identical blobs share one owner before delta & solid pack)
    index: dict[str, int] = {}
    sha_to_owner: dict[bytes, str] = {}
    owner_of: dict[str, str] = {}
    unique_owners: list[str] = []
    for ref in streamed_refs:
        i = len(index) + 1
        index[ref] = i
        sh = results[ref]["sha1"]
        if sh in sha_to_owner:
            owner_of[ref] = sha_to_owner[sh]
            summary["dedup_saved"] += results[ref]["blob"]
        else:
            sha_to_owner[sh] = ref
            owner_of[ref] = ref
            unique_owners.append(ref)

    # Pass 2B: Cross-texture affine + sparse residual delta coding on unique owners
    delta_dep: dict[str, str] = {}
    if enable_delta and len(unique_owners) >= 2:
        pairs = _select_delta_pairs(unique_owners, results)
        if pairs:
            dt_tasks = [
                (tgt, base, results[tgt], results[base]["tmp_blob"])
                for tgt, base in pairs
            ]
            if jobs > 1 and len(dt_tasks) > 1:
                from texlab.jobs import process_pool
                with process_pool(min(jobs, len(dt_tasks))) as ex:
                    dres = list(ex.map(_try_delta_one, dt_tasks))
            else:
                dres = [_try_delta_one(t) for t in dt_tasks]
            for dr in dres:
                if dr is not None:
                    tr = dr["tgt_ref"]
                    saved = results[tr]["blob"] - dr["blob"]
                    results[tr]["blob"] = dr["blob"]
                    results[tr]["sha1"] = dr["sha1"]
                    delta_dep[tr] = dr["base_ref"]
                    summary["delta_count"] += 1
                    summary["delta_saved"] += saved

    # Deterministic content-based slug (using final owner sha1 for every streamed ref)
    content = hashlib.sha1()
    for ref in streamed_refs:
        content.update(ref.encode("utf-8") + b"\0" + results[owner_of[ref]]["sha1"])
    slug = slug[:5] + content.hexdigest()[:7]
    summary["slug"] = slug
    summary["blob_ext"], summary["packed"] = ext, packed

    blob_dir = root / BLOB_DIR / slug
    blob_dir.mkdir(parents=True, exist_ok=True)

    # Pass 3: Solid per-car / per-weapon LZMA packing (GMOP v1) for eligible groups of single-chunk blobs
    owner_blob_rel: dict[str, str] = {}
    owner_slice: dict[str, list[int]] = {}
    physical_bytes = 0

    if solid_min_group > 0 and len(unique_owners) >= solid_min_group:
        # Map textures owned by a single .mdl to that model so flat shared folders
        # (e.g. models/vehicles/ with 10 cars in one dir) keep each car's textures contiguous.
        tex_mdls: dict[str, list[str]] = {}
        for mdl_name, tset in sorted(model_tex.items()):
            for tref in tset:
                tex_mdls.setdefault(tref, []).append(mdl_name)
        single_mdl = {tref: mdls[0] for tref, mdls in tex_mdls.items() if len(mdls) == 1}

        by_folder: dict[tuple[int, str], list[str]] = {}
        for owner in unique_owners:
            r = results[owner]
            if r.get("nchunks", 1) == 1:
                by_folder.setdefault((classes[owner], _folder_group(owner)), []).append(owner)

        pack_groups: list[list[str]] = []
        leftover_by_cls: dict[int, list[str]] = {}
        for (cls_id, _fg), members in sorted(by_folder.items()):
            members.sort(key=lambda o: (single_mdl.get(o, ""), o))
            ordered = _order_delta_adjacent(members, delta_dep)
            if len(ordered) >= solid_min_group:
                pack_groups.append(ordered)
            else:
                leftover_by_cls.setdefault(cls_id, []).extend(ordered)
        for _cls_id, members in sorted(leftover_by_cls.items()):
            if len(members) >= solid_min_group:
                pack_groups.append(_order_delta_adjacent(members, delta_dep))

        pack_num = 0
        for group in pack_groups:
            # Partition into <= SOLID_MAX_RAW uncompressed blocks
            cur_owners: list[str] = []
            cur_raws: list[bytes] = []
            cur_raw_sz = 0
            cur_iso_sz = 0

            def flush_group():
                nonlocal pack_num, physical_bytes, cur_owners, cur_raws, cur_raw_sz, cur_iso_sz
                if len(cur_owners) >= 2:
                    pack_bytes, slices = pack_solid_gmop(cur_raws)
                    if len(pack_bytes) < cur_iso_sz:
                        pack_num += 1
                        rel_p = f"{BLOB_DIR}/{slug}/p{pack_num}{ext}"
                        _write_atomic(blob_dir / f"p{pack_num}{ext}", pack_bytes)
                        physical_bytes += len(pack_bytes)
                        summary["solid_packs"] += 1
                        summary["solid_saved"] += cur_iso_sz - len(pack_bytes)
                        for ow, (off, ln) in zip(cur_owners, slices):
                            owner_blob_rel[ow] = rel_p
                            owner_slice[ow] = [off, ln]
                cur_owners, cur_raws, cur_raw_sz, cur_iso_sz = [], [], 0, 0

            for ow in group:
                iso_bytes = Path(results[ow]["tmp_blob"]).read_bytes()
                raw_b = strip_blob_to_raw(iso_bytes)
                if cur_owners and (cur_raw_sz + len(raw_b) > SOLID_MAX_RAW):
                    flush_group()
                if len(raw_b) > SOLID_MAX_RAW:
                    continue  # leave huge standalone blob uncompressed-grouped outside solid pack
                cur_owners.append(ow)
                cur_raws.append(raw_b)
                cur_raw_sz += len(raw_b)
                cur_iso_sz += len(iso_bytes)
            flush_group()

    # Write remaining standalone unique blobs
    for ow in unique_owners:
        if ow not in owner_blob_rel:
            i = index[ow]
            dest = blob_dir / f"{i}{ext}"
            os.replace(results[ow]["tmp_blob"], dest)
            owner_blob_rel[ow] = f"{BLOB_DIR}/{slug}/{i}{ext}"
            physical_bytes += dest.stat().st_size

    # Write placeholders & assemble manifest
    tex = []
    slices_man: dict[str, list[int]] = {}
    deps_man: dict[str, int] = {}
    for ref in streamed_refs:
        r = results[ref]
        i = index[ref]
        ow = owner_of[ref]
        _write_atomic(ours[ref], r.pop("placeholder"))
        ph = ours[ref].stat().st_size
        flat = [x for pair in refs.get(ref, []) for x in pair]
        # Multi-slice textures always decode at full res (no _p preview)
        side_man = min(r["side"], PREVIEW_SIDE) if r.get("multi") else r["side"]
        tex.append([owner_blob_rel[ow], ref, side_man, flat, classes[ref]])
        if ow in owner_slice:
            slices_man[str(i)] = owner_slice[ow]
        if ow in delta_dep:
            deps_man[str(i)] = index[delta_dep[ow]]
        summary["streamed"] += 1
        summary["before"] += r["before"]
        summary["placeholders"] += ph
        summary["rows"].append({
            "path": ours[ref].relative_to(root).as_posix(),
            "i": i,
            "class": classes[ref],
            "before": r["before"],
            "blob": results[ow]["blob"],
            "placeholder": ph,
            "mode": r["mode"],
            "delta": ow in delta_dep,
            "solid": ow in owner_slice,
            "dedup": ow != ref,
            **{k2: r[k2] for k2 in ("normal", "alpha", "step", "drop", "alpha_step", "rgb_db", "alpha_db", "ssim")},
        })
    summary["blobs"] = physical_bytes

    if tmp_dir.is_dir():
        for leftover in tmp_dir.glob("*"):
            leftover.unlink()
        tmp_dir.rmdir()

    models = {}
    for model, t in sorted(model_tex.items()):
        ids = sorted(index[x] for x in t if x in index)
        if ids:
            models[model] = ids
    manifest: dict = {"slug": slug, "tex": tex, "models": models}
    if slices_man:
        manifest["slices"] = slices_man
    if deps_man:
        manifest["deps"] = deps_man
    from .codec import lzma_chunk
    payload = json.dumps(manifest, separators=(",", ":"), sort_keys=True).encode("utf-8")
    man_bytes = lzma_chunk(payload) if len(payload) > 256 else payload
    man_rel = f"{BLOB_DIR}/{slug}_manifest{ext}"
    man_file = root / man_rel
    man_file.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(man_file, man_bytes)
    lua = runtime_path(root, slug)
    lua.parent.mkdir(parents=True, exist_ok=True)
    lua.write_text(compose_runtime(manifest_path=man_rel), encoding="utf-8", newline="\n")
    summary["manifest"] = man_rel
    summary["manifest_bytes"] = man_file.stat().st_size
    summary["runtime"] = lua.stat().st_size + summary["manifest_bytes"]
    summary["models"] = len(models)
    return summary


def main(argv=None) -> int:
    """python -m texture_stream <addon> [--jobs N] [--target DB] [--fill N] [--report PATH]"""
    import argparse
    ap = argparse.ArgumentParser(prog="texture_stream")
    ap.add_argument("addon")
    ap.add_argument("--jobs", type=int, default=max(1, min(8, (os.cpu_count() or 2) // 2)))
    ap.add_argument("--target", type=float, default=DEFAULT_TARGET_DB)
    ap.add_argument("--fill", type=int, default=DEFAULT_FILL_LEVELS)
    ap.add_argument("--report")
    args = ap.parse_args(argv)
    s = convert(Path(args.addon), args.jobs, args.target, args.fill)
    if args.report:
        Path(args.report).write_text(json.dumps(s, indent=1), encoding="utf-8")
    print(f"texture stream v3: {s['streamed']} textures {s['before']:,} -> blobs {s['blobs']:,} + placeholders "
          f"{s['placeholders']:,} + runtime {s['runtime']:,} bytes (solid={s['solid_packs']} saved={s['solid_saved']:,}, "
          f"delta={s['delta_count']} saved={s['delta_saved']:,}, dedup={s['dedup_saved']:,}); kept {s['kept']}", flush=True)
    return 0
