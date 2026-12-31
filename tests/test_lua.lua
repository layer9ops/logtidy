-- Fast tests for logtidy.lua without Fluent Bit:   lua5.1 tests/test_lua.lua
-- (Fluent Bit embeds LuaJIT, which is Lua 5.1 compatible.)
dofile("fluent-bit/logtidy.lua")

local fails, n = 0, 0
local function check(name, cond)
  n = n + 1
  if cond then print("  ok   " .. name) else print("  FAIL " .. name); fails = fails + 1 end
end
local function run(log, source)
  local code, _, rec = tidy("t", 1772571965.25, { log = log, container_name = "/app", source = source or "stdout" })
  return rec.line, code
end
local function has(s, p) return s:find(p, 1, true) ~= nil end

local l, code = run("INFO starting app version 1.2.3")
check("record is marked modified", code == 2)
check("format: level, UTC time with ms, container", l == "INFO  2026-03-03 21:06:05.250 app | starting app version 1.2.3")

check("first level word wins", run("INFO request finished without error"):find("^INFO  .*| request finished without error$") ~= nil)
check("[WARN] prefix", run("[WARN] low disk"):find("^WARN  .*| low disk$") ~= nil)
check("level=error prefix", run("level=error failed"):find("^ERROR .*| failed$") ~= nil)
check("level word in the middle is kept in text", has(run("worker 3 ERROR timeout"), "| worker 3 ERROR timeout"))
check("stdout without level -> INFO", run("hello"):find("^INFO ") ~= nil)
check("stderr without level -> ERROR", run("hello", "stderr"):find("^ERROR ") ~= nil)

l = run('{"level":"debug","msg":"db connect","password":"hunter2-secret"}')
check("JSON level and msg", l:find("^DEBUG .*| db connect  {") ~= nil)
check("JSON secret masked", has(l, '"password":"<masked>"') and not has(l, "hunter2"))

l = run("GET /api Authorization: Bearer abc.DEF-ghi_jkl~123")
check("bearer token masked", not has(l, "abc.DEF") and has(l, "<masked>"))
l = run("curl -H 'Authorization: Basic dXNlcjpwYXNz'")
check("basic auth masked", not has(l, "dXNlcjpwYXNz"))
l = run("token issued: eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U")
check("JWT masked, prefix kept", has(l, "eyJhbGciOi...<masked>") and not has(l, "dozjgNry"))
l = run("cb?code=abc&access_token=SECRET123TOKEN&state=x")
check("query-string token masked", has(l, "access_token=<masked>&state=x") and not has(l, "SECRET123"))
check("AWS key id masked", not has(run("using AKIAIOSFODNN7EXAMPLE now"), "IOSFODNN7EXAMPLE"))
check("PASSWORD=... (upper case) masked", not has(run("PASSWORD=Sup3rS3cret!"), "Sup3rS3cret"))
check("api-key header masked", not has(run("X-Api-Key: 12345abcdef"), "12345abcdef"))
check("harmless text untouched", has(run("token count is 5"), "token count is 5"))

l = run('127.0.0.1 [03/Mar/2026:00:32:00 +0000] "GET /health HTTP/1.1" 200')
check("embedded access-log timestamp removed", has(l, '| 127.0.0.1 "GET /health HTTP/1.1" 200'))

l = run("DEBUG executing query\n    INSERT INTO t (a)\n    VALUES (1)")
local lines = {}
for x in (l .. "\n"):gmatch("(.-)\n") do lines[#lines + 1] = x end
check("multi-line: 3 lines", #lines == 3)
check("multi-line: continuation prefix", lines[2] == "          |     INSERT INTO t (a)")

local function file_of(rec) rec.log = rec.log or "x"; local _, _, r = tidy("t", 0, rec); return r.file end
check("file: one per container by default", file_of({ container_name = "/app" }) == "app.log")
check("file: logtidy.file label groups containers", file_of({ container_name = "/svc-2", ["logtidy.file"] = "svc" }) == "svc.log")
check("file: label with .log is not doubled", file_of({ container_name = "/x", ["logtidy.file"] = "svc.log" }) == "svc.log")
check("file: unsafe characters replaced", file_of({ container_name = "/x", ["logtidy.file"] = "../a b" }) == ".._a_b.log")

l = run(string.rep("a", 70000) .. " password=Sup3rS3cret")
check("very long event is cut before masking", #l < 66000 and has(l, "...<cut ") and not has(l, "Sup3rS3cret"))

local _, c = tidy("t", 0, { container_name = "/app" })
check("record without log is passed through", c == 0)

print(string.format("\n%d/%d passed", n - fails, n))
os.exit(fails == 0 and 0 or 1)
