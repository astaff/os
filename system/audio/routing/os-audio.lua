-- WirePlumber 0.5. Keep routing in the same transaction as target selection.
-- In particular there must be no trip through the speakers while a profile
-- change destroys and re-creates the BlueZ playback node.
local common = require ("common-utils")
local linking = require ("linking-utils")
local mic, capture, hold = "os.microphone", "os.microphone.capture", "os.private"

local function metadata (key)
  local m = common.get_default_metadata_object ()
  if m then return (m:find (0, key)) end
end

-- This object belongs to PipeWire. The manager's "default" metadata is
-- destroyed on a WirePlumber restart, even if the call stays connected.
local function session_memory ()
  return common.get_object_manager ("metadata"):lookup {
    Constraint { "metadata.name", "=", "os-audio" },
  }
end

local function choice_name (value)
  if value then
    local choice = Json.Raw (value):parse ()
    if type (choice) == "table" then return choice.name end
  end
end

local function configured (direction)
  return choice_name (metadata ("default.configured.audio." .. direction))
end

-- BlueZ's always-present SCO loopback uses colon-separated addresses, while
-- the sink and codec-specific nodes use underscores and a profile suffix.
local function headset (name)
  if type (name) ~= "string" then return end
  -- Apple Silicon MacBooks (M1-M3 unified cards and M4 split AppleJack) expose
  -- a UCM headphone sink with no speaker route, identifying the port across
  -- removal and re-plug.
  if name:match ("^alsa_output%.platform%-sound.*HiFi__Headphones__sink$") then
    return name
  end
  local address = name:match ("^bluez_output%.([^%.]+)") or name:match ("^bluez_input%.([^%.]+)")
  if address then return address:gsub (":", "_"):upper () end
end

local function input_rank (p, wanted)
  local name = p ["node.name"] or ""
  if p ["media.class"] ~= "Audio/Source" or name:match ("%.monitor$") then return end
  if wanted and name:match ("^bluez_input%.") and headset (name) == wanted
      and p ["bluez5.loopback"] == "true" then
    return 3
  end
  if p ["device.api"] == "alsa" and p ["device.bus"] == "usb" and
      name:match ("^alsa_input%.usb%-") and p ["node.virtual"] ~= "true" then
    return 2
  end
  -- Only processed public sources. No raw array, jack, speaker sense PCM,
  -- monitor, arbitrary virtual source, or unselected Bluetooth microphone.
  if name:match ("^sgv2%.mic%.[jk]%d+$") or name:match ("^effect_output%.[jk]%d+%-mic$") then
    return 1
  end
end

-- The normal desktop mute is on the stable source. Also remember a mute
-- applied directly to its physical peer. Losing that peer must never turn
-- into an unmute. Only the user can unmute the new route.
local input_serial, input_muted
local function muted (node)
  for param in node:iterate_params ("Props") do
    local props = common.parseParam (param, "Props")
    if props and props.mute then return true end
  end
  return false
end

SimpleEventHook {
  name = "os-audio/input-mute",
  interests = { EventInterest {
    Constraint { "event.type", "=", "node-params-changed" },
    Constraint { "event.subject.param-id", "=", "Props" },
    Constraint { "media.class", "=", "Audio/Source" },
  } },
  execute = function (event)
    local node = event:get_subject ()
    if node.properties ["object.serial"] == input_serial then
      input_muted = muted (node)
    end
  end
}:register ()

local function remember_input (target)
  local node = target and target:get_associated_proxy ("node")
  local serial = node and node.properties ["object.serial"]
  if serial == input_serial then return end
  if input_muted then
    local source = common.get_object_manager ("node"):lookup {
      Constraint { "node.name", "=", mic, type = "pw" },
    }
    if source then
      source:set_params ("Props", Pod.Object { "Spa:Pod:Object:Param:Props", "Props", mute = true })
    end
  end
  input_serial, input_muted = serial, node and muted (node)
end

-- The public BlueZ source can stay "running" after the actual SCO source
-- behind it has vanished. Absence during initial negotiation is normal.
-- Only disqualify this headset once its transport has actually run and
-- then disappeared or errored during this recording. Never measure silence.
local function lost_transport (wanted, flags)
  for node in common.get_object_manager ("node"):iterate {
    Constraint { "media.class", "=", "Audio/Source/Internal", type = "pw-global" },
  } do
    if headset (node.properties ["node.name"]) == wanted then
      if node ["state"] == "running" then flags.os_transport = true end
      if node ["state"] ~= "error" then return false end
    end
  end
  return flags.os_transport
end

local function pick_input (om, stream, flags)
  local memory = session_memory ()
  local mode = memory and memory:find (0, "os.audio.mode")
  local wanted = headset (choice_name (mode))
  local active = stream:get_associated_proxy ("node") ["state"] == "running"
  if not active or flags.os_mode ~= mode then
    flags.os_transport = nil
  elseif wanted and lost_transport (wanted, flags) then
    wanted = nil
  end
  local best, rank, priority, best_name
  for item in om:iterate { type = "SiLinkable", Constraint { "media.class", "=", "Audio/Source" } } do
    local node = item:get_associated_proxy ("node")
    local p = node.properties
    local r = input_rank (p, wanted)
    if r and node ["state"] ~= "error" and linking.haveAvailableRoutes (p)
        and linking.canLink (stream.properties, item) then
      -- Never preempt a live recording on hotplug. An explicit mode change
      -- or loss of the selected input can move it. No parallel capture.
      if active and flags.os_mode == mode and flags.peer_id == item.id then return item end
      local prio = tonumber (p ["priority.session"]) or 0
      if not best or r > rank or (r == rank and
          (prio > priority or (prio == priority and p ["node.name"] < best_name))) then
        best, rank, priority, best_name = item, r, prio, p ["node.name"]
      end
    end
  end
  flags.os_mode = mode
  return best
end

SimpleEventHook {
  name = "os-audio/choose-input",
  before = "linking/find-defined-target",
  interests = { EventInterest {
    Constraint { "event.type", "=", "select-target" },
    Constraint { "node.name", "=", capture },
  } },
  execute = function (event)
    local _, om, stream, _, flags = linking:unwrap_select_target_event (event)
    local target = pick_input (om, stream, flags)
    remember_input (target)
    if target then
      event:set_data ("target", target)
    elseif flags.peer_id then
      -- The normal dont-fallback hook stops the transaction before
      -- prepare-link. Drop a peer that has become unavailable in place.
      local link = linking.lookupLink (stream.id, flags.peer_id)
      flags.peer_id = nil
      if link then link:remove () end
    end
  end
}:register ()

-- Changes to our mode, the set of inputs, or the end of a recording need
-- a rescan even when the system default (the stable source) never changed.
SimpleEventHook {
  name = "os-audio/rescan",
  interests = {
    EventInterest {
      Constraint { "event.type", "=", "metadata-changed" },
      Constraint { "metadata.name", "c", "default", "os-audio" },
      Constraint { "event.subject.key", "c", "os.audio.mode", "os.audio.reselect" },
    },
    EventInterest {
      Constraint { "event.type", "c", "session-item-added", "session-item-removed" },
      Constraint { "media.class", "c", "Audio/Source", "Audio/Source/Internal" },
    },
    EventInterest {
      Constraint { "event.type", "=", "node-state-changed" },
      Constraint { "node.name", "=", capture },
      Constraint { "event.subject.new-state", "c", "idle", "running" },
    },
    EventInterest {
      Constraint { "event.type", "=", "node-state-changed" },
      Constraint { "media.class", "=", "Audio/Source/Internal" },
      Constraint { "event.subject.new-state", "c", "running", "error" },
    },
    EventInterest {
      Constraint { "event.type", "=", "node-state-changed" },
      Constraint { "media.class", "=", "Audio/Source" },
      Constraint { "event.subject.new-state", "=", "error" },
    },
  },
  execute = function (event)
    local source = event:get_source ()
    if event:get_properties () ["event.subject.key"] == "os.audio.reselect" then
      source:call ("schedule-rescan", "default-nodes")
    end
    source:call ("schedule-rescan", "linking")
  end
}:register ()

-- Linking can run before default-nodes/metadata-added restores the saved
-- preference on a session-manager restart. Start with the same first choice
-- so an already playing stream cannot briefly route to the next speaker.
local private, last_choice, last_request, restoring, recovered
if Settings.get_boolean ("node.restore-default-targets") then
  local preferences = State ("default-nodes"):load ()
  restoring = preferences ["default.configured.audio.sink"]
  private = headset (restoring)
end

-- Even if the configured preference was cleared or the headset had been
-- picked by priority, protect new call streams during manager restarts.
local function recover_hold (memory)
  if memory and not recovered then
    private = memory:find (0, "headset") or private
    recovered = true
  end
end

SimpleEventHook {
  name = "os-audio/defaults",
  after = "default-nodes/find-best-default-node",
  before = "default-nodes/apply-default-node",
  interests = { EventInterest {
    Constraint { "event.type", "=", "select-default-node" },
    Constraint { "default-node.type", "c", "audio.sink", "audio.source" },
  } },
  execute = function (event)
    local available = {}
    for _, p in ipairs (event:get_data ("available-nodes"):parse ()) do
      local name = p ["node.name"]
      if name then available [name] = true end
    end
    if event:get_properties () ["default-node.type"] == "audio.source" then
      -- A live explicit selection wins over automatic routing. A previously
      -- used physical device from the history stack must not win by itself.
      if available [mic] and not available [configured ("source")] then
        event:set_data ("selected-node", mic)
      end
      return
    end

    local memory = session_memory ()
    recover_hold (memory)
    local choice = configured ("sink")
    local request = metadata ("os.audio.reselect")
    -- Clearing saved defaults is not consent to play on another output.
    if choice and (choice ~= last_choice or request ~= last_request) then
      if choice ~= restoring or request then private = headset (choice) end
      restoring = nil
    end
    last_choice, last_request = choice, request
    private = private or headset (event:get_data ("selected-node"))
    if memory and memory:find (0, "headset") ~= private then
      memory:set (0, "headset", "Spa:String", private)
    end
    if private then
      for name in pairs (available) do
        if headset (name) == private then
          event:set_data ("selected-node", name)
          return
        end
      end
      event:set_data ("selected-node", available [hold] and hold or nil)
    end
  end
}:register ()

-- Default metadata and links are rescanned independently. Guard the actual
-- stream too, including an app pinned to a headset while the default is HDMI.
-- Never redirect internal, monitor or speaker-protection graph links.
SimpleEventHook {
  name = "os-audio/private-playback",
  after = "linking/get-filter-from-target",
  before = "linking/prepare-link",
  interests = { EventInterest {
    Constraint { "event.type", "=", "select-target" },
    Constraint { "media.class", "=", "Stream/Output/Audio" },
  } },
  execute = function (event)
    local _, om, _, props, flags, target = linking:unwrap_select_target_event (event)
    if props ["node.link-group"] then return end
    local choice = configured ("sink") or restoring or false
    local request = metadata ("os.audio.reselect")
    local sink = target and target.properties ["node.name"]
    local id = tonumber (props ["node.id"])
    local memory = session_memory ()
    recover_hold (memory)
    local saved = memory and memory:find (id, "headset")
    if flags.has_defined_target then
      flags.os_headset = headset (sink)
    elseif flags.os_choice == nil then
      flags.os_headset = saved or headset (props ["target.object"])
    elseif choice and (choice ~= flags.os_choice or request ~= flags.os_request) then
      -- Stop following a now-stale app target after an explicit release,
      -- even if that device comes back. Match WP's checkFollowDefault.
      if flags.os_headset and props ["target.object"] then
        common.get_default_metadata_object ():set (id, "target.node", "Spa:Id", "-1")
      end
      flags.os_headset = headset (choice)
    end
    flags.os_choice, flags.os_request = choice, request
    local wanted = flags.os_headset
    if not flags.has_defined_target then wanted = wanted or private or headset (sink) end
    if memory and saved ~= wanted then
      memory:set (id, "headset", "Spa:String", wanted)
    end
    if flags.has_defined_target or not wanted or headset (sink) == wanted then return end

    local fallback
    for item in om:iterate { type = "SiLinkable", Constraint { "media.class", "=", "Audio/Sink" } } do
      local name = item.properties ["node.name"]
      if name == hold then fallback = item end
      if headset (name) == wanted and linking.canLink (props, item)
          and linking.haveAvailableRoutes (item:get_associated_proxy ("node").properties) then
        fallback = item
        break
      end
    end
    flags.can_passthrough = false
    event:set_data ("target", fallback)
  end
}:register ()
