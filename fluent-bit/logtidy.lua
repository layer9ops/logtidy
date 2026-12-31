-- logtidy: turn Docker log records into readable, secret-free lines.
--
-- Input record (from Docker's fluentd logging driver):
--   { log = "...", container_name = "/app", source = "stdout"|"stderr", container_id = "..." }
-- Output: the same record plus a "line" field, which the file output writes as-is:
--   INFO  2026-03-03 21:07:45.250 app | message
--         continuation lines of a multi-line message are indented with "    | "
--
-- Everything you are likely to customise is in the CONFIG section.

------------------------------------------------------------------------------
-- CONFIG
------------------------------------------------------------------------------
local MASK = "<masked>"

-- Level for lines without a recognisable level, by stream.
local DEFAULT_LEVEL = {
  stdout = os.getenv("LOGTIDY_STDOUT_LEVEL") or "INFO",
  stderr = os.getenv("LOGTIDY_STDERR_LEVEL") or "ERROR",
}

-- Keys whose values are masked in JSON ("key": "v"), key=value and header ("Key: v") forms.
local SECRET_KEYS = {
  "password", "passwd", "pwd", "secret", "client_secret",
  "token", "access_token", "refresh_token", "id_token",
  "api_key", "apikey", "x-api-key", "authorization",
  "cookie", "set-cookie", "session",
}

-- Remove timestamps that apps embed in the message (e.g. access logs): the line already has one.
local STRIP_EMBEDDED_TIMESTAMPS = true

-- Longer events are cut before masking: bounded CPU per record, and nothing after the cut can
-- leak because it is never written. 0 = no limit.
local MAX_EVENT_BYTES = tonumber(os.getenv("LOGTIDY_MAX_EVENT_BYTES") or "") or 65536

-- Output file. Default: one file per container, <container name>.log.
-- Containers with the Docker label  logtidy.file=<name>  share  <name>.log  (e.g. replicas of one
-- service). The fluentd log driver must pass the label on:  log option  labels: "logtidy.file".
-- Keep this in sync with file_for() in watcher/watcher.py.
local FILE_LABEL = "logtidy.file"

------------------------------------------------------------------------------
-- helpers
------------------------------------------------------------------------------

-- "api-key" -> "[aA][pP][iI]%-[kK][eE][yY]" : a case-insensitive Lua pattern
local function ci(word)
  local escaped = word:gsub("%-", "%%-")
  return (escaped:gsub("%a", function(c) return "[" .. c:lower() .. c:upper() .. "]" end))
end

local KEY_PATTERNS = {}
for _, k in ipairs(SECRET_KEYS) do KEY_PATTERNS[#KEY_PATTERNS + 1] = ci(k) end

local BEARER = ci("bearer")
local BASIC = ci("basic")
local AWS_KEY = "AKIA" .. string.rep("[%dA-Z]", 16)
local JWT = "eyJ[%w%-_]+%.[%w%-_]+%.[%w%-_]+"
local ACCESS_LOG_TS = "%[%d%d?/%a%a%a/%d%d%d%d:%d%d:%d%d:%d%d [%+%-]%d%d%d%d%]%s*"

local function mask(s)
  -- JWTs anywhere: keep the first 10 characters so different tokens can still be told apart
  s = s:gsub(JWT, function(m) return m:sub(1, 10) .. "..." .. MASK end)
  -- Authorization schemes
  s = s:gsub("(" .. BEARER .. "%s+)[%w%-%._~%+/]+=*", "%1" .. MASK)
  s = s:gsub("(" .. BASIC .. "%s+)[%w%+/]+=*", "%1" .. MASK)
  -- AWS access key ids
  s = s:gsub(AWS_KEY, "AKIA" .. MASK)
  for _, k in ipairs(KEY_PATTERNS) do
    s = s:gsub('("' .. k .. '"%s*:%s*)"[^"]*"', '%1"' .. MASK .. '"')     -- "key": "value"
    s = s:gsub("(" .. k .. "=)[^&%s,;\"']+", "%1" .. MASK)                 -- key=value
    s = s:gsub("(" .. k .. "%s*:%s*)[^%s\"{][^\n]*", "%1" .. MASK)          -- Key: value (header style)
  end
  return s
end

local LEVELS = { "FATAL", "CRITICAL", "ERROR", "WARNING", "WARN", "INFO", "DEBUG", "TRACE" }
local NORMALISE = { WARNING = "WARN", CRITICAL = "FATAL" }

-- Returns level, message. The level word that appears FIRST in the line wins,
-- so "INFO request finished without error" stays INFO.
local function split_level(msg, stream)
  local head = msg:sub(1, 64):upper()
  local best_s, best_e, best_l
  for _, l in ipairs(LEVELS) do
    local s, e = head:find("%f[%w]" .. l .. "%f[%W]")
    if s and (not best_s or s < best_s) then best_s, best_e, best_l = s, e, l end
  end
  if not best_s then return DEFAULT_LEVEL[stream] or "INFO", msg end
  -- "INFO text", "INFO: text", "[INFO] text", "level=info text" at the very start: drop the duplicate
  local prefix = head:sub(1, best_s - 1)
  if prefix == "" or prefix == "[" or prefix == "LEVEL=" then
    msg = msg:sub(best_e + 1):gsub("^[%]%s:|%-]+", "")
  end
  return NORMALISE[best_l] or best_l, msg
end

-- JSON lines: use their level and message fields if present
local function from_json(msg)
  if msg:sub(1, 1) ~= "{" then return nil end
  local level = msg:match('"level"%s*:%s*"(%a+)"') or msg:match('"severity"%s*:%s*"(%a+)"')
  local text = msg:match('"msg"%s*:%s*"(.-)"%s*[,}]') or msg:match('"message"%s*:%s*"(.-)"%s*[,}]')
  return level and level:upper() or nil, text
end

local function fmt_time(ts)
  local sec = math.floor(ts)
  local ms = math.floor((ts - sec) * 1000)
  return os.date("!%Y-%m-%d %H:%M:%S", sec) .. string.format(".%03d", ms)
end

------------------------------------------------------------------------------
-- Fluent Bit entry point
------------------------------------------------------------------------------
function tidy(tag, timestamp, record)
  local raw = record["log"]
  if type(raw) ~= "string" then return 0, timestamp, record end

  local stream = record["source"] or "stdout"
  local name = (record["container_name"] or tag):gsub("^/", "")

  raw = raw:gsub("\r", "")
  if MAX_EVENT_BYTES > 0 and #raw > MAX_EVENT_BYTES then
    raw = raw:sub(1, MAX_EVENT_BYTES) .. string.format(" ...<cut %d bytes>", #raw - MAX_EVENT_BYTES)
  end
  local msg = mask(raw)
  if STRIP_EMBEDDED_TIMESTAMPS then msg = msg:gsub(ACCESS_LOG_TS, "") end

  local level, text = from_json(msg)
  if text then
    msg = text .. "  " .. msg
  end
  if level then
    level = NORMALISE[level] or level
  else
    level, msg = split_level(msg, stream)
  end

  local lines = {}
  for l in (msg .. "\n"):gmatch("(.-)\n") do lines[#lines + 1] = l end
  local out = string.format("%-5s %s %s | %s", level, fmt_time(timestamp), name, lines[1] or "")
  for i = 2, #lines do
    out = out .. "\n" .. string.rep(" ", 6) .. "    | " .. lines[i]
  end

  local file = record[FILE_LABEL]
  if type(file) ~= "string" or file == "" then file = name end
  file = file:gsub("[^%w%._%-]", "_")
  if not file:find("%.log$") then file = file .. ".log" end

  record["file"] = file   -- rewrite_tag turns this into the tag, the file output into the file name
  record["line"] = out
  record["log"] = msg   -- keep the masked text in the record too, never the raw one
  return 2, timestamp, record
end
