-- Dawn of Demise (SMAUG) <-> Python Brain Bridge for Mudlet 5.0.2 (Windows)
-- Install instructions: see docs/WINDOWS_INSTALL.md
-- Kill switch: type #botstop or click STOP in the Geyser control panel to halt immediately.
-- Prompt restore: type #botrestoreprompt or click RESTORE PROMPT.
-- Connection check: type #botcheck (or #botdiag for LuaSocket path diagnostics).

local _envBridgeHost = (type(os) == "table" and type(os.getenv) == "function") and os.getenv("DOD_BRIDGE_HOST") or nil
local _envBridgePort = (type(os) == "table" and type(os.getenv) == "function") and tonumber(os.getenv("DOD_BRIDGE_PORT") or "") or nil
local _envBridgeUrl = (type(os) == "table" and type(os.getenv) == "function") and os.getenv("DOD_BRIDGE_URL") or nil
local _envBridgeToken = (type(os) == "table" and type(os.getenv) == "function") and os.getenv("DOD_BRIDGE_TOKEN") or nil
if _envBridgeToken == "" then
  _envBridgeToken = nil
end
if _envBridgeUrl == "" then
  _envBridgeUrl = nil
end

if type(math) == "table" and type(math.randomseed) == "function" and type(os) == "table" and type(os.time) == "function" then
  pcall(math.randomseed, os.time())
end

dodBot = dodBot or {
  host = (_envBridgeHost and _envBridgeHost ~= "") and _envBridgeHost or "127.0.0.1",
  port = _envBridgePort or 4765,
  bridgeUrl = (_envBridgeUrl and _envBridgeUrl ~= "") and _envBridgeUrl:gsub("/+$", "") or nil,
  bridgeToken = _envBridgeToken, -- Optional bridge auth token (loaded from DOD_BRIDGE_TOKEN; never logged)
  bridgeVersion = "2.1",
  luaSocketDir = nil,         -- Optional explicit Windows directory containing socket.lua / socket/core.dll
  disableHttpFallback = false,
  enabled = false,            -- Starts disabled until #botstart or explicit handshake
  verifyMode = false,         -- Authorized by BotBrain during autonomous verification (always halted by #botstop)
  killSwitchTripped = false,  -- #botstop sets this true; blocks all sends until #botstart or #botverify
  intentionalQuit = false,    -- True when Python/user sent `quit` so disconnect is normal
  mudReconnectAttempts = 0,
  maxMudReconnects = 5,
  transportMode = "none",     -- "none" | "luasocket" | "http"
  connected = false,
  sock = nil,
  pollTimerId = nil,
  luaSocketHeartbeatTimerId = nil,
  httpPollTimerId = nil,
  httpReconnectTimerId = nil,
  reconnectTimerId = nil,
  mudReconnectTimerId = nil,
  tailFollowupTimerId = nil,
  lineTriggerId = nil,
  aliasIds = {},
  eventHandlerIds = {},
  outQueue = {},
  rxBuffer = "",
  httpSessionId = nil,
  httpSessionToken = nil,
  httpConnecting = false,
  httpPushInFlight = false,
  httpPollInFlight = false,
  httpConsecutiveErrors = 0,
  httpTxQueue = {},
  _inFlightHttpBatch = nil,
  _httpSessionSeq = 0,
  lastBrainRxTs = 0,
  _pendingPingCheck = false,
  _pathsConfigured = false,
  _discoveredLuaSocket = { lua = {}, dll = {} },
  _lastSocketDiag = nil,
  lastStatus = {
    state = "STOPPED",
    mode = "STOPPED",
    activity = "idle",
    time_since_last_progress = 0,
    ladder_level = 0,
    needs_summary = "none",
    last_lesson = "none",
    last_fix = "none",
    think_summary = "none",
    kill_switch = true,
    banner = "KILL SWITCH ENGAGED",
    alert = "",
    task = "idle",
    reason = "Waiting for #botstart",
    last_decision = "none",
    blocked_reason = "",
    recent_decisions = {},
    hp_cur = 0,
    hp_max = 0,
    resource_cur = 0,
    resource_max = 0,
    resource_type = "mana",
    mv_cur = 0,
    mv_max = 0,
    area = "Unknown",
    rec_level_range = "Unknown",
    xp_per_hour = 0,
    deaths = 0,
    last_command = "none",
    unknown_lines_count = 0,
    last_recognised_prompt = "none",
    capture_timeout_count = 0,
  },
  recentRawLines = {},
  lastRecognisedPrompt = "none",
  captureTimeoutCount = 0,
  roomCoords = {},
  _needsDirectionalCoord = {},
  _lastSentSnapshotSig = nil,
  _lastSentWasPrompt = false,
  _lastSentWasPager = false,
  ui = {},
  stats = {
    linesForwarded = 0,
    cmdsExecuted = 0,
    cmdsBlocked = 0,
  },
}

-- Ensure newly added fields exist when reloading script over an existing dodBot table
dodBot.host = dodBot.host or ((_envBridgeHost and _envBridgeHost ~= "") and _envBridgeHost or "127.0.0.1")
dodBot.port = dodBot.port or (_envBridgePort or 4765)
if dodBot.bridgeUrl == nil and _envBridgeUrl ~= nil then
  dodBot.bridgeUrl = _envBridgeUrl:gsub("/+$", "")
end
if dodBot.bridgeToken == nil and _envBridgeToken ~= nil then
  dodBot.bridgeToken = _envBridgeToken
end
dodBot.bridgeVersion = "2.1"
dodBot.verifyMode = dodBot.verifyMode or false
dodBot.maxMudReconnects = dodBot.maxMudReconnects or 5
dodBot.mudReconnectAttempts = dodBot.mudReconnectAttempts or 0
dodBot.transportMode = dodBot.transportMode or "none"
dodBot.connected = dodBot.connected or false
dodBot.httpConsecutiveErrors = dodBot.httpConsecutiveErrors or 0
dodBot.httpTxQueue = dodBot.httpTxQueue or {}
dodBot._httpSessionSeq = dodBot._httpSessionSeq or 0
dodBot.lastBrainRxTs = dodBot.lastBrainRxTs or 0
dodBot.outQueue = dodBot.outQueue or {}
dodBot.rxBuffer = dodBot.rxBuffer or ""
dodBot.aliasIds = dodBot.aliasIds or {}
dodBot.eventHandlerIds = dodBot.eventHandlerIds or {}
dodBot._discoveredLuaSocket = dodBot._discoveredLuaSocket or { lua = {}, dll = {} }
dodBot.recentRawLines = dodBot.recentRawLines or {}
dodBot.lastRecognisedPrompt = dodBot.lastRecognisedPrompt or "none"
dodBot.captureTimeoutCount = dodBot.captureTimeoutCount or 0
dodBot.roomCoords = dodBot.roomCoords or {}
dodBot._needsDirectionalCoord = dodBot._needsDirectionalCoord or {}
dodBot._lastSentWasPrompt = dodBot._lastSentWasPrompt or false
dodBot._lastSentWasPager = dodBot._lastSentWasPager or false
dodBot.stats = dodBot.stats or { linesForwarded = 0, cmdsExecuted = 0, cmdsBlocked = 0 }
dodBot.lastStatus = dodBot.lastStatus or {
  state = "STOPPED",
  mode = "STOPPED",
  activity = "idle",
  time_since_last_progress = 0,
  ladder_level = 0,
  needs_summary = "none",
  last_lesson = "none",
  last_fix = "none",
  think_summary = "none",
  kill_switch = true,
  banner = "KILL SWITCH ENGAGED",
  alert = "",
  task = "idle",
  reason = "Waiting for #botstart",
  last_decision = "none",
  blocked_reason = "",
  recent_decisions = {},
}

local function getHttpBaseUrl()
  if type(dodBot.bridgeUrl) == "string" and dodBot.bridgeUrl ~= "" then
    return dodBot.bridgeUrl:gsub("/+$", "")
  end
  return string.format("http://%s:%d", tostring(dodBot.host or "127.0.0.1"), tonumber(dodBot.port or 4765))
end

local function buildAuthHeaders(extraHeaders)
  local headers = {}
  if type(extraHeaders) == "table" then
    for k, v in pairs(extraHeaders) do
      headers[k] = v
    end
  end
  if type(dodBot.bridgeToken) == "string" and dodBot.bridgeToken ~= "" then
    headers["X-Bridge-Token"] = dodBot.bridgeToken
  end
  if type(dodBot.httpSessionToken) == "string" and dodBot.httpSessionToken ~= "" then
    headers["X-Session-Token"] = dodBot.httpSessionToken
  end
  return headers
end

local function postHttpJson(url, payload)
  if type(postHTTP) ~= "function" then
    return false, "postHTTP_unavailable"
  end
  local headers = buildAuthHeaders({ ["Content-Type"] = "application/json" })
  local okPost, errPost = pcall(postHTTP, payload, url, headers)
  if okPost then
    return true, nil
  end
  -- Fallback for Mudlet builds where postHTTP only accepts (data, url)
  local okSimple, errSimple = pcall(postHTTP, payload, url)
  if okSimple then
    return true, nil
  end
  return false, errSimple or errPost
end

local function getHttpJson(url)
  if type(getHTTP) ~= "function" then
    return false, "getHTTP_unavailable"
  end
  local headers = buildAuthHeaders()
  if next(headers) ~= nil then
    local okHdr, errHdr = pcall(getHTTP, url, headers)
    if okHdr then
      return true, nil
    end
    -- Fallback for Mudlet builds where getHTTP only accepts (url)
    local okSimple, errSimple = pcall(getHTTP, url)
    if okSimple then
      return true, nil
    end
    return false, errSimple or errHdr
  end
  local okGet, errGet = pcall(getHTTP, url)
  if okGet then
    return true, nil
  end
  return false, errGet
end

local function logBot(color, msg)
  if type(cecho) == "function" then
    cecho(string.format("\n<%s>[DoD-Bot] %s<reset>\n", color, tostring(msg)))
  else
    print("[DoD-Bot] " .. tostring(msg))
  end
end

local function hasYajl()
  return type(yajl) == "table" and type(yajl.to_string) == "function" and type(yajl.to_value) == "function"
end

local function isArrayTable(t)
  if type(t) ~= "table" then
    return false
  end
  local maxIdx = 0
  local count = 0
  for k, _ in pairs(t) do
    if type(k) ~= "number" or k <= 0 or math.floor(k) ~= k then
      return false
    end
    if k > maxIdx then
      maxIdx = k
    end
    count = count + 1
  end
  return count > 0 and maxIdx == count
end

local function jsonEscape(str)
  str = tostring(str or "")
  str = str:gsub("\\", "\\\\")
  str = str:gsub('"', '\\"')
  str = str:gsub("\r", "\\r")
  str = str:gsub("\n", "\\n")
  str = str:gsub("\t", "\\t")
  return str
end

local function encodeJsonValue(val)
  local tv = type(val)
  if tv == "nil" then
    return "null"
  elseif tv == "boolean" then
    return val and "true" or "false"
  elseif tv == "number" then
    return tostring(val)
  elseif tv == "string" then
    return '"' .. jsonEscape(val) .. '"'
  elseif tv == "table" then
    if isArrayTable(val) then
      local arr = {}
      for i = 1, #val do
        arr[i] = encodeJsonValue(val[i])
      end
      return "[" .. table.concat(arr, ",") .. "]"
    else
      local parts = {}
      for k, v in pairs(val) do
        if v ~= nil then
          table.insert(parts, '"' .. jsonEscape(k) .. '":' .. encodeJsonValue(v))
        end
      end
      return "{" .. table.concat(parts, ",") .. "}"
    end
  end
  return '"' .. jsonEscape(tostring(val)) .. '"'
end

local function encodeJson(tbl)
  if hasYajl() then
    local ok, encoded = pcall(yajl.to_string, tbl)
    if ok and type(encoded) == "string" then
      return encoded
    end
  end
  return encodeJsonValue(tbl)
end

-- Pure-Lua 5.1 fallback JSON decoder (used only if Mudlet's built-in yajl is absent)
local function decodeJsonPureLua(str)
  if type(str) ~= "string" or str == "" then
    return nil
  end
  local pos = 1
  local len = #str

  local function skipWs()
    while pos <= len do
      local c = str:sub(pos, pos)
      if c == " " or c == "\t" or c == "\r" or c == "\n" then
        pos = pos + 1
      else
        break
      end
    end
  end

  local parseValue

  local function parseString()
    pos = pos + 1 -- skip opening quote
    local out = {}
    while pos <= len do
      local ch = str:sub(pos, pos)
      if ch == '"' then
        pos = pos + 1
        return table.concat(out)
      elseif ch == "\\" then
        pos = pos + 1
        local esc = str:sub(pos, pos)
        if esc == '"' or esc == "\\" or esc == "/" then
          table.insert(out, esc)
        elseif esc == "n" then
          table.insert(out, "\n")
        elseif esc == "r" then
          table.insert(out, "\r")
        elseif esc == "t" then
          table.insert(out, "\t")
        elseif esc == "b" then
          table.insert(out, "\b")
        elseif esc == "f" then
          table.insert(out, "\f")
        elseif esc == "u" then
          local hex = str:sub(pos + 1, pos + 4)
          local code = tonumber(hex, 16)
          if code and code < 128 then
            table.insert(out, string.char(code))
          else
            table.insert(out, "?")
          end
          pos = pos + 4
        else
          table.insert(out, esc)
        end
        pos = pos + 1
      else
        table.insert(out, ch)
        pos = pos + 1
      end
    end
    return nil
  end

  local function parseNumber()
    local s, e = str:find("^%-?%d+%.?%d*[eE]?[+-]?%d*", pos)
    if not s then
      return nil
    end
    local num = tonumber(str:sub(s, e))
    pos = e + 1
    return num
  end

  local function parseArray()
    pos = pos + 1
    local arr = {}
    skipWs()
    if str:sub(pos, pos) == "]" then
      pos = pos + 1
      return arr
    end
    while pos <= len do
      local v, ok = parseValue()
      if not ok then
        return nil
      end
      table.insert(arr, v)
      skipWs()
      local sep = str:sub(pos, pos)
      if sep == "]" then
        pos = pos + 1
        return arr
      elseif sep == "," then
        pos = pos + 1
      else
        return nil
      end
    end
    return nil
  end

  local function parseObject()
    pos = pos + 1
    local obj = {}
    skipWs()
    if str:sub(pos, pos) == "}" then
      pos = pos + 1
      return obj
    end
    while pos <= len do
      skipWs()
      if str:sub(pos, pos) ~= '"' then
        return nil
      end
      local key = parseString()
      if key == nil then
        return nil
      end
      skipWs()
      if str:sub(pos, pos) ~= ":" then
        return nil
      end
      pos = pos + 1
      local v, ok = parseValue()
      if not ok then
        return nil
      end
      obj[key] = v
      skipWs()
      local sep = str:sub(pos, pos)
      if sep == "}" then
        pos = pos + 1
        return obj
      elseif sep == "," then
        pos = pos + 1
      else
        return nil
      end
    end
    return nil
  end

  parseValue = function()
    skipWs()
    local ch = str:sub(pos, pos)
    if ch == '"' then
      local s = parseString()
      return s, s ~= nil
    elseif ch == "{" then
      local o = parseObject()
      return o, o ~= nil
    elseif ch == "[" then
      local a = parseArray()
      return a, a ~= nil
    elseif str:sub(pos, pos + 3) == "true" then
      pos = pos + 4
      return true, true
    elseif str:sub(pos, pos + 4) == "false" then
      pos = pos + 5
      return false, true
    elseif str:sub(pos, pos + 3) == "null" then
      pos = pos + 4
      return nil, true
    elseif ch == "-" or (ch >= "0" and ch <= "9") then
      local n = parseNumber()
      return n, n ~= nil
    end
    return nil, false
  end

  local val, ok = parseValue()
  if ok and type(val) == "table" then
    return val
  end
  return nil
end

local function decodeJson(line)
  if type(line) ~= "string" or line == "" then
    return nil
  end
  if hasYajl() then
    local ok, val = pcall(yajl.to_value, line)
    if ok and type(val) == "table" then
      return val
    end
  end
  return decodeJsonPureLua(line)
end

-- ------------------------------------------------------------------
-- LuaSocket Search Path Configuration & Diagnostics (Windows / Mudlet 5.0.2)
-- ------------------------------------------------------------------
local function getPathSep()
  if type(package) == "table" and type(package.config) == "string" and #package.config >= 1 then
    return package.config:sub(1, 1)
  end
  return "\\"
end

local function joinPath(base, sub)
  local sep = getPathSep()
  local cleanBase = tostring(base or ""):gsub("[/\\]+$", "")
  local cleanSub = tostring(sub or ""):gsub("^[/\\]+", "")
  if sep == "\\" then
    cleanBase = cleanBase:gsub("/", "\\")
    cleanSub = cleanSub:gsub("/", "\\")
  else
    cleanBase = cleanBase:gsub("\\", "/")
    cleanSub = cleanSub:gsub("\\", "/")
  end
  if cleanSub == "" then
    return cleanBase
  end
  return cleanBase .. sep .. cleanSub
end

local function fileReadable(path)
  if type(io) ~= "table" or type(io.open) ~= "function" then
    return false
  end
  local f = io.open(path, "rb")
  if f then
    f:close()
    return true
  end
  return false
end

local function splitSearchPath(p)
  local out = {}
  local seen = {}
  for entry in tostring(p or ""):gmatch("[^;]+") do
    if entry ~= "" and not seen[entry] then
      seen[entry] = true
      table.insert(out, entry)
    end
  end
  return out, seen
end

local function addSearchEntries(currentPath, newEntries, prepend)
  local existing, seen = splitSearchPath(currentPath)
  local added = {}
  for _, e in ipairs(newEntries) do
    if e ~= "" and not seen[e] then
      seen[e] = true
      table.insert(added, e)
    end
  end
  if #added == 0 then
    return currentPath
  end
  local result = {}
  if prepend then
    for _, e in ipairs(added) do
      table.insert(result, e)
    end
    for _, e in ipairs(existing) do
      table.insert(result, e)
    end
  else
    for _, e in ipairs(existing) do
      table.insert(result, e)
    end
    for _, e in ipairs(added) do
      table.insert(result, e)
    end
  end
  return table.concat(result, ";")
end

local function collectCandidateLuaSocketDirs()
  local dirs = {}
  local seen = {}
  local function pushDir(d)
    if type(d) ~= "string" or d == "" then
      return
    end
    local norm = joinPath(d, "")
    if norm ~= "" and not seen[norm] then
      seen[norm] = true
      table.insert(dirs, norm)
    end
  end

  if type(dodBot.luaSocketDir) == "string" and dodBot.luaSocketDir ~= "" then
    pushDir(dodBot.luaSocketDir)
    pushDir(joinPath(dodBot.luaSocketDir, "lua"))
    pushDir(joinPath(dodBot.luaSocketDir, "clibs"))
  end

  if type(getMudletHomeDir) == "function" then
    local okHome, homeDir = pcall(getMudletHomeDir)
    if okHome and type(homeDir) == "string" and homeDir ~= "" then
      pushDir(homeDir)
      pushDir(joinPath(homeDir, "luasocket"))
      pushDir(joinPath(homeDir, "luasocket/lua"))
      pushDir(joinPath(homeDir, "luasocket/clibs"))
      pushDir(joinPath(homeDir, "lua"))
      pushDir(joinPath(homeDir, "clibs"))
      pushDir(joinPath(homeDir, "lib"))
      pushDir(joinPath(homeDir, ".."))
      pushDir(joinPath(homeDir, "../luasocket"))
      pushDir(joinPath(homeDir, "../../luasocket"))
    end
  end

  local luarocksPrefix = os.getenv("LUAROCKS_PREFIX")
  if luarocksPrefix and luarocksPrefix ~= "" then
    pushDir(joinPath(luarocksPrefix, "share/lua/5.1"))
    pushDir(joinPath(luarocksPrefix, "lib/lua/5.1"))
  end

  local appData = os.getenv("APPDATA")
  if appData and appData ~= "" then
    pushDir(joinPath(appData, "LuaRocks/share/lua/5.1"))
    pushDir(joinPath(appData, "LuaRocks/lib/lua/5.1"))
    pushDir(joinPath(appData, "Mudlet/luasocket"))
  end

  local localAppData = os.getenv("LOCALAPPDATA")
  if localAppData and localAppData ~= "" then
    pushDir(joinPath(localAppData, "Mudlet"))
    pushDir(joinPath(localAppData, "Mudlet/luasocket"))
    pushDir(joinPath(localAppData, "Programs/Mudlet"))
    pushDir(joinPath(localAppData, "Programs/Mudlet/luasocket"))
  end

  local userProfile = os.getenv("USERPROFILE")
  if userProfile and userProfile ~= "" then
    pushDir(joinPath(userProfile, ".config/mudlet/luasocket"))
    pushDir(joinPath(userProfile, ".luarocks/share/lua/5.1"))
    pushDir(joinPath(userProfile, ".luarocks/lib/lua/5.1"))
  end

  for _, envName in ipairs({ "ProgramFiles", "ProgramFiles(x86)" }) do
    local pf = os.getenv(envName)
    if pf and pf ~= "" then
      pushDir(joinPath(pf, "Mudlet"))
      pushDir(joinPath(pf, "Mudlet/luasocket"))
      pushDir(joinPath(pf, "Mudlet/lua"))
      pushDir(joinPath(pf, "LuaRocks/share/lua/5.1"))
      pushDir(joinPath(pf, "LuaRocks/lib/lua/5.1"))
    end
  end

  pushDir("C:\\LuaRocks\\share\\lua\\5.1")
  pushDir("C:\\LuaRocks\\lib\\lua\\5.1")
  return dirs
end

function dodBot.configureLuaPaths()
  if type(package) ~= "table" then
    return
  end
  local sep = getPathSep()
  local ext = (sep == "\\") and "dll" or "so"
  local dirs = collectCandidateLuaSocketDirs()
  local foundLua = {}
  local foundDll = {}
  local priorityLuaPaths = {}
  local priorityCPaths = {}
  local fallbackLuaPaths = {
    joinPath("!", "?.lua"),
    joinPath("!", "lua/?.lua"),
    joinPath("!", "lua/?/init.lua"),
    joinPath("!", "luasocket/?.lua"),
    joinPath("!", "luasocket/lua/?.lua"),
  }
  local fallbackCPaths = {
    joinPath("!", "?." .. ext),
    joinPath("!", "clibs/?." .. ext),
    joinPath("!", "luasocket/?." .. ext),
    joinPath("!", "luasocket/clibs/?." .. ext),
    joinPath("!", "lib/lua/5.1/?." .. ext),
  }

  for _, dir in ipairs(dirs) do
    local sockLua = joinPath(dir, "socket.lua")
    local sockInit = joinPath(dir, "socket/init.lua")
    local coreBin = joinPath(dir, "socket/core." .. ext)
    local hasLua = fileReadable(sockLua) or fileReadable(sockInit)
    local hasDll = fileReadable(coreBin)

    if hasLua then
      table.insert(foundLua, fileReadable(sockLua) and sockLua or sockInit)
      table.insert(priorityLuaPaths, joinPath(dir, "?.lua"))
      table.insert(priorityLuaPaths, joinPath(dir, "?/init.lua"))
    else
      table.insert(fallbackLuaPaths, joinPath(dir, "?.lua"))
      table.insert(fallbackLuaPaths, joinPath(dir, "?/init.lua"))
    end

    if hasDll then
      table.insert(foundDll, coreBin)
      table.insert(priorityCPaths, joinPath(dir, "?." .. ext))
    else
      table.insert(fallbackCPaths, joinPath(dir, "?." .. ext))
    end
  end

  if #priorityLuaPaths > 0 then
    package.path = addSearchEntries(package.path or "", priorityLuaPaths, true)
  end
  package.path = addSearchEntries(package.path or "", fallbackLuaPaths, false)

  if #priorityCPaths > 0 then
    package.cpath = addSearchEntries(package.cpath or "", priorityCPaths, true)
  end
  package.cpath = addSearchEntries(package.cpath or "", fallbackCPaths, false)

  dodBot._discoveredLuaSocket = { lua = foundLua, dll = foundDll }
  dodBot._pathsConfigured = true
end

function dodBot.diagnoseLuaSocket()
  dodBot.configureLuaPaths()
  local okSocket, sockOrErr = pcall(require, "socket")
  local foundLua = dodBot._discoveredLuaSocket.lua or {}
  local foundDll = dodBot._discoveredLuaSocket.dll or {}
  local diag = {
    ok = okSocket and type(sockOrErr) == "table" and type(sockOrErr.tcp) == "function",
    socket = okSocket and sockOrErr or nil,
    error = okSocket and nil or tostring(sockOrErr),
    found_lua = foundLua,
    found_dll = foundDll,
    package_path = package and package.path or "",
    package_cpath = package and package.cpath or "",
    has_http_fallback = (type(postHTTP) == "function" and type(getHTTP) == "function"),
    reason = "ok",
  }

  if not diag.ok then
    local errLow = tostring(diag.error or ""):lower()
    if #foundLua == 0 and #foundDll == 0 then
      diag.reason = "missing_socket_lua_and_core_dll"
    elseif #foundLua > 0 and #foundDll == 0 then
      diag.reason = "found_socket_lua_but_missing_core_dll"
    elseif errLow:find("valid win32", 1, true) or errLow:find("dynamic libraries", 1, true) or errLow:find("specified module", 1, true) then
      diag.reason = "core_dll_load_or_abi_mismatch"
    else
      diag.reason = "require_failed"
    end
  end
  dodBot._lastSocketDiag = diag
  return diag
end

function dodBot.printDiagnostics()
  local diag = dodBot.diagnoseLuaSocket()
  logBot("cyan", "--- DoD-Bot Bridge Diagnostics ---")
  logBot("cyan", string.format(
    "Bridge: connected=%s | transport=%s | http_fallback_ready=%s | yajl=%s",
    tostring(dodBot.isConnected()),
    tostring(dodBot.transportMode),
    tostring(diag.has_http_fallback),
    tostring(hasYajl())
  ))
  logBot("cyan", string.format(
    "Prompt: last_recognised=%s | capture_timeouts=%d",
    tostring(dodBot.lastRecognisedPrompt or "none"),
    tonumber(dodBot.captureTimeoutCount or 0)
  ))
  local st = dodBot.lastStatus or {}
  logBot("cyan", string.format(
    "Decision: Task=%s | Reason=%s | Blocked=%s | LastDecision=%s",
    tostring(st.task or "idle"),
    tostring(st.reason or ""),
    tostring(st.blocked_reason or ""),
    tostring(st.last_decision or "none")
  ))
  local recDec = st.recent_decisions or {}
  if #recDec > 0 then
    logBot("cyan", string.format("Recent decisions (%d):", math.min(5, #recDec)))
    local startIdx = math.max(1, #recDec - 4)
    for idx = startIdx, #recDec do
      local d = recDec[idx]
      if type(d) == "table" then
        logBot("cyan", string.format(
          "  [%d] %s: %s%s",
          idx,
          tostring(d.task or "?"),
          tostring(d.reason or ""),
          (type(d.blocked_reason) == "string" and d.blocked_reason ~= "") and (" [blocked: " .. d.blocked_reason .. "]") or ""
        ))
      end
    end
  end
  local rawLines = dodBot.recentRawLines or {}
  logBot("cyan", string.format("Last %d raw lines received:", #rawLines))
  if #rawLines == 0 then
    logBot("cyan", "  (none)")
  else
    for idx, lineText in ipairs(rawLines) do
      logBot("cyan", string.format("  [%d] %s", idx, tostring(lineText)))
    end
  end
  if diag.ok then
    logBot("green", "LuaSocket: AVAILABLE (require('socket') succeeded).")
  else
    logBot("yellow", string.format(
      "LuaSocket: UNAVAILABLE (reason=%s | err=%s)",
      tostring(diag.reason),
      tostring(diag.error)
    ))
    logBot("cyan", string.format(
      "Discovered files: socket.lua=%d, socket/core=%d",
      #(diag.found_lua or {}),
      #(diag.found_dll or {})
    ))
    logBot("cyan", "package.path=" .. tostring(diag.package_path))
    logBot("cyan", "package.cpath=" .. tostring(diag.package_cpath))
  end
  logBot("cyan", string.format(
    "Stats: linesForwarded=%d | cmdsExecuted=%d | cmdsBlocked=%d",
    dodBot.stats.linesForwarded or 0,
    dodBot.stats.cmdsExecuted or 0,
    dodBot.stats.cmdsBlocked or 0
  ))
  return diag
end

local function htmlEscape(str)
  local s = tostring(str or "")
  s = s:gsub("&", "&amp;"):gsub("<", "&lt;"):gsub(">", "&gt;")
  return s
end

-- Convert Mudlet decho color tags (<r,g,b> and <r>) into ANSI SGR sequences
local function dechoToAnsi(dechoLine)
  if not dechoLine or dechoLine == "" then
    return ""
  end
  local converted = dechoLine:gsub("<(%d+),(%d+),(%d+)>", function(r, g, b)
    return string.format("\27[38;2;%s;%s;%sm", r, g, b)
  end)
  converted = converted:gsub("<(%d+),(%d+),(%d+):(%d+),(%d+),(%d+)>", function(r, g, b, br, bg, bb)
    return string.format("\27[38;2;%s;%s;%s;48;2;%s;%s;%sm", r, g, b, br, bg, bb)
  end)
  converted = converted:gsub("<r>", "\27[0m")
  return converted
end

local function captureCurrentLineAnsiAndPlain()
  local plain = getCurrentLine() or ""
  local rawAnsi = plain
  if type(selectCurrentLine) == "function" and type(copy2decho) == "function" then
    local ok, dechoText = pcall(function()
      selectCurrentLine()
      local d = copy2decho()
      deselect()
      return d
    end)
    if ok and type(dechoText) == "string" and dechoText ~= "" then
      rawAnsi = dechoToAnsi(dechoText)
    end
  end
  return rawAnsi, plain
end

-- ------------------------------------------------------------------
-- Geyser Control Panel & Display-Only Status Renderer
-- ------------------------------------------------------------------
function dodBot.renderStatusPanel(status)
  local s = status or dodBot.lastStatus
  if not s then
    return
  end
  dodBot.lastStatus = s
  if type(s.last_recognised_prompt) == "string" and s.last_recognised_prompt ~= "" then
    dodBot.lastRecognisedPrompt = s.last_recognised_prompt
  end
  if s.capture_timeout_count ~= nil then
    dodBot.captureTimeoutCount = tonumber(s.capture_timeout_count) or dodBot.captureTimeoutCount
  end

  if not dodBot.ui.statusLabel then
    return
  end

  local isRunning = (s.state == "RUNNING") and not s.kill_switch
  local isStuck = (s.state == "PAUSED_STUCK")
  local stateColor = isRunning and "#22c55e" or (isStuck and "#ef4444" or "#f59e0b")
  local bannerHtml = ""
  local alertText = ""
  if type(s.alert) == "string" and s.alert ~= "" then
    alertText = s.alert
  elseif isStuck then
    alertText = (type(s.banner) == "string" and s.banner ~= "") and s.banner or ("PAUSED_STUCK: " .. tostring(s.reason or ""))
  elseif s.kill_switch then
    alertText = (type(s.banner) == "string" and s.banner ~= "") and s.banner or "KILL SWITCH ENGAGED"
  end
  if alertText ~= "" then
    local bgColor = (s.kill_switch or isStuck) and "#b91c1c" or "#d97706"
    bannerHtml = string.format(
      '<div style="background-color:%s;color:#ffffff;font-weight:bold;padding:4px 6px;margin-bottom:4px;text-align:center;">%s</div>',
      bgColor,
      htmlEscape(alertText)
    )
  end

  local hpText = string.format("%s/%s", tostring(s.hp_cur or "?"), tostring(s.hp_max or "?"))
  local resText = string.format(
    "%s/%s %s",
    tostring(s.resource_cur or "?"),
    tostring(s.resource_max or "?"),
    tostring(s.resource_type or "mana")
  )
  local mvText = string.format("%s/%s", tostring(s.mv_cur or "?"), tostring(s.mv_max or "?"))
  local isConnected = dodBot.isConnected()
  local bridgeLabel = isConnected and ("connected:" .. tostring(dodBot.transportMode))
    or (dodBot.httpConnecting and "connecting:http" or "disconnected")
  local bridgeColor = isConnected and "#86efac" or (dodBot.httpConnecting and "#fde047" or "#fca5a5")
  local reasonColor = isStuck and "#fde047" or "#e5e7eb"

  local blockedHtml = ""
  if type(s.blocked_reason) == "string" and s.blocked_reason ~= "" then
    blockedHtml = string.format(
      '<div><b>BLOCKED:</b> <span style="color:#fca5a5;">%s</span></div>',
      htmlEscape(s.blocked_reason)
    )
  end
  local recentHtml = ""
  if type(s.recent_decisions) == "table" and #s.recent_decisions > 0 then
    local parts = {}
    local startIdx = math.max(1, #s.recent_decisions - 4)
    for i = startIdx, #s.recent_decisions do
      local d = s.recent_decisions[i]
      if type(d) == "table" then
        table.insert(parts, string.format("%s", tostring(d.task or "?")))
      end
    end
    if #parts > 0 then
      recentHtml = string.format(
        '<div><b>RECENT (5):</b> %s</div>',
        htmlEscape(table.concat(parts, " -> "))
      )
    end
  end

  local modeVal = tostring(s.mode or (isRunning and "ACTIVE" or (s.state or "STOPPED")))
  local modeColor = (modeVal == "ACTIVE") and "#22c55e" or ((modeVal == "RECOVERING") and "#38bdf8" or "#f59e0b")
  local actVal = tostring(s.activity or s.task or "idle")
  local progAge = string.format("%ss", tostring(s.time_since_last_progress or 0))
  local ladderVal = string.format("L%s", tostring(s.ladder_level or 0))
  local needsVal = tostring(s.needs_summary or "none")
  local lessonVal = tostring(s.last_lesson or "none")
  local fixVal = tostring(s.last_fix or "none")
  local thinkVal = tostring(s.think_summary or "none")

  local html = table.concat({
    '<div style="font-family:Consolas,monospace;font-size:11px;color:#e5e7eb;padding:4px;">',
    bannerHtml,
    string.format(
      '<div><b>STATE:</b> <span style="color:%s;">%s</span> | <b>BRIDGE:</b> <span style="color:%s;">%s</span></div>',
      stateColor,
      htmlEscape(s.state or "STOPPED"),
      bridgeColor,
      htmlEscape(bridgeLabel)
    ),
    string.format(
      '<div><b>MODE:</b> <span style="color:%s;">%s</span> | <b>ACTIVITY:</b> %s</div>',
      modeColor,
      htmlEscape(modeVal),
      htmlEscape(actVal)
    ),
    string.format(
      '<div><b>PROGRESS AGE:</b> %s | <b>LADDER:</b> %s</div>',
      htmlEscape(progAge),
      htmlEscape(ladderVal)
    ),
    string.format('<div><b>TASK:</b> %s</div>', htmlEscape(s.task or "idle")),
    string.format('<div><b>REASON:</b> <span style="color:%s;">%s</span></div>', reasonColor, htmlEscape(s.reason or "")),
    string.format('<div><b>NEEDS:</b> %s</div>', htmlEscape(needsVal)),
    string.format('<div><b>GOAL:</b> %s</div>', htmlEscape(thinkVal)),
    blockedHtml,
    string.format('<div><b>LAST DECISION:</b> %s</div>', htmlEscape(s.last_decision or "none")),
    string.format('<div><b>LAST LESSON:</b> %s</div>', htmlEscape(lessonVal)),
    string.format('<div><b>LAST FIX:</b> %s</div>', htmlEscape(fixVal)),
    recentHtml,
    string.format('<div><b>VITALS:</b> HP %s | %s | MV %s</div>', htmlEscape(hpText), htmlEscape(resText), htmlEscape(mvText)),
    string.format('<div><b>AREA:</b> %s (%s)</div>', htmlEscape(s.area or "Unknown"), htmlEscape(s.rec_level_range or "Unknown")),
    string.format('<div><b>XP/HR:</b> %s | <b>DEATHS:</b> %s</div>', htmlEscape(tostring(s.xp_per_hour or 0)), htmlEscape(tostring(s.deaths or 0))),
    string.format('<div><b>LAST CMD:</b> %s</div>', htmlEscape(s.last_command or "none")),
    string.format('<div><b>UNKNOWN LINES (distinct):</b> %s</div>', htmlEscape(tostring(s.unknown_lines_count or 0))),
    '</div>',
  })

  pcall(function()
    dodBot.ui.statusLabel:echo(html)
  end)
end

function dodBot.initGeyserPanel()
  if type(Geyser) ~= "table" or type(Geyser.Container) ~= "table" or type(Geyser.Label) ~= "table" then
    return
  end

  pcall(function()
    if dodBot.ui.container then
      dodBot.ui.container:hide()
    end

    local panel = Geyser.Container:new({
      name = "dodBotPanel",
      x = "-340px",
      y = "12px",
      width = "326px",
      height = "445px",
    })

    local bg = Geyser.Label:new({
      name = "dodBotBg",
      x = 0,
      y = 0,
      width = "100%",
      height = "100%",
    }, panel)
    bg:setStyleSheet([[background-color: #111827; border: 1px solid #374151; border-radius: 4px;]])

    local function makeBtn(name, xPct, wPct, text, css, onClick)
      local btn = Geyser.Label:new({
        name = name,
        x = xPct,
        y = "6px",
        width = wPct,
        height = "28px",
      }, panel)
      btn:setStyleSheet(css)
      btn:echo(string.format('<center><b>%s</b></center>', text))
      btn:setClickCallback(onClick)
      return btn
    end

    dodBot.ui.startBtn = makeBtn(
      "dodBotStartBtn",
      "6px",
      "68px",
      "START",
      [[background-color: #15803d; color: #ffffff; border-radius: 3px; font-size: 11px;]],
      function()
        if type(expandAlias) == "function" then
          expandAlias("#botstart", false)
        else
          dodBot.startBot()
        end
      end
    )

    dodBot.ui.stopBtn = makeBtn(
      "dodBotStopBtn",
      "78px",
      "68px",
      "STOP",
      [[background-color: #dc2626; color: #ffffff; border-radius: 3px; font-size: 11px;]],
      function()
        if type(expandAlias) == "function" then
          expandAlias("#botstop", false)
        else
          dodBot.stopNow("#botstop_ui")
        end
      end
    )

    dodBot.ui.statusBtn = makeBtn(
      "dodBotStatusBtn",
      "150px",
      "68px",
      "STATUS",
      [[background-color: #1d4ed8; color: #ffffff; border-radius: 3px; font-size: 11px;]],
      function()
        if type(expandAlias) == "function" then
          expandAlias("#botstatus", false)
        else
          dodBot.printStatus()
        end
      end
    )

    dodBot.ui.restoreBtn = makeBtn(
      "dodBotRestoreBtn",
      "222px",
      "98px",
      "RESTORE PROMPT",
      [[background-color: #4b5563; color: #ffffff; border-radius: 3px; font-size: 10px;]],
      function()
        if type(expandAlias) == "function" then
          expandAlias("#botrestoreprompt", false)
        else
          dodBot.restorePrompt()
        end
      end
    )

    local statusLabel = Geyser.Label:new({
      name = "dodBotStatusLabel",
      x = "6px",
      y = "40px",
      width = "314px",
      height = "398px",
    }, panel)
    statusLabel:setStyleSheet([[background-color: #030717; border: 1px solid #1f2937; border-radius: 3px;]])

    dodBot.ui.container = panel
    dodBot.ui.bg = bg
    dodBot.ui.statusLabel = statusLabel
    dodBot.renderStatusPanel(dodBot.lastStatus)
  end)
end

-- ------------------------------------------------------------------
-- Socket / HTTP Local Bridge & MUD Transmission
-- ------------------------------------------------------------------
function dodBot.isConnected()
  if dodBot.transportMode == "luasocket" then
    return dodBot.sock ~= nil
  elseif dodBot.transportMode == "http" then
    return dodBot.connected == true
  end
  return false
end

function dodBot.flushHttpTxQueue()
  if dodBot.transportMode ~= "http" or not dodBot.connected then
    return false
  end
  if dodBot.httpPushInFlight or #dodBot.httpTxQueue == 0 then
    return false
  end
  if type(postHTTP) ~= "function" then
    return false
  end

  local batch = {}
  local maxBatch = 250
  local n = #dodBot.httpTxQueue
  if n <= maxBatch then
    batch = dodBot.httpTxQueue
    dodBot.httpTxQueue = {}
  else
    for i = 1, maxBatch do
      batch[i] = dodBot.httpTxQueue[i]
    end
    local rem = {}
    for i = maxBatch + 1, n do
      table.insert(rem, dodBot.httpTxQueue[i])
    end
    dodBot.httpTxQueue = rem
  end
  dodBot.httpPushInFlight = true
  dodBot._inFlightHttpBatch = batch

  local bodyTbl = {
    session_id = dodBot.httpSessionId,
    packets = batch,
  }
  if type(dodBot.httpSessionToken) == "string" and dodBot.httpSessionToken ~= "" then
    bodyTbl.session_token = dodBot.httpSessionToken
  end
  if type(dodBot.bridgeToken) == "string" and dodBot.bridgeToken ~= "" then
    bodyTbl.token = dodBot.bridgeToken
  end
  local payload = encodeJson(bodyTbl)
  local url = getHttpBaseUrl() .. "/bridge/push"
  local okPost, errPost = postHttpJson(url, payload)
  if not okPost then
    dodBot.httpPushInFlight = false
    dodBot._inFlightHttpBatch = nil
    for i = #batch, 1, -1 do
      if #dodBot.httpTxQueue < 4000 then
        table.insert(dodBot.httpTxQueue, 1, batch[i])
      end
    end
    logBot("yellow", "postHTTP failed: " .. tostring(errPost))
    return false
  end
  return true
end

function dodBot.scheduleHttpPoll(delaySec)
  if dodBot.httpPollTimerId then
    pcall(killTimer, dodBot.httpPollTimerId)
    dodBot.httpPollTimerId = nil
  end
  if dodBot.transportMode ~= "http" or not dodBot.connected then
    return
  end
  local delay = tonumber(delaySec) or 0.02
  if delay <= 0 then
    dodBot.pollHttpBridge()
    return
  end
  if type(tempTimer) == "function" then
    dodBot.httpPollTimerId = tempTimer(delay, function()
      dodBot.httpPollTimerId = nil
      dodBot.pollHttpBridge()
    end)
  end
end

function dodBot.pollHttpBridge()
  if dodBot.transportMode ~= "http" or not dodBot.connected or dodBot.httpPollInFlight then
    return
  end
  if type(getHTTP) ~= "function" then
    return
  end
  dodBot.httpPollInFlight = true
  local url = string.format(
    "%s/bridge/poll?session=%s&wait=1.0",
    getHttpBaseUrl(),
    tostring(dodBot.httpSessionId or "mudlet")
  )
  local okGet, errGet = getHttpJson(url)
  if not okGet then
    dodBot.httpPollInFlight = false
    logBot("yellow", "getHTTP poll failed: " .. tostring(errGet))
  end
end

function dodBot.sendPacket(payload)
  if dodBot.transportMode == "luasocket" then
    if not dodBot.sock then
      return false
    end
    local line = encodeJson(payload) .. "\n"
    local sent, err = dodBot.sock:send(line)
    if not sent then
      if err == "closed" or err == "broken pipe" then
        logBot("yellow", "TCP connection closed by Python brain (" .. tostring(err) .. ").")
        dodBot.disconnect()
      end
      return false
    end
    return true
  elseif dodBot.transportMode == "http" then
    if not dodBot.connected and not dodBot.httpConnecting then
      return false
    end
    if type(postHTTP) ~= "function" then
      return false
    end
    -- Priority immediate push for kill switch or prompt restore even if another batch is in flight
    local isPriority = (
      payload.type == "control"
      and (payload.action == "botstop" or payload.action == "restore_prompt" or payload.action == "ping")
    )
    if isPriority and dodBot.connected then
      local priBody = {
        session_id = dodBot.httpSessionId,
        packets = { payload },
      }
      if type(dodBot.httpSessionToken) == "string" and dodBot.httpSessionToken ~= "" then
        priBody.session_token = dodBot.httpSessionToken
      end
      if type(dodBot.bridgeToken) == "string" and dodBot.bridgeToken ~= "" then
        priBody.token = dodBot.bridgeToken
      end
      local okPri, errPri = postHttpJson(getHttpBaseUrl() .. "/bridge/push", encodeJson(priBody))
      if not okPri then
        logBot("yellow", "Priority HTTP push failed: " .. tostring(errPri))
        return false
      end
      return true
    end
    if #dodBot.httpTxQueue >= 4000 then
      table.remove(dodBot.httpTxQueue, 1)
    end
    table.insert(dodBot.httpTxQueue, payload)
    if dodBot.connected then
      dodBot.flushHttpTxQueue()
    end
    return true
  end
  return false
end

function dodBot.sendToMud(cmd, allowEmpty, expectQuit)
  if (not dodBot.enabled and not dodBot.verifyMode) or dodBot.killSwitchTripped then
    dodBot.stats.cmdsBlocked = dodBot.stats.cmdsBlocked + 1
    return false
  end
  if type(cmd) ~= "string" then
    return false
  end
  if cmd == "" and not allowEmpty then
    return false
  end
  if cmd:sub(1, 1) == "#" then
    logBot("yellow", "Blocked # command from socket: " .. cmd)
    return false
  end
  if expectQuit or cmd:lower() == "quit" then
    dodBot.intentionalQuit = true
  end
  dodBot.stats.cmdsExecuted = dodBot.stats.cmdsExecuted + 1
  send(cmd, false)
  if type(dodBot.scheduleTailPromptCheck) == "function" then
    dodBot.scheduleTailPromptCheck(0.15)
  end
  if dodBot.tailFollowupTimerId then
    pcall(killTimer, dodBot.tailFollowupTimerId)
    dodBot.tailFollowupTimerId = nil
  end
  if type(tempTimer) == "function" then
    local sentLineNum = dodBot._lastSentLineNum
    dodBot.tailFollowupTimerId = tempTimer(0.55, function()
      dodBot.tailFollowupTimerId = nil
      if dodBot.isConnected() and dodBot._lastSentLineNum == sentLineNum then
        dodBot.checkTailPrompt()
      end
    end)
  end
  return true
end

function dodBot.stopNow(reason)
  dodBot.enabled = false
  dodBot.verifyMode = false
  dodBot.killSwitchTripped = true
  dodBot.outQueue = {}
  if dodBot.mudReconnectTimerId then
    pcall(killTimer, dodBot.mudReconnectTimerId)
    dodBot.mudReconnectTimerId = nil
  end
  if dodBot.isConnected() then
    dodBot.sendPacket({
      type = "control",
      action = "botstop",
      explicit_stop = true,
      reason = reason or "#botstop",
      ts = os.time(),
    })
  end
  dodBot.lastStatus.state = "STOPPED"
  dodBot.lastStatus.kill_switch = true
  dodBot.lastStatus.banner = "KILL SWITCH ENGAGED"
  dodBot.lastStatus.reason = tostring(reason or "#botstop")
  dodBot.renderStatusPanel(dodBot.lastStatus)
  logBot("red", "KILL SWITCH ENGAGED (" .. tostring(reason or "#botstop") .. "). All bot sending HALTED.")
end

function dodBot.startBot()
  dodBot.killSwitchTripped = false
  dodBot.verifyMode = false
  dodBot.enabled = true
  dodBot.intentionalQuit = false
  if not dodBot.isConnected() and not dodBot.httpConnecting then
    dodBot.connect()
  end
  if dodBot.isConnected() then
    dodBot.sendPacket({
      type = "control",
      action = "botstart",
      ts = os.time(),
    })
  end
  dodBot.lastStatus.state = "RUNNING"
  dodBot.lastStatus.kill_switch = false
  dodBot.lastStatus.banner = ""
  dodBot.renderStatusPanel(dodBot.lastStatus)
  logBot("green", "Bot sending ENABLED. Type #botstop or click STOP at any moment to halt.")
end

function dodBot.startVerification()
  dodBot.killSwitchTripped = false
  dodBot.enabled = false
  dodBot.verifyMode = true
  dodBot.intentionalQuit = false
  if not dodBot.isConnected() and not dodBot.httpConnecting then
    dodBot.connect()
  end
  if dodBot.isConnected() then
    dodBot.sendPacket({
      type = "control",
      action = "botverify",
      ts = os.time(),
    })
  end
  dodBot.lastStatus.state = "VERIFYING"
  dodBot.lastStatus.kill_switch = false
  dodBot.lastStatus.banner = "AUTONOMOUS VERIFICATION"
  dodBot.lastStatus.reason = "Autonomous verification authorized (#botverify)"
  dodBot.renderStatusPanel(dodBot.lastStatus)
  logBot("cyan", "Autonomous verification mode ENABLED. Type #botstop or click STOP at any moment to halt.")
end

function dodBot.restorePrompt()
  if not dodBot.isConnected() and not dodBot.httpConnecting then
    if not dodBot.connect() then
      logBot("red", "Cannot restore prompt: not connected to Python brain.")
      return false
    end
  end
  dodBot.sendPacket({
    type = "control",
    action = "restore_prompt",
    ts = os.time(),
  })
  logBot("cyan", "Requested original prompt & fprompt restore from Python brain.")
  return true
end

function dodBot.printStatus()
  if dodBot.isConnected() then
    dodBot.sendPacket({
      type = "control",
      action = "botstatus",
      ts = os.time(),
    })
  end
  local s = dodBot.lastStatus or {}
  logBot("cyan", string.format(
    "Bridge=%s | State=%s | Mode=%s | Activity=%s | ProgressAge=%ss | Ladder=L%s | Task=%s (%s) | Needs=%s | Lesson=%s | LastFix=%s | HP=%s/%s | Res=%s/%s %s | Area=%s (%s) | XP/hr=%s | Deaths=%s | Unknown=%s | LastCmd=%s",
    tostring(dodBot.transportMode or "none"),
    tostring(s.state or "STOPPED"),
    tostring(s.mode or "STOPPED"),
    tostring(s.activity or "idle"),
    tostring(s.time_since_last_progress or 0),
    tostring(s.ladder_level or 0),
    tostring(s.task or "idle"),
    tostring(s.reason or ""),
    tostring(s.needs_summary or "none"),
    tostring(s.last_lesson or "none"),
    tostring(s.last_fix or "none"),
    tostring(s.hp_cur or "?"),
    tostring(s.hp_max or "?"),
    tostring(s.resource_cur or "?"),
    tostring(s.resource_max or "?"),
    tostring(s.resource_type or "m"),
    tostring(s.area or "Unknown"),
    tostring(s.rec_level_range or "Unknown"),
    tostring(s.xp_per_hour or 0),
    tostring(s.deaths or 0),
    tostring(s.unknown_lines_count or 0),
    tostring(s.last_command or "none")
  ))
end

function dodBot.printWhy()
  if dodBot.isConnected() then
    dodBot.sendPacket({
      type = "control",
      action = "botwhy",
      ts = os.time(),
    })
  else
    local s = dodBot.lastStatus or {}
    logBot("cyan", string.format(
      "Offline cache | Mode=%s | Activity=%s | Ladder=L%s | Needs=%s | LastDecision=%s | LastLesson=%s | LastFix=%s",
      tostring(s.mode or "STOPPED"),
      tostring(s.activity or "idle"),
      tostring(s.ladder_level or 0),
      tostring(s.needs_summary or "none"),
      tostring(s.last_decision or "none"),
      tostring(s.last_lesson or "none"),
      tostring(s.last_fix or "none")
    ))
  end
end

function dodBot.disconnect(skipRemoteNotify)
  if dodBot.pollTimerId then
    pcall(killTimer, dodBot.pollTimerId)
    dodBot.pollTimerId = nil
  end
  if dodBot.luaSocketHeartbeatTimerId then
    pcall(killTimer, dodBot.luaSocketHeartbeatTimerId)
    dodBot.luaSocketHeartbeatTimerId = nil
  end
  if dodBot.httpPollTimerId then
    pcall(killTimer, dodBot.httpPollTimerId)
    dodBot.httpPollTimerId = nil
  end
  if dodBot.httpConnectTimerId then
    pcall(killTimer, dodBot.httpConnectTimerId)
    dodBot.httpConnectTimerId = nil
  end
  if dodBot.httpReconnectTimerId then
    pcall(killTimer, dodBot.httpReconnectTimerId)
    dodBot.httpReconnectTimerId = nil
  end
  if dodBot.tailPromptTimerId then
    pcall(killTimer, dodBot.tailPromptTimerId)
    dodBot.tailPromptTimerId = nil
  end
  if dodBot.tailFollowupTimerId then
    pcall(killTimer, dodBot.tailFollowupTimerId)
    dodBot.tailFollowupTimerId = nil
  end
  if dodBot.sock then
    pcall(function() dodBot.sock:close() end)
    dodBot.sock = nil
  end
  if dodBot.transportMode == "http" and dodBot.connected and not skipRemoteNotify and type(postHTTP) == "function" then
    local discBody = { session_id = dodBot.httpSessionId }
    if type(dodBot.httpSessionToken) == "string" and dodBot.httpSessionToken ~= "" then
      discBody.session_token = dodBot.httpSessionToken
    end
    if type(dodBot.bridgeToken) == "string" and dodBot.bridgeToken ~= "" then
      discBody.token = dodBot.bridgeToken
    end
    postHttpJson(getHttpBaseUrl() .. "/bridge/disconnect", encodeJson(discBody))
  end
  dodBot.connected = false
  dodBot.verifyMode = false
  dodBot.httpConnecting = false
  dodBot.httpPushInFlight = false
  dodBot.httpPollInFlight = false
  dodBot.httpConsecutiveErrors = 0
  dodBot.httpTxQueue = {}
  dodBot._inFlightHttpBatch = nil
  dodBot.httpSessionId = nil
  dodBot.httpSessionToken = nil
  dodBot.transportMode = "none"
  dodBot.rxBuffer = ""
  dodBot.renderStatusPanel(dodBot.lastStatus)
end

function dodBot.disconnectBridge()
  dodBot.stopNow("#botdisconnect")
  dodBot.disconnect(false)
  logBot("yellow", "Disconnected Mudlet bridge safely (#botdisconnect). Run #botconnect to reconnect.")
end

function dodBot.scheduleBridgeReconnect(delaySec)
  if dodBot.httpReconnectTimerId then
    pcall(killTimer, dodBot.httpReconnectTimerId)
    dodBot.httpReconnectTimerId = nil
  end
  if type(tempTimer) ~= "function" then
    return
  end
  local delay = tonumber(delaySec) or 1.5
  dodBot.httpReconnectTimerId = tempTimer(delay, function()
    dodBot.httpReconnectTimerId = nil
    if not dodBot.isConnected() and not dodBot.httpConnecting and not dodBot.killSwitchTripped then
      dodBot.connect()
    end
  end)
end

function dodBot.onMudDisconnected()
  if dodBot.intentionalQuit then
    dodBot.intentionalQuit = false
    dodBot.mudReconnectAttempts = 0
    if dodBot.isConnected() then
      dodBot.sendPacket({
        type = "mud_event",
        event = "disconnected",
        intentional = true,
        ts = os.time(),
      })
    end
    logBot("cyan", "MUD connection closed cleanly after quit. Auto-reconnect suppressed.")
    return
  end

  if dodBot.isConnected() then
    dodBot.sendPacket({
      type = "mud_event",
      event = "unexpected_disconnect",
      attempt = dodBot.mudReconnectAttempts + 1,
      ts = os.time(),
    })
  end

  if dodBot.killSwitchTripped or not dodBot.enabled then
    return
  end

  if dodBot.mudReconnectAttempts >= dodBot.maxMudReconnects then
    if dodBot.isConnected() then
      dodBot.sendPacket({
        type = "mud_event",
        event = "reconnect_exhausted",
        attempts = dodBot.mudReconnectAttempts,
        reason = "max_reconnect_attempts_exceeded",
        ts = os.time(),
      })
    end
    dodBot.stopNow("max_reconnect_attempts_exceeded")
    return
  end

  dodBot.mudReconnectAttempts = dodBot.mudReconnectAttempts + 1
  local backoffSec = math.pow(2, dodBot.mudReconnectAttempts)
  logBot("yellow", string.format(
    "Unexpected MUD disconnect; scheduling reconnect() #%d/%d in %ds...",
    dodBot.mudReconnectAttempts,
    dodBot.maxMudReconnects,
    backoffSec
  ))
  dodBot.mudReconnectTimerId = tempTimer(backoffSec, function()
    dodBot.mudReconnectTimerId = nil
    if not dodBot.killSwitchTripped and dodBot.enabled and type(reconnect) == "function" then
      reconnect()
    end
  end)
end

function dodBot.onMudConnected()
  dodBot.mudReconnectAttempts = 0
  if dodBot.mudReconnectTimerId then
    pcall(killTimer, dodBot.mudReconnectTimerId)
    dodBot.mudReconnectTimerId = nil
  end
  if dodBot.isConnected() then
    dodBot.sendPacket({
      type = "mud_event",
      event = "reconnected",
      ts = os.time(),
    })
  end
  logBot("green", "MUD connection established; notified Python brain.")
end

local function ensureMapEnvs()
  if dodBot._envsInitialized then
    return
  end
  dodBot._envsInitialized = true
  if type(setCustomEnvColor) == "function" then
    pcall(setCustomEnvColor, 258, 71, 85, 105, 255)   -- normal explored: slate
    pcall(setCustomEnvColor, 260, 220, 38, 38, 255)   -- danger: red
    pcall(setCustomEnvColor, 261, 192, 38, 211, 255)  -- secret/hidden: magenta
  end
end

local function isBotOwnedRoom(vnum)
  if type(getRoomUserData) ~= "function" then
    return false
  end
  local ok, val = pcall(getRoomUserData, vnum, "dod_bot_created")
  return ok and val == "1"
end

local function ensureAreaId(areaName)
  if type(areaName) ~= "string" or areaName == "" then
    return nil
  end
  local tbl = type(getAreaTable) == "function" and getAreaTable() or {}
  local areaId = tbl[areaName]
  if not areaId and type(addAreaName) == "function" then
    areaId = addAreaName(areaName)
  end
  return areaId
end

local DIR_COORD_DELTAS = {
  north = { 0, 1, 0 }, n = { 0, 1, 0 },
  south = { 0, -1, 0 }, s = { 0, -1, 0 },
  east = { 1, 0, 0 }, e = { 1, 0, 0 },
  west = { -1, 0, 0 }, w = { -1, 0, 0 },
  northeast = { 1, 1, 0 }, ne = { 1, 1, 0 },
  northwest = { -1, 1, 0 }, nw = { -1, 1, 0 },
  southeast = { 1, -1, 0 }, se = { 1, -1, 0 },
  southwest = { -1, -1, 0 }, sw = { -1, -1, 0 },
  up = { 0, 0, 1 }, u = { 0, 0, 1 },
  down = { 0, 0, -1 }, d = { 0, 0, -1 },
}

local function readRoomCoords(vnum)
  if dodBot.roomCoords and dodBot.roomCoords[vnum] then
    local c = dodBot.roomCoords[vnum]
    return c[1], c[2], c[3]
  end
  if type(getRoomCoordinates) == "function" then
    local ok, x, y, z = pcall(getRoomCoordinates, vnum)
    if ok and type(x) == "number" and type(y) == "number" then
      return x, y, tonumber(z) or 0
    end
  end
  return nil, nil, nil
end

local function assignRoomCoords(vnum, x, y, z, isAutoDefault)
  dodBot.roomCoords = dodBot.roomCoords or {}
  dodBot._needsDirectionalCoord = dodBot._needsDirectionalCoord or {}
  dodBot.roomCoords[vnum] = { x, y, z }
  dodBot._needsDirectionalCoord[vnum] = isAutoDefault and true or false
  if type(setRoomCoordinates) == "function" then
    pcall(setRoomCoordinates, vnum, x, y, z)
  end
end

function dodBot.collectExistingRoomsSnapshot()
  local snap = {}
  if type(getRooms) ~= "function" then
    return snap
  end
  local ok, roomsTbl = pcall(getRooms)
  if not ok or type(roomsTbl) ~= "table" then
    return snap
  end
  for id, name in pairs(roomsTbl) do
    local vnum = tonumber(id)
    if vnum then
      snap[tostring(vnum)] = {
        title = tostring(name or ""),
        bot_created = isBotOwnedRoom(vnum),
      }
    end
  end
  return snap
end

function dodBot.computeSnapshotSignature(snap)
  if type(snap) ~= "table" then
    return "0:0", 0
  end
  local keys = {}
  for k, _ in pairs(snap) do
    table.insert(keys, tostring(k))
  end
  table.sort(keys)
  local hash = 5381
  for _, k in ipairs(keys) do
    local meta = snap[k]
    local entry = k .. ":" .. tostring(meta and meta.title or "") .. ":" .. ((meta and meta.bot_created) and "1" or "0")
    for i = 1, #entry do
      hash = (hash * 33 + string.byte(entry, i)) % 2147483647
    end
  end
  return string.format("%d:%d", #keys, hash), #keys
end

function dodBot.buildHelloMapFields()
  local snap = dodBot.collectExistingRoomsSnapshot()
  local sig, count = dodBot.computeSnapshotSignature(snap)
  if dodBot._lastSentSnapshotSig ~= nil and dodBot._lastSentSnapshotSig == sig then
    return nil, sig, count
  end
  dodBot._lastSentSnapshotSig = sig
  return snap, sig, count
end

function dodBot.applyMapOp(op)
  if type(op) ~= "table" then
    return
  end
  local kind = op.op or "add_room"
  ensureMapEnvs()

  if kind == "flag_title_change" then
    local vnum = tonumber(op.vnum)
    logBot("yellow", string.format(
      "MAP TITLE FLAG vnum #%s: existing='%s' vs new='%s' (not overwriting).",
      tostring(vnum or "?"),
      tostring(op.old_title or ""),
      tostring(op.new_title or "")
    ))
    return
  end

  if kind == "center_view" then
    local vnum = tonumber(op.vnum)
    if vnum and type(roomExists) == "function" and roomExists(vnum) and type(centerview) == "function" then
      pcall(centerview, vnum)
    end
    return
  end

  if kind == "set_exit" then
    local fromVnum = tonumber(op.from_vnum)
    local toVnum = tonumber(op.to_vnum)
    local dir = tostring(op.direction or "")
    if not fromVnum or not toVnum or dir == "" or type(setExit) ~= "function" then
      return
    end
    -- Never overwrite exits on a room the bot did not create
    if type(roomExists) == "function" and roomExists(fromVnum) and not isBotOwnedRoom(fromVnum) then
      return
    end
    local delta = DIR_COORD_DELTAS[dir:lower()]
    local fx, fy, fz = readRoomCoords(fromVnum)
    if fx == nil and isBotOwnedRoom(fromVnum) then
      fx, fy, fz = 0, 0, 0
      assignRoomCoords(fromVnum, fx, fy, fz, true)
    end
    local createdTo = false
    if type(roomExists) == "function" and not roomExists(toVnum) and type(addRoom) == "function" then
      addRoom(toVnum)
      createdTo = true
      if type(setRoomUserData) == "function" then
        pcall(setRoomUserData, toVnum, "dod_bot_created", "1")
      end
    end
    if delta then
      if createdTo then
        if fx ~= nil then
          assignRoomCoords(toVnum, fx + delta[1], fy + delta[2], fz + delta[3], false)
        else
          assignRoomCoords(toVnum, 0, 0, 0, true)
        end
      elseif isBotOwnedRoom(toVnum) and fx ~= nil then
        local tx, _, _ = readRoomCoords(toVnum)
        if tx == nil or (dodBot._needsDirectionalCoord and dodBot._needsDirectionalCoord[toVnum]) then
          assignRoomCoords(toVnum, fx + delta[1], fy + delta[2], fz + delta[3], false)
        end
      elseif isBotOwnedRoom(fromVnum) and dodBot._needsDirectionalCoord and dodBot._needsDirectionalCoord[fromVnum] then
        local tx, ty, tz = readRoomCoords(toVnum)
        if tx ~= nil and not dodBot._needsDirectionalCoord[toVnum] then
          assignRoomCoords(fromVnum, tx - delta[1], ty - delta[2], tz - delta[3], false)
        end
      end
    elseif createdTo then
      assignRoomCoords(toVnum, 0, 0, 0, true)
    end
    pcall(setExit, fromVnum, toVnum, dir)
    if op.is_secret and type(setExitStub) == "function" and type(setRoomChar) == "function" then
      pcall(setRoomChar, fromVnum, "S")
    end
    return
  end

  if kind == "add_room" or kind == "update_room" then
    local vnum = tonumber(op.vnum)
    if not vnum or type(addRoom) ~= "function" then
      return
    end
    pcall(function()
      if roomExists(vnum) then
        -- Never overwrite or delete a pre-existing user room
        if not isBotOwnedRoom(vnum) then
          local curName = type(getRoomName) == "function" and getRoomName(vnum) or ""
          if type(op.title) == "string" and op.title ~= "" and curName ~= op.title then
            logBot("yellow", string.format(
              "MAP CONFLICT vnum #%d already exists in Mudlet ('%s' vs '%s'); keeping existing room untouched.",
              vnum, tostring(curName), op.title
            ))
          end
          return
        end
        -- Bot-owned room: flag if vnum title changed instead of overwriting name
        local curName = type(getRoomName) == "function" and getRoomName(vnum) or ""
        if type(op.title) == "string" and op.title ~= "" and curName ~= "" and curName ~= op.title then
          logBot("yellow", string.format(
            "MAP TITLE FLAG vnum #%d changed from '%s' to '%s'; keeping existing title.",
            vnum, tostring(curName), op.title
          ))
          return
        end
        if op.x ~= nil and op.y ~= nil then
          assignRoomCoords(vnum, tonumber(op.x), tonumber(op.y), tonumber(op.z) or 0, false)
        end
      else
        addRoom(vnum)
        if type(setRoomUserData) == "function" then
          setRoomUserData(vnum, "dod_bot_created", "1")
        end
        if type(op.title) == "string" and op.title ~= "" and type(setRoomName) == "function" then
          setRoomName(vnum, op.title)
        end
        if op.x ~= nil and op.y ~= nil then
          assignRoomCoords(vnum, tonumber(op.x), tonumber(op.y), tonumber(op.z) or 0, false)
        else
          local cx, _, _ = readRoomCoords(vnum)
          if cx == nil then
            assignRoomCoords(vnum, 0, 0, 0, true)
          end
        end
      end

      if type(op.area) == "string" and op.area ~= "" and type(setRoomArea) == "function" then
        local areaId = ensureAreaId(op.area)
        if areaId then
          setRoomArea(vnum, areaId)
        end
      end

      local envId = tonumber(op.env_id) or (op.is_dangerous and 260) or (op.has_secret and 261) or 258
      if type(setRoomEnv) == "function" then
        setRoomEnv(vnum, envId)
      end

      if type(op.unexplored_exits) == "table" and type(setExitStub) == "function" then
        for _, dir in ipairs(op.unexplored_exits) do
          pcall(setExitStub, vnum, tostring(dir), true)
        end
      end

      if op.has_secret and type(setRoomChar) == "function" then
        pcall(setRoomChar, vnum, "S")
      elseif op.is_dangerous and type(setRoomChar) == "function" then
        pcall(setRoomChar, vnum, "!")
      end
    end)
  end
end

function dodBot.applyMapBatch(msg)
  if type(msg) ~= "table" or type(msg.ops) ~= "table" then
    return
  end
  for _, op in ipairs(msg.ops) do
    dodBot.applyMapOp(op)
  end
end

function dodBot.mirrorRoom(msg)
  dodBot.applyMapOp({
    op = "add_room",
    vnum = msg.vnum,
    title = msg.title,
    area = msg.area,
    x = msg.x,
    y = msg.y,
    z = msg.z,
    is_dangerous = msg.is_dangerous,
    has_secret = msg.has_secret,
    env_id = msg.env_id,
    unexplored_exits = msg.unexplored_exits,
  })
  if type(msg.exits) == "table" then
    for dir, toVnum in pairs(msg.exits) do
      dodBot.applyMapOp({
        op = "set_exit",
        from_vnum = msg.vnum,
        direction = dir,
        to_vnum = toVnum,
      })
    end
  end
  dodBot.applyMapOp({ op = "center_view", vnum = msg.vnum })
end

function dodBot.processInboundMessage(msg)
  if type(msg) ~= "table" then
    return
  end
  dodBot.lastBrainRxTs = os.time()
  if msg.type == "error" then
    local errCode = tostring(msg.error or "unknown_bridge_error")
    if errCode == "unauthorized" then
      logBot("red", "Bridge authentication failed (unauthorized). Check DOD_BRIDGE_TOKEN.")
      dodBot.enabled = false
      dodBot.disconnect(true)
    else
      logBot("yellow", "Bridge error from Python brain: " .. errCode)
    end
  elseif msg.type == "status" or msg.action == "status" then
    dodBot.renderStatusPanel(msg)
  elseif msg.type == "why" or msg.action == "botwhy" then
    if type(msg.summary) == "string" and msg.summary ~= "" then
      logBot("cyan", msg.summary)
    else
      logBot("cyan", string.format(
        "MODE=%s | activity=%s | ladder=L%s | lesson=%s",
        tostring(msg.mode or "?"),
        tostring(msg.activity or "?"),
        tostring(msg.ladder_level or 0),
        tostring(msg.last_lesson or "none")
      ))
    end
  elseif msg.type == "map" or msg.action == "map_batch" then
    dodBot.applyMapBatch(msg)
  elseif msg.action == "request_map_snapshot" then
    local snap = dodBot.collectExistingRoomsSnapshot()
    local sig, count = dodBot.computeSnapshotSignature(snap)
    dodBot._lastSentSnapshotSig = sig
    dodBot.sendPacket({
      type = "map_sync",
      existing_mudlet_rooms = snap,
      existing_mudlet_rooms_hash = sig,
      existing_mudlet_rooms_count = count,
      ts = os.time(),
    })
  elseif msg.action == "ping" then
    dodBot.sendPacket({ type = "control", action = "pong", ts = os.time() })
  elseif msg.action == "pong" then
    if dodBot._pendingPingCheck then
      dodBot._pendingPingCheck = false
      logBot("green", string.format(
        "BRIDGE CHECK OK: Python brain answered ping/pong via %s.",
        tostring(dodBot.transportMode)
      ))
    end
  elseif msg.action == "verify_mode" then
    if msg.active == true and not dodBot.killSwitchTripped then
      dodBot.verifyMode = true
      dodBot.lastStatus.state = "VERIFYING"
      dodBot.lastStatus.kill_switch = false
      dodBot.lastStatus.banner = "AUTONOMOUS VERIFICATION"
      dodBot.renderStatusPanel(dodBot.lastStatus)
      logBot("cyan", "Python brain started autonomous verification (#botstop halts immediately).")
    else
      dodBot.verifyMode = false
      if not dodBot.enabled then
        dodBot.lastStatus.state = "STOPPED"
        dodBot.lastStatus.kill_switch = true
        dodBot.lastStatus.banner = "KILL SWITCH ENGAGED"
      end
      dodBot.renderStatusPanel(dodBot.lastStatus)
    end
  elseif msg.action == "halt" then
    dodBot.stopNow("python_halt")
  elseif msg.action == "map_room" then
    dodBot.mirrorRoom(msg)
  elseif type(msg.cmd) == "string" then
    dodBot.sendToMud(msg.cmd, msg.allow_empty == true, msg.expect_quit == true)
  end
end

local function processHttpOutboundResponse(body)
  local resp = decodeJson(body)
  if type(resp) ~= "table" then
    return nil
  end
  if type(resp.outbound) == "table" then
    for _, msg in ipairs(resp.outbound) do
      dodBot.processInboundMessage(msg)
    end
  end
  return resp
end

local function extractHttpCallbackArgs(eventName, a, b, c)
  local candidates
  if a == eventName then
    candidates = { b, c }
  else
    candidates = { a, b }
  end
  local base = getHttpBaseUrl()
  local first = candidates[1]
  local second = candidates[2]
  if type(first) == "string" and first:find(base, 1, true) == 1 then
    return first, second
  end
  if type(second) == "string" and second:find(base, 1, true) == 1 then
    return second, first
  end
  if type(first) == "string" and first:find("^https?://") then
    return first, second
  end
  if type(second) == "string" and second:find("^https?://") then
    return second, first
  end
  return first, second
end

function dodBot.onHttpPostDone(a, b, c)
  local url, body = extractHttpCallbackArgs("sysPostHttpDone", a, b, c)
  local base = getHttpBaseUrl()
  if type(url) ~= "string" or url:find(base, 1, true) ~= 1 then
    return
  end

  if url:find("/bridge/connect", 1, true) then
    if dodBot.httpConnectTimerId then
      pcall(killTimer, dodBot.httpConnectTimerId)
      dodBot.httpConnectTimerId = nil
    end
    local resp = processHttpOutboundResponse(body)
    if resp and resp.ok then
      if type(resp.session_id) == "string" and resp.session_id ~= "" then
        dodBot.httpSessionId = resp.session_id
      end
      if type(resp.session_token) == "string" and resp.session_token ~= "" then
        dodBot.httpSessionToken = resp.session_token
      end
      dodBot.httpConnecting = false
      dodBot.connected = true
      dodBot.transportMode = "http"
      dodBot.httpConsecutiveErrors = 0
      if dodBot.killSwitchTripped or not dodBot.enabled then
        dodBot.lastStatus.reason = dodBot.killSwitchTripped
          and (dodBot.lastStatus.reason or "#botstop")
          or "Connected via Mudlet HTTP bridge (waiting for #botstart)"
      end
      dodBot.renderStatusPanel(dodBot.lastStatus)
      logBot("green", string.format(
        "Connected to Python brain at %s (transport: Mudlet HTTP bridge)",
        base
      ))
      if dodBot.killSwitchTripped or (not dodBot.enabled and not dodBot.verifyMode) then
        dodBot.sendPacket({
          type = "control",
          action = "botstop",
          explicit_stop = (dodBot.killSwitchTripped == true),
          reason = (dodBot.lastStatus and dodBot.lastStatus.reason) or "#botstop",
          ts = os.time(),
        })
      elseif dodBot.enabled then
        dodBot.sendPacket({
          type = "control",
          action = "botstart",
          ts = os.time(),
        })
      end
      dodBot.flushHttpTxQueue()
      dodBot.scheduleHttpPoll(0)
    else
      dodBot.httpConnecting = false
      dodBot.connected = false
      dodBot.transportMode = "none"
      dodBot.httpSessionId = nil
      dodBot.httpSessionToken = nil
      if resp and resp.error == "unauthorized" then
        dodBot.enabled = false
        logBot("red", "HTTP bridge rejected authentication (unauthorized). Check DOD_BRIDGE_TOKEN.")
      else
        logBot("red", "HTTP bridge handshake returned invalid response from " .. url)
      end
      dodBot.renderStatusPanel(dodBot.lastStatus)
    end
  elseif url:find("/bridge/push", 1, true) then
    if dodBot.transportMode ~= "http" or not dodBot.connected then
      dodBot.httpPushInFlight = false
      dodBot._inFlightHttpBatch = nil
      return
    end
    local failedBatch = dodBot._inFlightHttpBatch
    dodBot._inFlightHttpBatch = nil
    dodBot.httpPushInFlight = false
    local resp = processHttpOutboundResponse(body)
    if not resp or resp.ok == false then
      if resp and resp.error == "unauthorized" then
        dodBot.enabled = false
        logBot("red", "HTTP push rejected (unauthorized). Check DOD_BRIDGE_TOKEN.")
        dodBot.disconnect(true)
        return
      elseif resp and resp.stale_session then
        local retry = dodBot.enabled and not dodBot.killSwitchTripped
        logBot("yellow", "HTTP bridge session expired or superseded during push; disconnecting.")
        dodBot.disconnect(true)
        if retry then
          dodBot.scheduleBridgeReconnect(1.0)
        end
        return
      end
      if type(failedBatch) == "table" then
        for i = #failedBatch, 1, -1 do
          if #dodBot.httpTxQueue < 4000 then
            table.insert(dodBot.httpTxQueue, 1, failedBatch[i])
          end
        end
      end
      dodBot.httpConsecutiveErrors = (dodBot.httpConsecutiveErrors or 0) + 1
      if dodBot.httpConsecutiveErrors >= 3 then
        logBot("yellow", "HTTP bridge push failed repeatedly; disconnecting.")
        dodBot.disconnect(true)
      end
      return
    end
    dodBot.httpConsecutiveErrors = 0
    dodBot.flushHttpTxQueue()
  end
end

function dodBot.onHttpPostError(a, b, c, d)
  local url, err = extractHttpCallbackArgs("sysPostHttpError", a, b, c)
  local base = getHttpBaseUrl()
  if type(url) ~= "string" or url:find(base, 1, true) ~= 1 then
    return
  end

  if url:find("/bridge/connect", 1, true) then
    if dodBot.httpConnectTimerId then
      pcall(killTimer, dodBot.httpConnectTimerId)
      dodBot.httpConnectTimerId = nil
    end
    dodBot.httpConnecting = false
    dodBot.connected = false
    dodBot.transportMode = "none"
    dodBot.enabled = false
    dodBot.renderStatusPanel(dodBot.lastStatus)
    logBot("red", string.format(
      "Could not connect to Python brain at %s (%s). Start it with: python -m dod_bot_pkg.brain",
      base,
      tostring(err)
    ))
  elseif url:find("/bridge/push", 1, true) then
    local failedBatch = dodBot._inFlightHttpBatch
    dodBot._inFlightHttpBatch = nil
    dodBot.httpPushInFlight = false
    if dodBot.transportMode ~= "http" or not dodBot.connected then
      return
    end
    if type(failedBatch) == "table" then
      for i = #failedBatch, 1, -1 do
        if #dodBot.httpTxQueue < 4000 then
          table.insert(dodBot.httpTxQueue, 1, failedBatch[i])
        end
      end
    end
    dodBot.httpConsecutiveErrors = (dodBot.httpConsecutiveErrors or 0) + 1
    if dodBot.httpConsecutiveErrors >= 3 then
      logBot("yellow", "Lost HTTP bridge connection to Python brain (" .. tostring(err) .. ").")
      dodBot.disconnect(true)
    end
  end
end

function dodBot.onHttpGetDone(a, b, c)
  local url, body = extractHttpCallbackArgs("sysGetHttpDone", a, b, c)
  local base = getHttpBaseUrl()
  if type(url) ~= "string" or url:find(base, 1, true) ~= 1 then
    return
  end

  if url:find("/bridge/health", 1, true) then
    local resp = decodeJson(body)
    if resp and resp.ok then
      logBot("green", string.format(
        "BRIDGE CHECK OK: Python brain reachable at %s (local_transport=%s, server_mode=%s, connected=%s, auth_required=%s, kill_switch=%s)",
        base,
        tostring(dodBot.transportMode),
        tostring(resp.transport_mode),
        tostring(resp.connected),
        tostring(resp.auth_required),
        tostring(resp.kill_switch)
      ))
    else
      logBot("red", "BRIDGE CHECK FAILED: Unexpected /bridge/health reply: " .. tostring(body))
    end
  elseif url:find("/bridge/poll", 1, true) then
    dodBot.httpPollInFlight = false
    if dodBot.transportMode ~= "http" or not dodBot.connected then
      return
    end
    local resp = processHttpOutboundResponse(body)
    if not resp or resp.ok == false then
      if resp and resp.error == "unauthorized" then
        dodBot.enabled = false
        logBot("red", "HTTP poll rejected (unauthorized). Check DOD_BRIDGE_TOKEN.")
        dodBot.disconnect(true)
        return
      end
      dodBot.httpConsecutiveErrors = (dodBot.httpConsecutiveErrors or 0) + 1
      if dodBot.httpConsecutiveErrors >= 3 then
        logBot("yellow", "Python brain HTTP poll returned repeated errors; disconnecting.")
        dodBot.disconnect(true)
      else
        dodBot.scheduleHttpPoll(0.5)
      end
      return
    end
    if resp.stale_session == true or resp.connected == false then
      local shouldRetry = dodBot.enabled and not dodBot.killSwitchTripped
      logBot("yellow", "HTTP bridge session expired or superseded; disconnecting.")
      dodBot.disconnect(true)
      if shouldRetry then
        dodBot.scheduleBridgeReconnect(1.0)
      end
      return
    end
    dodBot.httpConsecutiveErrors = 0
    dodBot.scheduleHttpPoll(0.02)
  end
end

function dodBot.onHttpGetError(a, b, c, d)
  local url, err = extractHttpCallbackArgs("sysGetHttpError", a, b, c)
  local base = getHttpBaseUrl()
  if type(url) ~= "string" or url:find(base, 1, true) ~= 1 then
    return
  end

  if url:find("/bridge/health", 1, true) then
    logBot("red", string.format(
      "BRIDGE CHECK FAILED: Python brain not reachable at %s (%s). Start it with: python -m dod_bot_pkg.brain",
      base,
      tostring(err)
    ))
  elseif url:find("/bridge/poll", 1, true) then
    dodBot.httpPollInFlight = false
    if dodBot.transportMode ~= "http" or not dodBot.connected then
      return
    end
    dodBot.httpConsecutiveErrors = (dodBot.httpConsecutiveErrors or 0) + 1
    if dodBot.httpConsecutiveErrors >= 3 then
      logBot("yellow", "Python brain HTTP bridge timed out (" .. tostring(err) .. "). Disconnecting.")
      dodBot.disconnect(true)
    else
      dodBot.scheduleHttpPoll(0.5)
    end
  end
end

function dodBot.pollSocket()
  if not dodBot.sock then
    return
  end
  while true do
    local chunk, err, partial = dodBot.sock:receive(4096)
    local data = chunk or partial
    if data and #data > 0 then
      dodBot.rxBuffer = dodBot.rxBuffer .. data
      while true do
        local nl = dodBot.rxBuffer:find("\n", 1, true)
        if not nl then
          break
        end
        local line = dodBot.rxBuffer:sub(1, nl - 1):gsub("\r$", "")
        dodBot.rxBuffer = dodBot.rxBuffer:sub(nl + 1)
        if line ~= "" then
          local msg = decodeJson(line)
          if msg then
            dodBot.processInboundMessage(msg)
          end
        end
      end
    end
    if err == "closed" then
      logBot("yellow", "Python brain closed socket.")
      dodBot.disconnect()
      return
    elseif err == "timeout" or not chunk then
      return
    end
  end
end

function dodBot.connectHttp()
  if type(postHTTP) ~= "function" or type(getHTTP) ~= "function" then
    logBot("red", "Mudlet built-in HTTP functions (postHTTP/getHTTP) are unavailable; cannot connect without LuaSocket.")
    return false
  end

  dodBot._httpSessionSeq = (dodBot._httpSessionSeq or 0) + 1
  dodBot.httpSessionId = string.format("mudlet-%d-%d-%d", os.time(), dodBot._httpSessionSeq, math.random(100000, 999999))
  dodBot.httpSessionToken = nil
  dodBot.transportMode = "http"
  dodBot.connected = false
  dodBot.httpConnecting = true
  dodBot.httpPushInFlight = false
  dodBot.httpPollInFlight = false
  dodBot.httpConsecutiveErrors = 0
  dodBot.httpTxQueue = {}
  dodBot._inFlightHttpBatch = nil

  local snap, snapSig, snapCount = dodBot.buildHelloMapFields()
  local helloTbl = {
    type = "hello",
    session_id = dodBot.httpSessionId,
    transport = "mudlet_http",
    client = "Mudlet 5.0.2",
    bridge_version = "2.1",
    supports_verify_mode = true,
    enabled = dodBot.enabled,
    verify_mode = dodBot.verifyMode,
    kill_switch = dodBot.killSwitchTripped,
    existing_mudlet_rooms = snap,
    existing_mudlet_rooms_hash = snapSig,
    existing_mudlet_rooms_count = snapCount,
    ts = os.time(),
  }
  if type(dodBot.bridgeToken) == "string" and dodBot.bridgeToken ~= "" then
    helloTbl.token = dodBot.bridgeToken
  end
  local hello = encodeJson(helloTbl)
  local url = getHttpBaseUrl() .. "/bridge/connect"
  local okPost, errPost = postHttpJson(url, hello)
  if not okPost then
    dodBot.httpConnecting = false
    dodBot.transportMode = "none"
    logBot("red", "Failed to start Mudlet HTTP bridge to " .. url .. ": " .. tostring(errPost))
    return false
  end
  if dodBot.httpConnectTimerId then
    pcall(killTimer, dodBot.httpConnectTimerId)
    dodBot.httpConnectTimerId = nil
  end
  if type(tempTimer) == "function" then
    dodBot.httpConnectTimerId = tempTimer(5.0, function()
      dodBot.httpConnectTimerId = nil
      if dodBot.httpConnecting and not dodBot.connected then
        dodBot.httpConnecting = false
        dodBot.transportMode = "none"
        dodBot.renderStatusPanel(dodBot.lastStatus)
        logBot("red", string.format(
          "Timed out connecting to Python brain at %s. Ensure 'python -m dod_bot_pkg.brain' is running, then run #botcheck.",
          getHttpBaseUrl()
        ))
      end
    end)
  end
  logBot("cyan", string.format("Connecting to Python brain via Mudlet HTTP fallback (%s)...", url))
  return true
end

function dodBot.connect()
  dodBot.disconnect()
  local diag = dodBot.diagnoseLuaSocket()

  if diag.ok and diag.socket then
    local tcp, err = diag.socket.tcp()
    if not tcp then
      logBot("yellow", "LuaSocket TCP create failed (" .. tostring(err) .. "); trying HTTP fallback...")
      if not dodBot.disableHttpFallback then
        return dodBot.connectHttp()
      end
      return false
    end
    tcp:settimeout(2)
    local ok, connErr = tcp:connect(dodBot.host, dodBot.port)
    if not ok then
      pcall(function() tcp:close() end)
      logBot("yellow", string.format(
        "Could not connect to Python brain at %s:%d (%s). Ensure 'python -m dod_bot_pkg.brain' is running.",
        dodBot.host,
        dodBot.port,
        tostring(connErr)
      ))
      return false
    end

    tcp:settimeout(0)
    dodBot.sock = tcp
    dodBot.transportMode = "luasocket"
    dodBot.connected = true
    dodBot.lastBrainRxTs = os.time()
    dodBot.rxBuffer = ""

    local snap, snapSig, snapCount = dodBot.buildHelloMapFields()
    local helloPkt = {
      type = "hello",
      transport = "luasocket",
      client = "Mudlet 5.0.2",
      bridge_version = "2.1",
      supports_verify_mode = true,
      enabled = dodBot.enabled,
      verify_mode = dodBot.verifyMode,
      kill_switch = dodBot.killSwitchTripped,
      existing_mudlet_rooms = snap,
      existing_mudlet_rooms_hash = snapSig,
      existing_mudlet_rooms_count = snapCount,
      ts = os.time(),
    }
    if type(dodBot.bridgeToken) == "string" and dodBot.bridgeToken ~= "" then
      helloPkt.token = dodBot.bridgeToken
    end
    dodBot.sendPacket(helloPkt)

    dodBot.pollTimerId = tempTimer(0.02, function()
      dodBot.pollSocket()
      if dodBot.sock then
        dodBot.pollTimerId = tempTimer(0.02, dodBot._pollLoop)
      end
    end)
    dodBot.scheduleLuaSocketHeartbeat(5.0)
    if not dodBot.enabled then
      dodBot.lastStatus.reason = "Connected via LuaSocket TCP (waiting for #botstart)"
    end
    dodBot.renderStatusPanel(dodBot.lastStatus)
    logBot("green", string.format("Connected to Python brain at %s:%d (transport: LuaSocket TCP)", dodBot.host, dodBot.port))
    return true
  end

  logBot("yellow", string.format(
    "LuaSocket unavailable (%s); switching to built-in Mudlet HTTP fallback. Run #botdiag for LuaSocket path details.",
    tostring(diag.reason)
  ))
  if dodBot.disableHttpFallback then
    logBot("red", "HTTP fallback is disabled and LuaSocket failed. See docs/WINDOWS_INSTALL.md.")
    return false
  end
  return dodBot.connectHttp()
end

function dodBot.scheduleLuaSocketHeartbeat(delaySec)
  if dodBot.luaSocketHeartbeatTimerId then
    pcall(killTimer, dodBot.luaSocketHeartbeatTimerId)
    dodBot.luaSocketHeartbeatTimerId = nil
  end
  if dodBot.transportMode ~= "luasocket" or not dodBot.sock or type(tempTimer) ~= "function" then
    return
  end
  local delay = tonumber(delaySec) or 5.0
  dodBot.luaSocketHeartbeatTimerId = tempTimer(delay, function()
    dodBot.luaSocketHeartbeatTimerId = nil
    if dodBot.transportMode ~= "luasocket" or not dodBot.sock then
      return
    end
    local now = os.time()
    local age = now - (dodBot.lastBrainRxTs or 0)
    if age > 15 then
      logBot("yellow", "Python brain LuaSocket heartbeat timed out; disconnecting.")
      dodBot.disconnect(true)
      return
    end
    if age >= 5 then
      dodBot.sendPacket({ type = "control", action = "ping", ts = now })
    end
    if dodBot.sock then
      dodBot.scheduleLuaSocketHeartbeat(5.0)
    end
  end)
end

function dodBot.checkConnection()
  dodBot.printDiagnostics()
  if dodBot.isConnected() and dodBot.transportMode == "luasocket" then
    dodBot._pendingPingCheck = true
    dodBot.sendPacket({ type = "control", action = "ping", ts = os.time() })
    logBot("cyan", "Sent ping packet over LuaSocket TCP; waiting for pong...")
  elseif dodBot.isConnected() and dodBot.transportMode == "http" then
    dodBot._pendingPingCheck = true
    dodBot.sendPacket({ type = "control", action = "ping", ts = os.time() })
  end
  if type(getHTTP) == "function" then
    local healthUrl = getHttpBaseUrl() .. "/bridge/health"
    local okGet, errGet = getHttpJson(healthUrl)
    if okGet then
      logBot("cyan", "Probing Python brain health endpoint at " .. healthUrl .. "...")
    else
      logBot("red", "getHTTP health check failed: " .. tostring(errGet))
    end
  end
end

function dodBot._pollLoop()
  if not dodBot.sock then
    return
  end
  dodBot.pollSocket()
  if dodBot.sock then
    dodBot.pollTimerId = tempTimer(0.02, dodBot._pollLoop)
  end
end

local function trimSpaces(str)
  return tostring(str or ""):match("^%s*(.-)%s*$") or ""
end

local function isPagerPromptText(plain)
  local s = trimSpaces(plain)
  if s == "" then
    return false
  end
  local low = s:lower()
  if low:find("%[press enter to continue%]")
     or low:find("%[hit return to continue%]")
     or low:find("%[press return to continue%]")
     or low:find("%-%-%s*more%s*%-%-")
     or low:find("%[more%]")
     or low:find("%[continue%?%]") then
    return true
  end
  if low:find("%(c%)ontinue") and low:find("%(q%)uit") then
    return true
  end
  return false
end

local function isPromptLineText(plain)
  local s = trimSpaces(plain)
  if s == "" then
    return false
  end
  if isPagerPromptText(s) then
    return false
  end
  local low = s:lower()
  -- Dawn of Demise starter prompts: <20hp 278psi 100mv [night]>, <26hp 282psi 110mv (day) >, <31hp 95m 110mv [day]>
  if low:match("^<%-?%d+/?%d*hp%s+%d+/?%d*[a-z]+%s+%d+/?%d*mv%s+[%[%(][^%]%)]+[%]%)]%s*>$") then
    return true
  end
  -- Standard bracket prompt: [26/26hp 120/120Mana 110/110mv Room: <#1730> ] >
  if low:match("^%[%-%d+/%d+hp%s+%d+/%d+[a-z]+%s+%d+/%d+mv%s+room:%s*<#%d+>%s*%]%s*>$")
     or low:match("^%[%d+/%d+hp%s+%d+/%d+[a-z]+%s+%d+/%d+mv%s+room:%s*<#%d+>%s*%]%s*>$") then
    return true
  end
  -- Bot configured prompts (any order/combination of Room:<#%d>, Style:%S, Flags:%A, Opp:...; allows negative HP)
  if low:match("^%[bot|%d+/%d+hp%s+.-%d+/%d+mv.-%]%s*>$")
     or low:match("^%[bot|%-%d+/%d+hp%s+.-%d+/%d+mv.-%]%s*>$")
     or low:match("^<botf|%d+/%d+hp%s+.-%d+/%d+mv.-opp:.*>$")
     or low:match("^<botf|%-%d+/%d+hp%s+.-%d+/%d+mv.-opp:.*>$")
     or low:match("^<botf|%-?%d+/%d+hp%s+.-%d+/%d+mv.*>$") then
    return true
  end
  -- Default combat prompt: <4209/4209hp 110/110bp 1218mv 1470457881/29542119 -861 >[dusk]
  if low:match("^<%-?%d+/%d+hp%s+%d+/%d+[a-z]+%s+%d+/?%d*mv%s+%d+/%d+%s+[^%s>]+%s*>%[.-%]$") then
    return true
  end
  return false
end

local function looksLikePromptText(plain)
  local s = trimSpaces(plain)
  if s == "" or isPagerPromptText(s) then
    return false
  end
  local first = s:sub(1, 1)
  if first ~= "[" and first ~= "<" then
    return false
  end
  if not (s:sub(-1) == ">" or s:sub(-3) == "] >" or s:sub(-2) == "]>") then
    -- Allow fused bot prompts like [BOT|... ] >Study or <BOTF|... >You nearly trip
    local low0 = s:lower()
    if not (low0:match("^%[bot|%-?%d+/%d+hp.-%]%s*>") or low0:match("^<botf|%-?%d+/%d+hp.->")) then
      return false
    end
  end
  local low = s:lower()
  return (low:find("hp", 1, true) ~= nil) and (low:find("mv", 1, true) ~= nil)
end

local function recordRecentRawLine(plain)
  local s = trimSpaces(plain)
  if s == "" then
    return
  end
  dodBot.recentRawLines = dodBot.recentRawLines or {}
  table.insert(dodBot.recentRawLines, s)
  while #dodBot.recentRawLines > 10 do
    table.remove(dodBot.recentRawLines, 1)
  end
end

local function emitMudLinePacket(rawAnsi, plain, isPromptFlag, isPagerFlag, lineNum)
  local wantPrompt = isPromptFlag and true or false
  local wantPager = isPagerFlag and true or false
  if lineNum ~= nil and dodBot._lastSentLineNum == lineNum and dodBot._lastSentLineText == plain then
    local upgradePrompt = wantPrompt and not dodBot._lastSentWasPrompt
    local upgradePager = wantPager and not dodBot._lastSentWasPager
    if not upgradePrompt and not upgradePager then
      return false
    end
  end
  dodBot._lastSentLineNum = lineNum
  dodBot._lastSentLineText = plain
  dodBot._lastSentWasPrompt = wantPrompt
  dodBot._lastSentWasPager = wantPager
  dodBot.stats.linesForwarded = dodBot.stats.linesForwarded + 1
  dodBot.sendPacket({
    type = "line",
    raw_ansi = rawAnsi,
    plain = plain,
    is_prompt = wantPrompt,
    is_pager = wantPager,
    ts = os.time(),
  })
  return true
end

function dodBot.checkTailPrompt()
  if not dodBot.isConnected() then
    return false
  end
  if type(getLineCount) ~= "function" or type(getLines) ~= "function" then
    return false
  end
  local okCount, count = pcall(getLineCount)
  if not okCount or type(count) ~= "number" or count < 0 then
    return false
  end
  local fromIdx = math.max(0, count - 1)
  local okLines, linesTbl = pcall(getLines, fromIdx, count)
  if not okLines or type(linesTbl) ~= "table" or #linesTbl == 0 then
    return false
  end
  local tailText = nil
  local tailLineNum = nil
  for i = #linesTbl, 1, -1 do
    local candidate = trimSpaces(linesTbl[i])
    if candidate ~= "" then
      tailText = linesTbl[i]
      tailLineNum = fromIdx + i - 1
      break
    end
  end
  if not tailText then
    return false
  end
  local isPager = isPagerPromptText(tailText)
  local isRecognisedPrompt = (not isPager) and isPromptLineText(tailText)
  local isPromptLike = (not isPager) and (isRecognisedPrompt or looksLikePromptText(tailText))
  if isRecognisedPrompt then
    dodBot.lastRecognisedPrompt = trimSpaces(tailText)
  end
  if isPager or isPromptLike then
    recordRecentRawLine(tailText)
    return emitMudLinePacket(tailText, tailText, isPromptLike, isPager, tailLineNum)
  end
  return false
end

function dodBot.scheduleTailPromptCheck(delaySec)
  if dodBot.tailPromptTimerId then
    pcall(killTimer, dodBot.tailPromptTimerId)
    dodBot.tailPromptTimerId = nil
  end
  if not dodBot.isConnected() or type(tempTimer) ~= "function" then
    return
  end
  local delay = tonumber(delaySec) or 0.06
  dodBot.tailPromptTimerId = tempTimer(delay, function()
    dodBot.tailPromptTimerId = nil
    dodBot.checkTailPrompt()
  end)
end

function dodBot.onMudLine(fromPromptTrigger)
  local rawAnsi, plain = captureCurrentLineAnsiAndPlain()
  recordRecentRawLine(plain)
  if not dodBot.isConnected() then
    return
  end
  local lineNum = nil
  if type(getLineNumber) == "function" then
    local okNum, ln = pcall(getLineNumber)
    if okNum and type(ln) == "number" and ln >= 0 then
      lineNum = ln
    end
  end
  if lineNum == nil and type(getLineCount) == "function" then
    local okCount, n = pcall(getLineCount)
    if okCount and type(n) == "number" then
      lineNum = math.max(0, n - 1)
    end
  end
  local isPager = isPagerPromptText(plain)
  local isRecognised = (not isPager) and isPromptLineText(plain)
  local trimmedPlain = trimSpaces(plain)
  local trimmedLow = trimmedPlain:lower()
  local isIncompleteBotWrap = (
    (trimmedLow:sub(1, 5) == "[bot|" or trimmedLow:sub(1, 6) == "<botf|")
    and not isRecognised
    and not looksLikePromptText(trimmedPlain)
  )
  local isPromptFlag = false
  if not isPager and not isIncompleteBotWrap then
    if isRecognised then
      dodBot.lastRecognisedPrompt = trimSpaces(plain)
      isPromptFlag = true
    elseif fromPromptTrigger then
      isPromptFlag = true
    elseif type(isPrompt) == "function" and isPrompt() then
      isPromptFlag = true
    elseif looksLikePromptText(plain) then
      isPromptFlag = true
    end
  end

  emitMudLinePacket(rawAnsi, plain, isPromptFlag, isPager, lineNum)
  if not isPromptFlag and not isPager then
    dodBot.scheduleTailPromptCheck(0.06)
  elseif dodBot.tailPromptTimerId then
    pcall(killTimer, dodBot.tailPromptTimerId)
    dodBot.tailPromptTimerId = nil
  end
end

function dodBot.installHandlers()
  if dodBot.lineTriggerId then
    pcall(killTrigger, dodBot.lineTriggerId)
    dodBot.lineTriggerId = nil
  end
  if dodBot.promptTriggerId then
    pcall(killTrigger, dodBot.promptTriggerId)
    dodBot.promptTriggerId = nil
  end
  if dodBot.tailPromptTimerId then
    pcall(killTimer, dodBot.tailPromptTimerId)
    dodBot.tailPromptTimerId = nil
  end
  for _, id in ipairs(dodBot.aliasIds) do
    pcall(killAlias, id)
  end
  dodBot.aliasIds = {}

  if type(killAnonymousEventHandler) == "function" then
    for _, eid in ipairs(dodBot.eventHandlerIds or {}) do
      pcall(killAnonymousEventHandler, eid)
    end
  end
  dodBot.eventHandlerIds = {}

  dodBot.lineTriggerId = tempRegexTrigger("^(.*)$", function()
    dodBot.onMudLine(false)
  end)

  if type(tempPromptTrigger) == "function" then
    dodBot.promptTriggerId = tempPromptTrigger(function()
      dodBot.onMudLine(true)
    end)
  end

  table.insert(dodBot.aliasIds, tempAlias("^#botstop$", function()
    dodBot.stopNow("#botstop")
  end))

  table.insert(dodBot.aliasIds, tempAlias("^#botstart$", function()
    dodBot.startBot()
  end))

  table.insert(dodBot.aliasIds, tempAlias("^#botverify$", function()
    dodBot.startVerification()
  end))

  table.insert(dodBot.aliasIds, tempAlias("^#botconnect$", function()
    dodBot.connect()
  end))

  table.insert(dodBot.aliasIds, tempAlias("^#botdisconnect$", function()
    dodBot.disconnectBridge()
  end))

  table.insert(dodBot.aliasIds, tempAlias("^#botcheck$", function()
    dodBot.checkConnection()
  end))

  table.insert(dodBot.aliasIds, tempAlias("^#botdiag$", function()
    dodBot.printDiagnostics()
  end))

  table.insert(dodBot.aliasIds, tempAlias("^#botrestoreprompt$", function()
    dodBot.restorePrompt()
  end))

  table.insert(dodBot.aliasIds, tempAlias("^#botstatus$", function()
    dodBot.printStatus()
  end))

  table.insert(dodBot.aliasIds, tempAlias("^#botwhy$", function()
    dodBot.printWhy()
  end))

  if not dodBot.connected and dodBot.transportMode ~= "luasocket" then
    dodBot.httpConnecting = false
    dodBot.httpPushInFlight = false
    dodBot.httpPollInFlight = false
  end

  if type(registerAnonymousEventHandler) == "function" then
    table.insert(dodBot.eventHandlerIds, registerAnonymousEventHandler("sysDisconnectionEvent", function(...) return dodBot.onMudDisconnected(...) end))
    table.insert(dodBot.eventHandlerIds, registerAnonymousEventHandler("sysConnectionEvent", function(...) return dodBot.onMudConnected(...) end))
    table.insert(dodBot.eventHandlerIds, registerAnonymousEventHandler("sysPostHttpDone", function(...) return dodBot.onHttpPostDone(...) end))
    table.insert(dodBot.eventHandlerIds, registerAnonymousEventHandler("sysPostHttpError", function(...) return dodBot.onHttpPostError(...) end))
    table.insert(dodBot.eventHandlerIds, registerAnonymousEventHandler("sysGetHttpDone", function(...) return dodBot.onHttpGetDone(...) end))
    table.insert(dodBot.eventHandlerIds, registerAnonymousEventHandler("sysGetHttpError", function(...) return dodBot.onHttpGetError(...) end))
  end

  dodBot.configureLuaPaths()
  dodBot.initGeyserPanel()
  logBot("cyan", "Bridge handlers & Geyser panel installed. Commands: #botconnect, #botdisconnect, #botverify, #botcheck, #botdiag, #botstart, #botstop, #botrestoreprompt, #botstatus, #botwhy")
end

dodBot.installHandlers()
