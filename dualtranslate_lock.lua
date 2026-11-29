-- Book-level mutual exclusion for manifest/entries writers (design 14.1).
-- Lives outside Store so Epub.save_checkpoint can hold the same lock without
-- an Epub -> Store -> Cache/Overlay dependency cycle (D12).  Depends only on
-- lfs and the low-level ffi/util sleep/clock helpers (no D12 cycle).

local lfs = require("libs/libkoreader-lfs")
local util = require("ffi/util")

local Lock = {}

local DEFAULT_TIMEOUT = 10
local DEFAULT_INTERVAL = 0.05
local STALE_SECONDS = 300

local function ensure_dir(dir)
    if lfs.attributes(dir, "mode") == "directory" then return true end
    local prefix = dir:sub(1, 1) == "/" and "" or "."
    for component in dir:gmatch("[^/]+") do
        prefix = prefix .. "/" .. component
        if lfs.attributes(prefix, "mode") ~= "directory" then
            local ok, err = lfs.mkdir(prefix)
            if not ok and lfs.attributes(prefix, "mode") ~= "directory" then
                return nil, tostring(err)
            end
        end
    end
    return lfs.attributes(dir, "mode") == "directory"
end

-- Yield the CPU instead of busy-waiting.  ffi/util.sleep maps to C.sleep on
-- POSIX, which truncates to whole seconds, so the sub-second polling
-- interval goes through usleep (same low-level module).
local function wait(seconds)
    local whole = math.floor(seconds)
    if whole > 0 then util.sleep(whole) end
    local fraction = seconds - whole
    if fraction > 0 then
        if util.usleep then
            util.usleep(math.floor(fraction * 1e6))
        else
            util.sleep(fraction)
        end
    end
end

local function pack(...)
    return { n = select("#", ...), ... }
end

-- Runs fn while holding <dir>/.lock.  Returns fn's results; on lock timeout
-- returns nil, err; an error inside fn unlocks and is rethrown unchanged.
-- The timeout accumulates on the wall clock (ffi/util.getTimestamp), not on
-- CPU time, so sleeping between polls does not stretch it.
function Lock.withBookLock(dir, fn, opts)
    if not dir or dir == "" then return nil, "book lock: missing directory" end
    opts = opts or {}
    local timeout = tonumber(opts.timeout) or DEFAULT_TIMEOUT
    local interval = tonumber(opts.interval) or DEFAULT_INTERVAL
    local stale_seconds = tonumber(opts.stale_seconds) or STALE_SECONDS
    local ok, err = ensure_dir(dir)
    if not ok then return nil, "book lock: cannot create directory: " .. tostring(err) end
    local lockdir = dir .. "/.lock"
    local deadline = util.getTimestamp() + timeout
    while true do
        if lfs.mkdir(lockdir) then break end
        local mtime = lfs.attributes(lockdir, "modification")
        local stale = mtime and os.time() - mtime > stale_seconds
        if stale then
            -- TOCTOU guard: another process may have reclaimed the stale
            -- lock and created a fresh one since the stat above.  Re-check
            -- immediately before the destructive removal so a fresh lock is
            -- never deleted.
            local current = lfs.attributes(lockdir, "modification")
            stale = current and os.time() - current > stale_seconds
        end
        if stale then
            -- A stale lock is normally a directory, but /mnt/us is
            -- world-writable: a regular file or link planted at .lock must
            -- not turn this loop into a spin forever.  Remove whatever is
            -- there; if removal fails, fall through to the deadline/sleep
            -- path instead of retrying without sleeping.
            local mode
            if lfs.symlinkattributes then
                mode = lfs.symlinkattributes(lockdir, "mode")
            else
                mode = lfs.attributes(lockdir, "mode")
            end
            if mode == "directory" then
                lfs.rmdir(lockdir)
            elseif mode then
                pcall(os.remove, lockdir)
            end
            -- Re-check after removal: if the path exists again, a competitor
            -- won the reclaim race (or removal failed).  Either way, wait
            -- rather than deleting its fresh lock or spinning.
            if lfs.attributes(lockdir, "mode") then
                stale = false
            end
        end
        if not stale then
            if util.getTimestamp() >= deadline then
                return nil, "book lock timeout: " .. dir
            end
            wait(interval)
        end
    end
    -- A whole-book import can hold the lock for minutes; without a heartbeat
    -- another writer would reclaim it as stale mid-import.  Callers that take
    -- no argument simply ignore it.
    local function touch()
        if lfs.attributes(lockdir, "mode") == "directory" then
            pcall(lfs.touch, lockdir, os.time(), os.time())
        end
    end
    local result = pack(pcall(fn, touch))
    lfs.rmdir(lockdir)
    if not result[1] then error(result[2], 0) end
    return unpack(result, 2, result.n)
end

return Lock