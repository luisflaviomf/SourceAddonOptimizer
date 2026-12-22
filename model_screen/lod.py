"""Native Source Engine multi-tier LOD, Shadow LOD, and GPU vertex-cache optimizer for
skinned, flexed, eyeball, and character models (Playermodels, NPCs, Ragdolls, c_hands).

Design invariants (NON-NEGOTIABLE):
- LOD0 VVD vertex records, tangents, vertex order, MDL vertex offsets, facial flex deltas
  (`mstudiovertanim_t`), eyeballs, bone hierarchy, attachments, and `.phy` physics are NEVER
  altered or reordered. Close-up rendering (within ~260u at 1080p) is 100% original LOD0.
- Distance LODs (LOD1/LOD2/LOD3) and Shadow LOD (`switchPoint = -1.0`,
  `STUDIOHDR_FLAGS_HASSHADOWLOD = 0x40`) reference ONLY original LOD0 VVD vertices via exact
  copied `Vertex_t` records (`origMeshVertID`, `boneWeightIndex`, `numBones`, `boneID`) and
  exact copied per-strip `bone_changes` tables, keeping multi-bone hardware skinning 100% valid
  without requiring VVD fixup reordering.
- Multi-bone weight continuity is preserved by passing `(nx, ny, nz, u, v, w0, w1, w2)` to
  `meshopt_simplifyWithAttributes` and locking vertices on strip/mesh/bone-set boundaries so
  no cracks can open across 53-bone hardware skinning splits.
- Supports both MDL v44-v48 (25/27-byte) and MDL v49 (33/35-byte) VTX strip headers.
"""
from __future__ import annotations

import ctypes
import struct
from pathlib import Path

import numpy as np

from . import meshopt
from .binary import (
    Lod,
    Mesh,
    Strip,
    StripGroup,
    VVD_V,
    Vtx,
    parse_vtx,
    walk_mdl,
    write_vtx,
)
from .simplify import weld_ids

STUDIOHDR_FLAGS_HASSHADOWLOD = 0x00000040
VTX_MESH_IS_EYES = 0x02
VTX_SG_FLEX_MASK = 0x05  # STRIPGROUP_IS_FLEXED (0x01) | STRIPGROUP_IS_DELTA_FLEXED (0x04)

# (switch_point, ratio, max_tris_per_model, max_abs_error_units, attr_scale_nrm_uv_w)
# At 1080p FOV 75 (focal ~935px), switch_point = 100 / (px/unit) => dist ~ 9.35 * switch_point:
#   LOD0 (0.0):   0 .. ~260u (100% untouched close-up face/body/flexes/eyes)
#   LOD1 (28.0):  ~260u .. ~470u (~50% tris, <= 8k)
#   LOD2 (50.0):  ~470u .. ~800u (~25% tris, <= 4k)
#   LOD3 (85.0):  > ~800u        (~12% tris, <= 1.8k)
#   Shadow (-1.0): all distances RTT/flashlight shadow pass (~18% tris, <= 2.2k)
DEFAULT_LOD_TIERS = (
    (28.0, 0.50, 8000, 0.45),
    (50.0, 0.25, 4000, 1.10),
    (85.0, 0.12, 1800, 2.40),
)
DEFAULT_SHADOW_TIER = (-1.0, 0.18, 2200, 2.00)
MIN_LOD_TRIS = 4000


def _vcache_order(tris: np.ndarray, nverts: int) -> np.ndarray:
    """Reorder triangle list (T,3) for GPU post-transform vertex cache & longer TRI_STRIPs.
    Same exact triangles and winding; falls back to unchanged input if DLL/.so unavailable."""
    if len(tris) <= 2 or nverts <= 0:
        return tris
    try:
        from model_stream.encoder import strip_order
        return strip_order(tris, nverts)
    except Exception:
        return tris


def _simplify_strip_target(
    tris: np.ndarray,
    pos: np.ndarray,
    attrs: np.ndarray,
    weights: np.ndarray,
    lock: np.ndarray,
    target_tris: int,
    max_error: float,
    options: int,
) -> np.ndarray:
    """Call meshopt_simplifyWithAttributes with an explicit target triangle count."""
    lib = meshopt._load()
    idx = np.ascontiguousarray(tris, np.uint32).ravel()
    P = np.ascontiguousarray(pos, np.float32)
    A = np.ascontiguousarray(attrs, np.float32)
    W = np.ascontiguousarray(weights, np.float32)
    L = np.ascontiguousarray(lock, np.uint8)
    dest = np.zeros_like(idx)
    out_err = ctypes.c_float(0.0)

    def ptr(a, t):
        return a.ctypes.data_as(ctypes.POINTER(t))

    n = lib.meshopt_simplifyWithAttributes(
        ptr(dest, ctypes.c_uint),
        ptr(idx, ctypes.c_uint),
        len(idx),
        ptr(P, ctypes.c_float),
        len(P),
        12,
        ptr(A, ctypes.c_float),
        A.shape[1] * 4,
        ptr(W, ctypes.c_float),
        len(W),
        ptr(L, ctypes.c_ubyte),
        max(3, int(target_tris) * 3),
        float(max_error),
        int(options),
        ctypes.byref(out_err),
    )
    return dest[:n].reshape(-1, 3).astype(np.int64)


def _extend_mat_replacement(tail: bytes, old_nlods: int, new_nlods: int) -> bytes:
    """Extend VTX MaterialReplacementListHeader_t array from old_nlods to new_nlods entries,
    shifting relative offsets of any existing replacement lists cleanly."""
    if new_nlods <= old_nlods:
        return tail
    extra = (new_nlods - old_nlods) * 8
    if not tail or len(tail) < old_nlods * 8:
        return b"\0" * (new_nlods * 8)
    hdr = bytearray(tail[: old_nlods * 8])
    rest = tail[old_nlods * 8 :]
    for i in range(old_nlods):
        cnt, off = struct.unpack_from("<ii", hdr, i * 8)
        if cnt > 0 and off > 0:
            struct.pack_into("<ii", hdr, i * 8, cnt, off + extra)
    return bytes(hdr) + (b"\0" * extra) + rest


def _vvd_skin_arrays(vvd_raw: bytes):
    """Extract (pos, nrm, uv, weights, bkey, nverts) from a single-LOD fixup-free VVD."""
    nverts = struct.unpack_from("<i", vvd_raw, 16)[0]
    vstart = struct.unpack_from("<i", vvd_raw, 56)[0]
    V = np.frombuffer(vvd_raw, np.uint8, nverts * VVD_V, vstart).reshape(nverts, VVD_V)
    f = V[:, 16:48].copy().view(np.float32).reshape(nverts, 8)
    w = V[:, 0:12].copy().view(np.float32).reshape(nverts, 3)
    b3 = V[:, 12:15].astype(np.int64)
    nb = V[:, 15].astype(np.int64)
    # Canonical bone-set key per vertex (which bones affect it, order-normalized)
    w_eff = np.where(np.arange(3)[None, :] < nb[:, None], w, 0.0).astype(np.float32)
    bkey = np.zeros(nverts, np.int64)
    for k in range(3):
        use = (k < nb) & (w_eff[:, k] > 0.0)
        bkey = bkey * 257 + np.where(use, b3[:, k] + 1, 0)
    pos = np.nan_to_num(f[:, 0:3], nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32)
    nrm = np.nan_to_num(f[:, 3:6], nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32)
    uv = np.nan_to_num(f[:, 6:8], nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32)
    w_eff = np.nan_to_num(w_eff, nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32)
    return pos, nrm, uv, w_eff, bkey, nverts


def _vcache_lod0_in_place(vtx: Vtx) -> int:
    """Reorder triangles inside every LOD0 TRI_LIST strip via meshopt vertex-cache optimizer.
    Returns total LOD0 triangle count (exact same vertices and oriented triangles)."""
    total_tris = 0
    for models in vtx.bodyparts:
        for lods in models:
            if not lods:
                continue
            for mesh in lods[0].meshes:
                for grp in mesh.groups:
                    if not len(grp.indices) or not grp.strips:
                        continue
                    all_list = all((st.flags & 1) and not (st.flags & 2) for st in grp.strips)
                    if not all_list:
                        for st in grp.strips:
                            total_tris += (st.num_indices // 3) if (st.flags & 1) else max(0, st.num_indices - 2)
                        continue
                    new_idx = grp.indices.copy()
                    for st in grp.strips:
                        if st.num_indices < 3:
                            continue
                        seq = grp.indices[st.index_offset : st.index_offset + st.num_indices].astype(np.int64)
                        nt = len(seq) // 3
                        total_tris += nt
                        if nt > 2 and st.num_verts > 0:
                            local_t = (seq[: nt * 3] - st.vert_offset).reshape(-1, 3)
                            if local_t.min() >= 0 and local_t.max() < st.num_verts:
                                opt = _vcache_order(local_t, st.num_verts)
                                new_idx[st.index_offset : st.index_offset + nt * 3] = (
                                    opt.ravel() + st.vert_offset
                                ).astype(np.uint16)
                    grp.indices = new_idx
    return total_tris


def vcache_optimize_model_bytes(mdl: Path) -> tuple[bytes, bytes, bytes, dict] | None:
    """Pure lossless GPU vertex-cache optimization on LOD0 (zero vertex/flex/bone changes).
    Ideal for first-person weighted c_hands and smaller flexed/skinned models."""
    raw_mdl = mdl.read_bytes()
    vvd_raw = mdl.with_suffix(".vvd").read_bytes()
    vtx_raw = Path(str(mdl.with_suffix("")) + ".dx90.vtx").read_bytes()
    mdl_ver = struct.unpack_from("<i", raw_mdl, 4)[0]
    vtx = parse_vtx(vtx_raw, mdl_version=mdl_ver)
    nverts = struct.unpack_from("<i", vvd_raw, 16)[0]
    tris = _vcache_lod0_in_place(vtx)
    if tris <= 0:
        return None
    return raw_mdl, vvd_raw, write_vtx(vtx), {
        "vertices_before": nverts,
        "vertices_after": nverts,
        "lods_built": 0,
        "vcache_tris": tris,
    }


def _clone_mesh_no_flex(mesh: Mesh) -> Mesh:
    """Copy a VTX Mesh for a distant/shadow LOD, stripping flex flags while keeping HWSKINNED."""
    groups = []
    for grp in mesh.groups:
        strips = [
            Strip(
                st.num_bones,
                st.flags,
                st.bone_changes,
                st.num_indices,
                st.index_offset,
                st.num_verts,
                st.vert_offset,
                0,
                0,
            )
            for st in grp.strips
        ]
        groups.append(StripGroup(grp.flags & ~VTX_SG_FLEX_MASK, grp.verts.copy(), grp.indices.copy(), strips, b""))
    return Mesh(mesh.flags, groups)


def build_skinned_lods(
    mdl: Path,
    tiers: tuple[tuple[float, float, int, float], ...] = DEFAULT_LOD_TIERS,
    shadow_tier: tuple[float, float, int, float] | None = DEFAULT_SHADOW_TIER,
    min_tris: int = MIN_LOD_TRIS,
) -> tuple[bytes, bytes, bytes, dict] | None:
    """Build native Source Engine LOD1..LOD3 + Shadow LOD on a single-LOD high-poly model while
    keeping LOD0 (vertices, flexes, eyeballs, skinning) 100% untouched.

    Returns (mdl_bytes, vvd_bytes, vtx_bytes, stats) or None if the model is ineligible or no LOD
    achieved meaningful reduction.
    """
    raw_mdl = bytearray(mdl.read_bytes())
    vvd_raw = bytearray(mdl.with_suffix(".vvd").read_bytes())
    vtx_raw = Path(str(mdl.with_suffix("")) + ".dx90.vtx").read_bytes()

    mdl_ver = struct.unpack_from("<i", raw_mdl, 4)[0]
    if len(raw_mdl) <= 378 or raw_mdl[377] != 0:
        return None
    vvd_nlods = struct.unpack_from("<i", vvd_raw, 12)[0]
    vvd_nfix = struct.unpack_from("<i", vvd_raw, 48)[0]
    vtx_nlods = struct.unpack_from("<i", vtx_raw, 20)[0]
    if vvd_nlods != 1 or vvd_nfix != 0 or vtx_nlods != 1:
        return None

    parts, _nflexdesc = walk_mdl(bytes(raw_mdl))
    vtx = parse_vtx(vtx_raw, mdl_version=mdl_ver)
    if len(vtx.bodyparts) != len(parts):
        return None

    # Require TRI_LIST input on LOD0 (standard before Step 3 stripify)
    for bp in vtx.bodyparts:
        for lods in bp:
            if not lods:
                continue
            for mesh in lods[0].meshes:
                for grp in mesh.groups:
                    for st in grp.strips:
                        if not (st.flags & 1) or (st.flags & 2):
                            return None

    # Optimize LOD0 vertex cache order (100% lossless for vertices, flexes, skinning)
    lod0_tris = _vcache_lod0_in_place(vtx)
    if lod0_tris < min_tris:
        return None

    pos, nrm, uv, w_eff, bkey, nverts = _vvd_skin_arrays(bytes(vvd_raw))
    if nverts <= 0:
        return None
    wid = weld_ids(pos)
    nw = int(wid.max()) + 1

    # Detect seams across distinct strips/strip-groups/meshes so LODs never crack across 53-bone splits
    owner_wid = np.full(nw, -1, np.int64)
    seam_wid = np.zeros(nw, bool)
    part_tag = 0
    for b, models in enumerate(parts):
        for m, mdl_m in enumerate(models):
            lods = vtx.bodyparts[b][m]
            if not lods:
                continue
            vtx_lod0 = lods[0]
            for k, mdl_mesh in enumerate(mdl_m.meshes):
                if k >= len(vtx_lod0.meshes):
                    continue
                m_start = mdl_m.vertexindex // VVD_V + mdl_mesh.vertexoffset
                vmesh = vtx_lod0.meshes[k]
                for grp in vmesh.groups:
                    for st in grp.strips:
                        part_tag += 1
                        if st.num_verts <= 0:
                            continue
                        sv = grp.verts[st.vert_offset : st.vert_offset + st.num_verts]
                        orig = sv[:, 4].astype(np.int64) | (sv[:, 5].astype(np.int64) << 8)
                        gv = m_start + orig
                        valid = (gv >= 0) & (gv < nverts)
                        gv = gv[valid]
                        if not len(gv):
                            continue
                        ws = wid[gv]
                        # Any welded point shared by two different strips/meshes -> lock!
                        prev = owner_wid[ws]
                        conflict = (prev >= 0) & (prev != part_tag)
                        if conflict.any():
                            seam_wid[ws[conflict]] = True
                        owner_wid[ws] = part_tag

    def _tier_attr_weights(sw: float) -> np.ndarray:
        if sw < 0.0:  # Shadow LOD: silhouette + bone weights only (UVs/normals unused in shadow pass)
            return np.array([0.05, 0.05, 0.05, 0.0, 0.0, 0.5, 0.5, 0.5], np.float32)
        if sw <= 32.0:  # LOD1: high fidelity normal/UV/skinning preservation
            return np.array([0.45, 0.45, 0.45, 0.40, 0.40, 1.4, 1.4, 1.4], np.float32)
        if sw <= 60.0:  # LOD2: balanced mid-far fidelity
            return np.array([0.25, 0.25, 0.25, 0.20, 0.20, 0.9, 0.9, 0.9], np.float32)
        return np.array([0.12, 0.12, 0.12, 0.10, 0.10, 0.5, 0.5, 0.5], np.float32)

    def _build_lod_for_model(
        mdl_m, vtx_lod0: Lod, switch_point: float, tri_scale: float, max_err: float
    ) -> tuple[Lod, int]:
        attr_weights = _tier_attr_weights(switch_point)
        is_far_or_shadow = switch_point < 0.0 or switch_point >= 45.0
        out_meshes: list[Mesh] = []
        built_tris = 0
        for k, vmesh in enumerate(vtx_lod0.meshes):
            if k >= len(mdl_m.meshes):
                out_meshes.append(_clone_mesh_no_flex(vmesh))
                continue
            mdl_mesh = mdl_m.meshes[k]
            m_start = mdl_m.vertexindex // VVD_V + mdl_mesh.vertexoffset
            mesh_tris = sum(st.num_indices // 3 for g in vmesh.groups for st in g.strips)
            # Keep eyeball meshes & tiny detail meshes intact (zero eyeball shader glitches)
            if (vmesh.flags & VTX_MESH_IS_EYES) or mesh_tris <= 64:
                out_meshes.append(_clone_mesh_no_flex(vmesh))
                built_tris += mesh_tris
                continue

            new_groups: list[StripGroup] = []
            for grp in vmesh.groups:
                if not grp.strips or not len(grp.indices):
                    continue
                g_verts: list[np.ndarray] = []
                g_indices: list[np.ndarray] = []
                g_strips: list[Strip] = []
                v_cursor = 0
                i_cursor = 0

                for st in grp.strips:
                    nt_orig = st.num_indices // 3
                    if nt_orig <= 0 or st.num_verts <= 0:
                        continue
                    sv = grp.verts[st.vert_offset : st.vert_offset + st.num_verts]
                    seq = grp.indices[st.index_offset : st.index_offset + nt_orig * 3].astype(np.int64)
                    local_tris = (seq - st.vert_offset).reshape(-1, 3)

                    orig = sv[:, 4].astype(np.int64) | (sv[:, 5].astype(np.int64) << 8)
                    gv = m_start + orig
                    if nt_orig <= 24 or gv.min() < 0 or gv.max() >= nverts:
                        res = local_tris
                    else:
                        target_t = max(8, int(round(nt_orig * tri_scale)))
                        P_s = pos[gv]
                        A_s = np.concatenate([nrm[gv], uv[gv], w_eff[gv]], axis=1)
                        # Lock only strip/mesh boundary seams so multi-strip 53-bone partitions stay watertight
                        lk = seam_wid[wid[gv]].astype(np.uint8) * meshopt.V_LOCK
                        opts1 = meshopt.ERROR_ABSOLUTE | (0 if is_far_or_shadow else meshopt.LOCK_BORDER)
                        res = _simplify_strip_target(
                            local_tris,
                            P_s,
                            A_s,
                            attr_weights,
                            lk,
                            target_t,
                            max_err,
                            opts1,
                        )
                        if len(res) > max(target_t * 1.35, target_t + 32):
                            res2 = _simplify_strip_target(
                                local_tris,
                                P_s,
                                A_s,
                                attr_weights,
                                lk,
                                target_t,
                                max_err * 2.0,
                                meshopt.ERROR_ABSOLUTE | meshopt.PERMISSIVE,
                            )
                            if len(res2) >= 4 and len(res2) < len(res):
                                res = res2
                        if len(res) == 0:
                            res = local_tris

                    used = np.unique(res)
                    remap = np.searchsorted(used, res)
                    opt = _vcache_order(remap, len(used))
                    kept_v = sv[used].copy()
                    shifted_idx = (opt.ravel() + v_cursor).astype(np.uint16)

                    g_verts.append(kept_v)
                    g_indices.append(shifted_idx)
                    g_strips.append(
                        Strip(
                            st.num_bones,
                            1,  # TRI_LIST (Step 3 vtx_tristrip_optimizer converts all LODs to TRI_STRIP)
                            st.bone_changes,
                            len(shifted_idx),
                            i_cursor,
                            len(kept_v),
                            v_cursor,
                            0,
                            0,
                        )
                    )
                    v_cursor += len(kept_v)
                    i_cursor += len(shifted_idx)
                    built_tris += len(opt)

                if g_strips and v_cursor <= 0xFFFF:
                    new_groups.append(
                        StripGroup(
                            grp.flags & ~VTX_SG_FLEX_MASK,
                            np.concatenate(g_verts, axis=0),
                            np.concatenate(g_indices, axis=0),
                            g_strips,
                            b"",
                        )
                    )
                else:
                    # Fallback if strip group would overflow uint16 vertices
                    new_groups.append(
                        StripGroup(
                            grp.flags & ~VTX_SG_FLEX_MASK,
                            grp.verts.copy(),
                            grp.indices.copy(),
                            [
                                Strip(
                                    st.num_bones, st.flags, st.bone_changes,
                                    st.num_indices, st.index_offset, st.num_verts, st.vert_offset, 0, 0,
                                )
                                for st in grp.strips
                            ],
                            b"",
                        )
                    )
                    built_tris += sum(st.num_indices // 3 for st in grp.strips)

            out_meshes.append(Mesh(vmesh.flags, new_groups))
        return Lod(float(switch_point), out_meshes), built_tris

    # Build candidate distance LODs (keep only tiers that achieve meaningful progressive reduction)
    accepted_tiers: list[tuple[float, list[list[Lod]], int]] = []
    prev_tris = lod0_tris
    for sw, ratio, max_t, max_err in tiers:
        tri_scale = min(ratio, float(max_t) / float(max(lod0_tris, 1)))
        if tri_scale >= 0.90:
            continue
        per_bp: list[list[Lod]] = []
        tot_t = 0
        for b, models in enumerate(parts):
            bp_lods: list[Lod] = []
            for m, mdl_m in enumerate(models):
                lods = vtx.bodyparts[b][m]
                if not lods:
                    bp_lods.append(Lod(float(sw), []))
                    continue
                ld, nt = _build_lod_for_model(mdl_m, lods[0], sw, tri_scale, max_err)
                bp_lods.append(ld)
                tot_t += nt
            per_bp.append(bp_lods)
        if tot_t > 0 and tot_t < int(prev_tris * 0.85):
            accepted_tiers.append((sw, per_bp, tot_t))
            prev_tris = tot_t

    has_shadow = False
    if shadow_tier is not None:
        sw_s, ratio_s, max_ts, err_s = shadow_tier
        tri_scale_s = min(ratio_s, float(max_ts) / float(max(lod0_tris, 1)))
        per_bp_s: list[list[Lod]] = []
        tot_ts = 0
        for b, models in enumerate(parts):
            bp_lods_s: list[Lod] = []
            for m, mdl_m in enumerate(models):
                lods = vtx.bodyparts[b][m]
                if not lods:
                    bp_lods_s.append(Lod(float(sw_s), []))
                    continue
                ld, nt = _build_lod_for_model(mdl_m, lods[0], sw_s, tri_scale_s, err_s)
                bp_lods_s.append(ld)
                tot_ts += nt
            per_bp_s.append(bp_lods_s)
        if tot_ts > 0 and tot_ts < int(lod0_tris * 0.55):
            accepted_tiers.append((sw_s, per_bp_s, tot_ts))
            has_shadow = True

    if not accepted_tiers:
        return None

    new_nlods = 1 + len(accepted_tiers)
    if new_nlods > 8:
        accepted_tiers = accepted_tiers[:7]
        new_nlods = 8

    # Append new LODs to every (bodypart, model) in VTX
    for b, models in enumerate(vtx.bodyparts):
        for m, lods in enumerate(models):
            if not lods:
                continue
            for _sw, per_bp, _nt in accepted_tiers:
                lods.append(per_bp[b][m])

    # Update VTX header (numLODs) and extend materialReplacementList to new_nlods entries
    vtx_hdr = bytearray(vtx.header)
    struct.pack_into("<i", vtx_hdr, 20, new_nlods)
    vtx.header = bytes(vtx_hdr)
    vtx.mat_replacement = _extend_mat_replacement(vtx.mat_replacement, 1, new_nlods)
    new_vtx = write_vtx(vtx)

    # Update VVD header (numLODs, numLODVertexes[0..7] = nverts, keeping vertices & tangents byte-exact!)
    struct.pack_into("<i", vvd_raw, 12, new_nlods)
    struct.pack_into("<8i", vvd_raw, 16, *([nverts] * 8))

    # Update MDL header (HASSHADOWLOD flag if shadow LOD added, mesh.numLODVertexes[0..7] = mesh.numvertices)
    if has_shadow:
        mflags = struct.unpack_from("<i", raw_mdl, 152)[0]
        struct.pack_into("<i", raw_mdl, 152, mflags | STUDIOHDR_FLAGS_HASSHADOWLOD)
    for models in parts:
        for mdl_m in models:
            for mdl_mesh in mdl_m.meshes:
                struct.pack_into("<8i", raw_mdl, mdl_mesh.offset + 52, *([mdl_mesh.numvertices] * 8))

    lod_summary = [lod0_tris] + [nt for _sw, _pb, nt in accepted_tiers]
    return bytes(raw_mdl), bytes(vvd_raw), new_vtx, {
        "vertices_before": nverts,
        "vertices_after": nverts,
        "lods_built": len(accepted_tiers),
        "has_shadow_lod": has_shadow,
        "lod_tris": lod_summary,
    }
