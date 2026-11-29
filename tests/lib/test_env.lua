-- Unique per-process suffix for the suites' /tmp roots.
--
-- Two copies of the same suite used to share "/tmp/dt_mcp_job_test" and
-- corrupt each other's fixtures (a real intermittent failure, not a product
-- bug).  Tests that start a child process pass the resolved path explicitly
-- (dtctl_test exports DT_DATA_DIR), so the child never recomputes this value.
-- An explicit suffix lets a harness use one rooted tree for a multi-process
-- scenario; otherwise every process gets its own.
local override = os.getenv("DT_TEST_SUFFIX")
if override and override ~= "" then return override end

local ffi_ok, ffi = pcall(require, "ffi")
local pid
if ffi_ok then
    pcall(ffi.cdef, "int getpid(void);")
    local ok, value = pcall(function() return ffi.C.getpid() end)
    if ok and tonumber(value) and tonumber(value) > 0 then
        pid = tostring(value)
    end
end
if not pid then
    local handle = io.popen("echo $$")
    if handle then
        pid = handle:read("*l")
        handle:close()
    end
end
if not pid or pid == "" then
    -- Last resort: a table address is unique within the process, and the
    -- timestamp keeps two processes started in the same second apart.
    local address = tostring({}):match("0x(%x+)") or "x"
    pid = string.format("%d_%s", os.time(), address)
end
return pid
