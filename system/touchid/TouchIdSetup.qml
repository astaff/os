pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import Quickshell.Wayland

ShellRoot {
    id: root

    // Environment passed from setup.py launcher
    readonly property string pyBin: Quickshell.env("OS_TOUCHID_PY") || "python3"
    readonly property string pyScript: Quickshell.env("OS_TOUCHID_SCRIPT") || ""
    readonly property bool isWelcome: Quickshell.env("OS_TOUCHID_WELCOME") === "1"
    readonly property bool sudoEnabled: Quickshell.env("OS_TOUCHID_SUDO") === "1"
    readonly property string markerPath: Quickshell.env("OS_TOUCHID_MARKER") || ""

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

    // App state machine: "loading" | "overview" | "authorizing" | "enrolling" | "completed" | "unavailable"
    property string viewState: "loading"
    property bool windowVisible: viewState !== "loading" && viewState !== "authorizing"

    property var slots: []
    property var enrolledList: []
    property int maxPrints: 3
    property string selectedFinger: "right-index-finger"
    property bool selectedIsEnrolled: false
    property bool authCached: false
    readonly property bool capacityFull: enrolledList.length >= maxPrints

    // Active enrollment state
    property string enrollFingerId: ""
    property string enrollFingerLabel: "Right Index Finger"
    property int stage: 0
    property int totalStages: 37
    property int edgeStart: 22
    property real smoothProgress: 0.0
    property bool fingerPresent: false
    property bool fingerNeeded: true
    property bool waitingForLift: false
    property string retryMessage: ""
    property string errorBanner: ""
    property string flashMode: "" // "" | "pass" | "retry"

    // Live sensor test feedback on overview
    property string verifyBanner: ""
    property bool verifyOk: false
    property string matchedFingerId: ""

    Behavior on smoothProgress {
        NumberAnimation {
            duration: 210
            easing.type: Easing.OutCubic
        }
    }

    function sendCmd(obj) {
        if (backend.running)
            backend.write(JSON.stringify(obj) + "\n");
    }

    function updateSelectedMeta() {
        let isEnr = false;
        for (let i = 0; i < slots.length; i++) {
            if (slots[i].id === selectedFinger) {
                isEnr = !!slots[i].enrolled;
                break;
            }
        }
        selectedIsEnrolled = isEnr;
    }

    function selectedFingerLabel() {
        for (let i = 0; i < slots.length; i++) {
            if (slots[i].id === selectedFinger)
                return slots[i].label;
        }
        return "Right Index Finger";
    }

    function startSelectedEnroll(replaceExisting) {
        errorBanner = "";
        retryMessage = "";
        sendCmd({
            cmd: "enroll",
            finger: selectedFinger,
            replace: !!replaceExisting
        });
    }

    function closeApp() {
        if (isWelcome && enrolledList.length === 0)
            sendCmd({ cmd: "dismiss_welcome" });
        else
            sendCmd({ cmd: "quit" });
        quitTimer.restart();
    }

    Timer {
        id: quitTimer
        interval: 80
        onTriggered: Qt.quit()
    }

    Timer {
        id: flashResetTimer
        interval: 420
        onTriggered: {
            root.flashMode = "";
            ridgeCanvas.requestPaint();
        }
    }

    Timer {
        id: verifyResetTimer
        interval: 2200
        onTriggered: {
            root.verifyBanner = "";
            root.matchedFingerId = "";
        }
    }

    Process {
        id: backend
        command: {
            const args = [root.pyBin, "-I", "-B", "-u", root.pyScript, "--backend"];
            if (root.isWelcome)
                args.push("--welcome");
            if (root.sudoEnabled)
                args.push("--sudo-enabled");
            if (root.markerPath.length > 0)
                args.push("--marker", root.markerPath);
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

        switch (msg.event) {
        case "state":
            root.slots = msg.slots || [];
            root.enrolledList = msg.enrolled || [];
            root.maxPrints = msg.max_prints || 3;
            root.authCached = !!msg.auth_cached;
            if (!root.selectedFinger || root.viewState === "loading" || root.viewState === "completed")
                root.selectedFinger = msg.default_finger || "right-index-finger";
            root.updateSelectedMeta();
            if (root.viewState !== "completed")
                root.viewState = "overview";
            return;

        case "unavailable":
            root.errorBanner = msg.message || "Touch ID sensor is unavailable.";
            root.viewState = "unavailable";
            return;

        case "authorizing":
            // Unmap our surface completely so Dux Shell's PolkitAuthModal opens centered & focused!
            root.viewState = "authorizing";
            return;

        case "auth_cancelled":
            root.viewState = "overview";
            return;

        case "enroll_started":
            root.enrollFingerId = msg.finger || "";
            root.enrollFingerLabel = msg.label || "Finger";
            root.stage = msg.stage || 0;
            root.totalStages = msg.total || 37;
            root.edgeStart = msg.edge_start || 22;
            root.smoothProgress = 0.0;
            root.fingerPresent = !!msg.finger_present;
            root.fingerNeeded = msg.finger_needed !== undefined ? !!msg.finger_needed : true;
            root.waitingForLift = false;
            root.retryMessage = "";
            root.errorBanner = "";
            root.flashMode = "";
            root.viewState = "enrolling";
            ridgeCanvas.requestPaint();
            return;

        case "sensor":
            root.fingerPresent = !!msg.finger_present;
            root.fingerNeeded = !!msg.finger_needed;
            if (!root.fingerPresent) {
                root.waitingForLift = false;
            } else {
                root.retryMessage = "";
            }
            ridgeCanvas.requestPaint();
            return;

        case "stage_passed":
            root.stage = msg.stage || root.stage;
            root.totalStages = msg.total || root.totalStages;
            root.edgeStart = msg.edge_start || root.edgeStart;
            root.smoothProgress = Math.min(1.0, root.stage / Math.max(1, root.totalStages));
            root.retryMessage = "";
            root.waitingForLift = root.fingerPresent;
            root.flashMode = "pass";
            flashResetTimer.restart();
            ridgeCanvas.requestPaint();
            return;

        case "retry":
            root.retryMessage = msg.message || "Lift your finger completely and rest it on the ring again.";
            root.flashMode = "retry";
            flashResetTimer.restart();
            shakeAnim.restart();
            ridgeCanvas.requestPaint();
            return;

        case "enroll_failed":
            root.errorBanner = msg.message || "Touch ID enrollment did not complete.";
            root.viewState = "overview";
            return;

        case "enroll_completed":
            root.enrollFingerId = msg.finger || root.enrollFingerId;
            root.enrollFingerLabel = msg.label || root.enrollFingerLabel;
            root.enrolledList = msg.enrolled || root.enrolledList;
            root.authCached = !!msg.auth_cached;
            root.smoothProgress = 1.0;
            root.waitingForLift = false;
            root.fingerPresent = false;
            root.viewState = "completed";
            return;

        case "verify_result":
            root.verifyOk = !!msg.matched;
            if (msg.matched) {
                root.matchedFingerId = msg.finger || "";
                let lbl = "Enrolled fingerprint";
                for (let i = 0; i < root.slots.length; i++) {
                    if (root.slots[i].id === root.matchedFingerId)
                        lbl = root.slots[i].label;
                }
                root.verifyBanner = root.matchedFingerId ? (lbl + " matched ✓") : "Touch ID matched ✓";
            } else {
                root.matchedFingerId = "";
                root.verifyBanner = "Fingerprint not recognized — try another finger or enroll it below";
            }
            verifyResetTimer.restart();
            return;

        case "error":
            root.errorBanner = msg.message || "Touch ID encountered an error.";
            return;
        }
    }

    onSmoothProgressChanged: ridgeCanvas.requestPaint()

    // Helper titles/coaching for enrolling view
    readonly property bool isEdgePhase: root.stage >= root.edgeStart
    readonly property int pctDone: Math.round(root.smoothProgress * 100)

    function enrollHeadline() {
        if (root.waitingForLift && root.fingerPresent)
            return "Lift Your Finger";
        if (root.fingerPresent)
            return "Hold Steady…";
        if (root.retryMessage.length > 0)
            return "Touch Again";
        if (root.isEdgePhase)
            return root.stage === root.edgeStart ? "Now Capture the Edges" : "Tilt to Scan Another Edge";
        return root.stage === 0 ? "Place Your Finger to Begin" : "Lift & Rest Again";
    }

    function enrollHeadlineColor() {
        if (root.waitingForLift && root.fingerPresent)
            return root.cGreen;
        if (root.fingerPresent)
            return root.cCyan;
        if (root.retryMessage.length > 0)
            return root.cAmber;
        if (root.isEdgePhase)
            return root.cPurple;
        return root.cText;
    }

    function enrollSubtext() {
        if (root.waitingForLift && root.fingerPresent)
            return "Good scan — lift your finger completely off the Touch ID ring, then rest it back down.";
        if (root.fingerPresent)
            return "Keep your fingertip still on the ring until it flashes green (don't click the key down).";
        if (root.retryMessage.length > 0)
            return root.retryMessage;
        if (root.isEdgePhase)
            return "Roll the tip and outer edges of your " + root.enrollFingerLabel.toLowerCase() + " slightly between touches so Touch ID works from any angle.";
        return "Rest the flat center of your " + root.enrollFingerLabel.toLowerCase() + " lightly on the top-right Touch ID ring, lift when it turns green, and repeat.";
    }

    PanelWindow {
        id: panel
        screen: Quickshell.screens.length > 0 ? Quickshell.screens[0] : null
        visible: root.windowVisible
        color: "transparent"

        WlrLayershell.namespace: "dms:touch-id"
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
            id: keyScope
            anchors.fill: parent
            focus: true

            Keys.onEscapePressed: {
                if (root.viewState === "enrolling")
                    root.sendCmd({ cmd: "cancel_enroll" });
                else
                    root.closeApp();
            }

            Keys.onReturnPressed: {
                if (root.viewState === "overview" && !root.selectedIsEnrolled && !root.capacityFull)
                    root.startSelectedEnroll(false);
                else if (root.viewState === "completed" || root.viewState === "unavailable")
                    root.closeApp();
            }

            // Scrim backdrop
            Rectangle {
                anchors.fill: parent
                color: "#94131520"

                MouseArea {
                    anchors.fill: parent
                    onClicked: {
                        if (root.viewState === "overview" || root.viewState === "completed" || root.viewState === "unavailable")
                            root.closeApp();
                    }
                }
            }

            // Centered Tokyo Night Storm Modal Sheet
            Rectangle {
                id: sheet
                width: 520
                implicitHeight: mainCol.implicitHeight + 48
                anchors.centerIn: parent
                radius: 18
                color: root.cSurface
                border.width: 1
                border.color: root.cBorder

                // Consume clicks inside the sheet so backdrop click doesn't close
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
                        spacing: 10

                        Rectangle {
                            width: 32
                            height: 32
                            radius: 9
                            color: "#227aa2f7"
                            border.width: 1
                            border.color: "#447aa2f7"

                            Canvas {
                                anchors.centerIn: parent
                                width: 18
                                height: 18
                                onPaint: {
                                    const ctx = getContext("2d");
                                    ctx.reset();
                                    ctx.strokeStyle = "#7dcfff";
                                    ctx.lineWidth = 1.7;
                                    ctx.lineCap = "round";
                                    for (let r = 3; r <= 8; r += 2.5) {
                                        ctx.beginPath();
                                        ctx.arc(9, 10, r, Math.PI * 1.1, Math.PI * 1.9);
                                        ctx.stroke();
                                    }
                                    ctx.beginPath();
                                    ctx.arc(9, 9, 7.5, 0, Math.PI * 2);
                                    ctx.strokeStyle = "#557aa2f7";
                                    ctx.lineWidth = 1.2;
                                    ctx.stroke();
                                }
                            }
                        }

                        ColumnLayout {
                            Layout.fillWidth: true
                            spacing: 1
                            Text {
                                text: root.viewState === "enrolling"
                                    ? ("Enrolling " + root.enrollFingerLabel)
                                    : (root.isWelcome && root.enrolledList.length === 0 ? "Set Up Touch ID" : "Touch ID")
                                color: root.cText
                                font.pixelSize: 18
                                font.weight: Font.DemiBold
                            }
                            Text {
                                text: "Apple Secure Enclave Biometric Sensor"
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
                                onClicked: {
                                    if (root.viewState === "enrolling")
                                        root.sendCmd({ cmd: "cancel_enroll" });
                                    else
                                        root.closeApp();
                                }
                            }
                        }
                    }

                    // Error banner (if any)
                    Rectangle {
                        visible: root.errorBanner.length > 0 && root.viewState !== "enrolling"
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

                    // ════════════════════════════════════════════════════════
                    // VIEW 1: OVERVIEW & FINGER MANAGER
                    // ════════════════════════════════════════════════════════
                    ColumnLayout {
                        visible: root.viewState === "overview"
                        Layout.fillWidth: true
                        spacing: 14

                        Text {
                            Layout.fillWidth: true
                            text: root.sudoEnabled
                                ? "Use your fingerprint to unlock the screen (Cmd+Ctrl+Q) and approve sudo and system prompts. Your password is still required on first login after restart."
                                : "Use your fingerprint to unlock the screen (Cmd+Ctrl+Q) and approve system prompts. Your password is still required on first login after restart."
                            color: root.cMuted
                            font.pixelSize: 14
                            lineHeight: 1.35
                            wrapMode: Text.WordWrap
                        }

                        // Live verify hint / match banner when >=1 finger is enrolled
                        Rectangle {
                            visible: root.enrolledList.length > 0
                            Layout.fillWidth: true
                            implicitHeight: 38
                            radius: 10
                            color: root.verifyBanner.length > 0
                                ? (root.verifyOk ? "#249ece6a" : "#24e0af68")
                                : "#1a7dcfff"
                            border.width: 1
                            border.color: root.verifyBanner.length > 0
                                ? (root.verifyOk ? "#669ece6a" : "#66e0af68")
                                : "#337dcfff"

                            Text {
                                anchors.centerIn: parent
                                text: root.verifyBanner.length > 0
                                    ? root.verifyBanner
                                    : "Tip: Touch the top-right Touch ID ring right now to test an enrolled finger"
                                color: root.verifyBanner.length > 0
                                    ? (root.verifyOk ? root.cGreen : root.cAmber)
                                    : root.cCyan
                                font.pixelSize: 13
                                font.weight: root.verifyBanner.length > 0 ? Font.DemiBold : Font.Normal
                            }
                        }

                        // 5 Finger Slots
                        ColumnLayout {
                            Layout.fillWidth: true
                            spacing: 7

                            Repeater {
                                model: root.slots

                                delegate: Rectangle {
                                    id: slotRow
                                    required property var modelData
                                    readonly property bool isSel: root.selectedFinger === modelData.id
                                    readonly property bool isEnr: !!modelData.enrolled
                                    readonly property bool isMatched: root.matchedFingerId === modelData.id && root.verifyOk

                                    Layout.fillWidth: true
                                    height: 46
                                    radius: 11
                                    color: isMatched
                                        ? "#2a9ece6a"
                                        : (isSel ? "#2d3550" : (slotHover.containsMouse ? root.cCardHi : root.cCard))
                                    border.width: isMatched || isSel ? 2 : 1
                                    border.color: isMatched
                                        ? root.cGreen
                                        : (isSel ? root.cPrimary : root.cBorder)

                                    MouseArea {
                                        id: slotHover
                                        anchors.fill: parent
                                        hoverEnabled: true
                                        cursorShape: Qt.PointingHandCursor
                                        onClicked: {
                                            root.selectedFinger = slotRow.modelData.id;
                                            root.updateSelectedMeta();
                                        }
                                    }

                                    RowLayout {
                                        anchors {
                                            fill: parent
                                            leftMargin: 14
                                            rightMargin: 10
                                        }
                                        spacing: 10

                                        // Status dot
                                        Rectangle {
                                            width: 10
                                            height: 10
                                            radius: 5
                                            color: slotRow.isEnr ? root.cGreen : (slotRow.isSel ? root.cPrimary : root.cOutline)
                                        }

                                        Text {
                                            Layout.fillWidth: true
                                            text: slotRow.modelData.label
                                            color: root.cText
                                            font.pixelSize: 14
                                            font.weight: slotRow.isSel ? Font.DemiBold : Font.Normal
                                        }

                                        // Enrolled badge
                                        Rectangle {
                                            visible: slotRow.isEnr
                                            implicitWidth: enrLbl.implicitWidth + 16
                                            height: 24
                                            radius: 6
                                            color: slotRow.isMatched ? "#389ece6a" : "#209ece6a"
                                            border.width: 1
                                            border.color: "#509ece6a"

                                            Text {
                                                id: enrLbl
                                                anchors.centerIn: parent
                                                text: slotRow.isMatched ? "Matched ✓" : "Enrolled"
                                                color: root.cGreen
                                                font.pixelSize: 12
                                                font.weight: Font.DemiBold
                                            }
                                        }

                                        // Re-enroll button for enrolled fingers
                                        Rectangle {
                                            visible: slotRow.isEnr
                                            implicitWidth: reLbl.implicitWidth + 16
                                            height: 26
                                            radius: 7
                                            color: reMouse.containsMouse ? root.cBorder : "transparent"
                                            border.width: 1
                                            border.color: root.cBorder

                                            Text {
                                                id: reLbl
                                                anchors.centerIn: parent
                                                text: "Redo"
                                                color: root.cMuted
                                                font.pixelSize: 12
                                            }

                                            MouseArea {
                                                id: reMouse
                                                anchors.fill: parent
                                                hoverEnabled: true
                                                cursorShape: Qt.PointingHandCursor
                                                onClicked: {
                                                    root.selectedFinger = slotRow.modelData.id;
                                                    root.updateSelectedMeta();
                                                    root.startSelectedEnroll(true);
                                                }
                                            }
                                        }

                                        // Remove button for enrolled fingers
                                        Rectangle {
                                            visible: slotRow.isEnr
                                            implicitWidth: rmLbl.implicitWidth + 16
                                            height: 26
                                            radius: 7
                                            color: rmMouse.containsMouse ? "#33f7768e" : "transparent"
                                            border.width: 1
                                            border.color: rmMouse.containsMouse ? "#66f7768e" : root.cBorder

                                            Text {
                                                id: rmLbl
                                                anchors.centerIn: parent
                                                text: "Remove"
                                                color: rmMouse.containsMouse ? root.cRed : root.cMuted
                                                font.pixelSize: 12
                                            }

                                            MouseArea {
                                                id: rmMouse
                                                anchors.fill: parent
                                                hoverEnabled: true
                                                cursorShape: Qt.PointingHandCursor
                                                onClicked: {
                                                    root.errorBanner = "";
                                                    root.sendCmd({ cmd: "delete", finger: slotRow.modelData.id });
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }

                        // Pre-disclosure when Polkit authentication will appear next (or capacity note)
                        Text {
                            visible: root.capacityFull && !root.selectedIsEnrolled
                            Layout.fillWidth: true
                            text: "All " + root.maxPrints + " Secure Enclave fingerprint slots are in use. Use Redo or Remove on an enrolled finger above to replace one."
                            color: root.cAmber
                            font.pixelSize: 12
                            wrapMode: Text.WordWrap
                        }

                        Text {
                            visible: !root.authCached && !(root.capacityFull && !root.selectedIsEnrolled)
                            Layout.fillWidth: true
                            text: root.enrolledList.length > 0
                                ? "Adding, redoing, or removing a fingerprint will ask for Touch ID or password authentication first."
                                : "Clicking Continue will ask for your password once before activating the Touch ID sensor."
                            color: root.cDim
                            font.pixelSize: 12
                            wrapMode: Text.WordWrap
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 10

                            Item { Layout.fillWidth: true }

                            Rectangle {
                                implicitWidth: cancelOverviewTxt.implicitWidth + 32
                                height: 38
                                radius: 10
                                color: cancelOverviewMouse.containsMouse ? root.cCardHi : root.cCard
                                border.width: 1
                                border.color: root.cBorder

                                Text {
                                    id: cancelOverviewTxt
                                    anchors.centerIn: parent
                                    text: (root.isWelcome && root.enrolledList.length === 0) ? "Later" : "Done"
                                    color: root.cText
                                    font.pixelSize: 14
                                    font.weight: Font.Medium
                                }

                                MouseArea {
                                    id: cancelOverviewMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.closeApp()
                                }
                            }

                            Rectangle {
                                visible: !root.selectedIsEnrolled && !root.capacityFull
                                implicitWidth: enrollBtnTxt.implicitWidth + 36
                                height: 38
                                radius: 10
                                color: enrollBtnMouse.containsMouse ? root.cCyan : root.cPrimary

                                Text {
                                    id: enrollBtnTxt
                                    anchors.centerIn: parent
                                    text: root.enrolledList.length === 0
                                        ? ("Continue — Enroll " + root.selectedFingerLabel())
                                        : ("Enroll " + root.selectedFingerLabel())
                                    color: "#1a1b26"
                                    font.pixelSize: 14
                                    font.weight: Font.Bold
                                }

                                MouseArea {
                                    id: enrollBtnMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.startSelectedEnroll(false)
                                }
                            }
                        }
                    }

                    // ════════════════════════════════════════════════════════
                    // VIEW 2: INTERACTIVE GUIDED FINGERPRINT SCANNER
                    // ════════════════════════════════════════════════════════
                    ColumnLayout {
                        visible: root.viewState === "enrolling"
                        Layout.fillWidth: true
                        spacing: 14

                        // Mini Keyboard Top-Right Touch ID Ring Location Banner
                        Rectangle {
                            Layout.fillWidth: true
                            height: 48
                            radius: 11
                            color: root.cBg
                            border.width: 1
                            border.color: root.cBorder

                            RowLayout {
                                anchors {
                                    fill: parent
                                    leftMargin: 12
                                    rightMargin: 12
                                }
                                spacing: 10

                                // Mini keycaps [F11] [F12] [(◉)]
                                Row {
                                    spacing: 4
                                    Repeater {
                                        model: ["F11", "F12"]
                                        delegate: Rectangle {
                                            required property string modelData
                                            width: 28
                                            height: 26
                                            radius: 5
                                            color: root.cCard
                                            border.width: 1
                                            border.color: root.cBorder
                                            Text {
                                                anchors.centerIn: parent
                                                text: parent.modelData
                                                color: root.cDim
                                                font.pixelSize: 10
                                            }
                                        }
                                    }
                                    // Highlighted Touch ID keycap
                                    Rectangle {
                                        width: 28
                                        height: 26
                                        radius: 5
                                        color: root.fingerPresent ? "#337dcfff" : "#1f7aa2f7"
                                        border.width: 2
                                        border.color: root.cCyan

                                        Rectangle {
                                            width: 14
                                            height: 14
                                            radius: 7
                                            anchors.centerIn: parent
                                            color: "transparent"
                                            border.width: 2
                                            border.color: root.cCyan
                                        }
                                    }
                                }

                                Text {
                                    Layout.fillWidth: true
                                    text: "Top-right Touch ID key: rest your finger lightly on the ring — do not press the button down."
                                    color: root.cMuted
                                    font.pixelSize: 12
                                    wrapMode: Text.WordWrap
                                }
                            }
                        }

                        // Step 1 (Center) vs Step 2 (Edges) Pill
                        Rectangle {
                            Layout.alignment: Qt.AlignHCenter
                            implicitWidth: phaseLbl.implicitWidth + 24
                            height: 26
                            radius: 13
                            color: root.isEdgePhase ? "#26bb9af7" : "#247aa2f7"
                            border.width: 1
                            border.color: root.isEdgePhase ? "#66bb9af7" : "#557aa2f7"

                            Text {
                                id: phaseLbl
                                anchors.centerIn: parent
                                text: root.isEdgePhase
                                    ? "STEP 2 OF 2 · EDGES & TIP (TILT FINGER)"
                                    : "STEP 1 OF 2 · CENTER OF FINGER"
                                color: root.isEdgePhase ? root.cPurple : root.cCyan
                                font.pixelSize: 11
                                font.weight: Font.Bold
                                font.letterSpacing: 0.6
                            }
                        }

                        // Animated Biometric Fingerprint & Circular Ring
                        Item {
                            id: scannerWrap
                            Layout.alignment: Qt.AlignHCenter
                            width: 196
                            height: 196

                            property real shakeX: 0
                            transform: Translate { x: scannerWrap.shakeX }

                            SequentialAnimation {
                                id: shakeAnim
                                NumberAnimation { target: scannerWrap; property: "shakeX"; to: -8; duration: 45 }
                                NumberAnimation { target: scannerWrap; property: "shakeX"; to: 8; duration: 75 }
                                NumberAnimation { target: scannerWrap; property: "shakeX"; to: -5; duration: 65 }
                                NumberAnimation { target: scannerWrap; property: "shakeX"; to: 4; duration: 55 }
                                NumberAnimation { target: scannerWrap; property: "shakeX"; to: 0; duration: 45 }
                            }

                            // Soft live touch / scan halo
                            Rectangle {
                                anchors.centerIn: parent
                                width: root.fingerPresent ? 186 : 168
                                height: width
                                radius: width / 2
                                color: root.flashMode === "pass"
                                    ? "#299ece6a"
                                    : (root.flashMode === "retry"
                                        ? "#29e0af68"
                                        : (root.fingerPresent ? "#267dcfff" : "#127aa2f7"))

                                Behavior on width {
                                    NumberAnimation { duration: 150; easing.type: Easing.OutQuad }
                                }
                            }

                            Canvas {
                                id: ridgeCanvas
                                anchors.fill: parent
                                onPaint: {
                                    const ctx = getContext("2d");
                                    ctx.reset();
                                    const cx = width / 2;
                                    const cy = height / 2;

                                    // 1. Outer circular progress track
                                    const ringR = 84;
                                    ctx.beginPath();
                                    ctx.arc(cx, cy, ringR, 0, Math.PI * 2);
                                    ctx.strokeStyle = "#3b4261";
                                    ctx.lineWidth = 5.5;
                                    ctx.stroke();

                                    // 2. Active progress arc
                                    if (root.smoothProgress > 0.002) {
                                        const startA = -Math.PI / 2;
                                        const endA = startA + Math.PI * 2 * root.smoothProgress;
                                        ctx.beginPath();
                                        ctx.arc(cx, cy, ringR, startA, endA);
                                        ctx.strokeStyle = root.flashMode === "pass"
                                            ? "#9ece6a"
                                            : (root.isEdgePhase ? "#bb9af7" : "#7dcfff");
                                        ctx.lineWidth = 5.5;
                                        ctx.lineCap = "round";
                                        ctx.stroke();
                                    }

                                    // 3. 24 segmented biometric fingerprint ridge arcs (inner core -> outer edges)
                                    // Ordered so center whorls fill during Step 1 (0..60%) and outer ridges fill during Step 2 (60..100%).
                                    const segments = [
                                        // Core whorl (rings 1..2)
                                        { r: 12, a0: 0.95, a1: 2.20, dy: 8 },
                                        { r: 12, a0: -2.25, a1: -0.90, dy: 8 },
                                        { r: 21, a0: -2.45, a1: -1.62, dy: 8 },
                                        { r: 21, a0: -1.42, a1: -0.65, dy: 8 },
                                        { r: 21, a0: 0.72, a1: 2.40, dy: 8 },
                                        // Mid-core ridges (rings 3..4)
                                        { r: 31, a0: -2.58, a1: -1.80, dy: 8 },
                                        { r: 31, a0: -1.60, a1: -0.82, dy: 8 },
                                        { r: 31, a0: -0.62, a1: 0.12, dy: 8 },
                                        { r: 31, a0: 0.88, a1: 1.78, dy: 8 },
                                        { r: 31, a0: 1.98, a1: 2.75, dy: 8 },
                                        { r: 41, a0: -2.68, a1: -1.96, dy: 7 },
                                        { r: 41, a0: -1.76, a1: -1.04, dy: 7 },
                                        { r: 41, a0: -0.84, a1: -0.18, dy: 7 },
                                        { r: 41, a0: 0.92, a1: 2.25, dy: 7 },
                                        // Outer ridges & edges (rings 5..6 — Step 2 edge grip)
                                        { r: 52, a0: -2.72, a1: -2.06, dy: 6 },
                                        { r: 52, a0: -1.88, a1: -1.22, dy: 6 },
                                        { r: 52, a0: -1.04, a1: -0.36, dy: 6 },
                                        { r: 52, a0: 0.76, a1: 1.56, dy: 6 },
                                        { r: 52, a0: 1.76, a1: 2.52, dy: 6 },
                                        { r: 63, a0: -2.60, a1: -1.96, dy: 5 },
                                        { r: 63, a0: -1.78, a1: -1.36, dy: 5 },
                                        { r: 63, a0: -1.18, a1: -0.54, dy: 5 },
                                        { r: 63, a0: 0.88, a1: 1.65, dy: 5 },
                                        { r: 63, a0: 1.85, a1: 2.38, dy: 5 }
                                    ];

                                    const filledCount = Math.round(root.smoothProgress * segments.length);
                                    ctx.lineWidth = 3.6;
                                    ctx.lineCap = "round";

                                    for (let i = 0; i < segments.length; i++) {
                                        const s = segments[i];
                                        ctx.beginPath();
                                        ctx.arc(cx, cy + s.dy, s.r, s.a0, s.a1);
                                        if (i < filledCount) {
                                            ctx.strokeStyle = root.flashMode === "pass"
                                                ? "#9ece6a"
                                                : (i >= 14 ? "#bb9af7" : "#7aa2f7");
                                        } else if (root.fingerPresent && i < filledCount + 3) {
                                            ctx.strokeStyle = root.flashMode === "retry" ? "#e0af68" : "#7dcfff";
                                        } else if (root.flashMode === "retry" && i === filledCount) {
                                            ctx.strokeStyle = "#e0af68";
                                        } else {
                                            ctx.strokeStyle = "#3b4261";
                                        }
                                        ctx.stroke();
                                    }
                                }
                            }
                        }

                        // Real-Time Action Headline & Coaching Instructions
                        ColumnLayout {
                            Layout.fillWidth: true
                            spacing: 6

                            Text {
                                Layout.fillWidth: true
                                horizontalAlignment: Text.AlignHCenter
                                text: root.enrollHeadline()
                                color: root.enrollHeadlineColor()
                                font.pixelSize: 21
                                font.weight: Font.Bold
                            }

                            Text {
                                Layout.fillWidth: true
                                Layout.preferredHeight: 42
                                horizontalAlignment: Text.AlignHCenter
                                text: root.enrollSubtext()
                                color: root.retryMessage.length > 0 ? root.cAmber : root.cMuted
                                font.pixelSize: 14
                                lineHeight: 1.3
                                wrapMode: Text.WordWrap
                            }
                        }

                        // Smooth Linear Progress Bar + Exact Scan Count
                        ColumnLayout {
                            Layout.fillWidth: true
                            spacing: 6

                            Rectangle {
                                Layout.fillWidth: true
                                height: 8
                                radius: 4
                                color: root.cBg

                                Rectangle {
                                    width: Math.max(root.stage > 0 ? 10 : 0, parent.width * root.smoothProgress)
                                    height: parent.height
                                    radius: 4
                                    color: root.isEdgePhase ? root.cPurple : root.cCyan
                                }
                            }

                            RowLayout {
                                Layout.fillWidth: true
                                Text {
                                    text: "Scan " + root.stage + " of " + root.totalStages
                                    color: root.cDim
                                    font.pixelSize: 12
                                    font.weight: Font.Medium
                                }
                                Item { Layout.fillWidth: true }
                                Text {
                                    text: root.pctDone + "% complete"
                                    color: root.cMuted
                                    font.pixelSize: 12
                                    font.weight: Font.DemiBold
                                }
                            }
                        }

                        // Cancel Enrollment Button
                        RowLayout {
                            Layout.fillWidth: true
                            Item { Layout.fillWidth: true }

                            Rectangle {
                                implicitWidth: cancelEnrTxt.implicitWidth + 32
                                height: 36
                                radius: 9
                                color: cancelEnrMouse.containsMouse ? root.cCardHi : root.cCard
                                border.width: 1
                                border.color: root.cBorder

                                Text {
                                    id: cancelEnrTxt
                                    anchors.centerIn: parent
                                    text: "Cancel"
                                    color: root.cText
                                    font.pixelSize: 13
                                }

                                MouseArea {
                                    id: cancelEnrMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.sendCmd({ cmd: "cancel_enroll" })
                                }
                            }
                        }
                    }

                    // ════════════════════════════════════════════════════════
                    // VIEW 3: COMPLETED
                    // ════════════════════════════════════════════════════════
                    ColumnLayout {
                        visible: root.viewState === "completed"
                        Layout.fillWidth: true
                        spacing: 16

                        Rectangle {
                            Layout.alignment: Qt.AlignHCenter
                            width: 96
                            height: 96
                            radius: 48
                            color: "#229ece6a"
                            border.width: 2
                            border.color: root.cGreen

                            Text {
                                anchors.centerIn: parent
                                text: "✓"
                                color: root.cGreen
                                font.pixelSize: 44
                                font.weight: Font.Bold
                            }
                        }

                        Text {
                            Layout.fillWidth: true
                            horizontalAlignment: Text.AlignHCenter
                            text: "Touch ID Is Ready"
                            color: root.cText
                            font.pixelSize: 22
                            font.weight: Font.Bold
                        }

                        Text {
                            Layout.fillWidth: true
                            horizontalAlignment: Text.AlignHCenter
                            text: root.enrollFingerLabel + " is enrolled. Rest your finger lightly on the Touch ID ring whenever prompted to unlock the screen (Cmd+Ctrl+Q) or approve sudo."
                            color: root.cMuted
                            font.pixelSize: 14
                            lineHeight: 1.35
                            wrapMode: Text.WordWrap
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 10

                            Item { Layout.fillWidth: true }

                            Rectangle {
                                implicitWidth: moreBtnTxt.implicitWidth + 28
                                height: 38
                                radius: 10
                                color: moreBtnMouse.containsMouse ? root.cCardHi : root.cCard
                                border.width: 1
                                border.color: root.cBorder

                                Text {
                                    id: moreBtnTxt
                                    anchors.centerIn: parent
                                    text: "Manage / Add Finger"
                                    color: root.cText
                                    font.pixelSize: 14
                                }

                                MouseArea {
                                    id: moreBtnMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: {
                                        root.viewState = "overview";
                                        root.sendCmd({ cmd: "overview" });
                                    }
                                }
                            }

                            Rectangle {
                                implicitWidth: doneBtnTxt.implicitWidth + 40
                                height: 38
                                radius: 10
                                color: doneBtnMouse.containsMouse ? "#b4e884" : root.cGreen

                                Text {
                                    id: doneBtnTxt
                                    anchors.centerIn: parent
                                    text: "Done"
                                    color: "#1a1b26"
                                    font.pixelSize: 14
                                    font.weight: Font.Bold
                                }

                                MouseArea {
                                    id: doneBtnMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.closeApp()
                                }
                            }
                        }
                    }

                    // ════════════════════════════════════════════════════════
                    // VIEW 4: SENSOR UNAVAILABLE
                    // ════════════════════════════════════════════════════════
                    ColumnLayout {
                        visible: root.viewState === "unavailable"
                        Layout.fillWidth: true
                        spacing: 14

                        Text {
                            Layout.fillWidth: true
                            text: root.errorBanner
                            color: root.cAmber
                            font.pixelSize: 14
                            wrapMode: Text.WordWrap
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            Item { Layout.fillWidth: true }
                            Rectangle {
                                implicitWidth: 96
                                height: 36
                                radius: 9
                                color: root.cCard
                                border.width: 1
                                border.color: root.cBorder
                                Text {
                                    anchors.centerIn: parent
                                    text: "Close"
                                    color: root.cText
                                    font.pixelSize: 13
                                }
                                MouseArea {
                                    anchors.fill: parent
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
