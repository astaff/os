import QtQuick
import qs.Common
import qs.Widgets
import qs.Modules.Plugins

PluginComponent {
    id: root

    property var popoutService: null

    readonly property string scriptPath: Qt.resolvedUrl("read_temps.py").toString().replace(/^file:\/\//, "")
    readonly property string fetchCommandId: "sysTemp.read." + Date.now() + "." + Math.random().toString(36).slice(2)
    property var reading: null
    property bool loading: false
    property bool stale: false
    property string loadError: ""
    property int failStreak: 0

    readonly property int refreshSeconds: Math.max(1, pluginData.refreshSeconds ?? 3)
    readonly property int amberAt: pluginData.amberAt ?? 70
    readonly property int redAt: pluginData.redAt ?? 85

    popoutWidth: 360
    pillRightClickAction: () => root.refresh()

    function tempColor(t) {
        if (t === null || t === undefined)
            return Theme.surfaceVariantText;
        if (t >= redAt)
            return Theme.error;
        if (t >= amberAt)
            return Theme.warning;
        return Theme.surfaceText;
    }

    function fmtTemp(t) {
        if (t === null || t === undefined)
            return "–";
        return Math.round(t) + "°";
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
                loadError = "sensor read failed (exit " + exitCode + ")";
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
            root.loadError = "sensor read timed out";
        }
    }

    TextMetrics {
        id: tempMetrics
        font.pixelSize: Theme.fontSizeSmall
        text: "100°"
    }

    horizontalBarPill: Component {
        Row {
            spacing: Theme.spacingS
            opacity: root.stale ? 0.55 : 1

            Row {
                spacing: 4
                anchors.verticalCenter: parent.verticalCenter

                StyledText {
                    text: "CPU"
                    font.pixelSize: Theme.fontSizeSmall - 1
                    font.weight: Font.Medium
                    color: root.tempColor(root.reading ? root.reading.cpu : null)
                    anchors.verticalCenter: parent.verticalCenter
                }

                StyledText {
                    width: Math.ceil(tempMetrics.advanceWidth)
                    horizontalAlignment: Text.AlignRight
                    text: root.fmtTemp(root.reading ? root.reading.cpu : null)
                    font.pixelSize: Theme.fontSizeSmall
                    color: root.tempColor(root.reading ? root.reading.cpu : null)
                    anchors.verticalCenter: parent.verticalCenter
                }
            }

            Row {
                spacing: 4
                anchors.verticalCenter: parent.verticalCenter

                StyledText {
                    text: "GPU"
                    font.pixelSize: Theme.fontSizeSmall - 1
                    font.weight: Font.Medium
                    color: root.tempColor(root.reading ? root.reading.gpu : null)
                    anchors.verticalCenter: parent.verticalCenter
                }

                StyledText {
                    width: Math.ceil(tempMetrics.advanceWidth)
                    horizontalAlignment: Text.AlignRight
                    text: root.fmtTemp(root.reading ? root.reading.gpu : null)
                    font.pixelSize: Theme.fontSizeSmall
                    color: root.tempColor(root.reading ? root.reading.gpu : null)
                    anchors.verticalCenter: parent.verticalCenter
                }
            }
        }
    }

    verticalBarPill: Component {
        Column {
            spacing: 2
            opacity: root.stale ? 0.55 : 1

            StyledText {
                text: "CPU " + root.fmtTemp(root.reading ? root.reading.cpu : null)
                font.pixelSize: Theme.fontSizeSmall - 2
                color: root.tempColor(root.reading ? root.reading.cpu : null)
                anchors.horizontalCenter: parent.horizontalCenter
            }

            StyledText {
                text: "GPU " + root.fmtTemp(root.reading ? root.reading.gpu : null)
                font.pixelSize: Theme.fontSizeSmall - 2
                color: root.tempColor(root.reading ? root.reading.gpu : null)
                anchors.horizontalCenter: parent.horizontalCenter
            }
        }
    }

    Component {
        id: tempDial

        StyledRect {
            id: dialCard
            property string title: ""
            property var tempVal: null
            property var avgVal: null
            readonly property real frac: tempVal !== null && tempVal !== undefined
                ? Math.max(0, Math.min(1, (tempVal - 20) / 80))
                : 0
            readonly property color dialColor: tempVal !== null && tempVal !== undefined
                ? (tempVal >= root.redAt ? Theme.error : (tempVal >= root.amberAt ? Theme.warning : Theme.primary))
                : Theme.surfaceVariantText

            radius: Theme.cornerRadius
            color: Theme.surfaceContainerHigh
            implicitHeight: dialCol.implicitHeight + Theme.spacingM * 2

            Column {
                id: dialCol
                x: Theme.spacingM
                y: Theme.spacingM
                width: parent.width - Theme.spacingM * 2
                spacing: Theme.spacingXS

                Row {
                    spacing: 5
                    anchors.horizontalCenter: parent.horizontalCenter

                    StyledText {
                        text: dialCard.title
                        font.pixelSize: Theme.fontSizeMedium
                        font.weight: Font.Bold
                        color: Theme.surfaceText
                        anchors.verticalCenter: parent.verticalCenter
                    }
                }

                Item {
                    width: 112
                    height: 96
                    anchors.horizontalCenter: parent.horizontalCenter

                    Canvas {
                        id: arcCanvas
                        anchors.fill: parent
                        antialiasing: true

                        property real progress: dialCard.frac
                        property color strokeColor: dialCard.dialColor
                        property color trackColor: Theme.withAlpha(Theme.surfaceVariantText, 0.22)

                        onProgressChanged: requestPaint()
                        onStrokeColorChanged: requestPaint()
                        onTrackColorChanged: requestPaint()

                        onPaint: {
                            const ctx = getContext("2d");
                            ctx.reset();
                            const cx = width / 2;
                            const cy = height / 2 + 8;
                            const r = 42;
                            const startAngle = Math.PI * 0.75;   // 135 deg
                            const sweep = Math.PI * 1.5;         // 270 deg

                            ctx.lineWidth = 8;
                            ctx.lineCap = "round";

                            ctx.beginPath();
                            ctx.strokeStyle = trackColor;
                            ctx.arc(cx, cy, r, startAngle, startAngle + sweep, false);
                            ctx.stroke();

                            if (progress > 0.005) {
                                ctx.beginPath();
                                ctx.strokeStyle = strokeColor;
                                ctx.arc(cx, cy, r, startAngle, startAngle + sweep * progress, false);
                                ctx.stroke();
                            }
                        }
                    }

                    Column {
                        anchors.centerIn: parent
                        anchors.verticalCenterOffset: 6
                        spacing: 1

                        StyledText {
                            anchors.horizontalCenter: parent.horizontalCenter
                            text: dialCard.tempVal !== null && dialCard.tempVal !== undefined
                                ? Math.round(dialCard.tempVal) + "°"
                                : "–"
                            font.pixelSize: 22
                            font.weight: Font.Bold
                            color: dialCard.dialColor
                        }

                        StyledText {
                            anchors.horizontalCenter: parent.horizontalCenter
                            visible: dialCard.avgVal !== null && dialCard.avgVal !== undefined
                            text: dialCard.avgVal !== null && dialCard.avgVal !== undefined
                                ? ("avg " + Math.round(dialCard.avgVal) + "°")
                                : ""
                            font.pixelSize: Theme.fontSizeSmall - 1
                            color: Theme.surfaceVariantText
                        }
                    }
                }
            }
        }
    }

    popoutContent: Component {
        PopoutComponent {
            headerText: "Temperatures"
            detailsText: root.loadError ? root.loadError : ("Updated every " + root.refreshSeconds + " s")
            showCloseButton: true

            Column {
                width: parent.width
                spacing: Theme.spacingS

                Row {
                    width: parent.width
                    spacing: Theme.spacingS

                    Loader {
                        width: (parent.width - Theme.spacingS) / 2
                        sourceComponent: tempDial
                        onLoaded: {
                            item.width = Qt.binding(() => width);
                            item.title = "CPU";
                            item.tempVal = Qt.binding(() => root.reading ? root.reading.cpu : null);
                            item.avgVal = Qt.binding(() => root.reading ? root.reading.cpu_avg : null);
                        }
                    }

                    Loader {
                        width: (parent.width - Theme.spacingS) / 2
                        sourceComponent: tempDial
                        onLoaded: {
                            item.width = Qt.binding(() => width);
                            item.title = "GPU";
                            item.tempVal = Qt.binding(() => root.reading ? root.reading.gpu : null);
                            item.avgVal = Qt.binding(() => root.reading ? root.reading.gpu_avg : null);
                        }
                    }
                }

                StyledRect {
                    visible: root.reading && root.reading.extras && root.reading.extras.length > 0
                    width: parent.width
                    radius: Theme.cornerRadius
                    color: Theme.surfaceContainerHigh
                    implicitHeight: extrasCol.implicitHeight + Theme.spacingM * 2

                    Column {
                        id: extrasCol
                        x: Theme.spacingM
                        y: Theme.spacingM
                        width: parent.width - Theme.spacingM * 2
                        spacing: Theme.spacingS

                        StyledText {
                            text: "Board Sensors"
                            font.pixelSize: Theme.fontSizeSmall
                            font.weight: Font.Bold
                            color: Theme.surfaceVariantText
                        }

                        Repeater {
                            model: root.reading ? (root.reading.extras || []) : []

                            delegate: Column {
                                required property var modelData
                                width: extrasCol.width
                                spacing: 3

                                Item {
                                    width: parent.width
                                    height: exLbl.implicitHeight

                                    StyledText {
                                        id: exLbl
                                        anchors.left: parent.left
                                        text: modelData.label
                                        font.pixelSize: Theme.fontSizeSmall
                                        color: Theme.surfaceText
                                    }

                                    StyledText {
                                        anchors.right: parent.right
                                        text: modelData.temp.toFixed(1) + " °C"
                                        font.pixelSize: Theme.fontSizeSmall
                                        font.weight: Font.Medium
                                        color: root.tempColor(modelData.temp)
                                    }
                                }

                                Rectangle {
                                    width: parent.width
                                    height: 4
                                    radius: 2
                                    color: Theme.withAlpha(Theme.surfaceVariantText, 0.2)

                                    Rectangle {
                                        width: parent.width * Math.max(0, Math.min(1, (modelData.temp - 20) / 80))
                                        height: parent.height
                                        radius: parent.radius
                                        color: modelData.temp >= root.redAt ? Theme.error : (modelData.temp >= root.amberAt ? Theme.warning : Theme.primary)
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}
