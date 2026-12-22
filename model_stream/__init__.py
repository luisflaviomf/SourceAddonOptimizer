"""Models "Tela" profile "stream": compressed original geometry drawn by a Lua runtime.

A streamed model keeps its MDL (bones, bodygroups, attachments, physics) with a silhouette-aware lean
coarse stand-in mesh (what the engine draws for shadows, far away and as fallback). Its full LOD0
geometry is stored compressed (GMOS v9, encoder.py) in data_static/gmo/, and lua/autorun/client/
gmo_stream_<addon>.lua (runtime.lua + manifest) decodes it into IMeshes and draws them in place of the
model with the engine's own lighting (one-triangle light probe per entity), skins, bodygroups,
(sub)materials, colour, translucency, flashlights, and bullet marks.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
PROBE_NAME = "probe_v1"
DEFAULT_MIN_BYTES = 4_000           # stream all rigid models >= 4 KB (incl. wheels & small props)
DEFAULT_ALWAYS_BYTES = 400_000      # models at least this big are always streamed (when eligible)
DEFAULT_KEEP = ""                   # GMOS v9 streams wheels cleanly at full crisp geometry & tangents!
COARSE_RATIO = 0.02


STREAM_DIR = "data_static/gmo"


def stream_name(rel_model: str, ext: str = ".dat") -> str:
    """data_static path of a model's stream (same for every addon that ships this model path). ext is
    the file type the addon's packer keeps (texlab.packing.stream_extension); the runtime reads the
    path from the manifest."""
    return f"{STREAM_DIR}/" + hashlib.sha1(rel_model.lower().encode("utf-8")).hexdigest()[:16] + ext


def wants_stream(rel_model: str, size: int, min_bytes: int = DEFAULT_MIN_BYTES,
                 always_bytes: int = DEFAULT_ALWAYS_BYTES, keep: str = DEFAULT_KEEP) -> bool:
    if size >= always_bytes:
        return True
    if size < min_bytes:
        return False
    if keep:
        return not re.search(keep, Path(rel_model).name.lower())
    return True


def stream_model(mdl: Path, rel_model: str, out_root: Path, resolver, ratio: float = COARSE_RATIO,
                 ext: str = ".dat", pool_plan: dict | None = None):
    """Encode mdl (original files) into out_root/<stream_name> and return the coarse stand-in bytes
    (mdl, vvd, vtx) and stream size. Raises ValueError when the model cannot be streamed."""
    from model_screen.binary import rewrite_model_bytes
    from . import coarse, encoder
    ok, why = encoder.eligible(mdl)
    if not ok:
        raise ValueError(why)
    data = encoder.encode(mdl, resolver, pool_plan=pool_plan)
    tris = coarse.coarse_tris(mdl, ratio)
    m, v, x, _ = rewrite_model_bytes(mdl, tris, drop_tangents=False)
    target = out_root / stream_name(rel_model, ext)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(target)
    return m, v, x, len(data)


def write_runtime(out_root: Path, manifest: dict, addon_name: str) -> list[Path]:
    """Light probe model + runtime with this addon's manifest. Returns the written files."""
    written = []
    probe_dir = out_root / "models" / "gmo_stream"
    probe_dir.mkdir(parents=True, exist_ok=True)
    for ext in (".mdl", ".vvd", ".dx90.vtx"):
        dst = probe_dir / (PROBE_NAME + ext)
        shutil.copyfile(PACKAGE / "probe" / (PROBE_NAME + ext), dst)
        written.append(dst)
    for name in (PROBE_NAME + ".vmt", PROBE_NAME + "_normal.vtf"):
        dst = out_root / "materials" / "gmo_stream" / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PACKAGE / "probe" / name, dst)
        written.append(dst)
    slug = hashlib.sha1(
        (addon_name.lower() + "\0" + "\n".join(sorted(manifest))).encode("utf-8")
    ).hexdigest()[:10]
    # Keep the AddCSLuaFile client script permanently well under srcds's hard 64 KB LZMA ceiling
    # by storing the model->stream manifest JSON in data_static/gmo/ (packed in .gma, read via GAME).
    man_ext = next((Path(v).suffix for v in manifest.values() if Path(v).suffix), ".dat")
    man_rel = f"{STREAM_DIR}/m_{slug}{man_ext}"
    man_path = out_root / man_rel
    man_path.parent.mkdir(parents=True, exist_ok=True)
    man_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8", newline="\n")
    written.append(man_path)
    lua = out_root / "lua" / "autorun" / "client" / f"gmo_stream_{slug}.lua"
    lua.parent.mkdir(parents=True, exist_ok=True)
    body = (PACKAGE / "runtime.lua").read_text(encoding="utf-8")
    text = ("-- streamed models of this addon (GMod Addon Optimizer, merged into the shared GMOS runtime)\n"
            f'GMOS_PENDING_MANIFEST_PATH = "{man_rel}"\n' + body)
    lua.write_text(text, encoding="utf-8", newline="\n")
    written.append(lua)
    sv = out_root / "lua" / "autorun" / "server" / f"gmo_stream_sv_{slug}.lua"
    sv.parent.mkdir(parents=True, exist_ok=True)
    sv.write_text("-- streamed models of this addon (GMod Addon Optimizer): see the text below\n"
                  "GMOS_SV_PENDING = util.JSONToTable([==[" + json.dumps(sorted(manifest)) + "]==])\n"
                  + (PACKAGE / "server.lua").read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    written.append(sv)
    return written
