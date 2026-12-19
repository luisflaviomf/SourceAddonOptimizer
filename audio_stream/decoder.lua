-- GMOA v2.1 Turbo Streaming Ring-Buffer Audio Decoder (Garry's Mod LuaJIT 2.1)
-- Strict-global clean: mutates only _G.GMOA.
-- Decodes LZMA-compressed GMOA v2.1 blobs directly into native Source Engine PCM16 WAVs
-- with sample-accurate RIFF `cue ` loop chunks, matching C++ gmoa_native.dll within <= 1 LSB.
--
-- LuaJIT 2.1 optimizations:
--   * 1-based array LUTs (BYTE_CHAR[1..256], STEP_LUT[1..256], POW43[1..255]) -> zero hash lookups
--   * Zero-alloc 16 KiB EMIT_BUF + branchless min/max clamp + 2's-complement bit ops (eliminates
--     multi-arg string.char NYI trace aborts and millions of transient interned strings)
--   * Mixed-radix Radix-4 DIT Inverse FFT with zero-mul stage-1 & unrolled len=8 stage-2
--   * Pre-scaled Voronoi windows + fused post-twiddle OLA scatter (eliminates intermediate c4 array)
--   * fmod-free PNS LCG and bitmask sign unpacking

local GMOA = _G.GMOA
if not GMOA then
    GMOA = {}
    _G.GMOA = GMOA
end

do
    local byte, char, floor, sqrt = string.byte, string.char, math.floor, math.sqrt
    local sin, cos, log, pi, min, max = math.sin, math.cos, math.log, math.pi, math.min, math.max
    local concat = table.concat
    local band, rshift, bxor = bit.band, bit.rshift, bit.bxor

    local NOOP = function() end
    local Y = NOOP
    function GMOA.SetYield(f) Y = f or NOOP end
    function GMOA.GetYield() return Y ~= NOOP and Y or nil end

    -- 1-based contiguous array LUTs (keeps every lookup inside LuaJIT's array part)
    local BYTE_CHAR = {}
    for i = 0, 255 do BYTE_CHAR[i + 1] = char(i) end
    local Z0 = BYTE_CHAR[1]

    local POW43 = {}
    for i = 1, 255 do POW43[i] = i ^ (4 / 3) end

    local STEP_LUT = {}
    for sf = -128, 127 do STEP_LUT[sf + 129] = 2 ^ (sf / 6) end

    local SQRT3 = sqrt(3)
    local C45 = sqrt(0.5)
    local LCG_A, LCG_C, M32 = 1664525, 1013904223, 4294967296
    local INV_M32 = 1 / 4294967296
    local TWO_OVER_M32 = 2 / 4294967296

    local EMIT_BUF = {}
    local EMIT_FLUSH = 12288
    for i = 1, 16384 do EMIT_BUF[i] = Z0 end

    local function u16(s, p)
        local a, b = byte(s, p, p + 1)
        return a + b * 256
    end
    local function u32(s, p)
        local a, b, c, d = byte(s, p, p + 3)
        return a + b * 256 + c * 65536 + d * 16777216
    end
    local function pack_u16(v)
        return char(v % 256, floor(v / 256) % 256)
    end
    local function pack_u32(v)
        return char(v % 256, floor(v / 256) % 256, floor(v / 65536) % 256, floor(v / 16777216) % 256)
    end

    local ENGINE_CACHE = {}
    local SFB_CACHE = {}

    local function get_engine(N)
        local e = ENGINE_CACHE[N]
        if e then return e end
        local M = N / 2

        -- Mixed-radix factorization for DIT inverse FFT: optional radix-2 stage 1, then radix-4 stages
        local radices = {}
        local rem = M
        while rem >= 4 do
            radices[#radices + 1] = 4
            rem = rem / 4
        end
        local has_r2 = (rem == 2)
        if has_r2 then radices[#radices + 1] = 2 end
        local nrad = #radices
        for i = 1, floor(nrad / 2) do
            radices[i], radices[nrad - i + 1] = radices[nrad - i + 1], radices[i]
        end

        local bitrev = {}
        for p = 0, M - 1 do
            local v = p
            local dst = 0
            for s = nrad, 1, -1 do
                local r = radices[s]
                local d = v % r
                v = (v - d) / r
                dst = dst * r + d
            end
            bitrev[p + 1] = dst + 1
        end

        local tw_re, tw_im = {}, {}
        for p = 0, M - 1 do
            local a = pi * (p + 0.125) / N
            tw_re[p + 1] = cos(a); tw_im[p + 1] = sin(a)
        end

        local r4_stages = {}
        local step = has_r2 and 2 or 1
        while step * 4 <= M do
            local len = step * 4
            local ang = 2 * pi / len
            local w1r, w1i, w2r, w2i, w3r, w3i = {}, {}, {}, {}, {}, {}
            for j = 0, step - 1 do
                local a1 = ang * j
                local a2 = a1 * 2
                local a3 = a1 * 3
                w1r[j + 1] = cos(a1); w1i[j + 1] = sin(a1)
                w2r[j + 1] = cos(a2); w2i[j + 1] = sin(a2)
                w3r[j + 1] = cos(a3); w3i[j + 1] = sin(a3)
            end
            r4_stages[#r4_stages + 1] = {
                step = step, len = len,
                w1r = w1r, w1i = w1i,
                w2r = w2r, w2i = w2i,
                w3r = w3r, w3i = w3i,
            }
            step = len
        end

        local function vwin(i, L)
            local s = sin(pi * (i + 0.5) / L)
            return sin(0.5 * pi * s * s)
        end
        local sc, nsc = 2 / N, -2 / N
        local function mk_scaled_win(ls, rs)
            local w = {}
            local S = N / 4
            local pad = (N - S) / 2
            if not ls then
                for i = 0, N - 1 do w[i + 1] = vwin(i, 2 * N) end
            else
                for i = 0, pad - 1 do w[i + 1] = 0 end
                for i = 0, S - 1 do w[pad + i + 1] = vwin(i, 2 * S) end
                for i = pad + S, N - 1 do w[i + 1] = 1 end
            end
            if not rs then
                for i = 0, N - 1 do w[N + i + 1] = vwin(N + i, 2 * N) end
            else
                for i = 0, pad - 1 do w[N + i + 1] = 1 end
                for i = 0, S - 1 do w[N + pad + i + 1] = vwin(S + i, 2 * S) end
                for i = pad + S, N - 1 do w[N + i + 1] = 0 end
            end
            -- Fold +2/N into [1..M] and -2/N into [M+1..2N]
            for i = 1, M do w[i] = w[i] * sc end
            for i = M + 1, 2 * N do w[i] = w[i] * nsc end
            return w
        end

        e = {
            N = N, M = M, M_half = M / 2, M3 = 3 * M,
            has_r2 = has_r2, r4_stages = r4_stages,
            bitrev = bitrev, tw_re = tw_re, tw_im = tw_im,
            w_ll = mk_scaled_win(false, false), w_ls = mk_scaled_win(false, true),
            w_sl = mk_scaled_win(true, false),  w_ss = mk_scaled_win(true, true),
            re = {}, im = {}, X0 = {}, X1 = {},
        }
        for i = 1, M do e.re[i] = 0; e.im[i] = 0 end
        for i = 1, N do e.X0[i] = 0; e.X1[i] = 0 end
        ENGINE_CACHE[N] = e
        return e
    end

    local function asinh(x) return log(x + sqrt(x * x + 1)) end

    local function get_sfb_edges(N, sr)
        local key = N * 65536 + sr
        local ed = SFB_CACHE[key]
        if ed then return ed end
        local df = sr / (2 * N)
        local function bark(hz) return 7.0 * asinh(hz / 650.0) end
        local step_bark = N >= 512 and 0.85 or (N >= 256 and 1.1 or 1.8)
        local min_step = N >= 512 and 4 or 2
        ed = { 0 }
        local cur = 0
        while cur < N do
            local b0 = bark(cur * df)
            local nxt = cur + min_step
            while nxt < N and bark(nxt * df) - b0 < step_bark do nxt = nxt + 1 end
            if N - nxt < 4 then nxt = N end
            ed[#ed + 1] = nxt
            cur = nxt
        end
        SFB_CACHE[key] = ed
        return ed
    end

    -- Radix-4 DIT Inverse FFT + pre-scaled window + fused post-twiddle OLA scatter into 2*N buffer
    local function imdct_ola(eng, X, swin, out, base)
        local N, M = eng.N, eng.M
        local re, im = eng.re, eng.im
        local bitrev = eng.bitrev
        local tw_re, tw_im = eng.tw_re, eng.tw_im

        -- Pre-twiddle + mixed-radix digit-reversal scatter
        for p = 0, M - 1 do
            local a = X[2 * p + 1]
            local b = -X[N - 2 * p]
            local tr, ti = tw_re[p + 1], tw_im[p + 1]
            local dst = bitrev[p + 1]
            re[dst] = a * tr - b * ti
            im[dst] = a * ti + b * tr
        end

        local stages = eng.r4_stages
        local s_start = 1
        if eng.has_r2 then
            -- Stage 1: zero-mul radix-2 (len=2)
            for i = 1, M, 2 do
                local i2 = i + 1
                local ar, ai = re[i], im[i]
                local br, bi = re[i2], im[i2]
                re[i] = ar + br; im[i] = ai + bi
                re[i2] = ar - br; im[i2] = ai - bi
            end
            -- Stage 2: unrolled radix-4 (step=2, len=8) - avoids 2-iteration inner loop trace exits
            if #stages >= 1 and stages[1].step == 2 then
                s_start = 2
                local c45 = C45
                for i = 0, M - 1, 8 do
                    -- j = 0: W1 = W2 = W3 = 1 (zero muls)
                    local i1, i3, i5, i7 = i + 1, i + 3, i + 5, i + 7
                    local ar, ai = re[i1], im[i1]
                    local br, bi = re[i3], im[i3]
                    local cr, ci = re[i5], im[i5]
                    local dr, di = re[i7], im[i7]
                    local t0r, t0i = ar + cr, ai + ci
                    local t1r, t1i = ar - cr, ai - ci
                    local t2r, t2i = br + dr, bi + di
                    local t3r, t3i = br - dr, bi - di
                    re[i1] = t0r + t2r; im[i1] = t0i + t2i
                    re[i3] = t1r - t3i; im[i3] = t1i + t3r
                    re[i5] = t0r - t2r; im[i5] = t0i - t2i
                    re[i7] = t1r + t3i; im[i7] = t1i - t3r

                    -- j = 1: W1=(c45,c45), W2=(0,1), W3=(-c45,c45) (only 4 muls total!)
                    local i2, i4, i6, i8 = i + 2, i + 4, i + 6, i + 8
                    ar, ai = re[i2], im[i2]
                    local b0r, b0i = re[i4], im[i4]
                    local c0r, c0i = re[i6], im[i6]
                    local d0r, d0i = re[i8], im[i8]
                    br = (b0r - b0i) * c45; bi = (b0r + b0i) * c45
                    cr = -c0i;              ci = c0r
                    dr = -(d0r + d0i) * c45; di = (d0r - d0i) * c45
                    t0r, t0i = ar + cr, ai + ci
                    t1r, t1i = ar - cr, ai - ci
                    t2r, t2i = br + dr, bi + di
                    t3r, t3i = br - dr, bi - di
                    re[i2] = t0r + t2r; im[i2] = t0i + t2i
                    re[i4] = t1r - t3i; im[i4] = t1i + t3r
                    re[i6] = t0r - t2r; im[i6] = t0i - t2i
                    re[i8] = t1r + t3i; im[i8] = t1i - t3r
                end
            end
        else
            -- Stage 1: zero-mul radix-4 (step=1, len=4)
            s_start = 2
            for i = 1, M, 4 do
                local ar, ai = re[i],     im[i]
                local br, bi = re[i + 1], im[i + 1]
                local cr, ci = re[i + 2], im[i + 2]
                local dr, di = re[i + 3], im[i + 3]
                local t0r, t0i = ar + cr, ai + ci
                local t1r, t1i = ar - cr, ai - ci
                local t2r, t2i = br + dr, bi + di
                local t3r, t3i = br - dr, bi - di
                re[i]     = t0r + t2r; im[i]     = t0i + t2i
                re[i + 1] = t1r - t3i; im[i + 1] = t1i + t3r
                re[i + 2] = t0r - t2r; im[i + 2] = t0i - t2i
                re[i + 3] = t1r + t3i; im[i + 3] = t1i - t3r
            end
        end

        -- Remaining radix-4 stages (step >= 4)
        for s = s_start, #stages do
            local st = stages[s]
            local step, len = st.step, st.len
            local w1r, w1i = st.w1r, st.w1i
            local w2r, w2i = st.w2r, st.w2i
            local w3r, w3i = st.w3r, st.w3i
            local step2, step3 = step * 2, step * 3
            for i = 0, M - 1, len do
                for j = 1, step do
                    local i0 = i + j
                    local i1 = i0 + step
                    local i2 = i0 + step2
                    local i3 = i0 + step3

                    local ar, ai = re[i0], im[i0]
                    local b0r, b0i = re[i1], im[i1]
                    local c0r, c0i = re[i2], im[i2]
                    local d0r, d0i = re[i3], im[i3]

                    local wr1, wi1 = w1r[j], w1i[j]
                    local br = b0r * wr1 - b0i * wi1
                    local bi = b0r * wi1 + b0i * wr1

                    local wr2, wi2 = w2r[j], w2i[j]
                    local cr = c0r * wr2 - c0i * wi2
                    local ci = c0r * wi2 + c0i * wr2

                    local wr3, wi3 = w3r[j], w3i[j]
                    local dr = d0r * wr3 - d0i * wi3
                    local di = d0r * wi3 + d0i * wr3

                    local t0r, t0i = ar + cr, ai + ci
                    local t1r, t1i = ar - cr, ai - ci
                    local t2r, t2i = br + dr, bi + di
                    local t3r, t3i = br - dr, bi - di

                    re[i0] = t0r + t2r; im[i0] = t0i + t2i
                    re[i1] = t1r - t3i; im[i1] = t1i + t3r
                    re[i2] = t0r - t2r; im[i2] = t0i - t2i
                    re[i3] = t1r + t3i; im[i3] = t1i - t3r
                end
            end
        end

        -- Fused post-twiddle + pre-scaled window + OLA scatter (zero intermediate c4 buffer)
        local Mh, M3 = eng.M_half, eng.M3
        for q = 0, Mh - 1 do
            local r, m = re[q + 1], im[q + 1]
            local tr, ti = tw_re[q + 1], tw_im[q + 1]
            local ve = r * tr - m * ti
            local vo = r * ti + m * tr

            local ie = 2 * q + 1
            local p1 = M3 - ie + 1
            local p2 = M3 + ie
            out[base + p1] = out[base + p1] + ve * swin[p1]
            out[base + p2] = out[base + p2] + ve * swin[p2]

            local io = N - 2 * q
            local p3 = io - M
            local p4 = M3 - io + 1
            out[base + p3] = out[base + p3] + vo * swin[p3]
            out[base + p4] = out[base + p4] + vo * swin[p4]
        end
        for q = Mh, M - 1 do
            local r, m = re[q + 1], im[q + 1]
            local tr, ti = tw_re[q + 1], tw_im[q + 1]
            local ve = r * tr - m * ti
            local vo = r * ti + m * tr

            local ie = 2 * q + 1
            local p1 = ie - M
            local p2 = M3 - ie + 1
            out[base + p1] = out[base + p1] + ve * swin[p1]
            out[base + p2] = out[base + p2] + ve * swin[p2]

            local io = N - 2 * q
            local p3 = M3 - io + 1
            local p4 = M3 + io
            out[base + p3] = out[base + p3] + vo * swin[p3]
            out[base + p4] = out[base + p4] + vo * swin[p4]
        end
    end

    local function read_mag_sign_nibbles(s, pos)
        local n = u32(s, pos); pos = pos + 4
        local vals = {}
        local esc_idx = {}
        local ne = 0
        local nbytes = rshift(n + 1, 1)
        local n_even = rshift(n, 1)
        local p0 = pos - 1
        for i = 1, n_even do
            local pk = byte(s, p0 + i)
            local lo = band(pk, 15)
            local hi = rshift(pk, 4)
            local i0 = i + i - 1
            if lo == 15 then ne = ne + 1; esc_idx[ne] = i0; vals[i0] = 1 else vals[i0] = lo end
            if hi == 15 then ne = ne + 1; esc_idx[ne] = i0 + 1; vals[i0 + 1] = 1 else vals[i0 + 1] = hi end
        end
        if nbytes > n_even then
            local lo = band(byte(s, p0 + nbytes), 15)
            if lo == 15 then ne = ne + 1; esc_idx[ne] = n; vals[n] = 1 else vals[n] = lo end
        end
        pos = pos + nbytes
        local ne8 = u32(s, pos); pos = pos + 4
        local esc16_idx = {}
        local ne16_i = 0
        local p8 = pos - 1
        for i = 1, ne8 do
            local b = byte(s, p8 + i)
            local idx = esc_idx[i]
            if b == 255 then ne16_i = ne16_i + 1; esc16_idx[ne16_i] = idx
            else vals[idx] = b end
        end
        pos = pos + ne8
        local ne16 = u32(s, pos); pos = pos + 4
        for i = 1, ne16 do
            local a = u16(s, pos); pos = pos + 2
            vals[esc16_idx[i]] = a
        end
        local nsign = u32(s, pos); pos = pos + 4
        local sp0 = pos - 1
        pos = pos + nsign
        if nsign > 0 then
            local smask, sbpos = 1, 1
            local sbyte = byte(s, sp0 + 1)
            for i = 1, n do
                local v = vals[i]
                if v > 0 then
                    if band(sbyte, smask) ~= 0 then vals[i] = -v end
                    smask = smask + smask
                    if smask == 256 then
                        smask = 1; sbpos = sbpos + 1
                        if sbpos <= nsign then sbyte = byte(s, sp0 + sbpos) end
                    end
                end
            end
        end
        return vals, pos
    end

    local function read_block_set(raw, pos, coded_ch, nF, nb, edges)
        local ds = {}
        if nF == 0 then return ds, pos end
        local tot = nb * nF
        local bm_bytes = rshift(tot + 3, 2)
        local full4 = rshift(tot, 2)
        for c = 1, coded_ch do
            local bm_flat = {}
            local p0 = pos - 1
            for i = 1, full4 do
                local v = byte(raw, p0 + i)
                local b0 = 4 * i - 3
                bm_flat[b0]     = band(v, 3)
                bm_flat[b0 + 1] = band(rshift(v, 2), 3)
                bm_flat[b0 + 2] = band(rshift(v, 4), 3)
                bm_flat[b0 + 3] = rshift(v, 6)
            end
            if bm_bytes > full4 then
                local v = byte(raw, p0 + bm_bytes)
                local b0 = 4 * full4 + 1
                bm_flat[b0] = band(v, 3)
                if b0 + 1 <= tot then bm_flat[b0 + 1] = band(rshift(v, 2), 3) end
                if b0 + 2 <= tot then bm_flat[b0 + 2] = band(rshift(v, 4), 3) end
                if b0 + 3 <= tot then bm_flat[b0 + 3] = rshift(v, 6) end
            end
            pos = pos + bm_bytes
            local bmode, param = {}, {}
            local band_cf_cnt = {}
            for b = 0, nb - 1 do
                local boff = b * nF
                local prev = 0
                local ccnt = 0
                for f = 0, nF - 1 do
                    local m = bm_flat[boff + f + 1]
                    local idx = f * nb + b + 1
                    bmode[idx] = m
                    if m ~= 0 then
                        local d = byte(raw, pos); pos = pos + 1
                        if d > 127 then d = d - 256 end
                        prev = prev + d
                        if prev > 127 then prev = prev - 256 elseif prev < -128 then prev = prev + 256 end
                        param[idx] = prev
                        if m == 2 then ccnt = ccnt + 1 end
                    else
                        param[idx] = 0
                    end
                end
                band_cf_cnt[b + 1] = ccnt
            end
            Y()
            local all_q
            all_q, pos = read_mag_sign_nibbles(raw, pos)
            local band_q_off = {}
            local off = 0
            for b = 0, nb - 1 do
                band_q_off[b + 1] = off
                off = off + band_cf_cnt[b + 1] * (edges[b + 2] - edges[b + 1])
            end
            ds[c] = {
                bmode = bmode, param = param, all_q = all_q,
                band_cf_cnt = band_cf_cnt, band_q_off = band_q_off,
                cf_cur = {},
            }
            for b = 1, nb do ds[c].cf_cur[b] = 0 end
        end
        return ds, pos
    end

    local function synth_spec(rng, fidx, nb, edges, ds, ref_mid, X_out)
        local bmode, param, all_q = ds.bmode, ds.param, ds.all_q
        local cf_cnt, q_off, cf_cur = ds.band_cf_cnt, ds.band_q_off, ds.cf_cur
        local p43, sl = POW43, STEP_LUT
        local foff = fidx * nb
        for b = 0, nb - 1 do
            local m = bmode[foff + b + 1]
            local b0 = edges[b + 1]
            local b1 = edges[b + 2]
            if m == 0 then
                for k = b0 + 1, b1 do X_out[k] = 0 end
            elseif m == 2 then
                local st = sl[param[foff + b + 1] + 129]
                local cfi = cf_cur[b + 1]
                cf_cur[b + 1] = cfi + 1
                local cnt = cf_cnt[b + 1]
                local qpos = q_off[b + 1] + cfi + 1
                for k = b0 + 1, b1 do
                    local q = all_q[qpos]
                    qpos = qpos + cnt
                    if q == 0 then
                        X_out[k] = 0
                    elseif q > 0 then
                        X_out[k] = (q <= 255 and p43[q] or (q ^ (4 / 3))) * st
                    else
                        local a = -q
                        X_out[k] = -(a <= 255 and p43[a] or (a ^ (4 / 3))) * st
                    end
                end
            elseif m == 1 then
                local amp = sl[param[foff + b + 1] + 129] * SQRT3
                for k = b0 + 1, b1 do
                    local p = LCG_A * rng + LCG_C
                    rng = p - floor(p * INV_M32) * M32
                    X_out[k] = (rng * TWO_OVER_M32 - 1) * amp
                end
            else
                local alpha = param[foff + b + 1] * (1 / 32)
                for k = b0 + 1, b1 do
                    X_out[k] = alpha * ref_mid[k]
                end
            end
        end
        return rng
    end

    -- Zero-allocation 1-based BYTE_CHAR PCM16 packer with 16 KiB reusable buffer
    local function emit_hop(parts, np, ek, ch_mode, c0, c1, count)
        local BC, eb = BYTE_CHAR, EMIT_BUF
        if ch_mode == 0 then
            for i = 1, count do
                local q = floor(min(max(c0[i] * 32768 + 0.5, -32768), 32767))
                eb[ek + 1] = BC[band(q, 255) + 1]
                eb[ek + 2] = BC[band(rshift(q, 8), 255) + 1]
                ek = ek + 2
            end
        elseif ch_mode == 1 then
            for i = 1, count do
                local q = floor(min(max(c0[i] * 32768 + 0.5, -32768), 32767))
                local a = BC[band(q, 255) + 1]
                local b = BC[band(rshift(q, 8), 255) + 1]
                eb[ek + 1] = a; eb[ek + 2] = b; eb[ek + 3] = a; eb[ek + 4] = b
                ek = ek + 4
            end
        elseif ch_mode == 2 then
            local z = Z0
            for i = 1, count do
                local q = floor(min(max(c0[i] * 32768 + 0.5, -32768), 32767))
                eb[ek + 1] = BC[band(q, 255) + 1]
                eb[ek + 2] = BC[band(rshift(q, 8), 255) + 1]
                eb[ek + 3] = z; eb[ek + 4] = z
                ek = ek + 4
            end
        elseif ch_mode == 3 then
            local z = Z0
            for i = 1, count do
                local q = floor(min(max(c0[i] * 32768 + 0.5, -32768), 32767))
                eb[ek + 1] = z; eb[ek + 2] = z
                eb[ek + 3] = BC[band(q, 255) + 1]
                eb[ek + 4] = BC[band(rshift(q, 8), 255) + 1]
                ek = ek + 4
            end
        elseif ch_mode == 4 then
            for i = 1, count do
                local m0, s0 = c0[i], c1[i]
                local ql = floor(min(max((m0 + s0) * 32768 + 0.5, -32768), 32767))
                local qr = floor(min(max((m0 - s0) * 32768 + 0.5, -32768), 32767))
                eb[ek + 1] = BC[band(ql, 255) + 1]
                eb[ek + 2] = BC[band(rshift(ql, 8), 255) + 1]
                eb[ek + 3] = BC[band(qr, 255) + 1]
                eb[ek + 4] = BC[band(rshift(qr, 8), 255) + 1]
                ek = ek + 4
            end
        else
            for i = 1, count do
                local ql = floor(min(max(c0[i] * 32768 + 0.5, -32768), 32767))
                local qr = floor(min(max(c1[i] * 32768 + 0.5, -32768), 32767))
                eb[ek + 1] = BC[band(ql, 255) + 1]
                eb[ek + 2] = BC[band(rshift(ql, 8), 255) + 1]
                eb[ek + 3] = BC[band(qr, 255) + 1]
                eb[ek + 4] = BC[band(rshift(qr, 8), 255) + 1]
                ek = ek + 4
            end
        end
        if ek >= EMIT_FLUSH then
            np = np + 1
            parts[np] = concat(eb, "", 1, ek)
            ek = 0
        end
        return np, ek
    end

    local function make_cue_chunk(loop_start)
        local ls = pack_u32(loop_start)
        local z = pack_u32(0)
        return "cue " .. pack_u32(28) .. pack_u32(1) .. pack_u32(1) .. ls .. "data" .. z .. z .. ls
    end

    function GMOA.DecodeRaw(raw, extra_tail)
        if not raw or #raw < 18 then error("gmoa: truncated header") end
        local pos = 1
        local ver = byte(raw, pos); pos = pos + 1
        if ver ~= 2 then error("gmoa: unsupported version " .. tostring(ver)) end
        local flags = byte(raw, pos); pos = pos + 1
        local ch_mode = byte(raw, pos); pos = pos + 1
        local sr_code = byte(raw, pos); pos = pos + 1
        local N = u16(raw, pos); pos = pos + 2
        local out_frames = u32(raw, pos); pos = pos + 4
        local n_frames = u32(raw, pos); pos = pos + 4
        local nb_long = u16(raw, pos); pos = pos + 2
        local nb_short = u16(raw, pos); pos = pos + 2

        local has_loop = band(flags, 8) ~= 0
        local loop_start = 0
        if has_loop then
            loop_start = u32(raw, pos); pos = pos + 4
        end

        local out_sr = sr_code == 0 and 11025 or (sr_code == 1 and 22050 or 44100)
        local out_ch = ch_mode == 0 and 1 or 2
        local coded_ch = (ch_mode == 4 or ch_mode == 5) and 2 or 1
        local has_short = band(flags, 2) ~= 0

        local is_short = {}
        local n_short = 0
        if has_short then
            for f = 1, n_frames do
                local v = byte(raw, pos); pos = pos + 1
                is_short[f] = v
                if v ~= 0 then n_short = n_short + 1 end
            end
        else
            for f = 1, n_frames do is_short[f] = 0 end
        end
        local n_long = n_frames - n_short
        local S = N / 4

        local eng_long = get_engine(N)
        local eng_short = get_engine(S)
        local sfb_long = get_sfb_edges(N, out_sr)
        local sfb_short = get_sfb_edges(S, out_sr)

        local long_ds, short_ds
        long_ds, pos = read_block_set(raw, pos, coded_ch, n_long, nb_long, sfb_long)
        if n_short > 0 then
            short_ds, pos = read_block_set(raw, pos, coded_ch, n_short * 4, nb_short, sfb_short)
        end
        Y()

        -- Per-call local OLA ring buffers (100% re-entrancy safe across coroutine yields!)
        local ola0, ola1 = {}, {}
        for i = 1, 2 * N do ola0[i] = 0 end
        if coded_ch == 2 then
            for i = 1, 2 * N do ola1[i] = 0 end
        end

        local data_bytes = out_frames * out_ch * 2
        local tail = extra_tail or (has_loop and make_cue_chunk(loop_start) or "")
        local parts = {
            "RIFF", pack_u32(36 + data_bytes + #tail),
            "WAVEfmt ", pack_u32(16), pack_u16(1), pack_u16(out_ch),
            pack_u32(out_sr), pack_u32(out_sr * out_ch * 2), pack_u16(out_ch * 2), pack_u16(16),
            "data", pack_u32(data_bytes),
        }
        local np = #parts
        local ek = 0
        local emitted = 0

        local rng0 = 0x12345678
        local rng1 = bxor(0x12345678, 2654435761)
        if rng1 < 0 then rng1 = rng1 + M32 end
        local X0, X1 = eng_long.X0, eng_long.X1
        local Xs0, Xs1 = eng_short.X0, eng_short.X1
        local pad_s = (N - S) / 2
        local lf, sfi = 0, 0

        for f = 1, n_frames do
            if f % 4 == 0 then
                if ek > 0 then
                    np = np + 1
                    parts[np] = concat(EMIT_BUF, "", 1, ek)
                    ek = 0
                end
                Y()
            end
            if is_short[f] == 0 then
                local ls = f > 1 and is_short[f - 1] ~= 0
                local rs = f < n_frames and is_short[f + 1] ~= 0
                local win = (not ls and not rs) and eng_long.w_ll
                         or (not ls and rs and eng_long.w_ls
                         or (ls and not rs and eng_long.w_sl or eng_long.w_ss))
                rng0 = synth_spec(rng0, lf, nb_long, sfb_long, long_ds[1], X0, X0)
                imdct_ola(eng_long, X0, win, ola0, 0)
                if coded_ch == 2 then
                    rng1 = synth_spec(rng1, lf, nb_long, sfb_long, long_ds[2], X0, X1)
                    imdct_ola(eng_long, X1, win, ola1, 0)
                end
                lf = lf + 1
            else
                for j = 0, 3 do
                    local srow = sfi * 4 + j
                    local sb = pad_s + j * S
                    rng0 = synth_spec(rng0, srow, nb_short, sfb_short, short_ds[1], Xs0, Xs0)
                    imdct_ola(eng_short, Xs0, eng_short.w_ll, ola0, sb)
                    if coded_ch == 2 then
                        rng1 = synth_spec(rng1, srow, nb_short, sfb_short, short_ds[2], Xs0, Xs1)
                        imdct_ola(eng_short, Xs1, eng_short.w_ll, ola1, sb)
                    end
                end
                sfi = sfi + 1
            end

            if f >= 2 and emitted < out_frames then
                local take = out_frames - emitted
                if take > N then take = N end
                np, ek = emit_hop(parts, np, ek, ch_mode, ola0, ola1, take)
                emitted = emitted + take
            end
            for i = 1, N do
                ola0[i] = ola0[N + i]
                ola0[N + i] = 0
            end
            if coded_ch == 2 then
                for i = 1, N do
                    ola1[i] = ola1[N + i]
                    ola1[N + i] = 0
                end
            end
        end

        if ek > 0 then np = np + 1; parts[np] = concat(EMIT_BUF, "", 1, ek) end
        if #tail > 0 then np = np + 1; parts[np] = tail end
        return concat(parts), out_sr, out_ch, out_frames, has_loop, loop_start
    end

    function GMOA.Decode(lzma_blob, extra_tail)
        local raw = util.Decompress(lzma_blob)
        if not raw then error("gmoa: util.Decompress failed") end
        return GMOA.DecodeRaw(raw, extra_tail)
    end
end
