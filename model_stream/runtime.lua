-- GMod Addon Optimizer: compressed model geometry ("GMOS" streams) drawn with IMeshes.
-- The addon ships a coarse model (physics, shadows, far distance, fallback) and the full geometry
-- compressed in data_static/. This file decodes a stream the first time its model is drawn
-- (a few milliseconds per frame) and from then on draws the full geometry in place of the model.
-- Console: gmo_stream 0 draws the shipped models only (compare / disable), gmo_stream_far sets the
-- distance beyond which the coarse model is drawn. Streams unused for 5 minutes are freed.
if SERVER then return end

local VERSION = 10         -- GMOS stream format (encoder.VERSION); this runtime reads 6, 7, 8, 9 and 10
local REVISION = 12        -- runtime behaviour: 2 = view models, material overrides, candidate materials;
                           -- 3 = strips longer than one game mesh are cut (they froze the game);
                           -- 4 = bullet marks on the stream (the server part is server.lua);
                           -- 5 = format 7 (positions and UVs predicted along the strips);
                           -- 6 = faster build, the same meshes (12 largest bench models in the game: 3.04 -> 1.93 s);
                           -- 7 = format 8 (big streams in LZMA parts, one part decompressed per frame);
                           -- 8 = format 9 (dual-graph + oct-fan + conformal UV + mirror/rot/pool + wheel bone-override);
                           -- 9 = format 10 (draw-call batching + lazy m>0 alt + adaptive LOD1 + shared wheel probe + fast LuaJIT);
                           -- 10 = zero-spike 1-slot aim scheduler + water-RT skip + GMC1 warm cache + stationary bone/probe cache;
                           -- 11 = exact $color/$colorfix/$phongtint material-proxy parity across shared vehicle materials;
                           -- 12 = multi-model boot burst + GMC1 cache fast-lane/ShutDown flush + small-part LZMA + IsBootBusy
if GMOS and ((GMOS.VERSION or 0) > VERSION
             or ((GMOS.VERSION or 0) == VERSION and (GMOS.REVISION or 1) >= REVISION)) then
    -- an equal or newer runtime is already loaded: only merge this addon's manifest
    if GMOS_PENDING_MANIFEST_PATH then
        local raw_m = file.Read(GMOS_PENDING_MANIFEST_PATH, "GAME")
        local tbl_m = raw_m and util.JSONToTable and util.JSONToTable(raw_m)
        if tbl_m then GMOS.AddManifest(tbl_m) end
        GMOS_PENDING_MANIFEST_PATH = nil
    end
    if GMOS_PENDING_MANIFEST then GMOS.AddManifest(GMOS_PENDING_MANIFEST) end
    GMOS_PENDING_MANIFEST = nil
    return
end

local old = GMOS
GMOS = { VERSION = VERSION, REVISION = REVISION, manifest = old and old.manifest or {} }
local G = GMOS

local cv_enable = CreateClientConVar("gmo_stream", "1", true, false, "Draw optimized model geometry streams")
local cv_far = CreateClientConVar("gmo_stream_far", "2400", true, false, "Beyond this distance the coarse model is drawn")
local cv_lod1 = CreateClientConVar("gmo_stream_lod1", "550", true, false, "Beyond this distance compact LOD1 is drawn (0 = always LOD0)")
local cv_budget = CreateClientConVar("gmo_stream_budget_ms", "12", true, false, "Decode time per frame (initial boot)")
local cv_boot_ms = CreateClientConVar("gmo_stream_boot_ms", "14", true, false, "Boot-burst decode budget per frame (ms, 0 = use gmo_stream_budget_ms)")
local cv_upgrade_ms = CreateClientConVar("gmo_stream_upgrade_ms", "2", true, false, "LOD1->LOD0 upgrade time per frame (ms)")
local cv_cache_mb = CreateClientConVar("gmo_stream_cache_mb", "128", true, false, "MB of pre-decoded geometry cached in data/gmos/ (0 disables)")
local cv_decals = CreateClientConVar("gmo_stream_decals", "1", true, false,
    "Bullet marks on optimized models (the game's own marks do not show on them)")

local byte, char, sub, find, floor, ldexp, frexp = string.byte, string.char, string.sub, string.find, math.floor, math.ldexp, math.frexp
local band, rshift = bit.band, bit.rshift
local MAX_STRIP = 65534    -- vertices of one strip IMesh: the game takes 65535, an even cut keeps the winding
local EMIT_MAX_STRIP = 16384 -- V9/V10 chunk cap (even): 4x smaller max single-frame GPU upload burst
local ALWAYS_BP = 65535    -- canonical bodypart id for single-choice bodyparts (always visible)

function G.AddManifest(t)
    for mdl, path in pairs(t) do G.manifest[string.lower(mdl)] = path end
    if G.reset_lookup then G.reset_lookup() end
end

-- ------------------------------------------------------------------ decoding
local function f32(b1, b2, b3, b4)
    local sign = b4 >= 128 and -1 or 1
    local e = (b4 % 128) * 2 + floor(b3 / 128)
    local m = (b3 % 128) * 65536 + b2 * 256 + b1
    if e == 0 then return sign * ldexp(m, -149) end
    if e == 255 then return 0 end
    return sign * ldexp(m + 8388608, e - 150)
end

local abs_, sqrt_, floor_ = math.abs, math.sqrt, math.floor

-- The engine sends model normals/tangents to the GPU packed with PackNormal_UBYTE4 (2 bytes) and the
-- vertex shader unpacks them like this; the streams store those bytes so the IMeshes get the same vectors.
local function unpack_ubyte4(cx, cy)
    local zs = (cx - 128 < 0) and 1 or 0
    local ts = (cy - 128 < 0) and 1 or 0
    local ax, ay = abs_(cx - 128) - zs, abs_(cy - 128) - ts
    local xs = (ax - 64 < 0) and 1 or 0
    local ys = (ay - 64 < 0) and 1 or 0
    local x, y = (abs_(ax - 64) - xs) / 63, (abs_(ay - 64) - ys) / 63
    local z = 1 - x - y
    local l = sqrt_(x * x + y * y + z * z)
    x, y, z = x / l, y / l, z / l
    if xs == 1 then x = -x end
    if ys == 1 then y = -y end
    if zs == 1 then z = -z end
    return x, y, z, (ts == 1) and -1 or 1
end

local function pack_ubyte4(nx, ny, nz, tsign)
    local xs = nx < 0 and -1 or 1
    local ys = ny < 0 and -1 or 1
    local zs = nz < 0 and -1 or 1
    local ax, ay, az = xs * nx, ys * ny, zs * nz
    local s = ax + ay + az
    if s <= 0 then return 128 + 64, 128 + 64 end
    local xb, yb = ax / s * 63, ay / s * 63
    xb = xb * xs - 0.5 * (1 - xs) + 64
    yb = yb * ys - 0.5 * (1 - ys) + 64
    xb = xb * zs - 0.5 * (1 - zs) + 128
    yb = yb * tsign - 0.5 * (1 - tsign) + 128
    return floor_(xb), floor_(yb)
end

local function decode(blob, yield)
    local pos = 1
    local function u8() local a = byte(blob, pos); pos = pos + 1; return a end
    local function u16() local a, b = byte(blob, pos, pos + 1); pos = pos + 2; return a + b * 256 end
    local function u32() local a, b, c, d = byte(blob, pos, pos + 3); pos = pos + 4; return a + b * 256 + c * 65536 + d * 16777216 end
    local function zstr() local e = find(blob, "\0", pos, true); local s = sub(blob, pos, e - 1); pos = e + 1; return s end
    -- one field: nb byte planes (low first), zigzag when signed. A loop per plane count, in blocks with a
    -- pause point between them (the values are the same as reading byte by byte with every test inside)
    local function stream(count, signed)
        local nb = u8()
        local vals = {}
        local b1 = pos - 1
        local b2, b3, b4 = b1 + count, b1 + 2 * count, b1 + 3 * count
        local i0 = 1
        while i0 <= count do
            local i1 = i0 + 32767
            if i1 > count then i1 = count end
            if nb == 1 then
                for i = i0, i1 do vals[i] = byte(blob, b1 + i) end
            elseif nb == 2 then
                for i = i0, i1 do vals[i] = byte(blob, b1 + i) + byte(blob, b2 + i) * 256 end
            elseif nb == 3 then
                for i = i0, i1 do vals[i] = byte(blob, b1 + i) + byte(blob, b2 + i) * 256 + byte(blob, b3 + i) * 65536 end
            else
                for i = i0, i1 do
                    vals[i] = byte(blob, b1 + i) + byte(blob, b2 + i) * 256 + byte(blob, b3 + i) * 65536
                        + byte(blob, b4 + i) * 16777216
                end
            end
            if signed then
                -- zigzag: 2h -> h, 2h + 1 -> -h - 1
                for i = i0, i1 do
                    local v = vals[i]
                    local h = floor(v * 0.5)
                    vals[i] = h - (v - 2 * h) * (2 * h + 1)
                end
            end
            i0 = i1 + 1
            if yield and i0 <= count then yield() end
        end
        pos = b1 + 1 + nb * count
        return vals
    end
    local out = { mats = {}, skins = {}, groups = {} }
    local ix = f32(byte(blob, 1, 4)); local iy = f32(byte(blob, 5, 8)); local iz = f32(byte(blob, 9, 12))
    pos = 13
    out.illum = Vector(ix, iy, iz)
    out.posq = f32(byte(blob, 13, 16)); out.uvq = f32(byte(blob, 17, 20))
    pos = 21
    local ntex = u32()
    for i = 0, ntex - 1 do out.mats[i] = zstr() end
    local nfam, nref = u32(), u32()
    for fam = 0, nfam - 1 do
        local row = {}
        for r = 0, nref - 1 do row[r] = u16() end
        out.skins[fam] = row
    end
    local ng = u32()
    local nv, ni = 0, 0
    for g = 1, ng do
        local gr = { b = u16(), m = u16(), slot = u16(), bone = u16(), flags = u8(), nv = u32() }
        local nch = u16()
        gr.chunks_len = {}
        gr.nidx = 0
        for c = 1, nch do
            local l = u32()
            gr.chunks_len[c] = l
            gr.nidx = gr.nidx + l
        end
        local p = {}
        for k = 1, 12 do p[k] = f32(byte(blob, pos, pos + 3)); pos = pos + 4 end
        gr.ptb = Matrix({ { p[1], p[2], p[3], p[4] }, { p[5], p[6], p[7], p[8] }, { p[9], p[10], p[11], p[12] }, { 0, 0, 0, 1 } })
        nv = nv + gr.nv
        ni = ni + gr.nidx
        out.groups[g] = gr
    end
    local np_, nn_, nu_ = u32(), u32(), u32()
    local d = {}
    d.pref = stream(nv); d.px = stream(np_, true); d.py = stream(np_, true); d.pz = stream(np_, true)
    d.nref = stream(nv); d.ncx = stream(nn_); d.ncy = stream(nn_)
    d.uvref = stream(nv); d.u = stream(nu_, true); d.v = stream(nu_, true)
    d.idx = stream(ni)
    return out, d
end

-- streams of format 6 (no prediction), 7 (prediction along the strips), 8 (7 in LZMA parts), 9 (GMOS v9) and 10 (GMOS v10)
local function stream_version(raw)
    if not raw or sub(raw, 1, 4) ~= "GMOS" then return nil end
    local v = byte(raw, 5)
    if v == 6 or v == 7 or v == 8 or v == 9 or v == 10 then return v end
end

-- The decompressed blob of a stream. util.Decompress has no pause point: a whole big stream took 65-76 ms in
-- one frame (12 largest bench models, 2026-11-21). Format 8 cuts it in parts of 1 MiB decompressed (~12 ms
-- each in the game) and at most one part is decompressed per frame, by all the streams together.
local part_frame
local function stream_blob(raw, ver, path)
    if ver ~= 8 then
        local blob = util.Decompress(sub(raw, 6))
        if not blob then error("decompress failed " .. path) end
        return blob
    end
    local parts, pos = {}, 7
    for k = 1, byte(raw, 6) do
        while FrameNumber() == part_frame do coroutine.yield() end
        part_frame = FrameNumber()
        local a, b, c, e = byte(raw, pos, pos + 3)
        local size = a + b * 256 + c * 65536 + e * 16777216
        parts[k] = util.Decompress(sub(raw, pos + 4, pos + 3 + size))
        if not parts[k] then error("decompress failed " .. path) end
        pos = pos + 4 + size
    end
    return table.concat(parts)
end

-- strip places of one group (high-water mark codes) -> vertex number of each place (C). Formats 7, 8 also get,
-- for each vertex whose new position and UV the parallelogram predicts, its first place FP[vertex] = c: the
-- three places before it (same strip chunk) hold three different vertices (encoder.py, "Prediction"); the
-- other vertices are predicted by the previous new value of the field
local function strip_places(idx, ibase, chunks_len, ver)
    local C, FP, hwm, o = {}, {}, 0, 0
    local para = ver >= 7
    for _, len in ipairs(chunks_len) do
        for c = o + 1, o + len do
            local code = idx[ibase + c]
            if code == 0 then
                hwm = hwm + 1
                C[c] = hwm
                if para and c - 3 > o then
                    local a, b, e = C[c - 1], C[c - 2], C[c - 3]
                    if a ~= b and b ~= e and a ~= e then FP[hwm] = c end
                end
            else
                C[c] = hwm + 1 - code
            end
        end
        o = o + len
    end
    return C, FP
end

-- the 65536 two-byte codes of the engine's normals decode to fixed vectors: each one decoded once (the same
-- numbers unpack_ubyte4 gives) and looked up from then on
local LX, LY, LZ, LW = {}, {}, {}, {}
local function unpack_code(cx, cy)
    local key = cx * 256 + cy + 1
    local x = LX[key]
    if x then return x, LY[key], LZ[key], LW[key] end
    local a, b, c, w = unpack_ubyte4(cx, cy)
    LX[key], LY[key], LZ[key], LW[key] = a, b, c, w
    return a, b, c, w
end

-- the vertices of strip places c1..c2 into the mesh being built. The numbers go straight to the engine
-- (mesh.Position(x, y, z)): the same floats as through a Vector, two engine calls fewer per vertex (in the game
-- the mesh calls of the 12 largest bench models took 1.22 s with Vectors, 0.57 s with numbers). The engine's
-- functions are not compiled by the JIT and this loop runs faster interpreted (0.52 s, measured in the game)
local function emit(C, c1, c2, X, Y, Z, NX, NY, NZ, U, V, TX, TY, TZ, TW, hastan)
    local m_pos, m_nrm, m_uv, m_ud, m_adv = mesh.Position, mesh.Normal, mesh.TexCoord, mesh.UserData, mesh.AdvanceVertex
    if hastan then
        for c = c1, c2 do
            local vi = C[c]
            m_pos(X[vi], Y[vi], Z[vi])
            m_nrm(NX[vi], NY[vi], NZ[vi])
            m_uv(0, U[vi], V[vi])
            m_ud(TX[vi], TY[vi], TZ[vi], TW[vi])
            m_adv()
        end
    else
        for c = c1, c2 do
            local vi = C[c]
            local nx = NX[vi]
            m_pos(X[vi], Y[vi], Z[vi])
            m_nrm(nx, NY[vi], NZ[vi])
            m_uv(0, U[vi], V[vi])
            -- Guaranteed unit non-parallel tangent so flat-blue $bumpmap shaders & LOD1 never produce NaN
            if nx > -0.9 and nx < 0.9 then m_ud(1, 0, 0, 1) else m_ud(0, 1, 0, 1) end
            m_adv()
        end
    end
end
if jit and jit.off then jit.off(emit) end

-- ------------------------------------------------------------------ GMOS v9 decoder
local V9 = {}
G.def_cache = G.def_cache or (old and old.def_cache) or {}

local function v9_f32(blob, pos)
    return f32(byte(blob, pos, pos + 3))
end

local function v9_vec_to_oct(nx, ny, nz)
    local xs = nx < 0 and -1 or 1
    local ys = ny < 0 and -1 or 1
    local zs = nz < 0 and -1 or 1
    local ax, ay, az = xs * nx, ys * ny, zs * nz
    local s = ax + ay + az
    local cx, cy = 192, 192
    if s > 0 then
        local xb = (ax / s) * 63 * xs - 0.5 * (1 - xs) + 64
        local yb = (ay / s) * 63 * ys - 0.5 * (1 - ys) + 64
        cx = floor_(xb * zs - 0.5 * (1 - zs) + 128)
        cy = floor_(yb + 128)
    end
    local zsi = cx < 128 and 1 or 0
    local tsi = cy < 128 and 1 or 0
    local axi = abs_(cx - 128) - zsi
    local ayi = abs_(cy - 128) - tsi
    local xsi = axi < 64 and 1 or 0
    local ysi = ayi < 64 and 1 or 0
    local px = abs_(axi - 64) - xsi
    local py = abs_(ayi - 64) - ysi
    if zsi == 1 then
        return (xsi == 1 and -(63 - py) or (63 - py)), (ysi == 1 and -(63 - px) or (63 - px))
    else
        return (xsi == 1 and -px or px), (ysi == 1 and -py or py)
    end
end

local OLX, OLY, OLZ = {}, {}, {}
local function v9_oct_to_vec(ox, oy)
    if ox < -63 then ox = -63 elseif ox > 63 then ox = 63 end
    if oy < -63 then oy = -63 elseif oy > 63 then oy = 63 end
    local key = (ox + 63) * 127 + (oy + 63) + 1
    local x = OLX[key]
    if x then return x, OLY[key], OLZ[key] end
    local ax, ay = abs_(ox), abs_(oy)
    local z = 63 - ax - ay
    local vx, vy
    if z < 0 then
        vx = ox < 0 and -(63 - ay) or (63 - ay)
        vy = oy < 0 and -(63 - ax) or (63 - ax)
    else
        vx, vy = ox, oy
    end
    local l = sqrt_(vx * vx + vy * vy + z * z)
    if l > 1e-12 then vx, vy, z = vx / l, vy / l, z / l else vx, vy, z = 0, 0, 1 end
    OLX[key], OLY[key], OLZ[key] = vx, vy, z
    return vx, vy, z
end

local function v9_u32(blob, pos)
    local a, b, c, d = byte(blob, pos, pos + 3)
    return a + b * 256 + c * 65536 + d * 16777216
end

function V9.read_v10_offsets(raw)
    local a, b = byte(raw, 22, 23)
    return v9_u32(raw, 6), v9_u32(raw, 10), v9_u32(raw, 14), v9_u32(raw, 18), (a and b and (a + b * 256) or 0)
end

function V9.read_parts(raw, pos, path, yield)
    local nparts = byte(raw, pos)
    pos = pos + 1
    if nparts == 0 then return "", pos end
    local parts = {}
    for k = 1, nparts do
        local sz = v9_u32(raw, pos)
        if sz > 65536 then
            while FrameNumber() == part_frame do coroutine.yield() end
            part_frame = FrameNumber()
        end
        parts[k] = util.Decompress(sub(raw, pos + 4, pos + 3 + sz))
        if not parts[k] then error("decompress failed " .. tostring(path)) end
        pos = pos + 4 + sz
        if yield then yield() end
    end
    return table.concat(parts), pos
end

function V9.read_compact(blob, pos, count, signed, yield)
    local mode = byte(blob, pos); pos = pos + 1
    local vals = {}
    if mode == 0 or count == 0 then return vals, pos end
    local base = pos - 1
    local i0 = 1
    while i0 <= count do
        local i1 = i0 + 16383
        if i1 > count then i1 = count end
        for i = i0, i1 do vals[i] = byte(blob, base + i) end
        i0 = i1 + 1
        if yield and i0 <= count then yield() end
    end
    pos = pos + count
    if mode == 2 then
        local nov = v9_u32(blob, pos); pos = pos + 4
        local nb = byte(blob, pos); pos = pos + 1
        local ov = {}
        local ob1 = pos - 1
        if nb == 1 then
            for i = 1, nov do ov[i] = byte(blob, ob1 + i) end
        elseif nb == 2 then
            local ob2 = ob1 + nov
            for i = 1, nov do ov[i] = byte(blob, ob1 + i) + byte(blob, ob2 + i) * 256 end
        elseif nb == 3 then
            local ob2, ob3 = ob1 + nov, ob1 + 2 * nov
            for i = 1, nov do ov[i] = byte(blob, ob1 + i) + byte(blob, ob2 + i) * 256 + byte(blob, ob3 + i) * 65536 end
        else
            local ob2, ob3, ob4 = ob1 + nov, ob1 + 2 * nov, ob1 + 3 * nov
            for i = 1, nov do
                ov[i] = byte(blob, ob1 + i) + byte(blob, ob2 + i) * 256 + byte(blob, ob3 + i) * 65536
                    + byte(blob, ob4 + i) * 16777216
            end
        end
        pos = pos + nb * nov
        if yield and nov >= 4096 then yield() end
        local oi = 0
        for i = 1, count do
            if vals[i] == 255 then oi = oi + 1; vals[i] = 255 + ov[oi] end
            if yield and band(i, 16383) == 0 then yield() end
        end
    end
    if signed then
        for i = 1, count do
            local v = vals[i]
            local h = rshift(v, 1)
            vals[i] = (band(v, 1) == 0) and h or (-h - 1)
            if yield and band(i, 16383) == 0 then yield() end
        end
    end
    return vals, pos
end

-- Module-level general edge insert (used only for SEED and non-C edges; C edges inline directly!)
local function v9_mark_edge_any(u, v, ti, ek, d_head, d_next, d_to, d_ti, d_k, d_cnt,
                                oo_h, oo_n, oo_v, oo_cnt, oi_h, oi_n, oi_v, oi_cnt)
    local had_rev = false
    local e = d_head[v]
    while e ~= 0 do
        if d_to[e] == u then had_rev = true break end
        e = d_next[e]
    end
    d_cnt = d_cnt + 1
    d_to[d_cnt] = v; d_ti[d_cnt] = ti; d_k[d_cnt] = ek
    d_next[d_cnt] = d_head[u]; d_head[u] = d_cnt
    if had_rev then
        local prev = 0
        e = oo_h[v]
        while e ~= 0 do
            if oo_v[e] == u then
                if prev ~= 0 then oo_n[prev] = oo_n[e] else oo_h[v] = oo_n[e] end
                break
            end
            prev, e = e, oo_n[e]
        end
        prev, e = 0, oi_h[u]
        while e ~= 0 do
            if oi_v[e] == v then
                if prev ~= 0 then oi_n[prev] = oi_n[e] else oi_h[u] = oi_n[e] end
                break
            end
            prev, e = e, oi_n[e]
        end
    else
        oo_cnt = oo_cnt + 1; oo_v[oo_cnt] = v; oo_n[oo_cnt] = oo_h[u]; oo_h[u] = oo_cnt
        oi_cnt = oi_cnt + 1; oi_v[oi_cnt] = u; oi_n[oi_cnt] = oi_h[v]; oi_h[v] = oi_cnt
    end
    return d_cnt, oo_cnt, oi_cnt
end

function V9.decode_conn_pos(blob, op_base, cur, nop, nP, pos_q, ex_all, px_all, py_all, pz_all, yield)
    local T0, T1, T2 = {}, {}, {}
    local IX, IY, IZ = {}, {}, {}
    local PX, PY, PZ = {}, {}, {}
    local p_emit, p_cb, p_ca, p_copp = {}, {}, {}, {}
    local d_head, d_next, d_to, d_ti, d_k, d_cnt = {}, {}, {}, {}, {}, 0
    local oo_h, oo_n, oo_v, oo_cnt = {}, {}, {}, 0
    local oi_h, oi_n, oi_v, oi_cnt = {}, {}, {}, 0
    for i = 1, nP do d_head[i], oo_h[i], oi_h[i] = 0, 0, 0 end

    -- Unrolled scalar 8-entry LRU registers (zero table lookup, 1-op shift on op2 == 1!)
    local l1, l2, l3, l4, l5, l6, l7, l8 = 0, 0, 0, 0, 0, 0, 0, 0
    local op_cur, ex_cur, p_cur = cur.op, cur.ex, cur.p
    local op_end = op_cur + nop
    local next_vid, t_cnt = 0, 0
    local prevx, prevy, prevz = 0, 0, 0
    local sa, sb, so, spe, sca, scb, sco = {}, {}, {}, {}, {}, {}, {}
    local sp = 0

    while op_cur < op_end do
        op_cur = op_cur + 1
        local op = byte(blob, op_base + op_cur)
        if op == 14 then
            local v0, v1, v2
            for k = 1, 3 do
                ex_cur = ex_cur + 1
                local code = ex_all[ex_cur]
                local vid
                if code == 0 then
                    next_vid = next_vid + 1; vid = next_vid
                    p_cur = p_cur + 1
                    local vx = prevx + px_all[p_cur]
                    local vy = prevy + py_all[p_cur]
                    local vz = prevz + pz_all[p_cur]
                    IX[vid], IY[vid], IZ[vid] = vx, vy, vz
                    PX[vid], PY[vid], PZ[vid] = vx * pos_q, vy * pos_q, vz * pos_q
                    prevx, prevy, prevz = vx, vy, vz
                    l8, l7, l6, l5, l4, l3, l2, l1 = l7, l6, l5, l4, l3, l2, l1, vid
                else
                    vid = next_vid - (code - 1)
                    if vid ~= l1 then
                        if vid == l2 then l2, l1 = l1, vid
                        elseif vid == l3 then l3, l2, l1 = l2, l1, vid
                        elseif vid == l4 then l4, l3, l2, l1 = l3, l2, l1, vid
                        elseif vid == l5 then l5, l4, l3, l2, l1 = l4, l3, l2, l1, vid
                        elseif vid == l6 then l6, l5, l4, l3, l2, l1 = l5, l4, l3, l2, l1, vid
                        elseif vid == l7 then l7, l6, l5, l4, l3, l2, l1 = l6, l5, l4, l3, l2, l1, vid
                        else l8, l7, l6, l5, l4, l3, l2, l1 = l7, l6, l5, l4, l3, l2, l1, vid end
                    end
                end
                if k == 1 then v0 = vid elseif k == 2 then v1 = vid else v2 = vid end
            end
            t_cnt = t_cnt + 1
            T0[t_cnt], T1[t_cnt], T2[t_cnt] = v0, v1, v2
            p_emit[t_cnt] = 0
            d_cnt, oo_cnt, oi_cnt = v9_mark_edge_any(v0, v1, t_cnt, 0, d_head, d_next, d_to, d_ti, d_k, d_cnt, oo_h, oo_n, oo_v, oo_cnt, oi_h, oi_n, oi_v, oi_cnt)
            d_cnt, oo_cnt, oi_cnt = v9_mark_edge_any(v1, v2, t_cnt, 1, d_head, d_next, d_to, d_ti, d_k, d_cnt, oo_h, oo_n, oo_v, oo_cnt, oi_h, oi_n, oi_v, oi_cnt)
            d_cnt, oo_cnt, oi_cnt = v9_mark_edge_any(v2, v0, t_cnt, 2, d_head, d_next, d_to, d_ti, d_k, d_cnt, oo_h, oo_n, oo_v, oo_cnt, oi_h, oi_n, oi_v, oi_cnt)
            sp = sp + 1; sa[sp], sb[sp], so[sp], spe[sp], sca[sp], scb[sp], sco[sp] = v2, v0, v1, t_cnt, 3, 1, 2
            sp = sp + 1; sa[sp], sb[sp], so[sp], spe[sp], sca[sp], scb[sp], sco[sp] = v1, v2, v0, t_cnt, 2, 3, 1
            sp = sp + 1; sa[sp], sb[sp], so[sp], spe[sp], sca[sp], scb[sp], sco[sp] = v0, v1, v2, t_cnt, 1, 2, 3
            while sp > 0 do
                local pa, pb, popp, pe, ca, cb, co = sa[sp], sb[sp], so[sp], spe[sp], sca[sp], scb[sp], sco[sp]
                sp = sp - 1
                -- inline has_dir(pb, pa)
                local e = d_head[pb]
                local exists = false
                while e ~= 0 do
                    if d_to[e] == pa then exists = true break end
                    e = d_next[e]
                end
                if not exists then
                    op_cur = op_cur + 1
                    local op2 = byte(blob, op_base + op_cur)
                    if op2 == 1 then
                        -- Fast path: brand-new vertex vx (zero has_dir scans for all 3 edges!)
                        next_vid = next_vid + 1
                        local vx = next_vid
                        p_cur = p_cur + 1
                        local rx = IX[pa] + IX[pb] - IX[popp] + px_all[p_cur]
                        local ry = IY[pa] + IY[pb] - IY[popp] + py_all[p_cur]
                        local rz = IZ[pa] + IZ[pb] - IZ[popp] + pz_all[p_cur]
                        IX[vx], IY[vx], IZ[vx] = rx, ry, rz
                        PX[vx], PY[vx], PZ[vx] = rx * pos_q, ry * pos_q, rz * pos_q
                        prevx, prevy, prevz = rx, ry, rz
                        l8, l7, l6, l5, l4, l3, l2, l1 = l7, l6, l5, l4, l3, l2, l1, vx
                        t_cnt = t_cnt + 1
                        T0[t_cnt], T1[t_cnt], T2[t_cnt] = pb, pa, vx
                        p_emit[t_cnt], p_cb[t_cnt], p_ca[t_cnt], p_copp[t_cnt] = pe, cb, ca, co
                        -- Edge 0 (pb -> pa): reverse (pa -> pb) is guaranteed present!
                        d_cnt = d_cnt + 1
                        d_to[d_cnt], d_ti[d_cnt], d_k[d_cnt], d_next[d_cnt] = pa, t_cnt, 0, d_head[pb]
                        d_head[pb] = d_cnt
                        local prev = 0
                        e = oo_h[pa]
                        while e ~= 0 do
                            if oo_v[e] == pb then
                                if prev ~= 0 then oo_n[prev] = oo_n[e] else oo_h[pa] = oo_n[e] end
                                break
                            end
                            prev, e = e, oo_n[e]
                        end
                        prev, e = 0, oi_h[pb]
                        while e ~= 0 do
                            if oi_v[e] == pa then
                                if prev ~= 0 then oi_n[prev] = oi_n[e] else oi_h[pb] = oi_n[e] end
                                break
                            end
                            prev, e = e, oi_n[e]
                        end
                        -- Edge 1 (pa -> vx) and Edge 2 (vx -> pb): vx is brand new -> guaranteed had_rev = false!
                        d_cnt = d_cnt + 1
                        d_to[d_cnt], d_ti[d_cnt], d_k[d_cnt], d_next[d_cnt] = vx, t_cnt, 1, d_head[pa]
                        d_head[pa] = d_cnt
                        oo_cnt = oo_cnt + 1; oo_v[oo_cnt] = vx; oo_n[oo_cnt] = oo_h[pa]; oo_h[pa] = oo_cnt
                        oi_cnt = oi_cnt + 1; oi_v[oi_cnt] = pa; oi_n[oi_cnt] = 0; oi_h[vx] = oi_cnt

                        d_cnt = d_cnt + 1
                        d_to[d_cnt], d_ti[d_cnt], d_k[d_cnt], d_next[d_cnt] = pb, t_cnt, 2, 0
                        d_head[vx] = d_cnt
                        oo_cnt = oo_cnt + 1; oo_v[oo_cnt] = pb; oo_n[oo_cnt] = 0; oo_h[vx] = oo_cnt
                        oi_cnt = oi_cnt + 1; oi_v[oi_cnt] = vx; oi_n[oi_cnt] = oi_h[pb]; oi_h[pb] = oi_cnt

                        sp = sp + 1; sa[sp], sb[sp], so[sp], spe[sp], sca[sp], scb[sp], sco[sp] = pa, vx, pb, t_cnt, 2, 3, 1
                        sp = sp + 1; sa[sp], sb[sp], so[sp], spe[sp], sca[sp], scb[sp], sco[sp] = vx, pb, pa, t_cnt, 3, 1, 2
                        if yield and band(t_cnt, 1023) == 0 then yield() end
                    elseif op2 ~= 0 then
                        local vx
                        if op2 == 2 or op2 == 3 then vx = oo_v[oo_h[pb]]
                        elseif op2 == 4 then vx = oi_v[oi_h[pa]]
                        elseif op2 == 5 then vx = l1
                        elseif op2 == 6 then vx = l2
                        elseif op2 == 7 then vx = l3
                        elseif op2 == 8 then vx = l4
                        elseif op2 == 9 then vx = l5
                        elseif op2 == 10 then vx = l6
                        elseif op2 == 11 then vx = l7
                        elseif op2 == 12 then vx = l8
                        else ex_cur = ex_cur + 1; vx = next_vid - ex_all[ex_cur] end
                        if vx ~= l1 then
                            if vx == l2 then l2, l1 = l1, vx
                            elseif vx == l3 then l3, l2, l1 = l2, l1, vx
                            elseif vx == l4 then l4, l3, l2, l1 = l3, l2, l1, vx
                            elseif vx == l5 then l5, l4, l3, l2, l1 = l4, l3, l2, l1, vx
                            elseif vx == l6 then l6, l5, l4, l3, l2, l1 = l5, l4, l3, l2, l1, vx
                            elseif vx == l7 then l7, l6, l5, l4, l3, l2, l1 = l6, l5, l4, l3, l2, l1, vx
                            else l8, l7, l6, l5, l4, l3, l2, l1 = l7, l6, l5, l4, l3, l2, l1, vx end
                        end
                        t_cnt = t_cnt + 1
                        T0[t_cnt], T1[t_cnt], T2[t_cnt] = pb, pa, vx
                        p_emit[t_cnt], p_cb[t_cnt], p_ca[t_cnt], p_copp[t_cnt] = pe, cb, ca, co
                        -- Edge 0 (pb -> pa) guaranteed had_rev = true
                        d_cnt = d_cnt + 1
                        d_to[d_cnt], d_ti[d_cnt], d_k[d_cnt], d_next[d_cnt] = pa, t_cnt, 0, d_head[pb]
                        d_head[pb] = d_cnt
                        local prev = 0
                        e = oo_h[pa]
                        while e ~= 0 do
                            if oo_v[e] == pb then
                                if prev ~= 0 then oo_n[prev] = oo_n[e] else oo_h[pa] = oo_n[e] end
                                break
                            end
                            prev, e = e, oo_n[e]
                        end
                        prev, e = 0, oi_h[pb]
                        while e ~= 0 do
                            if oi_v[e] == pa then
                                if prev ~= 0 then oi_n[prev] = oi_n[e] else oi_h[pb] = oi_n[e] end
                                break
                            end
                            prev, e = e, oi_n[e]
                        end
                        d_cnt, oo_cnt, oi_cnt = v9_mark_edge_any(pa, vx, t_cnt, 1, d_head, d_next, d_to, d_ti, d_k, d_cnt, oo_h, oo_n, oo_v, oo_cnt, oi_h, oi_n, oi_v, oi_cnt)
                        d_cnt, oo_cnt, oi_cnt = v9_mark_edge_any(vx, pb, t_cnt, 2, d_head, d_next, d_to, d_ti, d_k, d_cnt, oo_h, oo_n, oo_v, oo_cnt, oi_h, oi_n, oi_v, oi_cnt)
                        sp = sp + 1; sa[sp], sb[sp], so[sp], spe[sp], sca[sp], scb[sp], sco[sp] = pa, vx, pb, t_cnt, 2, 3, 1
                        sp = sp + 1; sa[sp], sb[sp], so[sp], spe[sp], sca[sp], scb[sp], sco[sp] = vx, pb, pa, t_cnt, 3, 1, 2
                        if yield and band(t_cnt, 1023) == 0 then yield() end
                    end
                end
            end
        end
    end
    if yield then yield() end
    cur.op, cur.ex, cur.p = op_cur, ex_cur, p_cur
    return T0, T1, T2, PX, PY, PZ, p_emit, p_cb, p_ca, p_copp, d_head, d_next, d_to, d_ti, d_k
end

local acos_ = math.acos
function V9.decode_edges_nrm(blob, nb_base, ub_base, cur, nT, nP, T0, T1, T2, PX, PY, PZ,
                             d_head, d_next, d_to, d_ti, d_k, norm_mode, uv_free, nrx_all, nry_all, yield)
    local fnx, fny, fnz, fux, fuy, fuz, ang
    local area = 0
    if norm_mode == 1 then
        -- Area-weighted fast path: ZERO acos(), ZERO unit-normal arrays!
        fnx, fny, fnz = {}, {}, {}
        for ti = 1, nT do
            local a, b, c = T0[ti], T1[ti], T2[ti]
            local ax, ay, az = PX[a], PY[a], PZ[a]
            local e01x, e01y, e01z = PX[b] - ax, PY[b] - ay, PZ[b] - az
            local e20x, e20y, e20z = ax - PX[c], ay - PY[c], az - PZ[c]
            local nx = (-e20y) * e01z - (-e20z) * e01y
            local ny = (-e20z) * e01x - (-e20x) * e01z
            local nz = (-e20x) * e01y - (-e20y) * e01x
            fnx[ti], fny[ti], fnz[ti] = nx, ny, nz
            area = area + sqrt_(nx * nx + ny * ny + nz * nz)
            if yield and band(ti, 2047) == 0 then yield() end
        end
    elseif norm_mode == 2 then
        -- Unweighted fast path: ZERO acos(), ZERO edge-length sqrts!
        fux, fuy, fuz = {}, {}, {}
        for ti = 1, nT do
            local a, b, c = T0[ti], T1[ti], T2[ti]
            local ax, ay, az = PX[a], PY[a], PZ[a]
            local e01x, e01y, e01z = PX[b] - ax, PY[b] - ay, PZ[b] - az
            local e20x, e20y, e20z = ax - PX[c], ay - PY[c], az - PZ[c]
            local nx = (-e20y) * e01z - (-e20z) * e01y
            local ny = (-e20z) * e01x - (-e20x) * e01z
            local nz = (-e20x) * e01y - (-e20y) * e01x
            local nl = sqrt_(nx * nx + ny * ny + nz * nz)
            area = area + nl
            if nl > 1e-12 then
                local inv = 1 / nl
                fux[ti], fuy[ti], fuz[ti] = nx * inv, ny * inv, nz * inv
            else
                fux[ti], fuy[ti], fuz[ti] = 0, 0, 1
            end
            if yield and band(ti, 2047) == 0 then yield() end
        end
    else
        fux, fuy, fuz, ang = {}, {}, {}, {}
        for ti = 1, nT do
            local a, b, c = T0[ti], T1[ti], T2[ti]
            local ax, ay, az = PX[a], PY[a], PZ[a]
            local bx, by, bz = PX[b], PY[b], PZ[b]
            local cx, cy, cz = PX[c], PY[c], PZ[c]
            local e01x, e01y, e01z = bx - ax, by - ay, bz - az
            local e20x, e20y, e20z = ax - cx, ay - cy, az - cz
            local nx = (-e20y) * e01z - (-e20z) * e01y
            local ny = (-e20z) * e01x - (-e20x) * e01z
            local nz = (-e20x) * e01y - (-e20y) * e01x
            local nl = sqrt_(nx * nx + ny * ny + nz * nz)
            area = area + nl
            if nl > 1e-12 then
                local inv = 1 / nl
                fux[ti], fuy[ti], fuz[ti] = nx * inv, ny * inv, nz * inv
            else
                fux[ti], fuy[ti], fuz[ti] = 0, 0, 1
            end
            local e12x, e12y, e12z = cx - bx, cy - by, cz - bz
            local l01 = sqrt_(e01x*e01x + e01y*e01y + e01z*e01z); if l01 < 1e-12 then l01 = 1e-12 end
            local l12 = sqrt_(e12x*e12x + e12y*e12y + e12z*e12z); if l12 < 1e-12 then l12 = 1e-12 end
            local l20 = sqrt_(e20x*e20x + e20y*e20y + e20z*e20z); if l20 < 1e-12 then l20 = 1e-12 end
            local d0 = (e01x*(-e20x) + e01y*(-e20y) + e01z*(-e20z)) / (l01 * l20)
            if d0 < -1 then d0 = -1 elseif d0 > 1 then d0 = 1 end
            local d1 = (e12x*(-e01x) + e12y*(-e01y) + e12z*(-e01z)) / (l12 * l01)
            if d1 < -1 then d1 = -1 elseif d1 > 1 then d1 = 1 end
            local d2 = (e20x*(-e12x) + e20y*(-e12y) + e20z*(-e12z)) / (l20 * l12)
            if d2 < -1 then d2 = -1 elseif d2 > 1 then d2 = 1 end
            local b3 = (ti - 1) * 3
            ang[b3 + 1] = acos_(d0)
            ang[b3 + 2] = acos_(d1)
            ang[b3 + 3] = acos_(d2)
            if yield and band(ti, 1023) == 0 then yield() end
        end
    end
    if yield then yield() end

    -- Single-pass manifold edge pairing (closure-free, inlined find_unique & path-halving UF, byte-cached bits!)
    local nC = nT * 3
    local par_n, par_u = {}, nil
    for i = 1, nC do par_n[i] = i end
    if not uv_free then
        par_u = {}
        for i = 1, nC do par_u[i] = i end
    end

    local nb_cur, ub_cur = cur.nb, cur.ub
    local nb_byte, nb_bidx = 0, -1
    local ub_byte, ub_bidx = 0, -1
    for u = 1, nP do
        local hu = d_head[u]
        local e1 = hu
        while e1 ~= 0 do
            local v = d_to[e1]
            if v > u then
                -- inline find_unique(u, v) == e1
                local uniq = true
                local es = hu
                while es ~= 0 do
                    if es ~= e1 and d_to[es] == v then uniq = false break end
                    es = d_next[es]
                end
                if uniq then
                    -- inline find_unique(v, u)
                    local e2 = 0
                    es = d_head[v]
                    while es ~= 0 do
                        if d_to[es] == u then
                            if e2 ~= 0 then e2 = -1 break end
                            e2 = es
                        end
                        es = d_next[es]
                    end
                    if e2 > 0 then
                        local t1, k1 = d_ti[e1], d_k[e1]
                        local t2, k2 = d_ti[e2], d_k[e2]
                        local c1a = (t1 - 1) * 3 + k1 + 1
                        local c1b = (t1 - 1) * 3 + (k1 == 2 and 1 or k1 + 2)
                        local c2a = (t2 - 1) * 3 + (k2 == 2 and 1 or k2 + 2)
                        local c2b = (t2 - 1) * 3 + k2 + 1

                        local bi = rshift(nb_cur, 3)
                        if bi ~= nb_bidx then nb_bidx = bi; nb_byte = byte(blob, nb_base + bi + 1) end
                        if band(rshift(nb_byte, 7 - band(nb_cur, 7)), 1) == 0 then
                            local x, y = c1a, c2a
                            while par_n[x] ~= x do par_n[x] = par_n[par_n[x]]; x = par_n[x] end
                            while par_n[y] ~= y do par_n[y] = par_n[par_n[y]]; y = par_n[y] end
                            if x ~= y then if x < y then par_n[y] = x else par_n[x] = y end end
                            x, y = c1b, c2b
                            while par_n[x] ~= x do par_n[x] = par_n[par_n[x]]; x = par_n[x] end
                            while par_n[y] ~= y do par_n[y] = par_n[par_n[y]]; y = par_n[y] end
                            if x ~= y then if x < y then par_n[y] = x else par_n[x] = y end end
                        end
                        nb_cur = nb_cur + 1

                        if not uv_free then
                            local ubi = rshift(ub_cur, 3)
                            if ubi ~= ub_bidx then ub_bidx = ubi; ub_byte = byte(blob, ub_base + ubi + 1) end
                            if band(rshift(ub_byte, 7 - band(ub_cur, 7)), 1) == 0 then
                                local x, y = c1a, c2a
                                while par_u[x] ~= x do par_u[x] = par_u[par_u[x]]; x = par_u[x] end
                                while par_u[y] ~= y do par_u[y] = par_u[par_u[y]]; y = par_u[y] end
                                if x ~= y then if x < y then par_u[y] = x else par_u[x] = y end end
                                x, y = c1b, c2b
                                while par_u[x] ~= x do par_u[x] = par_u[par_u[x]]; x = par_u[x] end
                                while par_u[y] ~= y do par_u[y] = par_u[par_u[y]]; y = par_u[y] end
                                if x ~= y then if x < y then par_u[y] = x else par_u[x] = y end end
                            end
                            ub_cur = ub_cur + 1
                        end
                    end
                end
            end
            e1 = d_next[e1]
        end
        if yield and band(u, 1023) == 0 then yield() end
    end
    cur.nb, cur.ub = nb_cur, ub_cur
    if yield then yield() end

    -- Zero-hash smoothing fan assignment: stores -fid in par_n[root] in-place!
    local fid_of_c, ax_f, ay_f, az_f = {}, {}, {}, {}
    local n_fid = 0
    if norm_mode == 1 then
        for ti = 1, nT do
            local nx, ny, nz = fnx[ti], fny[ti], fnz[ti]
            local b3 = (ti - 1) * 3
            for k = 1, 3 do
                local c = b3 + k
                local r = c
                while true do
                    local p = par_n[r]
                    if p <= 0 or p == r then break end
                    local gp = par_n[p]
                    if gp > 0 then par_n[r] = gp end
                    r = p
                end
                local p = par_n[r]
                local fid
                if p < 0 then
                    fid = -p
                    ax_f[fid] = ax_f[fid] + nx; ay_f[fid] = ay_f[fid] + ny; az_f[fid] = az_f[fid] + nz
                else
                    n_fid = n_fid + 1; fid = n_fid; par_n[r] = -fid
                    ax_f[fid], ay_f[fid], az_f[fid] = nx, ny, nz
                end
                if c ~= r then par_n[c] = r end
                fid_of_c[c] = fid
            end
            if yield and band(ti, 2047) == 0 then yield() end
        end
    elseif norm_mode == 2 then
        for ti = 1, nT do
            local nx, ny, nz = fux[ti], fuy[ti], fuz[ti]
            local b3 = (ti - 1) * 3
            for k = 1, 3 do
                local c = b3 + k
                local r = c
                while true do
                    local p = par_n[r]
                    if p <= 0 or p == r then break end
                    local gp = par_n[p]
                    if gp > 0 then par_n[r] = gp end
                    r = p
                end
                local p = par_n[r]
                local fid
                if p < 0 then
                    fid = -p
                    ax_f[fid] = ax_f[fid] + nx; ay_f[fid] = ay_f[fid] + ny; az_f[fid] = az_f[fid] + nz
                else
                    n_fid = n_fid + 1; fid = n_fid; par_n[r] = -fid
                    ax_f[fid], ay_f[fid], az_f[fid] = nx, ny, nz
                end
                if c ~= r then par_n[c] = r end
                fid_of_c[c] = fid
            end
            if yield and band(ti, 2047) == 0 then yield() end
        end
    else
        for ti = 1, nT do
            local nx, ny, nz = fux[ti], fuy[ti], fuz[ti]
            local b3 = (ti - 1) * 3
            for k = 1, 3 do
                local c = b3 + k
                local r = c
                while true do
                    local p = par_n[r]
                    if p <= 0 or p == r then break end
                    local gp = par_n[p]
                    if gp > 0 then par_n[r] = gp end
                    r = p
                end
                local p = par_n[r]
                local fid
                local w = ang[c]
                if p < 0 then
                    fid = -p
                    ax_f[fid] = ax_f[fid] + nx * w; ay_f[fid] = ay_f[fid] + ny * w; az_f[fid] = az_f[fid] + nz * w
                else
                    n_fid = n_fid + 1; fid = n_fid; par_n[r] = -fid
                    ax_f[fid], ay_f[fid], az_f[fid] = nx * w, ny * w, nz * w
                end
                if c ~= r then par_n[c] = r end
                fid_of_c[c] = fid
            end
            if yield and band(ti, 2047) == 0 then yield() end
        end
    end

    local fnx_d, fny_d, fnz_d = {}, {}, {}
    local f_cur = cur.f
    for fid = 1, n_fid do
        local a1, a2, a3 = ax_f[fid], ay_f[fid], az_f[fid]
        local l = sqrt_(a1 * a1 + a2 * a2 + a3 * a3)
        local pxn, pyn, pzn
        if l > 1e-12 then
            local inv = 1 / l
            pxn, pyn, pzn = a1 * inv, a2 * inv, a3 * inv
        else
            pxn, pyn, pzn = 0, 0, 1
        end
        local pox, poy = v9_vec_to_oct(pxn, pyn, pzn)
        f_cur = f_cur + 1
        fnx_d[fid], fny_d[fid], fnz_d[fid] = v9_oct_to_vec(pox + nrx_all[f_cur], poy + nry_all[f_cur])
        if yield and band(fid, 2047) == 0 then yield() end
    end
    cur.f = f_cur
    return fid_of_c, n_fid, fnx_d, fny_d, fnz_d, par_u, area
end

function V9.decode_uvs(cur, nT, T0, T1, T2, PX, PY, PZ, p_emit, p_cb, p_ca, p_copp, par_u, uv_free, uv_q, uru_all, urv_all, yield)
    if uv_free then return nil, nil, nil end
    local nC = nT * 3
    local uid_of_c = {}
    local n_uid = 0
    for c = 1, nC do
        local r = c
        while true do
            local p = par_u[r]
            if p <= 0 or p == r then break end
            local gp = par_u[p]
            if gp > 0 then par_u[r] = gp end
            r = p
        end
        local p = par_u[r]
        local uid
        if p < 0 then
            uid = -p
        else
            n_uid = n_uid + 1; uid = n_uid; par_u[r] = -uid
        end
        if c ~= r then par_u[c] = r end
        uid_of_c[c] = uid
        if yield and band(c, 4095) == 0 then yield() end
    end
    local uv_seen, uv_u, uv_v = {}, {}, {}
    for i = 1, n_uid do uv_seen[i] = false end
    local prev_u, prev_v = 0, 0
    local uf_cur = cur.uf
    for ti = 1, nT do
        local pe = p_emit[ti]
        local b3 = (ti - 1) * 3
        for c = 1, 3 do
            local uid = uid_of_c[b3 + c]
            if not uv_seen[uid] then
                uv_seen[uid] = true
                local pu, pv = prev_u, prev_v
                if c == 3 and pe > 0 then
                    local r0, r1 = uid_of_c[b3 + 1], uid_of_c[b3 + 2]
                    local pb3 = (pe - 1) * 3
                    local pr0, pr1, pro = uid_of_c[pb3 + p_cb[ti]], uid_of_c[pb3 + p_ca[ti]], uid_of_c[pb3 + p_copp[ti]]
                    if r0 == pr0 and r1 == pr1 and uv_seen[pro] then
                        local ua, va = uv_u[r0], uv_v[r0]
                        local ub, vb = uv_u[r1], uv_v[r1]
                        local uo, vo = uv_u[pro], uv_v[pro]
                        local pa, pb, px = T0[ti], T1[ti], T2[ti]
                        local e3x, e3y, e3z = PX[pb] - PX[pa], PY[pb] - PY[pa], PZ[pb] - PZ[pa]
                        local e3_l2 = e3x * e3x + e3y * e3y + e3z * e3z
                        if e3_l2 > 1e-12 then
                            local vx, vy, vz = PX[px] - PX[pa], PY[px] - PY[pa], PZ[px] - PZ[pa]
                            local alpha = (vx * e3x + vy * e3y + vz * e3z) / e3_l2
                            local pxx, pxy, pxz = vx - alpha * e3x, vy - alpha * e3y, vz - alpha * e3z
                            local lx = sqrt_(pxx * pxx + pxy * pxy + pxz * pxz)
                            local du, dv = ub - ua, vb - va
                            local cross_o = du * (vo - va) - dv * (uo - ua)
                            local dupx, dupy
                            if cross_o < 0 then dupx, dupy = -dv, du else dupx, dupy = dv, -du end
                            local sc = lx / sqrt_(e3_l2)
                            local fu = ua + alpha * du + sc * dupx
                            local fv = va + alpha * dv + sc * dupy
                            pu = fu >= 0 and floor(fu + 0.5) or -floor(-fu + 0.5)
                            pv = fv >= 0 and floor(fv + 0.5) or -floor(-fv + 0.5)
                        else
                            pu, pv = ua + ub - uo, va + vb - vo
                        end
                    end
                end
                uf_cur = uf_cur + 1
                local au, av = pu + uru_all[uf_cur], pv + urv_all[uf_cur]
                uv_u[uid], uv_v[uid] = au, av
                prev_u, prev_v = au, av
            end
        end
        if yield and band(ti, 2047) == 0 then yield() end
    end
    cur.uf = uf_cur
    local uv_uf, uv_vf = {}, {}
    for uid = 1, n_uid do uv_uf[uid], uv_vf[uid] = uv_u[uid] * uv_q, uv_v[uid] * uv_q end
    return uid_of_c, uv_uf, uv_vf
end

function V9.build_tangents(nT, T0, T1, T2, PX, PY, PZ, uv_free, uid_of_c, uv_uf, uv_vf, fid_of_c, n_fid, fnx_d, fny_d, fnz_d, yield)
    local SX, SY, SZ, BX, BY, BZ = {}, {}, {}, {}, {}, {}
    for fid = 1, n_fid do SX[fid], SY[fid], SZ[fid], BX[fid], BY[fid], BZ[fid] = 0, 0, 0, 0, 0, 0 end
    if uv_free then
        for ti = 1, nT do
            local c0 = (ti - 1) * 3 + 1
            local p0, p1, p2 = T0[ti], T1[ti], T2[ti]
            local x0, y0, z0 = PX[p0], PY[p0], PZ[p0]
            local x1, y1, z1 = PX[p1], PY[p1], PZ[p1]
            local x2, y2, z2 = PX[p2], PY[p2], PZ[p2]
            local e1x, e1y, e1z = x1 - x0, y1 - y0, z1 - z0
            local e2x, e2y, e2z = x2 - x0, y2 - y0, z2 - z0
            local du1, dv1 = (e1x + e1y) * 0.05, e1z * 0.05
            local du2, dv2 = (e2x + e2y) * 0.05, e2z * 0.05
            local r = du1 * dv2 - du2 * dv1
            if r ~= 0 then
                r = 1 / r
                local sx, sy, sz = (e1x * dv2 - e2x * dv1) * r, (e1y * dv2 - e2y * dv1) * r, (e1z * dv2 - e2z * dv1) * r
                local bx, by, bz = (e2x * du1 - e1x * du2) * r, (e2y * du1 - e1y * du2) * r, (e2z * du1 - e1z * du2) * r
                local f0, f1, f2 = fid_of_c[c0], fid_of_c[c0 + 1], fid_of_c[c0 + 2]
                SX[f0], SY[f0], SZ[f0] = SX[f0] + sx, SY[f0] + sy, SZ[f0] + sz
                BX[f0], BY[f0], BZ[f0] = BX[f0] + bx, BY[f0] + by, BZ[f0] + bz
                SX[f1], SY[f1], SZ[f1] = SX[f1] + sx, SY[f1] + sy, SZ[f1] + sz
                BX[f1], BY[f1], BZ[f1] = BX[f1] + bx, BY[f1] + by, BZ[f1] + bz
                SX[f2], SY[f2], SZ[f2] = SX[f2] + sx, SY[f2] + sy, SZ[f2] + sz
                BX[f2], BY[f2], BZ[f2] = BX[f2] + bx, BY[f2] + by, BZ[f2] + bz
            end
            if yield and band(ti, 2047) == 0 then yield() end
        end
    else
        for ti = 1, nT do
            local c0 = (ti - 1) * 3 + 1
            local c1, c2 = c0 + 1, c0 + 2
            local p0, p1, p2 = T0[ti], T1[ti], T2[ti]
            local x0, y0, z0 = PX[p0], PY[p0], PZ[p0]
            local e1x, e1y, e1z = PX[p1] - x0, PY[p1] - y0, PZ[p1] - z0
            local e2x, e2y, e2z = PX[p2] - x0, PY[p2] - y0, PZ[p2] - z0
            local ui0, ui1, ui2 = uid_of_c[c0], uid_of_c[c1], uid_of_c[c2]
            local u0, v0 = uv_uf[ui0], uv_vf[ui0]
            local du1, dv1 = uv_uf[ui1] - u0, uv_vf[ui1] - v0
            local du2, dv2 = uv_uf[ui2] - u0, uv_vf[ui2] - v0
            local r = du1 * dv2 - du2 * dv1
            if r ~= 0 then
                r = 1 / r
                local sx, sy, sz = (e1x * dv2 - e2x * dv1) * r, (e1y * dv2 - e2y * dv1) * r, (e1z * dv2 - e2z * dv1) * r
                local bx, by, bz = (e2x * du1 - e1x * du2) * r, (e2y * du1 - e1y * du2) * r, (e2z * du1 - e1z * du2) * r
                local f0, f1, f2 = fid_of_c[c0], fid_of_c[c1], fid_of_c[c2]
                SX[f0], SY[f0], SZ[f0] = SX[f0] + sx, SY[f0] + sy, SZ[f0] + sz
                BX[f0], BY[f0], BZ[f0] = BX[f0] + bx, BY[f0] + by, BZ[f0] + bz
                SX[f1], SY[f1], SZ[f1] = SX[f1] + sx, SY[f1] + sy, SZ[f1] + sz
                BX[f1], BY[f1], BZ[f1] = BX[f1] + bx, BY[f1] + by, BZ[f1] + bz
                SX[f2], SY[f2], SZ[f2] = SX[f2] + sx, SY[f2] + sy, SZ[f2] + sz
                BX[f2], BY[f2], BZ[f2] = BX[f2] + bx, BY[f2] + by, BZ[f2] + bz
            end
            if yield and band(ti, 2047) == 0 then yield() end
        end
    end
    local FTX, FTY, FTZ, FTW = {}, {}, {}, {}
    for fid = 1, n_fid do
        local n1, n2, n3 = fnx_d[fid], fny_d[fid], fnz_d[fid]
        local s1, s2, s3 = SX[fid], SY[fid], SZ[fid]
        local dd = n1 * s1 + n2 * s2 + n3 * s3
        local t1, t2, t3 = s1 - n1 * dd, s2 - n2 * dd, s3 - n3 * dd
        local l = sqrt_(t1 * t1 + t2 * t2 + t3 * t3)
        if l > 1e-12 then
            local inv = 1 / l
            t1, t2, t3 = t1 * inv, t2 * inv, t3 * inv
            local cx, cy, cz = n2 * s3 - n3 * s2, n3 * s1 - n1 * s3, n1 * s2 - n2 * s1
            FTX[fid], FTY[fid], FTZ[fid], FTW[fid] = t1, t2, t3, (cx * BX[fid] + cy * BY[fid] + cz * BZ[fid] < 0) and -1 or 1
        elseif n1 > -0.9 and n1 < 0.9 then
            FTX[fid], FTY[fid], FTZ[fid], FTW[fid] = 1, 0, 0, 1
        else
            FTX[fid], FTY[fid], FTZ[fid], FTW[fid] = 0, 1, 0, 1
        end
        if yield and band(fid, 2047) == 0 then yield() end
    end
    return FTX, FTY, FTZ, FTW
end

-- Closure-free weld corners sharing (pos_id, normal_fan, uv_island) into compact GPU vertex arrays (1..nV)
function V9.weld_verts(nT, nP, T0, T1, T2, PX, PY, PZ, fid_of_c, fnx_d, fny_d, fnz_d,
                       FTX, FTY, FTZ, FTW, uv_free, uid_of_c, uv_uf, uv_vf, hastan, yield)
    local vp_h, vp_n, vp_f, vp_u, nV = {}, {}, {}, {}, 0
    for i = 1, nP do vp_h[i] = 0 end
    local VX, VY, VZ, VNX, VNY, VNZ, VU, VV = {}, {}, {}, {}, {}, {}, {}, {}
    local VTX, VTY, VTZ, VTW = nil, nil, nil, nil
    if hastan then VTX, VTY, VTZ, VTW = {}, {}, {}, {} end
    local VC0, VC1, VC2 = {}, {}, {}

    for ti = 1, nT do
        local c0 = (ti - 1) * 3 + 1
        -- Corner 0
        local p = T0[ti]
        local fid = fid_of_c[c0]
        local uid = uv_free and p or uid_of_c[c0]
        local e = vp_h[p]
        if e ~= 0 and (vp_f[e] ~= fid or vp_u[e] ~= uid) then
            e = vp_n[e]
            while e ~= 0 do
                if vp_f[e] == fid and vp_u[e] == uid then break end
                e = vp_n[e]
            end
        end
        if e == 0 then
            nV = nV + 1; e = nV
            vp_f[e] = fid; vp_u[e] = uid; vp_n[e] = vp_h[p]; vp_h[p] = e
            local px, py, pz = PX[p], PY[p], PZ[p]
            VX[e], VY[e], VZ[e] = px, py, pz
            VNX[e], VNY[e], VNZ[e] = fnx_d[fid], fny_d[fid], fnz_d[fid]
            if uv_free then VU[e], VV[e] = (px + py) * 0.05, pz * 0.05
            else VU[e], VV[e] = uv_uf[uid], uv_vf[uid] end
            if hastan then VTX[e], VTY[e], VTZ[e], VTW[e] = FTX[fid], FTY[fid], FTZ[fid], FTW[fid] end
        end
        VC0[ti] = e

        -- Corner 1
        p = T1[ti]
        fid = fid_of_c[c0 + 1]
        uid = uv_free and p or uid_of_c[c0 + 1]
        e = vp_h[p]
        if e ~= 0 and (vp_f[e] ~= fid or vp_u[e] ~= uid) then
            e = vp_n[e]
            while e ~= 0 do
                if vp_f[e] == fid and vp_u[e] == uid then break end
                e = vp_n[e]
            end
        end
        if e == 0 then
            nV = nV + 1; e = nV
            vp_f[e] = fid; vp_u[e] = uid; vp_n[e] = vp_h[p]; vp_h[p] = e
            local px, py, pz = PX[p], PY[p], PZ[p]
            VX[e], VY[e], VZ[e] = px, py, pz
            VNX[e], VNY[e], VNZ[e] = fnx_d[fid], fny_d[fid], fnz_d[fid]
            if uv_free then VU[e], VV[e] = (px + py) * 0.05, pz * 0.05
            else VU[e], VV[e] = uv_uf[uid], uv_vf[uid] end
            if hastan then VTX[e], VTY[e], VTZ[e], VTW[e] = FTX[fid], FTY[fid], FTZ[fid], FTW[fid] end
        end
        VC1[ti] = e

        -- Corner 2
        p = T2[ti]
        fid = fid_of_c[c0 + 2]
        uid = uv_free and p or uid_of_c[c0 + 2]
        e = vp_h[p]
        if e ~= 0 and (vp_f[e] ~= fid or vp_u[e] ~= uid) then
            e = vp_n[e]
            while e ~= 0 do
                if vp_f[e] == fid and vp_u[e] == uid then break end
                e = vp_n[e]
            end
        end
        if e == 0 then
            nV = nV + 1; e = nV
            vp_f[e] = fid; vp_u[e] = uid; vp_n[e] = vp_h[p]; vp_h[p] = e
            local px, py, pz = PX[p], PY[p], PZ[p]
            VX[e], VY[e], VZ[e] = px, py, pz
            VNX[e], VNY[e], VNZ[e] = fnx_d[fid], fny_d[fid], fnz_d[fid]
            if uv_free then VU[e], VV[e] = (px + py) * 0.05, pz * 0.05
            else VU[e], VV[e] = uv_uf[uid], uv_vf[uid] end
            if hastan then VTX[e], VTY[e], VTZ[e], VTW[e] = FTX[fid], FTY[fid], FTZ[fid], FTW[fid] end
        end
        VC2[ti] = e
        if yield and band(ti, 2047) == 0 then yield() end
    end
    return {
        nT = nT, nV = nV, VC0 = VC0, VC1 = VC1, VC2 = VC2,
        VX = VX, VY = VY, VZ = VZ, VNX = VNX, VNY = VNY, VNZ = VNZ,
        VU = VU, VV = VV, VTX = VTX, VTY = VTY, VTZ = VTZ, VTW = VTW,
    }
end

-- ------------------------------------------------------------------ GMC1 warm disk cache (data/gmos/*.dat)
-- Stores already-decoded, already-stripped chunks (12-14 B/vert + 2 B/idx) so Session 2 skips 100% of
-- LZMA + dual-graph DFS + smoothing-fan normals + UV + tangent + weld + stripification (8-18x faster!).
local GMC = {
    X = {}, Y = {}, Z = {}, NX = {}, NY = {}, NZ = {}, U = {}, V = {},
    TX = {}, TY = {}, TZ = {}, TW = {}, S = {},
    q = {}, bytes = -1, next_w = 0, dir_ok = false,
}
G.stats = G.stats or (old and old.stats) or { cache_hits = 0, cache_misses = 0, cache_writes = 0 }

function GMC.enabled()
    return cv_cache_mb:GetFloat() > 0 and file and file.Write ~= nil and file.Exists ~= nil and file.CreateDir ~= nil
end

function GMC.u16(v)
    return char(band(v, 255), band(rshift(v, 8), 255))
end

function GMC.u32(v)
    return char(band(v, 255), band(rshift(v, 8), 255), band(rshift(v, 16), 255), band(rshift(v, 24), 255))
end

function GMC.f32(x)
    if x ~= x or x == math.huge or x == -math.huge or x == 0 then return "\0\0\0\0" end
    local sign = 0
    if x < 0 then sign = 128; x = -x end
    local m, e = frexp(x)
    e = e + 126
    if e <= 0 then return "\0\0\0\0" end
    if e >= 255 then return char(0, 0, 128, sign + 127) end
    m = floor_((m * 2 - 1) * 8388608 + 0.5)
    if m >= 8388608 then m = 0; e = e + 1 end
    local b1 = m % 256
    local b2 = floor_(m / 256) % 256
    local b3 = floor_(m / 65536) + (e % 2) * 128
    local b4 = sign + floor_(e / 2)
    return char(b1, b2, b3, b4)
end

function GMC.key(st, sec)
    if not st.gmc_h1 then
        local sig = tostring(st.path or "") .. "\0" .. tostring(st.fsize or 0) .. "\0" .. (st.hdr23 or "")
        local h1, h2 = 2166136261, 3735928559
        for i = 1, #sig do
            local c = byte(sig, i)
            h1 = (h1 * 131 + c) % 4294967296
            h2 = (h2 * 65599 + c + 17) % 4294967296
        end
        st.gmc_h1, st.gmc_h2 = h1, h2
    end
    return string.format("gmos/%08x%08x_%s.dat", st.gmc_h1, st.gmc_h2, sec), st.gmc_h1, st.gmc_h2
end

function GMC.mat12(M)
    if M.Unpack then
        local a1, a2, a3, a4, b1, b2, b3, b4, c1, c2, c3, c4 = M:Unpack()
        return a1, a2, a3, a4, b1, b2, b3, b4, c1, c2, c3, c4
    end
    local r1, r2, r3 = M[1], M[2], M[3]
    return r1[1], r1[2], r1[3], r1[4], r2[1], r2[2], r2[3], r2[4], r3[1], r3[2], r3[3], r3[4]
end

function GMC.pack_chunk(S, slen, X, Y, Z, NX, NY, NZ, U, V, TX, TY, TZ, TW, hastan, posq, yield)
    local remap, rlist, S2 = {}, {}, {}
    local nV = 0
    for i = 1, slen do
        local vi = S[i]
        local ni = remap[vi]
        if not ni then
            nV = nV + 1; ni = nV
            remap[vi] = ni
            rlist[ni] = vi
        end
        S2[i] = ni
    end
    local minx, miny, minz = math.huge, math.huge, math.huge
    local maxx, maxy, maxz = -math.huge, -math.huge, -math.huge
    local minu, minv, maxu, maxv = math.huge, math.huge, -math.huge, -math.huge
    for i = 1, nV do
        local vi = rlist[i]
        local x, y, z, u, v = X[vi], Y[vi], Z[vi], U[vi], V[vi]
        if x < minx then minx = x end; if x > maxx then maxx = x end
        if y < miny then miny = y end; if y > maxy then maxy = y end
        if z < minz then minz = z end; if z > maxz then maxz = z end
        if u < minu then minu = u end; if u > maxu then maxu = u end
        if v < minv then minv = v end; if v > maxv then maxv = v end
    end
    local base_q = (posq and posq > 0) and posq or (1 / 64)
    local dx, dy, dz = maxx - minx, maxy - miny, maxz - minz
    local maxd = dx > dy and (dx > dz and dx or dz) or (dy > dz and dy or dz)
    local px_s = base_q
    if maxd >= 0 then
        if maxd / (base_q * 0.25) <= 65530 then px_s = base_q * 0.25
        elseif maxd / (base_q * 0.5) <= 65530 then px_s = base_q * 0.5 end
    end
    local pos32 = not (maxd >= 0 and maxd / px_s <= 65530)
    local uv_s = 1 / 4096
    local du, dv = maxu - minu, maxv - minv
    local maxuv = du > dv and du or dv
    local uv32 = not (maxuv >= 0 and maxuv / uv_s <= 65530)
    local vflags = (hastan and 1 or 0) + (pos32 and 2 or 0) + (uv32 and 4 or 0)

    local pf32 = GMC.f32
    local parts = {}
    local np = 1
    parts[1] = GMC.u16(nV) .. GMC.u16(slen) .. char(vflags)
    if not pos32 then
        np = np + 1; parts[np] = pf32(minx) .. pf32(miny) .. pf32(minz) .. pf32(px_s)
    end
    if not uv32 then
        np = np + 1; parts[np] = pf32(minu) .. pf32(minv) .. pf32(uv_s)
    end
    if not pos32 and not uv32 then
        local inv_p, inv_u = 1 / px_s, 1 / uv_s
        if hastan then
            for i = 1, nV do
                local vi = rlist[i]
                local qx = floor_((X[vi] - minx) * inv_p + 0.5)
                local qy = floor_((Y[vi] - miny) * inv_p + 0.5)
                local qz = floor_((Z[vi] - minz) * inv_p + 0.5)
                local ncx, ncy = pack_ubyte4(NX[vi], NY[vi], NZ[vi], 1)
                local qu = floor_((U[vi] - minu) * inv_u + 0.5)
                local qv = floor_((V[vi] - minv) * inv_u + 0.5)
                local tcx, tcy = pack_ubyte4(TX[vi], TY[vi], TZ[vi], TW[vi])
                np = np + 1
                parts[np] = char(
                    band(qx, 255), band(rshift(qx, 8), 255),
                    band(qy, 255), band(rshift(qy, 8), 255),
                    band(qz, 255), band(rshift(qz, 8), 255),
                    ncx, ncy,
                    band(qu, 255), band(rshift(qu, 8), 255),
                    band(qv, 255), band(rshift(qv, 8), 255),
                    tcx, tcy
                )
                if yield and band(i, 4095) == 0 then yield() end
            end
        else
            for i = 1, nV do
                local vi = rlist[i]
                local qx = floor_((X[vi] - minx) * inv_p + 0.5)
                local qy = floor_((Y[vi] - miny) * inv_p + 0.5)
                local qz = floor_((Z[vi] - minz) * inv_p + 0.5)
                local ncx, ncy = pack_ubyte4(NX[vi], NY[vi], NZ[vi], 1)
                local qu = floor_((U[vi] - minu) * inv_u + 0.5)
                local qv = floor_((V[vi] - minv) * inv_u + 0.5)
                np = np + 1
                parts[np] = char(
                    band(qx, 255), band(rshift(qx, 8), 255),
                    band(qy, 255), band(rshift(qy, 8), 255),
                    band(qz, 255), band(rshift(qz, 8), 255),
                    ncx, ncy,
                    band(qu, 255), band(rshift(qu, 8), 255),
                    band(qv, 255), band(rshift(qv, 8), 255)
                )
                if yield and band(i, 4095) == 0 then yield() end
            end
        end
    else
        local inv_p, inv_u = 1 / px_s, 1 / uv_s
        for i = 1, nV do
            local vi = rlist[i]
            local ps
            if pos32 then
                ps = pf32(X[vi]) .. pf32(Y[vi]) .. pf32(Z[vi])
            else
                local qx = floor_((X[vi] - minx) * inv_p + 0.5)
                local qy = floor_((Y[vi] - miny) * inv_p + 0.5)
                local qz = floor_((Z[vi] - minz) * inv_p + 0.5)
                ps = char(band(qx, 255), band(rshift(qx, 8), 255), band(qy, 255), band(rshift(qy, 8), 255),
                          band(qz, 255), band(rshift(qz, 8), 255))
            end
            local ncx, ncy = pack_ubyte4(NX[vi], NY[vi], NZ[vi], 1)
            local us
            if uv32 then
                us = pf32(U[vi]) .. pf32(V[vi])
            else
                local qu = floor_((U[vi] - minu) * inv_u + 0.5)
                local qv = floor_((V[vi] - minv) * inv_u + 0.5)
                us = char(band(qu, 255), band(rshift(qu, 8), 255), band(qv, 255), band(rshift(qv, 8), 255))
            end
            np = np + 1
            if hastan then
                local tcx, tcy = pack_ubyte4(TX[vi], TY[vi], TZ[vi], TW[vi])
                parts[np] = ps .. char(ncx, ncy) .. us .. char(tcx, tcy)
            else
                parts[np] = ps .. char(ncx, ncy) .. us
            end
            if yield and band(i, 4095) == 0 then yield() end
        end
    end
    local i = 1
    while i + 3 <= slen do
        local a, b, c, d = S2[i], S2[i + 1], S2[i + 2], S2[i + 3]
        np = np + 1
        parts[np] = char(
            band(a, 255), band(rshift(a, 8), 255),
            band(b, 255), band(rshift(b, 8), 255),
            band(c, 255), band(rshift(c, 8), 255),
            band(d, 255), band(rshift(d, 8), 255)
        )
        i = i + 4
        if yield and band(i, 16383) == 1 then yield() end
    end
    while i <= slen do
        local a = S2[i]
        np = np + 1; parts[np] = char(band(a, 255), band(rshift(a, 8), 255))
        i = i + 1
    end
    return table.concat(parts)
end

function GMC.evict_lru(keep_path)
    local lim_mb = cv_cache_mb:GetFloat()
    if lim_mb <= 0 or not file.Find or not file.Size or not file.Delete then return end
    local limit = lim_mb * 1048576
    local files = file.Find("gmos/*.dat", "DATA")
    if not files then GMC.bytes = 0; return end
    local total = 0
    local entries = {}
    for i = 1, #files do
        local p = "gmos/" .. files[i]
        local sz = file.Size(p, "DATA") or 0
        if sz > 0 then
            total = total + sz
            local t = file.Time and file.Time(p, "DATA") or 0
            entries[#entries + 1] = { p = p, sz = sz, t = t }
        end
    end
    GMC.bytes = total
    if total <= limit then return end
    table.sort(entries, function(a, b) return a.t < b.t end)
    local target = limit * 0.85
    for i = 1, #entries do
        if total <= target then break end
        local e = entries[i]
        if e.p ~= keep_path then
            file.Delete(e.p)
            total = total - e.sz
        end
    end
    GMC.bytes = total
end

function GMC.flush_one()
    local q = GMC.q
    if #q == 0 or not GMC.enabled() then return false end
    local item = table.remove(q, 1)
    if not GMC.dir_ok then file.CreateDir("gmos"); GMC.dir_ok = true end
    local data = item.data
    local final_p = item.path
    local tmp_p = sub(final_p, 1, #final_p - 4) .. ".tmp.dat"
    if file.Rename then
        file.Write(tmp_p, data)
        if file.Exists(final_p, "DATA") and file.Delete then file.Delete(final_p) end
        if not file.Rename(tmp_p, final_p) then
            file.Write(final_p, data)
            if file.Delete and file.Exists(tmp_p, "DATA") then file.Delete(tmp_p) end
        end
    else
        file.Write(final_p, data)
    end
    G.stats.cache_writes = (G.stats.cache_writes or 0) + 1
    if GMC.bytes < 0 then
        GMC.evict_lru(final_p)
    else
        GMC.bytes = GMC.bytes + #data
        if GMC.bytes > cv_cache_mb:GetFloat() * 1048576 then
            GMC.evict_lru(final_p)
        end
    end
    if collectgarbage then collectgarbage("step", 48) end
    return true
end

function GMC.enqueue(st, sec, info, groups_list, gi_after_main, gi_after_alt)
    if not GMC.enabled() then return end
    local cpath, h1, h2 = GMC.key(st, sec)
    local pu16, pu32, pf32 = GMC.u16, GMC.u32, GMC.f32
    local parts = {}
    local np = 0
    local function put(s) np = np + 1; parts[np] = s end
    put("GMC1\1")
    put(pu32(h1)); put(pu32(h2))
    put(pu32(gi_after_main or 0)); put(pu32(gi_after_alt or 0))
    local il = info.illum
    local ix, iy, iz = 0, 0, 0
    if il then
        if il.Unpack then ix, iy, iz = il:Unpack()
        elseif il.x then ix, iy, iz = il.x, il.y, il.z
        elseif il[1] then ix, iy, iz = il[1], il[2], il[3] end
    end
    put(pf32(ix) .. pf32(iy) .. pf32(iz) .. pf32(info.posq or (1 / 32)))
    put(pu16(st.nbodyparts or info.nbodyparts or 0))
    local ntex = 0
    while info.mats and info.mats[ntex] ~= nil do ntex = ntex + 1 end
    put(pu16(ntex))
    for i = 0, ntex - 1 do put(info.mats[i] .. "\0") end
    local nfam, nref = 0, 0
    while info.skins and info.skins[nfam] ~= nil do nfam = nfam + 1 end
    if nfam > 0 then
        local row0 = info.skins[0]
        while row0[nref] ~= nil do nref = nref + 1 end
    end
    put(pu16(nfam) .. pu16(nref))
    for fam = 0, nfam - 1 do
        local row = info.skins[fam]
        for r = 0, nref - 1 do put(pu16(row[r] or 0)) end
    end
    local valid_g = {}
    for i = 1, #groups_list do
        local g = groups_list[i]
        if g.cap and #g.cap > 0 then valid_g[#valid_g + 1] = g end
    end
    put(pu16(#valid_g))
    for i = 1, #valid_g do
        local g = valid_g[i]
        local ptb_id = g.ptb_id and 1 or 0
        put(pu16(g.b) .. pu16(g.m) .. pu16(g.slot) .. pu16(g.bone)
            .. char(ptb_id, g.hastan and 1 or 0) .. pf32(g.area or 0))
        if ptb_id == 0 then
            local p1, p2, p3, p4, p5, p6, p7, p8, p9, p10, p11, p12 = GMC.mat12(g.ptb)
            put(pf32(p1) .. pf32(p2) .. pf32(p3) .. pf32(p4)
                .. pf32(p5) .. pf32(p6) .. pf32(p7) .. pf32(p8)
                .. pf32(p9) .. pf32(p10) .. pf32(p11) .. pf32(p12))
        end
        local gis = g.gis or {}
        put(pu16(#gis))
        for k = 1, #gis do put(pu16(gis[k])) end
        local cap = g.cap
        put(pu16(#cap))
        for k = 1, #cap do put(cap[k]) end
        g.cap = nil
    end
    local body = table.concat(parts)
    local full = body .. "1CMG" .. pu32(#body + 8)
    if #GMC.q < 128 then
        GMC.q[#GMC.q + 1] = { path = cpath, data = full }
    end
end

function GMC.flush_all()
    while #GMC.q > 0 do
        if not GMC.flush_one() then break end
    end
end

function GMC.try_load(st, sec, target_info, yield)
    if not GMC.enabled() or not st.hdr23 or st.hdr23 == "" then return nil end
    local cpath, want_h1, want_h2 = GMC.key(st, sec)
    if not file.Exists(cpath, "DATA") then
        G.stats.cache_misses = (G.stats.cache_misses or 0) + 1
        return nil
    end
    local blob = file.Read(cpath, "DATA")
    if not blob or #blob < 42 or sub(blob, 1, 5) ~= "GMC1\1"
       or sub(blob, #blob - 7, #blob - 4) ~= "1CMG"
       or v9_u32(blob, #blob - 3) ~= #blob then
        if file.Delete then file.Delete(cpath) end
        G.stats.cache_misses = (G.stats.cache_misses or 0) + 1
        return nil
    end
    local h1, h2 = v9_u32(blob, 6), v9_u32(blob, 10)
    if h1 ~= want_h1 or h2 ~= want_h2 then
        if file.Delete then file.Delete(cpath) end
        G.stats.cache_misses = (G.stats.cache_misses or 0) + 1
        return nil
    end
    local gi_main, gi_alt = v9_u32(blob, 14), v9_u32(blob, 18)
    local pos = 22
    local function u8() local a = byte(blob, pos); pos = pos + 1; return a end
    local function u16() local a, b = byte(blob, pos, pos + 1); pos = pos + 2; return a + b * 256 end
    local function zstr() local e = find(blob, "\0", pos, true); local s = sub(blob, pos, e - 1); pos = e + 1; return s end
    local ix, iy, iz = v9_f32(blob, pos), v9_f32(blob, pos + 4), v9_f32(blob, pos + 8); pos = pos + 12
    local posq = v9_f32(blob, pos); pos = pos + 4
    local nbp = u16()
    local ntex = u16()
    local raw_mats = {}
    for i = 0, ntex - 1 do raw_mats[i] = zstr() end
    local nfam, nref = u16(), u16()
    local skins = {}
    for fam = 0, nfam - 1 do
        local row = {}
        for r = 0, nref - 1 do row[r] = u16() end
        skins[fam] = row
    end
    local info = target_info or {
        illum = Vector(ix, iy, iz), posq = posq, mats = raw_mats, skins = skins,
        groups = {}, groups_by_gi = {},
    }
    if not st.mats then st.mats = V9.resolve_mats(raw_mats, yield) end
    if not GMC.id_mat then
        GMC.id_mat = Matrix({ { 1, 0, 0, 0 }, { 0, 1, 0, 0 }, { 0, 0, 1, 0 }, { 0, 0, 0, 1 } })
    end
    local CS_X, CS_Y, CS_Z = GMC.X, GMC.Y, GMC.Z
    local CS_NX, CS_NY, CS_NZ = GMC.NX, GMC.NY, GMC.NZ
    local CS_U, CS_V = GMC.U, GMC.V
    local CS_TX, CS_TY, CS_TZ, CS_TW = GMC.TX, GMC.TY, GMC.TZ, GMC.TW
    local CS_S = GMC.S
    local groups_out = info.groups
    local groups_by_gi = info.groups_by_gi
    local ng = u16()
    for _ = 1, ng do
        local b, m, slot, bone = u16(), u16(), u16(), u16()
        local ptb_id = (u8() ~= 0)
        local g_hastan = (u8() ~= 0)
        local area = v9_f32(blob, pos); pos = pos + 4
        local ptb
        if ptb_id then
            ptb = GMC.id_mat
        else
            local p1, p2, p3, p4 = v9_f32(blob, pos), v9_f32(blob, pos + 4), v9_f32(blob, pos + 8), v9_f32(blob, pos + 12)
            local p5, p6, p7, p8 = v9_f32(blob, pos + 16), v9_f32(blob, pos + 20), v9_f32(blob, pos + 24), v9_f32(blob, pos + 28)
            local p9, p10, p11, p12 = v9_f32(blob, pos + 32), v9_f32(blob, pos + 36), v9_f32(blob, pos + 40), v9_f32(blob, pos + 44)
            pos = pos + 48
            ptb = Matrix({ { p1, p2, p3, p4 }, { p5, p6, p7, p8 }, { p9, p10, p11, p12 }, { 0, 0, 0, 1 } })
        end
        local ngis = u16()
        local gis = {}
        for k = 1, ngis do gis[k] = u16() end
        local nch = u16()
        local chunks = {}
        for c = 1, nch do
            local nV, slen, vflags = u16(), u16(), u8()
            local hastan = band(vflags, 1) ~= 0
            local pos32 = band(vflags, 2) ~= 0
            local uv32 = band(vflags, 4) ~= 0
            local minx, miny, minz, px_s, minu, minv, uv_s
            if not pos32 then
                minx, miny, minz, px_s = v9_f32(blob, pos), v9_f32(blob, pos + 4), v9_f32(blob, pos + 8), v9_f32(blob, pos + 12)
                pos = pos + 16
            end
            if not uv32 then
                minu, minv, uv_s = v9_f32(blob, pos), v9_f32(blob, pos + 4), v9_f32(blob, pos + 8)
                pos = pos + 12
            end
            if not pos32 and not uv32 then
                if hastan then
                    for i = 1, nV do
                        local x0, x1 = byte(blob, pos), byte(blob, pos + 1)
                        local y0, y1 = byte(blob, pos + 2), byte(blob, pos + 3)
                        local z0, z1 = byte(blob, pos + 4), byte(blob, pos + 5)
                        local ncx, ncy = byte(blob, pos + 6), byte(blob, pos + 7)
                        local u0, u1 = byte(blob, pos + 8), byte(blob, pos + 9)
                        local v0, v1 = byte(blob, pos + 10), byte(blob, pos + 11)
                        local tcx, tcy = byte(blob, pos + 12), byte(blob, pos + 13)
                        pos = pos + 14
                        CS_X[i] = minx + (x0 + x1 * 256) * px_s
                        CS_Y[i] = miny + (y0 + y1 * 256) * px_s
                        CS_Z[i] = minz + (z0 + z1 * 256) * px_s
                        CS_NX[i], CS_NY[i], CS_NZ[i] = unpack_code(ncx, ncy)
                        CS_U[i] = minu + (u0 + u1 * 256) * uv_s
                        CS_V[i] = minv + (v0 + v1 * 256) * uv_s
                        CS_TX[i], CS_TY[i], CS_TZ[i], CS_TW[i] = unpack_code(tcx, tcy)
                        if yield and band(i, 4095) == 0 then yield() end
                    end
                else
                    for i = 1, nV do
                        local x0, x1 = byte(blob, pos), byte(blob, pos + 1)
                        local y0, y1 = byte(blob, pos + 2), byte(blob, pos + 3)
                        local z0, z1 = byte(blob, pos + 4), byte(blob, pos + 5)
                        local ncx, ncy = byte(blob, pos + 6), byte(blob, pos + 7)
                        local u0, u1 = byte(blob, pos + 8), byte(blob, pos + 9)
                        local v0, v1 = byte(blob, pos + 10), byte(blob, pos + 11)
                        pos = pos + 12
                        CS_X[i] = minx + (x0 + x1 * 256) * px_s
                        CS_Y[i] = miny + (y0 + y1 * 256) * px_s
                        CS_Z[i] = minz + (z0 + z1 * 256) * px_s
                        CS_NX[i], CS_NY[i], CS_NZ[i] = unpack_code(ncx, ncy)
                        CS_U[i] = minu + (u0 + u1 * 256) * uv_s
                        CS_V[i] = minv + (v0 + v1 * 256) * uv_s
                        if yield and band(i, 4095) == 0 then yield() end
                    end
                end
            else
                for i = 1, nV do
                    if pos32 then
                        CS_X[i], CS_Y[i], CS_Z[i] = v9_f32(blob, pos), v9_f32(blob, pos + 4), v9_f32(blob, pos + 8)
                        pos = pos + 12
                    else
                        CS_X[i] = minx + (byte(blob, pos) + byte(blob, pos + 1) * 256) * px_s
                        CS_Y[i] = miny + (byte(blob, pos + 2) + byte(blob, pos + 3) * 256) * px_s
                        CS_Z[i] = minz + (byte(blob, pos + 4) + byte(blob, pos + 5) * 256) * px_s
                        pos = pos + 6
                    end
                    CS_NX[i], CS_NY[i], CS_NZ[i] = unpack_code(byte(blob, pos), byte(blob, pos + 1))
                    pos = pos + 2
                    if uv32 then
                        CS_U[i], CS_V[i] = v9_f32(blob, pos), v9_f32(blob, pos + 4)
                        pos = pos + 8
                    else
                        CS_U[i] = minu + (byte(blob, pos) + byte(blob, pos + 1) * 256) * uv_s
                        CS_V[i] = minv + (byte(blob, pos + 2) + byte(blob, pos + 3) * 256) * uv_s
                        pos = pos + 4
                    end
                    if hastan then
                        CS_TX[i], CS_TY[i], CS_TZ[i], CS_TW[i] = unpack_code(byte(blob, pos), byte(blob, pos + 1))
                        pos = pos + 2
                    end
                    if yield and band(i, 4095) == 0 then yield() end
                end
            end
            for i = 1, slen do
                CS_S[i] = byte(blob, pos) + byte(blob, pos + 1) * 256
                pos = pos + 2
            end
            if yield then yield() end
            local obj = Mesh()
            mesh.Begin(obj, MATERIAL_TRIANGLE_STRIP, slen - 2)
            emit(CS_S, 1, slen, CS_X, CS_Y, CS_Z, CS_NX, CS_NY, CS_NZ, CS_U, CS_V, CS_TX, CS_TY, CS_TZ, CS_TW, hastan)
            mesh.End()
            chunks[c] = obj
            if yield then yield() end
        end
        local gr = {
            b = b, m = m, slot = slot, bone = bone, ptb = ptb, ptb_id = ptb_id,
            hastan = g_hastan, chunks = chunks, area = area, gis = gis, gi = gis[1],
        }
        groups_out[#groups_out + 1] = gr
        for k = 1, #gis do groups_by_gi[gis[k]] = gr end
    end
    G.stats.cache_hits = (G.stats.cache_hits or 0) + 1
    return info, nbp, gi_main, gi_alt
end

-- Streaming draw-call batcher: merges all refs/mirrors/wheel spokes sharing (b, m, slot, bone)
-- into MATERIAL_TRIANGLE_STRIP IMeshes (capped at min(MAX_STRIP, EMIT_MAX_STRIP) to prevent upload spikes!).
local function v9_flush_bk(bk, yield)
    local slen = bk.slen
    if slen >= 3 then
        if yield then yield() end
        local obj = Mesh()
        mesh.Begin(obj, MATERIAL_TRIANGLE_STRIP, slen - 2)
        emit(bk.S, 1, slen, bk.BX, bk.BY, bk.BZ, bk.BNX, bk.BNY, bk.BNZ,
             bk.BU, bk.BV, bk.BTX, bk.BTY, bk.BTZ, bk.BTW, bk.hastan)
        mesh.End()
        local ch = bk.chunks
        ch[#ch + 1] = obj
        if bk.cap then
            bk.cap[#bk.cap + 1] = GMC.pack_chunk(bk.S, slen, bk.BX, bk.BY, bk.BZ, bk.BNX, bk.BNY, bk.BNZ,
                                                 bk.BU, bk.BV, bk.BTX, bk.BTY, bk.BTZ, bk.BTW, bk.hastan, bk.posq, yield)
        end
        if yield then yield() end
    end
    bk.slen = 0
end

local function v9_release_bk(bk)
    bk.S, bk.BX, bk.BY, bk.BZ, bk.BNX, bk.BNY, bk.BNZ = nil, nil, nil, nil, nil, nil, nil
    bk.BU, bk.BV, bk.BTX, bk.BTY, bk.BTZ, bk.BTW = nil, nil, nil, nil, nil, nil
end

function V9.batch_append(bk, nT, nV, VC0, VC1, VC2, VX, VY, VZ, VNX, VNY, VNZ, VU, VV, VTX, VTY, VTZ, VTW, hastan, flip_wind, yield)
    if nT <= 0 then return end
    local S = bk.S
    local max_s = MAX_STRIP < EMIT_MAX_STRIP and MAX_STRIP or EMIT_MAX_STRIP
    -- Fast path: single-piece bucket (zero vertex copy, emit directly from VX..VW!)
    if bk.slen == 0 and bk.rem == 1 then
        local slen = 0
        local ch = bk.chunks
        for ti = 1, nT do
            if slen + 6 > max_s then
                if yield then yield() end
                local obj = Mesh()
                mesh.Begin(obj, MATERIAL_TRIANGLE_STRIP, slen - 2)
                emit(S, 1, slen, VX, VY, VZ, VNX, VNY, VNZ, VU, VV, VTX, VTY, VTZ, VTW, hastan)
                mesh.End()
                ch[#ch + 1] = obj
                if bk.cap then
                    bk.cap[#bk.cap + 1] = GMC.pack_chunk(S, slen, VX, VY, VZ, VNX, VNY, VNZ, VU, VV, VTX, VTY, VTZ, VTW, hastan, bk.posq, yield)
                end
                if yield then yield() end
                slen = 0
            elseif yield and band(ti, 2047) == 0 then
                yield()
            end
            local a, b, c
            if flip_wind then a, b, c = VC0[ti], VC2[ti], VC1[ti]
            else a, b, c = VC0[ti], VC1[ti], VC2[ti] end
            if slen == 0 then
                if ti < nT then
                    local na, nb, nc
                    if flip_wind then na, nb, nc = VC0[ti + 1], VC2[ti + 1], VC1[ti + 1]
                    else na, nb, nc = VC0[ti + 1], VC1[ti + 1], VC2[ti + 1] end
                    if (b == na and a == nb) or (b == nb and a == nc) or (b == nc and a == na) then
                        a, b, c = c, a, b
                    elseif (a == na and c == nb) or (a == nb and c == nc) or (a == nc and c == na) then
                        a, b, c = b, c, a
                    end
                end
                S[1], S[2], S[3] = a, b, c
                slen = 3
            else
                local p, u, v = S[slen - 2], S[slen - 1], S[slen]
                local odd = (band(slen, 1) == 1)
                local w = 0
                if odd then
                    if a == v and b == u then w = c
                    elseif b == v and c == u then w = a
                    elseif c == v and a == u then w = b end
                else
                    if a == u and b == v then w = c
                    elseif b == u and c == v then w = a
                    elseif c == u and a == v then w = b end
                end
                if w ~= 0 then
                    slen = slen + 1; S[slen] = w
                else
                    local fw = 0
                    if odd then
                        if a == p and b == v then fw = c
                        elseif b == p and c == v then fw = a
                        elseif c == p and a == v then fw = b end
                    else
                        if a == v and b == p then fw = c
                        elseif b == v and c == p then fw = a
                        elseif c == v and a == p then fw = b end
                    end
                    if fw ~= 0 then
                        S[slen + 1], S[slen + 2], S[slen + 3] = v, p, fw
                        slen = slen + 3
                    else
                        if odd then
                            S[slen + 1], S[slen + 2], S[slen + 3], S[slen + 4], S[slen + 5] = v, b, b, a, c
                        else
                            S[slen + 1], S[slen + 2], S[slen + 3], S[slen + 4], S[slen + 5] = v, a, a, b, c
                        end
                        slen = slen + 5
                    end
                end
            end
        end
        if slen >= 3 then
            if yield then yield() end
            local obj = Mesh()
            mesh.Begin(obj, MATERIAL_TRIANGLE_STRIP, slen - 2)
            emit(S, 1, slen, VX, VY, VZ, VNX, VNY, VNZ, VU, VV, VTX, VTY, VTZ, VTW, hastan)
            mesh.End()
            ch[#ch + 1] = obj
            if bk.cap then
                bk.cap[#bk.cap + 1] = GMC.pack_chunk(S, slen, VX, VY, VZ, VNX, VNY, VNZ, VU, VV, VTX, VTY, VTZ, VTW, hastan, bk.posq, yield)
            end
            if yield then yield() end
        end
        bk.slen = 0
        return
    end

    if bk.slen > 0 and bk.hastan ~= hastan then
        v9_flush_bk(bk, yield)
    end
    bk.hastan = hastan
    local BX, BY, BZ = bk.BX, bk.BY, bk.BZ
    local BNX, BNY, BNZ = bk.BNX, bk.BNY, bk.BNZ
    local BU, BV = bk.BU, bk.BV
    local BTX, BTY, BTZ, BTW = bk.BTX, bk.BTY, bk.BTZ, bk.BTW
    if hastan and not BTX then
        BTX, BTY, BTZ, BTW = {}, {}, {}, {}
        bk.BTX, bk.BTY, bk.BTZ, bk.BTW = BTX, BTY, BTZ, BTW
    end
    local base = bk.nv
    for i = 1, nV do
        local j = base + i
        BX[j], BY[j], BZ[j] = VX[i], VY[i], VZ[i]
        BNX[j], BNY[j], BNZ[j] = VNX[i], VNY[i], VNZ[i]
        BU[j], BV[j] = VU[i], VV[i]
    end
    if hastan then
        for i = 1, nV do
            local j = base + i
            BTX[j], BTY[j], BTZ[j], BTW[j] = VTX[i], VTY[i], VTZ[i], VTW[i]
        end
    end
    bk.nv = base + nV

    local slen = bk.slen
    for ti = 1, nT do
        if slen + 6 > max_s then
            bk.slen = slen
            v9_flush_bk(bk, yield)
            slen = 0
        elseif yield and band(ti, 2047) == 0 then
            yield()
        end
        local ra, rb, rc
        if flip_wind then ra, rb, rc = VC0[ti], VC2[ti], VC1[ti]
        else ra, rb, rc = VC0[ti], VC1[ti], VC2[ti] end

        if slen == 0 and ti < nT then
            local na, nb, nc
            if flip_wind then na, nb, nc = VC0[ti + 1], VC2[ti + 1], VC1[ti + 1]
            else na, nb, nc = VC0[ti + 1], VC1[ti + 1], VC2[ti + 1] end
            if (rb == na and ra == nb) or (rb == nb and ra == nc) or (rb == nc and ra == na) then
                ra, rb, rc = rc, ra, rb
            elseif (ra == na and rc == nb) or (ra == nb and rc == nc) or (ra == nc and rc == na) then
                ra, rb, rc = rb, rc, ra
            end
        end

        local a, b, c = ra + base, rb + base, rc + base
        if slen == 0 then
            S[1], S[2], S[3] = a, b, c
            slen = 3
        else
            local p, u, v = S[slen - 2], S[slen - 1], S[slen]
            local odd = (band(slen, 1) == 1)
            local w = 0
            if odd then
                if a == v and b == u then w = c
                elseif b == v and c == u then w = a
                elseif c == v and a == u then w = b end
            else
                if a == u and b == v then w = c
                elseif b == u and c == v then w = a
                elseif c == u and a == v then w = b end
            end
            if w ~= 0 then
                slen = slen + 1; S[slen] = w
            else
                local fw = 0
                if odd then
                    if a == p and b == v then fw = c
                    elseif b == p and c == v then fw = a
                    elseif c == p and a == v then fw = b end
                else
                    if a == v and b == p then fw = c
                    elseif b == v and c == p then fw = a
                    elseif c == v and a == p then fw = b end
                end
                if fw ~= 0 then
                    S[slen + 1], S[slen + 2], S[slen + 3] = v, p, fw
                    slen = slen + 3
                else
                    if odd then
                        S[slen + 1], S[slen + 2], S[slen + 3], S[slen + 4], S[slen + 5] = v, b, b, a, c
                    else
                        S[slen + 1], S[slen + 2], S[slen + 3], S[slen + 4], S[slen + 5] = v, a, a, b, c
                    end
                    slen = slen + 5
                end
            end
        end
    end
    bk.slen = slen
end

local function v9_read_mat4(blob, pos)
    local p1, p2, p3, p4 = v9_f32(blob, pos), v9_f32(blob, pos + 4), v9_f32(blob, pos + 8), v9_f32(blob, pos + 12)
    local p5, p6, p7, p8 = v9_f32(blob, pos + 16), v9_f32(blob, pos + 20), v9_f32(blob, pos + 24), v9_f32(blob, pos + 28)
    local p9, p10, p11, p12 = v9_f32(blob, pos + 32), v9_f32(blob, pos + 36), v9_f32(blob, pos + 40), v9_f32(blob, pos + 44)
    local is_id = (abs_(p1 - 1) < 1e-4 and abs_(p6 - 1) < 1e-4 and abs_(p11 - 1) < 1e-4
                   and abs_(p2) < 1e-4 and abs_(p3) < 1e-4 and abs_(p4) < 1e-4
                   and abs_(p5) < 1e-4 and abs_(p7) < 1e-4 and abs_(p8) < 1e-4
                   and abs_(p9) < 1e-4 and abs_(p10) < 1e-4 and abs_(p12) < 1e-4)
    local M = Matrix({ { p1, p2, p3, p4 }, { p5, p6, p7, p8 }, { p9, p10, p11, p12 }, { 0, 0, 0, 1 } })
    return M, is_id, pos + 48
end

function V9.read_inst_ext(blob, pos, ikind, is_def)
    local function u8() local a = byte(blob, pos); pos = pos + 1; return a end
    local function i8() local a = byte(blob, pos); pos = pos + 1; return a >= 128 and a - 256 or a end
    local function u16() local a, b = byte(blob, pos, pos + 1); pos = pos + 2; return a + b * 256 end
    local ext = {}
    if ikind == 1 then
        ext.m_ax = u8(); ext.m_c = v9_f32(blob, pos); pos = pos + 4
        if not is_def then ext.m_rb = u16() end
        ext.m_su = i8(); ext.m_sv = i8()
        ext.m_tu = v9_f32(blob, pos); pos = pos + 4
        ext.m_tv = v9_f32(blob, pos); pos = pos + 4
        if not is_def then
            ext.m_ptb, ext.m_ptb_id, pos = v9_read_mat4(blob, pos)
        end
    elseif ikind == 2 then
        ext.r_ax = u8(); ext.r_N = u8()
        ext.r_cx = v9_f32(blob, pos); pos = pos + 4
        ext.r_cy = v9_f32(blob, pos); pos = pos + 4
        ext.r_cz = v9_f32(blob, pos); pos = pos + 4
        ext.r_uv_rot = u8()
        if ext.r_uv_rot ~= 0 then
            ext.r_uc = v9_f32(blob, pos); pos = pos + 4
            ext.r_vc = v9_f32(blob, pos); pos = pos + 4
            ext.r_usign = i8()
        end
    end
    return ext, pos
end

function V9.read_chunk_streams(blob, pos, metas, yield)
    local tot_op, tot_ex, tot_P, tot_F, tot_UF, tot_nb, tot_ub = 0, 0, 0, 0, 0, 0, 0
    for i = 1, #metas do
        local g = metas[i]
        tot_op = tot_op + g.nop; tot_ex = tot_ex + g.nex; tot_P = tot_P + g.nP
        tot_F = tot_F + g.nF; tot_UF = tot_UF + g.nUF; tot_nb = tot_nb + g.nnb; tot_ub = tot_ub + g.nub
    end
    local st = {}
    st.op_base = pos - 1; pos = pos + tot_op
    st.ex_all, pos = V9.read_compact(blob, pos, tot_ex, false, yield)
    st.px_all, pos = V9.read_compact(blob, pos, tot_P, true, yield)
    st.py_all, pos = V9.read_compact(blob, pos, tot_P, true, yield)
    st.pz_all, pos = V9.read_compact(blob, pos, tot_P, true, yield)
    st.nb_base = pos - 1; pos = pos + floor((tot_nb + 7) / 8)
    st.nrx_all, pos = V9.read_compact(blob, pos, tot_F, true, yield)
    st.nry_all, pos = V9.read_compact(blob, pos, tot_F, true, yield)
    st.ub_base = pos - 1; pos = pos + floor((tot_ub + 7) / 8)
    st.uru_all, pos = V9.read_compact(blob, pos, tot_UF, true, yield)
    st.urv_all, pos = V9.read_compact(blob, pos, tot_UF, true, yield)
    return st, pos
end

function V9.decode_one_chunk(blob, streams, cur, g, pos_q, yield)
    if g.nT == 0 then
        return { nT = 0, nV = 0, area = 0, flags = g.flags, ikind = g.ikind, ext = g.ext }
    end
    local hastan = band(g.flags, 1) ~= 0
    local uv_free = band(g.flags, 2) ~= 0
    local norm_mode = band(rshift(g.flags, 2), 3)
    local T0, T1, T2, PX, PY, PZ, pe, pcb, pca, pco, d_head, d_next, d_to, d_ti, d_k =
        V9.decode_conn_pos(blob, streams.op_base, cur, g.nop, g.nP, pos_q, streams.ex_all,
                           streams.px_all, streams.py_all, streams.pz_all, yield)
    local fid_of_c, n_fid, fnx_d, fny_d, fnz_d, par_u, area =
        V9.decode_edges_nrm(blob, streams.nb_base, streams.ub_base, cur, g.nT, g.nP, T0, T1, T2, PX, PY, PZ,
                            d_head, d_next, d_to, d_ti, d_k, norm_mode, uv_free, streams.nrx_all, streams.nry_all, yield)
    local uid_of_c, uv_uf, uv_vf =
        V9.decode_uvs(cur, g.nT, T0, T1, T2, PX, PY, PZ, pe, pcb, pca, pco, par_u, uv_free, g.uv_q,
                      streams.uru_all, streams.urv_all, yield)
    local FTX, FTY, FTZ, FTW
    if hastan then
        FTX, FTY, FTZ, FTW = V9.build_tangents(g.nT, T0, T1, T2, PX, PY, PZ, uv_free, uid_of_c, uv_uf, uv_vf,
                                               fid_of_c, n_fid, fnx_d, fny_d, fnz_d, yield)
    end
    local V = V9.weld_verts(g.nT, g.nP, T0, T1, T2, PX, PY, PZ, fid_of_c, fnx_d, fny_d, fnz_d,
                            FTX, FTY, FTZ, FTW, uv_free, uid_of_c, uv_uf, uv_vf, hastan, yield)
    V.area = area; V.flags = g.flags; V.ikind = g.ikind; V.ext = g.ext
    return V
end

function V9.decode_def_blob(def_blob, yield, geo_only)
    if not def_blob or #def_blob == 0 then return {} end
    local pos = 1
    local function u8() local a = byte(def_blob, pos); pos = pos + 1; return a end
    local function u32() local v = v9_u32(def_blob, pos); pos = pos + 4; return v end
    local pos_q = v9_f32(def_blob, pos); pos = pos + 4
    local n_defs = u32()
    local metas = {}
    for i = 1, n_defs do
        local g = { flags = u8(), uv_q = v9_f32(def_blob, pos) }; pos = pos + 4
        g.nT, g.nP, g.nF, g.nUF = u32(), u32(), u32(), u32()
        g.nop, g.nex, g.nnb, g.nub = u32(), u32(), u32(), u32()
        g.ikind = band(rshift(g.flags, 4), 3)
        g.ext, pos = V9.read_inst_ext(def_blob, pos, g.ikind, true)
        metas[i] = g
    end
    local streams = V9.read_chunk_streams(def_blob, pos, metas, yield)
    local cur = { op = 0, ex = 0, p = 0, f = 0, uf = 0, nb = 0, ub = 0 }
    local defs = {}
    for i = 1, n_defs do
        local g = metas[i]
        if geo_only then
            if g.nT > 0 then
                local T0, T1, T2, PX, PY, PZ = V9.decode_conn_pos(
                    def_blob, streams.op_base, cur, g.nop, g.nP, pos_q, streams.ex_all,
                    streams.px_all, streams.py_all, streams.pz_all, yield)
                defs[i - 1] = { nT = g.nT, nP = g.nP, T0 = T0, T1 = T1, T2 = T2, PX = PX, PY = PY, PZ = PZ,
                                ikind = g.ikind, ext = g.ext }
            else
                defs[i - 1] = { nT = 0, nP = 0, ikind = g.ikind, ext = g.ext }
            end
        else
            defs[i - 1] = V9.decode_one_chunk(def_blob, streams, cur, g, pos_q, yield)
        end
        if yield then yield() end
    end
    return defs
end

local function v9_cache_defs(path, defs)
    local dc = G.def_cache
    dc[path] = { defs = defs, last_use = RealTime() }
    local n, oldest_k, oldest_t = 0, nil, math.huge
    for k, entry in pairs(dc) do
        n = n + 1
        local t = entry.last_use or 0
        if k ~= path and t < oldest_t then oldest_t, oldest_k = t, k end
    end
    while n > 2 and oldest_k do
        dc[oldest_k] = nil
        n = n - 1
        oldest_k, oldest_t = nil, math.huge
        for k, entry in pairs(dc) do
            local t = entry.last_use or 0
            if k ~= path and t < oldest_t then oldest_t, oldest_k = t, k end
        end
    end
end

function V9.load_ext_defs(ext_path, yield, geo_only)
    if not geo_only then
        local cached = G.def_cache[ext_path]
        if cached then cached.last_use = RealTime(); return cached.defs end
    end
    local raw = file.Read(ext_path, "GAME")
    local ver = raw and stream_version(raw)
    if ver ~= 9 and ver ~= 10 then error("missing ext def stream " .. tostring(ext_path)) end
    local def_blob
    if ver == 10 then
        local def_off = V9.read_v10_offsets(raw)
        def_blob = def_off > 0 and V9.read_parts(raw, def_off + 1, ext_path, yield) or ""
    else
        def_blob = V9.read_parts(raw, 6, ext_path, yield)
    end
    raw = nil
    local defs = V9.decode_def_blob(def_blob, yield, geo_only)
    if not geo_only then
        v9_cache_defs(ext_path, defs)
    end
    return defs
end

local cos_, sin_, pi_ = math.cos, math.sin, math.pi

local function v9_get_bucket(buckets, groups_out, groups_by_gi, b, m, slot, bone, ptb, ptb_id, hastan, rem_counts, cap_on, posq)
    local key = b .. ":" .. m .. ":" .. slot .. ":" .. bone
    local bk = buckets[key]
    if not bk then
        bk = {
            key = key, b = b, m = m, slot = slot, bone = bone, ptb = ptb, ptb_id = ptb_id,
            hastan = hastan, chunks = {}, area = 0, gis = {}, rem = rem_counts[key] or 1,
            S = {}, slen = 0, nv = 0, posq = posq, cap = cap_on and {} or nil,
            BX = {}, BY = {}, BZ = {}, BNX = {}, BNY = {}, BNZ = {}, BU = {}, BV = {},
        }
        buckets[key] = bk
        groups_out[#groups_out + 1] = bk
    end
    return bk
end

local function v9_touch_bucket_done(buckets, bk, gi, area, groups_by_gi, yield)
    bk.area = bk.area + area
    if gi then
        local gis = bk.gis
        gis[#gis + 1] = gi
        if not bk.gi then bk.gi = gi end
        groups_by_gi[gi] = bk
    end
    bk.rem = bk.rem - 1
    if bk.rem <= 0 then
        v9_flush_bk(bk, yield)
        v9_release_bk(bk)
        buckets[bk.key] = nil
    end
end

function V9.expand_into_buckets(buckets, groups_out, groups_by_gi, rem_counts, V,
                                b, m, slot, bone, ptb, ptb_id, hastan_ov, ox, oy, oz, gi_base, yield, cap_on, posq)
    if not V or V.nT <= 0 then return end
    local nV, nT = V.nV, V.nT
    local hastan = (hastan_ov ~= nil) and hastan_ov or (band(V.flags, 1) ~= 0)
    if hastan and not V.VTX then hastan = false end
    local uv_free = band(V.flags, 2) ~= 0
    local VX, VY, VZ = V.VX, V.VY, V.VZ
    if ox ~= 0 or oy ~= 0 or oz ~= 0 then
        local SX, SY, SZ = {}, {}, {}
        for i = 1, nV do SX[i], SY[i], SZ[i] = VX[i] + ox, VY[i] + oy, VZ[i] + oz end
        VX, VY, VZ = SX, SY, SZ
    end
    local VNX, VNY, VNZ = V.VNX, V.VNY, V.VNZ
    local VU, VV = V.VU, V.VV
    local VTX, VTY, VTZ, VTW = V.VTX, V.VTY, V.VTZ, V.VTW

    local bk0 = v9_get_bucket(buckets, groups_out, groups_by_gi, b, m, slot, bone, ptb, ptb_id, hastan, rem_counts, cap_on, posq)
    V9.batch_append(bk0, nT, nV, V.VC0, V.VC1, V.VC2, VX, VY, VZ, VNX, VNY, VNZ, VU, VV, VTX, VTY, VTZ, VTW, hastan, false, yield)
    v9_touch_bucket_done(buckets, bk0, gi_base, V.area, groups_by_gi, yield)

    local ikind, ext = V.ikind, V.ext
    if ikind == 1 then
        local ax = ext.m_ax
        local c_val = ext.m_c + (ax == 0 and ox or (ax == 1 and oy or oz))
        local c2 = 2 * c_val
        local MX, MY, MZ = VX, VY, VZ
        local MNX, MNY, MNZ = VNX, VNY, VNZ
        if ax == 0 then
            MX, MNX = {}, {}
            for i = 1, nV do MX[i] = c2 - VX[i]; MNX[i] = -VNX[i] end
        elseif ax == 1 then
            MY, MNY = {}, {}
            for i = 1, nV do MY[i] = c2 - VY[i]; MNY[i] = -VNY[i] end
        else
            MZ, MNZ = {}, {}
            for i = 1, nV do MZ[i] = c2 - VZ[i]; MNZ[i] = -VNZ[i] end
        end
        local su, sv, tu, tv = ext.m_su, ext.m_sv, ext.m_tu, ext.m_tv
        local MU, MV = VU, VV
        if not uv_free and (su ~= 1 or sv ~= 1 or tu ~= 0 or tv ~= 0) then
            MU, MV = {}, {}
            for i = 1, nV do MU[i] = su * VU[i] + tu; MV[i] = sv * VV[i] + tv end
        end
        local MTX, MTY, MTZ, MTW = VTX, VTY, VTZ, VTW
        if hastan then
            MTX, MTY, MTZ, MTW = {}, {}, {}, {}
            local sx = (ax == 0 and -su or su)
            local sy = (ax == 1 and -su or su)
            local sz = (ax == 2 and -su or su)
            local sw = -su * sv
            for i = 1, nV do
                MTX[i], MTY[i], MTZ[i], MTW[i] = VTX[i] * sx, VTY[i] * sy, VTZ[i] * sz, VTW[i] * sw
            end
        end
        local rb = ext.m_rb or bone
        local mptb = ext.m_ptb or ptb
        local mptb_id = (ext.m_ptb ~= nil) and ext.m_ptb_id or ptb_id
        local bkM = v9_get_bucket(buckets, groups_out, groups_by_gi, b, m, slot, rb, mptb, mptb_id, hastan, rem_counts, cap_on, posq)
        V9.batch_append(bkM, nT, nV, V.VC0, V.VC1, V.VC2, MX, MY, MZ, MNX, MNY, MNZ, MU, MV, MTX, MTY, MTZ, MTW, hastan, true, yield)
        v9_touch_bucket_done(buckets, bkM, gi_base and (gi_base + 1), V.area, groups_by_gi, yield)
    elseif ikind == 2 then
        local ax, Nfold = ext.r_ax, ext.r_N
        local cx0, cy0, cz0 = ext.r_cx + ox, ext.r_cy + oy, ext.r_cz + oz
        local uv_rot = (ext.r_uv_rot or 0) ~= 0 and not uv_free
        local uc, vc, usign = ext.r_uc or 0, ext.r_vc or 0, ext.r_usign or 1
        for step = 1, Nfold - 1 do
            local ang = 2 * pi_ * step / Nfold
            local ca, sa = cos_(ang), sin_(ang)
            local RX, RY, RZ, RNX, RNY, RNZ = {}, {}, {}, {}, {}, {}
            local RTX, RTY, RTZ = VTX, VTY, VTZ
            if hastan then RTX, RTY, RTZ = {}, {}, {} end
            local RU, RV = VU, VV
            local cua, sua
            if uv_rot then
                RU, RV = {}, {}
                local ua = usign * ang
                cua, sua = cos_(ua), sin_(ua)
                for i = 1, nV do
                    local du, dv = VU[i] - uc, VV[i] - vc
                    RU[i] = uc + cua * du - sua * dv
                    RV[i] = vc + sua * du + cua * dv
                end
            end
            for i = 1, nV do
                local px, py, pz = VX[i], VY[i], VZ[i]
                local nx, ny, nz = VNX[i], VNY[i], VNZ[i]
                local tx, ty, tz
                if hastan then
                    tx, ty, tz = VTX[i], VTY[i], VTZ[i]
                    if uv_rot then
                        local w = VTW[i]
                        local bx = (ny * tz - nz * ty) * w
                        local by = (nz * tx - nx * tz) * w
                        local bz = (nx * ty - ny * tx) * w
                        tx, ty, tz = cua * tx - sua * bx, cua * ty - sua * by, cua * tz - sua * bz
                    end
                end
                if ax == 0 then
                    local dy, dz = py - cy0, pz - cz0
                    RX[i], RY[i], RZ[i] = px, cy0 + ca * dy - sa * dz, cz0 + sa * dy + ca * dz
                    RNX[i], RNY[i], RNZ[i] = nx, ca * ny - sa * nz, sa * ny + ca * nz
                    if hastan then RTX[i], RTY[i], RTZ[i] = tx, ca * ty - sa * tz, sa * ty + ca * tz end
                elseif ax == 1 then
                    local dx, dz = px - cx0, pz - cz0
                    RX[i], RY[i], RZ[i] = cx0 + ca * dx - sa * dz, py, cz0 + sa * dx + ca * dz
                    RNX[i], RNY[i], RNZ[i] = ca * nx - sa * nz, ny, sa * nx + ca * nz
                    if hastan then RTX[i], RTY[i], RTZ[i] = ca * tx - sa * tz, ty, sa * tx + ca * tz end
                else
                    local dx, dy = px - cx0, py - cy0
                    RX[i], RY[i], RZ[i] = cx0 + ca * dx - sa * dy, cy0 + sa * dx + ca * dy, pz
                    RNX[i], RNY[i], RNZ[i] = ca * nx - sa * ny, sa * nx + ca * ny, nz
                    if hastan then RTX[i], RTY[i], RTZ[i] = ca * tx - sa * ty, sa * tx + ca * ty, tz end
                end
            end
            local bkR = v9_get_bucket(buckets, groups_out, groups_by_gi, b, m, slot, bone, ptb, ptb_id, hastan, rem_counts, cap_on, posq)
            V9.batch_append(bkR, nT, nV, V.VC0, V.VC1, V.VC2, RX, RY, RZ, RNX, RNY, RNZ, RU, RV, RTX, RTY, RTZ, VTW, hastan, false, yield)
            v9_touch_bucket_done(buckets, bkR, gi_base and (gi_base + step), V.area, groups_by_gi, yield)
            if yield then yield() end
        end
    end
end

function V9.parse_body_section(blob, pos)
    local function u8() local a = byte(blob, pos); pos = pos + 1; return a end
    local function u16() local a, b = byte(blob, pos, pos + 1); pos = pos + 2; return a + b * 256 end
    local function i16() local v = u16(); return v >= 32768 and v - 65536 or v end
    local function u32() local v = v9_u32(blob, pos); pos = pos + 4; return v end
    local function zstr() local e = find(blob, "\0", pos, true); local s = sub(blob, pos, e - 1); pos = e + 1; return s end

    local ext_streams, refs, metas = {}, {}, {}
    local n_ext = u32()
    for i = 0, n_ext - 1 do ext_streams[i] = zstr() end
    local n_refs = u32()
    for i = 1, n_refs do
        local rf = { b = u16(), m = u16(), slot = u16(), bone = u16(), flags = u8(), ext_idx = i16(), def_id = u32() }
        rf.dx = v9_f32(blob, pos); rf.dy = v9_f32(blob, pos + 4); rf.dz = v9_f32(blob, pos + 8); pos = pos + 12
        rf.ptb, rf.ptb_id, pos = v9_read_mat4(blob, pos)
        refs[i] = rf
    end
    local ng = u32()
    for i = 1, ng do
        local g = { b = u16(), m = u16(), slot = u16(), bone = u16(), flags = u8(), uv_q = v9_f32(blob, pos) }
        pos = pos + 4
        g.nT, g.nP, g.nF, g.nUF = u32(), u32(), u32(), u32()
        g.nop, g.nex, g.nnb, g.nub = u32(), u32(), u32(), u32()
        g.ptb, g.ptb_id, pos = v9_read_mat4(blob, pos)
        g.ikind = band(rshift(g.flags, 4), 3)
        g.ext, pos = V9.read_inst_ext(blob, pos, g.ikind, false)
        metas[i] = g
    end
    return ext_streams, refs, metas, pos
end

function V9.parse_main_header(blob)
    local pos = 1
    local function u16() local a, b = byte(blob, pos, pos + 1); pos = pos + 2; return a + b * 256 end
    local function u32() local v = v9_u32(blob, pos); pos = pos + 4; return v end
    local function zstr() local e = find(blob, "\0", pos, true); local s = sub(blob, pos, e - 1); pos = e + 1; return s end

    local out = { mats = {}, skins = {}, groups = {}, groups_by_gi = {} }
    local ix, iy, iz = v9_f32(blob, 1), v9_f32(blob, 5), v9_f32(blob, 9); pos = 13
    out.illum = Vector(ix, iy, iz)
    out.posq = v9_f32(blob, pos); pos = pos + 4
    local ntex = u32()
    for i = 0, ntex - 1 do out.mats[i] = zstr() end
    local nfam, nref = u32(), u32()
    for fam = 0, nfam - 1 do
        local row = {}
        for r = 0, nref - 1 do row[r] = u16() end
        out.skins[fam] = row
    end
    out.ext_streams, out.refs, out.metas, pos = V9.parse_body_section(blob, pos)
    return out, pos
end

function V9.resolve_mats(raw_mats, yield)
    local mats = {}
    local k = 0
    for i, name in pairs(raw_mats) do
        if string.find(name, "|", 1, true) then
            local first
            for cand in string.gmatch(name, "[^|]+") do
                local m = Material(cand)
                first = first or m
                if not m:IsError() then first = m break end
            end
            mats[i] = first
        else
            mats[i] = Material(name)
        end
        k = k + 1
        if yield and band(k, 3) == 0 then yield() end
    end
    return mats
end

function V9.finalize_info(info, min_nbp)
    local nbp, used = min_nbp or 0, {}
    local single_bone, first_bone = true, nil
    for _, g in ipairs(info.groups) do
        if g.b ~= ALWAYS_BP and g.b + 1 > nbp then nbp = g.b + 1 end
        if first_bone == nil then first_bone = g.bone
        elseif g.bone ~= first_bone then single_bone = false end
        for _, row in pairs(info.skins) do used[row[g.slot] or g.slot] = true end
        used[g.slot] = true
    end
    info.nbodyparts = nbp
    info.single_bone = single_bone
    info.root_bone = first_bone or 0
    info.used_tex = {}
    for tex in pairs(used) do info.used_tex[#info.used_tex + 1] = tex end
    table.sort(info.used_tex)
    info.alt_gen = (info.alt_gen or 0) + 1
end

function V9.build_section(groups_out, groups_by_gi, gi_cursor, refs, metas, streams, blob, pos_q,
                          local_defs, ext_defs, yield, assign_gi, cap_on)
    -- Pre-count sub-pieces per (b, m, slot, bone) bucket so each bucket flushes immediately when complete!
    local rem_counts = {}
    local ref_gis, meta_gis = {}, {}
    local function add_rem(k, n) rem_counts[k] = (rem_counts[k] or 0) + n end

    for i = 1, #refs do
        local rf = refs[i]
        local dmap = rf.ext_idx < 0 and local_defs or ext_defs[rf.ext_idx]
        local V = dmap and dmap[rf.def_id]
        if V and V.nT > 0 then
            if assign_gi then
                gi_cursor = gi_cursor + 1
                ref_gis[i] = gi_cursor
            end
            local k0 = rf.b .. ":" .. rf.m .. ":" .. rf.slot .. ":" .. rf.bone
            local ik = V.ikind
            if ik == 1 then
                add_rem(k0, 2)
                if assign_gi then gi_cursor = gi_cursor + 1 end
            elseif ik == 2 then
                local N = V.ext.r_N
                add_rem(k0, N)
                if assign_gi then gi_cursor = gi_cursor + (N - 1) end
            else
                add_rem(k0, 1)
            end
        end
    end

    for i = 1, #metas do
        local g = metas[i]
        if g.nT > 0 then
            if assign_gi then
                gi_cursor = gi_cursor + 1
                meta_gis[i] = gi_cursor
            end
            local k0 = g.b .. ":" .. g.m .. ":" .. g.slot .. ":" .. g.bone
            local ik = g.ikind
            if ik == 1 then
                add_rem(k0, 1)
                local rb = g.ext.m_rb or g.bone
                add_rem(g.b .. ":" .. g.m .. ":" .. g.slot .. ":" .. rb, 1)
                if assign_gi then gi_cursor = gi_cursor + 1 end
            elseif ik == 2 then
                local N = g.ext.r_N
                add_rem(k0, N)
                if assign_gi then gi_cursor = gi_cursor + (N - 1) end
            else
                add_rem(k0, 1)
            end
        end
    end

    local buckets = {}
    for i = 1, #refs do
        local rf = refs[i]
        local dmap = rf.ext_idx < 0 and local_defs or ext_defs[rf.ext_idx]
        local V = dmap and dmap[rf.def_id]
        if V and V.nT > 0 then
            V9.expand_into_buckets(buckets, groups_out, groups_by_gi, rem_counts, V,
                                   rf.b, rf.m, rf.slot, rf.bone, rf.ptb, rf.ptb_id,
                                   band(rf.flags, 1) ~= 0, rf.dx, rf.dy, rf.dz, ref_gis[i], yield, cap_on, pos_q)
        end
        if yield then yield() end
    end

    local cur = { op = 0, ex = 0, p = 0, f = 0, uf = 0, nb = 0, ub = 0 }
    for i = 1, #metas do
        local g = metas[i]
        local V = V9.decode_one_chunk(blob, streams, cur, g, pos_q, yield)
        if V.nT > 0 then
            V9.expand_into_buckets(buckets, groups_out, groups_by_gi, rem_counts, V,
                                   g.b, g.m, g.slot, g.bone, g.ptb, g.ptb_id,
                                   nil, 0, 0, 0, meta_gis[i], yield, cap_on, pos_q)
        end
        if yield then yield() end
    end

    -- Safety flush any remaining buckets
    for _, bk in pairs(buckets) do
        v9_flush_bk(bk, yield)
        v9_release_bk(bk)
    end
    return gi_cursor
end

function V9.load_local_defs(st, raw, def_off, yield)
    if def_off == 0 then return nil end
    local cached = G.def_cache[st.path]
    if cached then
        cached.last_use = RealTime()
        return cached.defs
    end
    local def_blob = V9.read_parts(raw, def_off, st.path, yield)
    if #def_blob == 0 then return nil end
    local defs = V9.decode_def_blob(def_blob, yield, false)
    v9_cache_defs(st.path, defs)
    return defs
end

function V9.build_lod1(st, yield)
    local c_info, c_nbp = GMC.try_load(st, "l1", nil, yield)
    if c_info then
        V9.finalize_info(c_info, st.nbodyparts or c_nbp)
        c_info.is_lod1 = true
        st.lod1_info = c_info
        st.lod1_ready = true
        return
    end
    local raw = file.Read(st.path, "GAME")
    local ver = raw and stream_version(raw)
    if ver ~= 10 then st.lod1_failed = true; return end
    if not st.fsize or st.fsize == 0 then st.fsize = #raw; st.gmc_h1 = nil end
    if not st.hdr23 or st.hdr23 == "" then st.hdr23 = sub(raw, 1, 23); st.gmc_h1 = nil end
    local def_off, main_off, alt_off, lod1_off, nbp = V9.read_v10_offsets(raw)
    st.ver, st.def_off, st.main_off, st.alt_off, st.lod1_off, st.nbodyparts = ver, def_off, main_off, alt_off, lod1_off, nbp
    st.has_alt = alt_off > 0
    st.has_lod1 = lod1_off > 0
    if lod1_off == 0 then st.lod1_failed = true; return end
    local blob = V9.read_parts(raw, lod1_off + 1, st.path, yield)
    raw = nil
    yield()
    local info, spos = V9.parse_main_header(blob)
    local streams = V9.read_chunk_streams(blob, spos, info.metas, yield)
    if not st.mats then st.mats = V9.resolve_mats(info.mats, yield) end
    local cap_on = GMC.enabled()
    V9.build_section(info.groups, info.groups_by_gi, 0, info.refs, info.metas, streams, blob, info.posq,
                     nil, {}, yield, false, cap_on)
    blob, streams, info.metas, info.refs = nil, nil, nil, nil
    V9.finalize_info(info, st.nbodyparts)
    if cap_on then
        if yield then yield() end
        GMC.enqueue(st, "l1", info, info.groups, 0, 0)
    end
    info.is_lod1 = true
    st.lod1_info = info
    st.lod1_ready = true
end

function V9.build_alt(st, yield)
    if not st.has_alt or st.alt_ready or not st.info then return end
    local info = st.info
    local c_info, _c_nbp, _gm, c_ga = GMC.try_load(st, "a", info, yield)
    if c_info then
        st.gi_after_alt = c_ga
        V9.finalize_info(info, st.nbodyparts)
        st.alt_ready = true
        return
    end
    local raw = file.Read(st.path, "GAME")
    if not raw or stream_version(raw) ~= 10 then st.alt_failed = true; return end
    if not st.fsize or st.fsize == 0 then st.fsize = #raw; st.gmc_h1 = nil end
    if not st.hdr23 or st.hdr23 == "" then st.hdr23 = sub(raw, 1, 23); st.gmc_h1 = nil end
    local def_off, _main_off, alt_off = V9.read_v10_offsets(raw)
    if alt_off == 0 then st.alt_ready = true; return end
    local blob = V9.read_parts(raw, alt_off + 1, st.path, yield)
    local ext_streams, refs, metas, spos = V9.parse_body_section(blob, 1)
    local need_local = false
    for i = 1, #refs do if refs[i].ext_idx < 0 then need_local = true break end end
    local local_defs = need_local and V9.load_local_defs(st, raw, def_off > 0 and (def_off + 1) or 0, yield) or nil
    raw = nil
    yield()
    local streams = V9.read_chunk_streams(blob, spos, metas, yield)
    local ext_defs = {}
    for ei, epath in pairs(ext_streams) do ext_defs[ei] = V9.load_ext_defs(epath, yield, false) end
    local n_before = #info.groups
    local cap_on = GMC.enabled()
    st.gi_after_alt = V9.build_section(info.groups, info.groups_by_gi, st.gi_after_main or 0,
                                       refs, metas, streams, blob, info.posq, local_defs, ext_defs, yield, true, cap_on)
    blob, streams = nil, nil
    V9.finalize_info(info, st.nbodyparts)
    if cap_on then
        if yield then yield() end
        local added = {}
        for i = n_before + 1, #info.groups do added[#added + 1] = info.groups[i] end
        GMC.enqueue(st, "a", info, added, st.gi_after_main or 0, st.gi_after_alt or 0)
    end
    st.alt_ready = true
end

function V9.build(st, raw, ver, include_alt, yield, tried_cache)
    local def_blob, blob, alt_blob = "", "", ""
    if ver == 10 then
        local def_off, main_off, alt_off, lod1_off, nbp = V9.read_v10_offsets(raw)
        st.ver, st.def_off, st.main_off, st.alt_off, st.lod1_off, st.nbodyparts = ver, def_off, main_off, alt_off, lod1_off, nbp
        st.has_alt = alt_off > 0
        st.has_lod1 = lod1_off > 0
        if not tried_cache then
            local sec = (include_alt and st.has_alt) and "l0a" or "l0"
            local c_info, c_nbp, c_gm, c_ga = GMC.try_load(st, sec, nil, yield)
            if c_info then
                st.gi_after_main = c_gm
                if include_alt or not st.has_alt then
                    st.gi_after_alt = c_ga
                    st.alt_ready = true
                end
                V9.finalize_info(c_info, st.nbodyparts or c_nbp)
                st.info = c_info
                st.ready = true
                return
            end
        end
        blob = V9.read_parts(raw, main_off + 1, st.path, yield)
        if include_alt and alt_off > 0 then
            alt_blob = V9.read_parts(raw, alt_off + 1, st.path, yield)
        end
        if def_off > 0 and not G.def_cache[st.path] then
            def_blob = V9.read_parts(raw, def_off + 1, st.path, yield)
        end
    else
        st.has_alt, st.has_lod1 = false, false
        if not tried_cache then
            local c_info, c_nbp, c_gm = GMC.try_load(st, "l0", nil, yield)
            if c_info then
                st.gi_after_main = c_gm
                st.alt_ready = true
                V9.finalize_info(c_info, st.nbodyparts or c_nbp)
                st.info = c_info
                st.ready = true
                return
            end
        end
        local pos
        def_blob, pos = V9.read_parts(raw, 6, st.path, yield)
        blob = V9.read_parts(raw, pos, st.path, yield)
    end
    raw = nil
    yield()

    local local_defs
    local cached = G.def_cache[st.path]
    if cached then
        cached.last_use = RealTime()
        local_defs = cached.defs
    elseif #def_blob > 0 then
        local_defs = V9.decode_def_blob(def_blob, yield, false)
        v9_cache_defs(st.path, local_defs)
    end
    def_blob = nil

    local info, spos = V9.parse_main_header(blob)
    local streams = V9.read_chunk_streams(blob, spos, info.metas, yield)
    local mats = st.mats or V9.resolve_mats(info.mats, yield)

    local ext_defs = {}
    for ei, epath in pairs(info.ext_streams) do
        ext_defs[ei] = V9.load_ext_defs(epath, yield, false)
    end
    local cap_on = GMC.enabled()
    local gi_cur = V9.build_section(info.groups, info.groups_by_gi, 0, info.refs, info.metas, streams, blob, info.posq,
                                    local_defs, ext_defs, yield, true, cap_on)
    st.gi_after_main = gi_cur
    blob, streams, info.metas, info.refs = nil, nil, nil, nil

    if #alt_blob > 0 then
        local ext_a, refs_a, metas_a, spos_a = V9.parse_body_section(alt_blob, 1)
        local streams_a = V9.read_chunk_streams(alt_blob, spos_a, metas_a, yield)
        local ext_defs_a = {}
        for ei, epath in pairs(ext_a) do ext_defs_a[ei] = V9.load_ext_defs(epath, yield, false) end
        st.gi_after_alt = V9.build_section(info.groups, info.groups_by_gi, gi_cur, refs_a, metas_a, streams_a, alt_blob,
                                           info.posq, local_defs, ext_defs_a, yield, true, cap_on)
        alt_blob, streams_a = nil, nil
        st.alt_ready = true
    elseif not st.has_alt then
        st.alt_ready = true
    end

    V9.finalize_info(info, st.nbodyparts)
    st.info = info
    st.mats = mats
    if cap_on then
        if yield then yield() end
        local sec = (include_alt and st.has_alt) and "l0a" or "l0"
        GMC.enqueue(st, sec, info, info.groups, st.gi_after_main or 0, st.gi_after_alt or 0)
    end
    st.ready = true
end

local function build(st, yield, include_alt)
    local tried_cache = false
    if (st.ver == 9 or st.ver == 10) and st.hdr23 and st.hdr23 ~= "" then
        tried_cache = true
        local sec = (st.ver == 10 and include_alt and st.has_alt) and "l0a" or "l0"
        local c_info, c_nbp, c_gm, c_ga = GMC.try_load(st, sec, nil, yield)
        if c_info then
            st.gi_after_main = c_gm
            if st.ver == 9 or include_alt or not st.has_alt then
                st.gi_after_alt = c_ga
                st.alt_ready = true
            end
            V9.finalize_info(c_info, st.nbodyparts or c_nbp)
            st.info = c_info
            st.ready = true
            return
        end
    end
    local raw = file.Read(st.path, "GAME")
    local ver = stream_version(raw)
    if not ver then error("missing or bad stream " .. tostring(st.path)) end
    if not st.fsize or st.fsize == 0 then st.fsize = #raw; st.gmc_h1 = nil end
    if not st.hdr23 or st.hdr23 == "" then st.hdr23 = sub(raw, 1, 23); st.gmc_h1 = nil end
    if ver == 9 or ver == 10 then return V9.build(st, raw, ver, include_alt, yield, tried_cache) end
    local blob = stream_blob(raw, ver, st.path)
    raw = nil
    yield()
    local info, d = decode(blob, yield)
    blob = nil
    local mats = {}
    for i, name in pairs(info.mats) do
        if string.find(name, "|", 1, true) then
            -- material not found when the stream was made (shared texture packs): the engine's own
            -- order of cdmaterials candidates, first one the game has
            local first
            for cand in string.gmatch(name, "[^|]+") do
                local m = Material(cand)
                first = first or m
                if not m:IsError() then first = m break end
            end
            mats[i] = first
        else
            mats[i] = Material(name)
        end
    end
    local vbase, ibase = 0, 0
    local cp, cn, cu = 0, 0, 0          -- read cursors of the "new value" streams
    local pref, px, py, pz = d.pref, d.px, d.py, d.pz
    local nref, ncx, ncy = d.nref, d.ncx, d.ncy
    local uvref, uu, vv, idx = d.uvref, d.u, d.v, d.idx
    local sqrt = math.sqrt
    local POS_Q, UV_Q = info.posq, info.uvq
    local INVP, INVU = 1 / POS_Q, 1 / UV_Q   -- 64 and 4096: X[i] * INVP is the quantized position again, exactly
    for gi, g in ipairs(info.groups) do
        local nvg = g.nv
        -- strip indices of all chunks first (high-water mark code): format 7 predicts from them
        local nt3 = g.nidx
        local C, FP = strip_places(idx, ibase, g.chunks_len, ver)
        local X, Y, Z, NX, NY, NZ, U, V = {}, {}, {}, {}, {}, {}, {}, {}
        -- one loop per field (fewer branch combinations for the JIT; the values do not depend on the order)
        local x, y, z = 0, 0, 0
        for i = 1, nvg do
            local r = pref[vbase + i]
            if r == 0 then
                cp = cp + 1
                local c = FP[i]
                if c then
                    -- parallelogram (quantized values: positions are multiples of POS_Q, so these sums are exact)
                    local a, b, e = C[c - 1], C[c - 2], C[c - 3]
                    x, y, z = (X[a] + X[b] - X[e]) * INVP, (Y[a] + Y[b] - Y[e]) * INVP, (Z[a] + Z[b] - Z[e]) * INVP
                end
                x = x + px[cp]; y = y + py[cp]; z = z + pz[cp]
                X[i], Y[i], Z[i] = x * POS_Q, y * POS_Q, z * POS_Q
            else
                X[i], Y[i], Z[i] = X[i - r], Y[i - r], Z[i - r]
            end
        end
        for i = 1, nvg do
            local r = nref[vbase + i]
            if r == 0 then
                cn = cn + 1
                NX[i], NY[i], NZ[i] = unpack_code(ncx[cn], ncy[cn])
            else
                NX[i], NY[i], NZ[i] = NX[i - r], NY[i - r], NZ[i - r]
            end
        end
        local u, v = 0, 0
        for i = 1, nvg do
            local r = uvref[vbase + i]
            if r == 0 then
                cu = cu + 1
                local c = FP[i]
                if c then
                    local a, b, e = C[c - 1], C[c - 2], C[c - 3]
                    u, v = (U[a] + U[b] - U[e]) * INVU, (V[a] + V[b] - V[e]) * INVU
                end
                u = u + uu[cu]; v = v + vv[cu]
                U[i], V[i] = u * UV_Q, v * UV_Q
            else
                U[i], V[i] = U[i - r], V[i - r]
            end
        end
        FP = nil
        yield()
        -- surface area (the flashlight pass draws the biggest groups only) and tangents as studiomdl builds
        -- them (UV derivatives per triangle, summed per vertex), in one pass over the triangles
        local area = 0
        local hastan = g.flags % 2 == 1
        local TX, TY, TZ, TW = {}, {}, {}, {}
        if not hastan then
            local o = 0
            for _, len in ipairs(g.chunks_len) do
                for c = o + 1, o + len - 2 do
                    local i0, i1, i2 = C[c], C[c + 1], C[c + 2]
                    if i0 ~= i1 and i1 ~= i2 and i0 ~= i2 then
                        local ax, ay, az = X[i1] - X[i0], Y[i1] - Y[i0], Z[i1] - Z[i0]
                        local bx, by, bz = X[i2] - X[i0], Y[i2] - Y[i0], Z[i2] - Z[i0]
                        local cx, cy, cz = ay * bz - az * by, az * bx - ax * bz, ax * by - ay * bx
                        area = area + sqrt(cx * cx + cy * cy + cz * cz)
                    end
                end
                o = o + len
            end
        else
            local SX, SY, SZ, BX, BY, BZ = {}, {}, {}, {}, {}, {}
            for i = 1, nvg do SX[i], SY[i], SZ[i], BX[i], BY[i], BZ[i] = 0, 0, 0, 0, 0, 0 end
            local o = 0
            for _, len in ipairs(g.chunks_len) do
            for c = o + 1, o + len - 2 do
                local i0, i1, i2 = C[c], C[c + 1], C[c + 2]
                if i0 ~= i1 and i1 ~= i2 and i0 ~= i2 then
                local e1x, e1y, e1z = X[i1] - X[i0], Y[i1] - Y[i0], Z[i1] - Z[i0]
                local e2x, e2y, e2z = X[i2] - X[i0], Y[i2] - Y[i0], Z[i2] - Z[i0]
                local cx, cy, cz = e1y * e2z - e1z * e2y, e1z * e2x - e1x * e2z, e1x * e2y - e1y * e2x
                area = area + sqrt(cx * cx + cy * cy + cz * cz)
                local du1, dv1 = U[i1] - U[i0], V[i1] - V[i0]
                local du2, dv2 = U[i2] - U[i0], V[i2] - V[i0]
                local r = du1 * dv2 - du2 * dv1
                if r ~= 0 then
                    r = 1 / r
                    local sx, sy, sz = (e1x * dv2 - e2x * dv1) * r, (e1y * dv2 - e2y * dv1) * r, (e1z * dv2 - e2z * dv1) * r
                    local bx, by, bz = (e2x * du1 - e1x * du2) * r, (e2y * du1 - e1y * du2) * r, (e2z * du1 - e1z * du2) * r
                    SX[i0], SY[i0], SZ[i0] = SX[i0] + sx, SY[i0] + sy, SZ[i0] + sz
                    BX[i0], BY[i0], BZ[i0] = BX[i0] + bx, BY[i0] + by, BZ[i0] + bz
                    SX[i1], SY[i1], SZ[i1] = SX[i1] + sx, SY[i1] + sy, SZ[i1] + sz
                    BX[i1], BY[i1], BZ[i1] = BX[i1] + bx, BY[i1] + by, BZ[i1] + bz
                    SX[i2], SY[i2], SZ[i2] = SX[i2] + sx, SY[i2] + sy, SZ[i2] + sz
                    BX[i2], BY[i2], BZ[i2] = BX[i2] + bx, BY[i2] + by, BZ[i2] + bz
                end
                end
            end
            o = o + len
            end
            for i = 1, nvg do
                local n1, n2, n3 = NX[i], NY[i], NZ[i]
                local s1, s2, s3 = SX[i], SY[i], SZ[i]
                local dd = n1 * s1 + n2 * s2 + n3 * s3
                local t1, t2, t3 = s1 - n1 * dd, s2 - n2 * dd, s3 - n3 * dd
                local l = sqrt(t1 * t1 + t2 * t2 + t3 * t3)
                if l > 1e-12 then t1, t2, t3 = t1 / l, t2 / l, t3 / l else t1, t2, t3 = 0, 0, 0 end
                local cx, cy, cz = n2 * s3 - n3 * s2, n3 * s1 - n1 * s3, n1 * s2 - n2 * s1
                local w = (cx * BX[i] + cy * BY[i] + cz * BZ[i] < 0) and -1 or 1
                if l > 1e-12 then
                    -- the same 2-byte packing the engine applies to model tangents
                    t1, t2, t3, w = unpack_code(pack_ubyte4(t1, t2, t3, w))
                end
                TX[i], TY[i], TZ[i], TW[i] = t1, t2, t3, w
            end
        end
        -- strip IMeshes: one per chunk, or several when the chunk is longer than a game mesh takes.
        -- mesh.Begin with more than 65535 vertices raises an error and the game stops responding (seen with
        -- a 81436-vertex chunk, 2026-11-10), so it is never asked for. A strip cut at an even offset keeps
        -- its winding; each piece starts on the last two vertices of the one before, so no triangle is lost.
        local chunks = {}
        local c0 = 0
        for _, len in ipairs(g.chunks_len) do
            local s = 0
            while s < len - 2 do
                local n = len - s
                if n > MAX_STRIP then n = MAX_STRIP end
                local obj = Mesh()
                mesh.Begin(obj, MATERIAL_TRIANGLE_STRIP, n - 2)
                emit(C, c0 + s + 1, c0 + s + n, X, Y, Z, NX, NY, NZ, U, V, TX, TY, TZ, TW, hastan)
                mesh.End()
                chunks[#chunks + 1] = obj
                s = s + n - 2
                yield()
            end
            c0 = c0 + len
        end
        g.chunks = chunks
        g.area = area
        g.gi = gi               -- its number in the stream (the bullet marks read the triangles by it)
        vbase = vbase + nvg
        ibase = ibase + nt3
    end
    local nbp, used = 0, {}
    for _, g in ipairs(info.groups) do
        if g.b + 1 > nbp then nbp = g.b + 1 end
        for fam, row in pairs(info.skins) do used[row[g.slot] or g.slot] = true end
        used[g.slot] = true
    end
    info.nbodyparts = nbp
    info.used_tex = {}
    for tex in pairs(used) do info.used_tex[#info.used_tex + 1] = tex end
    table.sort(info.used_tex)
    st.info = info
    st.mats = mats
    st.ready = true
end

-- ------------------------------------------------------------------ state per model
local states = {}
G.states = states

local function ensure_meta(st)
    if st.ver ~= nil then return end
    local raw_hdr, fsz
    if file.Open then
        local fh = file.Open(st.path, "rb", "GAME")
        if fh then
            raw_hdr = fh:Read(23)
            fsz = fh.Size and fh:Size() or nil
            fh:Close()
        end
    end
    if not raw_hdr then
        raw_hdr = file.Read(st.path, "GAME")
        if raw_hdr then fsz = #raw_hdr end
    end
    if not fsz and file.Size then fsz = file.Size(st.path, "GAME") end
    st.fsize = fsz or 0
    st.hdr23 = raw_hdr and sub(raw_hdr, 1, 23) or ""
    local ver = raw_hdr and stream_version(raw_hdr)
    if not ver then
        st.ver = 0
        st.has_lod1 = false
        st.has_alt = false
        return
    end
    st.ver = ver
    if ver == 10 and #raw_hdr >= 23 then
        local def_off, main_off, alt_off, lod1_off, nbp = V9.read_v10_offsets(raw_hdr)
        st.def_off, st.main_off, st.alt_off, st.lod1_off, st.nbodyparts = def_off, main_off, alt_off, lod1_off, nbp
        st.has_alt = alt_off > 0
        st.has_lod1 = lod1_off > 0
    else
        st.has_alt = false
        st.has_lod1 = false
    end
end

local function state_for(mdl)
    local st = states[mdl]
    if st ~= nil then return st end
    local path = G.manifest[mdl]
    if not path then states[mdl] = false; return false end
    st = { path = path, ready = false, lod1_ready = false, alt_ready = false }
    states[mdl] = st
    return st
end

local by_raw = {}       -- model path as GetModel() returns it -> state (false: not streamed)
function G.reset_lookup()
    by_raw = {}
    for k, v in pairs(states) do if v == false then states[k] = nil end end
end
local function lookup(mdl)
    if not mdl or mdl == "" then return false end
    local st = by_raw[mdl]
    if st == nil then
        st = state_for(string.lower(mdl))
        by_raw[mdl] = st
    end
    return st
end

function G.Ready(mdl)
    local st = states[string.lower(mdl or "")]
    return st and (st.ready or st.lod1_ready or st.failed) or false
end

function G.ReadyLOD0(mdl)
    local st = states[string.lower(mdl or "")]
    return st and (st.ready or st.failed) or false
end

-- Aim-prioritized scheduler:
--   * Boot lane (lod1 / lod0_boot): cached GMC1 hits jump ahead and drain multiple models per frame
--     within gmo_stream_budget_ms so spawn bursts finish in seconds instead of starving 1-per-frame.
--   * Gameplay upgrade lane (lod0 / alt): strictly 1 car per frame at gmo_stream_upgrade_ms -> zero close-up spikes!
local SCH = {
    deadline = 0, req_t = 0, u_score = math.huge,
    b_list = {}, b_seen = {},
    frame = -1, think_seen = false, vm_frame = -1, boot_until = 0,
}
local function check_yield()
    if SysTime() >= SCH.deadline then coroutine.yield() end
end

function G.IsBootBusy()
    return (SCH.a_st ~= nil and (SCH.a_kind == "lod1" or SCH.a_kind == "lod0_boot"))
        or #SCH.b_list > 0 or RealTime() < SCH.boot_until
end

local function step_lod1(st)
    if st.lod1_failed or st.lod1_ready then return end
    st.last_draw = RealTime()
    if not st.lod1_co then
        st.lod1_co = coroutine.create(function() V9.build_lod1(st, check_yield) end)
    end
    local ok, err = coroutine.resume(st.lod1_co)
    if not ok then
        st.lod1_failed = true
        st.lod1_co = nil
        ErrorNoHalt("[gmo_stream] lod1 " .. tostring(err) .. "\n")
    elseif st.lod1_ready or st.lod1_failed or coroutine.status(st.lod1_co) == "dead" then
        st.lod1_co = nil
        if collectgarbage then collectgarbage("step", 32) end
    end
end

local function step(st, include_alt)
    if st.failed or st.ready then return end
    st.last_draw = RealTime()
    if not st.co then
        st.co = coroutine.create(function() build(st, check_yield, include_alt) end)
    end
    local ok, err = coroutine.resume(st.co)
    if not ok then
        st.failed = true
        st.co = nil
        ErrorNoHalt("[gmo_stream] " .. tostring(err) .. "\n")
    elseif st.ready or st.failed or coroutine.status(st.co) == "dead" then
        st.co = nil
        if collectgarbage then collectgarbage("step", 32) end
    end
end

local function step_alt(st)
    if st.alt_failed or st.alt_ready or not st.has_alt or not st.ready then return end
    st.last_draw = RealTime()
    if not st.alt_co then
        st.alt_co = coroutine.create(function() V9.build_alt(st, check_yield) end)
    end
    local ok, err = coroutine.resume(st.alt_co)
    if not ok then
        st.alt_failed = true
        st.alt_co = nil
        ErrorNoHalt("[gmo_stream] alt " .. tostring(err) .. "\n")
    elseif st.alt_ready or st.alt_failed or coroutine.status(st.alt_co) == "dead" then
        st.alt_co = nil
        if collectgarbage then collectgarbage("step", 32) end
    end
end

function SCH.submit(st, kind, score, inc_alt)
    if st == SCH.a_st and kind == SCH.a_kind then
        SCH.req_t = RealTime()
        return
    end
    if kind == "lod1" or kind == "lod0_boot" then
        local eff = score
        if GMC.enabled() and st.hdr23 and st.hdr23 ~= "" then
            local ckey = (kind == "lod1") and "gmc_c_l1" or "gmc_c_l0"
            local hit = st[ckey]
            if hit == nil then
                local sec = (kind == "lod1") and "l1" or ((inc_alt and st.has_alt) and "l0a" or "l0")
                local cpath = GMC.key(st, sec)
                hit = file.Exists(cpath, "DATA") and true or false
                st[ckey] = hit
            end
            if hit then eff = eff * 0.02 - 10000 end
        end
        local rec = SCH.b_seen[st]
        if rec then
            if eff < rec.score then
                rec.score, rec.kind, rec.alt = eff, kind, inc_alt or false
            end
        else
            rec = { st = st, kind = kind, alt = inc_alt or false, score = eff }
            SCH.b_seen[st] = rec
            SCH.b_list[#SCH.b_list + 1] = rec
        end
    else
        if score < SCH.u_score then
            SCH.u_st, SCH.u_kind, SCH.u_alt, SCH.u_score = st, kind, inc_alt or false, score
        end
    end
end

function SCH.active_done()
    local st, k = SCH.a_st, SCH.a_kind
    if not st then return true end
    if k == "lod1" then return st.lod1_ready or st.lod1_failed end
    if k == "alt" then return st.alt_ready or st.alt_failed end
    return st.ready or st.failed
end

function SCH.pop_best_boot()
    local list = SCH.b_list
    local n = #list
    while n > 0 do
        local best_i, best_s = 1, list[1].score
        for i = 2, n do
            local s = list[i].score
            if s < best_s then best_i, best_s = i, s end
        end
        local rec = list[best_i]
        list[best_i] = list[n]
        list[n] = nil
        n = n - 1
        SCH.b_seen[rec.st] = nil
        local done = (rec.kind == "lod1") and (rec.st.lod1_ready or rec.st.lod1_failed)
            or (rec.st.ready or rec.st.failed)
        if not done then return rec end
    end
    return nil
end

function SCH.clear_boot()
    local list = SCH.b_list
    if #list > 0 then
        SCH.b_list = {}
        SCH.b_seen = {}
    end
end

function SCH.tick(fn)
    if SCH.frame == fn then return end
    SCH.frame = fn
    local now = RealTime()
    if SCH.a_st then
        if SCH.active_done() then
            SCH.a_st, SCH.a_kind = nil, nil
        elseif (SCH.a_kind == "lod0" or SCH.a_kind == "alt") and (now - SCH.req_t) > 1.5
               and (#SCH.b_list > 0 or SCH.u_st ~= nil) then
            if SCH.a_kind == "lod0" then SCH.a_st.co = nil else SCH.a_st.alt_co = nil end
            SCH.a_st, SCH.a_kind = nil, nil
        end
    end
    if not SCH.a_st then
        local nxt = SCH.pop_best_boot()
        if nxt then
            SCH.a_st, SCH.a_kind, SCH.a_alt, SCH.req_t = nxt.st, nxt.kind, nxt.alt, now
        elseif SCH.u_st then
            SCH.a_st, SCH.a_kind, SCH.a_alt, SCH.req_t = SCH.u_st, SCH.u_kind, SCH.u_alt, now
        end
    end
    SCH.u_st, SCH.u_score = nil, math.huge
    local is_boot = SCH.a_st ~= nil and (SCH.a_kind == "lod1" or SCH.a_kind == "lod0_boot")
    if is_boot then
        SCH.boot_until = now + 0.35
        local b_ms = cv_boot_ms:GetFloat()
        local ms = cv_budget:GetFloat()
        if b_ms > 0 and b_ms > ms then ms = b_ms end
        if ms < 0.25 then ms = 0.25 end
        SCH.deadline = SysTime() + ms * 0.001
        local steps = 0
        while SCH.a_st and (SCH.a_kind == "lod1" or SCH.a_kind == "lod0_boot") and steps < 16 do
            steps = steps + 1
            if SCH.a_kind == "lod1" then
                step_lod1(SCH.a_st)
            else
                step(SCH.a_st, SCH.a_alt)
            end
            if SCH.active_done() then
                SCH.a_st, SCH.a_kind = nil, nil
                if SysTime() >= SCH.deadline then break end
                local nxt = SCH.pop_best_boot()
                if not nxt then break end
                SCH.a_st, SCH.a_kind, SCH.a_alt, SCH.req_t = nxt.st, nxt.kind, nxt.alt, now
            else
                break
            end
        end
        SCH.clear_boot()
    elseif SCH.a_st then
        SCH.clear_boot()
        local ms = cv_upgrade_ms:GetFloat()
        if ms < 0.25 then ms = 0.25 end
        SCH.deadline = SysTime() + ms * 0.001
        if SCH.a_kind == "alt" then
            step_alt(SCH.a_st)
        else
            step(SCH.a_st, SCH.a_alt)
        end
        if SCH.active_done() then
            SCH.a_st, SCH.a_kind = nil, nil
        end
    else
        SCH.clear_boot()
    end
    if #GMC.q > 0 and now >= GMC.next_w and (not SCH.a_st or SysTime() < SCH.deadline) then
        GMC.next_w = now + 0.08
        GMC.flush_one()
    end
end

-- ------------------------------------------------------------------ drawing
local meta = FindMetaTable("Entity")
local ORIG = G.ORIG_DRAWMODEL or (old and old.ORIG_DRAWMODEL) or meta.DrawModel
G.ORIG_DRAWMODEL = ORIG

local matcache = {}
local function mat_named(name)
    local m = matcache[name]
    if not m then m = Material(name); matcache[name] = m end
    return m
end

local transl_cache = {}
local function translucent(m)
    local r = transl_cache[m]
    if r == nil then
        local shader = string.lower(m:GetShader() or "")
        r = band(m:GetInt("$flags") or 0, 0x200000) ~= 0 or (m:GetInt("$translucent") or 0) ~= 0
            or (m:GetInt("$additive") or 0) ~= 0 or shader == "refract"
        transl_cache[m] = r
    end
    return r
end

local STUDIO_TRANSPARENCY = 0x80000000
local SHADOW_FLAGS = 0x40000000 + 0x08000000   -- STUDIO_SHADOWDEPTHTEXTURE, STUDIO_SSAODEPTHTEXTURE

-- Interior/dashboard/wheel pose parameter substrings that do NOT require multi-bone LOD0 beyond 550u
local INTERIOR_POSES = {
    "steer", "gauge", "tacho", "speedo", "fuel", "temp", "oil", "alt", "volt", "turbo", "amp",
    "gear", "pedal", "throttle", "brake", "clutch", "handbrake", "hour", "minute", "second",
    "digital", "engine_spin", "wheel", "susp", "track", "head_", "aim_", "move_", "body_",
}

local function is_interior_pose(nm)
    for i = 1, #INTERIOR_POSES do
        if find(nm, INTERIOR_POSES[i], 1, true) then return true end
    end
    return false
end

local function init_ext_poses(ent, st)
    local list, map = {}, {}
    if ent.GetNumPoseParameters and ent.GetPoseParameterName and ent.GetPoseParameterRange then
        local n = ent:GetNumPoseParameters() or 0
        for i = 0, n - 1 do
            local nm = string.lower(ent:GetPoseParameterName(i) or "")
            if nm ~= "" and not is_interior_pose(nm) then
                local lo, hi = ent:GetPoseParameterRange(i)
                lo, hi = lo or 0, hi or 1
                local def = 0
                if lo < 0 and hi > 0 then def = -lo / (hi - lo)
                elseif hi <= 0 then def = 1 end
                list[#list + 1] = { id = i, def = def }
                map[nm] = def
            end
        end
    end
    st.ext_poses = list
    st.ext_pose_map = map
end

local function check_ext_anim(ent, st, cache)
    if cache.ext_manip then return true end
    if ent.GetSequence and ent.GetPlaybackRate then
        local seq = ent:GetSequence() or 0
        if seq > 0 and (ent:GetPlaybackRate() or 0) > 0 then return true end
    end
    local eps = st.ext_poses
    if eps == nil then
        init_ext_poses(ent, st)
        eps = st.ext_poses
    end
    if #eps > 0 and ent.GetPoseParameter then
        for i = 1, #eps do
            local ep = eps[i]
            local v = ent:GetPoseParameter(ep.id)
            if v and abs_(v - ep.def) > 0.02 then return true end
        end
    end
    return false
end

-- Zero-allocation entity state change detector (replaces per-check string concatenation)
local function state_changed(ent, st, info, cache)
    local skin = ent:GetSkin() or 0
    local mat = ent:GetMaterial() or ""
    local changed = (cache.skin ~= skin) or (cache.mat ~= mat) or (cache.info ~= info) or (cache.alt_gen ~= info.alt_gen)
    cache.skin, cache.mat, cache.info, cache.alt_gen = skin, mat, info, info.alt_gen
    local bg = cache.bg
    local all_m0 = true
    local nbp = info.nbodyparts
    if nbp == 0 and st.has_alt and ent.GetNumBodyGroups then
        local n = ent:GetNumBodyGroups() or 0
        for b = 0, n - 1 do
            if ent:GetBodygroup(b) ~= 0 then all_m0 = false break end
        end
    else
        for b = 0, nbp - 1 do
            local v = ent:GetBodygroup(b)
            if v ~= 0 then all_m0 = false end
            if bg[b] ~= v then bg[b] = v; changed = true end
        end
    end
    cache.all_m0 = all_m0
    if st.has_lod1 then
        cache.ext_anim = check_ext_anim(ent, st, cache)
    end
    local sub = cache.sub
    local ut = info.used_tex
    for i = 1, #ut do
        local tex = ut[i]
        local sm = ent:GetSubMaterial(tex) or ""
        if sub[tex] ~= sm then sub[tex] = sm; changed = true end
    end
    return changed
end

-- Per-material VMT proxy color cache (computed once per IMaterial, zero per-frame allocs).
-- Source IMesh:Draw() does not re-run entity material proxies; without this, shadow/probe passes or sibling
-- vehicles sharing a paint VMT (e.g. bmw_e46/skin or shared/skin) leave stale $color/$phongtint on the
-- singleton IMaterial, and entity ColorModulation tints $colorfix parts or double-multiplies car paint.
local mat_cinfo = setmetatable({}, { __mode = "k" })
local TMP_COL = Vector and Vector(1, 1, 1) or nil
local TMP_PHONG = Vector and Vector(1, 1, 1) or nil
local function set_vec3(v, x, y, z)
    if v.SetUnpacked then v:SetUnpacked(x, y, z) else v.x, v.y, v.z = x, y, z end
end
local function get_mat_cinfo(m)
    local ci = mat_cinfo[m]
    if ci ~= nil then return ci end
    if m.GetVector then
        local cf = m:GetVector("$colorfix")
        if cf then
            ci = { kind = 1, x = cf.x, y = cf.y, z = cf.z }
        else
            local pf = m:GetVector("$phongfix")
            if pf then
                ci = { kind = 2, px = pf.x, py = pf.y, pz = pf.z }
            else
                ci = false
            end
        end
    else
        ci = false
    end
    mat_cinfo[m] = ci
    return ci
end

local function build_lists(ent, st, info)
    local skin_row = info.skins[ent:GetSkin() or 0] or info.skins[0]
    local ov = ent:GetMaterial()
    local override = (ov and ov ~= "") and mat_named(ov) or nil
    local lists = { [false] = {}, [true] = {} }
    local index = { [false] = {}, [true] = {} }
    for _, g in ipairs(info.groups) do
        if g.b == ALWAYS_BP or ent:GetBodygroup(g.b) == g.m then
            local tex = skin_row and skin_row[g.slot] or g.slot
            local m
            local subname = ent:GetSubMaterial(tex)
            if subname and subname ~= "" then m = mat_named(subname)
            elseif override then m = override
            else m = st.mats[tex] end
            if m then
                local tr = translucent(m)
                local byb = index[tr][g.bone]
                if not byb then
                    byb = { bone = g.bone, ptb = g.ptb, ptb_id = g.ptb_id, items = {} }
                    index[tr][g.bone] = byb
                    lists[tr][#lists[tr] + 1] = byb
                end
                byb.items[#byb.items + 1] = {
                    mat = m, tex = tex, chunks = g.chunks, g = g, area = g.area or 0,
                    bone = g.bone, ptb = g.ptb, ptb_id = g.ptb_id,
                    refract = tr and string.lower(m:GetShader() or "") == "refract",
                }
            end
        end
    end
    -- flashlight pass: the biggest opaque groups covering most of the surface
    local all, total = {}, 0
    for _, byb in ipairs(lists[false]) do
        for _, it in ipairs(byb.items) do all[#all + 1] = it; total = total + it.area end
    end
    table.sort(all, function(a, b) return a.area > b.area end)
    local flash, fidx, acc = {}, {}, 0
    for i, it in ipairs(all) do
        if i > 24 or acc >= total * 0.85 then break end
        acc = acc + it.area
        local byb = fidx[it.bone]
        if not byb then
            byb = { bone = it.bone, ptb = it.ptb, ptb_id = it.ptb_id, items = {} }
            fidx[it.bone] = byb
            flash[#flash + 1] = byb
        end
        byb.items[#byb.items + 1] = it
    end
    lists.flash = flash
    local pmat
    for i = 1, #all do
        local ci = get_mat_cinfo(all[i].mat)
        if not (ci and ci.kind == 2) then
            pmat = all[i].mat:GetName()
            break
        end
    end
    lists.probe_mat = pmat or (all[1] and all[1].mat:GetName() or nil)
    return lists
end

-- render.MaterialOverride / ModelMaterialOverride / MaterialOverrideByIndex replace the materials of models the
-- engine draws; IMeshes are drawn with render.SetMaterial, so the stream applies them itself
for _, name in ipairs({ "MaterialOverride", "ModelMaterialOverride" }) do
    local f = G["ORIG_" .. name] or (old and old["ORIG_" .. name]) or render[name]
    G["ORIG_" .. name] = f
    render[name] = function(m, ...)
        G["ov_" .. name] = (m ~= nil and m ~= 0) and m or nil
        return f(m, ...)
    end
end
do
    local f = G.ORIG_MaterialOverrideByIndex or (old and old.ORIG_MaterialOverrideByIndex) or render.MaterialOverrideByIndex
    G.ORIG_MaterialOverrideByIndex = f
    render.MaterialOverrideByIndex = function(i, m, ...)
        if i == nil then G.ov_index = nil
        else
            G.ov_index = G.ov_index or {}
            G.ov_index[i] = (m ~= nil and m ~= 0) and m or nil
        end
        return f(i, m, ...)
    end
end

-- Per-frame cached values & engine function refs (computed ONCE per FrameNumber instead of per entity!)
local FR = {
    num = -1, en = true, far2 = 2400 * 2400, lod1_in2 = 0, lod1_out2 = 0, lod1_on = false,
    probe = true, probe_share = true, eye_ang = EyeAngles,
    has_eye = false, eyex = 0, eyey = 0, eyez = 0,
    has_fwd = false, fwdx = 1, fwdy = 0, fwdz = 0,
    has_flash = false, flash_plys = {}, flash_n = 0, flash_next = -1,
    stagger = 0, water_rt = setmetatable({}, { __mode = "k" }),
}

local function draw_list(ent, list, bms, cache)
    local ovr = G.ov_MaterialOverride or G.ov_ModelMaterialOverride
    local ovi = G.ov_index
    local push, pop, setmat, updref = FR.push, FR.pop, FR.setmat, FR.upd_ref
    local set_cmod = FR.set_cmod
    local mr, mg, mb = cache.mr, cache.mg, cache.mb
    local er, eg, eb = cache.er, cache.eg, cache.eb
    local tinted = cache.tinted
    local mod_tinted = false
    local last_m
    for bi = 1, #list do
        local byb = list[bi]
        local bone = byb.bone
        local M = bms[bone]
        if M == nil then
            local bm = ent:GetBoneMatrix(bone)
            M = bm and (byb.ptb_id and bm or (bm * byb.ptb)) or false
            bms[bone] = M
        end
        if M then
            push(M)
            local items = byb.items
            for ii = 1, #items do
                local it = items[ii]
                local m = (ovi and ovi[it.tex]) or ovr or it.mat
                if it.refract and m == it.mat then updref(); last_m = nil end
                if m ~= last_m then
                    local ci = get_mat_cinfo(m)
                    if ci then
                        if mod_tinted and set_cmod then set_cmod(mr, mg, mb); mod_tinted = false end
                        if m.SetVector and TMP_COL then
                            if ci.kind == 1 then
                                set_vec3(TMP_COL, ci.x, ci.y, ci.z)
                                m:SetVector("$color", TMP_COL)
                            else
                                set_vec3(TMP_COL, er, eg, eb)
                                m:SetVector("$color", TMP_COL)
                                set_vec3(TMP_PHONG, er + ci.px, eg + ci.py, eb + ci.pz)
                                m:SetVector("$phongtint", TMP_PHONG)
                            end
                        end
                    else
                        if tinted and not mod_tinted and set_cmod then
                            set_cmod(mr * er, mg * eg, mb * eb)
                            mod_tinted = true
                        end
                    end
                    setmat(m)
                    last_m = m
                end
                local ch = it.chunks
                for k = 1, #ch do ch[k]:Draw() end
            end
            pop()
        end
    end
    if mod_tinted and set_cmod then set_cmod(mr, mg, mb) end
end

-- Projected textures created from Lua (vehicle headlights...)
local projected = G.projected or (old and old.projected) or setmetatable({}, { __mode = "k" })
G.projected = projected
if ProjectedTexture and not G.ORIG_ProjectedTexture then
    G.ORIG_ProjectedTexture = (old and old.ORIG_ProjectedTexture) or ProjectedTexture
    ProjectedTexture = function(...)
        local pt = G.ORIG_ProjectedTexture(...)
        if pt then projected[pt] = true end
        return pt
    end
end

local cv_probe = CreateClientConVar("gmo_stream_probe", "1", true, false, "Light the streamed geometry through a single-mesh probe")
local cv_probe_share = CreateClientConVar("gmo_stream_probe_share", "1", true, false, "Reuse parent vehicle light probe for attached child streamed entities")

local function update_frame(fn)
    FR.num = fn
    FR.en = cv_enable:GetBool()
    local far = cv_far:GetFloat()
    FR.far2 = far * far
    local l1 = cv_lod1:GetFloat()
    FR.lod1_on = l1 > 0
    if FR.lod1_on then
        local li, lo = l1 * 0.95, l1 * 1.05
        FR.lod1_in2, FR.lod1_out2 = li * li, lo * lo
    end
    FR.probe = cv_probe:GetBool()
    FR.probe_share = cv_probe_share:GetBool()
    FR.push = cam and cam.PushModelMatrix
    FR.pop = cam and cam.PopModelMatrix
    FR.setmat = render.SetMaterial
    FR.get_cmod = render.GetColorModulation
    FR.set_cmod = render.SetColorModulation
    FR.get_rt = render.GetRenderTarget
    FR.upd_ref = render.UpdateRefractTexture
    FR.ov_col = render.OverrideColorWriteEnable
    FR.ov_alp = render.OverrideAlphaWriteEnable
    FR.ov_dep = render.OverrideDepthEnable
    if EyePos then
        local ep = EyePos()
        if ep and ep.Unpack then
            FR.eyex, FR.eyey, FR.eyez = ep:Unpack()
            FR.has_eye = true
        elseif ep and ep.x then
            FR.eyex, FR.eyey, FR.eyez = ep.x, ep.y, ep.z
            FR.has_eye = true
        else
            FR.has_eye = false
        end
    else
        FR.has_eye = false
    end
    if FR.eye_ang then
        local ea = FR.eye_ang()
        local fwd = ea and ea.Forward and ea:Forward()
        if fwd and fwd.Unpack then
            FR.fwdx, FR.fwdy, FR.fwdz = fwd:Unpack()
            FR.has_fwd = true
        elseif fwd and fwd.x then
            FR.fwdx, FR.fwdy, FR.fwdz = fwd.x, fwd.y, fwd.z
            FR.has_fwd = true
        else
            FR.has_fwd = false
        end
    else
        FR.has_fwd = false
    end
    local has_pt = false
    for pt in pairs(projected) do
        if pt:IsValid() then
            if (not pt.GetBrightness or pt:GetBrightness() > 0) and (not pt.GetFarZ or pt:GetFarZ() > 0) then
                has_pt = true
                break
            end
        else
            projected[pt] = nil
        end
    end
    if fn >= FR.flash_next or FR.flash_next - fn > 16 then
        FR.flash_next = fn + 8
        local n, fp = 0, FR.flash_plys
        if player and player.GetAll then
            local plys = player.GetAll()
            for i = 1, #plys do
                local ply = plys[i]
                if ply:FlashlightIsOn() then
                    n = n + 1
                    fp[n] = ply
                end
            end
        end
        FR.flash_n = n
    end
    FR.has_flash = has_pt or (FR.flash_n > 0)
end

local deg, acos, asin, min, max = math.deg, math.acos, math.asin, math.min, math.max
local function lit_by_flashlight(ent)
    if not FR.has_flash then return false end
    local c = ent:WorldSpaceCenter()
    local r = ent:BoundingRadius()
    for pt in pairs(projected) do
        if pt:IsValid() then
            local d = c - pt:GetPos()
            local dist = d:Length()
            if dist < pt:GetFarZ() + r then
                if dist <= r then return true end
                local cosang = d:Dot(pt:GetAngles():Forward()) / dist
                local ang = deg(acos(max(-1, min(1, cosang))))
                local half = max(pt:GetHorizontalFOV(), pt:GetVerticalFOV()) * 0.5
                if ang <= half + deg(asin(min(1, r / dist))) then return true end
            end
        else
            projected[pt] = nil
        end
    end
    local fp = FR.flash_plys
    for i = 1, FR.flash_n do
        local ply = fp[i]
        if ply:EyePos():DistToSqr(c) < (1100 + r) ^ 2 then return true end
    end
    return false
end

local PROBE_MODEL = "models/gmo_stream/probe_v1.mdl"
local PROBE_ZERO_MAT
if Matrix and Vector then
    local zm = Matrix()
    if zm and zm.Scale then
        zm:Scale(Vector(0, 0, 0))
        PROBE_ZERO_MAT = zm
    end
end
local probe_ok
local function get_probe(ent)
    if probe_ok == nil then
        probe_ok = file.Exists(PROBE_MODEL, "GAME")
        if probe_ok then util.PrecacheModel(PROBE_MODEL) end
    end
    if not probe_ok then return nil, nil end
    -- Child streamed entities (e.g. LVS wheels via GetBase() or parented parts via GetParent())
    -- reuse their parent vehicle's probe when nearby (<= 160u): eliminates 4 extra ClientsideModels/car!
    if FR.probe_share then
        local host = ent.GetParent and ent:GetParent()
        if not (IsValid and IsValid(host) and host ~= ent and (IsValid(host.gmo_probe) or (host.GetModel and lookup(host:GetModel())))) then
            host = ent.GetBase and ent:GetBase()
        end
        if IsValid and IsValid(host) and host ~= ent then
            local hok = IsValid(host.gmo_probe)
            if not hok and host.GetModel and lookup(host:GetModel()) then
                local ep, hp = ent.GetPos and ent:GetPos(), host.GetPos and host:GetPos()
                if ep and hp and ep.DistToSqr and ep:DistToSqr(hp) < 25600 then
                    local hp_m = ClientsideModel(PROBE_MODEL, RENDERGROUP_OPAQUE)
                    if IsValid(hp_m) then
                        hp_m:SetNoDraw(true)
                        if PROBE_ZERO_MAT and hp_m.EnableMatrix then hp_m:EnableMatrix("RenderMultiply", PROBE_ZERO_MAT) end
                        host.gmo_probe = hp_m
                        if host.CallOnRemove then
                            host:CallOnRemove("gmo_stream_probe", function(e) if IsValid(e.gmo_probe) then e.gmo_probe:Remove() end end)
                        end
                        hok = true
                    end
                end
            end
            if hok then
                local ep, hp = ent.GetPos and ent:GetPos(), host.GetPos and host:GetPos()
                if ep and hp and ep.DistToSqr and ep:DistToSqr(hp) < 25600 then
                    return host.gmo_probe, host
                end
            end
        end
    end
    local p = ent.gmo_probe
    if not IsValid(p) then
        p = ClientsideModel(PROBE_MODEL, RENDERGROUP_OPAQUE)
        if not IsValid(p) then return nil, nil end
        p:SetNoDraw(true)
        if PROBE_ZERO_MAT and p.EnableMatrix then p:EnableMatrix("RenderMultiply", PROBE_ZERO_MAT) end
        ent.gmo_probe = p
        ent:CallOnRemove("gmo_stream_probe", function(e) if IsValid(e.gmo_probe) then e.gmo_probe:Remove() end end)
    end
    return p, nil
end

-- is_vm: a view model drawn from its RenderOverride: never fall back to DrawModel there
local function draw_stream(ent, flags, st, is_vm, use_lod1, ex, ey, ez)
    if flags and band(flags, SHADOW_FLAGS) ~= 0 then
        if is_vm then return end
        return ORIG(ent, flags)
    end
    local only_tr = flags and band(flags, STUDIO_TRANSPARENCY) ~= 0
    local fn = FrameNumber()
    if fn ~= FR.num then update_frame(fn) end
    local info = (use_lod1 and st.lod1_info) or st.info
    local cache = ent.gmo_cache
    if not cache or cache.st ~= st then
        FR.stagger = (FR.stagger + 1) % 32
        cache = {
            st = st, next_check = 0, probe_next = 0, stagger = FR.stagger,
            bg = {}, sub = {}, pp = {},
            fb = { frame = -1, m = {}, valid = false, reval = 0 },
            all_m0 = true, ext_anim = false, ext_manip = false,
        }
        ent.gmo_cache = cache
    end
    -- bodygroups/skin/(sub)materials: zero-alloc staggered check every 32 frames (immediate on setters / info swap / alt load)
    if fn >= cache.next_check or cache.info ~= info or cache.alt_gen ~= info.alt_gen then
        cache.next_check = fn + 32 + cache.stagger
        if state_changed(ent, st, info, cache) or not cache.lists then
            cache.lists = build_lists(ent, st, info)
            cache.fb.valid = false
        end
    end
    -- Lazy m>0 bodygroup trigger: route through single-slot scheduler so alt never spikes or re-enters
    if not cache.all_m0 and st.ready and st.has_alt and not st.alt_ready and not st.alt_failed then
        SCH.submit(st, "alt", 0, false)
        if not SCH.think_seen then SCH.tick(fn) end
    end
    if only_tr and #cache.lists[true] == 0 then return end

    -- Stationary bone matrix cache: skip SetupBones() + GetBoneMatrix() + bm*ptb VMatrix allocs when entity hasn't moved/animated!
    local fb = cache.fb
    local bone_reused = false
    local ent_ang
    if fb.frame ~= fn then
        local want_reuse = false
        if not is_vm and fb.valid and fb.info == info and ent.gmo_bone_ov_frame ~= fn
           and ex ~= nil and ent.GetAngles and fn < fb.reval then
            if abs_(ex - fb.px) < 1e-3 and abs_(ey - fb.py) < 1e-3 and abs_(ez - fb.pz) < 1e-3 then
                ent_ang = ent:GetAngles()
                if ent_ang and ent_ang.Unpack then
                    local ap, ay, ar = ent_ang:Unpack()
                    if abs_(ap - fb.ap) < 1e-3 and abs_(ay - fb.ay) < 1e-3 and abs_(ar - fb.ar) < 1e-3 then
                        local seq = ent.GetSequence and ent:GetSequence() or 0
                        local cyc = ent.GetCycle and ent:GetCycle() or 0
                        if seq == fb.seq and abs_(cyc - fb.cyc) < 1e-4 then
                            want_reuse = true
                        end
                    end
                end
            end
        end
        fb.frame = fn
        if want_reuse then
            bone_reused = true
        else
            if ent.gmo_bone_ov_frame ~= fn then ent:SetupBones() end
            local m = fb.m
            for k in pairs(m) do m[k] = nil end
            if not is_vm and ex ~= nil and ent.GetAngles then
                ent_ang = ent_ang or ent:GetAngles()
                if ent_ang and ent_ang.Unpack then
                    fb.px, fb.py, fb.pz = ex, ey, ez
                    fb.ap, fb.ay, fb.ar = ent_ang:Unpack()
                    fb.seq = ent.GetSequence and ent:GetSequence() or 0
                    fb.cyc = ent.GetCycle and ent:GetCycle() or 0
                    fb.info = info
                    fb.valid = (ent.gmo_bone_ov_frame ~= fn)
                    fb.reval = fn + ((info.single_bone or info.is_lod1) and 60 or 24) + cache.stagger
                else
                    fb.valid = false
                end
            else
                fb.valid = false
            end
        end
    else
        bone_reused = fb.valid
    end

    -- Light probe priming (cached probe lookup every 32 frames; skips LocalToWorld/SetPos when stationary!)
    local probe, host
    if FR.probe and info.illum and cache.lists.probe_mat then
        if fn >= cache.probe_next or not (cache.probe and IsValid and IsValid(cache.probe))
           or (cache.probe_host and not (IsValid and IsValid(cache.probe_host))) then
            cache.probe, cache.probe_host = get_probe(ent)
            cache.probe_next = fn + 32 + cache.stagger
        end
        probe, host = cache.probe, cache.probe_host
    end
    if probe then
        if host then
            if not probe.gmo_mat then
                probe.gmo_mat = cache.lists.probe_mat
                probe:SetMaterial(cache.lists.probe_mat)
            end
            if host.gmo_probe_frame ~= fn then
                if not (bone_reused and probe.gmo_px) then
                    local hp = host:GetPos()
                    if hp and hp.Unpack then
                        local x, y, z = hp:Unpack()
                        if not probe.gmo_px or abs_(x - probe.gmo_px) + abs_(y - probe.gmo_py) + abs_(z - probe.gmo_pz) > 0.5 then
                            probe:SetPos(hp)
                            probe.gmo_px, probe.gmo_py, probe.gmo_pz = x, y, z
                        end
                    else
                        probe:SetPos(hp)
                    end
                end
                host.gmo_probe_frame = fn
            end
        else
            if probe.gmo_mat ~= cache.lists.probe_mat then
                probe.gmo_mat = cache.lists.probe_mat
                probe:SetMaterial(cache.lists.probe_mat)
            end
            if ent.gmo_probe_frame ~= fn then
                if not (bone_reused and probe.gmo_px) then
                    local wp = ent:LocalToWorld(info.illum)
                    if wp and wp.Unpack then
                        local x, y, z = wp:Unpack()
                        if not probe.gmo_px or abs_(x - probe.gmo_px) + abs_(y - probe.gmo_py) + abs_(z - probe.gmo_pz) > 0.5 then
                            probe:SetPos(wp)
                            probe.gmo_px, probe.gmo_py, probe.gmo_pz = x, y, z
                        end
                    else
                        probe:SetPos(wp)
                    end
                    local ang = ent_ang or ent:GetAngles()
                    if ang and ang.Unpack then
                        local p, y, r = ang:Unpack()
                        if not probe.gmo_ap or abs_(p - probe.gmo_ap) + abs_(y - probe.gmo_ay) + abs_(r - probe.gmo_ar) > 1.0 then
                            probe:SetAngles(ang)
                            probe.gmo_ap, probe.gmo_ay, probe.gmo_ar = p, y, r
                        end
                    else
                        probe:SetAngles(ang)
                    end
                end
                ent.gmo_probe_frame = fn
            end
        end
    end
    if probe or not is_vm then
        local ovc, ova, ovd = FR.ov_col, FR.ov_alp, FR.ov_dep
        ovc(true, false)
        if ova then ova(true, false) end
        ovd(true, false)
        G.priming = true
        if probe then
            probe:DrawModel()
        else
            ORIG(ent, flags)
        end
        G.priming = false
        ovd(false, false)
        if ova then ova(false, false) end
        ovc(false, false)
    end
    local cr, cg, cb, ca = ent:GetColor4Part()
    local er, eg, eb = cr / 255, cg / 255, cb / 255
    local tinted = (cr ~= 255 or cg ~= 255 or cb ~= 255)
    local alpha_tinted = (ca ~= 255)
    local mr, mg, mb = 1, 1, 1
    if FR.get_cmod then mr, mg, mb = FR.get_cmod() end
    cache.mr, cache.mg, cache.mb = mr, mg, mb
    cache.er, cache.eg, cache.eb = er, eg, eb
    cache.tinted = tinted
    local a
    if alpha_tinted then
        a = render.GetBlend()
        render.SetBlend(a * ca / 255)
    end
    if not only_tr then
        local list = cache.lists[false]
        draw_list(ent, list, fb.m, cache)
        if FR.has_flash and lit_by_flashlight(ent) then
            if not cache.flash then
                cache.flash = function() draw_list(ent, cache.lists.flash, cache.fb.m, cache) end
            end
            render.RenderFlashlights(cache.flash)
        end
        local marks = ent.gmo_decals
        if marks and not is_vm and not G.ov_MaterialOverride and not G.ov_ModelMaterialOverride then
            local bms = fb.m
            for k = 1, #marks do
                local d = marks[k]
                if d.b == ALWAYS_BP or ent:GetBodygroup(d.b) == d.m then
                    local M = bms[d.bone]
                    if M == nil then
                        local bm = ent:GetBoneMatrix(d.bone)
                        M = bm and (bm * d.ptb) or false
                        bms[d.bone] = M
                    end
                    if M then
                        FR.push(M)
                        FR.setmat(d.mat)
                        d.mesh:Draw()
                        FR.pop()
                    end
                end
            end
        end
    end
    if only_tr or not flags or band(flags, 8) == 0 then
        draw_list(ent, cache.lists[true], fb.m, cache)
    end
    if alpha_tinted then
        render.SetBlend(a)
    end
end

-- client-side setters invalidate cached draw lists / bone matrices immediately
for _, name in ipairs({ "SetSubMaterial", "SetMaterial", "SetSkin", "SetBodygroup", "SetBodyGroups" }) do
    local f = G["ORIG_" .. name] or (old and old["ORIG_" .. name]) or meta[name]
    G["ORIG_" .. name] = f
    meta[name] = function(self, ...)
        local c = self.gmo_cache
        if c then c.next_check = 0 end
        return f(self, ...)
    end
end
do
    local f = G.ORIG_SetBonePosition or (old and old.ORIG_SetBonePosition) or meta.SetBonePosition
    G.ORIG_SetBonePosition = f
    if f then
        meta.SetBonePosition = function(self, bone, ...)
            self.gmo_bone_ov_frame = FrameNumber()
            local c = self.gmo_cache
            if c then
                if bone and bone ~= 0 then c.ext_manip = true end
                if c.fb then
                    c.fb.valid = false
                    local m = c.fb.m
                    for k in pairs(m) do m[k] = nil end
                end
            end
            return f(self, bone, ...)
        end
    end
end
do
    local f = G.ORIG_SetPoseParameter or (old and old.ORIG_SetPoseParameter) or meta.SetPoseParameter
    G.ORIG_SetPoseParameter = f
    if f then
        meta.SetPoseParameter = function(self, name, val, ...)
            local c = self.gmo_cache
            if c and val ~= nil then
                local pv = c.pp
                local prev = pv[name]
                if prev == nil or abs_(val - prev) > 1e-4 then
                    pv[name] = val
                    if c.fb and not (c.info and (c.info.single_bone or c.info.is_lod1)) then c.fb.valid = false end
                    local emap = c.st and c.st.ext_pose_map
                    if emap and emap[string.lower(tostring(name))] ~= nil then
                        c.next_check = 0
                    end
                end
            end
            return f(self, name, val, ...)
        end
    end
end
for _, name in ipairs({ "ManipulateBoneAngles", "ManipulateBonePosition", "ManipulateBoneScale" }) do
    local f = G["ORIG_" .. name] or (old and old["ORIG_" .. name]) or meta[name]
    G["ORIG_" .. name] = f
    if f then
        meta[name] = function(self, bone, ...)
            local c = self.gmo_cache
            if c then
                if c.fb then c.fb.valid = false end
                if bone and bone ~= 0 then c.ext_manip = true; c.next_check = 0 end
            end
            return f(self, bone, ...)
        end
    end
end

-- ------------------------------------------------------------------ bullet marks
-- The game keeps an entity's decals on the mesh of the shipped model and draws them with it; a streamed model
-- shows the stream instead, so the game's bullet holes never appear on it. The marks are made here, on the
-- stream's own triangles: the server tells where a bullet stopped on a streamed model (server.lua, one small
-- message), the stream surface is looked for along the bullet's path around that point, and the triangles
-- under a square the size of the game's decal are cut to it and drawn over the stream with the game's decal
-- material. The triangles of a model are read again from its stream file when its first mark is asked for
-- (a few milliseconds per frame, nothing is kept while nobody shoots) and dropped two minutes after the last.
local MARK_MAX, MARK_TOTAL = 24, 256    -- marks per entity and in all; the oldest goes
local MARK_REACH = 8                    -- the surface is looked for this far before and after the reported hit
local MARK_CELL = 6                     -- side of the cells the triangles are sorted into
local MARK_KEEP = 120                   -- seconds the triangles of a model stay in memory after its last mark
local MARK_NAMES = { [67] = "Impact.Concrete", [77] = "Impact.Metal", [86] = "Impact.Metal", [71] = "Impact.Metal",
                     [80] = "Impact.Metal", [87] = "Impact.Wood", [89] = "Impact.Glass", [84] = "Impact.Concrete",
                     [68] = "Impact.Sand", [78] = "Impact.Sand", [70] = "Impact.Flesh", [66] = "Impact.Flesh",
                     [72] = "Impact.AlienFlesh", [65] = "Impact.Antlion" }
local marks_all = {}                    -- every mark, oldest first
local mark_queue = {}                   -- hits waiting for the triangles of their model
local mark_deadline = 0
local min_, max_ = math.min, math.max

-- One group of a stream ready for short rays: its vertices, its triangles (three vertex numbers each, the
-- degenerate joins of the strips left out) and, per cell of a grid, the triangles that touch it.
local function index_group(X, Y, Z, C, chunks_len, yield)
    local T, nt = {}, 0
    local o = 0
    for _, len in ipairs(chunks_len) do
        for c = o + 1, o + len - 2 do
            local i0, i1, i2 = C[c], C[c + 1], C[c + 2]
            if i0 ~= i1 and i1 ~= i2 and i0 ~= i2 then
                T[nt + 1], T[nt + 2], T[nt + 3] = i0, i1, i2
                nt = nt + 3
            end
        end
        o = o + len
    end
    local x0, y0, z0, x1, y1, z1 = math.huge, math.huge, math.huge, -math.huge, -math.huge, -math.huge
    for i = 1, #X do
        local x, y, z = X[i], Y[i], Z[i]
        if x < x0 then x0 = x end
        if x > x1 then x1 = x end
        if y < y0 then y0 = y end
        if y > y1 then y1 = y end
        if z < z0 then z0 = z end
        if z > z1 then z1 = z end
    end
    local cell = MARK_CELL
    if nt > 0 and max_(x1 - x0, y1 - y0, z1 - z0) / cell > 1000 then cell = max_(x1 - x0, y1 - y0, z1 - z0) / 1000 end
    local cells, big = {}, {}
    for t = 1, nt, 3 do
        local i0, i1, i2 = T[t], T[t + 1], T[t + 2]
        local ax, bx = floor((min_(X[i0], X[i1], X[i2]) - x0) / cell), floor((max_(X[i0], X[i1], X[i2]) - x0) / cell)
        local ay, by = floor((min_(Y[i0], Y[i1], Y[i2]) - y0) / cell), floor((max_(Y[i0], Y[i1], Y[i2]) - y0) / cell)
        local az, bz = floor((min_(Z[i0], Z[i1], Z[i2]) - z0) / cell), floor((max_(Z[i0], Z[i1], Z[i2]) - z0) / cell)
        if (bx - ax + 1) * (by - ay + 1) * (bz - az + 1) > 27 then
            big[#big + 1] = t           -- a triangle across many cells: looked at every time
        else
            for cx = ax, bx do
                for cy = ay, by do
                    for cz = az, bz do
                        local key = cx + cy * 1024 + cz * 1048576
                        local l = cells[key]
                        if l then l[#l + 1] = t else cells[key] = { t } end
                    end
                end
            end
        end
        if yield and t % 6000 == 1 then yield() end
    end
    return { X = X, Y = Y, Z = Z, T = T, cells = cells, big = big, x0 = x0, y0 = y0, z0 = z0,
             x1 = x1, y1 = y1, z1 = z1, cell = cell }
end

-- fn(t) for every triangle whose cells the box touches, each once
local function each_near(gg, ax, ay, az, bx, by, bz, fn)
    local cell, cells = gg.cell, gg.cells
    local cx0, cx1 = max_(floor((ax - gg.x0) / cell), 0), min_(floor((bx - gg.x0) / cell), 1023)
    local cy0, cy1 = max_(floor((ay - gg.y0) / cell), 0), min_(floor((by - gg.y0) / cell), 1023)
    local cz0, cz1 = max_(floor((az - gg.z0) / cell), 0), min_(floor((bz - gg.z0) / cell), 1023)
    local seen = {}
    for cx = cx0, cx1 do
        for cy = cy0, cy1 do
            for cz = cz0, cz1 do
                local l = cells[cx + cy * 1024 + cz * 1048576]
                if l then
                    for k = 1, #l do
                        local t = l[k]
                        if not seen[t] then
                            seen[t] = true
                            fn(t)
                        end
                    end
                end
            end
        end
    end
    local big = gg.big
    for k = 1, #big do fn(big[k]) end
end

-- nearest triangle of the group a ray meets within tmax (group space): the distance and the triangle. The ray
-- walks the cells it crosses, nearest first, and stops at the first cell that holds a hit inside it.
local function ray_group(gg, ox, oy, oz, dx, dy, dz, tmax)
    local ex, ey, ez = ox + dx * tmax, oy + dy * tmax, oz + dz * tmax
    if max_(ox, ex) < gg.x0 or min_(ox, ex) > gg.x1 or max_(oy, ey) < gg.y0 or min_(oy, ey) > gg.y1
       or max_(oz, ez) < gg.z0 or min_(oz, ez) > gg.z1 then return nil end
    local X, Y, Z, T = gg.X, gg.Y, gg.Z, gg.T
    local best, bt
    local function try(t)
        local i0, i1, i2 = T[t], T[t + 1], T[t + 2]
        local ax, ay, az = X[i0], Y[i0], Z[i0]
        local e1x, e1y, e1z = X[i1] - ax, Y[i1] - ay, Z[i1] - az
        local e2x, e2y, e2z = X[i2] - ax, Y[i2] - ay, Z[i2] - az
        local hx, hy, hz = dy * e2z - dz * e2y, dz * e2x - dx * e2z, dx * e2y - dy * e2x
        local det = e1x * hx + e1y * hy + e1z * hz
        if det > 1e-9 or det < -1e-9 then
            local inv = 1 / det
            local tx, ty, tz = ox - ax, oy - ay, oz - az
            local u = (tx * hx + ty * hy + tz * hz) * inv
            if u >= 0 and u <= 1 then
                local qx, qy, qz = ty * e1z - tz * e1y, tz * e1x - tx * e1z, tx * e1y - ty * e1x
                local v = (dx * qx + dy * qy + dz * qz) * inv
                if v >= 0 and u + v <= 1 then
                    local tt = (e2x * qx + e2y * qy + e2z * qz) * inv
                    if tt >= 0 and tt <= tmax and (not best or tt < best) then best, bt = tt, t end
                end
            end
        end
    end
    local big = gg.big
    for k = 1, #big do try(big[k]) end
    local cell, cells = gg.cell, gg.cells
    local px, py, pz = (ox - gg.x0) / cell, (oy - gg.y0) / cell, (oz - gg.z0) / cell
    local ix, iy, iz = floor(px), floor(py), floor(pz)
    local sx, sy, sz = dx > 0 and 1 or -1, dy > 0 and 1 or -1, dz > 0 and 1 or -1
    local huge = math.huge
    -- distance along the ray to the next cell wall on each axis, and between walls
    local nx = dx ~= 0 and ((dx > 0 and (ix + 1 - px) or (px - ix)) * cell / (dx * sx)) or huge
    local ny = dy ~= 0 and ((dy > 0 and (iy + 1 - py) or (py - iy)) * cell / (dy * sy)) or huge
    local nz = dz ~= 0 and ((dz > 0 and (iz + 1 - pz) or (pz - iz)) * cell / (dz * sz)) or huge
    local wx = dx ~= 0 and cell / (dx * sx) or huge
    local wy = dy ~= 0 and cell / (dy * sy) or huge
    local wz = dz ~= 0 and cell / (dz * sz) or huge
    local t_in = 0
    while t_in <= tmax do
        local t_out = min_(nx, ny, nz)
        if ix >= 0 and ix < 1024 and iy >= 0 and iy < 1024 and iz >= 0 and iz < 1024 then
            local l = cells[ix + iy * 1024 + iz * 1048576]
            if l then
                for k = 1, #l do try(l[k]) end
                if best and best <= t_out then break end        -- nothing nearer can be in the cells further on
            end
        end
        if nx <= ny and nx <= nz then ix, nx = ix + sx, nx + wx
        elseif ny <= nz then iy, ny = iy + sy, ny + wy
        else iz, nz = iz + sz, nz + wz end
        t_in = t_out
    end
    return best, bt
end

-- the part of a polygon (u, v centred on the mark, then the position) with sign * coordinate <= 0.5
local function clip(poly, axis, sign)
    local out, n = {}, #poly
    for i = 1, n do
        local a, b = poly[i], poly[i % n + 1]
        local da, db = sign * a[axis] - 0.5, sign * b[axis] - 0.5
        if da <= 0 then out[#out + 1] = a end
        if (da < 0 and db > 0) or (da > 0 and db < 0) then
            local t = da / (da - db)
            out[#out + 1] = { a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t, a[3] + (b[3] - a[3]) * t,
                              a[4] + (b[4] - a[4]) * t, a[5] + (b[5] - a[5]) * t }
        end
    end
    return out
end

-- the triangles of the group under a square of side `size` centred on q (normal n), cut to the square:
-- a flat list of vertices { u, v, x, y, z }, three per triangle
local function mark_triangles(gg, qx, qy, qz, nx, ny, nz, size)
    local X, Y, Z, T = gg.X, gg.Y, gg.Z, gg.T
    local ux, uy, uz = 0, 0, 1
    if nz > 0.9 or nz < -0.9 then ux, uy, uz = 1, 0, 0 end
    local rx, ry, rz = uy * nz - uz * ny, uz * nx - ux * nz, ux * ny - uy * nx
    local rl = math.sqrt(rx * rx + ry * ry + rz * rz)
    rx, ry, rz = rx / rl, ry / rl, rz / rl
    local vx, vy, vz = ny * rz - nz * ry, nz * rx - nx * rz, nx * ry - ny * rx
    local depth = size * 0.6
    local out = {}
    local reach = size * 0.75           -- half the square's diagonal, with room
    each_near(gg, qx - reach, qy - reach, qz - reach, qx + reach, qy + reach, qz + reach, function(t)
        local i0, i1, i2 = T[t], T[t + 1], T[t + 2]
        local x0, y0, z0 = X[i0] - qx, Y[i0] - qy, Z[i0] - qz
        local x1, y1, z1 = X[i1] - qx, Y[i1] - qy, Z[i1] - qz
        local x2, y2, z2 = X[i2] - qx, Y[i2] - qy, Z[i2] - qz
        local d0, d1, d2 = x0 * nx + y0 * ny + z0 * nz, x1 * nx + y1 * ny + z1 * nz, x2 * nx + y2 * ny + z2 * nz
        if not ((d0 > -depth and d0 < depth) or (d1 > -depth and d1 < depth) or (d2 > -depth and d2 < depth)) then return end
        local u0, u1, u2 = (x0 * rx + y0 * ry + z0 * rz) / size, (x1 * rx + y1 * ry + z1 * rz) / size, (x2 * rx + y2 * ry + z2 * rz) / size
        if min_(u0, u1, u2) >= 0.5 or max_(u0, u1, u2) <= -0.5 then return end
        local v0, v1, v2 = (x0 * vx + y0 * vy + z0 * vz) / size, (x1 * vx + y1 * vy + z1 * vz) / size, (x2 * vx + y2 * vy + z2 * vz) / size
        if min_(v0, v1, v2) >= 0.5 or max_(v0, v1, v2) <= -0.5 then return end
        -- facing the mark (either winding: strips alternate), not edge-on
        local e1x, e1y, e1z = x1 - x0, y1 - y0, z1 - z0
        local e2x, e2y, e2z = x2 - x0, y2 - y0, z2 - z0
        local tx, ty, tz = e1y * e2z - e1z * e2y, e1z * e2x - e1x * e2z, e1x * e2y - e1y * e2x
        local tl = math.sqrt(tx * tx + ty * ty + tz * tz)
        if tl == 0 or math.abs(tx * nx + ty * ny + tz * nz) / tl <= 0.35 then return end
        local poly = { { u0, v0, X[i0], Y[i0], Z[i0] }, { u1, v1, X[i1], Y[i1], Z[i1] }, { u2, v2, X[i2], Y[i2], Z[i2] } }
        poly = clip(clip(clip(clip(poly, 1, 1), 1, -1), 2, 1), 2, -1)
        for k = 2, #poly - 1 do
            out[#out + 1] = poly[1]; out[#out + 1] = poly[k]; out[#out + 1] = poly[k + 1]
        end
    end)
    return out
end

local function index_group_tris(X, Y, Z, T0, T1, T2, nT, flip, yield)
    local T, nt = {}, 0
    if flip then
        for ti = 1, nT do
            T[nt + 1], T[nt + 2], T[nt + 3] = T0[ti], T2[ti], T1[ti]
            nt = nt + 3
        end
    else
        for ti = 1, nT do
            T[nt + 1], T[nt + 2], T[nt + 3] = T0[ti], T1[ti], T2[ti]
            nt = nt + 3
        end
    end
    local x0, y0, z0, x1, y1, z1 = math.huge, math.huge, math.huge, -math.huge, -math.huge, -math.huge
    for i = 1, #X do
        local x, y, z = X[i], Y[i], Z[i]
        if x < x0 then x0 = x end
        if x > x1 then x1 = x end
        if y < y0 then y0 = y end
        if y > y1 then y1 = y end
        if z < z0 then z0 = z end
        if z > z1 then z1 = z end
    end
    local cell = MARK_CELL
    if nt > 0 and max_(x1 - x0, y1 - y0, z1 - z0) / cell > 1000 then cell = max_(x1 - x0, y1 - y0, z1 - z0) / 1000 end
    local cells, big = {}, {}
    for t = 1, nt, 3 do
        local i0, i1, i2 = T[t], T[t + 1], T[t + 2]
        local ax, bx = floor((min_(X[i0], X[i1], X[i2]) - x0) / cell), floor((max_(X[i0], X[i1], X[i2]) - x0) / cell)
        local ay, by = floor((min_(Y[i0], Y[i1], Y[i2]) - y0) / cell), floor((max_(Y[i0], Y[i1], Y[i2]) - y0) / cell)
        local az, bz = floor((min_(Z[i0], Z[i1], Z[i2]) - z0) / cell), floor((max_(Z[i0], Z[i1], Z[i2]) - z0) / cell)
        if (bx - ax + 1) * (by - ay + 1) * (bz - az + 1) > 27 then
            big[#big + 1] = t
        else
            for cx = ax, bx do
                for cy = ay, by do
                    for cz = az, bz do
                        local key = cx + cy * 1024 + cz * 1048576
                        local l = cells[key]
                        if l then l[#l + 1] = t else cells[key] = { t } end
                    end
                end
            end
        end
        if yield and t % 6000 == 1 then yield() end
    end
    return { X = X, Y = Y, Z = Z, T = T, cells = cells, big = big, x0 = x0, y0 = y0, z0 = z0,
             x1 = x1, y1 = y1, z1 = z1, cell = cell }
end

function V9.expand_geo_marks(groups, nT, nP, T0, T1, T2, PX, PY, PZ, ikind, ext, ox, oy, oz, yield)
    if nT <= 0 then return end
    local BX, BY, BZ = PX, PY, PZ
    if ox ~= 0 or oy ~= 0 or oz ~= 0 then
        BX, BY, BZ = {}, {}, {}
        for i = 1, nP do BX[i], BY[i], BZ[i] = PX[i] + ox, PY[i] + oy, PZ[i] + oz end
    end
    groups[#groups + 1] = index_group_tris(BX, BY, BZ, T0, T1, T2, nT, false, yield)
    if ikind == 1 then
        local ax = ext.m_ax
        local c2 = 2 * (ext.m_c + (ax == 0 and ox or (ax == 1 and oy or oz)))
        local MX, MY, MZ = BX, BY, BZ
        if ax == 0 then MX = {}; for i = 1, nP do MX[i] = c2 - BX[i] end
        elseif ax == 1 then MY = {}; for i = 1, nP do MY[i] = c2 - BY[i] end
        else MZ = {}; for i = 1, nP do MZ[i] = c2 - BZ[i] end end
        groups[#groups + 1] = index_group_tris(MX, MY, MZ, T0, T1, T2, nT, true, yield)
    elseif ikind == 2 then
        local ax, Nfold = ext.r_ax, ext.r_N
        local cx0, cy0, cz0 = ext.r_cx + ox, ext.r_cy + oy, ext.r_cz + oz
        for step = 1, Nfold - 1 do
            local ang = 2 * pi_ * step / Nfold
            local ca, sa = cos_(ang), sin_(ang)
            local RX, RY, RZ = {}, {}, {}
            if ax == 0 then
                for i = 1, nP do local dy, dz = BY[i] - cy0, BZ[i] - cz0; RX[i], RY[i], RZ[i] = BX[i], cy0 + ca * dy - sa * dz, cz0 + sa * dy + ca * dz end
            elseif ax == 1 then
                for i = 1, nP do local dx, dz = BX[i] - cx0, BZ[i] - cz0; RX[i], RY[i], RZ[i] = cx0 + ca * dx - sa * dz, BY[i], cz0 + sa * dx + ca * dz end
            else
                for i = 1, nP do local dx, dy = BX[i] - cx0, BY[i] - cy0; RX[i], RY[i], RZ[i] = cx0 + ca * dx - sa * dy, cy0 + sa * dx + ca * dy, BZ[i] end
            end
            groups[#groups + 1] = index_group_tris(RX, RY, RZ, T0, T1, T2, nT, false, yield)
        end
    end
end

function V9.load_geometry_section(groups, ext_streams, refs, metas, streams, blob, pos_q, local_defs, yield)
    local ext_defs = {}
    for ei, epath in pairs(ext_streams) do
        ext_defs[ei] = V9.load_ext_defs(epath, yield, true)
    end
    for i = 1, #refs do
        local rf = refs[i]
        local dmap = rf.ext_idx < 0 and local_defs or ext_defs[rf.ext_idx]
        local d = dmap and dmap[rf.def_id]
        if d and d.nT > 0 then
            V9.expand_geo_marks(groups, d.nT, d.nP, d.T0, d.T1, d.T2, d.PX, d.PY, d.PZ,
                                d.ikind, d.ext, rf.dx, rf.dy, rf.dz, yield)
        end
    end
    local cur = { op = 0, ex = 0, p = 0, f = 0, uf = 0, nb = 0, ub = 0 }
    for i = 1, #metas do
        local g = metas[i]
        if g.nT > 0 then
            local T0, T1, T2, PX, PY, PZ = V9.decode_conn_pos(
                blob, streams.op_base, cur, g.nop, g.nP, pos_q, streams.ex_all,
                streams.px_all, streams.py_all, streams.pz_all, yield)
            V9.expand_geo_marks(groups, g.nT, g.nP, T0, T1, T2, PX, PY, PZ, g.ikind, g.ext, 0, 0, 0, yield)
        end
    end
end

function V9.load_geometry(raw, st, yield, ver)
    local def_blob, blob, alt_blob = "", "", ""
    if ver == 10 then
        local def_off, main_off, alt_off = V9.read_v10_offsets(raw)
        if def_off > 0 then def_blob = V9.read_parts(raw, def_off + 1, st.path, yield) end
        blob = V9.read_parts(raw, main_off + 1, st.path, yield)
        if alt_off > 0 then alt_blob = V9.read_parts(raw, alt_off + 1, st.path, yield) end
    else
        local pos
        def_blob, pos = V9.read_parts(raw, 6, st.path, yield)
        blob = V9.read_parts(raw, pos, st.path, yield)
    end
    raw = nil
    yield()
    local local_defs = #def_blob > 0 and V9.decode_def_blob(def_blob, yield, true) or nil
    def_blob = nil
    local info, spos = V9.parse_main_header(blob)
    local streams = V9.read_chunk_streams(blob, spos, info.metas, yield)
    local groups = {}
    V9.load_geometry_section(groups, info.ext_streams, info.refs, info.metas, streams, blob, info.posq, local_defs, yield)
    blob, streams = nil, nil
    if #alt_blob > 0 then
        local ext_a, refs_a, metas_a, spos_a = V9.parse_body_section(alt_blob, 1)
        local streams_a = V9.read_chunk_streams(alt_blob, spos_a, metas_a, yield)
        V9.load_geometry_section(groups, ext_a, refs_a, metas_a, streams_a, alt_blob, info.posq, local_defs, yield)
    end
    return groups
end

-- the triangles of every group of a stream, read from its file again (only the positions and the strips)
local function load_geometry(st, yield)
    local raw = file.Read(st.path, "GAME")
    local ver = stream_version(raw)
    if not ver then error("missing or bad stream " .. tostring(st.path)) end
    if ver == 9 or ver == 10 then return V9.load_geometry(raw, st, yield, ver) end
    local blob = stream_blob(raw, ver, st.path)
    raw = nil
    yield()
    local info, d = decode(blob, yield)
    blob = nil
    local groups = {}
    local vbase, ibase, cp = 0, 0, 0
    local pref, px, py, pz, idx = d.pref, d.px, d.py, d.pz, d.idx
    local POS_Q = info.posq
    local INVP = 1 / POS_Q
    for gi, g in ipairs(info.groups) do
        local C, FP = strip_places(idx, ibase, g.chunks_len, ver)
        local X, Y, Z = {}, {}, {}
        local x, y, z = 0, 0, 0
        for i = 1, g.nv do
            local r = pref[vbase + i]
            if r == 0 then
                cp = cp + 1
                local c = FP[i]
                if c then
                    local a, b, e = C[c - 1], C[c - 2], C[c - 3]
                    x, y, z = (X[a] + X[b] - X[e]) * INVP, (Y[a] + Y[b] - Y[e]) * INVP, (Z[a] + Z[b] - Z[e]) * INVP
                end
                x = x + px[cp]; y = y + py[cp]; z = z + pz[cp]
                X[i], Y[i], Z[i] = x * POS_Q, y * POS_Q, z * POS_Q
            else
                X[i], Y[i], Z[i] = X[i - r], Y[i - r], Z[i - r]
            end
        end
        yield()
        groups[gi] = index_group(X, Y, Z, C, g.chunks_len, yield)
        vbase = vbase + g.nv
        ibase = ibase + g.nidx
    end
    return groups
end

local function drop_mark(ent, k)
    local m = table.remove(ent.gmo_decals, k)
    if m then
        m.mesh:Destroy()
        for j = 1, #marks_all do
            if marks_all[j] == m then table.remove(marks_all, j) break end
        end
    end
end
local function clear_marks(ent)
    while ent.gmo_decals and #ent.gmo_decals > 0 do drop_mark(ent, 1) end
end

-- hit: the bullet's path in the space of each group that was drawn when it arrived ({ ox, oy, oz, dx, dy, dz,
-- scale } per group number), and what it hit (MAT_*)
local function make_mark(ent, st, hit)
    local best
    for gi, r in pairs(hit.rays) do
        local gg = st.geo[gi]
        if gg then
            local t, tri = ray_group(gg, r[1], r[2], r[3], r[4], r[5], r[6], 2 * MARK_REACH * r[7])
            if t and (not best or t / r[7] < best.t) then best = { t = t / r[7], tl = t, gi = gi, r = r, tri = tri } end
        end
    end
    if not best then return end         -- no surface near the hit: the game would not have marked it either
    local gg, r = st.geo[best.gi], best.r
    local g = (st.info.groups_by_gi and st.info.groups_by_gi[best.gi]) or st.info.groups[best.gi]
    if not g then return end
    local X, Y, Z, T = gg.X, gg.Y, gg.Z, gg.T
    local qx, qy, qz = r[1] + r[4] * best.tl, r[2] + r[5] * best.tl, r[3] + r[6] * best.tl
    local i0, i1, i2 = T[best.tri], T[best.tri + 1], T[best.tri + 2]
    local e1x, e1y, e1z = X[i1] - X[i0], Y[i1] - Y[i0], Z[i1] - Z[i0]
    local e2x, e2y, e2z = X[i2] - X[i0], Y[i2] - Y[i0], Z[i2] - Z[i0]
    local nx, ny, nz = e1y * e2z - e1z * e2y, e1z * e2x - e1x * e2z, e1x * e2y - e1y * e2x
    local nl = math.sqrt(nx * nx + ny * ny + nz * nz)
    if nl == 0 then return end
    nx, ny, nz = nx / nl, ny / nl, nz / nl
    if nx * r[4] + ny * r[5] + nz * r[6] > 0 then nx, ny, nz = -nx, -ny, -nz end   -- towards where the bullet came from
    local name = util.DecalMaterial(MARK_NAMES[hit.mattype] or "Impact.Concrete")
    if not name or name == "" then name = util.DecalMaterial("Impact.Concrete") end
    local mat = name and name ~= "" and Material(name)
    if not mat or mat:IsError() then return end
    -- the game's decals are cut-outs of one sheet ("Subrect"); for models they name a material of their own
    local own = mat:GetString("$modelmaterial")
    if own and own ~= "" then
        local m2 = Material(own)
        if m2 and not m2:IsError() then mat = m2 end
    end
    local size = math.Clamp(mat:Width() * (mat:GetFloat("$decalscale") or 0.1), 3, 12) * r[7]
    local tris = mark_triangles(gg, qx, qy, qz, nx, ny, nz, size)
    if #tris == 0 then return end
    local obj = Mesh(mat)
    local vp, vn = Vector(), Vector(nx, ny, nz)
    mesh.Begin(obj, MATERIAL_TRIANGLES, #tris / 3 * 2)
    for pass = 1, 2 do                  -- both windings: whichever the game takes as the front shows
        for k = 1, #tris, 3 do
            for j = 0, 2 do
                local p = tris[k + (pass == 1 and j or 2 - j)]
                vp:SetUnpacked(p[3] + nx * 0.03, p[4] + ny * 0.03, p[5] + nz * 0.03)
                mesh.Position(vp)
                mesh.Normal(vn)
                mesh.TexCoord(0, p[1] + 0.5, p[2] + 0.5)
                mesh.Color(255, 255, 255, 255)
                mesh.AdvanceVertex()
            end
        end
    end
    mesh.End()
    local marks = ent.gmo_decals
    if not marks then
        marks = {}
        ent.gmo_decals = marks
        ent:CallOnRemove("gmo_stream_marks", clear_marks)
    end
    if #marks >= MARK_MAX then drop_mark(ent, 1) end
    local m = { mesh = obj, mat = mat, bone = g.bone, ptb = g.ptb, b = g.b, m = g.m, ent = ent }
    marks[#marks + 1] = m
    marks_all[#marks_all + 1] = m
    if #marks_all > MARK_TOTAL then
        local oldest = marks_all[1]
        local list = IsValid(oldest.ent) and oldest.ent.gmo_decals
        local at
        for k = 1, #(list or {}) do if list[k] == oldest then at = k break end end
        if at then drop_mark(oldest.ent, at) else table.remove(marks_all, 1) end
    end
    G.marks_made = (G.marks_made or 0) + 1
end

-- pos, dir: where the bullet stopped and which way it flew (world); mattype: MAT_* of what it hit. The path is
-- taken into the space of the groups now, while the entity is where it was hit; the mark itself is made when
-- the triangles of the model are in memory (Think hook below)
function G.AddDecal(ent, pos, dir, mattype)
    if not cv_decals:GetBool() or not cv_enable:GetBool() or not IsValid(ent) or #mark_queue >= 64 then return end
    local mdl = ent:GetModel()
    local st = mdl and lookup(mdl)
    local cache = ent.gmo_cache
    if not st or not st.ready or st.geo_failed or not cache or not cache.lists then return end
    ent:SetupBones()
    local start = pos - dir * MARK_REACH
    local by_bone, rays, any = {}, {}, false
    for _, pass in ipairs({ false, true }) do
        for _, byb in ipairs(cache.lists[pass] or {}) do
            for _, it in ipairs(byb.items) do
                local g = it.g
                if g and (g.gis or g.gi) then
                    local r = by_bone[g.bone]
                    if r == nil then
                        r = false
                        local bm = ent:GetBoneMatrix(g.bone)
                        local inv = bm and (bm * g.ptb):GetInverse()
                        if inv then
                            local o = inv * start
                            local d = inv * (start + dir) - o
                            local len = d:Length()
                            if len > 0 then r = { o.x, o.y, o.z, d.x / len, d.y / len, d.z / len, len } end
                        end
                        by_bone[g.bone] = r
                    end
                    if r then
                        if g.gis then
                            for j = 1, #g.gis do rays[g.gis[j]] = r end
                        elseif not rays[g.gi] then
                            rays[g.gi] = r
                        end
                        any = true
                    end
                end
            end
        end
    end
    if any then mark_queue[#mark_queue + 1] = { ent = ent, st = st, rays = rays, mattype = mattype, t = RealTime() } end
end

hook.Add("Think", "gmo_stream_marks", function()
    if #mark_queue == 0 then return end
    mark_deadline = SysTime() + 0.002
    local k = 1
    while k <= #mark_queue do
        local hit = mark_queue[k]
        local st = hit.st
        if not IsValid(hit.ent) or RealTime() - hit.t > 8 or st.geo_failed then
            table.remove(mark_queue, k)
        elseif st.geo then
            table.remove(mark_queue, k)
            st.geo_used = RealTime()
            local t1 = SysTime()
            local ok, err = pcall(make_mark, hit.ent, st, hit)
            if not ok then print("[GMOS] mark: " .. tostring(err)) end
            if SysTime() - t1 > (G.mark_worst or 0) then G.mark_worst = SysTime() - t1 end   -- slowest mark, seconds
            if SysTime() > mark_deadline then return end
        else
            k = k + 1
        end
    end
    -- the triangles of the first model waiting, a little per frame
    local hit = mark_queue[1]
    local st = hit and hit.st
    if not st then return end
    if not st.geo_co then
        st.geo_co = coroutine.create(function()
            return load_geometry(st, function() if SysTime() > mark_deadline then coroutine.yield() end end)
        end)
    end
    local t1 = SysTime()
    local ok, res = coroutine.resume(st.geo_co)
    G.mark_load = (G.mark_load or 0) + (SysTime() - t1)     -- time spent reading triangles, seconds
    G.mark_load_frames = (G.mark_load_frames or 0) + 1
    if not ok then
        st.geo_failed, st.geo_co = true, nil
        print("[GMOS] mark: " .. tostring(res))
    elseif coroutine.status(st.geo_co) == "dead" then
        st.geo, st.geo_used, st.geo_co = res, RealTime(), nil
    end
end)

net.Receive("gmo_stream_decal", function()
    local ent, pos, dir, mattype = net.ReadEntity(), net.ReadVector(), net.ReadNormal(), net.ReadUInt(8)
    local ok, err = pcall(G.AddDecal, ent, pos, dir, mattype)
    if not ok then print("[GMOS] mark: " .. tostring(err)) end
end)
-- impacts Lua itself asks for on this client (vehicle bases with their own bullets) go the same way
do
    local f = G.ORIG_Effect or (old and old.ORIG_Effect) or util.Effect
    G.ORIG_Effect = f
    if f then
        util.Effect = function(name, data, ...)
            if name == "Impact" and data and cv_decals:GetBool() then
                pcall(function()
                    local ent = data:GetEntity()
                    if not IsValid(ent) then return end
                    local dir = data:GetOrigin() - data:GetStart()
                    if dir:LengthSqr() == 0 then return end
                    dir:Normalize()
                    local sd = util.GetSurfaceData(data:GetSurfaceProp() or 0)
                    G.AddDecal(ent, data:GetOrigin(), dir, sd and sd.material or 0)
                end)
            end
            return f(name, data, ...)
        end
    end
end
do
    local f = G.ORIG_RemoveAllDecals or (old and old.ORIG_RemoveAllDecals) or meta.RemoveAllDecals
    G.ORIG_RemoveAllDecals = f
    if f then
        meta.RemoveAllDecals = function(self, ...)
            clear_marks(self)
            return f(self, ...)
        end
    end
end
G.marks = { index_group = index_group, ray_group = ray_group, cut = mark_triangles, load = load_geometry }

function meta:DrawModel(flags)
    if G.priming then return ORIG(self, flags) end
    if flags and band(flags, SHADOW_FLAGS) ~= 0 then return ORIG(self, flags) end
    local fn = FrameNumber()
    if fn ~= FR.num then update_frame(fn) end
    if not FR.en then return ORIG(self, flags) end
    -- Skip water reflection/refraction RTs (halves draw calls on water maps while keeping ARC9 _rt_* scopes!)
    if FR.get_rt then
        local rt = FR.get_rt()
        if rt then
            local is_w = FR.water_rt[rt]
            if is_w == nil then
                local rn = rt.GetName and string.lower(rt:GetName() or "") or ""
                is_w = (rn == "_rt_waterreflection" or rn == "_rt_waterrefraction")
                FR.water_rt[rt] = is_w
            end
            if is_w then return ORIG(self, flags) end
        end
    end
    local mdl = self:GetModel()
    if not mdl then return ORIG(self, flags) end
    local st = lookup(mdl)
    if not st then return ORIG(self, flags) end

    -- Squared camera distance & aim vector (nil in headless tests without EyePos/GetPos -> full LOD0+alt build)
    local dist2, ex, ey, ez, dx, dy, dz
    if self.GetPos and EyePos then
        local ep = self:GetPos()
        if FR.has_eye and ep and ep.Unpack then
            ex, ey, ez = ep:Unpack()
            dx, dy, dz = ex - FR.eyex, ey - FR.eyey, ez - FR.eyez
            dist2 = dx * dx + dy * dy + dz * dz
        elseif ep and ep.DistToSqr then
            dist2 = ep.x ~= nil and EyePos():DistToSqr(ep) or ep:DistToSqr(EyePos())
        end
    end

    if dist2 and dist2 > FR.far2 then return ORIG(self, flags) end

    if st.ver == nil then ensure_meta(st) end

    local only_tr = flags and band(flags, STUDIO_TRANSPARENCY) ~= 0

    -- Adaptive LOD1 + aim-prioritized single-slot scheduler for GMOS v10 when running in-game (dist2 ~= nil)
    if dist2 ~= nil and st.has_lod1 and FR.lod1_on then
        local cache = self.gmo_cache
        local in_lod1 = cache and cache.in_lod1
        local force_lod0 = cache and (cache.all_m0 == false or cache.ext_anim == true)
        local want_lod1
        if force_lod0 then
            want_lod1 = false
        elseif in_lod1 then
            want_lod1 = dist2 > FR.lod1_in2
        else
            want_lod1 = dist2 > FR.lod1_out2
        end
        if cache then cache.in_lod1 = want_lod1 end

        -- Fast-boot compact LOD1 first (single-slot, MAIN opaque pass only -> zero re-entry spikes!)
        if not st.lod1_ready and not st.lod1_failed then
            if not only_tr then
                local d = sqrt_(dist2)
                local dot = (FR.has_fwd and dx and d > 1e-3) and ((dx * FR.fwdx + dy * FR.fwdy + dz * FR.fwdz) / d) or 1
                local mult = dot > 0 and (1.5 - dot) or (2.5 - dot)
                SCH.submit(st, "lod1", d * mult, false)
                if not SCH.think_seen then SCH.tick(fn) end
            end
            if st.ready and not want_lod1 then
                st.last_draw = RealTime()
                return draw_stream(self, flags, st, false, false, ex, ey, ez)
            end
            if st.lod1_ready and want_lod1 then
                st.last_draw = RealTime()
                return draw_stream(self, flags, st, false, true, ex, ey, ez)
            end
            return ORIG(self, flags)
        end

        if want_lod1 and st.lod1_ready then
            st.last_draw = RealTime()
            return draw_stream(self, flags, st, false, true, ex, ey, ez)
        end

        -- Close-up (<= gmo_stream_lod1) or custom bodygroups / open doors: upgrade 1 car at a time (aim-prioritized)
        -- while drawing LOD1 seamlessly! Off-screen models (>81 deg off center & >160u) wait until looked toward.
        if not st.ready and not st.failed then
            if not only_tr then
                local d = sqrt_(dist2)
                local dot = (FR.has_fwd and dx and d > 1e-3) and ((dx * FR.fwdx + dy * FR.fwdy + dz * FR.fwdz) / d) or 1
                if force_lod0 or dist2 <= 25600 or dot >= 0.15 then
                    local mult = dot > 0 and (1.5 - dot) or (2.5 - dot)
                    SCH.submit(st, "lod0", d * mult, cache and cache.all_m0 == false or false)
                    if not SCH.think_seen then SCH.tick(fn) end
                end
            end
            if st.ready then
                st.last_draw = RealTime()
                return draw_stream(self, flags, st, false, false, ex, ey, ez)
            end
            if st.lod1_ready then
                st.last_draw = RealTime()
                return draw_stream(self, flags, st, false, true, ex, ey, ez)
            end
            return ORIG(self, flags)
        end
        if st.ready then
            st.last_draw = RealTime()
            return draw_stream(self, flags, st, false, false, ex, ey, ez)
        end
        return ORIG(self, flags)
    end

    -- Standard LOD0 path (models without LOD1 like wheels/props, gmo_stream_lod1 0, legacy v6-v9, or headless tests)
    if not st.ready and not st.failed then
        if dist2 == nil then
            -- Headless test path (no EyePos/GetPos): advance directly so legacy unit tests run deterministically
            SCH.deadline = SysTime() + cv_budget:GetFloat() * 0.001
            step(st, true)
        elseif not only_tr then
            local d = sqrt_(dist2)
            local dot = (FR.has_fwd and dx and d > 1e-3) and ((dx * FR.fwdx + dy * FR.fwdy + dz * FR.fwdz) / d) or 1
            local mult = dot > 0 and (1.5 - dot) or (2.5 - dot)
            SCH.submit(st, "lod0_boot", d * mult, self.GetBodygroup == nil)
            if not SCH.think_seen then SCH.tick(fn) end
        end
        return ORIG(self, flags)
    end
    if st.ready then
        st.last_draw = RealTime()
        return draw_stream(self, flags, st, false, false, ex, ey, ez)
    end
    return ORIG(self, flags)
end

-- Advance boot burst or single gameplay LOD0 upgrade per frame (aim-prioritized from DrawModel)
hook.Add("Think", "gmo_stream_sched", function()
    SCH.think_seen = true
    if not cv_enable:GetBool() then return end
    SCH.tick(FrameNumber())
end)

-- Persist any remaining queued GMC1 disk-cache files on exit / map change so Session 2 gets 100% cache hits
hook.Add("ShutDown", "gmo_stream_gmc_flush", function()
    pcall(GMC.flush_all)
end)

-- free short-lived decoded def tables quickly (5s TTL) & unused IMeshes after 5 minutes
timer.Create("gmo_stream_gc", 10, 0, function()
    local now = RealTime()
    local evicted = false
    for path, entry in pairs(G.def_cache) do
        if now - (entry.last_use or now) > 5 then G.def_cache[path] = nil; evicted = true end
    end
    for mdl, st in pairs(states) do
        if st and st.geo and now - (st.geo_used or now) > MARK_KEEP then st.geo = nil; evicted = true end
        if st and (st.ready or st.lod1_ready) and now - (st.last_draw or now) > 300 then
            if st.info then
                for _, g in ipairs(st.info.groups) do
                    for _, c in ipairs(g.chunks or {}) do c:Destroy() end
                    g.chunks = {}
                end
            end
            if st.lod1_info then
                for _, g in ipairs(st.lod1_info.groups) do
                    for _, c in ipairs(g.chunks or {}) do c:Destroy() end
                    g.chunks = {}
                end
            end
            states[mdl] = nil
            G.reset_lookup()
            evicted = true
        end
    end
    if evicted and collectgarbage then collectgarbage("step", 32) end
end)

-- view models: the engine draws them itself, without Lua's DrawModel. While the current model is streamed and
-- decoded, a RenderOverride draws the stream instead of the stand-in mesh; GMod still runs PreDrawViewModel,
-- ViewModelDrawn (attachments) and PostDrawViewModel (hands) around it, once. Set or cleared every frame,
-- before the draw: weapon switches change the model of the same view-model entity.
local function vm_override(self, flags)
    local st = self.gmo_vm_st
    if not st or not st.ready then return end
    st.last_draw = RealTime()
    draw_stream(self, flags, st, true, false)
end
hook.Add("PreDrawViewModel", "gmo_stream_vm", function(vm)
    if not IsValid(vm) then return end
    local mdl = cv_enable:GetBool() and vm:GetModel()
    local st = mdl and mdl ~= "" and lookup(mdl) or nil
    if st and not st.ready and not st.failed then
        local fn = FrameNumber()
        if SCH.vm_frame ~= fn then
            SCH.vm_frame = fn
            if st.ver == nil then ensure_meta(st) end
            SCH.deadline = SysTime() + cv_budget:GetFloat() * 0.001
            step(st, false)
        end
    end
    if st and st.ready then
        vm.gmo_vm_st = st
        if vm.RenderOverride == nil then vm.RenderOverride = vm_override end
    elseif vm.RenderOverride == vm_override then
        vm.RenderOverride = nil
    end
end)

-- decode the view models of the weapons the player carries before they are drawn (one slice per frame, only when idle):
-- otherwise the stand-in mesh shows in the hand for a moment at the first draw
local warm_next = 0
hook.Add("Think", "gmo_stream_warm", function()
    local now = RealTime()
    if now < warm_next or SCH.a_st ~= nil or not cv_enable:GetBool() then return end
    local ply = LocalPlayer()
    if not IsValid(ply) then return end
    for _, w in ipairs(ply:GetWeapons()) do
        local m = w.GetWeaponViewModel and w:GetWeaponViewModel()
        local st = m and m ~= "" and lookup(m) or nil
        if st and not st.ready and not st.failed then
            local fn = FrameNumber()
            if SCH.vm_frame ~= fn then
                SCH.vm_frame = fn
                if st.ver == nil then ensure_meta(st) end
                SCH.deadline = SysTime() + cv_upgrade_ms:GetFloat() * 0.001
                step(st, false)
            end
            return
        end
    end
    warm_next = now + 1
end)

-- entities the engine draws without Lua (props, gibs): route them through DrawModel
hook.Add("OnEntityCreated", "gmo_stream", function(ent)
    timer.Simple(0, function()
        if not IsValid(ent) or ent.RenderOverride then return end
        local mdl = ent:GetModel()
        if not mdl or not G.manifest[string.lower(mdl)] then return end
        if ent:IsScripted() then return end   -- scripted entities draw through their Draw -> DrawModel
        ent.RenderOverride = function(self, flags) self:DrawModel(flags) end
    end)
end)

if GMOS_PENDING_MANIFEST_PATH then
    local raw_m = file.Read(GMOS_PENDING_MANIFEST_PATH, "GAME")
    local tbl_m = raw_m and util.JSONToTable and util.JSONToTable(raw_m)
    if tbl_m then G.AddManifest(tbl_m) end
    GMOS_PENDING_MANIFEST_PATH = nil
end
if GMOS_PENDING_MANIFEST then G.AddManifest(GMOS_PENDING_MANIFEST) end
GMOS_PENDING_MANIFEST = nil
