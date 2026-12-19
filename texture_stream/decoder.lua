-- GMOT v2 & v3 decoder: wavelet (v2) + 8x8 Intra-DCT (v3) -> DXT1/DXT5/raw VTF bytes
-- GMod Addon Optimizer texture stream. Part of the shared runtime (see runtime.lua).
GMOT = GMOT or {}
-- cooperative pause point: the runtime sets it to a budget check that coroutine.yield()s
local Y = function() end
function GMOT.SetYield(f) Y = f or function() end end

do -- ---------------------------------------------------------------- GMOT v2 decoder (backward compat)
local byte, char, floor, sqrt = string.byte, string.char, math.floor, math.sqrt
local concat = table.concat
local S2 = sqrt(2)
local A, B, C = 1 / S2, 0.25 * S2, S2

local function u16(s, p) local a, b = byte(s, p, p + 1); return a + b * 256 end
local function u32(s, p) local a, b, c, d = byte(s, p, p + 3); return a + b * 256 + c * 65536 + d * 16777216 end
local function f32(s, p)
    local a, b, c, d = byte(s, p, p + 3)
    local sign = d >= 128 and -1 or 1
    local e = (d % 128) * 2 + floor(c / 128)
    local m = (c % 128) * 65536 + b * 256 + a
    if e == 0 then return sign * m * 2 ^ -149 end
    return sign * (1 + m / 8388608) * 2 ^ (e - 127)
end

-- band -> flat table (0-based index i at [i + 1]) of dequantized values; zeros noise-filled when the band has a map
local TILE, AMPK = 8, 0.6 / 8 * sqrt(3)
local LA, LC, M32 = 1664525, 1013904223, 4294967296
local function read_band(s, pos, w2, h2, st, index)
    GMOT.where = "read_band"
    local n = w2 * h2
    local out = {}
    local t = byte(s, pos); pos = pos + 1
    local amps, th, tw
    if t >= 16 then
        t = t - 16
        th, tw = math.max(1, floor(h2 / TILE)), math.max(1, floor(w2 / TILE))
        amps = {}
        for i = 1, th * tw do amps[i] = byte(s, pos + i - 1) * AMPK * st end
        pos = pos + th * tw
    end
    if t == 0 then
        for i = 1, n do out[i] = 0 end
        return out, pos
    end
    local wide = t == 2
    local p0 = wide and (pos - 2) or (pos - 1)
    if not amps then
        for y = 0, h2 - 1 do
            local r = y * w2
            if wide then
                for i = r + 1, r + w2 do
                    local a, b = byte(s, p0 + 2 * i, p0 + 2 * i + 1)
                    local v = a + b * 256
                    if v > 32767 then v = v - 65536 end
                    out[i] = v * st
                end
            else
                for i = r + 1, r + w2 do
                    local v = byte(s, p0 + i)
                    if v > 127 then v = v - 256 end
                    out[i] = v * st
                end
            end
            if y % 16 == 15 then Y() end
        end
    else
        local x = (index * 2654435761 + 12345) % M32
        local i = 0
        for y = 0, h2 - 1 do
            if y % 16 == 15 then Y() end
            local ty = floor(y / TILE); if ty >= th then ty = th - 1 end
            local trow = ty * tw
            for xx = 0, w2 - 1 do
                i = i + 1
                x = (LA * x + LC) % M32
                local v
                if wide then
                    local a, b = byte(s, p0 + 2 * i, p0 + 2 * i + 1)
                    v = a + b * 256
                    if v > 32767 then v = v - 65536 end
                else
                    v = byte(s, p0 + i)
                    if v > 127 then v = v - 256 end
                end
                if v == 0 then
                    local tx = floor(xx / TILE); if tx >= tw then tx = tw - 1 end
                    out[i] = (2 * x / M32 - 1) * amps[trow + tx + 1]
                else
                    out[i] = v * st
                end
            end
        end
    end
    return out, pos + (wide and 2 * n or n)
end

-- one synthesis level: LL, LH, HL, HH (h2 x w2) -> image (2h2 x 2w2); every table is written in order
local function vsynth(Sb, Db, w2, h2)
    GMOT.where = "vsynth"
    local O = {}
    for k = 0, h2 - 1 do
        if k % 16 == 15 then Y() end
        local r = k * w2
        local rp = (k > 0) and (r - w2) or r
        local rn = (k < h2 - 1) and (r + w2) or r
        local ro = 2 * r
        for x = 1, w2 do
            O[ro + x] = Sb[r + x] * A - B * (Db[rp + x] + Db[r + x])
        end
        ro = ro + w2
        if k < h2 - 1 then
            for x = 1, w2 do
                local d = Db[r + x]
                local e1 = Sb[rn + x] * A - B * (d + Db[rn + x])
                O[ro + x] = d * C + 0.5 * (O[ro - w2 + x] + e1)
            end
        else
            for x = 1, w2 do
                O[ro + x] = Db[r + x] * C + O[ro - w2 + x]
            end
        end
    end
    return O
end

local function synth(LL, LH, HL, HH, w2, h2)
    GMOT.where = "synth"
    local lo = vsynth(LL, LH, w2, h2)
    local hi = vsynth(HL, HH, w2, h2)
    local out = {}
    local w = 2 * w2
    for y = 0, 2 * h2 - 1 do
        if y % 16 == 15 then Y() end
        local r = y * w2
        local ro = y * w - 1
        local d0 = hi[r + 1]
        local e = lo[r + 1] * A - B * (d0 + d0)
        for i = 1, w2 do
            local d = hi[r + i]
            local en
            if i < w2 then en = lo[r + i + 1] * A - B * (d + hi[r + i + 1]) else en = e end
            out[ro + 2 * i] = e
            out[ro + 2 * i + 1] = d * C + 0.5 * (e + en)
            e = en
        end
    end
    return out
end

local function down2(p, w, h)
    GMOT.where = "down2"
    local nw, nh = math.max(1, floor(w / 2)), math.max(1, floor(h / 2))
    local out = {}
    if w > 1 and h > 1 then
        for y = 0, nh - 1 do
            local r0, r1, ro = 2 * y * w, (2 * y + 1) * w, y * nw
            for x = 1, nw do
                out[ro + x] = 0.25 * (p[r0 + 2 * x - 1] + p[r0 + 2 * x] + p[r1 + 2 * x - 1] + p[r1 + 2 * x])
            end
        end
    elseif h > 1 then
        for y = 0, nh - 1 do out[y + 1] = 0.5 * (p[2 * y + 1] + p[2 * y + 2]) end
    else
        for x = 1, nw do out[x] = 0.5 * (p[2 * x - 1] + p[2 * x]) end
    end
    return out, nw, nh
end

-- ---------------------------------------------------------------- DXT encoding of one level
local R, G, Bc, Al = {}, {}, {}, {}
local POW4 = { 1, 4, 16, 64, 1, 4, 16, 64, 1, 4, 16, 64, 1, 4, 16, 64 }
local function q5(v) v = floor(v * 31 / 255 + 0.5); if v < 0 then return 0 elseif v > 31 then return 31 end return v end
local function q6(v) v = floor(v * 63 / 255 + 0.5); if v < 0 then return 0 elseif v > 63 then return 63 end return v end

-- DXT5 alpha blocks of one level, at parts[1], parts[3], ... (a loop of its own: one trace per job)
local ROW = {}                  -- bytes of one block row of the level being written
local function encode_alpha(A_, w, h, by, bw)
    do
        for bx = 0, bw - 1 do
            local mna, mxa = 255, 0
            for j = 0, 3 do
                local y = by * 4 + j; if y >= h then y = h - 1 end
                for i = 0, 3 do
                    local x = bx * 4 + i; if x >= w then x = w - 1 end
                    local a = A_[y * w + x + 1] + 128
                    if a < 0 then a = 0 elseif a > 255 then a = 255 end
                    Al[j * 4 + i + 1] = a
                    if a < mna then mna = a end; if a > mxa then mxa = a end
                end
            end
            local a0, a1 = floor(mxa + 0.5), floor(mna + 0.5)
            local b0, b1, b2, b3, b4, b5 = 0, 0, 0, 0, 0, 0
            if a0 > a1 then
                local sc = 7 / (a0 - a1)
                local acc, mul = 0, 1
                for k = 1, 16 do
                    local p = floor((a0 - Al[k]) * sc + 0.5)
                    local ix = (p <= 0) and 0 or ((p >= 7) and 1 or (p + 1))
                    acc = acc + ix * mul
                    mul = mul * 8
                    if k == 8 then
                        b0 = acc % 256; acc = floor(acc / 256); b1 = acc % 256; b2 = floor(acc / 256)
                        acc, mul = 0, 1
                    end
                end
                b3 = acc % 256; acc = floor(acc / 256); b4 = acc % 256; b5 = floor(acc / 256)
            end
            local o = bx * 16
            ROW[o + 1], ROW[o + 2], ROW[o + 3], ROW[o + 4] = a0, a1, b0, b1
            ROW[o + 5], ROW[o + 6], ROW[o + 7], ROW[o + 8] = b2, b3, b4, b5
        end
    end
end

-- colour blocks of one level at parts[stride], parts[2 * stride], ...
local function encode_level(P, w, h, mode, by, bw, stride, off)
    local P1, P2, P3 = P[1], P[2], P[3]
    do
        for bx = 0, bw - 1 do
            -- gather 16 pixels (edge clamp), convert colour, clamp
            local sr, sg, sb = 0, 0, 0
            local mnr, mng, mnb, mxr, mxg, mxb = 255, 255, 255, 0, 0, 0
            for j = 0, 3 do
                local y = by * 4 + j; if y >= h then y = h - 1 end
                for i = 0, 3 do
                    local x = bx * 4 + i; if x >= w then x = w - 1 end
                    local idx = y * w + x + 1
                    local r, g, b
                    if mode == 1 then
                        r, g = P1[idx] + 128, P2[idx] + 128
                        if r < 0 then r = 0 elseif r > 255 then r = 255 end
                        if g < 0 then g = 0 elseif g > 255 then g = 255 end
                        local nx, ny = r / 127.5 - 1, g / 127.5 - 1
                        local nz = 1 - nx * nx - ny * ny
                        b = (nz > 0 and sqrt(nz) or 0) * 127.5 + 127.5
                    else
                        local yy = P1[idx] + 128
                        local co, cg = P2[idx], P3[idx]
                        local t = yy - cg
                        r, g, b = t + co, yy + cg, t - co
                        if r < 0 then r = 0 elseif r > 255 then r = 255 end
                        if g < 0 then g = 0 elseif g > 255 then g = 255 end
                        if b < 0 then b = 0 elseif b > 255 then b = 255 end
                    end
                    local k = j * 4 + i + 1
                    R[k], G[k], Bc[k] = r, g, b
                    sr, sg, sb = sr + r, sg + g, sb + b
                    if r < mnr then mnr = r end; if r > mxr then mxr = r end
                    if g < mng then mng = g end; if g > mxg then mxg = g end
                    if b < mnb then mnb = b end; if b > mxb then mxb = b end
                end
            end
            -- colour endpoints: bounding box diagonal from covariance signs, inset
            local mr, mg, mb = sr / 16, sg / 16, sb / 16
            local crg, cbg = 0, 0
            for k = 1, 16 do
                local dg = G[k] - mg
                crg = crg + (R[k] - mr) * dg
                cbg = cbg + (Bc[k] - mb) * dg
            end
            local hr, lr, hg, lg, hb, lb = mxr, mnr, mxg, mng, mxb, mnb
            if crg < 0 then hr, lr = mnr, mxr end
            if cbg < 0 then hb, lb = mnb, mxb end
            local ir, ig, ib = (hr - lr) / 16, (hg - lg) / 16, (hb - lb) / 16
            hr, hg, hb, lr, lg, lb = hr - ir, hg - ig, hb - ib, lr + ir, lg + ig, lb + ib
            local c0 = q5(hr) * 2048 + q6(hg) * 32 + q5(hb)
            local c1 = q5(lr) * 2048 + q6(lg) * 32 + q5(lb)
            local s0, s1, s2, s3 = 0, 0, 0, 0
            for it = 0, 1 do
                if c0 < c1 then c0, c1 = c1, c0 end
                local r0, g0, b0 = floor(c0 / 2048), floor(c0 / 32) % 64, c0 % 32
                local r1, g1, b1 = floor(c1 / 2048), floor(c1 / 32) % 64, c1 % 32
                r0, g0, b0 = r0 * 8 + floor(r0 / 4), g0 * 4 + floor(g0 / 16), b0 * 8 + floor(b0 / 4)
                r1, g1, b1 = r1 * 8 + floor(r1 / 4), g1 * 4 + floor(g1 / 16), b1 * 8 + floor(b1 / 4)
                local dr, dg, db = r1 - r0, g1 - g0, b1 - b0
                local dd = dr * dr + dg * dg + db * db
                if c0 == c1 or dd == 0 then
                    s0, s1, s2, s3 = 0, 0, 0, 0
                    break
                end
                local sc = 3 / dd
                -- selectors by projection; LS sums for refinement
                local a11, a22, a12 = 0, 0, 0
                local x1r, x1g, x1b, x2r, x2g, x2b = 0, 0, 0, 0, 0, 0
                s0, s1, s2, s3 = 0, 0, 0, 0
                for k = 1, 16 do
                    local t = floor(((R[k] - r0) * dr + (G[k] - g0) * dg + (Bc[k] - b0) * db) * sc + 0.5)
                    if t < 0 then t = 0 elseif t > 3 then t = 3 end
                    local ix = (t == 0) and 0 or ((t == 3) and 1 or (t + 1))
                    local v = ix * POW4[k]
                    if k <= 4 then s0 = s0 + v elseif k <= 8 then s1 = s1 + v elseif k <= 12 then s2 = s2 + v else s3 = s3 + v end
                    local wt = 1 - t / 3
                    local wu = 1 - wt
                    a11 = a11 + wt * wt; a22 = a22 + wu * wu; a12 = a12 + wt * wu
                    x1r, x1g, x1b = x1r + wt * R[k], x1g + wt * G[k], x1b + wt * Bc[k]
                    x2r, x2g, x2b = x2r + wu * R[k], x2g + wu * G[k], x2b + wu * Bc[k]
                end
                if it == 1 then break end
                local det = a11 * a22 - a12 * a12
                if det > 1e-6 or det < -1e-6 then
                    local e0r = (a22 * x1r - a12 * x2r) / det
                    local e0g = (a22 * x1g - a12 * x2g) / det
                    local e0b = (a22 * x1b - a12 * x2b) / det
                    local e1r = (a11 * x2r - a12 * x1r) / det
                    local e1g = (a11 * x2g - a12 * x1g) / det
                    local e1b = (a11 * x2b - a12 * x1b) / det
                    c0 = q5(e0r) * 2048 + q6(e0g) * 32 + q5(e0b)
                    c1 = q5(e1r) * 2048 + q6(e1g) * 32 + q5(e1b)
                else
                    break
                end
            end
            local o = bx * stride + off
            ROW[o + 1], ROW[o + 2], ROW[o + 3], ROW[o + 4] = c0 % 256, floor(c0 / 256), c1 % 256, floor(c1 / 256)
            ROW[o + 5], ROW[o + 6], ROW[o + 7], ROW[o + 8] = s0, s1, s2, s3
        end
    end
end

-- one DXT1/DXT5 level: per block row, the alpha and colour passes fill ROW, then it becomes strings
local function encode_dxt(P, w, h, mode, alpha, parts)
    GMOT.where = "encode_dxt"
    local bw, bh = math.max(1, floor((w + 3) / 4)), math.max(1, floor((h + 3) / 4))
    local stride = alpha and 16 or 8
    local n = bw * stride
    for by = 0, bh - 1 do
        Y()
        if alpha then encode_alpha(alpha, w, h, by, bw) end
        encode_level(P, w, h, mode, by, bw, stride, alpha and 8 or 0)
        for i = 1, n, 4000 do parts[#parts + 1] = char(unpack(ROW, i, math.min(n, i + 3999))) end
    end
end

-- uncompressed output (the source format): byte order per pixel as indices into { r, g, b, a, 255 }
local RAW = { [0] = { 1, 2, 3, 4 }, [1] = { 4, 3, 2, 1 }, [2] = { 1, 2, 3 }, [3] = { 3, 2, 1 },
              [12] = { 3, 2, 1, 4 }, [16] = { 3, 2, 1, 5 } }
local unpack = unpack or table.unpack
local function encode_raw(P, w, h, mode, alpha, order, parts)
    GMOT.where = "encode_raw"
    local P1, P2, P3 = P[1], P[2], P[3]
    local nc = #order
    local o1, o2, o3, o4 = order[1], order[2], order[3], order[4]
    local px = { 0, 0, 0, 255, 255 }
    local buf, nb = {}, 0
    for y = 0, h - 1 do
        if y % 16 == 15 then Y() end
        for x = 1, w do
            local idx = y * w + x
            local r, g, b
            if mode == 1 then
                r, g = P1[idx] + 128, P2[idx] + 128
                if r < 0 then r = 0 elseif r > 255 then r = 255 end
                if g < 0 then g = 0 elseif g > 255 then g = 255 end
                local nx, ny = r / 127.5 - 1, g / 127.5 - 1
                local nz = 1 - nx * nx - ny * ny
                b = (nz > 0 and sqrt(nz) or 0) * 127.5 + 127.5
            else
                local yy = P1[idx] + 128
                local co, cg = P2[idx], P3[idx]
                local t = yy - cg
                r, g, b = t + co, yy + cg, t - co
                if r < 0 then r = 0 elseif r > 255 then r = 255 end
                if g < 0 then g = 0 elseif g > 255 then g = 255 end
                if b < 0 then b = 0 elseif b > 255 then b = 255 end
            end
            px[1], px[2], px[3] = floor(r + 0.5), floor(g + 0.5), floor(b + 0.5)
            if alpha then
                local a = alpha[idx] + 128
                if a < 0 then a = 0 elseif a > 255 then a = 255 end
                px[4] = floor(a + 0.5)
            end
            buf[nb + 1], buf[nb + 2], buf[nb + 3] = px[o1], px[o2], px[o3]
            if nc == 4 then buf[nb + 4] = px[o4] end
            nb = nb + nc
            if nb >= 4000 then
                parts[#parts + 1] = char(unpack(buf, 1, nb))
                nb = 0
            end
        end
    end
    if nb > 0 then parts[#parts + 1] = char(unpack(buf, 1, nb)) end
end

-- ---------------------------------------------------------------- finer levels, row by row
-- The levels after the first chunk are synthesized two output rows at a time, straight from the band bytes:
-- same values in the same order as read_band + synth (the tests compare the bytes), without the band, low and
-- high tables of a whole level. A 2048 texture used to need 300-400 MB of Lua memory, now a fraction of it.
local function band_open(s, pos, w2, h2, st, index)
    local t = byte(s, pos); pos = pos + 1
    local b = { s = s, w2 = w2, st = st }
    if t >= 16 then
        t = t - 16
        local th, tw = math.max(1, floor(h2 / TILE)), math.max(1, floor(w2 / TILE))
        if t ~= 0 then
            local amps = {}
            for i = 1, th * tw do amps[i] = byte(s, pos + i - 1) * AMPK * st end
            b.amps, b.th, b.tw = amps, th, tw
            b.x = (index * 2654435761 + 12345) % M32
        end
        pos = pos + th * tw
    end
    b.kind = t                      -- 0: zeros, 1: int8, 2: int16
    b.p0 = (t == 2) and (pos - 2) or (pos - 1)
    return b
end

-- row y of the band into out[1..w2]; the rows of a band with noise are read in order (one generator per band)
local function band_row(b, y, out)
    local w2, kind = b.w2, b.kind
    if kind == 0 then
        for i = 1, w2 do out[i] = 0 end
        return
    end
    local s, st, amps = b.s, b.st, b.amps
    local base = y * w2
    if not amps then
        if kind == 2 then
            local q = b.p0 + 2 * base
            for i = 1, w2 do
                local a, c = byte(s, q + 2 * i, q + 2 * i + 1)
                local v = a + c * 256
                if v > 32767 then v = v - 65536 end
                out[i] = v * st
            end
        else
            local q = b.p0 + base
            for i = 1, w2 do
                local v = byte(s, q + i)
                if v > 127 then v = v - 256 end
                out[i] = v * st
            end
        end
        return
    end
    local x, th, tw = b.x, b.th, b.tw
    local ty = floor(y / TILE); if ty >= th then ty = th - 1 end
    local trow = ty * tw
    local wide = kind == 2
    local q = wide and (b.p0 + 2 * base) or (b.p0 + base)
    for i = 1, w2 do
        x = (LA * x + LC) % M32
        local v
        if wide then
            local a, c = byte(s, q + 2 * i, q + 2 * i + 1)
            v = a + c * 256
            if v > 32767 then v = v - 65536 end
        else
            v = byte(s, q + i)
            if v > 127 then v = v - 256 end
        end
        if v == 0 then
            local tx = floor((i - 1) / TILE); if tx >= tw then tx = tw - 1 end
            out[i] = (2 * x / M32 - 1) * amps[trow + tx + 1]
        else
            out[i] = v * st
        end
    end
    b.x = x
end

-- one plane of one level: the LL plane (h2 x w2) and its three bands as chunk strings
local function plane_open(LL, sLH, sHL, sHH, w2, h2, st, index)
    return { LL = LL, w2 = w2, h2 = h2,
             LH = band_open(sLH, 1, w2, h2, st, index + 1), HL = band_open(sHL, 1, w2, h2, st, index + 2),
             HH = band_open(sHH, 1, w2, h2, st, index + 3),
             lhc = {}, lhn = {}, hlc = {}, hln = {}, hhc = {}, hhn = {},
             loe = {}, lon = {}, loo = {}, hie = {}, hin = {}, hio = {} }
end

-- horizontal synthesis of one row (synth's inner loop) into out[o + 1 .. o + 2 * w2], times kk
local function hrow(lo, hi, w2, out, o, kk)
    local ro = o - 1
    local d0 = hi[1]
    local e = lo[1] * A - B * (d0 + d0)
    if kk == 1 then
        for i = 1, w2 do
            local d = hi[i]
            local en
            if i < w2 then en = lo[i + 1] * A - B * (d + hi[i + 1]) else en = e end
            out[ro + 2 * i] = e
            out[ro + 2 * i + 1] = d * C + 0.5 * (e + en)
            e = en
        end
    else
        for i = 1, w2 do
            local d = hi[i]
            local en
            if i < w2 then en = lo[i + 1] * A - B * (d + hi[i + 1]) else en = e end
            out[ro + 2 * i] = e * kk
            out[ro + 2 * i + 1] = (d * C + 0.5 * (e + en)) * kk
            e = en
        end
    end
end

-- output rows 2k and 2k + 1 of the plane into out at the offsets o0 and o1 (k = 0, 1, 2, ... in order)
local function plane_rows(p, k, out, o0, o1, kk)
    local w2, h2, LL = p.w2, p.h2, p.LL
    local lhc, hlc, hhc, loe, hie, loo, hio = p.lhc, p.hlc, p.hhc, p.loe, p.hie, p.loo, p.hio
    if k == 0 then
        band_row(p.LH, 0, lhc); band_row(p.HL, 0, hlc); band_row(p.HH, 0, hhc)
        for x = 1, w2 do
            local d = lhc[x]
            loe[x] = LL[x] * A - B * (d + d)
        end
        for x = 1, w2 do
            local d = hhc[x]
            hie[x] = hlc[x] * A - B * (d + d)
        end
    end
    if k < h2 - 1 then
        local lhn, hln, hhn, lon, hin = p.lhn, p.hln, p.hhn, p.lon, p.hin
        band_row(p.LH, k + 1, lhn); band_row(p.HL, k + 1, hln); band_row(p.HH, k + 1, hhn)
        local rn = (k + 1) * w2
        for x = 1, w2 do
            local d = lhc[x]
            local e1 = LL[rn + x] * A - B * (d + lhn[x])       -- the next even row
            lon[x] = e1
            loo[x] = d * C + 0.5 * (loe[x] + e1)
        end
        for x = 1, w2 do
            local d = hhc[x]
            local e1 = hln[x] * A - B * (d + hhn[x])
            hin[x] = e1
            hio[x] = d * C + 0.5 * (hie[x] + e1)
        end
        hrow(loe, hie, w2, out, o0, kk)
        hrow(loo, hio, w2, out, o1, kk)
        p.lhc, p.lhn, p.hlc, p.hln, p.hhc, p.hhn = lhn, lhc, hln, hlc, hhn, hhc
        p.loe, p.lon, p.hie, p.hin = lon, loe, hin, hie
    else
        for x = 1, w2 do
            loo[x] = lhc[x] * C + loe[x]
            hio[x] = hhc[x] * C + hie[x]
        end
        hrow(loe, hie, w2, out, o0, kk)
        hrow(loo, hio, w2, out, o1, kk)
    end
end

-- the last level of a decode (w x h, both multiples of 4), never held whole: every 4 rows of the planes become
-- one block row of the output and two rows of the next mip, which is written the same way while its sizes are
-- multiples of 4. Returns the level strings written (largest first) and the whole planes of the next mip.
local function stream_level(planes, n, w, h, kk, mode, has_alpha, raw, mips)
    GMOT.where = "stream"
    local LV = {}
    local cw, ch = w, h
    while #LV < mips and cw % 4 == 0 and ch % 4 == 0 do
        local bufs = {}
        for pi = 1, n do bufs[pi] = {} end
        LV[#LV + 1] = { w = cw, buf = bufs, fill = 0, parts = {} }
        cw, ch = cw / 2, ch / 2
    end
    local rest, rest_rows = nil, 0
    if #LV < mips then
        rest = {}
        for pi = 1, n do rest[pi] = {} end
    end
    local stride = has_alpha and 16 or 8
    local function flush(j)         -- level j has 4 rows
        local lv = LV[j]
        local bufs, lw, parts = lv.buf, lv.w, lv.parts
        if raw then
            encode_raw(bufs, lw, 4, mode, has_alpha and bufs[n] or nil, raw, parts)
        else
            local bw = lw / 4
            if has_alpha then encode_alpha(bufs[n], lw, 4, 0, bw) end
            encode_level(bufs, lw, 4, mode, 0, bw, stride, has_alpha and 8 or 0)
            local nb = bw * stride
            for i = 1, nb, 4000 do parts[#parts + 1] = char(unpack(ROW, i, math.min(nb, i + 3999))) end
        end
        if j >= mips then return end
        -- two rows of the next mip (down2's sums)
        local nw = lw / 2
        local nxt = LV[j + 1]
        local o = nxt and nxt.fill * nw or rest_rows * nw
        for pi = 1, n do
            local p = bufs[pi]
            local out = nxt and nxt.buf[pi] or rest[pi]
            for y = 0, 1 do
                local r0, r1, ro = 2 * y * lw, (2 * y + 1) * lw, o + y * nw
                for x = 1, nw do
                    out[ro + x] = 0.25 * (p[r0 + 2 * x - 1] + p[r0 + 2 * x] + p[r1 + 2 * x - 1] + p[r1 + 2 * x])
                end
            end
        end
        if nxt then
            nxt.fill = nxt.fill + 2
            if nxt.fill == 4 then nxt.fill = 0; flush(j + 1) end
        else
            rest_rows = rest_rows + 2
        end
    end
    local top = LV[1].buf
    for k = 0, h / 2 - 1 do
        local row = (2 * k) % 4
        for pi = 1, n do plane_rows(planes[pi], k, top[pi], row * w, (row + 1) * w, kk) end
        Y()
        if row == 2 then
            flush(1)
            GMOT.where = "stream"
            Y()
        end
    end
    local levels = {}
    for j = 1, #LV do levels[j] = concat(LV[j].parts); LV[j].parts = nil end
    return levels, rest, cw, ch
end

-- data: whole GMOT file string. Returns VTF bytes, stats table.
-- preview: true for the preview (largest side <= the encoder's preview size), or the number of finest levels to
-- leave out (1: half size); false/nil: full size
-- cache (optional table): a preview decode stores its planes in cache.planes (cache.level = levels left out);
-- a finer decode given that cache starts from them instead of decoding the first chunk again (same result)
function GMOT.Decode(data, preview, cache)
    local stats = {}
    local t0 = SysTime()
    assert(data:sub(1, 4) == "GMOT" and byte(data, 5) == 2, "not GMOT v2")
    local nch = byte(data, 6)
    local sizes, offs = {}, {}
    local p = 7
    for i = 1, nch do sizes[i] = u32(data, p); p = p + 4 end
    for i = 1, nch do offs[i] = p; p = p + sizes[i] end
    local function chunk(i)
        local t = SysTime()
        GMOT.where = "decompress"
        local c = util.Decompress(data:sub(offs[i], offs[i] + sizes[i] - 1))
        t = SysTime() - t
        if t > (GMOT.decompress_worst or 0) then GMOT.decompress_worst = t end
        assert(c, "decompress failed")
        Y()
        return c
    end
    local s = chunk(1)
    local w, h = u16(s, 1), u16(s, 3)
    local L, n, mode, cdrop, P = byte(s, 5, 9)
    local pos = 10
    local steps = {}
    for i = 1, n do steps[i] = f32(s, pos); pos = pos + 4 end
    local hlen = u32(s, pos); pos = pos + 4
    local header = s:sub(pos, pos + hlen - 1); pos = pos + hlen
    local out_fmt, mips = byte(s, pos, pos + 1); pos = pos + 2
    local t1 = SysTime()
    -- drop: finest levels left out (preview == true: the preview, P levels; a number: that many; else none)
    local drop = preview == true and P or math.min(tonumber(preview) or 0, P)
    local PL, from = {}, P
    if cache and cache.planes and (cache.level or -1) >= drop and (cache.level or 99) <= P then
        PL, from = cache.planes, cache.level   -- planes of an earlier, coarser decode of this blob
    else
        for pi = 1, n do
            local st = steps[pi]
            local LL
            LL, pos = read_band(s, pos, floor(w / 2 ^ L), floor(h / 2 ^ L), st, (pi - 1) * 64 + L * 4)
            for lvl = L, P + 1, -1 do
                local w2, h2 = floor(w / 2 ^ lvl), floor(h / 2 ^ lvl)
                local LH, HL, HH
                LH, pos = read_band(s, pos, w2, h2, st, (pi - 1) * 64 + lvl * 4 + 1)
                HL, pos = read_band(s, pos, w2, h2, st, (pi - 1) * 64 + lvl * 4 + 2)
                HH, pos = read_band(s, pos, w2, h2, st, (pi - 1) * 64 + lvl * 4 + 3)
                LL = synth(LL, LH, HL, HH, w2, h2)
            end
            PL[pi] = LL
        end
    end
    s = nil
    local has_alpha = n == ((mode == 1) and 2 or 3) + 1
    local raw = RAW[out_fmt]
    local kk = 1 / 2 ^ drop
    local out_mips = mips
    if drop > 0 and mips > 1 then out_mips = math.max(1, mips - drop) end
    -- finer levels: one chunk per (level, plane, band), levels P..1 coarse to fine, row by row
    local c = 2 + (P - from) * n * 3
    local slevels, srest, sw, sh
    for lvl = from, drop + 1, -1 do
        local w2, h2 = floor(w / 2 ^ lvl), floor(h / 2 ^ lvl)
        if lvl == drop + 1 and w2 % 2 == 0 and h2 % 2 == 0 then
            -- the last one goes straight to the output
            local planes = {}
            for pi = 1, n do
                planes[pi] = plane_open(PL[pi], chunk(c), chunk(c + 1), chunk(c + 2), w2, h2, steps[pi],
                                        (pi - 1) * 64 + lvl * 4)
                c = c + 3
            end
            stats.wavelet = SysTime() - t1
            slevels, srest, sw, sh = stream_level(planes, n, 2 * w2, 2 * h2, kk, mode, has_alpha, raw, out_mips)
            PL = nil
        else
            local nxt = {}
            local ww = 2 * w2
            for pi = 1, n do
                local pl = plane_open(PL[pi], chunk(c), chunk(c + 1), chunk(c + 2), w2, h2, steps[pi],
                                      (pi - 1) * 64 + lvl * 4)
                c = c + 3
                GMOT.where = "rows"
                local o = {}
                for k = 0, h2 - 1 do
                    if k % 8 == 7 then Y() end
                    plane_rows(pl, k, o, 2 * k * ww, (2 * k + 1) * ww, 1)
                end
                nxt[pi] = o
            end
            PL = nxt
        end
    end
    if drop > 0 and slevels then
        w, h = floor(w / 2 ^ drop), floor(h / 2 ^ drop)
        mips = out_mips
        header = header:sub(1, 16) .. char(w % 256, floor(w / 256), h % 256, floor(h / 256)) .. header:sub(21, 56)
            .. char(mips) .. header:sub(58)
    elseif drop > 0 then
        if cache and drop == P then
            -- the preview's planes (before the scaling below) start the finer decodes of this blob
            local copy = {}
            for pi = 1, n do
                local q, cp = PL[pi], {}
                for i = 1, #q do cp[i] = q[i] end
                copy[pi] = cp
                Y()
            end
            cache.planes, cache.level = copy, drop
        end
        local k = 1 / 2 ^ drop
        if cache and PL == cache.planes then    -- never scale the cached planes themselves
            local copy = {}
            for pi = 1, n do local q, cp = PL[pi], {}; for i = 1, #q do cp[i] = q[i] end; copy[pi] = cp end
            PL = copy
        end
        for pi = 1, n do local q = PL[pi]; for i = 1, #q do q[i] = q[i] * k end; Y() end
        w, h = floor(w / 2 ^ drop), floor(h / 2 ^ drop)
        if mips > 1 then mips = math.max(1, mips - drop) end
        header = header:sub(1, 16) .. char(w % 256, floor(w / 256), h % 256, floor(h / 256)) .. header:sub(21, 56)
            .. char(mips) .. header:sub(58)
    end
    local t2 = SysTime()
    if slevels then t2 = t1 + stats.wavelet else stats.wavelet = t2 - t1 end
    local P_ = PL
    local levels = slevels or {}
    local cw, ch = w, h
    if slevels then P_, cw, ch = srest, sw, sh end
    for m = #levels + 1, mips do
        local parts = {}
        if raw then
            encode_raw(P_, cw, ch, mode, has_alpha and P_[n] or nil, raw, parts)
        else
            encode_dxt(P_, cw, ch, mode, has_alpha and P_[n] or nil, parts)
        end
        GMOT.where = "concat level"
        levels[m] = concat(parts)
        if m < mips then
            local nw, nh
            for i = 1, n do P_[i], nw, nh = down2(P_[i], cw, ch) end
            cw, ch = nw, nh
        end
        Y()
    end
    stats.dxt = SysTime() - t2
    local order = { header }
    for m = mips, 1, -1 do order[#order + 1] = levels[m] end
    GMOT.where = "concat vtf"
    local vtf = concat(order)
    stats.total = SysTime() - t0
    stats.w, stats.h, stats.fmt, stats.mips = w, h, out_fmt, mips
    return vtf, stats
end
GMOT._DecodeV2 = GMOT.Decode
end -- end GMOT v2

do -- ---------------------------------------------------------------- GMOT v3 decoder
local byte, char, floor, sqrt, abs, max, min = string.byte, string.char, math.floor, math.sqrt, math.abs, math.max, math.min
local concat = table.concat
local band, rshift = bit.band, bit.rshift

local function u16(s, p) local a, b = byte(s, p, p + 1); return a + b * 256 end
local function u32(s, p) local a, b, c, d = byte(s, p, p + 3); return a + b * 256 + c * 65536 + d * 16777216 end
local function f32(s, p)
    local a, b, c, d = byte(s, p, p + 3)
    local sign = d >= 128 and -1 or 1
    local e = band(d, 127) * 2 + rshift(c, 7)
    local m = band(c, 127) * 65536 + b * 256 + a
    if e == 0 then return sign * m * 2 ^ -149 end
    return sign * (1 + m / 8388608) * 2 ^ (e - 127)
end

local C0 = 0.35355339059327376220
local C1 = 0.49039264020161522456
local C2 = 0.46193976625564337806
local C3 = 0.41573480615127261854
local C5 = 0.27778511650980111237
local C6 = 0.19134171618254488586
local C7 = 0.09754516100806413392
local CENTROID = 0.14

local ZZ8 = {
     1,  2,  9, 17, 10,  3,  4, 11,
    18, 25, 33, 26, 19, 12,  5,  6,
    13, 20, 27, 34, 41, 49, 42, 35,
    28, 21, 14,  7,  8, 15, 22, 29,
    36, 43, 50, 57, 58, 51, 44, 37,
    30, 23, 16, 24, 31, 38, 45, 52,
    59, 60, 53, 46, 39, 32, 40, 47,
    54, 61, 62, 55, 48, 56, 63, 64,
}
local ZZ8_ROW = {}
for k = 1, 64 do ZZ8_ROW[k] = rshift(ZZ8[k] - 1, 3) end

local QMAT = { [0] = {}, [1] = {}, [2] = {}, [3] = {} }
for u = 0, 7 do
    for v = 0, 7 do
        local idx = u * 8 + v + 1
        local s, s2 = u + v, u * u + v * v
        QMAT[0][idx] = (u == 0 and v == 0) and 0.50 or (0.60 + 0.20 * s + 0.035 * s2)
        QMAT[1][idx] = 0.80 + 0.22 * s + 0.030 * s2
        QMAT[2][idx] = 0.70 + 0.12 * s + 0.015 * s2
        QMAT[3][idx] = 0.75 + 0.24 * s + 0.040 * s2
    end
end
local QMAT_ZZ = { [0] = {}, [1] = {}, [2] = {}, [3] = {} }
for qid = 0, 3 do
    for k = 1, 64 do QMAT_ZZ[qid][k] = QMAT[qid][ZZ8[k]] end
end

local CODE_VAL = { 1, -1, 2, -2, 3, -3, 4, -4, 5, -5, 6, -6, 7, -7 }
local RAW3 = { [0] = { 1, 2, 3, 4 }, [1] = { 4, 3, 2, 1 }, [2] = { 1, 2, 3 }, [3] = { 3, 2, 1 },
               [12] = { 3, 2, 1, 4 }, [16] = { 3, 2, 1, 5 } }

local BTMP, BOUT, BDQ, BDQ_NZ = {}, {}, {}, {}
local REF_DDR, T_BUF, L_BUF, TR_BUF, Q_ZZ = {}, {}, {}, {}, {}
for i = 1, 64 do BTMP[i], BOUT[i], BDQ[i], BDQ_NZ[i], Q_ZZ[i] = 0, 0, 0, 0, 0 end
for i = 1, 17 do REF_DDR[i] = 0 end
for i = 1, 16 do TR_BUF[i] = 0 end
for i = 1, 8 do T_BUF[i], L_BUF[i] = 0, 0 end

-- Reusable plane pool & upsample scratch (cleared on idle via GMOT.ClearScratch to return RAM to 0)
local UP_TMP, POOL = {}, {}
local function pool_get()
    local n = #POOL
    if n > 0 then local t = POOL[n]; POOL[n] = nil; return t end
    return {}
end
local function pool_put(t)
    if t and #POOL < 8 then POOL[#POOL + 1] = t end
end
function GMOT.ClearScratch()
    UP_TMP = {}
    POOL = {}
end

local function idct_row(dq, o)
    local y0, y1, y2, y3 = dq[o + 1], dq[o + 2], dq[o + 3], dq[o + 4]
    local y4, y5, y6, y7 = dq[o + 5], dq[o + 6], dq[o + 7], dq[o + 8]
    local t0 = C0 * (y0 + y4)
    local t1 = C0 * (y0 - y4)
    local t2 = C2 * y2 + C6 * y6
    local t3 = C6 * y2 - C2 * y6
    local e0, e3 = t0 + t2, t0 - t2
    local e1, e2 = t1 + t3, t1 - t3
    local o0 = C1 * y1 + C3 * y3 + C5 * y5 + C7 * y7
    local o1 = C3 * y1 - C7 * y3 - C1 * y5 - C5 * y7
    local o2 = C5 * y1 - C1 * y3 + C7 * y5 + C3 * y7
    local o3 = C7 * y1 - C5 * y3 + C3 * y5 - C1 * y7
    BTMP[o + 1], BTMP[o + 8] = e0 + o0, e0 - o0
    BTMP[o + 2], BTMP[o + 7] = e1 + o1, e1 - o1
    BTMP[o + 3], BTMP[o + 6] = e2 + o2, e2 - o2
    BTMP[o + 4], BTMP[o + 5] = e3 + o3, e3 - o3
end

local function idct_col(c)
    local y0, y1, y2, y3 = BTMP[c], BTMP[c + 8], BTMP[c + 16], BTMP[c + 24]
    local y4, y5, y6, y7 = BTMP[c + 32], BTMP[c + 40], BTMP[c + 48], BTMP[c + 56]
    local t0 = C0 * (y0 + y4)
    local t1 = C0 * (y0 - y4)
    local t2 = C2 * y2 + C6 * y6
    local t3 = C6 * y2 - C2 * y6
    local e0, e3 = t0 + t2, t0 - t2
    local e1, e2 = t1 + t3, t1 - t3
    local o0 = C1 * y1 + C3 * y3 + C5 * y5 + C7 * y7
    local o1 = C3 * y1 - C7 * y3 - C1 * y5 - C5 * y7
    local o2 = C5 * y1 - C1 * y3 + C7 * y5 + C3 * y7
    local o3 = C7 * y1 - C5 * y3 + C3 * y5 - C1 * y7
    BOUT[c],      BOUT[c + 56] = e0 + o0, e0 - o0
    BOUT[c + 8],  BOUT[c + 48] = e1 + o1, e1 - o1
    BOUT[c + 16], BOUT[c + 40] = e2 + o2, e2 - o2
    BOUT[c + 24], BOUT[c + 32] = e3 + o3, e3 - o3
end

local function idct8x8_block(dq, rec, w, by8, bx8, pred_mode, T, L, TR, dc, max_r)
    idct_row(dq, 0)
    if max_r == 0 then
        local v1, v2, v3, v4 = C0 * BTMP[1], C0 * BTMP[2], C0 * BTMP[3], C0 * BTMP[4]
        local v5, v6, v7, v8 = C0 * BTMP[5], C0 * BTMP[6], C0 * BTMP[7], C0 * BTMP[8]
        for y = 0, 56, 8 do
            BOUT[y + 1], BOUT[y + 2], BOUT[y + 3], BOUT[y + 4] = v1, v2, v3, v4
            BOUT[y + 5], BOUT[y + 6], BOUT[y + 7], BOUT[y + 8] = v5, v6, v7, v8
        end
    else
        idct_row(dq, 8);  idct_row(dq, 16); idct_row(dq, 24); idct_row(dq, 32)
        idct_row(dq, 40); idct_row(dq, 48); idct_row(dq, 56)
        idct_col(1); idct_col(2); idct_col(3); idct_col(4)
        idct_col(5); idct_col(6); idct_col(7); idct_col(8)
    end
    local base = by8 * w + bx8
    if pred_mode == -1 then
        for y = 0, 7 do
            local r, bo = base + y * w, y * 8
            rec[r+1], rec[r+2], rec[r+3], rec[r+4] = BOUT[bo+1], BOUT[bo+2], BOUT[bo+3], BOUT[bo+4]
            rec[r+5], rec[r+6], rec[r+7], rec[r+8] = BOUT[bo+5], BOUT[bo+6], BOUT[bo+7], BOUT[bo+8]
        end
    elseif pred_mode == 0 then
        for y = 0, 7 do
            local r, bo = base + y * w, y * 8
            rec[r+1], rec[r+2], rec[r+3], rec[r+4] = BOUT[bo+1]+dc, BOUT[bo+2]+dc, BOUT[bo+3]+dc, BOUT[bo+4]+dc
            rec[r+5], rec[r+6], rec[r+7], rec[r+8] = BOUT[bo+5]+dc, BOUT[bo+6]+dc, BOUT[bo+7]+dc, BOUT[bo+8]+dc
        end
    elseif pred_mode == 1 then
        local t1, t2, t3, t4, t5, t6, t7, t8 = T[1], T[2], T[3], T[4], T[5], T[6], T[7], T[8]
        for y = 0, 7 do
            local r, bo = base + y * w, y * 8
            rec[r+1], rec[r+2], rec[r+3], rec[r+4] = BOUT[bo+1]+t1, BOUT[bo+2]+t2, BOUT[bo+3]+t3, BOUT[bo+4]+t4
            rec[r+5], rec[r+6], rec[r+7], rec[r+8] = BOUT[bo+5]+t5, BOUT[bo+6]+t6, BOUT[bo+7]+t7, BOUT[bo+8]+t8
        end
    elseif pred_mode == 2 then
        for y = 0, 7 do
            local r, bo, lv = base + y * w, y * 8, L[y + 1]
            rec[r+1], rec[r+2], rec[r+3], rec[r+4] = BOUT[bo+1]+lv, BOUT[bo+2]+lv, BOUT[bo+3]+lv, BOUT[bo+4]+lv
            rec[r+5], rec[r+6], rec[r+7], rec[r+8] = BOUT[bo+5]+lv, BOUT[bo+6]+lv, BOUT[bo+7]+lv, BOUT[bo+8]+lv
        end
    elseif pred_mode == 3 then
        local t1, t2, t3, t4, t5, t6, t7, t8 = T[1], T[2], T[3], T[4], T[5], T[6], T[7], T[8]
        local l7 = L[8]
        for y = 0, 7 do
            local r, bo, ly, wy_t, wy_bl = base + y * w, y * 8, L[y + 1], 7 - y, y + 1
            local base_y = wy_bl * l7
            rec[r+1] = BOUT[bo+1] + (7 * ly + t8 + wy_t * t1 + base_y) * 0.0625
            rec[r+2] = BOUT[bo+2] + (6 * ly + 2 * t8 + wy_t * t2 + base_y) * 0.0625
            rec[r+3] = BOUT[bo+3] + (5 * ly + 3 * t8 + wy_t * t3 + base_y) * 0.0625
            rec[r+4] = BOUT[bo+4] + (4 * ly + 4 * t8 + wy_t * t4 + base_y) * 0.0625
            rec[r+5] = BOUT[bo+5] + (3 * ly + 5 * t8 + wy_t * t5 + base_y) * 0.0625
            rec[r+6] = BOUT[bo+6] + (2 * ly + 6 * t8 + wy_t * t6 + base_y) * 0.0625
            rec[r+7] = BOUT[bo+7] + (ly + 7 * t8 + wy_t * t7 + base_y) * 0.0625
            rec[r+8] = BOUT[bo+8] + (8 * t8 + wy_t * t8 + base_y) * 0.0625
        end
    elseif pred_mode == 4 then
        for y = 0, 7 do
            local r, bo, k0 = base + y * w, y * 8, 8 - y
            rec[r+1], rec[r+2], rec[r+3], rec[r+4] = BOUT[bo+1]+REF_DDR[k0+1], BOUT[bo+2]+REF_DDR[k0+2], BOUT[bo+3]+REF_DDR[k0+3], BOUT[bo+4]+REF_DDR[k0+4]
            rec[r+5], rec[r+6], rec[r+7], rec[r+8] = BOUT[bo+5]+REF_DDR[k0+5], BOUT[bo+6]+REF_DDR[k0+6], BOUT[bo+7]+REF_DDR[k0+7], BOUT[bo+8]+REF_DDR[k0+8]
        end
    else
        for y = 0, 7 do
            local r, bo = base + y * w, y * 8
            for c = 1, 8 do rec[r + c] = BOUT[bo + c] + TR[min(c + y + 1, 16)] end
        end
    end
end

local function fill_pred_only(rec, w, by8, bx8, pred_mode, T, L, TR, dc, add)
    local base = by8 * w + bx8
    if pred_mode == 0 then
        local v = dc + add
        for y = 0, 7 do
            local r = base + y * w
            rec[r + 1], rec[r + 2], rec[r + 3], rec[r + 4] = v, v, v, v
            rec[r + 5], rec[r + 6], rec[r + 7], rec[r + 8] = v, v, v, v
        end
    elseif pred_mode == 1 then
        local t1, t2, t3, t4 = T[1]+add, T[2]+add, T[3]+add, T[4]+add
        local t5, t6, t7, t8 = T[5]+add, T[6]+add, T[7]+add, T[8]+add
        for y = 0, 7 do
            local r = base + y * w
            rec[r + 1], rec[r + 2], rec[r + 3], rec[r + 4] = t1, t2, t3, t4
            rec[r + 5], rec[r + 6], rec[r + 7], rec[r + 8] = t5, t6, t7, t8
        end
    elseif pred_mode == 2 then
        for y = 0, 7 do
            local r, lv = base + y * w, L[y + 1] + add
            rec[r + 1], rec[r + 2], rec[r + 3], rec[r + 4] = lv, lv, lv, lv
            rec[r + 5], rec[r + 6], rec[r + 7], rec[r + 8] = lv, lv, lv, lv
        end
    elseif pred_mode == 3 then
        local t1, t2, t3, t4, t5, t6, t7, t8 = T[1], T[2], T[3], T[4], T[5], T[6], T[7], T[8]
        local l7 = L[8]
        for y = 0, 7 do
            local r, ly, wy_t, wy_bl = base + y * w, L[y + 1], 7 - y, y + 1
            local base_y = wy_bl * l7
            rec[r+1] = add + (7 * ly + t8 + wy_t * t1 + base_y) * 0.0625
            rec[r+2] = add + (6 * ly + 2 * t8 + wy_t * t2 + base_y) * 0.0625
            rec[r+3] = add + (5 * ly + 3 * t8 + wy_t * t3 + base_y) * 0.0625
            rec[r+4] = add + (4 * ly + 4 * t8 + wy_t * t4 + base_y) * 0.0625
            rec[r+5] = add + (3 * ly + 5 * t8 + wy_t * t5 + base_y) * 0.0625
            rec[r+6] = add + (2 * ly + 6 * t8 + wy_t * t6 + base_y) * 0.0625
            rec[r+7] = add + (ly + 7 * t8 + wy_t * t7 + base_y) * 0.0625
            rec[r+8] = add + (8 * t8 + wy_t * t8 + base_y) * 0.0625
        end
    elseif pred_mode == 4 then
        for y = 0, 7 do
            local r, k0 = base + y * w, 8 - y
            rec[r+1], rec[r+2], rec[r+3], rec[r+4] = add+REF_DDR[k0+1], add+REF_DDR[k0+2], add+REF_DDR[k0+3], add+REF_DDR[k0+4]
            rec[r+5], rec[r+6], rec[r+7], rec[r+8] = add+REF_DDR[k0+5], add+REF_DDR[k0+6], add+REF_DDR[k0+7], add+REF_DDR[k0+8]
        end
    else
        for y = 0, 7 do
            local r = base + y * w
            for c = 1, 8 do rec[r + c] = add + TR[min(c + y + 1, 16)] end
        end
    end
end

local function deblock_8x8(rec, h, w, qstep)
    GMOT.where = "deblock"
    local thr = max(4.0, qstep * 0.55)
    local thr2 = thr * 0.5
    local tc = max(1.5, qstep * 0.25)
    local ntc = -tc
    if w >= 16 then
        for y = 0, h - 1 do
            if band(y, 31) == 31 then Y() end
            local r = y * w
            for x = 8, w - 8, 8 do
                local rx = r + x
                local p1, p0, q0, q1 = rec[rx - 1], rec[rx], rec[rx + 1], rec[rx + 2]
                local dp = q0 - p0
                if abs(dp) < thr and abs(p1 - p0) < thr2 and abs(q1 - q0) < thr2 then
                    local d = min(tc, max(ntc, (4.0 * dp + (p1 - q1)) / 12.0))
                    rec[rx]     = p0 + d
                    rec[rx + 1] = q0 - d
                    rec[rx - 1] = p1 + d * 0.35
                    rec[rx + 2] = q1 - d * 0.35
                end
            end
        end
    end
    if h >= 16 then
        for y = 8, h - 8, 8 do
            Y()
            local r_p1, r_p0, r_q0, r_q1 = (y - 2) * w, (y - 1) * w, y * w, (y + 1) * w
            for x = 1, w do
                local p1, p0, q0, q1 = rec[r_p1 + x], rec[r_p0 + x], rec[r_q0 + x], rec[r_q1 + x]
                local dp = q0 - p0
                if abs(dp) < thr and abs(p1 - p0) < thr2 and abs(q1 - q0) < thr2 then
                    local d = min(tc, max(ntc, (4.0 * dp + (p1 - q1)) / 12.0))
                    rec[r_p0 + x] = p0 + d
                    rec[r_q0 + x] = q0 - d
                    rec[r_p1 + x] = p1 + d * 0.35
                    rec[r_q1 + x] = q1 - d * 0.35
                end
            end
        end
    end
end

local function decode_plane_v3(s, pos, h0, w0, qstep, qmid, own_buf)
    GMOT.where = "dct_plane"
    local h, w = rshift(h0 + 7, 3) * 8, rshift(w0 + 7, 3) * 8
    local bh, bw = rshift(h, 3), rshift(w, 3)
    local nb = bh * bw
    local flags = byte(s, pos); pos = pos + 1
    local rec = own_buf and {} or pool_get()
    if flags >= 2 then
        for i = 1, h0 * w0 do rec[i] = 0 end
        return rec, pos
    end
    local has_modes = band(flags, 1) == 1
    local mode_pos = pos
    if has_modes then pos = pos + rshift(nb + 1, 1) end
    local skip_pos = pos
    pos = pos + rshift(nb + 7, 3)
    local tlen = u32(s, pos); pos = pos + 4
    local tok_pos = pos
    local tok_end = pos + tlen
    pos = tok_end
    local ekind = byte(s, pos); pos = pos + 1

    local escs = nil
    if ekind == 1 or ekind == 2 then
        local n_esc = 0
        for p = tok_pos, tok_end - 1 do
            if band(byte(s, p), 15) == 15 then n_esc = n_esc + 1 end
        end
        local ez_pos = pos
        pos = pos + n_esc
        local big_pos = nil
        if ekind == 2 then
            local nbig = u32(s, pos); pos = pos + 4
            big_pos = pos
            pos = pos + 2 * nbig
        end
        escs = {}
        local bp = big_pos
        for i = 1, n_esc do
            local z = byte(s, ez_pos + i - 1)
            if z == 255 and bp then
                local a, b = byte(s, bp, bp + 1); bp = bp + 2
                local v = a + b * 256
                if v > 32767 then v = v - 65536 end
                escs[i] = v
            else
                local av = rshift(z, 1) + 8
                escs[i] = (band(z, 1) == 1) and -av or av
            end
        end
    end

    local qzz_t = QMAT_ZZ[qmid]
    for k = 1, 64 do Q_ZZ[k] = qstep * qzz_t[k] end

    local T, L, TR = T_BUF, L_BUF, TR_BUF
    local tp, ep = tok_pos, 1
    local bidx = 0
    for by = 0, bh - 1 do
        if band(by, 3) == 3 then Y() end
        local by8 = by * 8
        local tr = (by8 - 1) * w
        for bx = 0, bw - 1 do
            local bx8 = bx * 8
            local sb = byte(s, skip_pos + rshift(bidx, 3))
            local is_act = band(rshift(sb, band(bidx, 7)), 1) == 1

            local pred_mode, dc = -1, 0
            if has_modes then
                local mb = byte(s, mode_pos + rshift(bidx, 1))
                pred_mode = (band(bidx, 1) == 0) and band(mb, 15) or rshift(mb, 4)
                if by > 0 and bx > 0 then
                    -- Fast interior path (99% of blocks): unrolled neighbor fetch, zero inner loops
                    local tb = tr + bx8
                    local lb = by8 * w + bx8
                    if pred_mode == 0 then
                        local st = rec[tb + 1] + rec[tb + 2] + rec[tb + 3] + rec[tb + 4]
                                 + rec[tb + 5] + rec[tb + 6] + rec[tb + 7] + rec[tb + 8]
                                 + rec[lb] + rec[lb + w] + rec[lb + 2*w] + rec[lb + 3*w]
                                 + rec[lb + 4*w] + rec[lb + 5*w] + rec[lb + 6*w] + rec[lb + 7*w]
                        dc = st * 0.0625
                    elseif pred_mode == 1 then
                        T[1], T[2], T[3], T[4] = rec[tb + 1], rec[tb + 2], rec[tb + 3], rec[tb + 4]
                        T[5], T[6], T[7], T[8] = rec[tb + 5], rec[tb + 6], rec[tb + 7], rec[tb + 8]
                    elseif pred_mode == 2 then
                        L[1], L[2], L[3], L[4] = rec[lb], rec[lb + w], rec[lb + 2*w], rec[lb + 3*w]
                        L[5], L[6], L[7], L[8] = rec[lb + 4*w], rec[lb + 5*w], rec[lb + 6*w], rec[lb + 7*w]
                    elseif pred_mode == 3 then
                        T[1], T[2], T[3], T[4] = rec[tb + 1], rec[tb + 2], rec[tb + 3], rec[tb + 4]
                        T[5], T[6], T[7], T[8] = rec[tb + 5], rec[tb + 6], rec[tb + 7], rec[tb + 8]
                        L[1], L[2], L[3], L[4] = rec[lb], rec[lb + w], rec[lb + 2*w], rec[lb + 3*w]
                        L[5], L[6], L[7], L[8] = rec[lb + 4*w], rec[lb + 5*w], rec[lb + 6*w], rec[lb + 7*w]
                    elseif pred_mode == 4 then
                        REF_DDR[1], REF_DDR[2], REF_DDR[3], REF_DDR[4] = rec[lb + 7*w], rec[lb + 6*w], rec[lb + 5*w], rec[lb + 4*w]
                        REF_DDR[5], REF_DDR[6], REF_DDR[7], REF_DDR[8] = rec[lb + 3*w], rec[lb + 2*w], rec[lb + w], rec[lb]
                        REF_DDR[9] = rec[tb]
                        REF_DDR[10], REF_DDR[11], REF_DDR[12], REF_DDR[13] = rec[tb + 1], rec[tb + 2], rec[tb + 3], rec[tb + 4]
                        REF_DDR[14], REF_DDR[15], REF_DDR[16], REF_DDR[17] = rec[tb + 5], rec[tb + 6], rec[tb + 7], rec[tb + 8]
                    else
                        TR[1], TR[2], TR[3], TR[4] = rec[tb + 1], rec[tb + 2], rec[tb + 3], rec[tb + 4]
                        TR[5], TR[6], TR[7], TR[8] = rec[tb + 5], rec[tb + 6], rec[tb + 7], rec[tb + 8]
                        if bx8 + 16 <= w then
                            TR[9], TR[10], TR[11], TR[12] = rec[tb + 9], rec[tb + 10], rec[tb + 11], rec[tb + 12]
                            TR[13], TR[14], TR[15], TR[16] = rec[tb + 13], rec[tb + 14], rec[tb + 15], rec[tb + 16]
                        else
                            local tw = tr + w
                            TR[9],  TR[10] = rec[min(tb + 9, tw)],  rec[min(tb + 10, tw)]
                            TR[11], TR[12] = rec[min(tb + 11, tw)], rec[min(tb + 12, tw)]
                            TR[13], TR[14] = rec[min(tb + 13, tw)], rec[min(tb + 14, tw)]
                            TR[15], TR[16] = rec[min(tb + 15, tw)], rec[min(tb + 16, tw)]
                        end
                    end
                else
                    -- Border blocks (by == 0 or bx == 0)
                    if by > 0 then
                        for i = 1, 8 do T[i] = rec[tr + bx8 + i] end
                        for i = 1, 8 do
                            TR[i] = T[i]
                            local tx = bx8 + 8 + i; if tx > w then tx = w end
                            TR[8 + i] = rec[tr + tx]
                        end
                    end
                    if bx > 0 then
                        for i = 1, 8 do L[i] = rec[(by8 + i - 1) * w + bx8] end
                    end
                    local TL
                    if by == 0 and bx == 0 then
                        for i = 1, 8 do T[i], L[i], TR[i], TR[8 + i] = 0, 0, 0, 0 end
                        TL, dc = 0, 0
                    elseif by == 0 then
                        local l0, sl = L[1], 0
                        for i = 1, 8 do T[i], TR[i], TR[8 + i] = l0, l0, l0; sl = sl + L[i] end
                        TL, dc = l0, sl * 0.125
                    else
                        local t0, st = T[1], 0
                        for i = 1, 8 do L[i] = t0; st = st + T[i] end
                        TL, dc = t0, st * 0.125
                    end
                    if pred_mode == 4 then
                        for i = 1, 8 do REF_DDR[i] = L[9 - i] end
                        REF_DDR[9] = TL
                        for i = 1, 8 do REF_DDR[9 + i] = T[i] end
                    end
                end
            end

            if not is_act then
                if has_modes then
                    fill_pred_only(rec, w, by8, bx8, pred_mode, T, L, TR, dc, 0)
                else
                    local base = by8 * w + bx8
                    for y = 0, 7 do
                        local r = base + y * w
                        rec[r+1], rec[r+2], rec[r+3], rec[r+4] = 0, 0, 0, 0
                        rec[r+5], rec[r+6], rec[r+7], rec[r+8] = 0, 0, 0, 0
                    end
                end
            else
                local k, last_k, nz, max_r = 1, 0, 0, 0
                local dc_coeff = 0
                while k <= 64 do
                    local tok = byte(s, tp); tp = tp + 1
                    if tok == 0 then break end
                    if tok == 240 then
                        k = k + 15
                    else
                        local run = rshift(tok, 4)
                        local code = band(tok, 15)
                        k = k + run
                        local val
                        if code == 15 then
                            val = escs[ep]; ep = ep + 1
                        else
                            val = CODE_VAL[code]
                        end
                        if k == 1 then
                            dc_coeff = val * Q_ZZ[1]
                            BDQ[1] = dc_coeff
                            nz = nz + 1; BDQ_NZ[nz] = 1
                        else
                            local zi = ZZ8[k]
                            BDQ[zi] = (val - (val > 0 and CENTROID or -CENTROID)) * Q_ZZ[k]
                            nz = nz + 1; BDQ_NZ[nz] = zi
                            max_r = max(max_r, ZZ8_ROW[k])
                        end
                        last_k = k
                        k = k + 1
                    end
                end
                if last_k == 1 then
                    BDQ[1] = 0
                    local dc_val = dc_coeff * 0.125
                    if has_modes then
                        fill_pred_only(rec, w, by8, bx8, pred_mode, T, L, TR, dc, dc_val)
                    else
                        local base = by8 * w + bx8
                        for y = 0, 7 do
                            local r = base + y * w
                            rec[r+1], rec[r+2], rec[r+3], rec[r+4] = dc_val, dc_val, dc_val, dc_val
                            rec[r+5], rec[r+6], rec[r+7], rec[r+8] = dc_val, dc_val, dc_val, dc_val
                        end
                    end
                else
                    idct8x8_block(BDQ, rec, w, by8, bx8, pred_mode, T, L, TR, dc, max_r)
                    for i = 1, nz do BDQ[BDQ_NZ[i]] = 0 end
                end
            end
            bidx = bidx + 1
        end
    end
    deblock_8x8(rec, h, w, qstep)
    if h == h0 and w == w0 then return rec, pos end
    local cropped = own_buf and {} or pool_get()
    for y = 0, h0 - 1 do
        local sr, dr = y * w, y * w0
        for x = 1, w0 do cropped[dr + x] = rec[sr + x] end
    end
    if not own_buf then pool_put(rec) end
    return cropped, pos
end

local function upsample2x(p, h, w, out_h, out_w, own_buf)
    GMOT.where = "upsample"
    local w2, h2 = 2 * w, 2 * h
    local tmp = UP_TMP
    for y = 0, h - 1 do
        if band(y, 31) == 31 then Y() end
        local rs, rd = y * w, y * w2
        local c = p[rs + 1]
        local nxt = (w > 1) and p[rs + 2] or c
        tmp[rd + 1] = 0.75 * c + 0.25 * c
        tmp[rd + 2] = 0.75 * c + 0.25 * nxt
        local prev = c
        c = nxt
        for x = 2, w - 1 do
            nxt = p[rs + x + 1]
            local c75 = 0.75 * c
            tmp[rd + 2 * x - 1] = c75 + 0.25 * prev
            tmp[rd + 2 * x]     = c75 + 0.25 * nxt
            prev = c
            c = nxt
        end
        if w > 1 then
            tmp[rd + w2 - 1] = 0.75 * c + 0.25 * prev
            tmp[rd + w2]     = 0.75 * c + 0.25 * c
        end
    end
    local out = own_buf and {} or pool_get()
    for y = 0, h - 1 do
        if band(y, 31) == 31 then Y() end
        local rc = y * w2
        local ru = (y > 0) and ((y - 1) * w2) or rc
        local rd = (y < h - 1) and ((y + 1) * w2) or rc
        local d0, d1 = (2 * y) * w2, (2 * y + 1) * w2
        for x = 1, w2 do
            local c = tmp[rc + x]
            local c75 = 0.75 * c
            out[d0 + x] = c75 + 0.25 * tmp[ru + x]
            out[d1 + x] = c75 + 0.25 * tmp[rd + x]
        end
    end
    if (not out_h and not out_w) or (out_h == h2 and out_w == w2) then return out end
    local res = own_buf and {} or pool_get()
    for y = 0, out_h - 1 do
        local sy = (y < h2) and y or (h2 - 1)
        local sr, dr = sy * w2, y * out_w
        for x = 1, out_w do
            local sx = (x <= w2) and x or w2
            res[dr + x] = out[sr + sx]
        end
    end
    if not own_buf then pool_put(out) end
    return res
end

-- In-place 2x box downsample: ro + x <= r0 + 2*x - 1 holds for all (x, y), zero table allocations!
local function down2_inplace(p, w, h)
    local nw, nh = max(1, rshift(w, 1)), max(1, rshift(h, 1))
    if w > 1 and h > 1 then
        for y = 0, nh - 1 do
            local r0, r1, ro = 2 * y * w, (2 * y + 1) * w, y * nw
            for x = 1, nw do
                local x2 = 2 * x
                p[ro + x] = 0.25 * (p[r0 + x2 - 1] + p[r0 + x2] + p[r1 + x2 - 1] + p[r1 + x2])
            end
        end
    elseif h > 1 then
        for y = 0, nh - 1 do p[y + 1] = 0.5 * (p[2 * y + 1] + p[2 * y + 2]) end
    else
        for x = 1, nw do p[x] = 0.5 * (p[2 * x - 1] + p[2 * x]) end
    end
    return p, nw, nh
end

-- Enhanced DXT1 (Luma-Weighted) & DXT5 (Adaptive 6/8-Level Alpha) + Raw encoder
local R, G, Bc, Al = {}, {}, {}, {}
for i = 1, 16 do R[i], G[i], Bc[i], Al[i] = 0, 0, 0, 0 end
local POW4 = { 1, 4, 16, 64, 1, 4, 16, 64, 1, 4, 16, 64, 1, 4, 16, 64 }
local S_IDX = { 1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4 }
local S_ACC = { 0, 0, 0, 0 }
local IX4 = { [0] = 0, 2, 3, 1 }
local WT4 = { [0] = 1 - 0 / 3, 1 - 1 / 3, 1 - 2 / 3, 1 - 3 / 3 }
local WU4 = { [0] = 1 - (1 - 0 / 3), 1 - (1 - 1 / 3), 1 - (1 - 2 / 3), 1 - (1 - 3 / 3) }
local IX8 = { [0] = 0, 2, 3, 4, 5, 6, 7, 1 }
local IX6 = { [0] = 0, 2, 3, 4, 5, 1 }
local MUL8 = { 1, 8, 64, 512, 4096, 32768, 262144, 2097152, 1, 8, 64, 512, 4096, 32768, 262144, 2097152 }
local AC_IDX = { 1, 1, 1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 2, 2, 2, 2 }
local AC8, AC6 = { 0, 0 }, { 0, 0 }
local ROW = {}
local function q5(v) return min(31, max(0, floor(v * 31 / 255 + 0.5))) end
local function q6(v) return min(63, max(0, floor(v * 63 / 255 + 0.5))) end
local function q8(v) return min(255, max(0, floor(v + 0.5))) end

local function pixel_rgb(P1, P2, P3, idx, mode)
    if mode == 1 then
        local u = min(1, max(-1, P1[idx] / 127.5))
        local v = min(1, max(-1, P2[idx] / 127.5))
        local ox, oy = 0.5 * (u + v), 0.5 * (u - v)
        local oz = max(0, 1.0 - abs(ox) - abs(oy))
        local inv = 127.5 / sqrt(ox * ox + oy * oy + oz * oz + 1e-12)
        return ox * inv + 127.5, oy * inv + 127.5, oz * inv + 127.5
    elseif mode == 3 then
        local ox = min(1, max(-1, P1[idx] / 127.5))
        local oy = min(1, max(-1, P2[idx] / 127.5))
        local oz = 1.0 - abs(ox) - abs(oy)
        if oz < 0 then
            local nx = (1.0 - abs(oy)) * (ox >= 0 and 1 or -1)
            local ny = (1.0 - abs(ox)) * (oy >= 0 and 1 or -1)
            ox, oy = nx, ny
        end
        local inv = 127.5 / sqrt(ox * ox + oy * oy + oz * oz + 1e-12)
        return ox * inv + 127.5, oy * inv + 127.5, oz * inv + 127.5
    elseif mode == 2 then
        local yy = min(255, max(0, P1[idx] + 128))
        return yy, yy, yy
    else
        local yy, cb, cr = P1[idx] + 128, P2[idx], P3[idx]
        return min(255, max(0, yy + 1.402 * cr)),
               min(255, max(0, yy - 0.344136 * cb - 0.714136 * cr)),
               min(255, max(0, yy + 1.772 * cb))
    end
end

local function encode_raw_v3(P, w, h, mode, alpha, order, parts)
    GMOT.where = "raw"
    local P1, P2, P3 = P[1], P[2], P[3]
    local c1, c2, c3, c4 = order[1], order[2], order[3], order[4]
    local nc = #order
    local ch = { 0, 0, 0, 255, 255 }
    local n = w * nc
    for y = 0, h - 1 do
        if band(y, 15) == 15 then Y() end
        local yr = y * w
        local o = 0
        for x = 1, w do
            local idx = yr + x
            local r, g, b = pixel_rgb(P1, P2, P3, idx, mode)
            ch[1], ch[2], ch[3] = q8(r), q8(g), q8(b)
            if alpha then ch[4] = q8(alpha[idx] + 128) end
            ROW[o + 1], ROW[o + 2], ROW[o + 3] = ch[c1], ch[c2], ch[c3]
            if nc == 4 then ROW[o + 4] = ch[c4] end
            o = o + nc
        end
        for i = 1, n, 4000 do parts[#parts + 1] = char(unpack(ROW, i, min(n, i + 3999))) end
    end
end

local function encode_alpha_v3(A_, w, h, by, bw)
    local by4 = by * 4
    local r0 = min(by4, h - 1) * w
    local r1 = min(by4 + 1, h - 1) * w
    local r2 = min(by4 + 2, h - 1) * w
    local r3 = min(by4 + 3, h - 1) * w
    for bx = 0, bw - 1 do
        local bx4 = bx * 4
        local x0, x1, x2, x3 = min(bx4 + 1, w), min(bx4 + 2, w), min(bx4 + 3, w), min(bx4 + 4, w)
        Al[1],  Al[2],  Al[3],  Al[4]  = min(255, max(0, A_[r0 + x0] + 128)), min(255, max(0, A_[r0 + x1] + 128)), min(255, max(0, A_[r0 + x2] + 128)), min(255, max(0, A_[r0 + x3] + 128))
        Al[5],  Al[6],  Al[7],  Al[8]  = min(255, max(0, A_[r1 + x0] + 128)), min(255, max(0, A_[r1 + x1] + 128)), min(255, max(0, A_[r1 + x2] + 128)), min(255, max(0, A_[r1 + x3] + 128))
        Al[9],  Al[10], Al[11], Al[12] = min(255, max(0, A_[r2 + x0] + 128)), min(255, max(0, A_[r2 + x1] + 128)), min(255, max(0, A_[r2 + x2] + 128)), min(255, max(0, A_[r2 + x3] + 128))
        Al[13], Al[14], Al[15], Al[16] = min(255, max(0, A_[r3 + x0] + 128)), min(255, max(0, A_[r3 + x1] + 128)), min(255, max(0, A_[r3 + x2] + 128)), min(255, max(0, A_[r3 + x3] + 128))
        local mna = min(min(min(Al[1], Al[2]), min(Al[3], Al[4])), min(min(Al[5], Al[6]), min(Al[7], Al[8])),
                        min(min(Al[9], Al[10]), min(Al[11], Al[12])), min(min(Al[13], Al[14]), min(Al[15], Al[16])))
        local mxa = max(max(max(Al[1], Al[2]), max(Al[3], Al[4])), max(max(Al[5], Al[6]), max(Al[7], Al[8])),
                        max(max(Al[9], Al[10]), max(Al[11], Al[12])), max(max(Al[13], Al[14]), max(Al[15], Al[16])))
        local a0, a1 = floor(mxa + 0.5), floor(mna + 0.5)
        local b0, b1, b2, b3, b4, b5 = 0, 0, 0, 0, 0, 0
        if a0 > a1 then
            local diff8 = a0 - a1
            local sc8, step8 = 7 / diff8, diff8 / 7
            local err8 = 0
            local in_lo, in_hi = 255, 0
            local has_in, has_ext = false, false
            AC8[1], AC8[2] = 0, 0
            for k = 1, 16 do
                local a = Al[k]
                if a > 0.5 and a < 254.5 then
                    has_in = true
                    in_lo = min(in_lo, a)
                    in_hi = max(in_hi, a)
                else
                    has_ext = true
                end
                local p = min(7, max(0, floor((a0 - a) * sc8 + 0.5)))
                local d = a - (a0 - p * step8)
                err8 = err8 + d * d
                local sl = AC_IDX[k]
                AC8[sl] = AC8[sl] + IX8[p] * MUL8[k]
            end
            local acc0, acc1 = AC8[1], AC8[2]
            if has_in and has_ext and (in_hi - in_lo) < 0.78 * (mxa - mna) then
                local a0_6, a1_6 = floor(in_lo + 0.5), floor(in_hi + 0.5)
                if a0_6 > a1_6 then a0_6 = a1_6 end
                local diff6 = a1_6 - a0_6
                local sc6 = diff6 > 0 and (5 / diff6) or 0
                local step6 = diff6 * 0.2
                local lo_cut, hi_cut = a0_6 * 0.5, (a1_6 + 255) * 0.5
                local err6 = 0
                AC6[1], AC6[2] = 0, 0
                for k = 1, 16 do
                    local v = Al[k]
                    local bi, bd
                    if v <= lo_cut then
                        bi, bd = 6, v * v
                    elseif v >= hi_cut then
                        bi, bd = 7, (v - 255) * (v - 255)
                    elseif diff6 == 0 then
                        bi, bd = 0, (v - a0_6) * (v - a0_6)
                    else
                        local p = min(5, max(0, floor((v - a0_6) * sc6 + 0.5)))
                        bi = IX6[p]
                        local d = v - (a0_6 + p * step6)
                        bd = d * d
                    end
                    err6 = err6 + bd
                    local sl = AC_IDX[k]
                    AC6[sl] = AC6[sl] + bi * MUL8[k]
                end
                if err6 < err8 then a0, a1, acc0, acc1 = a0_6, a1_6, AC6[1], AC6[2] end
            end
            b0 = band(acc0, 255); b1 = band(rshift(acc0, 8), 255); b2 = rshift(acc0, 16)
            b3 = band(acc1, 255); b4 = band(rshift(acc1, 8), 255); b5 = rshift(acc1, 16)
        end
        local o = bx * 16
        ROW[o + 1], ROW[o + 2], ROW[o + 3], ROW[o + 4] = a0, a1, b0, b1
        ROW[o + 5], ROW[o + 6], ROW[o + 7], ROW[o + 8] = b2, b3, b4, b5
    end
end

-- Fast grayscale DXT1 path (R[k] == G[k] == Bc[k], bit-exact with color path!)
local function encode_level_gray_v3(P1, w, h, by, bw, stride, off)
    local by4 = by * 4
    local row0 = min(by4, h - 1) * w
    local row1 = min(by4 + 1, h - 1) * w
    local row2 = min(by4 + 2, h - 1) * w
    local row3 = min(by4 + 3, h - 1) * w
    for bx = 0, bw - 1 do
        local bx4 = bx * 4
        local x0, x1, x2, x3 = min(bx4 + 1, w), min(bx4 + 2, w), min(bx4 + 3, w), min(bx4 + 4, w)
        R[1],  R[2],  R[3],  R[4]  = min(255, max(0, P1[row0 + x0] + 128)), min(255, max(0, P1[row0 + x1] + 128)), min(255, max(0, P1[row0 + x2] + 128)), min(255, max(0, P1[row0 + x3] + 128))
        R[5],  R[6],  R[7],  R[8]  = min(255, max(0, P1[row1 + x0] + 128)), min(255, max(0, P1[row1 + x1] + 128)), min(255, max(0, P1[row1 + x2] + 128)), min(255, max(0, P1[row1 + x3] + 128))
        R[9],  R[10], R[11], R[12] = min(255, max(0, P1[row2 + x0] + 128)), min(255, max(0, P1[row2 + x1] + 128)), min(255, max(0, P1[row2 + x2] + 128)), min(255, max(0, P1[row2 + x3] + 128))
        R[13], R[14], R[15], R[16] = min(255, max(0, P1[row3 + x0] + 128)), min(255, max(0, P1[row3 + x1] + 128)), min(255, max(0, P1[row3 + x2] + 128)), min(255, max(0, P1[row3 + x3] + 128))
        local mn = min(min(min(R[1], R[2]), min(R[3], R[4])), min(min(R[5], R[6]), min(R[7], R[8])),
                       min(min(R[9], R[10]), min(R[11], R[12])), min(min(R[13], R[14]), min(R[15], R[16])))
        local mx = max(max(max(R[1], R[2]), max(R[3], R[4])), max(max(R[5], R[6]), max(R[7], R[8])),
                       max(max(R[9], R[10]), max(R[11], R[12])), max(max(R[13], R[14]), max(R[15], R[16])))
        local inset = (mx - mn) * 0.0625
        local hv, lv = mx - inset, mn + inset
        local h5, h6, l5, l6 = q5(hv), q6(hv), q5(lv), q6(lv)
        local c0 = h5 * 2048 + h6 * 32 + h5
        local c1 = l5 * 2048 + l6 * 32 + l5
        c0, c1 = max(c0, c1), min(c0, c1)
        S_ACC[1], S_ACC[2], S_ACC[3], S_ACC[4] = 0, 0, 0, 0
        local r0 = rshift(c0, 11); local g0 = band(rshift(c0, 5), 63); local b0 = band(c0, 31)
        local r1 = rshift(c1, 11); local g1 = band(rshift(c1, 5), 63); local b1 = band(c1, 31)
        r0 = r0 * 8 + rshift(r0, 2); g0 = g0 * 4 + rshift(g0, 4); b0 = b0 * 8 + rshift(b0, 2)
        r1 = r1 * 8 + rshift(r1, 2); g1 = g1 * 4 + rshift(g1, 4); b1 = b1 * 8 + rshift(b1, 2)
        local dr, dg, db = r1 - r0, g1 - g0, b1 - b0
        local wdr, wdg, wdb = 0.30 * dr, 0.59 * dg, 0.11 * db
        local dd = wdr * dr + wdg * dg + wdb * db
        if c0 ~= c1 and dd >= 1e-6 then
            local sc = 3 / dd
            local a11, a22, a12, sx1, sx2 = 0, 0, 0, 0, 0
            for k = 1, 16 do
                local v = R[k]
                local t = min(3, max(0, floor(((v - r0) * wdr + (v - g0) * wdg + (v - b0) * wdb) * sc + 0.5)))
                local sb = S_IDX[k]
                S_ACC[sb] = S_ACC[sb] + IX4[t] * POW4[k]
                local wt, wu = WT4[t], WU4[t]
                a11 = a11 + wt * wt; a22 = a22 + wu * wu; a12 = a12 + wt * wu
                sx1 = sx1 + wt * v; sx2 = sx2 + wu * v
            end
            local det = a11 * a22 - a12 * a12
            if abs(det) > 1e-6 then
                local v0 = (a22 * sx1 - a12 * sx2) / det
                local v1 = (a11 * sx2 - a12 * sx1) / det
                local n05, n06, n15, n16 = q5(v0), q6(v0), q5(v1), q6(v1)
                local nc0 = n05 * 2048 + n06 * 32 + n05
                local nc1 = n15 * 2048 + n16 * 32 + n15
                nc0, nc1 = max(nc0, nc1), min(nc0, nc1)
                if nc0 ~= c0 or nc1 ~= c1 then
                    c0, c1 = nc0, nc1
                    r0 = rshift(c0, 11); g0 = band(rshift(c0, 5), 63); b0 = band(c0, 31)
                    r1 = rshift(c1, 11); g1 = band(rshift(c1, 5), 63); b1 = band(c1, 31)
                    r0 = r0 * 8 + rshift(r0, 2); g0 = g0 * 4 + rshift(g0, 4); b0 = b0 * 8 + rshift(b0, 2)
                    r1 = r1 * 8 + rshift(r1, 2); g1 = g1 * 4 + rshift(g1, 4); b1 = b1 * 8 + rshift(b1, 2)
                    dr, dg, db = r1 - r0, g1 - g0, b1 - b0
                    wdr, wdg, wdb = 0.30 * dr, 0.59 * dg, 0.11 * db
                    dd = wdr * dr + wdg * dg + wdb * db
                    S_ACC[1], S_ACC[2], S_ACC[3], S_ACC[4] = 0, 0, 0, 0
                    if c0 ~= c1 and dd >= 1e-6 then
                        sc = 3 / dd
                        for k = 1, 16 do
                            local v = R[k]
                            local t = min(3, max(0, floor(((v - r0) * wdr + (v - g0) * wdg + (v - b0) * wdb) * sc + 0.5)))
                            local sb = S_IDX[k]
                            S_ACC[sb] = S_ACC[sb] + IX4[t] * POW4[k]
                        end
                    end
                end
            end
        end
        local o = bx * stride + off
        ROW[o + 1], ROW[o + 2], ROW[o + 3], ROW[o + 4] = band(c0, 255), rshift(c0, 8), band(c1, 255), rshift(c1, 8)
        ROW[o + 5], ROW[o + 6], ROW[o + 7], ROW[o + 8] = S_ACC[1], S_ACC[2], S_ACC[3], S_ACC[4]
    end
end

local function encode_level_v3(P, w, h, mode, by, bw, stride, off)
    local P1, P2, P3 = P[1], P[2], P[3]
    if mode == 2 then
        encode_level_gray_v3(P1, w, h, by, bw, stride, off)
        return
    end
    local wr, wg, wb = 0.30, 0.59, 0.11
    if mode == 1 or mode == 3 then wr, wg, wb = 1, 1, 1 end
    local by4 = by * 4
    local row0 = min(by4, h - 1) * w
    local row1 = min(by4 + 1, h - 1) * w
    local row2 = min(by4 + 2, h - 1) * w
    local row3 = min(by4 + 3, h - 1) * w
    for bx = 0, bw - 1 do
        local bx4 = bx * 4
        local x0, x1, x2, x3 = min(bx4 + 1, w), min(bx4 + 2, w), min(bx4 + 3, w), min(bx4 + 4, w)
        local sr, sg, sb = 0, 0, 0
        local mnr, mng, mnb, mxr, mxg, mxb = 255, 255, 255, 0, 0, 0
        for j = 0, 3 do
            local yr = (j == 0 and row0) or (j == 1 and row1) or (j == 2 and row2) or row3
            local jo = j * 4
            for i = 0, 3 do
                local x = (i == 0 and x0) or (i == 1 and x1) or (i == 2 and x2) or x3
                local r, g, b = pixel_rgb(P1, P2, P3, yr + x, mode)
                local k = jo + i + 1
                R[k], G[k], Bc[k] = r, g, b
                sr, sg, sb = sr + r, sg + g, sb + b
                mnr, mng, mnb = min(mnr, r), min(mng, g), min(mnb, b)
                mxr, mxg, mxb = max(mxr, r), max(mxg, g), max(mxb, b)
            end
        end
        local mr, mg, mb = sr * 0.0625, sg * 0.0625, sb * 0.0625
        local crg, cbg = 0, 0
        for k = 1, 16 do
            local dg = G[k] - mg
            crg = crg + (R[k] - mr) * dg
            cbg = cbg + (Bc[k] - mb) * dg
        end
        local hr, lr, hg, lg, hb, lb = mxr, mnr, mxg, mng, mxb, mnb
        if crg < 0 then hr, lr = mnr, mxr end
        if cbg < 0 then hb, lb = mnb, mxb end
        local ir, ig, ib = (hr - lr) * 0.0625, (hg - lg) * 0.0625, (hb - lb) * 0.0625
        hr, hg, hb, lr, lg, lb = hr - ir, hg - ig, hb - ib, lr + ir, lg + ig, lb + ib
        local c0 = q5(hr) * 2048 + q6(hg) * 32 + q5(hb)
        local c1 = q5(lr) * 2048 + q6(lg) * 32 + q5(lb)
        c0, c1 = max(c0, c1), min(c0, c1)
        S_ACC[1], S_ACC[2], S_ACC[3], S_ACC[4] = 0, 0, 0, 0
        local r0 = rshift(c0, 11); local g0 = band(rshift(c0, 5), 63); local b0 = band(c0, 31)
        local r1 = rshift(c1, 11); local g1 = band(rshift(c1, 5), 63); local b1 = band(c1, 31)
        r0 = r0 * 8 + rshift(r0, 2); g0 = g0 * 4 + rshift(g0, 4); b0 = b0 * 8 + rshift(b0, 2)
        r1 = r1 * 8 + rshift(r1, 2); g1 = g1 * 4 + rshift(g1, 4); b1 = b1 * 8 + rshift(b1, 2)
        local dr, dg, db = r1 - r0, g1 - g0, b1 - b0
        local wdr, wdg, wdb = wr * dr, wg * dg, wb * db
        local dd = wdr * dr + wdg * dg + wdb * db
        if c0 ~= c1 and dd >= 1e-6 then
            local sc = 3 / dd
            local a11, a22, a12 = 0, 0, 0
            local x1r, x1g, x1b, x2r, x2g, x2b = 0, 0, 0, 0, 0, 0
            for k = 1, 16 do
                local rk, gk, bk = R[k], G[k], Bc[k]
                local t = min(3, max(0, floor(((rk - r0) * wdr + (gk - g0) * wdg + (bk - b0) * wdb) * sc + 0.5)))
                local sl = S_IDX[k]
                S_ACC[sl] = S_ACC[sl] + IX4[t] * POW4[k]
                local wt, wu = WT4[t], WU4[t]
                a11 = a11 + wt * wt; a22 = a22 + wu * wu; a12 = a12 + wt * wu
                x1r, x1g, x1b = x1r + wt * rk, x1g + wt * gk, x1b + wt * bk
                x2r, x2g, x2b = x2r + wu * rk, x2g + wu * gk, x2b + wu * bk
            end
            local det = a11 * a22 - a12 * a12
            if abs(det) > 1e-6 then
                local nc0 = q5((a22 * x1r - a12 * x2r) / det) * 2048 + q6((a22 * x1g - a12 * x2g) / det) * 32 + q5((a22 * x1b - a12 * x2b) / det)
                local nc1 = q5((a11 * x2r - a12 * x1r) / det) * 2048 + q6((a11 * x2g - a12 * x1g) / det) * 32 + q5((a11 * x2b - a12 * x1b) / det)
                nc0, nc1 = max(nc0, nc1), min(nc0, nc1)
                if nc0 ~= c0 or nc1 ~= c1 then
                    c0, c1 = nc0, nc1
                    r0 = rshift(c0, 11); g0 = band(rshift(c0, 5), 63); b0 = band(c0, 31)
                    r1 = rshift(c1, 11); g1 = band(rshift(c1, 5), 63); b1 = band(c1, 31)
                    r0 = r0 * 8 + rshift(r0, 2); g0 = g0 * 4 + rshift(g0, 4); b0 = b0 * 8 + rshift(b0, 2)
                    r1 = r1 * 8 + rshift(r1, 2); g1 = g1 * 4 + rshift(g1, 4); b1 = b1 * 8 + rshift(b1, 2)
                    dr, dg, db = r1 - r0, g1 - g0, b1 - b0
                    wdr, wdg, wdb = wr * dr, wg * dg, wb * db
                    dd = wdr * dr + wdg * dg + wdb * db
                    S_ACC[1], S_ACC[2], S_ACC[3], S_ACC[4] = 0, 0, 0, 0
                    if c0 ~= c1 and dd >= 1e-6 then
                        sc = 3 / dd
                        for k = 1, 16 do
                            local t = min(3, max(0, floor(((R[k] - r0) * wdr + (G[k] - g0) * wdg + (Bc[k] - b0) * wdb) * sc + 0.5)))
                            local sl = S_IDX[k]
                            S_ACC[sl] = S_ACC[sl] + IX4[t] * POW4[k]
                        end
                    end
                end
            end
        end
        local o = bx * stride + off
        ROW[o + 1], ROW[o + 2], ROW[o + 3], ROW[o + 4] = band(c0, 255), rshift(c0, 8), band(c1, 255), rshift(c1, 8)
        ROW[o + 5], ROW[o + 6], ROW[o + 7], ROW[o + 8] = S_ACC[1], S_ACC[2], S_ACC[3], S_ACC[4]
    end
end

local function encode_dxt_v3(P, w, h, mode, alpha, parts)
    GMOT.where = "dxt"
    local bw, bh = max(1, rshift(w + 3, 2)), max(1, rshift(h + 3, 2))
    local stride = alpha and 16 or 8
    local n = bw * stride
    for by = 0, bh - 1 do
        if band(by, 3) == 3 then Y() end
        if alpha then encode_alpha_v3(alpha, w, h, by, bw) end
        encode_level_v3(P, w, h, mode, by, bw, stride, alpha and 8 or 0)
        for i = 1, n, 4000 do parts[#parts + 1] = char(unpack(ROW, i, min(n, i + 3999))) end
    end
end

local function read_chunks_v3(data)
    local nch = byte(data, 6)
    local sizes, offs = {}, {}
    local p = 7
    for i = 1, nch do sizes[i] = u32(data, p); p = p + 4 end
    for i = 1, nch do offs[i] = p; p = p + sizes[i] end
    local c0_raw = data:sub(offs[1], offs[1] + sizes[1] - 1)
    local is_raw = false
    if #c0_raw >= 10 then
        local w0, h0 = u16(c0_raw, 1), u16(c0_raw, 3)
        local npl, md, flg, _, fr, fc = byte(c0_raw, 5, 10)
        if band(flg, 4) ~= 0 and w0 >= 4 and w0 <= 16384 and h0 >= 4 and h0 <= 16384
                and npl >= 1 and npl <= 4 and md <= 3 and fr >= 1 and fc >= 1 then
            is_raw = true
        end
    end
    local function get_chunk(i)
        local raw = (i == 1) and c0_raw or data:sub(offs[i], offs[i] + sizes[i] - 1)
        if is_raw then return raw end
        local t = SysTime()
        GMOT.where = "decompress"
        local c = util.Decompress(raw)
        t = SysTime() - t
        if t > (GMOT.decompress_worst or 0) then GMOT.decompress_worst = t end
        assert(c, "decompress failed")
        Y()
        return c
    end
    return get_chunk, nch
end

local function decode_v3_core(data, preview, cache, base_planes, planes_only)
    local stats = {}
    local t0 = SysTime()
    local get_chunk = read_chunks_v3(data)
    local s = get_chunk(1)
    local w, h = u16(s, 1), u16(s, 3)
    local n_planes, mode, flags, P, frames, faces = byte(s, 5, 10)
    local pos = 11
    local steps = {}
    for i = 1, n_planes do steps[i] = f32(s, pos); pos = pos + 4 end
    local sub_c = band(flags, 1) ~= 0
    local has_alpha = band(flags, 2) ~= 0
    local is_delta = band(flags, 8) ~= 0
    local is_multi = band(flags, 16) ~= 0
    local scales, biases
    if is_delta then
        scales, biases = {}, {}
        for i = 1, n_planes do
            scales[i] = f32(s, pos); pos = pos + 4
            biases[i] = f32(s, pos); pos = pos + 4
        end
    end
    local hlen = u32(s, pos); pos = pos + 4
    local header = s:sub(pos, pos + hlen - 1); pos = pos + hlen
    local out_fmt, mips = byte(s, pos, pos + 1); pos = pos + 2

    local base_n = (mode == 0) and 3 or ((mode == 2) and 1 or 2)
    local qmats = {}
    for pi = 1, n_planes do
        if pi == 1 then qmats[pi] = (mode == 0 or mode == 2) and 0 or 2
        elseif mode == 0 and (pi == 2 or pi == 3) then qmats[pi] = 1
        else qmats[pi] = 2 end
    end

    local drop = 0
    if not planes_only then
        if preview == true then
            if P > 0 then
                drop = P
            elseif max(w, h) > 512 and not is_multi then
                local sw, sh = w, h
                while max(sw, sh) > 512 and min(sw, sh) >= 8 do
                    sw = rshift(sw, 1); sh = rshift(sh, 1); drop = drop + 1
                end
            end
        elseif type(preview) == "number" then
            drop = max(0, floor(preview))
            while drop > 0 and (floor(w / (2 ^ drop)) < 4 or floor(h / (2 ^ drop)) < 4) do
                drop = drop - 1
            end
        end
    end

    local t1 = SysTime()
    local n_slices = is_multi and (frames * faces) or 1
    local use_pool = (not planes_only) and (n_slices == 1)
    local all_slices = {}

    -- Cache fast path for single-slice textures
    if n_slices == 1 and cache and cache.planes and cache.level ~= nil and cache.level <= P then
        local clvl = cache.level
        local ch_c = max(1, floor(h / (2 ^ clvl)))
        local cw_c = max(1, floor(w / (2 ^ clvl)))
        local cn = ch_c * cw_c
        if clvl == 0 and drop == 0 then
            -- Full single-level planes already decoded during preview: copy into pooled buffers so down2_inplace stays safe!
            local PL = {}
            for pi = 1, n_planes do
                local src, cp = cache.planes[pi], pool_get()
                for i = 1, cn do cp[i] = src[i] end
                PL[pi] = cp
            end
            all_slices[1] = PL
        elseif clvl >= drop and clvl <= P and clvl > 0 then
            local PL = {}
            for pi = 1, n_planes do
                local src, cp = cache.planes[pi], pool_get()
                for i = 1, cn do cp[i] = src[i] end
                PL[pi] = cp
            end
            local stop_lvl = min(drop, P)
            for lvl = clvl - 1, stop_lvl, -1 do
                local cidx = 1 + (P - lvl)
                local sc = get_chunk(cidx)
                local cpos = 1
                local lh, lw = max(1, floor(h / (2 ^ lvl))), max(1, floor(w / (2 ^ lvl)))
                local ph, pw = max(1, floor(h / (2 ^ (lvl + 1)))), max(1, floor(w / (2 ^ (lvl + 1))))
                local ln = lh * lw
                for pi = 1, n_planes do
                    local old_pl = PL[pi]
                    local pred_up = upsample2x(old_pl, ph, pw, lh, lw, false)
                    pool_put(old_pl)
                    local rpl
                    if mode == 0 and sub_c and (pi == 2 or pi == 3) then
                        local ch, cw = rshift(lh, 1), rshift(lw, 1)
                        local rsub
                        rsub, cpos = decode_plane_v3(sc, cpos, ch, cw, steps[pi], 3, false)
                        rpl = upsample2x(rsub, ch, cw, lh, lw, false)
                        pool_put(rsub)
                    else
                        local qmid = ((mode == 0 or mode == 2) and pi <= base_n) and 3 or 2
                        rpl, cpos = decode_plane_v3(sc, cpos, lh, lw, steps[pi], qmid, false)
                    end
                    for i = 1, ln do pred_up[i] = pred_up[i] + rpl[i] end
                    pool_put(rpl)
                    PL[pi] = pred_up
                end
            end
            all_slices[1] = PL
        end
    end

    if #all_slices == 0 then
        local pw_p, ph_p = max(1, floor(w / (2 ^ P))), max(1, floor(h / (2 ^ P)))
        local stop_lvl = min(drop, P)
        local own = not use_pool
        for sl = 1, n_slices do
            local PL = {}
            for pi = 1, n_planes do
                local qstep_lvl = steps[pi] * (P > 0 and 0.85 or 1.0)
                local pl
                if mode == 0 and sub_c and (pi == 2 or pi == 3) then
                    local ch, cw = rshift(ph_p, 1), rshift(pw_p, 1)
                    local psub
                    psub, pos = decode_plane_v3(s, pos, ch, cw, qstep_lvl, qmats[pi], false)
                    pl = upsample2x(psub, ch, cw, ph_p, pw_p, own)
                    pool_put(psub)
                else
                    pl, pos = decode_plane_v3(s, pos, ph_p, pw_p, qstep_lvl, qmats[pi], own)
                end
                if is_delta then
                    assert(base_planes and base_planes[pi], "GMOT v3 delta missing base_planes")
                    local bp, sc, bi = base_planes[pi], scales[pi], biases[pi]
                    for i = 1, ph_p * pw_p do pl[i] = sc * bp[i] + bi + pl[i] end
                end
                PL[pi] = pl
            end
            if P > 0 and stop_lvl < P then
                for lvl = P - 1, stop_lvl, -1 do
                    local cidx = 1 + (P - lvl)
                    local sc = get_chunk(cidx)
                    local cpos = 1
                    local lh, lw = max(1, floor(h / (2 ^ lvl))), max(1, floor(w / (2 ^ lvl)))
                    local ph, pw = max(1, floor(h / (2 ^ (lvl + 1)))), max(1, floor(w / (2 ^ (lvl + 1))))
                    local ln = lh * lw
                    for pi = 1, n_planes do
                        local old_pl = PL[pi]
                        local pred_up = upsample2x(old_pl, ph, pw, lh, lw, own)
                        if not own then pool_put(old_pl) end
                        local rpl
                        if mode == 0 and sub_c and (pi == 2 or pi == 3) then
                            local ch, cw = rshift(lh, 1), rshift(lw, 1)
                            local rsub
                            rsub, cpos = decode_plane_v3(sc, cpos, ch, cw, steps[pi], 3, false)
                            rpl = upsample2x(rsub, ch, cw, lh, lw, false)
                            pool_put(rsub)
                        else
                            local qmid = ((mode == 0 or mode == 2) and pi <= base_n) and 3 or 2
                            rpl, cpos = decode_plane_v3(sc, cpos, lh, lw, steps[pi], qmid, false)
                        end
                        for i = 1, ln do pred_up[i] = pred_up[i] + rpl[i] end
                        pool_put(rpl)
                        PL[pi] = pred_up
                    end
                end
            end
            all_slices[sl] = PL
        end
    end

    if planes_only then return all_slices[1], { w = w, h = h, mode = mode, n_planes = n_planes } end

    -- Populate or advance cache for preview -> half -> full promotion (both P > 0 and single-level P == 0!)
    local cur_w = max(1, floor(w / (2 ^ min(drop, P))))
    local cur_h = max(1, floor(h / (2 ^ min(drop, P))))
    if n_slices == 1 and cache and drop > 0 then
        local cached_lvl = min(drop, P)
        if not cache.planes or cached_lvl < (cache.level or 99) then
            local copy = {}
            local src_pl = all_slices[1]
            local cn = cur_w * cur_h
            for pi = 1, n_planes do
                local src, cp = src_pl[pi], {}
                for i = 1, cn do cp[i] = src[i] end
                copy[pi] = cp
            end
            cache.planes, cache.level = copy, cached_lvl
        end
    end

    -- Extra box-downsample if drop > P (single-level <=1024px preview -> 512px)
    local extra_drop = max(0, drop - P)
    local out_w, out_h = cur_w, cur_h
    if extra_drop > 0 then
        for _ = 1, extra_drop do
            local nw, nh
            for sl = 1, n_slices do
                local PL = all_slices[sl]
                for pi = 1, n_planes do PL[pi], nw, nh = down2_inplace(PL[pi], out_w, out_h) end
            end
            out_w, out_h = nw, nh
        end
    end

    local out_mips = mips
    if drop > 0 and mips > 1 then out_mips = max(1, mips - drop) end
    if drop > 0 then
        header = header:sub(1, 16) .. char(band(out_w, 255), rshift(out_w, 8), band(out_h, 255), rshift(out_h, 8))
            .. header:sub(21, 56) .. char(out_mips) .. header:sub(58)
    end

    local t2 = SysTime()
    stats.dct = t2 - t1
    local raw_order = RAW3[out_fmt]
    local levels = {}
    local cw, ch = out_w, out_h
    for m = 1, out_mips do
        local parts = {}
        for sl = 1, n_slices do
            local PL = all_slices[sl]
            local alpha_p = has_alpha and PL[n_planes] or nil
            if raw_order then
                encode_raw_v3(PL, cw, ch, mode, alpha_p, raw_order, parts)
            else
                encode_dxt_v3(PL, cw, ch, mode, alpha_p, parts)
            end
        end
        GMOT.where = "concat level"
        levels[m] = concat(parts)
        if m < out_mips then
            local nw, nh
            for sl = 1, n_slices do
                local PL = all_slices[sl]
                for pi = 1, n_planes do PL[pi], nw, nh = down2_inplace(PL[pi], cw, ch) end
            end
            cw, ch = nw, nh
        end
        Y()
    end
    if use_pool then
        local PL = all_slices[1]
        for pi = 1, n_planes do pool_put(PL[pi]) end
    end
    stats.dxt = SysTime() - t2
    local order = { header }
    for m = out_mips, 1, -1 do order[#order + 1] = levels[m] end
    GMOT.where = "concat vtf"
    local vtf = concat(order)
    stats.total = SysTime() - t0
    stats.w, stats.h, stats.fmt, stats.mips = out_w, out_h, out_fmt, out_mips
    return vtf, stats
end

function GMOT._DecodeV3(data, preview, cache, base_planes)
    return decode_v3_core(data, preview, cache, base_planes, false)
end

function GMOT.DecodePlanes(data, base_planes)
    assert(data:sub(1, 5) == "GMOT\3", "DecodePlanes requires GMOT v3")
    return decode_v3_core(data, false, nil, base_planes, true)
end

function GMOT.UnpackSolid(pack_bytes)
    assert(pack_bytes and pack_bytes:sub(1, 5) == "GMOP\1", "not GMOP v1")
    local t = SysTime()
    GMOT.where = "decompress_solid"
    local raw = util.Decompress(pack_bytes:sub(6))
    t = SysTime() - t
    if t > (GMOT.decompress_worst or 0) then GMOT.decompress_worst = t end
    assert(raw, "solid pack decompress failed")
    Y()
    return raw
end
end -- end GMOT v3

function GMOT.Decode(data, preview, cache, base_planes)
    local ver = data and string.byte(data, 5)
    if ver == 3 then return GMOT._DecodeV3(data, preview, cache, base_planes) end
    return GMOT._DecodeV2(data, preview, cache)
end
