import QtQuick
import qs.Common
import qs.Widgets
import qs.Modules.Plugins

PluginSettings {
    id: root
    pluginId: "ramUsage"

    StyledText {
        width: parent.width
        text: "RAM Usage"
        font.pixelSize: Theme.fontSizeLarge
        font.weight: Font.Bold
        color: Theme.surfaceText
    }

    StyledText {
        width: parent.width
        text: "Reads memory usage from /proc/meminfo. Right-click the pill to refresh immediately."
        font.pixelSize: Theme.fontSizeSmall
        color: Theme.surfaceVariantText
        wrapMode: Text.WordWrap
    }

    SliderSetting {
        settingKey: "refreshSeconds"
        label: "Refresh interval"
        description: "Seconds between memory reads"
        defaultValue: 3
        minimum: 1
        maximum: 30
        unit: "s"
    }

    SliderSetting {
        settingKey: "amberAt"
        label: "Warm threshold"
        description: "Usage (%) that turns the reading amber"
        defaultValue: 80
        minimum: 40
        maximum: 95
        unit: "%"
    }

    SliderSetting {
        settingKey: "redAt"
        label: "Hot threshold"
        description: "Usage (%) that turns the reading red"
        defaultValue: 90
        minimum: 60
        maximum: 99
        unit: "%"
    }
}
