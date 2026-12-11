import QtQuick
import qs.Common
import qs.Services
import qs.Widgets
import qs.Modules.Plugins

PluginComponent {
    id: root

    readonly property string readCmdId: "camOverlay.read." + Date.now() + "." + Math.random().toString(36).slice(2)
    readonly property string writeCmdId: "camOverlay.write." + Date.now() + "." + Math.random().toString(36).slice(2)

    property string mode: "none"   // "none" | "reindeer" | "santa" | "stars" | "pelican"
    property bool streaming: false

    popoutWidth: 196
    pillRightClickAction: () => root.cycleMode()

    function setMode(m) {
        root.mode = m;
        const cmd = "rt=\"${XDG_RUNTIME_DIR:-/run/user/$(id -u)}\"; "
            + "printf '%s\\n' '" + m + "' > \"$rt/cam-overlay.mode.tmp\" && "
            + "mv \"$rt/cam-overlay.mode.tmp\" \"$rt/cam-overlay.mode\"";
        Proc.runCommand(writeCmdId, ["/bin/sh", "-c", cmd], () => {}, 20, 2000, root);
    }

    function cycleMode() {
        if (root.mode === "none") setMode("reindeer");
        else if (root.mode === "reindeer") setMode("santa");
        else if (root.mode === "santa") setMode("stars");
        else if (root.mode === "stars") setMode("pelican");
        else setMode("none");
    }

    function pollState() {
        const cmd = "rt=\"${XDG_RUNTIME_DIR:-/run/user/$(id -u)}\"; "
            + "printf '%s\\n' \"$(cat \"$rt/cam-overlay.mode\" 2>/dev/null || echo none)\"; "
            + "for f in \"$rt\"/cam-overlay-*.status; do [ -f \"$f\" ] && cat \"$f\"; done";
        Proc.runCommand(readCmdId, ["/bin/sh", "-c", cmd], (stdout, exitCode) => {
            if (exitCode !== 0 || !stdout) return;
            const lines = stdout.trim().split("\n");
            if (lines.length >= 1) {
                const m = lines[0].trim();
                if (m === "none" || m === "reindeer" || m === "santa" || m === "stars" || m === "pelican")
                    root.mode = m;
            }
            let active = false;
            for (let i = 1; i < lines.length; i++) {
                try {
                    const st = JSON.parse(lines[i]);
                    if (st && st.streaming) active = true;
                } catch (e) {}
            }
            root.streaming = active;
        }, 50, 2000, root);
    }

    Component.onDestruction: {
        Proc.release(readCmdId);
        Proc.release(writeCmdId);
    }

    Timer {
        interval: 1500
        running: true
        repeat: true
        triggeredOnStart: true
        onTriggered: root.pollState()
    }

    // Simple camera glyph pill (never expands with status text)
    horizontalBarPill: Component {
        DankIcon {
            name: "videocam"
            size: root.iconSize
            color: root.streaming
                ? "#9ece6a"
                : (root.mode === "none" ? Theme.widgetIconColor : Theme.primary)
            filled: root.streaming || root.mode !== "none"
        }
    }

    verticalBarPill: Component {
        DankIcon {
            name: "videocam"
            size: root.iconSize
            color: root.streaming
                ? "#9ece6a"
                : (root.mode === "none" ? Theme.widgetIconColor : Theme.primary)
            filled: root.streaming || root.mode !== "none"
        }
    }

    // Minimal selector popout: None / Reindeer / Santa / Looney Stars / Pelican Bicycle
    popoutContent: Component {
        Column {
            width: parent ? parent.width : 180
            spacing: 6

            StyledText {
                text: "Camera Overlay"
                font.pixelSize: Theme.fontSizeMedium
                font.weight: Font.DemiBold
                color: Theme.surfaceText
                leftPadding: 4
                bottomPadding: 2
            }

            Repeater {
                model: [
                    { id: "none",     title: "None" },
                    { id: "reindeer", title: "Reindeer" },
                    { id: "santa",    title: "Santa" },
                    { id: "stars",    title: "Looney Stars" },
                    { id: "pelican",  title: "Pelican Bicycle" }
                ]

                delegate: Rectangle {
                    required property var modelData
                    readonly property bool selected: root.mode === modelData.id

                    width: parent.width
                    height: 34
                    radius: Theme.cornerRadius
                    color: selected
                        ? Qt.rgba(Theme.primary.r, Theme.primary.g, Theme.primary.b, 0.22)
                        : (ma.containsMouse ? Qt.rgba(Theme.surfaceText.r, Theme.surfaceText.g, Theme.surfaceText.b, 0.08) : "transparent")
                    border.width: selected ? 1 : 0
                    border.color: selected ? Theme.primary : "transparent"

                    StyledText {
                        text: modelData.title
                        font.pixelSize: Theme.fontSizeSmall + 1
                        font.weight: selected ? Font.DemiBold : Font.Normal
                        color: selected ? Theme.primary : Theme.surfaceText
                        anchors.verticalCenter: parent.verticalCenter
                        anchors.left: parent.left
                        anchors.leftMargin: 12
                    }

                    DankIcon {
                        name: "check"
                        size: 16
                        color: Theme.primary
                        visible: selected
                        anchors.verticalCenter: parent.verticalCenter
                        anchors.right: parent.right
                        anchors.rightMargin: 10
                    }

                    MouseArea {
                        id: ma
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: root.setMode(modelData.id)
                    }
                }
            }
        }
    }
}
