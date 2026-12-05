import QtQuick
import qs.Common
import qs.Widgets
import qs.Modules.Plugins

PluginSettings {
    id: root
    pluginId: "sysDash"

    StyledText {
        width: parent.width
        text: "System Dashboard"
        font.pixelSize: Theme.fontSizeLarge
        font.weight: Font.Bold
        color: Theme.surfaceText
    }

    StyledText {
        width: parent.width
        text: "Unified bar pill showing RAM % plus 3 horizontal status dots (Thermals, Battery, LLM Quota), with a single-screen bento dashboard popout. Right-click the pill to refresh all sensors and LLM quotas."
        font.pixelSize: Theme.fontSizeSmall
        color: Theme.surfaceVariantText
        wrapMode: Text.WordWrap
    }

    ToggleSetting {
        settingKey: "swapOnCritical"
        label: "Swap pill readout on red alert"
        description: "Temporarily replace RAM % with a critical Battery, Thermal, or LLM alert in the pill"
        defaultValue: true
    }

    SliderSetting {
        settingKey: "refreshSeconds"
        label: "Sensor refresh interval"
        description: "Seconds between RAM, temperature, power, and battery reads"
        defaultValue: 3
        minimum: 1
        maximum: 30
        unit: "s"
    }

    SliderSetting {
        settingKey: "ramAmberAt"
        label: "RAM amber threshold"
        defaultValue: 80
        minimum: 50
        maximum: 95
        unit: "%"
    }

    SliderSetting {
        settingKey: "ramRedAt"
        label: "RAM red threshold"
        defaultValue: 90
        minimum: 60
        maximum: 99
        unit: "%"
    }

    SliderSetting {
        settingKey: "tempAmberAt"
        label: "Thermal warm threshold"
        defaultValue: 70
        minimum: 45
        maximum: 90
        unit: "°C"
    }

    SliderSetting {
        settingKey: "tempRedAt"
        label: "Thermal hot threshold"
        defaultValue: 85
        minimum: 60
        maximum: 105
        unit: "°C"
    }

    SliderSetting {
        settingKey: "batAmberAt"
        label: "Battery low threshold"
        description: "Unplugged percentage that turns the battery dot amber"
        defaultValue: 20
        minimum: 10
        maximum: 40
        unit: "%"
    }

    SliderSetting {
        settingKey: "batRedAt"
        label: "Battery critical threshold"
        description: "Unplugged percentage that turns the battery dot red"
        defaultValue: 10
        minimum: 5
        maximum: 25
        unit: "%"
    }

    SliderSetting {
        settingKey: "refreshMinutes"
        label: "LLM quota refresh interval"
        description: "Minutes between quota fetches"
        defaultValue: 5
        minimum: 1
        maximum: 30
        unit: "min"
    }

    SliderSetting {
        settingKey: "quotaAmberAt"
        label: "LLM quota amber at"
        defaultValue: 70
        minimum: 40
        maximum: 95
        unit: "%"
    }

    SliderSetting {
        settingKey: "quotaRedAt"
        label: "LLM quota red at"
        defaultValue: 90
        minimum: 50
        maximum: 100
        unit: "%"
    }

    SliderSetting {
        settingKey: "paceAhead"
        label: "LLM pace warning"
        description: "Points ahead of elapsed window time that turn a window amber (once >= 30% used)"
        defaultValue: 15
        minimum: 5
        maximum: 40
        unit: "pts"
    }

    ToggleSetting {
        settingKey: "showScoped"
        label: "Show scoped weekly windows"
        description: "Claude's per-model weekly window (e.g. Fable)"
        defaultValue: true
    }

    ToggleSetting {
        settingKey: "showClaude"
        label: "Show Claude"
        defaultValue: true
    }

    ToggleSetting {
        settingKey: "showCodex"
        label: "Show Codex"
        defaultValue: true
    }

    ToggleSetting {
        settingKey: "showAntigravity"
        label: "Show Google AI / Antigravity"
        defaultValue: true
    }
}
