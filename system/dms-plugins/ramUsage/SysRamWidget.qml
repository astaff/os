import QtQuick
import qs.Common
import qs.Services
import qs.Widgets
import qs.Modules.Plugins

PluginComponent {
    id: root

    property var popoutService: null

    readonly property string scriptPath: Qt.resolvedUrl("read_ram.py").toString().replace(/^file:\/\//, "")
    readonly property string fetchCommandId: "ramUsage.read." + Date.now() + "." + Math.random().toString(36).slice(2)
    property var reading: null
    property bool loading: false
    property bool stale: false
    property string loadError: ""
    property int failStreak: 0

    readonly property int refreshSeconds: Math.max(1, pluginData.refreshSeconds ?? 3)
    readonly property int amberAt: pluginData.amberAt ?? 80
    readonly property int redAt: pluginData.redAt ?? 90

    readonly property bool hasReading: reading !== null && reading !== undefined
    readonly property real pct: hasReading ? reading.pct : 0

    popoutWidth: 340
    pillClickAction: (x, y, width, section, screen) => {
        if (PopoutService.processListPopout) {
            PopoutService.toggleProcessList(x, y, width, section, screen);
        } else if (PopoutService.processListPopoutLoader) {
            PopoutService.processListPopoutLoader.active = true;
            Qt.callLater(() => PopoutService.openProcessList(x, y, width, section, screen));
        } else {
            PopoutService.toggleProcessListModal();
        }
    }
    pillRightClickAction: () => root.refresh()

    function pctColor(p) {
        if (p === null || p === undefined)
            return Theme.surfaceVariantText;
        if (p >= redAt)
            return Theme.error;
        if (p >= amberAt)
            return Theme.warning;
        return Theme.surfaceText;
    }

    function fmtBytes(b) {
        if (b === null || b === undefined)
            return "–";
        const gb = b / 1073741824;
        if (gb >= 1)
            return gb.toFixed(1) + " GB";
        return Math.max(1, Math.round(b / 1048576)) + " MB";
    }

    function fmtPct(p) {
        if (p === null || p === undefined)
            return "–";
        return Math.round(p) + "%";
    }

    function refresh() {
        if (loading)
            return;
        loading = true;
        watchdog.restart();
        Proc.runCommand(fetchCommandId, ["@python3@", "-I", scriptPath], (stdout, exitCode) => {
            watchdog.stop();
            loading = false;
            let parsed = null;
            try {
                parsed = JSON.parse(stdout);
                if (!parsed || !parsed.ok)
                    parsed = null;
            } catch (e) {
                parsed = null;
            }
            if (!parsed) {
                stale = true;
                failStreak = Math.min(failStreak + 1, 6);
                loadError = "memory read failed (exit " + exitCode + ")";
                return;
            }
            reading = parsed;
            stale = false;
            failStreak = 0;
            loadError = "";
        }, 100, 10000, root);
    }

    Component.onDestruction: Proc.release(fetchCommandId)

    Timer {
        id: pollTimer
        interval: root.stale ? Math.min(30000, root.refreshSeconds * 1000 * Math.pow(2, Math.min(root.failStreak, 3))) : root.refreshSeconds * 1000
        running: true
        repeat: true
        triggeredOnStart: true
        onTriggered: root.refresh()
    }

    Timer {
        id: watchdog
        interval: 12000
        repeat: false
        onTriggered: {
            root.loading = false;
            root.stale = true;
            root.loadError = "memory read timed out";
        }
    }

    TextMetrics {
        id: pctMetrics
        font.pixelSize: Theme.fontSizeSmall
        text: "100%"
    }

    horizontalBarPill: Component {
        Row {
            spacing: Theme.spacingS
            opacity: root.stale ? 0.55 : 1

            StyledText {
                text: "RAM"
                font.pixelSize: Theme.fontSizeSmall - 1
                font.weight: Font.Medium
                color: root.pctColor(root.hasReading ? root.pct : null)
                anchors.verticalCenter: parent.verticalCenter
            }

            StyledText {
                width: Math.ceil(pctMetrics.advanceWidth)
                horizontalAlignment: Text.AlignRight
                text: root.hasReading ? root.fmtPct(root.pct) : "–"
                font.pixelSize: Theme.fontSizeSmall
                color: root.pctColor(root.hasReading ? root.pct : null)
                anchors.verticalCenter: parent.verticalCenter
            }
        }
    }

    verticalBarPill: Component {
        Column {
            spacing: 2
            opacity: root.stale ? 0.55 : 1

            StyledText {
                text: "RAM"
                font.pixelSize: Theme.fontSizeSmall - 2
                color: root.pctColor(root.hasReading ? root.pct : null)
                anchors.horizontalCenter: parent.horizontalCenter
            }

            StyledText {
                text: root.hasReading ? root.fmtPct(root.pct) : "–"
                font.pixelSize: Theme.fontSizeSmall - 2
                color: root.pctColor(root.hasReading ? root.pct : null)
                anchors.horizontalCenter: parent.horizontalCenter
            }
        }
    }

    popoutContent: Component {
        PopoutComponent {
            headerText: "Memory"
            detailsText: root.loadError ? root.loadError : ("Updated every " + root.refreshSeconds + " s")
            showCloseButton: true

            Column {
                width: parent.width
                spacing: Theme.spacingS

                StyledRect {
                    width: parent.width
                    radius: Theme.cornerRadius
                    color: Theme.surfaceContainerHigh
                    implicitHeight: memCol.implicitHeight + Theme.spacingM * 2

                    Column {
                        id: memCol
                        x: Theme.spacingM
                        y: Theme.spacingM
                        width: parent.width - Theme.spacingM * 2
                        spacing: Theme.spacingS

                        StyledText {
                            width: parent.width
                            text: "Used"
                            font.pixelSize: Theme.fontSizeSmall
                            color: Theme.surfaceVariantText
                        }

                        Row {
                            width: parent.width

                            StyledText {
                                text: root.hasReading ? root.fmtBytes(root.reading.used) : "–"
                                font.pixelSize: Theme.fontSizeMedium
                                font.weight: Font.Bold
                                color: Theme.surfaceText
                                anchors.verticalCenter: parent.verticalCenter
                            }

                            StyledText {
                                anchors.right: parent.right
                                anchors.verticalCenter: parent.verticalCenter
                                text: root.hasReading ? ("of " + root.fmtBytes(root.reading.total)) : ""
                                font.pixelSize: Theme.fontSizeSmall
                                color: Theme.surfaceVariantText
                            }
                        }

                        Rectangle {
                            width: parent.width
                            height: 8
                            radius: 4
                            color: Theme.withAlpha(Theme.surfaceVariantText, 0.2)

                            Rectangle {
                                width: parent.width * Math.max(0, Math.min(1, root.hasReading ? root.pct / 100 : 0))
                                height: parent.height
                                radius: parent.radius
                                color: root.pctColor(root.hasReading ? root.pct : null)
                            }
                        }

                        Item {
                            width: parent.width
                            height: freeLbl.implicitHeight

                            StyledText {
                                id: freeLbl
                                anchors.left: parent.left
                                text: root.hasReading ? ("Free  " + root.fmtBytes(root.reading.available)) : "–"
                                font.pixelSize: Theme.fontSizeSmall
                                color: Theme.surfaceVariantText
                            }

                            StyledText {
                                anchors.right: parent.right
                                text: root.hasReading ? root.fmtPct(root.pct) : "–"
                                font.pixelSize: Theme.fontSizeSmall
                                font.weight: Font.Bold
                                color: root.pctColor(root.hasReading ? root.pct : null)
                            }
                        }

                        StyledText {
                            width: parent.width
                            text: root.hasReading ? ("Swap  " + root.fmtBytes(root.reading.swap_used) + " / " + root.fmtBytes(root.reading.swap_total)) : "–"
                            font.pixelSize: Theme.fontSizeSmall - 1
                            color: Theme.surfaceVariantText
                        }
                    }
                }
            }
        }
    }
}
