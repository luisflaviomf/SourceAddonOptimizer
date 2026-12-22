"""Direct binary rewriting of compiled Source models (MDL + VVD + .dx90.vtx), no decompile.

rewrite_model() keeps a subset of each mesh's original vertices (exact bytes: position, normal,
UV, bone weights, tangent) and a new triangle list per mesh. MDL vertex counts/offsets are
patched in place, the VVD is rebuilt compactly, the VTX is regenerated from its parsed tree
(bone state changes, flags, material replacement lists copied verbatim).

Supported: VTX v7, one LOD, VVD without fixups, meshes without flexes (checked, else refused).
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

VVD_V = 48
VTX_VERT = 9


# ----------------------------------------------------------------------------- VTX tree

@dataclass
class Strip:
    num_bones: int
    flags: int
    bone_changes: bytes          # raw (hardwareID, newBoneID) pairs
    num_indices: int
    index_offset: int
    num_verts: int
    vert_offset: int
    topology_count: int = 0      # MDL v49 StripHeader_t (35 bytes) extra fields
    topology_offset: int = 0


@dataclass
class StripGroup:
    flags: int
    verts: np.ndarray            # (n, 9) uint8 raw vertex records
    indices: np.ndarray          # (m,) uint16
    strips: list[Strip]
    topology: bytes = b""        # MDL v49 StripGroupHeader_t (33 bytes) optional topology bytes


@dataclass
class Mesh:
    flags: int
    groups: list[StripGroup]


@dataclass
class Lod:
    switch_point: float
    meshes: list[Mesh]


@dataclass
class Vtx:
    header: bytes                # first 36 bytes (offsets rewritten on save)
    bodyparts: list[list[list[Lod]]]   # [bodypart][model][lod]
    mat_replacement: bytes       # raw tail block (material replacement lists + strings)
    sg_stride: int = 25          # 25 for MDL v44-v48, 33 for MDL v49 (extra topology fields)
    strip_stride: int = 27       # 27 for MDL v44-v48, 35 for MDL v49 (extra topology fields)


def _parse_vtx_with_stride(raw: bytes, sg_stride: int, strip_stride: int) -> tuple[Vtx, int]:
    """Parse VTX v7 using explicit StripGroup / Strip header strides. Returns (Vtx, gap_count)."""
    ver = struct.unpack_from("<i", raw, 0)[0]
    if ver != 7:
        raise ValueError("unsupported VTX version")
    nraw = len(raw)
    nlods, mrl, nbp, bpo = struct.unpack_from("<iiii", raw, 20)
    if nlods < 0 or nbp < 0 or bpo < 0 or bpo + nbp * 8 > nraw:
        raise ValueError("VTX header out of bounds")
    ends = [36, bpo + nbp * 8]
    sg_spans: list[tuple[int, int]] = []
    st_spans: list[tuple[int, int]] = []
    bodyparts = []
    for b in range(nbp):
        bp = bpo + b * 8
        nmodels, mo = struct.unpack_from("<ii", raw, bp)
        if nmodels < 0 or (nmodels and (bp + mo < 0 or bp + mo + nmodels * 8 > nraw)):
            raise ValueError("VTX model array out of bounds")
        models = []
        for mi in range(nmodels):
            mp = bp + mo + mi * 8
            nl, lo = struct.unpack_from("<ii", raw, mp)
            if nl < 0 or (nl and (mp + lo < 0 or mp + lo + nl * 12 > nraw)):
                raise ValueError("VTX LOD array out of bounds")
            lods = []
            for li in range(nl):
                lp = mp + lo + li * 12
                nmeshes, meo, sw = struct.unpack_from("<iif", raw, lp)
                if nmeshes < 0 or (nmeshes and (lp + meo < 0 or lp + meo + nmeshes * 9 > nraw)):
                    raise ValueError("VTX mesh array out of bounds")
                meshes = []
                for k in range(nmeshes):
                    kp = lp + meo + k * 9
                    nsg, sgo, mflags = struct.unpack_from("<iiB", raw, kp)
                    if nsg < 0 or (nsg and (kp + sgo < 0 or kp + sgo + nsg * sg_stride > nraw)):
                        raise ValueError("VTX strip-group array out of bounds")
                    if nsg:
                        sg_spans.append((kp + sgo, kp + sgo + nsg * sg_stride))
                        ends.append(kp + sgo + nsg * sg_stride)
                    groups = []
                    for g in range(nsg):
                        gp = kp + sgo + g * sg_stride
                        nv, vo, ni, io, ns, so, gflags = struct.unpack_from("<iiiiiiB", raw, gp)
                        if nv < 0 or ni < 0 or ns < 0:
                            raise ValueError("negative VTX strip-group count")
                        if nv and (gp + vo < 0 or gp + vo + nv * VTX_VERT > nraw):
                            raise ValueError("VTX vertices out of bounds")
                        if ni and (gp + io < 0 or gp + io + ni * 2 > nraw):
                            raise ValueError("VTX indices out of bounds")
                        if ns and (gp + so < 0 or gp + so + ns * strip_stride > nraw):
                            raise ValueError("VTX strips out of bounds")
                        topo = b""
                        if sg_stride == 33:
                            ntop, topo_off = struct.unpack_from("<ii", raw, gp + 25)
                            if ntop < 0 or ntop > 10_000_000:
                                raise ValueError("invalid VTX topology count")
                            if ntop:
                                if gp + topo_off < 0 or gp + topo_off + ntop * 2 > nraw:
                                    raise ValueError("VTX topology out of bounds")
                                topo = raw[gp + topo_off: gp + topo_off + ntop * 2]
                                ends.append(gp + topo_off + ntop * 2)
                        verts = (np.frombuffer(raw, np.uint8, nv * VTX_VERT, gp + vo).reshape(nv, VTX_VERT).copy()
                                 if nv else np.zeros((0, VTX_VERT), np.uint8))
                        idx = (np.frombuffer(raw, "<u2", ni, gp + io).copy()
                               if ni else np.zeros(0, np.uint16))
                        if ni and nv and int(idx.max()) >= nv:
                            raise ValueError("VTX index exceeds strip-group vertex count")
                        if nv:
                            ends.append(gp + vo + nv * VTX_VERT)
                        if ni:
                            ends.append(gp + io + ni * 2)
                        if ns:
                            st_spans.append((gp + so, gp + so + ns * strip_stride))
                            ends.append(gp + so + ns * strip_stride)
                        strips = []
                        for s in range(ns):
                            sp = gp + so + s * strip_stride
                            sni, sio, snv, svo, snb, sflags, nbsc, bsco = struct.unpack_from("<iiiihBii", raw, sp)
                            if sni < 0 or sio < 0 or sio + sni > ni or snv < 0 or svo < 0 or svo + snv > nv:
                                raise ValueError("VTX strip range out of bounds")
                            if snb < 0 or nbsc < 0 or nbsc > 1024 or (sflags & ~0x07) != 0:
                                raise ValueError("invalid VTX strip header")
                            if nbsc:
                                if sp + bsco < 0 or sp + bsco + nbsc * 8 > nraw:
                                    raise ValueError("VTX bone changes out of bounds")
                                bsc = raw[sp + bsco: sp + bsco + nbsc * 8]
                                ends.append(sp + bsco + nbsc * 8)
                            else:
                                bsc = b""
                            st_ntop = st_topo = 0
                            if strip_stride == 35:
                                st_ntop, st_topo = struct.unpack_from("<ii", raw, sp + 27)
                                if st_ntop < 0 or st_ntop > (len(topo) // 2):
                                    raise ValueError("invalid VTX strip topology count")
                            strips.append(Strip(snb, sflags, bsc, sni, sio, snv, svo, st_ntop, st_topo))
                        groups.append(StripGroup(gflags, verts, idx, strips, topo))
                    meshes.append(Mesh(mflags, groups))
                lods.append(Lod(sw, meshes))
            models.append(lods)
        bodyparts.append(models)
    tail = b""
    if mrl and mrl >= max(ends, default=0):
        tail = raw[mrl:]
    elif mrl:
        raise ValueError("material replacement list is not the trailing block")
    # Count exact 8-byte gaps between consecutive strip-group / strip header blocks (hallmark of v49 read as v48)
    gaps = 0
    for spans in (sg_spans, st_spans):
        spans.sort()
        for (_, e0), (s1, _) in zip(spans, spans[1:]):
            if s1 - e0 == 8:
                gaps += 1
    return Vtx(raw[:36], bodyparts, tail, sg_stride=sg_stride, strip_stride=strip_stride), gaps


def parse_vtx(raw: bytes, mdl_version: int | None = None) -> Vtx:
    """Parse VTX v7, supporting both MDL v44-v48 (25/27-byte) and MDL v49 (33/35-byte) strip headers."""
    order = ((33, 35), (25, 27)) if (mdl_version is not None and mdl_version >= 49) else ((25, 27), (33, 35))
    first_err = None
    best: tuple[Vtx, int] | None = None
    for sg_s, st_s in order:
        try:
            vtx, gaps = _parse_vtx_with_stride(raw, sg_s, st_s)
        except (ValueError, struct.error, IndexError) as exc:
            if first_err is None:
                first_err = exc
            continue
        if gaps == 0:
            return vtx
        if best is None or gaps < best[1]:
            best = (vtx, gaps)
    if best is not None:
        return best[0]
    raise first_err if first_err is not None else ValueError("failed to parse VTX")


def write_vtx(v: Vtx) -> bytes:
    out = bytearray(v.header)
    sg_stride = int(getattr(v, "sg_stride", 25))
    strip_stride = int(getattr(v, "strip_stride", 27))

    def alloc(n):
        pos = len(out)
        out.extend(b"\0" * n)
        return pos

    nbp = len(v.bodyparts)
    bp_pos = alloc(8 * nbp)
    struct.pack_into("<ii", out, 28, nbp, bp_pos)
    # level by level so each array of headers is contiguous
    model_hdr = []
    for b, models in enumerate(v.bodyparts):
        mp = alloc(8 * len(models))
        struct.pack_into("<ii", out, bp_pos + b * 8, len(models), mp - (bp_pos + b * 8))
        model_hdr.append(mp)
    lod_hdr = {}
    for b, models in enumerate(v.bodyparts):
        for m, lods in enumerate(models):
            hp = model_hdr[b] + m * 8
            lp = alloc(12 * len(lods)) if lods else hp
            struct.pack_into("<ii", out, hp, len(lods), (lp - hp) if lods else 0)
            lod_hdr[(b, m)] = lp
    mesh_hdr = {}
    for (b, m), lp in lod_hdr.items():
        for li, lod in enumerate(v.bodyparts[b][m]):
            hp = lp + li * 12
            kp = alloc(9 * len(lod.meshes)) if lod.meshes else hp
            struct.pack_into("<iif", out, hp, len(lod.meshes), (kp - hp) if lod.meshes else 0, lod.switch_point)
            mesh_hdr[(b, m, li)] = kp
    group_hdr = {}
    for (b, m, li), kp in mesh_hdr.items():
        for k, mesh in enumerate(v.bodyparts[b][m][li].meshes):
            hp = kp + k * 9
            gp = alloc(sg_stride * len(mesh.groups)) if mesh.groups else hp
            struct.pack_into("<iiB", out, hp, len(mesh.groups), (gp - hp) if mesh.groups else 0, mesh.flags)
            group_hdr[(b, m, li, k)] = gp
    strip_hdr = {}
    for key, gp in group_hdr.items():
        b, m, li, k = key
        for g, grp in enumerate(v.bodyparts[b][m][li].meshes[k].groups):
            hp = gp + g * sg_stride
            sp = alloc(strip_stride * len(grp.strips)) if grp.strips else hp
            strip_hdr[key + (g,)] = (hp, sp)
    # payloads
    v49_empty_topo_hps: list[int] = []
    for key, (hp, sp) in strip_hdr.items():
        b, m, li, k, g = key
        grp = v.bodyparts[b][m][li].meshes[k].groups[g]
        vpos = alloc(grp.verts.size) if grp.verts.size else hp
        if grp.verts.size:
            out[vpos:vpos + grp.verts.size] = grp.verts.tobytes()
        ipos = alloc(grp.indices.size * 2) if grp.indices.size else hp
        if grp.indices.size:
            out[ipos:ipos + grp.indices.size * 2] = grp.indices.astype("<u2").tobytes()
        struct.pack_into("<iiiiiiB", out, hp, len(grp.verts), (vpos - hp) if grp.verts.size else 0,
                         len(grp.indices), (ipos - hp) if grp.indices.size else 0,
                         len(grp.strips), (sp - hp) if grp.strips else 0, grp.flags)
        if sg_stride == 33:
            topo = getattr(grp, "topology", b"") or b""
            if topo:
                tpos = alloc(len(topo))
                out[tpos:tpos + len(topo)] = topo
                struct.pack_into("<ii", out, hp + 25, len(topo) // 2, tpos - hp)
            else:
                struct.pack_into("<ii", out, hp + 25, 0, 0)
                v49_empty_topo_hps.append(hp)
        for s, st in enumerate(grp.strips):
            shp = sp + s * strip_stride
            bpos = alloc(len(st.bone_changes)) if st.bone_changes else shp
            if st.bone_changes:
                out[bpos:bpos + len(st.bone_changes)] = st.bone_changes
            struct.pack_into("<iiiihBii", out, shp, st.num_indices, st.index_offset, st.num_verts, st.vert_offset,
                             st.num_bones, st.flags, len(st.bone_changes) // 8, (bpos - shp) if st.bone_changes else 0)
            if strip_stride == 35:
                struct.pack_into("<ii", out, shp + 27, getattr(st, "topology_count", 0),
                                 getattr(st, "topology_offset", 0))
    if v.mat_replacement:
        mpos = alloc(len(v.mat_replacement))
        out[mpos:] = v.mat_replacement
        struct.pack_into("<i", out, 24, mpos)
    else:
        struct.pack_into("<i", out, 24, 0)
    # Match Valve studiomdl v49: empty topologyOffset points to EOF (len(out) - hp)
    eof = len(out)
    for hp in v49_empty_topo_hps:
        struct.pack_into("<i", out, hp + 29, eof - hp)
    return bytes(out)


# ----------------------------------------------------------------------------- MDL walk

@dataclass
class MdlMesh:
    offset: int          # byte offset of mstudiomesh_t
    numvertices: int
    vertexoffset: int
    numflexes: int


@dataclass
class MdlModel:
    offset: int          # byte offset of mstudiomodel_t
    numvertices: int
    vertexindex: int
    tangentsindex: int
    meshes: list[MdlMesh] = field(default_factory=list)


def walk_mdl(raw: bytes):
    numbodyparts, bodypartindex = struct.unpack_from("<ii", raw, 232)
    numflexdesc = struct.unpack_from("<i", raw, 260)[0]
    parts = []
    for b in range(numbodyparts):
        bb = bodypartindex + b * 16
        _n, nmodels, _base, modelindex = struct.unpack_from("<4i", raw, bb)
        models = []
        for m in range(nmodels):
            mb = bb + modelindex + m * 148
            nmeshes, meshindex, nverts, vindex, tindex = struct.unpack_from("<5i", raw, mb + 72)
            neyeballs = struct.unpack_from("<i", raw, mb + 100)[0]
            model = MdlModel(mb, nverts, vindex, tindex)
            for k in range(nmeshes):
                kb = mb + meshindex + k * 116
                _mat, _mi, mnv, mvo, nflex = struct.unpack_from("<5i", raw, kb)
                model.meshes.append(MdlMesh(kb, mnv, mvo, nflex))
            model.eyeballs = neyeballs
            models.append(model)
        parts.append(models)
    return parts, numflexdesc


# ----------------------------------------------------------------------------- LODs

def flatten_lods(mdl: Path) -> bool:
    """Rewrite a model with LODs (VVD numLODs > 1 / fixup table, VTX numLODs > 1) as its LOD0 alone,
    in place: the VVD gets LOD0's vertex list (the engine's own fixup rule for root LOD 0: every fixup
    entry with lod >= 0, in table order, exactly what the MDL vertex offsets index), the VTX keeps its
    first LOD. Returns False when there is nothing to do or the model asks for a root LOD > 0.
    The engine then draws LOD0 at every distance (the simplified LOD0 of the profile)."""
    vvd_p = mdl.with_suffix(".vvd")
    vtx_p = Path(str(mdl.with_suffix("")) + ".dx90.vtx")
    vvd = vvd_p.read_bytes()
    vtx_raw = vtx_p.read_bytes()
    nlods = struct.unpack_from("<i", vvd, 12)[0]
    lodv = list(struct.unpack_from("<8i", vvd, 16))
    nfix, fixstart, vstart, tstart = struct.unpack_from("<4i", vvd, 48)
    vtx_nlods = struct.unpack_from("<i", vtx_raw, 20)[0]
    if nlods <= 1 and nfix == 0 and vtx_nlods <= 1:
        return False
    raw_mdl = mdl.read_bytes()
    if raw_mdl[377] != 0:          # studiohdr_t.rootLOD
        return False
    mdl_ver = struct.unpack_from("<i", raw_mdl, 4)[0]
    n_all = lodv[0]
    V = np.frombuffer(vvd, np.uint8, n_all * VVD_V, vstart).reshape(n_all, VVD_V)
    T = np.frombuffer(vvd, np.uint8, n_all * 16, tstart).reshape(n_all, 16) if (tstart and tstart + n_all * 16 <= len(vvd)) else None
    if nfix:
        parts = []
        for i in range(nfix):
            lod, src, count = struct.unpack_from("<3i", vvd, fixstart + i * 12)
            if lod >= 0:
                parts.append(np.arange(src, src + count))
        order = np.concatenate(parts) if parts else np.zeros(0, np.int64)
    else:
        order = np.arange(n_all)
    n0 = len(order)
    header = bytearray(vvd[:64])
    struct.pack_into("<i", header, 12, 1)
    struct.pack_into("<8i", header, 16, *([n0] * 8))
    if n0 > 0:
        tstart_new = 64 + n0 * VVD_V
        if T is not None:
            t_bytes = T[order].tobytes()
        else:
            # Dec-2026 GMod datacache.dll rejects tangentDataStart == 0 when numLODVertexes[0] > 0.
            t_arr = np.zeros((n0, 4), np.float32)
            t_arr[:, 0] = 1.0
            t_arr[:, 3] = 1.0
            t_bytes = t_arr.tobytes()
    else:
        tstart_new = 0
        t_bytes = b""
    struct.pack_into("<4i", header, 48, 0, 64, 64, tstart_new)
    new_vvd = bytes(header) + V[order].tobytes() + t_bytes
    tree = parse_vtx(vtx_raw, mdl_version=mdl_ver)
    for models in tree.bodyparts:
        for m, lods in enumerate(models):
            models[m] = lods[:1]
    head = bytearray(tree.header)
    struct.pack_into("<i", head, 20, min(1, vtx_nlods))
    tree.header = bytes(head)
    new_vtx = write_vtx(tree)
    vvd_p.write_bytes(new_vvd)
    vtx_p.write_bytes(new_vtx)
    return True


# ----------------------------------------------------------------------------- rewrite

def mesh_arrays(mdl: Path):
    """Per (bodypart, model, mesh): VVD slice indices and VTX triangles in mesh-local ids."""
    raw_mdl = mdl.read_bytes()
    mdl_ver = struct.unpack_from("<i", raw_mdl, 4)[0]
    parts, nflex = walk_mdl(raw_mdl)
    vtx = parse_vtx(Path(str(mdl.with_suffix("")) + ".dx90.vtx").read_bytes(), mdl_version=mdl_ver)
    out = []
    for b, models in enumerate(parts):
        for m, model in enumerate(models):
            lods = vtx.bodyparts[b][m]
            for k, mesh in enumerate(model.meshes):
                start = model.vertexindex // VVD_V + mesh.vertexoffset
                tris = np.zeros((0, 3), np.int64)
                if lods and k < len(lods[0].meshes):
                    for grp in lods[0].meshes[k].groups:
                        orig = grp.verts[:, 4].astype(np.int64) | (grp.verts[:, 5].astype(np.int64) << 8)
                        for st in grp.strips:
                            if not st.flags & 1:
                                raise ValueError("triangle strips not supported")
                            seq = grp.indices[st.index_offset: st.index_offset + st.num_indices].astype(np.int64)
                            tris = np.concatenate([tris, orig[seq].reshape(-1, 3)])
                out.append(((b, m, k), start, mesh.numvertices, tris))
    return out


def rewrite_model_bytes(mdl: Path, new_tris: dict, drop_tangents: bool = False):
    """new_tris[(b,m,k)] = (T,3) mesh-local ORIGINAL vertex ids to keep (missing key = unchanged).
    Returns (mdl bytes, vvd bytes, dx90.vtx bytes, stats). Dec-2026 Steam GMod datacache.dll rejects
    VVD files with tangentDataStart == 0 when numLODVertexes[0] > 0, so valid Vector4D tangents are
    always preserved (or synthesized when absent) whenever vertices are emitted; drop_tangents is
    retained only for backward API compatibility."""
    raw_mdl = bytearray(mdl.read_bytes())
    mdl_ver = struct.unpack_from("<i", raw_mdl, 4)[0]
    vvd_raw = mdl.with_suffix(".vvd").read_bytes()
    vtx_path = Path(str(mdl.with_suffix("")) + ".dx90.vtx")
    vtx = parse_vtx(vtx_path.read_bytes(), mdl_version=mdl_ver)
    parts, nflex = walk_mdl(bytes(raw_mdl))
    nlods = struct.unpack_from("<i", vvd_raw, 12)[0]
    lodv = list(struct.unpack_from("<8i", vvd_raw, 16))
    nfix, fixstart, vstart, tstart = struct.unpack_from("<4i", vvd_raw, 48)
    if nfix or nlods != 1:
        raise ValueError("VVD with fixups/LODs not supported")
    nverts = lodv[0]
    V = np.frombuffer(vvd_raw, np.uint8, nverts * VVD_V, vstart).reshape(nverts, VVD_V)
    Tg = np.frombuffer(vvd_raw, np.uint8, nverts * 16, tstart).reshape(nverts, 16) if (tstart and tstart + nverts * 16 <= len(vvd_raw)) else None

    new_V, new_T = [], []
    cursor = 0
    total_before = total_after = 0
    for b, models in enumerate(parts):
        for m, model in enumerate(models):
            if any(me.numflexes for me in model.meshes) or getattr(model, "eyeballs", 0):
                if any(new_tris.get((b, m, k)) is not None for k in range(len(model.meshes))):
                    raise ValueError("flexes/eyeballs not supported")
            model_start_new = cursor
            lods = vtx.bodyparts[b][m]
            for k, mesh in enumerate(model.meshes):
                start = model.vertexindex // VVD_V + mesh.vertexoffset
                n = mesh.numvertices
                total_before += n
                vtx_mesh = lods[0].meshes[k] if lods and k < len(lods[0].meshes) else None
                want = new_tris.get((b, m, k))
                if want is None or vtx_mesh is None or not vtx_mesh.groups:
                    keep = np.arange(n)
                    remap = np.arange(n)
                else:
                    keep = np.unique(want)
                    remap = np.full(n, -1, np.int64)
                    remap[keep] = np.arange(len(keep))
                    grp = vtx_mesh.groups[0]
                    if len(vtx_mesh.groups) != 1 or len(grp.strips) != 1:
                        raise ValueError("only one strip group with one strip per mesh is supported")
                    orig = grp.verts[:, 4].astype(np.int64) | (grp.verts[:, 5].astype(np.int64) << 8)
                    first = {}
                    for i, o in enumerate(orig):
                        first.setdefault(int(o), i)
                    rec = np.stack([grp.verts[first[int(o)]] for o in keep]) if len(keep) else np.zeros((0, 9), np.uint8)
                    newid = np.arange(len(keep))
                    rec[:, 4] = (newid & 0xFF).astype(np.uint8)
                    rec[:, 5] = ((newid >> 8) & 0xFF).astype(np.uint8)
                    grp.verts = rec
                    grp.indices = remap[want].reshape(-1).astype(np.uint16)
                    st = grp.strips[0]
                    st.num_indices, st.index_offset = len(grp.indices), 0
                    st.num_verts, st.vert_offset = len(keep), 0
                new_V.append(V[start + keep])
                if Tg is not None:
                    new_T.append(Tg[start + keep])
                # patch mesh: numvertices, vertexoffset, numLODVertexes
                struct.pack_into("<ii", raw_mdl, mesh.offset + 8, len(keep), cursor - model_start_new)
                lod_counts = list(struct.unpack_from("<8i", raw_mdl, mesh.offset + 52))
                lod_counts = [len(keep) if c == n else c for c in lod_counts]
                struct.pack_into("<8i", raw_mdl, mesh.offset + 52, *lod_counts)
                cursor += len(keep)
                total_after += len(keep)
            struct.pack_into("<i", raw_mdl, model.offset + 80, cursor - model_start_new)
            struct.pack_into("<ii", raw_mdl, model.offset + 84, model_start_new * VVD_V, model_start_new * 16)
    Vn = np.concatenate(new_V) if new_V else np.zeros((0, VVD_V), np.uint8)
    hdr = bytearray(vvd_raw[:vstart])
    new_lodv = [cursor if c == nverts else c for c in lodv]
    struct.pack_into("<8i", hdr, 16, *new_lodv)
    if cursor > 0:
        tstart_new = vstart + Vn.size
        if Tg is not None and new_T:
            t_bytes = np.concatenate(new_T).tobytes()
        else:
            # Dec-2026 GMod datacache.dll rejects tangentDataStart == 0 when numLODVertexes[0] > 0.
            t_arr = np.zeros((cursor, 4), np.float32)
            t_arr[:, 0] = 1.0
            t_arr[:, 3] = 1.0
            t_bytes = t_arr.tobytes()
    else:
        tstart_new = 0
        t_bytes = b""
    struct.pack_into("<4i", hdr, 48, 0, fixstart, vstart, tstart_new)
    vvd_new = bytes(hdr) + Vn.tobytes() + t_bytes
    return bytes(raw_mdl), vvd_new, write_vtx(vtx), {"vertices_before": total_before, "vertices_after": total_after}


def rewrite_model(mdl: Path, out_dir: Path, new_tris: dict, drop_tangents: bool = False) -> dict:
    """Write <out_dir>/<name>.mdl/.vvd/.dx90.vtx (atomically per file) and return the stats."""
    mdl_b, vvd_b, vtx_b, stats = rewrite_model_bytes(mdl, new_tris, drop_tangents)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = mdl.stem
    for name, data in ((stem + ".mdl", mdl_b), (stem + ".vvd", vvd_b), (stem + ".dx90.vtx", vtx_b)):
        tmp = out_dir / (name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(out_dir / name)
    return stats
