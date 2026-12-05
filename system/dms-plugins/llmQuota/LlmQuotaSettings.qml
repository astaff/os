import QtQuick
import qs.Common
import qs.Widgets
import qs.Modules.Plugins

PluginSettings {
    id: root
    pluginId: "llmQuota"

    StyledText {
        width: parent.width
        text: "LLM Quota"
        font.pixelSize: Theme.fontSizeLarge
        font.weight: Font.Bold
        color: Theme.surfaceText
    }

    StyledText {
        width: parent.width
        text: "Reads the usage endpoints Claude Code, Codex, and Google AI / Antigravity (agy) use, with the logins those CLIs already keep. When the Anthropic access token is expired or about to expire, it is refreshed with the stored refresh token and the rotated credentials are written back to ~/.claude/.credentials.json (atomically, same permissions). Codex and Antigravity credentials are never rewritten (Antigravity's live OAuth token is read from the system keyring). Right-click the pill to refresh now."
        font.pixelSize: Theme.fontSizeSmall
        color: Theme.surfaceVariantText
        wrapMode: Text.WordWrap
    }

    SliderSetting {
        settingKey: "refreshMinutes"
        label: "Refresh interval"
        description: "Minutes between fetches"
        defaultValue: 5
        minimum: 1
        maximum: 30
        unit: "min"
    }

    SliderSetting {
        settingKey: "amberAt"
        label: "Amber at"
        description: "Percent used that turns a window amber"
        defaultValue: 70
        minimum: 40
        maximum: 95
        unit: "%"
    }

    SliderSetting {
        settingKey: "redAt"
        label: "Red at"
        description: "Percent used that turns a window red"
        defaultValue: 90
        minimum: 50
        maximum: 100
        unit: "%"
    }

    SliderSetting {
        settingKey: "paceAhead"
        label: "Pace warning"
        description: "Points ahead of the window's elapsed time that turn it amber (once at least 30% is used)"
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
        description: "Reads live Antigravity quota using the agy CLI's system keyring session."
        defaultValue: true
    }
}
