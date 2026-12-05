import QtQuick
import qs.Common
import qs.Widgets
import qs.Modules.Plugins

PluginSettings {
    id: root
    pluginId: "sysTemp"

    StyledText {
        width: parent.width
        text: "CPU & GPU Temperature"
        font.pixelSize: Theme.fontSizeLarge
        font.weight: Font.Bold
        color: Theme.surfaceText
    }

    StyledText {
        width: parent.width
        text: "Reads CPU and GPU temperatures directly from Linux hwmon (macsmc_hwmon on Apple Silicon, with generic fallback). Right-click the pill to refresh immediately."
        font.pixelSize: Theme.fontSizeSmall
        color: Theme.surfaceVariantText
        wrapMode: Text.WordWrap
    }

    SliderSetting {
        settingKey: "refreshSeconds"
        label: "Refresh interval"
        description: "Seconds between sensor reads"
        defaultValue: 3
        minimum: 1
        maximum: 30
        unit: "s"
    }

    SliderSetting {
        settingKey: "amberAt"
        label: "Warm threshold"
        description: "Temperature (°C) that turns the reading amber"
        defaultValue: 70
        minimum: 45
        maximum: 90
        unit: "°C"
    }

    SliderSetting {
        settingKey: "redAt"
        label: "Hot threshold"
        description: "Temperature (°C) that turns the reading red"
        defaultValue: 85
        minimum: 60
        maximum: 105
        unit: "°C"
    }
}
