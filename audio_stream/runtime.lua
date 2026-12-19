-- GMod Addon Optimizer audio stream runtime (GMOA core). Shared across all addons that ship it:
-- the newest CORE_VERSION wins and preserves manifests, originals, and mount state from older cores.
--
-- Architecture (Zero-Stub Direct-Path Mounting, empirically verified SP + srcds sv_allowcslua 0):
--   * Decoded PCM16 WAVs (with exact RIFF `cue ` loops) are written to persistent LRU GMAs in
--     `data/gmoa/` and mounted via `game.MountGMA` directly at their ORIGINAL `sound/<path>.wav`
--     paths (no dummy stubs in addon `sound/`).
--   * Session 2+ mounts cached GMAs synchronously at autorun (~6 ms) -> 100% native engine playback.
--   * Session 1 (cold cache):
--     - Class 0 (unprefixed non-looped stereo, sound.Add scripts, server/shared-referenced WAVs)
--       decodes and mounts synchronously at autorun BEFORE `svc_Sounds` can arrive.
--     - Class 1 (client-side vehicle/entity loops) is shielded by Gotcha-B guards on CreateSound,
--       EmitSound, sound.Play, and surface.PlaySound so neither Source's permanent negative cache
--       nor LVS's `!!!lvs_fps_rape_fixer` ever sees a missing path.
--       Small/medium cold loops (<= 40 KiB raw, 0.5-15 ms) decode synchronously on demand;
--       giant cold loops (> 40 KiB) return a genuine C++ CSoundPatch userdata (`istable == false`)
--       bound to `sound/gmoa/_silence.wav` and seamlessly upgrade via CSoundPatch metatable once mounted.

local GMOA = _G.GMOA
if not GMOA then
    GMOA = {}
    _G.GMOA = GMOA
end

do
    local lower, gsub, sub, match, find = string.lower, string.gsub, string.sub, string.match, string.find
    local char, floor, min, max = string.char, math.floor, math.min, math.max
    local concat, insert, remove, sort = table.concat, table.insert, table.remove, table.sort
    local SysTime = SysTime

    local DIR = "gmoa"
    local SILENCE_PATH = "gmoa/_silence.wav"
    local MERGE_TO = 64 * 1048576
    local SYNC_MAX_RAW = 40960          -- <= 40 KiB raw (~0.2-4 ms Turbo LuaJIT) decodes synchronously on cold hit
    local C0_FLUSH_BYTES = 2 * 1048576  -- flush warmup Class 0/2 WAVs every 2 MiB (fast mount without excess GMA I/O)
    local BG_FLUSH_BYTES = 2 * 1048576  -- batch background Class 1 WAVs up to 2 MiB per GMA mount (lower Lua RAM)

    local budget = CreateClientConVar("gmoa_budget", "3", true, false,
        "Audio stream: max milliseconds of background decoding per frame", 1, 30)
    local warmup_budget = CreateClientConVar("gmoa_warmup_budget", "10", true, false,
        "Audio stream: max milliseconds per frame for non-blocking post-connect Class 0/2 warmup", 1, 30)
    local prefetch = CreateClientConVar("gmoa_prefetch", "1", true, false,
        "Audio stream: decode uncached loops in the background", 0, 1)
    local cache_mb = CreateClientConVar("gmoa_cache_mb", "512", true, false,
        "Audio stream: MB of decoded WAVs kept in data/gmoa across sessions (0: disable)", 0, 16384)
    local preload_s = CreateClientConVar("gmoa_preload_s", "0.20", true, false,
        "Audio stream: max seconds for synchronous Class 0 autorun preload across all addons", 0, 30)

    local O = GMOA.Orig or {}
    GMOA.Orig = O
    GMOA.Manifests = GMOA.Manifests or {}
    local MOUNTED = GMOA.Mounted or {}
    GMOA.Mounted = MOUNTED
    local CACHE_MOUNTED = GMOA.CacheMounted or {}
    GMOA.CacheMounted = CACHE_MOUNTED

    local stats = GMOA.Stats or {}
    for k, v in pairs({
        decoded = 0, reused = 0, mounts = 0, decode_s = 0,
        worst = 0, failed = 0, sync_hits = 0, async_upgrades = 0, preload_n = 0, warmup_n = 0,
    }) do
        stats[k] = stats[k] or v
    end
    GMOA.Stats = stats

    local ENTRIES = {}
    local BYREF = {}
    local unmounted_n = 0
    local SOUNDSCRIPTS = GMOA.SoundScripts or {}
    GMOA.SoundScripts = SOUNDSCRIPTS
    local urgent, c0_queue, bg_queue = {}, {}, {}
    local PENDING = GMOA.Pending or setmetatable({}, { __mode = "k" })
    local SWAPPED = GMOA.Swapped or setmetatable({}, { __mode = "k" })
    GMOA.Pending, GMOA.Swapped = PENDING, SWAPPED
    local has_stubs = next(PENDING) ~= nil or next(SWAPPED) ~= nil

    local function mark_done(e)
        if not e._done then
            e._done = true
            unmounted_n = unmounted_n - 1
        end
    end

    local function strip_prefix(s)
        if type(s) ~= "string" then return "", "" end
        local pref, rest = match(s, "^([%*#@><^%)}%?!%$&~`+%%%( ]*)(.*)$")
        return pref or "", rest or s
    end

    local function norm(s)
        if type(s) ~= "string" then return "" end
        s = lower((gsub(s, "\\", "/")))
        s = gsub(s, "//+", "/")
        s = gsub(s, "^/+", "")
        if sub(s, 1, 6) == "sound/" then
            return sub(s, 7)
        end
        return s
    end

    local function u32(n)
        return char(n % 256, floor(n / 256) % 256, floor(n / 65536) % 256, floor(n / 16777216) % 256)
    end

    -- ------------------------------------------------------------------ GMA I/O & persistent LRU cache
    local function build_gma(files)
        local parts = { "GMAD", char(3), u32(0), u32(0), u32(os.time()), u32(0), "\0", "gmoa\0", "{}\0", "gmoa\0", u32(1) }
        for k, f in ipairs(files) do
            parts[#parts + 1] = u32(k) .. f.name .. "\0" .. u32(#f.data) .. u32(0) .. u32(0)
        end
        parts[#parts + 1] = u32(0)
        for _, f in ipairs(files) do parts[#parts + 1] = f.data end
        parts[#parts + 1] = u32(0)
        return concat(parts)
    end

    local function read_gma(data)
        if not data or sub(data, 1, 5) ~= "GMAD\3" then return nil end
        local pos = 6 + 16
        for _ = 1, 4 do pos = (find(data, "\0", pos, true) or #data) + 1 end
        pos = pos + 4
        local entries = {}
        while true do
            local a, b, c, d = string.byte(data, pos, pos + 3)
            if not d or a + b + c + d == 0 then pos = pos + 4; break end
            local z = find(data, "\0", pos + 4, true)
            if not z then return nil end
            local name = sub(data, pos + 4, z - 1)
            local s1, s2, s3, s4 = string.byte(data, z + 1, z + 4)
            entries[#entries + 1] = { name = name, size = s1 + s2 * 256 + s3 * 65536 + s4 * 16777216 }
            pos = z + 1 + 12
        end
        for _, e in ipairs(entries) do
            e.data = sub(data, pos, pos + e.size - 1)
            if #e.data ~= e.size then return nil end
            pos = pos + e.size
        end
        return entries
    end

    local batch = GMOA._batch or 0
    local function write_gma(files)
        batch = batch + 1
        GMOA._batch = batch
        local path = DIR .. "/a" .. os.time() .. "_" .. batch .. ".gma"
        local tmp = path .. ".tmp.dat"
        file.CreateDir(DIR)
        local h = file.Open(tmp, "wb", "DATA")
        if not h then
            print("[GMOA] cannot write data/" .. tmp)
            return nil
        end
        h:Write(build_gma(files))
        h:Close()
        file.Delete(path)
        file.Rename(tmp, path)
        return path
    end

    local cache = GMOA.Cache
    local cache_loaded = GMOA.CacheLoaded or false

    local function save_cache()
        if not cache then return end
        file.CreateDir(DIR)
        local ok, txt = pcall(util.TableToJSON, cache)
        if ok and txt then file.Write(DIR .. "/cache.txt", txt) end
    end

    local function load_cache()
        if cache_loaded and cache then return end
        cache_loaded = true
        GMOA.CacheLoaded = true
        local raw = file.Read(DIR .. "/cache.txt", "DATA")
        local parsed = raw and util.JSONToTable(raw)
        cache = type(parsed) == "table" and parsed or {}
        GMOA.Cache = cache
    end

    local function cache_add(path, bytes, slugs, sample_file)
        if cache_mb:GetInt() <= 0 then return end
        load_cache()
        local name = match(path, "[^/]+$") or path
        local sl = {}
        for s in pairs(slugs) do sl[#sl + 1] = s end
        cache[name] = { bytes, os.time(), sl, sample_file or "" }
        save_cache()
    end

    local function mount_gma(full_path)
        local ok, files = game.MountGMA(full_path)
        if ok then
            stats.mounts = stats.mounts + 1
            for _, name in ipairs(files or {}) do
                local ln = lower((gsub(name, "\\", "/")))
                if sub(ln, 1, 6) == "sound/" then
                    local ref = norm(ln)
                    MOUNTED[ref] = true
                    local e = BYREF[ref]
                    if e and not e.mounted then
                        local all_ok = true
                        local refs = e.refs
                        for r = 1, #refs do
                            if not MOUNTED[refs[r]] then all_ok = false; break end
                        end
                        if all_ok then
                            e.mounted = true
                            mark_done(e)
                        end
                    end
                end
            end
        end
        return ok
    end

    local function merge_gmas(names)
        local merged = {}
        local group, gbytes, gslugs = {}, 0, {}
        local function close_group()
            if #group >= 2 then
                local files, seen = {}, {}
                for _, name in ipairs(group) do
                    local entries = read_gma(file.Read(DIR .. "/" .. name, "DATA"))
                    if entries then
                        for _, f in ipairs(entries) do
                            local k = lower(f.name)
                            if not seen[k] then
                                seen[k] = true
                                files[#files + 1] = f
                            end
                        end
                    end
                end
                local path = #files > 0 and write_gma(files)
                if path then
                    local new = match(path, "[^/]+$")
                    cache_add(path, gbytes, gslugs, files[1].name)
                    for _, name in ipairs(group) do
                        cache[name] = nil
                        file.Delete(DIR .. "/" .. name)
                        merged[name] = new
                    end
                end
            end
            group, gbytes, gslugs = {}, 0, {}
        end
        for _, name in ipairs(names) do
            local c = cache[name]
            if type(c) == "table" then
                group[#group + 1] = name
                gbytes = gbytes + (c[1] or 0)
                for _, sl in ipairs(c[3] or {}) do gslugs[sl] = true end
                if gbytes >= MERGE_TO then close_group() end
            end
        end
        close_group()
        save_cache()
        return merged
    end

    local function consolidate()
        if cache_mb:GetInt() <= 0 then return end
        load_cache()
        local small = {}
        for name, c in pairs(cache) do
            if type(c) == "table" and (c[1] or 0) < MERGE_TO / 4 and file.Exists(DIR .. "/" .. name, "DATA") then
                small[#small + 1] = name
            end
        end
        if #small < 4 then return end
        sort(small, function(a, b) return (cache[a][2] or 0) > (cache[b][2] or 0) end)
        merge_gmas(small)
    end

    local cache_pruned = GMOA._cache_pruned or false
    local function cache_mount_slug(slug)
        if cache_mb:GetInt() <= 0 then return end
        load_cache()
        local limit = cache_mb:GetInt() * 1048576
        local names = {}
        for name, c in pairs(cache) do
            if type(c) == "table" and file.Exists(DIR .. "/" .. name, "DATA") then
                names[#names + 1] = name
            else
                cache[name] = nil
            end
        end
        sort(names, function(a, b) return (cache[a][2] or 0) > (cache[b][2] or 0) end)

        if not cache_pruned then
            cache_pruned = true
            GMOA._cache_pruned = true
            local newest = names[1] and cache[names[1]][4]
            local same_process = newest and newest ~= "" and file.Exists(newest, "GAME")
            local total, small = 0, {}
            for _, name in ipairs(names) do
                local c = cache[name]
                total = total + (c[1] or 0)
                if total > limit then
                    file.Delete(DIR .. "/" .. name)
                    if not file.Exists(DIR .. "/" .. name, "DATA") then cache[name] = nil end
                elseif not same_process and (c[1] or 0) < MERGE_TO / 4 then
                    small[#small + 1] = name
                end
            end
            if #small > 24 then merge_gmas(small) end
            for _, name in ipairs(file.Find(DIR .. "/*", "DATA") or {}) do
                if name ~= "cache.txt" and not cache[name] then file.Delete(DIR .. "/" .. name) end
            end
        end

        local changed = false
        for name, c in pairs(cache) do
            if type(c) == "table" and not CACHE_MOUNTED[name] then
                local hit = false
                for _, s in ipairs(c[3] or {}) do
                    if s == slug then hit = true; break end
                end
                if hit then
                    if mount_gma("data/" .. DIR .. "/" .. name) then
                        CACHE_MOUNTED[name] = true
                        c[2] = os.time()
                        changed = true
                    else
                        file.Delete(DIR .. "/" .. name)
                        cache[name] = nil
                        changed = true
                    end
                end
            end
        end
        if changed then save_cache() end
    end

    -- ------------------------------------------------------------------ Entry state & CSoundPatch upgrade
    -- Pure O(1) MOUNTED lookup (never calls slow GAME file.Exists across mounted GMAs!)
    local function is_mounted(e)
        if e.mounted then return true end
        local refs = e.refs
        for i = 1, #refs do
            if not MOUNTED[refs[i]] then
                return false
            end
        end
        e.mounted = true
        mark_done(e)
        stats.reused = stats.reused + 1
        return true
    end

    local function upgrade_waiters(e)
        local waiters = e.waiters
        if not waiters then return end
        e.waiters = nil
        for i = 1, #waiters do
            local stub = waiters[i]
            if stub then
                local p = PENDING[stub]
                PENDING[stub] = nil
                if p and not p.stopped and IsValid(p.ent) then
                    local real = O.CreateSound(p.ent, p.soundName, p.filter)
                    if real then
                        if p.lvl and O.CSP_SetSoundLevel then O.CSP_SetSoundLevel(real, p.lvl) end
                        if p.dsp and O.CSP_SetDSP then O.CSP_SetDSP(real, p.dsp) end
                        if p.playing and O.CSP_PlayEx then O.CSP_PlayEx(real, p.vol, p.pitch) end
                        if O.CSP_Stop then pcall(O.CSP_Stop, stub) end
                        SWAPPED[stub] = real
                        stats.async_upgrades = stats.async_upgrades + 1
                    end
                end
            end
        end
    end

    local function decode_entry_wav(e)
        local blob = file.Read(e.blob, "GAME")
        if not blob then return nil, "blob missing: " .. tostring(e.blob) end
        local t0 = SysTime()
        local ok, wav = pcall(GMOA.Decode, blob)
        stats.decode_s = stats.decode_s + (SysTime() - t0)
        if not ok or not wav then return nil, tostring(wav) end
        stats.decoded = stats.decoded + 1
        return wav, nil
    end

    local function mount_decoded_batch(items)
        if #items == 0 then return true end
        local files, slugs, bytes = {}, {}, 0
        for _, it in ipairs(items) do
            local e, wav = it.e, it.wav
            slugs[e.slug] = true
            for r = 1, #e.refs do
                files[#files + 1] = { name = "sound/" .. e.refs[r], data = wav }
                bytes = bytes + #wav
            end
        end
        local path = write_gma(files)
        if not path then
            for _, it in ipairs(items) do it.e.failed = true; mark_done(it.e) end
            stats.failed = stats.failed + #items
            return false
        end
        local ok = mount_gma("data/" .. path)
        if not ok then
            for _, it in ipairs(items) do it.e.failed = true; mark_done(it.e) end
            stats.failed = stats.failed + #items
            return false
        end
        pcall(cache_add, path, bytes, slugs, files[1].name)
        for _, it in ipairs(items) do
            it.e.mounted = true
            mark_done(it.e)
            for r = 1, #it.e.refs do MOUNTED[it.e.refs[r]] = true end
            upgrade_waiters(it.e)
        end
        if collectgarbage then collectgarbage("step", 32) end
        return true
    end

    local function is_vis_busy()
        local gmos = rawget(_G, "GMOS")
        if gmos and gmos.IsBootBusy and gmos.IsBootBusy() then return true end
        local gmot = rawget(_G, "GMOT")
        if gmot and gmot.IsUrgentBusy and gmot.IsUrgentBusy() then return true end
        return false
    end

    local function want_c0(e)
        if not e or e.failed or is_mounted(e) then return end
        if not e.in_c0 and not e.in_urgent then
            e.in_c0 = true
            c0_queue[#c0_queue + 1] = e
        end
    end

    local function want(e, is_urgent)
        if not e or e.failed or is_mounted(e) then return end
        if is_urgent then
            if not e.in_urgent then
                e.in_urgent = true
                insert(urgent, 1, e)
            end
        elseif not e.in_bg and not e.in_c0 and not e.in_urgent then
            e.in_bg = true
            bg_queue[#bg_queue + 1] = e
        end
    end

    -- Synchronous fast-path for small/medium cold sounds (<= 40 KiB raw -> 0.2-4 ms ONCE EVER)
    local function ensure_sync(e)
        if is_mounted(e) then return true end
        if e.failed then return false end
        if e.raw_bytes <= SYNC_MAX_RAW then
            local prev_y = GMOA.GetYield and GMOA.GetYield() or nil
            GMOA.SetYield(nil)
            local wav, err = decode_entry_wav(e)
            GMOA.SetYield(prev_y)
            if not wav then
                e.failed = true
                mark_done(e)
                stats.failed = stats.failed + 1
                print("[GMOA] sync decode failed " .. tostring(e.refs[1]) .. ": " .. tostring(err))
                return false
            end
            stats.sync_hits = stats.sync_hits + 1
            return mount_decoded_batch({ { e = e, wav = wav } })
        end
        want(e, true)
        return false
    end

    local function extract_soundscript_refs(snd)
        local refs = {}
        if type(snd) == "string" then
            local _, clean = strip_prefix(snd)
            refs[1] = norm(clean)
        elseif type(snd) == "table" then
            for _, s in pairs(snd) do
                if type(s) == "string" then
                    local _, clean = strip_prefix(s)
                    refs[#refs + 1] = norm(clean)
                end
            end
        end
        return refs
    end

    local function lookup_entries(soundName)
        if type(soundName) ~= "string" or soundName == "" then return nil end
        local _, clean = strip_prefix(soundName)
        local e = BYREF[norm(clean)]
        if e then return e, nil end
        local key = lower(soundName)
        local sc = SOUNDSCRIPTS[key]
        if sc ~= nil then
            return nil, (sc ~= false and sc or nil)
        end
        -- Fallback for soundscripts registered before !gmoa_ loaded
        if sound and sound.GetProperties and not find(key, "%.wav$", 1) and not find(key, "%.mp3$", 1) and not find(key, "%.ogg$", 1) then
            local ok, props = pcall(sound.GetProperties, soundName)
            if ok and type(props) == "table" and props.sound then
                local refs = extract_soundscript_refs(props.sound)
                if #refs > 0 then
                    SOUNDSCRIPTS[key] = refs
                    return nil, refs
                end
            end
            SOUNDSCRIPTS[key] = false
        end
        return nil, nil
    end

    -- Checks if all GMOA sounds named by soundName are mounted (sync-decoding tiny ones when idle);
    -- when defer_burst=true (CreateSound during an active GMOS/GMOT visual spawn burst), avoids 40+
    -- single-WAV sync MountGMA stalls by returning the genuine C++ CSoundPatch stub and batching into c0_queue.
    local function ready_or_shield(soundName, defer_burst)
        if unmounted_n <= 0 then return true, nil end
        local e, sc = lookup_entries(soundName)
        if e then
            if is_mounted(e) then return true, nil end
            if defer_burst then
                want_c0(e)
                return false, e
            end
            if ensure_sync(e) then return true, nil end
            return false, e
        end
        if sc then
            local blocker = nil
            for i = 1, #sc do
                local se = BYREF[sc[i]]
                if se and not is_mounted(se) then
                    if defer_burst then
                        want_c0(se)
                        blocker = blocker or se
                    elseif not ensure_sync(se) then
                        blocker = blocker or se
                    end
                end
            end
            if blocker then return false, blocker end
        end
        return true, nil
    end

    -- ------------------------------------------------------------------ Engine API wrappers (Gotcha-B Shield)
    O.SoundAdd = O.SoundAdd or (sound and sound.Add)
    if O.SoundAdd then
        local orig = O.SoundAdd
        sound.Add = function(tbl, ...)
            if type(tbl) == "table" and type(tbl.name) == "string" and tbl.sound then
                local refs = {}
                if type(tbl.sound) == "string" then
                    local _, clean = strip_prefix(tbl.sound)
                    refs[1] = norm(clean)
                elseif type(tbl.sound) == "table" then
                    for _, s in pairs(tbl.sound) do
                        if type(s) == "string" then
                            local _, clean = strip_prefix(s)
                            refs[#refs + 1] = norm(clean)
                        end
                    end
                end
                if #refs > 0 then SOUNDSCRIPTS[lower(tbl.name)] = refs end
            end
            return orig(tbl, ...)
        end
    end

    local CSP = FindMetaTable("CSoundPatch")
    if CSP then
        O.CSP_Play = O.CSP_Play or CSP.Play
        O.CSP_PlayEx = O.CSP_PlayEx or CSP.PlayEx
        O.CSP_ChangeVolume = O.CSP_ChangeVolume or CSP.ChangeVolume
        O.CSP_ChangePitch = O.CSP_ChangePitch or CSP.ChangePitch
        O.CSP_SetSoundLevel = O.CSP_SetSoundLevel or CSP.SetSoundLevel
        O.CSP_SetDSP = O.CSP_SetDSP or CSP.SetDSP
        O.CSP_Stop = O.CSP_Stop or CSP.Stop
        O.CSP_FadeOut = O.CSP_FadeOut or CSP.FadeOut
        O.CSP_IsPlaying = O.CSP_IsPlaying or CSP.IsPlaying
        O.CSP_GetVolume = O.CSP_GetVolume or CSP.GetVolume
        O.CSP_GetPitch = O.CSP_GetPitch or CSP.GetPitch
        O.CSP_GetSoundLevel = O.CSP_GetSoundLevel or CSP.GetSoundLevel

        if O.CSP_Play then
            CSP.Play = function(self)
                if has_stubs then
                    local r = SWAPPED[self]; if r then return O.CSP_Play(r) end
                    local p = PENDING[self]
                    if p then
                        p.playing = true; p.stopped = false
                        if (p.vol == nil or p.vol > 0.001) and p.entry and not p.entry.mounted then
                            want(p.entry, true)
                        end
                        return
                    end
                end
                return O.CSP_Play(self)
            end
        end
        if O.CSP_PlayEx then
            CSP.PlayEx = function(self, vol, pitch)
                if has_stubs then
                    local r = SWAPPED[self]; if r then return O.CSP_PlayEx(r, vol, pitch) end
                    local p = PENDING[self]
                    if p then
                        p.playing = true; p.stopped = false
                        if vol ~= nil then p.vol = vol end
                        if pitch ~= nil then p.pitch = pitch end
                        if (p.vol == nil or p.vol > 0.001) and p.entry and not p.entry.mounted then
                            want(p.entry, true)
                        end
                        return
                    end
                end
                return O.CSP_PlayEx(self, vol, pitch)
            end
        end
        if O.CSP_ChangeVolume then
            CSP.ChangeVolume = function(self, vol, delta)
                if has_stubs then
                    local r = SWAPPED[self]; if r then return O.CSP_ChangeVolume(r, vol, delta) end
                    local p = PENDING[self]
                    if p then
                        if vol ~= nil then p.vol = vol end
                        if p.playing and vol and vol > 0.001 and p.entry and not p.entry.mounted then
                            want(p.entry, true)
                        end
                        return
                    end
                end
                return O.CSP_ChangeVolume(self, vol, delta)
            end
        end
        if O.CSP_ChangePitch then
            CSP.ChangePitch = function(self, pitch, delta)
                if has_stubs then
                    local r = SWAPPED[self]; if r then return O.CSP_ChangePitch(r, pitch, delta) end
                    local p = PENDING[self]
                    if p then if pitch ~= nil then p.pitch = pitch end; return end
                end
                return O.CSP_ChangePitch(self, pitch, delta)
            end
        end
        if O.CSP_SetSoundLevel then
            CSP.SetSoundLevel = function(self, lvl)
                if has_stubs then
                    local r = SWAPPED[self]; if r then return O.CSP_SetSoundLevel(r, lvl) end
                    local p = PENDING[self]
                    if p then p.lvl = lvl; return end
                end
                return O.CSP_SetSoundLevel(self, lvl)
            end
        end
        if O.CSP_SetDSP then
            CSP.SetDSP = function(self, dsp)
                if has_stubs then
                    local r = SWAPPED[self]; if r then return O.CSP_SetDSP(r, dsp) end
                    local p = PENDING[self]
                    if p then p.dsp = dsp; return end
                end
                return O.CSP_SetDSP(self, dsp)
            end
        end
        if O.CSP_Stop then
            CSP.Stop = function(self)
                if has_stubs then
                    local r = SWAPPED[self]
                    if r then SWAPPED[self] = nil; return O.CSP_Stop(r) end
                    local p = PENDING[self]
                    if p then p.stopped = true; p.playing = false; PENDING[self] = nil end
                end
                return O.CSP_Stop(self)
            end
        end
        if O.CSP_FadeOut then
            CSP.FadeOut = function(self, sec)
                if has_stubs then
                    local r = SWAPPED[self]
                    if r then return O.CSP_FadeOut(r, sec) end
                    local p = PENDING[self]
                    if p then
                        p.stopped = true; p.playing = false; PENDING[self] = nil
                        return O.CSP_Stop(self)
                    end
                end
                return O.CSP_FadeOut(self, sec)
            end
        end
        if O.CSP_IsPlaying then
            CSP.IsPlaying = function(self)
                if has_stubs then
                    local r = SWAPPED[self]; if r then return O.CSP_IsPlaying(r) end
                    local p = PENDING[self]
                    if p then return p.playing and not p.stopped end
                end
                return O.CSP_IsPlaying(self)
            end
        end
        if O.CSP_GetVolume then
            CSP.GetVolume = function(self)
                if has_stubs then
                    local r = SWAPPED[self]; if r then return O.CSP_GetVolume(r) end
                    local p = PENDING[self]
                    if p then return p.vol end
                end
                return O.CSP_GetVolume(self)
            end
        end
        if O.CSP_GetPitch then
            CSP.GetPitch = function(self)
                if has_stubs then
                    local r = SWAPPED[self]; if r then return O.CSP_GetPitch(r) end
                    local p = PENDING[self]
                    if p then return p.pitch end
                end
                return O.CSP_GetPitch(self)
            end
        end
        if O.CSP_GetSoundLevel then
            CSP.GetSoundLevel = function(self)
                if has_stubs then
                    local r = SWAPPED[self]; if r then return O.CSP_GetSoundLevel(r) end
                    local p = PENDING[self]
                    if p then return p.lvl or 75 end
                end
                return O.CSP_GetSoundLevel(self)
            end
        end
    end

    O.CreateSound = O.CreateSound or _G.CreateSound
    if O.CreateSound then
        _G.CreateSound = function(ent, soundName, filter, ...)
            local ok, blocker = ready_or_shield(soundName, is_vis_busy())
            if ok then
                return O.CreateSound(ent, soundName, filter, ...)
            end
            -- Giant cold loop still decoding: return genuine C++ CSoundPatch bound to _silence.wav
            -- (`istable(stub) == false`, never touches unmounted soundName -> zero Gotcha-B!)
            local stub = O.CreateSound(ent, SILENCE_PATH, filter, ...)
            if stub and blocker then
                has_stubs = true
                PENDING[stub] = {
                    ent = ent, soundName = soundName, filter = filter,
                    entry = blocker, playing = false, vol = 1, pitch = 100,
                    lvl = nil, dsp = nil, stopped = false,
                }
                local w = blocker.waiters
                if not w then
                    w = setmetatable({}, { __mode = "v" })
                    blocker.waiters = w
                end
                w[#w + 1] = stub
            end
            return stub
        end
    end

    local ENT = FindMetaTable("Entity")
    if ENT and ENT.EmitSound then
        O.EmitSound = O.EmitSound or ENT.EmitSound
        ENT.EmitSound = function(self, soundName, ...)
            local ok = ready_or_shield(soundName)
            if not ok then return end
            return O.EmitSound(self, soundName, ...)
        end
    end

    if _G.EmitSound then
        O.GlobalEmitSound = O.GlobalEmitSound or _G.EmitSound
        _G.EmitSound = function(soundName, ...)
            local ok = ready_or_shield(soundName)
            if not ok then return end
            return O.GlobalEmitSound(soundName, ...)
        end
    end

    if sound and sound.Play then
        O.SoundPlay = O.SoundPlay or sound.Play
        sound.Play = function(soundName, ...)
            local ok = ready_or_shield(soundName)
            if not ok then return end
            return O.SoundPlay(soundName, ...)
        end
    end

    if sound and sound.PlayFile then
        O.SoundPlayFile = O.SoundPlayFile or sound.PlayFile
        sound.PlayFile = function(path, ...)
            if unmounted_n > 0 and type(path) == "string" then
                local lp = norm(path)
                if BYREF[lp] then ready_or_shield(lp) end
            end
            return O.SoundPlayFile(path, ...)
        end
    end

    if surface and surface.PlaySound then
        O.SurfacePlaySound = O.SurfacePlaySound or surface.PlaySound
        surface.PlaySound = function(soundName, ...)
            local ok = ready_or_shield(soundName)
            if not ok then return end
            return O.SurfacePlaySound(soundName, ...)
        end
    end

    -- ------------------------------------------------------------------ Universal entity & weapon pre-decode
    -- Equipped weapons (as_urgent=true) go to urgent lane; newly spawned world entities/parked vehicles
    -- (as_urgent=false) go to batched c0_queue (2 MiB/GMA) so spawning 15 cars triggers ~3 mounts, not 47!
    local function want_path(s, as_urgent)
        if type(s) ~= "string" or s == "" then return end
        local e, sc = lookup_entries(s)
        if e then
            if as_urgent then want(e, true) else want_c0(e) end
        elseif sc then
            for i = 1, #sc do
                if as_urgent then want(BYREF[sc[i]], true) else want_c0(BYREF[sc[i]]) end
            end
        end
    end

    local function scan_table_bounded(tbl, depth, seen, state, as_urgent)
        if depth <= 0 or state.n >= 128 or seen[tbl] then return end
        seen[tbl] = true
        for _, v in pairs(tbl) do
            state.n = state.n + 1
            if state.n > 128 then return end
            local tv = type(v)
            if tv == "string" then
                if #v >= 5 and #v <= 260 then want_path(v, as_urgent) end
            elseif tv == "table" and depth > 1 then
                scan_table_bounded(v, depth - 1, seen, state, as_urgent)
            end
        end
    end

    local function scan_entity(ent, as_urgent)
        if not IsValid(ent) then return end
        local tbl = ent.GetTable and ent:GetTable() or ent
        if type(tbl) ~= "table" then return end
        if type(tbl.EngineSounds) == "table" then
            for _, d in pairs(tbl.EngineSounds) do
                if type(d) == "table" then
                    want_path(d.sound, as_urgent)
                    want_path(d.sound_int, as_urgent)
                end
            end
        end
        want_path(tbl.HornSound, as_urgent)
        if type(tbl.SirenSound) == "string" then
            want_path(tbl.SirenSound, as_urgent)
        elseif type(tbl.SirenSound) == "table" then
            for _, s in pairs(tbl.SirenSound) do
                if type(s) == "string" then want_path(s, as_urgent)
                elseif type(s) == "table" then want_path(s.sound, as_urgent); want_path(s.sound_int, as_urgent) end
            end
        end
        if type(tbl.TireSoundTypes) == "table" then
            for _, s in pairs(tbl.TireSoundTypes) do want_path(s, as_urgent) end
        end
        if ent.GetSound then
            local ok, s = pcall(ent.GetSound, ent)
            if ok then want_path(s, as_urgent) end
        end
        if ent.GetSoundInterior then
            local ok, s = pcall(ent.GetSoundInterior, ent)
            if ok then want_path(s, as_urgent) end
        end
        -- Generic bounded walk covers Glide, simfphys, ARC9, M9K & third-party entities/weapons
        scan_table_bounded(tbl, 2, {}, { n = 0 }, as_urgent)
    end

    hook.Add("OnEntityCreated", "gmoa_ent_scan", function(ent)
        if unmounted_n <= 0 or not IsValid(ent) then return end
        if timer and timer.Simple then
            timer.Simple(0, function() scan_entity(ent, false) end)
        else
            scan_entity(ent, false)
        end
    end)

    hook.Add("PlayerSwitchWeapon", "gmoa_wep_scan", function(_ply, _oldWep, newWep)
        if unmounted_n <= 0 then return end
        if IsValid(newWep) then scan_entity(newWep, true) end
    end)

    -- ------------------------------------------------------------------ Manifest registration & Tiered Class 0/2 preload
    local function preload_tiered(man_entries)
        local c0_todo, c2_todo = {}, {}
        for i = 1, #man_entries do
            local e = man_entries[i]
            if not is_mounted(e) then
                if e.cls == 0 then c0_todo[#c0_todo + 1] = e
                elseif e.cls == 2 then c2_todo[#c2_todo + 1] = e end
            end
        end
        if #c0_todo == 0 and #c2_todo == 0 then return end
        sort(c0_todo, function(a, b) return a.raw_bytes < b.raw_bytes end)
        sort(c2_todo, function(a, b) return a.raw_bytes < b.raw_bytes end)

        -- Shared synchronous autorun budget across ALL registered addons (default 250 ms)
        local max_s = preload_s:GetFloat()
        local spent = GMOA._preload_spent or 0
        local wall_start = SysTime()
        local prev_y = GMOA.GetYield and GMOA.GetYield() or nil
        GMOA.SetYield(nil)
        local batch_items = {}
        for i = 1, #c0_todo do
            local e = c0_todo[i]
            if spent + (SysTime() - wall_start) >= max_s then
                want_c0(e)
            else
                local wav, err = decode_entry_wav(e)
                if wav then
                    batch_items[#batch_items + 1] = { e = e, wav = wav }
                    stats.preload_n = stats.preload_n + 1
                else
                    e.failed = true
                    mark_done(e)
                    stats.failed = stats.failed + 1
                    print("[GMOA] preload failed " .. tostring(e.refs[1]) .. ": " .. tostring(err))
                end
            end
        end
        GMOA.SetYield(prev_y)
        if #batch_items > 0 then mount_decoded_batch(batch_items) end
        GMOA._preload_spent = spent + (SysTime() - wall_start)

        -- Queue Class 2 (weapon/vehicle non-looped stereo) for immediate non-blocking warmup (0 ms connect block!)
        for i = 1, #c2_todo do want_c0(c2_todo[i]) end
    end

    local function index_manifest(man)
        local added = {}
        local dir, ext = man.dir or ("data_static/gmoa/" .. man.slug), man.ext or ".dat"
        for _, row in ipairs(man.sounds or {}) do
            local refs = {}
            for k = 4, #row do refs[#refs + 1] = norm(row[k]) end
            if #refs > 0 then
                local e = {
                    slug = man.slug,
                    id = row[1],
                    blob = dir .. "/" .. tostring(row[1]) .. ext,
                    raw_bytes = row[2] or 0,
                    cls = row[3] or 1,
                    refs = refs,
                    mounted = false,
                }
                ENTRIES[#ENTRIES + 1] = e
                added[#added + 1] = e
                unmounted_n = unmounted_n + 1
                for r = 1, #refs do
                    BYREF[refs[r]] = BYREF[refs[r]] or e
                end
                is_mounted(e)
            end
        end
        return added
    end

    function GMOA.Register(man)
        if type(man) ~= "table" or not man.slug then return end
        for _, old in ipairs(GMOA.Manifests) do
            if old.slug == man.slug then return end
        end
        GMOA.Manifests[#GMOA.Manifests + 1] = man
        local added = index_manifest(man)
        pcall(cache_mount_slug, man.slug)
        pcall(preload_tiered, added)
    end

    -- Re-index any manifests registered by an older core
    for _, man in ipairs(GMOA.Manifests) do
        local added = index_manifest(man)
        pcall(cache_mount_slug, man.slug)
        pcall(preload_tiered, added)
    end

    -- ------------------------------------------------------------------ Budgeted non-blocking worker coroutine
    local urg_pending, urg_pending_bytes = {}, 0
    local c0_pending, c0_pending_bytes = {}, 0
    local bg_pending, bg_pending_bytes = {}, 0
    local co = nil
    local deadline = 0

    local function yield_check()
        if SysTime() > deadline then coroutine.yield() end
    end

    local function flush_urg()
        if #urg_pending == 0 then return end
        local items = urg_pending
        urg_pending, urg_pending_bytes = {}, 0
        mount_decoded_batch(items)
    end

    local function flush_c0()
        if #c0_pending == 0 then return end
        local items = c0_pending
        c0_pending, c0_pending_bytes = {}, 0
        mount_decoded_batch(items)
    end

    local function flush_bg()
        if #bg_pending == 0 then return end
        local items = bg_pending
        bg_pending, bg_pending_bytes = {}, 0
        mount_decoded_batch(items)
    end

    local function worker()
        while true do
            local e, lane = nil, 0 -- 1=urgent, 2=c0/c2 warmup, 3=bg
            while #urgent > 0 do
                local cand = remove(urgent, 1)
                cand.in_urgent = false
                if not cand.failed and not is_mounted(cand) then
                    e, lane = cand, 1
                    break
                end
            end
            if not e and #urg_pending > 0 then flush_urg() end
            if not e and #c0_queue > 0 then
                while #c0_queue > 0 do
                    local cand = remove(c0_queue, 1)
                    cand.in_c0 = false
                    if not cand.failed and not is_mounted(cand) then
                        e, lane = cand, 2
                        break
                    end
                end
            end
            if not e and #bg_queue > 0 then
                if #c0_pending > 0 then flush_c0() end
                while #bg_queue > 0 do
                    local cand = remove(bg_queue, 1)
                    cand.in_bg = false
                    if not cand.failed and not is_mounted(cand) then
                        e, lane = cand, 3
                        break
                    end
                end
            end
            if not e then
                if #urg_pending > 0 then flush_urg() end
                if #c0_pending > 0 then flush_c0() end
                if #bg_pending > 0 then flush_bg() end
                coroutine.yield()
            else
                local wav, err = decode_entry_wav(e)
                if wav then
                    if lane == 1 then
                        urg_pending[#urg_pending + 1] = { e = e, wav = wav }
                        urg_pending_bytes = urg_pending_bytes + #wav
                        if #urgent == 0 or #urg_pending >= 4 or urg_pending_bytes >= 262144 or SysTime() > deadline then
                            flush_urg()
                        end
                    elseif lane == 2 then
                        stats.warmup_n = stats.warmup_n + 1
                        c0_pending[#c0_pending + 1] = { e = e, wav = wav }
                        c0_pending_bytes = c0_pending_bytes + #wav
                        if c0_pending_bytes >= C0_FLUSH_BYTES or #c0_queue == 0 or #urgent > 0 then
                            if SysTime() > deadline then coroutine.yield() end
                            flush_c0()
                        end
                    else
                        bg_pending[#bg_pending + 1] = { e = e, wav = wav }
                        bg_pending_bytes = bg_pending_bytes + #wav
                        if bg_pending_bytes >= BG_FLUSH_BYTES or #bg_queue == 0 then
                            if SysTime() > deadline then coroutine.yield() end
                            flush_bg()
                        end
                    end
                else
                    e.failed = true
                    mark_done(e)
                    stats.failed = stats.failed + 1
                    print("[GMOA] decode failed " .. tostring(e.refs[1]) .. ": " .. tostring(err))
                end
                if SysTime() > deadline then
                    if #urg_pending > 0 then flush_urg() end
                    coroutine.yield()
                end
            end
        end
    end

    local bg_skip = 0
    hook.Add("Think", "gmoa_stream", function()
        if #urgent == 0 and #urg_pending == 0 and #c0_queue == 0 and #bg_queue == 0 and #c0_pending == 0 and #bg_pending == 0 then return end
        local has_urg = #urgent > 0 or #urg_pending > 0
        -- Yield non-urgent audio warmup/prefetch while GMOS/GMOT are visibly booting spawned models/textures!
        -- Active sounds (urgent lane + sync fast-path) always play immediately with zero delay.
        if not has_urg and is_vis_busy() then return end
        local has_c0 = #c0_queue > 0 or #c0_pending > 0
        if not has_urg and not has_c0 then
            if bg_skip > 0 then
                bg_skip = bg_skip - 1
                return
            end
        else
            bg_skip = 0
        end
        local now = SysTime()
        if not co or coroutine.status(co) == "dead" then co = coroutine.create(worker) end
        local ft = RealFrameTime and math.Clamp(RealFrameTime(), 1 / 300, 1 / 15) or (1 / 60)
        local slice
        if has_urg then
            local cap = max(budget:GetFloat(), warmup_budget:GetFloat()) / 1000
            slice = min(cap, max(0.45 * ft, 0.005))
        elseif has_c0 then
            local cap = warmup_budget:GetFloat() / 1000
            slice = min(cap, max(0.45 * ft, 0.005))
        else
            local cap = min(budget:GetFloat(), 1.5) / 1000
            slice = min(cap, max(0.06 * ft, 0.0010))
        end
        deadline = now + slice
        GMOA.SetYield(yield_check)
        local ok, err = coroutine.resume(co)
        GMOA.SetYield(nil)
        local spent = SysTime() - now
        if not has_urg and not has_c0 and spent >= 0.0012 then
            bg_skip = min(floor(spent * 1500), 12)
        end
        if spent > stats.worst then stats.worst = spent end
        if not ok then
            print("[GMOA] worker error: " .. tostring(err))
            co = nil
        end
    end)

    local function queue_background()
        if unmounted_n <= 0 or not prefetch:GetBool() then return end
        local list = {}
        for i = 1, #ENTRIES do
            local e = ENTRIES[i]
            if not e.failed and not is_mounted(e) and not e.in_bg and not e.in_c0 and not e.in_urgent then
                list[#list + 1] = e
            end
        end
        sort(list, function(a, b) return a.raw_bytes < b.raw_bytes end)
        for i = 1, #list do want(list[i], false) end
    end

    local function on_map()
        if unmounted_n > 0 then
            if ents and ents.GetAll then
                for _, ent in ipairs(ents.GetAll()) do scan_entity(ent, false) end
            end
            if LocalPlayer then
                local ok, lp = pcall(LocalPlayer)
                if ok and IsValid(lp) and lp.GetWeapons then
                    local wok, weps = pcall(lp.GetWeapons, lp)
                    if wok and type(weps) == "table" then
                        for _, w in ipairs(weps) do scan_entity(w, true) end
                    end
                end
            end
        end
        if timer and timer.Simple then
            timer.Simple(2, queue_background)
        else
            queue_background()
        end
    end

    hook.Add("InitPostEntity", "gmoa_stream", on_map)
    hook.Add("ShutDown", "gmoa_stream", function()
        pcall(flush_urg)
        pcall(flush_c0)
        pcall(flush_bg)
        pcall(consolidate)
    end)

    if concommand and concommand.Add then
        concommand.Add("gmoa_status", function()
            local mounted_n, pending_n, failed_n = 0, 0, 0
            for i = 1, #ENTRIES do
                local e = ENTRIES[i]
                if e.mounted then mounted_n = mounted_n + 1
                elseif e.failed then failed_n = failed_n + 1
                else pending_n = pending_n + 1 end
            end
            print(string.format(
                "[GMOA] total %d (mounted %d, pending %d, failed %d) | decoded %d (%.2fs) reused %d preload %d warmup %d sync %d upgrades %d mounts %d worst %.1fms",
                #ENTRIES, mounted_n, pending_n, failed_n,
                stats.decoded, stats.decode_s, stats.reused, stats.preload_n, stats.warmup_n,
                stats.sync_hits, stats.async_upgrades, stats.mounts, stats.worst * 1000))
        end)
    end

    -- Test / inspection helpers
    GMOA.Entries = ENTRIES
    GMOA.ByRef = BYREF
    GMOA.IsMounted = function(path)
        local _, clean = strip_prefix(path)
        local e = BYREF[norm(clean)]
        return e and is_mounted(e) or (MOUNTED[norm(clean)] == true)
    end
    GMOA.FlushAllForTest = function()
        pcall(flush_c0)
        pcall(flush_bg)
    end
    GMOA.Consolidate = consolidate
    GMOA.ScanEntity = scan_entity
    GMOA.QueueDepths = function()
        return #urgent, #c0_queue + #c0_pending, #bg_queue + #bg_pending
    end
end
