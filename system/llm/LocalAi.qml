pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import Quickshell.Wayland

ShellRoot {
    id: root

    readonly property string pyBin: Quickshell.env("OS_QWEN_PY") || "python3"
    readonly property string pyScript: Quickshell.env("OS_QWEN_SCRIPT") || ""
    readonly property bool isWelcome: Quickshell.env("OS_QWEN_WELCOME") === "1"
    readonly property bool manageOnly: Quickshell.env("OS_QWEN_MANAGE") === "1"
    readonly property bool forceFlag: Quickshell.env("OS_QWEN_FORCE") === "1"

    // Tokyo Night Storm palette (matches /etc/os/.config/dms/themes/tokyoNightStorm/theme.json)
    readonly property color cBg: "#1f2335"
    readonly property color cSurface: "#24283b"
    readonly property color cCard: "#292e42"
    readonly property color cCardHi: "#343b58"
    readonly property color cBorder: "#3b4261"
    readonly property color cOutline: "#565f89"
    readonly property color cText: "#c0caf5"
    readonly property color cMuted: "#a9b1d6"
    readonly property color cDim: "#737aa2"
    readonly property color cPrimary: "#7aa2f7"
    readonly property color cCyan: "#7dcfff"
    readonly property color cPurple: "#bb9af7"
    readonly property color cGreen: "#9ece6a"
    readonly property color cAmber: "#e0af68"
    readonly property color cRed: "#f7768e"

    // "loading" | "consent" | "downloading" | "stopped" | "starting" | "running"
    property string viewState: "loading"
    readonly property bool windowVisible: viewState !== "loading"

    // Model & storage metadata
    property string modelTitle: "Qwen4-35B-A3B"
    property string modelQuant: "UD-Q4_K_XL"
    property string modelPath: ""
    property real weightsGb: 38.3
    property int ctxTokens: 131072
    property bool hasVision: true
    property bool hasMtp: true

    // Server telemetry
    property string serverUrl: "http://127.0.0.1:8080"
    property string apiUrl: "http://127.0.0.1:8080/v1"
    property string memoryText: ""
    property string elapsedText: "0.0s"
    property int loadStep: 0
    property real smoothProgress: 0.0
    property string statusHeadline: "Starting Local AI…"
    property string logLine: ""
    property bool autoOpenChat: true
    property bool webuiOk: false
    property string errorBanner: ""

    // Unified memory sufficiency & hardware acceleration telemetry
    property string accelLabel: "Apple Silicon AGX GPU"
    property string accelStepLabel: "Attach Apple Silicon AGX GPU"
    property real ramTotalGb: 0.0
    property real requiredRamGb: 48.0
    property bool memoryOk: true
    property string memoryWarning: ""
    property bool forceLowMem: false
    readonly property bool canLaunch: root.memoryOk || root.forceLowMem

    // Download telemetry
    property real dlDoneGb: 0.0
    property real dlTotalGb: 38.3
    property real dlRemainingGb: 38.3
    property real dlFreeGb: 0.0
    property bool dlSpaceOk: true
    property bool dlActive: false
    property real dlFraction: 0.0
    property string dlSpeedText: ""
    property string dlEtaText: ""
    property string dlShardLabel: ""

    property bool pulseBright: true

    readonly property var startupSteps: [
        root.accelStepLabel,
        "Map Qwen4-35B-A3B GGUF weights into unified memory",
        "Load multimodal projector & optional speculative head",
        "Verify HTTP API & Llama Chat Web UI (200 OK)"
    ]

    Behavior on smoothProgress {
        NumberAnimation {
            duration: 240
            easing.type: Easing.OutCubic
        }
    }

    Behavior on dlFraction {
        NumberAnimation {
            duration: 240
            easing.type: Easing.OutCubic
        }
    }

    Timer {
        interval: 750
        running: root.viewState === "starting" || (root.viewState === "downloading" && root.dlActive)
        repeat: true
        onTriggered: root.pulseBright = !root.pulseBright
    }

    Timer {
        id: quitTimer
        interval: 80
        onTriggered: Qt.quit()
    }

    function sendCmd(obj) {
        if (backend.running)
            backend.write(JSON.stringify(obj) + "\n");
    }

    function closeApp() {
        if (root.isWelcome && root.viewState === "consent")
            root.sendCmd({ cmd: "dismiss_welcome" });
        else
            root.sendCmd({ cmd: "quit" });
        quitTimer.restart();
    }

    Process {
        id: backend
        command: {
            const args = [root.pyBin, "-I", "-B", "-u", root.pyScript, "backend"];
            if (root.isWelcome)
                args.push("--welcome");
            if (root.manageOnly)
                args.push("--manage");
            if (root.forceFlag)
                args.push("--force");
            return args;
        }
        stdinEnabled: true
        running: root.pyScript.length > 0
        stdout: SplitParser {
            splitMarker: "\n"
            onRead: line => root.handleBackendEvent(line)
        }
        onExited: Qt.quit()
    }

    function handleBackendEvent(line) {
        let msg;
        try {
            msg = JSON.parse(line);
        } catch (e) {
            return;
        }

        if (msg.event === "close") {
            Qt.quit();
            return;
        }

        if (msg.event !== "state")
            return;

        if (msg.model) {
            root.modelTitle = msg.model.title || "Qwen4-35B-A3B";
            root.modelQuant = msg.model.quant || "UD-Q4_K_XL";
            root.modelPath = msg.model.path || "";
            root.weightsGb = msg.model.weights_gb !== undefined ? msg.model.weights_gb : 38.3;
            root.ctxTokens = msg.model.ctx || 131072;
            root.hasVision = !!msg.model.has_vision;
            root.hasMtp = !!msg.model.has_mtp;
        }

        if (msg.accel) {
            root.accelLabel = msg.accel.label || "Apple Silicon AGX GPU";
            root.accelStepLabel = msg.accel.step_label || "Attach Apple Silicon AGX GPU";
        }

        if (msg.memory) {
            root.ramTotalGb = msg.memory.ram_total_gb !== undefined ? msg.memory.ram_total_gb : 0.0;
            root.requiredRamGb = msg.memory.required_ram_gb !== undefined ? msg.memory.required_ram_gb : 48.0;
            root.memoryOk = msg.memory.memory_ok !== undefined ? !!msg.memory.memory_ok : true;
            root.memoryWarning = msg.memory.warning || "";
            root.forceLowMem = !!msg.memory.force_low_mem;
        }

        if (msg.server) {
            root.serverUrl = msg.server.url || "http://127.0.0.1:8080";
            root.apiUrl = (root.serverUrl + "/v1");
            root.memoryText = msg.server.memory_text || "";
            root.elapsedText = msg.server.elapsed_text || "";
            root.loadStep = msg.server.step !== undefined ? msg.server.step : 0;
            root.smoothProgress = msg.server.progress !== undefined ? msg.server.progress : 0.0;
            root.statusHeadline = msg.server.headline || "Starting Local AI…";
            root.logLine = msg.server.log_line || "";
            root.autoOpenChat = msg.server.auto_open !== undefined ? !!msg.server.auto_open : root.autoOpenChat;
            root.webuiOk = !!msg.server.webui_ok;
        }

        if (msg.download) {
            root.dlDoneGb = msg.download.done_gb !== undefined ? msg.download.done_gb : 0.0;
            root.dlTotalGb = msg.download.total_gb !== undefined ? msg.download.total_gb : 38.3;
            root.dlRemainingGb = msg.download.remaining_gb !== undefined ? msg.download.remaining_gb : 38.3;
            root.dlFreeGb = msg.download.free_gb !== undefined ? msg.download.free_gb : 0.0;
            root.dlSpaceOk = msg.download.space_ok !== undefined ? !!msg.download.space_ok : true;
            root.dlActive = !!msg.download.active;
            root.dlFraction = msg.download.fraction !== undefined ? msg.download.fraction : 0.0;
            root.dlSpeedText = msg.download.speed_text || "";
            root.dlEtaText = msg.download.eta_text || "";
            root.dlShardLabel = msg.download.shard_label || "";
        }

        root.errorBanner = msg.error || "";
        root.viewState = msg.view || "stopped";
    }

    PanelWindow {
        id: panel
        screen: Quickshell.screens.length > 0 ? Quickshell.screens[0] : null
        visible: root.windowVisible
        color: "transparent"

        WlrLayershell.namespace: "dms:local-ai"
        WlrLayershell.layer: WlrLayer.Overlay
        WlrLayershell.exclusiveZone: -1
        WlrLayershell.keyboardFocus: root.windowVisible ? WlrKeyboardFocus.Exclusive : WlrKeyboardFocus.None

        anchors {
            top: true
            bottom: true
            left: true
            right: true
        }

        FocusScope {
            anchors.fill: parent
            focus: true

            Keys.onEscapePressed: root.closeApp()

            Keys.onReturnPressed: {
                if (root.viewState === "running" && root.webuiOk)
                    root.sendCmd({ cmd: "open_chat" });
                else if (root.viewState === "stopped" && root.canLaunch)
                    root.sendCmd({ cmd: "start_server", auto_open: true });
                else if (root.viewState === "consent" && root.dlSpaceOk)
                    root.sendCmd({ cmd: "start_download" });
            }

            // Scrim backdrop
            Rectangle {
                anchors.fill: parent
                color: "#94131520"

                MouseArea {
                    anchors.fill: parent
                    onClicked: {
                        if (root.viewState !== "starting")
                            root.closeApp();
                    }
                }
            }

            // Centered Tokyo Night Storm Modal Sheet
            Rectangle {
                id: sheet
                width: 548
                implicitHeight: mainCol.implicitHeight + 48
                anchors.centerIn: parent
                radius: 18
                color: root.cSurface
                border.width: 1
                border.color: root.cBorder

                MouseArea {
                    anchors.fill: parent
                }

                ColumnLayout {
                    id: mainCol
                    anchors {
                        top: parent.top
                        left: parent.left
                        right: parent.right
                        margins: 24
                    }
                    spacing: 16

                    // ── Top Bar ─────────────────────────────────────────────
                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 12

                        Rectangle {
                            width: 36
                            height: 36
                            radius: 10
                            color: root.viewState === "running" ? "#229ece6a" : "#227aa2f7"
                            border.width: 1
                            border.color: root.viewState === "running" ? "#559ece6a" : "#447aa2f7"

                            Text {
                                anchors.centerIn: parent
                                text: "✦"
                                color: root.viewState === "running" ? root.cGreen : root.cCyan
                                font.pixelSize: 17
                                font.weight: Font.Bold
                            }
                        }

                        ColumnLayout {
                            Layout.fillWidth: true
                            spacing: 1

                            Text {
                                text: "Local AI"
                                color: root.cText
                                font.pixelSize: 18
                                font.weight: Font.DemiBold
                            }

                            Text {
                                text: root.accelLabel
                                color: root.cDim
                                font.pixelSize: 12
                            }
                        }

                        // Close button
                        Rectangle {
                            width: 28
                            height: 28
                            radius: 8
                            color: closeMouse.containsMouse ? root.cCardHi : "transparent"

                            Text {
                                anchors.centerIn: parent
                                text: "✕"
                                color: root.cMuted
                                font.pixelSize: 13
                            }

                            MouseArea {
                                id: closeMouse
                                anchors.fill: parent
                                hoverEnabled: true
                                cursorShape: Qt.PointingHandCursor
                                onClicked: root.closeApp()
                            }
                        }
                    }

                    // Error banner (if any)
                    Rectangle {
                        visible: root.errorBanner.length > 0
                        Layout.fillWidth: true
                        implicitHeight: errText.implicitHeight + 18
                        radius: 10
                        color: "#26f7768e"
                        border.width: 1
                        border.color: "#55f7768e"

                        Text {
                            id: errText
                            anchors {
                                left: parent.left
                                right: parent.right
                                verticalCenter: parent.verticalCenter
                                margins: 12
                            }
                            text: root.errorBanner
                            color: root.cRed
                            font.pixelSize: 13
                            wrapMode: Text.WordWrap
                        }
                    }

                    // Low unified memory warning banner
                    Rectangle {
                        visible: !root.memoryOk && root.memoryWarning.length > 0 && root.viewState !== "running"
                        Layout.fillWidth: true
                        implicitHeight: memWarnText.implicitHeight + 18
                        radius: 10
                        color: root.forceLowMem ? "#24e0af68" : "#26f7768e"
                        border.width: 1
                        border.color: root.forceLowMem ? "#66e0af68" : "#55f7768e"

                        Text {
                            id: memWarnText
                            anchors {
                                left: parent.left
                                right: parent.right
                                verticalCenter: parent.verticalCenter
                                margins: 12
                            }
                            text: root.forceLowMem
                                ? (root.memoryWarning + " Override active (--force / OS_QWEN_ALLOW_LOW_MEM=1).")
                                : (root.memoryWarning + " Launch disabled before OOM; pass --force or set OS_QWEN_ALLOW_LOW_MEM=1 to override.")
                            color: root.forceLowMem ? root.cAmber : root.cRed
                            font.pixelSize: 12
                            wrapMode: Text.WordWrap
                        }
                    }

                    // ── Model Summary Card (shown whenever weights exist) ───
                    Rectangle {
                        visible: root.viewState === "starting" || root.viewState === "running" || root.viewState === "stopped"
                        Layout.fillWidth: true
                        implicitHeight: modelCol.implicitHeight + 24
                        radius: 12
                        color: root.cCard
                        border.width: 1
                        border.color: root.cBorder

                        ColumnLayout {
                            id: modelCol
                            anchors {
                                top: parent.top
                                left: parent.left
                                right: parent.right
                                margins: 12
                            }
                            spacing: 8

                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 8

                                Text {
                                    Layout.fillWidth: true
                                    text: root.modelTitle
                                    color: root.cText
                                    font.pixelSize: 15
                                    font.weight: Font.DemiBold
                                }

                                Rectangle {
                                    implicitWidth: quantTxt.implicitWidth + 14
                                    height: 22
                                    radius: 6
                                    color: "#247aa2f7"
                                    border.width: 1
                                    border.color: "#4d7aa2f7"

                                    Text {
                                        id: quantTxt
                                        anchors.centerIn: parent
                                        text: root.modelQuant
                                        color: root.cCyan
                                        font.pixelSize: 11
                                        font.weight: Font.DemiBold
                                    }
                                }
                            }

                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 6

                                Rectangle {
                                    implicitWidth: szTxt.implicitWidth + 12
                                    height: 20
                                    radius: 5
                                    color: root.cBg
                                    Text {
                                        id: szTxt
                                        anchors.centerIn: parent
                                        text: root.weightsGb.toFixed(1) + " GB GGUF"
                                        color: root.cMuted
                                        font.pixelSize: 11
                                    }
                                }

                                Rectangle {
                                    implicitWidth: ctxTxt.implicitWidth + 12
                                    height: 20
                                    radius: 5
                                    color: root.cBg
                                    Text {
                                        id: ctxTxt
                                        anchors.centerIn: parent
                                        text: Math.round(root.ctxTokens / 1024) + "K Context"
                                        color: root.cMuted
                                        font.pixelSize: 11
                                    }
                                }

                                Rectangle {
                                    visible: root.hasVision
                                    implicitWidth: visTxt.implicitWidth + 12
                                    height: 20
                                    radius: 5
                                    color: "#22bb9af7"
                                    Text {
                                        id: visTxt
                                        anchors.centerIn: parent
                                        text: "Vision + Video"
                                        color: root.cPurple
                                        font.pixelSize: 11
                                        font.weight: Font.Medium
                                    }
                                }

                                Rectangle {
                                    visible: root.hasMtp
                                    implicitWidth: mtpTxt.implicitWidth + 12
                                    height: 20
                                    radius: 5
                                    color: "#209ece6a"
                                    Text {
                                        id: mtpTxt
                                        anchors.centerIn: parent
                                        text: "MTP Speculative"
                                        color: root.cGreen
                                        font.pixelSize: 11
                                        font.weight: Font.Medium
                                    }
                                }

                                Rectangle {
                                    visible: root.ramTotalGb > 0
                                    implicitWidth: ramPillTxt.implicitWidth + 12
                                    height: 20
                                    radius: 5
                                    color: root.memoryOk ? root.cBg : "#26f7768e"
                                    Text {
                                        id: ramPillTxt
                                        anchors.centerIn: parent
                                        text: root.ramTotalGb.toFixed(1) + " / " + root.requiredRamGb.toFixed(0) + " GiB RAM"
                                        color: root.memoryOk ? root.cMuted : root.cRed
                                        font.pixelSize: 11
                                    }
                                }

                                Item { Layout.fillWidth: true }
                            }
                        }
                    }

                    // ════════════════════════════════════════════════════════
                    // VIEW 1: STARTING / GPU LOADING FEEDBACK LOOP
                    // ════════════════════════════════════════════════════════
                    ColumnLayout {
                        visible: root.viewState === "starting"
                        Layout.fillWidth: true
                        spacing: 14

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 8

                            Rectangle {
                                width: 10
                                height: 10
                                radius: 5
                                color: root.cCyan
                                opacity: root.pulseBright ? 1.0 : 0.35

                                Behavior on opacity {
                                    NumberAnimation { duration: 300 }
                                }
                            }

                            Text {
                                Layout.fillWidth: true
                                text: root.statusHeadline
                                color: root.cText
                                font.pixelSize: 15
                                font.weight: Font.DemiBold
                                elide: Text.ElideRight
                            }

                            Text {
                                visible: root.memoryText.length > 0
                                text: root.memoryText
                                color: root.cCyan
                                font.pixelSize: 12
                                font.weight: Font.DemiBold
                            }

                            Text {
                                visible: root.elapsedText.length > 0
                                text: root.elapsedText
                                color: root.cDim
                                font.pixelSize: 12
                            }
                        }

                        // Smooth progress bar
                        ColumnLayout {
                            Layout.fillWidth: true
                            spacing: 5

                            Rectangle {
                                Layout.fillWidth: true
                                height: 10
                                radius: 5
                                color: root.cBg
                                border.width: 1
                                border.color: root.cBorder

                                Rectangle {
                                    width: Math.max(12, parent.width * Math.min(1.0, Math.max(0.03, root.smoothProgress)))
                                    height: parent.height
                                    radius: 5
                                    color: root.loadStep >= 4 ? root.cGreen : root.cCyan
                                }
                            }

                            RowLayout {
                                Layout.fillWidth: true
                                Text {
                                    text: "Step " + Math.min(4, Math.max(1, root.loadStep)) + " of 4"
                                    color: root.cDim
                                    font.pixelSize: 12
                                }
                                Rectangle {
                                    visible: root.ramTotalGb > 0
                                    implicitWidth: ramPillTxt.implicitWidth + 12
                                    height: 20
                                    radius: 5
                                    color: root.memoryOk ? root.cBg : "#26f7768e"
                                    Text {
                                        id: ramPillTxt
                                        anchors.centerIn: parent
                                        text: root.ramTotalGb.toFixed(1) + " / " + root.requiredRamGb.toFixed(0) + " GiB RAM"
                                        color: root.memoryOk ? root.cMuted : root.cRed
                                        font.pixelSize: 11
                                    }
                                }

                                Item { Layout.fillWidth: true }
                                Text {
                                    text: Math.round(root.smoothProgress * 100) + "%"
                                    color: root.cMuted
                                    font.pixelSize: 12
                                    font.weight: Font.DemiBold
                                }
                            }
                        }

                        // 4-step live checklist
                        ColumnLayout {
                            Layout.fillWidth: true
                            spacing: 6

                            Repeater {
                                model: root.startupSteps

                                delegate: RowLayout {
                                    id: stepRow
                                    required property string modelData
                                    required property int index
                                    readonly property bool isDone: root.loadStep > (index + 1) || (root.loadStep === 4 && root.smoothProgress >= 0.99)
                                    readonly property bool isActive: !isDone && root.loadStep === (index + 1)

                                    Layout.fillWidth: true
                                    spacing: 10

                                    Rectangle {
                                        width: 20
                                        height: 20
                                        radius: 10
                                        color: stepRow.isDone
                                            ? "#269ece6a"
                                            : (stepRow.isActive ? "#267dcfff" : root.cBg)
                                        border.width: 1
                                        border.color: stepRow.isDone
                                            ? root.cGreen
                                            : (stepRow.isActive ? root.cCyan : root.cBorder)

                                        Text {
                                            anchors.centerIn: parent
                                            text: stepRow.isDone ? "✓" : (stepRow.isActive ? "•" : "")
                                            color: stepRow.isDone ? root.cGreen : root.cCyan
                                            font.pixelSize: stepRow.isDone ? 11 : 15
                                            font.weight: Font.Bold
                                        }
                                    }

                                    Text {
                                        Layout.fillWidth: true
                                        text: stepRow.modelData
                                        color: stepRow.isDone
                                            ? root.cText
                                            : (stepRow.isActive ? root.cCyan : root.cDim)
                                        font.pixelSize: 13
                                        font.weight: stepRow.isActive ? Font.DemiBold : Font.Normal
                                    }
                                }
                            }
                        }

                        // Live server log line strip
                        Rectangle {
                            visible: root.logLine.length > 0
                            Layout.fillWidth: true
                            height: 32
                            radius: 8
                            color: root.cBg
                            border.width: 1
                            border.color: root.cBorder

                            Text {
                                anchors {
                                    left: parent.left
                                    right: parent.right
                                    verticalCenter: parent.verticalCenter
                                    margins: 10
                                }
                                text: root.logLine
                                color: root.cDim
                                font.pixelSize: 11
                                font.family: "monospace"
                                elide: Text.ElideMiddle
                            }
                        }

                        // Auto-open toggle + Cancel/Stop button
                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 10

                            Rectangle {
                                implicitWidth: autoRow.implicitWidth + 20
                                height: 34
                                radius: 8
                                color: autoMouse.containsMouse ? root.cCardHi : root.cCard
                                border.width: 1
                                border.color: root.autoOpenChat ? "#557dcfff" : root.cBorder

                                RowLayout {
                                    id: autoRow
                                    anchors.centerIn: parent
                                    spacing: 8

                                    Rectangle {
                                        width: 16
                                        height: 16
                                        radius: 4
                                        color: root.autoOpenChat ? root.cCyan : "transparent"
                                        border.width: 1
                                        border.color: root.autoOpenChat ? root.cCyan : root.cOutline

                                        Text {
                                            visible: root.autoOpenChat
                                            anchors.centerIn: parent
                                            text: "✓"
                                            color: "#1a1b26"
                                            font.pixelSize: 11
                                            font.weight: Font.Bold
                                        }
                                    }

                                    Text {
                                        text: "Open Chat when ready"
                                        color: root.cText
                                        font.pixelSize: 13
                                    }
                                }

                                MouseArea {
                                    id: autoMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.sendCmd({
                                        cmd: "set_auto_open",
                                        auto_open: !root.autoOpenChat
                                    })
                                }
                            }

                            Item { Layout.fillWidth: true }

                            Rectangle {
                                implicitWidth: stopLoadTxt.implicitWidth + 28
                                height: 34
                                radius: 8
                                color: stopLoadMouse.containsMouse ? "#33f7768e" : root.cCard
                                border.width: 1
                                border.color: stopLoadMouse.containsMouse ? "#66f7768e" : root.cBorder

                                Text {
                                    id: stopLoadTxt
                                    anchors.centerIn: parent
                                    text: "Stop"
                                    color: stopLoadMouse.containsMouse ? root.cRed : root.cMuted
                                    font.pixelSize: 13
                                    font.weight: Font.Medium
                                }

                                MouseArea {
                                    id: stopLoadMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.sendCmd({ cmd: "stop_server" })
                                }
                            }
                        }
                    }

                    // ════════════════════════════════════════════════════════
                    // VIEW 2: RUNNING SERVER CONTROL PANEL
                    // ════════════════════════════════════════════════════════
                    ColumnLayout {
                        visible: root.viewState === "running"
                        Layout.fillWidth: true
                        spacing: 14

                        Rectangle {
                            Layout.fillWidth: true
                            implicitHeight: runBannerCol.implicitHeight + 22
                            radius: 12
                            color: root.webuiOk ? "#1f9ece6a" : "#22e0af68"
                            border.width: 1
                            border.color: root.webuiOk ? "#559ece6a" : "#66e0af68"

                            ColumnLayout {
                                id: runBannerCol
                                anchors {
                                    top: parent.top
                                    left: parent.left
                                    right: parent.right
                                    margins: 11
                                }
                                spacing: 5

                                RowLayout {
                                    Layout.fillWidth: true
                                    spacing: 8

                                    Rectangle {
                                        width: 10
                                        height: 10
                                        radius: 5
                                        color: root.webuiOk ? root.cGreen : root.cAmber
                                    }

                                    Text {
                                        Layout.fillWidth: true
                                        text: root.webuiOk
                                            ? "Ready · Llama Chat & OpenAI API Active"
                                            : "API Running · Web Chat UI Unavailable"
                                        color: root.webuiOk ? root.cGreen : root.cAmber
                                        font.pixelSize: 14
                                        font.weight: Font.DemiBold
                                    }

                                    Text {
                                        visible: root.memoryText.length > 0
                                        text: root.memoryText + " unified RAM"
                                        color: root.cText
                                        font.pixelSize: 12
                                        font.weight: Font.Medium
                                    }
                                }

                                Text {
                                    Layout.fillWidth: true
                                    text: "Chat UI: " + root.serverUrl + "   ·   OpenAI API: " + root.apiUrl + " (model: qwen4)"
                                    color: root.cMuted
                                    font.pixelSize: 12
                                    font.family: "monospace"
                                    elide: Text.ElideRight
                                }
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 8

                            // Stop & Free Memory
                            Rectangle {
                                implicitWidth: stopRunTxt.implicitWidth + 24
                                height: 38
                                radius: 10
                                color: stopRunMouse.containsMouse ? "#33f7768e" : root.cCard
                                border.width: 1
                                border.color: stopRunMouse.containsMouse ? "#66f7768e" : root.cBorder

                                Text {
                                    id: stopRunTxt
                                    anchors.centerIn: parent
                                    text: "Stop & Free RAM"
                                    color: stopRunMouse.containsMouse ? root.cRed : root.cText
                                    font.pixelSize: 13
                                    font.weight: Font.Medium
                                }

                                MouseArea {
                                    id: stopRunMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.sendCmd({ cmd: "stop_server" })
                                }
                            }

                            // Restart
                            Rectangle {
                                implicitWidth: restartTxt.implicitWidth + 22
                                height: 38
                                radius: 10
                                color: restartMouse.containsMouse ? root.cCardHi : root.cCard
                                border.width: 1
                                border.color: root.cBorder

                                Text {
                                    id: restartTxt
                                    anchors.centerIn: parent
                                    text: "Restart"
                                    color: root.cMuted
                                    font.pixelSize: 13
                                }

                                MouseArea {
                                    id: restartMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.sendCmd({ cmd: "restart_server" })
                                }
                            }

                            Item { Layout.fillWidth: true }

                            // Terminal Chat
                            Rectangle {
                                implicitWidth: termRunTxt.implicitWidth + 22
                                height: 38
                                radius: 10
                                color: termRunMouse.containsMouse ? root.cCardHi : root.cCard
                                border.width: 1
                                border.color: root.cBorder

                                Text {
                                    id: termRunTxt
                                    anchors.centerIn: parent
                                    text: "Terminal"
                                    color: root.cText
                                    font.pixelSize: 13
                                }

                                MouseArea {
                                    id: termRunMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.sendCmd({ cmd: "open_terminal" })
                                }
                            }

                            // Open Chat (Primary)
                            Rectangle {
                                visible: root.webuiOk
                                implicitWidth: openChatTxt.implicitWidth + 32
                                height: 38
                                radius: 10
                                color: openChatMouse.containsMouse ? root.cCyan : root.cPrimary

                                Text {
                                    id: openChatTxt
                                    anchors.centerIn: parent
                                    text: "Open Chat"
                                    color: "#1a1b26"
                                    font.pixelSize: 14
                                    font.weight: Font.Bold
                                }

                                MouseArea {
                                    id: openChatMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.sendCmd({ cmd: "open_chat" })
                                }
                            }
                        }
                    }

                    // ════════════════════════════════════════════════════════
                    // VIEW 3: STOPPED (WEIGHTS INSTALLED, 0 GiB GPU RAM USED)
                    // ════════════════════════════════════════════════════════
                    ColumnLayout {
                        visible: root.viewState === "stopped"
                        Layout.fillWidth: true
                        spacing: 14

                        Rectangle {
                            Layout.fillWidth: true
                            height: 42
                            radius: 10
                            color: root.cBg
                            border.width: 1
                            border.color: root.cBorder

                            RowLayout {
                                anchors {
                                    fill: parent
                                    leftMargin: 12
                                    rightMargin: 12
                                }
                                spacing: 8

                                Rectangle {
                                    width: 9
                                    height: 9
                                    radius: 5
                                    color: root.cOutline
                                }

                                Text {
                                    Layout.fillWidth: true
                                    text: "Server Stopped · 0 GiB GPU memory in use"
                                    color: root.cMuted
                                    font.pixelSize: 13
                                }
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 8

                            Rectangle {
                                implicitWidth: closeStopTxt.implicitWidth + 24
                                height: 38
                                radius: 10
                                color: closeStopMouse.containsMouse ? root.cCardHi : root.cCard
                                border.width: 1
                                border.color: root.cBorder

                                Text {
                                    id: closeStopTxt
                                    anchors.centerIn: parent
                                    text: "Close"
                                    color: root.cMuted
                                    font.pixelSize: 13
                                }

                                MouseArea {
                                    id: closeStopMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.closeApp()
                                }
                            }

                            Item { Layout.fillWidth: true }

                            Rectangle {
                                visible: !root.memoryOk && !root.forceLowMem
                                implicitWidth: forceLaunchTxt.implicitWidth + 24
                                height: 38
                                radius: 10
                                color: forceLaunchMouse.containsMouse ? "#38e0af68" : "#22e0af68"
                                border.width: 1
                                border.color: "#66e0af68"

                                Text {
                                    id: forceLaunchTxt
                                    anchors.centerIn: parent
                                    text: "Launch Anyway (Hybrid)"
                                    color: root.cAmber
                                    font.pixelSize: 13
                                    font.weight: Font.DemiBold
                                }

                                MouseArea {
                                    id: forceLaunchMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.sendCmd({ cmd: "start_server", auto_open: true, force: true })
                                }
                            }

                            Rectangle {
                                implicitWidth: termStopTxt.implicitWidth + 24
                                height: 38
                                radius: 10
                                opacity: root.canLaunch ? 1.0 : 0.45
                                color: termStopMouse.containsMouse && root.canLaunch ? root.cCardHi : root.cCard
                                border.width: 1
                                border.color: root.cBorder

                                Text {
                                    id: termStopTxt
                                    anchors.centerIn: parent
                                    text: "Terminal Chat"
                                    color: root.cText
                                    font.pixelSize: 13
                                }

                                MouseArea {
                                    id: termStopMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: root.canLaunch ? Qt.PointingHandCursor : Qt.ForbiddenCursor
                                    onClicked: {
                                        if (root.canLaunch)
                                            root.sendCmd({ cmd: "open_terminal" });
                                    }
                                }
                            }

                            Rectangle {
                                implicitWidth: warmOnlyTxt.implicitWidth + 24
                                height: 38
                                radius: 10
                                opacity: root.canLaunch ? 1.0 : 0.45
                                color: warmOnlyMouse.containsMouse && root.canLaunch ? root.cCardHi : root.cCard
                                border.width: 1
                                border.color: root.cBorder

                                Text {
                                    id: warmOnlyTxt
                                    anchors.centerIn: parent
                                    text: "Start Server"
                                    color: root.cText
                                    font.pixelSize: 13
                                    font.weight: Font.Medium
                                }

                                MouseArea {
                                    id: warmOnlyMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: root.canLaunch ? Qt.PointingHandCursor : Qt.ForbiddenCursor
                                    onClicked: {
                                        if (root.canLaunch)
                                            root.sendCmd({ cmd: "start_server", auto_open: false });
                                    }
                                }
                            }

                            Rectangle {
                                implicitWidth: startChatTxt.implicitWidth + 30
                                height: 38
                                radius: 10
                                opacity: root.canLaunch ? 1.0 : 0.45
                                color: startChatMouse.containsMouse && root.canLaunch ? root.cCyan : root.cPrimary

                                Text {
                                    id: startChatTxt
                                    anchors.centerIn: parent
                                    text: "Start & Open Chat"
                                    color: "#1a1b26"
                                    font.pixelSize: 14
                                    font.weight: Font.Bold
                                }

                                MouseArea {
                                    id: startChatMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: root.canLaunch ? Qt.PointingHandCursor : Qt.ForbiddenCursor
                                    onClicked: {
                                        if (root.canLaunch)
                                            root.sendCmd({ cmd: "start_server", auto_open: true });
                                    }
                                }
                            }
                        }
                    }

                    // ════════════════════════════════════════════════════════
                    // VIEW 4: DOWNLOAD CONSENT (WEIGHTS NOT INSTALLED YET)
                    // ════════════════════════════════════════════════════════
                    ColumnLayout {
                        visible: root.viewState === "consent"
                        Layout.fillWidth: true
                        spacing: 14

                        Text {
                            Layout.fillWidth: true
                            text: "Run Qwen4-35B-A3B completely offline on your Apple Silicon AGX GPU with multimodal vision, reasoning, and speculative MTP acceleration."
                            color: root.cMuted
                            font.pixelSize: 14
                            lineHeight: 1.35
                            wrapMode: Text.WordWrap
                        }

                        Rectangle {
                            Layout.fillWidth: true
                            implicitHeight: dlInfoCol.implicitHeight + 24
                            radius: 12
                            color: root.cCard
                            border.width: 1
                            border.color: root.cBorder

                            ColumnLayout {
                                id: dlInfoCol
                                anchors {
                                    top: parent.top
                                    left: parent.left
                                    right: parent.right
                                    margins: 12
                                }
                                spacing: 6

                                RowLayout {
                                    Layout.fillWidth: true
                                    Text {
                                        text: root.dlDoneGb > 0.05
                                            ? ("Remaining download: " + root.dlRemainingGb.toFixed(1) + " GB of " + root.dlTotalGb.toFixed(1) + " GB")
                                            : ("Download size: " + root.dlTotalGb.toFixed(1) + " GB (SHA-256 verified)")
                                        color: root.cText
                                        font.pixelSize: 13
                                        font.weight: Font.DemiBold
                                    }
                                    Rectangle {
                                    visible: root.ramTotalGb > 0
                                    implicitWidth: ramPillTxt.implicitWidth + 12
                                    height: 20
                                    radius: 5
                                    color: root.memoryOk ? root.cBg : "#26f7768e"
                                    Text {
                                        id: ramPillTxt
                                        anchors.centerIn: parent
                                        text: root.ramTotalGb.toFixed(1) + " / " + root.requiredRamGb.toFixed(0) + " GiB RAM"
                                        color: root.memoryOk ? root.cMuted : root.cRed
                                        font.pixelSize: 11
                                    }
                                }

                                Item { Layout.fillWidth: true }
                                    Text {
                                        text: root.dlFreeGb.toFixed(1) + " GB free"
                                        color: root.dlSpaceOk ? root.cGreen : root.cAmber
                                        font.pixelSize: 12
                                        font.weight: Font.DemiBold
                                    }
                                }

                                Text {
                                    Layout.fillWidth: true
                                    text: "Downloads in the background from Hugging Face and resumes automatically across sleep, Wi-Fi changes, and reboots."
                                    color: root.cDim
                                    font.pixelSize: 12
                                    wrapMode: Text.WordWrap
                                }
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 10

                            Item { Layout.fillWidth: true }

                            Rectangle {
                                implicitWidth: laterTxt.implicitWidth + 28
                                height: 38
                                radius: 10
                                color: laterMouse.containsMouse ? root.cCardHi : root.cCard
                                border.width: 1
                                border.color: root.cBorder

                                Text {
                                    id: laterTxt
                                    anchors.centerIn: parent
                                    text: "Later"
                                    color: root.cText
                                    font.pixelSize: 14
                                }

                                MouseArea {
                                    id: laterMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.closeApp()
                                }
                            }

                            Rectangle {
                                implicitWidth: dlBtnTxt.implicitWidth + 32
                                height: 38
                                radius: 10
                                opacity: root.dlSpaceOk ? 1.0 : 0.45
                                color: dlBtnMouse.containsMouse && root.dlSpaceOk ? root.cCyan : root.cPrimary

                                Text {
                                    id: dlBtnTxt
                                    anchors.centerIn: parent
                                    text: root.dlDoneGb > 0.05
                                        ? ("Resume Download (" + root.dlRemainingGb.toFixed(1) + " GB)")
                                        : ("Download Qwen4 (" + root.dlTotalGb.toFixed(1) + " GB)")
                                    color: "#1a1b26"
                                    font.pixelSize: 14
                                    font.weight: Font.Bold
                                }

                                MouseArea {
                                    id: dlBtnMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: root.dlSpaceOk ? Qt.PointingHandCursor : Qt.ForbiddenCursor
                                    onClicked: {
                                        if (root.dlSpaceOk)
                                            root.sendCmd({ cmd: "start_download" });
                                    }
                                }
                            }
                        }
                    }

                    // ════════════════════════════════════════════════════════
                    // VIEW 5: LIVE BACKGROUND DOWNLOAD PROGRESS
                    // ════════════════════════════════════════════════════════
                    ColumnLayout {
                        visible: root.viewState === "downloading"
                        Layout.fillWidth: true
                        spacing: 14

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 8

                            Rectangle {
                                width: 10
                                height: 10
                                radius: 5
                                color: root.dlActive ? root.cCyan : root.cAmber
                                opacity: root.dlActive ? (root.pulseBright ? 1.0 : 0.35) : 1.0
                            }

                            Text {
                                Layout.fillWidth: true
                                text: root.dlActive ? "Downloading Qwen4-35B-A3B…" : "Download Paused"
                                color: root.cText
                                font.pixelSize: 15
                                font.weight: Font.DemiBold
                            }

                            Text {
                                visible: root.dlSpeedText.length > 0
                                text: root.dlSpeedText
                                color: root.cCyan
                                font.pixelSize: 12
                                font.weight: Font.DemiBold
                            }

                            Text {
                                visible: root.dlEtaText.length > 0
                                text: root.dlEtaText
                                color: root.cDim
                                font.pixelSize: 12
                            }
                        }

                        ColumnLayout {
                            Layout.fillWidth: true
                            spacing: 6

                            Rectangle {
                                Layout.fillWidth: true
                                height: 10
                                radius: 5
                                color: root.cBg
                                border.width: 1
                                border.color: root.cBorder

                                Rectangle {
                                    width: Math.max(8, parent.width * Math.min(1.0, Math.max(0.01, root.dlFraction)))
                                    height: parent.height
                                    radius: 5
                                    color: root.dlActive ? root.cCyan : root.cAmber
                                }
                            }

                            RowLayout {
                                Layout.fillWidth: true
                                Text {
                                    text: root.dlDoneGb.toFixed(2) + " of " + root.dlTotalGb.toFixed(1) + " GB"
                                    color: root.cMuted
                                    font.pixelSize: 12
                                    font.weight: Font.Medium
                                }
                                Rectangle {
                                    visible: root.ramTotalGb > 0
                                    implicitWidth: ramPillTxt.implicitWidth + 12
                                    height: 20
                                    radius: 5
                                    color: root.memoryOk ? root.cBg : "#26f7768e"
                                    Text {
                                        id: ramPillTxt
                                        anchors.centerIn: parent
                                        text: root.ramTotalGb.toFixed(1) + " / " + root.requiredRamGb.toFixed(0) + " GiB RAM"
                                        color: root.memoryOk ? root.cMuted : root.cRed
                                        font.pixelSize: 11
                                    }
                                }

                                Item { Layout.fillWidth: true }
                                Text {
                                    text: Math.round(root.dlFraction * 100) + "%"
                                    color: root.cText
                                    font.pixelSize: 12
                                    font.weight: Font.DemiBold
                                }
                            }
                        }

                        Rectangle {
                            visible: root.dlShardLabel.length > 0
                            Layout.fillWidth: true
                            height: 34
                            radius: 8
                            color: root.cBg
                            border.width: 1
                            border.color: root.cBorder

                            Text {
                                anchors {
                                    left: parent.left
                                    right: parent.right
                                    verticalCenter: parent.verticalCenter
                                    margins: 10
                                }
                                text: root.dlShardLabel
                                color: root.cDim
                                font.pixelSize: 12
                                font.family: "monospace"
                                elide: Text.ElideMiddle
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 10

                            Rectangle {
                                implicitWidth: pauseBtnTxt.implicitWidth + 26
                                height: 38
                                radius: 10
                                color: pauseBtnMouse.containsMouse ? root.cCardHi : root.cCard
                                border.width: 1
                                border.color: root.cBorder

                                Text {
                                    id: pauseBtnTxt
                                    anchors.centerIn: parent
                                    text: root.dlActive ? "Pause Download" : "Resume Download"
                                    color: root.dlActive ? root.cAmber : root.cCyan
                                    font.pixelSize: 13
                                    font.weight: Font.DemiBold
                                }

                                MouseArea {
                                    id: pauseBtnMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.sendCmd({
                                        cmd: root.dlActive ? "pause_download" : "start_download"
                                    })
                                }
                            }

                            Item { Layout.fillWidth: true }

                            Rectangle {
                                implicitWidth: bgHideTxt.implicitWidth + 28
                                height: 38
                                radius: 10
                                color: bgHideMouse.containsMouse ? root.cCardHi : root.cCard
                                border.width: 1
                                border.color: root.cBorder

                                Text {
                                    id: bgHideTxt
                                    anchors.centerIn: parent
                                    text: root.dlActive ? "Hide (Continue in Background)" : "Close"
                                    color: root.cText
                                    font.pixelSize: 13
                                }

                                MouseArea {
                                    id: bgHideMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.closeApp()
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}
