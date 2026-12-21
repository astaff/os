-- Exercise the merged rules with the same matcher as the ALSA monitor.
-- Trigger a hard startup error if a later Aurora rule undoes our choices.
local rules = Conf.get_section_as_json ("monitor.alsa.rules", Json.Array {})
local function apply (properties)
  return JsonUtils.match_rules_update_properties (rules, properties)
end

local card = apply {
  ["device.name"] = "alsa_card.platform-sound",
  ["api.alsa.card.name"] = "MacBook Pro J616",
}
assert (card ["api.acp.disable-pro-audio"] == "true")
assert (card ["asahi.hide-device"] == "true")
assert (not card ["device.disabled"]) -- retain the UCM mux
for _, pcm in ipairs ({ "1", "2" }) do
  local raw = apply { ["api.alsa.path"] = "hw:AppleJ616," .. pcm }
  assert (raw ["node.disabled"] == "true")
end

for _, name in ipairs ({
  "alsa_input.platform-sound.HiFi__Headset__source",
  "alsa_output.platform-sound.HiFi__Headphones__sink",
}) do
  local jack = apply { ["node.name"] = name, ["api.alsa.path"] = "hw:AppleJack,0" }
  assert (jack ["node.nick"]) -- Aurora's rule actually ran
  assert (jack ["asahi.jack.switch-on-plug"] == "false")
  assert (not jack ["node.disabled"])
end
