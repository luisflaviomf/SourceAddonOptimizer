-- GMOA Server Shim (runs ONLY on SERVER; strictly lightweight, zero decoded WAVs on server).
-- Ensures third-party server scripts calling file.Exists("sound/...", "GAME") or SoundDuration(...)
-- receive accurate truth & duration for GMOA-streamed audio while clients mount native WAVs via GMA.

local SV = _G.GMOA_SV
if not SV then
    SV = {}
    _G.GMOA_SV = SV
end

do
    local lower, gsub, sub = string.lower, string.gsub, string.sub
    local O = SV.Orig or {}
    SV.Orig = O
    SV.ByRef = SV.ByRef or {}
    SV.Slugs = SV.Slugs or {}

    local function strip_prefix(s)
        if type(s) ~= "string" then return "" end
        return (gsub(s, "^[%*#@><^%)}%?!%$&~`+%%%( ]+", ""))
    end

    local function norm_sound(s)
        if type(s) ~= "string" then return "" end
        s = lower((gsub(s, "\\", "/")))
        s = gsub(s, "//+", "/")
        s = gsub(s, "^/+", "")
        if sub(s, 1, 6) == "sound/" then
            return sub(s, 7)
        end
        return s
    end

    if not O.FileExists and file and file.Exists then
        O.FileExists = file.Exists
        local orig_exists = O.FileExists
        file.Exists = function(path, gamePath, ...)
            if orig_exists(path, gamePath, ...) then return true end
            if type(path) == "string" and (gamePath == "GAME" or gamePath == "MOD" or gamePath == "THIRDPARTY" or gamePath == nil) then
                local lp = lower((gsub(path, "\\", "/")))
                lp = gsub(lp, "^/+", "")
                if sub(lp, 1, 6) == "sound/" then
                    local ref = gsub(sub(lp, 7), "//+", "/")
                    if SV.ByRef[ref] ~= nil then return true end
                end
            end
            return false
        end
    end

    if not O.SoundDuration and _G.SoundDuration then
        O.SoundDuration = _G.SoundDuration
        local orig_dur = O.SoundDuration
        _G.SoundDuration = function(name, ...)
            if type(name) == "string" then
                local ref = norm_sound(strip_prefix(name))
                local d = SV.ByRef[ref]
                if d ~= nil then return d end
            end
            return orig_dur(name, ...)
        end
    end

    function SV.Register(man)
        if type(man) ~= "table" or not man.slug then return end
        if SV.Slugs[man.slug] then return end
        SV.Slugs[man.slug] = true
        for ref, dur in pairs(man.refs or {}) do
            SV.ByRef[norm_sound(ref)] = dur
        end
    end
end
