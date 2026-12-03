-- Dawn of Demise (SMAUG) <-> Python Brain Bridge for Mudlet 5.0.2 (Windows)
-- Install instructions: see WINDOWS_INSTALL.md
-- Kill switch: type #botstop in Mudlet at any time to halt all sending instantly.

dodBot = dodBot or {
  host = "127.0.0.1",
  port = 4765,
  enabled = false,           -- Starts disabled until #botstart or explicit handshake
  killSwitchTripped = false, -- #botstop sets this true; blocks all sends until #botstart
  sock = nil,
  pollTimerId = nil,
  reconnectTimerId = nil,
  lineTriggerId = nil,
  aliasIds = {},
  outQueue = {},
  rxBuffer = "",
  stats = {
    linesForwarded = 0,
    cmdsExecuted = 0,
    cmdsBlocked = 0,
  },
}

local function hasYajl()
  return type(yajl) == "table" and type(yajl.to_string) == "function" and type(yajl.to_value) == "function"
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

local function encodeJson(tbl)
  if hasYajl() then
    return yajl.to_string(tbl)
  end
  local parts = {}
  for k, v in pairs(tbl) do
    local key = '"' .. jsonEscape(k) .. '"'
    local val
    if type(v) == "boolean" then
      val = v and "true" or "false"
    elseif type(v) == "number" then
      val = tostring(v)
    else
      val = '"' .. jsonEscape(v) .. '"'
    end
    table.insert(parts, key .. ":" .. val)
  end
  return "{" .. table.concat(parts, ",") .. "}"
end

local function decodeJson(line)
  if hasYajl() then
    local ok, val = pcall(yajl.to_value, line)
    if ok and type(val) == "table" then
      return val
    end
    return nil
  end
  -- Minimal fallback for {"cmd":"..."} or {"action":"..."}
  local cmd = line:match('"cmd"%s*:%s*"(.-)"')
  if cmd then
    cmd = cmd:gsub('\\"', '"'):gsub("\\\\", "\\")
    return { cmd = cmd }
  end
  local action = line:match('"action"%s*:%s*"(.-)"')
  if action then
    return { action = action }
  end
  return nil
end

local function logBot(color, msg)
  if type(cecho) == "function" then
    cecho(string.format("\n<%s>[DoD-Bot] %s<reset>\n", color, msg))
  else
    print("[DoD-Bot] " .. msg)
  end
end

-- Convert Mudlet decho color tags (<r,g,b> and <r>) into ANSI SGR sequences
-- so the Python SQLite raw_logs table retains color fidelity without external C libs.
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

function dodBot.sendPacket(payload)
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
end

function dodBot.sendToMud(cmd)
  if not dodBot.enabled or dodBot.killSwitchTripped then
    dodBot.stats.cmdsBlocked = dodBot.stats.cmdsBlocked + 1
    return false
  end
  if type(cmd) ~= "string" or cmd == "" then
    return false
  end
  -- Block accidental Mudlet alias injection from MUD commands
  if cmd:sub(1, 1) == "#" then
    logBot("yellow", "Blocked # command from socket: " .. cmd)
    return false
  end
  dodBot.stats.cmdsExecuted = dodBot.stats.cmdsExecuted + 1
  send(cmd, false)
  return true
end

function dodBot.stopNow(reason)
  dodBot.enabled = false
  dodBot.killSwitchTripped = true
  dodBot.outQueue = {}
  if dodBot.sock then
    dodBot.sendPacket({
      type = "control",
      action = "botstop",
      reason = reason or "#botstop",
      ts = os.time(),
    })
  end
  logBot("red", "KILL SWITCH ENGAGED (" .. tostring(reason or "#botstop") .. "). All bot sending HALTED.")
end

function dodBot.startBot()
  dodBot.killSwitchTripped = false
  dodBot.enabled = true
  if not dodBot.sock then
    dodBot.connect()
  end
  if dodBot.sock then
    dodBot.sendPacket({
      type = "control",
      action = "botstart",
      ts = os.time(),
    })
  end
  logBot("green", "Bot sending ENABLED. Type #botstop at any moment to halt.")
end

function dodBot.disconnect()
  if dodBot.pollTimerId then
    killTimer(dodBot.pollTimerId)
    dodBot.pollTimerId = nil
  end
  if dodBot.sock then
    pcall(function() dodBot.sock:close() end)
    dodBot.sock = nil
  end
  dodBot.rxBuffer = ""
end

function dodBot.mirrorRoom(msg)
  local vnum = tonumber(msg.vnum)
  if not vnum or type(addRoom) ~= "function" then
    return
  end
  pcall(function()
    if not roomExists(vnum) then
      addRoom(vnum)
    end
    if type(msg.title) == "string" and msg.title ~= "" then
      setRoomName(vnum, msg.title)
    end
    if type(msg.area) == "string" and msg.area ~= "" then
      local areaId = getAreaTable()[msg.area]
      if not areaId then
        areaId = addAreaName(msg.area)
      end
      if areaId then
        setRoomArea(vnum, areaId)
      end
    end
    if type(msg.exits) == "table" then
      for dir, toVnum in pairs(msg.exits) do
        local dest = tonumber(toVnum)
        if dest then
          if not roomExists(dest) then
            addRoom(dest)
          end
          setExit(vnum, dest, dir)
        end
      end
    end
    if type(centerview) == "function" then
      centerview(vnum)
    end
  end)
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
            if msg.action == "ping" then
              dodBot.sendPacket({ type = "control", action = "pong", ts = os.time() })
            elseif msg.action == "halt" then
              dodBot.stopNow("python_halt")
            elseif msg.action == "map_room" then
              dodBot.mirrorRoom(msg)
            elseif type(msg.cmd) == "string" then
              dodBot.sendToMud(msg.cmd)
            end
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

function dodBot.connect()
  dodBot.disconnect()
  local okSocket, socket = pcall(require, "socket")
  if not okSocket or not socket then
    logBot("red", "LuaSocket not found in Mudlet. See WINDOWS_INSTALL.md to enable luasocket.")
    return false
  end

  local tcp, err = socket.tcp()
  if not tcp then
    logBot("red", "Failed to create TCP socket: " .. tostring(err))
    return false
  end
  tcp:settimeout(2)
  local ok, connErr = tcp:connect(dodBot.host, dodBot.port)
  if not ok then
    pcall(function() tcp:close() end)
    logBot("yellow", string.format("Could not connect to Python brain at %s:%d (%s)", dodBot.host, dodBot.port, tostring(connErr)))
    return false
  end

  -- Non-blocking mode for 20ms Mudlet polling loop
  tcp:settimeout(0)
  dodBot.sock = tcp
  dodBot.rxBuffer = ""

  dodBot.sendPacket({
    type = "hello",
    client = "Mudlet 5.0.2",
    enabled = dodBot.enabled,
    kill_switch = dodBot.killSwitchTripped,
    ts = os.time(),
  })

  dodBot.pollTimerId = tempTimer(0.02, function()
    dodBot.pollSocket()
    if dodBot.sock then
      -- Re-arm lightweight poll
      dodBot.pollTimerId = tempTimer(0.02, dodBot._pollLoop)
    end
  end)
  logBot("cyan", string.format("Connected to Python brain at %s:%d", dodBot.host, dodBot.port))
  return true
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

function dodBot.onMudLine()
  if not dodBot.sock then
    return
  end
  local rawAnsi, plain = captureCurrentLineAnsiAndPlain()
  local isPromptFlag = false
  if type(isPrompt) == "function" then
    isPromptFlag = isPrompt() and true or false
  end
  dodBot.stats.linesForwarded = dodBot.stats.linesForwarded + 1
  dodBot.sendPacket({
    type = "line",
    raw_ansi = rawAnsi,
    plain = plain,
    is_prompt = isPromptFlag,
    ts = os.time(),
  })
end

function dodBot.installHandlers()
  if dodBot.lineTriggerId then
    killTrigger(dodBot.lineTriggerId)
  end
  for _, id in ipairs(dodBot.aliasIds) do
    killAlias(id)
  end
  dodBot.aliasIds = {}

  -- Capture every incoming MUD line (including prompts via isPrompt())
  dodBot.lineTriggerId = tempRegexTrigger("^(.*)$", function()
    dodBot.onMudLine()
  end)

  table.insert(dodBot.aliasIds, tempAlias("^#botstop$", function()
    dodBot.stopNow("#botstop")
  end))

  table.insert(dodBot.aliasIds, tempAlias("^#botstart$", function()
    dodBot.startBot()
  end))

  table.insert(dodBot.aliasIds, tempAlias("^#botconnect$", function()
    dodBot.connect()
  end))

  table.insert(dodBot.aliasIds, tempAlias("^#botstatus$", function()
    logBot("cyan", string.format(
      "Connected=%s | Enabled=%s | KillSwitch=%s | Lines=%d | Sent=%d | Blocked=%d",
      tostring(dodBot.sock ~= nil),
      tostring(dodBot.enabled),
      tostring(dodBot.killSwitchTripped),
      dodBot.stats.linesForwarded,
      dodBot.stats.cmdsExecuted,
      dodBot.stats.cmdsBlocked
    ))
  end))

  logBot("cyan", "Bridge handlers installed. Commands: #botconnect, #botstart, #botstop, #botstatus")
end

dodBot.installHandlers()
