-- Exercise the merged rules with the same matcher as the ALSA monitor.
-- Trigger a hard startup error if a later Aurora rule undoes our choices.
local rules = Conf.get_section_as_json ("monitor.alsa.rules", Json.Array {})
local function apply (properties)
  return JsonUtils.match_rules_update_properties (rules, properties)
end

-- M4 split-jack speaker-only cards: hide speaker card and keep UCM verb.
for _, card_name in ipairs ({
  "MacBook Pro J604",
  "MacBook Pro J614",
  "MacBook Pro J616",
  "MacBook Air J713",
  "MacBook Air J715",
}) do
  local card = apply {
    ["device.name"] = "alsa_card.platform-sound",
    ["api.alsa.card.name"] = card_name,
  }
  assert (card ["api.acp.disable-pro-audio"] == "true")
  assert (card ["asahi.hide-device"] == "true")
  assert (not card ["device.disabled"]) -- retain the UCM mux

  local jack_card = apply {
    ["device.name"] = "alsa_card.platform-sound-jack",
    ["api.alsa.card.name"] = card_name .. " Jack",
  }
  assert (not jack_card ["asahi.hide-device"])
  assert (not jack_card ["device.disabled"])
end

-- M1-M3 unified cards: Headphones/Headset share the primary card, so never hide it.
for _, card_name in ipairs ({
  "MacBook Pro J293",
  "MacBook Air J313",
  "MacBook Pro J314",
  "MacBook Pro J316",
  "MacBook Air J413",
  "MacBook Pro J414",
  "MacBook Air J415",
  "MacBook Pro J416",
  "MacBook Pro J493",
  "MacBook Pro J504",
  "MacBook Pro J514",
  "MacBook Pro J516",
  "MacBook Air J613",
  "MacBook Air J615",
}) do
  local card = apply {
    ["device.name"] = "alsa_card.platform-sound",
    ["api.alsa.card.name"] = card_name,
  }
  assert (not card ["asahi.hide-device"])
  assert (not card ["device.disabled"])
end

-- Raw speaker (PCM 1) and sense (PCM 2) nodes must be disabled across M1-M4.
for _, id in ipairs ({
  "AppleJ293", "AppleJ313", "AppleJ314", "AppleJ316",
  "AppleJ413", "AppleJ414", "AppleJ415", "AppleJ416", "AppleJ493",
  "AppleJ504", "AppleJ514", "AppleJ516", "AppleJ613", "AppleJ615",
  "AppleJ604", "AppleJ614", "AppleJ616", "AppleJ713", "AppleJ715",
}) do
  for _, pcm in ipairs ({ "1", "2" }) do
    local raw_by_path = apply { ["api.alsa.path"] = "hw:" .. id .. "," .. pcm }
    assert (raw_by_path ["node.disabled"] == "true")
    local raw_by_id = apply { ["alsa.id"] = id, ["alsa.device"] = tonumber (pcm) }
    assert (raw_by_id ["node.disabled"] == "true")
  end
end

-- Both M4 split AppleJack (hw:AppleJack,0) and M1-M3 unified jack (hw:AppleJ*,0)
-- Headphones/Headset nodes remain enabled and suppress jack switch-on-plug.
for _, path in ipairs ({
  "hw:AppleJack,0",
  "hw:AppleJ293,0",
  "hw:AppleJ313,0",
  "hw:AppleJ314,0",
  "hw:AppleJ416,0",
  "hw:AppleJ516,0",
  "hw:AppleJ615,0",
}) do
  for _, name in ipairs ({
    "alsa_input.platform-sound.HiFi__Headset__source",
    "alsa_output.platform-sound.HiFi__Headphones__sink",
  }) do
    local jack = apply { ["node.name"] = name, ["api.alsa.path"] = path }
    assert (jack ["node.nick"]) -- Aurora's rule actually ran
    assert (jack ["asahi.jack.switch-on-plug"] == "false")
    assert (not jack ["node.disabled"])
  end
end

-- Non-jack PCMs on unified cards (speaker PCM 1, mic array PCM 0) must not be
-- misclassified as jack nodes, and the raw mic array PCM 0 stays enabled for DSP.
local raw_spk = apply {
  ["node.name"] = "alsa_output.platform-sound.HiFi__Speaker__sink",
  ["api.alsa.path"] = "hw:AppleJ314,1",
}
assert (raw_spk ["node.disabled"] == "true")
assert (not raw_spk ["asahi.jack.switch-on-plug"])

local raw_mic = apply {
  ["node.name"] = "alsa_input.platform-sound.HiFi__Mic__source",
  ["api.alsa.path"] = "hw:AppleJ314Mic,0",
}
assert (not raw_mic ["node.disabled"])
assert (not raw_mic ["asahi.jack.switch-on-plug"])
