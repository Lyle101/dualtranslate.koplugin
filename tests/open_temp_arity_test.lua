-- Atomic scratch writes when someone else already declared open().
--
-- Tools.open_temp opens "<path>.tmp" with open(O_CREAT|O_TRUNC|O_NOFOLLOW).
-- ffi.cdef() accepts that prototype even when an earlier module declared
-- open(const char *, int), but LuaJIT keeps the *first* declaration and the
-- three-argument call then raises "wrong number of arguments".  Some KOReader
-- builds do declare the two-argument form (common/turbo/cdef.lua, when
-- ffi/posix_h is unavailable), and every atomic write in the plugin -- settings,
-- glossary, jobs, checkpoints -- goes through this helper.
--
-- Run: luajit tests/open_temp_arity_test.lua
-- Uses the real lfs; skips when KOReader's libraries are unavailable.
-- ============================================================
local KO = os.getenv("KO_ROOT") or "/Applications/KOReader.app/Contents/koreader"
package.path = KO .. "/?.lua;" .. KO .. "/common/?.lua;"
    .. KO .. "/common/?/init.lua;" .. package.path
package.cpath = KO .. "/?.so;" .. KO .. "/?.dylib;"
    .. KO .. "/common/?.so;" .. KO .. "/libs/?.so;" .. package.cpath

local ok_lfs, lfs = pcall(require, "libs/libkoreader-lfs")
local ok_ffi, ffi = pcall(require, "ffi")
if not ok_lfs or not ok_ffi then
    print("SKIP: libkoreader-lfs / ffi unavailable"); os.exit(0)
end

local passed, failed = 0, 0
local function check(name, cond, detail)
    if cond then passed = passed + 1; print("  PASS:", name)
    else failed = failed + 1; print("  FAIL:", name, detail or "") end
end

local TEST_SUFFIX = dofile(((arg and arg[0] or ""):match("^(.*)/") or ".")
    .. "/lib/test_env.lua")
local ROOT = "/tmp/dt_open_temp_arity." .. TEST_SUFFIX
os.execute('rm -rf "' .. ROOT .. '"')
assert(lfs.mkdir(ROOT))

-- The conflicting declaration must exist *before* the module under test runs.
ffi.cdef[[ int open(const char *pathname, int flags); ]]
-- Prove the trap is armed: the three-argument call must fail here.  A future
-- LuaJIT that lets the last declaration win would make this note-only, not a
-- failure -- the write path below still has to work either way.
local trap_armed = not pcall(ffi.C.open, "/dev/null", 0, ffi.cast("int", 438))
if trap_armed then
    check("两参数 open 原型会让三参数调用报错", true)
else
    print("  NOTE: 该 LuaJIT 允许覆盖 open() 原型，只验证写入路径")
end

package.preload["datastorage"] = function()
    return { getDataDir = function() return ROOT .. "/data" end }
end
package.preload["logger"] = function()
    return { warn = function() end, err = function() end,
        info = function() end, dbg = function() end }
end
package.preload["util"] = function()
    return { makePath = function() return true end }
end

local script_dir = (arg and arg[0] or ""):match("^(.*)/") or "."
local Tools = dofile(script_dir .. "/../dualtranslate_tools.lua")

-- 1. A normal write must still work (and must not raise).
local handle, temporary = Tools.open_temp(ROOT .. "/a.json", "wb")
check("原型冲突时仍能拿到句柄", handle ~= nil)
if trap_armed then
    check("降级到 io.open 路径", handle ~= nil and handle.seek ~= nil)
end
local written = handle and handle:write("hello")
local closed = handle and handle:close()
check("写入并落盘",
    written and closed and os.rename(temporary, ROOT .. "/a.json"))
local file = io.open(ROOT .. "/a.json", "rb")
local body = file and file:read("*a")
if file then file:close() end
check("内容正确", body == "hello", tostring(body))

-- 2. The fallback must still remove a planted link instead of following it.
local victim = ROOT .. "/victim.txt"
local out = assert(io.open(victim, "wb"))
out:write("keep")
out:close()
os.execute('ln -s "' .. victim .. '" "' .. ROOT .. '/b.json.tmp"')
if lfs.symlinkattributes and lfs.symlinkattributes(ROOT .. "/b.json.tmp", "mode") == "link" then
    local link_handle = Tools.open_temp(ROOT .. "/b.json", "wb")
    local link_written = link_handle and link_handle:write("new") and link_handle:close()
    local victim_file = io.open(victim, "rb")
    local victim_body = victim_file and victim_file:read("*a")
    if victim_file then victim_file:close() end
    check("降级路径也不跟随链接", link_written and victim_body == "keep",
        tostring(victim_body))
    check("临时文件是普通文件",
        lfs.symlinkattributes(ROOT .. "/b.json.tmp", "mode") == "file")
else
    print("  SKIP: 符号链接创建失败")
end

os.execute('rm -rf "' .. ROOT .. '"')
print(string.format("\n==== open_temp 原型冲突测试：%d 通过，%d 失败 ====", passed, failed))
os.exit(failed == 0 and 0 or 1)
