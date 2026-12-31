import QtQuick
import qs.Common
import qs.DCommon.Widgets
import qs.Services
import qs.Widgets
import qs.Modules.Plugins

PluginComponent {
    id: root

    property var popoutService: null

    readonly property string sysScriptPath: Qt.resolvedUrl("read_sys.py").toString().replace(/^file:\/\//, "")
    readonly property string quotaScriptPath: Qt.resolvedUrl("fetch_quota.py").toString().replace(/^file:\/\//, "")
    // Proc debounces globally by ID. Every display/bar needs its own IDs.
    readonly property string sysCmdId: "sysDash.sys." + Date.now() + "." + Math.random().toString(36).slice(2)
    readonly property string quotaCmdId: "sysDash.quota." + Date.now() + "." + Math.random().toString(36).slice(2)
    readonly property string stampCmdId: "sysDash.stamp." + Date.now() + "." + Math.random().toString(36).slice(2)

    // Fast telemetry state (RAM, thermals, power, battery)
    property var sysData: null
    property bool sysLoading: false
    property bool sysStale: false
    property string sysError: ""
    property int sysFailStreak: 0

    // Slow telemetry state (LLM quotas)
    property var quota: null
    property bool quotaLoading: false
    property string lastCredStamp: ""
    property string quotaError: ""
    property bool quotaFailed: false
    property int quotaFailStreak: 0
    property real offlineSince: 0
    property real nowS: Date.now() / 1000

    // Popout local UI state
    property bool boardSensorsExpanded: false

    // Settings
    readonly property bool swapOnCritical: pluginData.swapOnCritical ?? true
    readonly property int refreshSeconds: Math.max(1, pluginData.refreshSeconds ?? 3)
    readonly property int ramAmberAt: pluginData.ramAmberAt ?? 80
    readonly property int ramRedAt: pluginData.ramRedAt ?? 90
    readonly property int tempAmberAt: pluginData.tempAmberAt ?? 70
    readonly property int tempRedAt: pluginData.tempRedAt ?? 85
    readonly property int batAmberAt: pluginData.batAmberAt ?? 20
    readonly property int batRedAt: pluginData.batRedAt ?? 10

    readonly property int refreshMinutes: Math.max(1, pluginData.refreshMinutes ?? 5)
    readonly property int quotaAmberAt: pluginData.quotaAmberAt ?? 70
    readonly property int quotaRedAt: pluginData.quotaRedAt ?? 90
    readonly property int paceAhead: pluginData.paceAhead ?? 15
    readonly property bool showScoped: pluginData.showScoped ?? true
    readonly property bool showClaude: pluginData.showClaude ?? true
    readonly property bool showCodex: pluginData.showCodex ?? true
    readonly property bool showAntigravity: pluginData.showAntigravity ?? true

    // Convenience accessors
    readonly property var ram: sysData ? sysData.ram : null
    readonly property var thermals: sysData ? sysData.thermals : null
    readonly property var power: sysData ? sysData.power : null
    readonly property var battery: sysData ? sysData.battery : null

    readonly property var providers: {
        if (!quota || !quota.providers)
            return [];
        return quota.providers.filter(p =>
            !p.missing_creds && (
                (p.id === "claude" && showClaude) ||
                (p.id === "codex" && showCodex) ||
                (p.id === "antigravity" && showAntigravity) ||
                (p.id !== "claude" && p.id !== "codex" && p.id !== "antigravity")));
    }

    // ── Severity levels (0 = calm, 1 = amber, 2 = red) ───────────────────
    readonly property int ramLevel: {
        if (!ram || ram.pct === null || ram.pct === undefined)
            return 0;
        if (ram.pct >= ramRedAt)
            return 2;
        if (ram.pct >= ramAmberAt)
            return 1;
        return 0;
    }

    readonly property real maxTemp: {
        if (!thermals)
            return -1;
        const c = (thermals.cpu !== null && thermals.cpu !== undefined) ? thermals.cpu : -1;
        const g = (thermals.gpu !== null && thermals.gpu !== undefined) ? thermals.gpu : -1;
        return Math.max(c, g);
    }

    readonly property string hottestLabel: {
        if (!thermals)
            return "CPU";
        const c = (thermals.cpu !== null && thermals.cpu !== undefined) ? thermals.cpu : -1;
        const g = (thermals.gpu !== null && thermals.gpu !== undefined) ? thermals.gpu : -1;
        return g > c ? "GPU" : "CPU";
    }

    readonly property int thermalLevel: {
        if (maxTemp < 0)
            return 0;
        if (maxTemp >= tempRedAt)
            return 2;
        if (maxTemp >= tempAmberAt)
            return 1;
        return 0;
    }

    readonly property bool batteryCharging: !!(battery && battery.present && String(battery.status || "").toLowerCase() === "charging")
    readonly property bool batteryOnAc: !!(battery && battery.ac_online)

    readonly property int batteryLevel: {
        if (!battery || !battery.present || battery.pct === null || battery.pct === undefined)
            return 0;
        if (batteryOnAc || batteryCharging)
            return 0;
        if (battery.pct <= batRedAt)
            return 2;
        if (battery.pct <= batAmberAt)
            return 1;
        return 0;
    }

    readonly property var worstQuotaProvider: {
        let best = null;
        let bestLvl = -1;
        let bestPct = -1;
        for (const p of providers) {
            const w = worstWindow(p);
            const lvl = providerLevel(p);
            const pct = w ? usedPct(w) : -1;
            if (lvl > bestLvl || (lvl === bestLvl && pct > bestPct)) {
                best = p;
                bestLvl = lvl;
                bestPct = pct;
            }
        }
        return best;
    }

    readonly property int quotaLevel: worstQuotaProvider ? providerLevel(worstQuotaProvider) : 0

    // Which metric owns the top-level pill readout: "ram" | "battery" | "thermal" | "quota"
    readonly property string pillMode: {
        if (!swapOnCritical)
            return "ram";
        if (batteryLevel >= 2)
            return "battery";
        if (thermalLevel >= 2)
            return "thermal";
        if (ramLevel >= 2)
            return "ram";
        if (quotaLevel >= 2 && worstQuotaProvider)
            return "quota";
        return "ram";
    }

    popoutWidth: 440
    pillRightClickAction: () => root.refreshAll()

    // ── Formatting & helpers ─────────────────────────────────────────────
    function openProcesses() {
        if (PopoutService.toggleProcessListModal)
            PopoutService.toggleProcessListModal();
    }

    function levelColor(level) {
        if (level >= 2)
            return Theme.error;
        if (level === 1)
            return Theme.warning;
        return Theme.primary;
    }

    function textColor(level) {
        return level > 0 ? levelColor(level) : Theme.surfaceText;
    }

    function dotColor(level, charging) {
        if (level >= 2)
            return Theme.error;
        if (level === 1)
            return Theme.warning;
        if (charging)
            return Theme.primary;
        return Theme.withAlpha(Theme.surfaceVariantText, 0.35);
    }

    function tempColor(t) {
        if (t === null || t === undefined)
            return Theme.surfaceVariantText;
        if (t >= tempRedAt)
            return Theme.error;
        if (t >= tempAmberAt)
            return Theme.warning;
        return Theme.surfaceText;
    }

    function tempDialColor(t) {
        if (t === null || t === undefined)
            return Theme.surfaceVariantText;
        if (t >= tempRedAt)
            return Theme.error;
        if (t >= tempAmberAt)
            return Theme.warning;
        return Theme.primary;
    }

    function fmtBytes(b) {
        if (b === null || b === undefined)
            return "–";
        const gb = b / 1073741824;
        if (gb >= 1)
            return gb.toFixed(1) + " GB";
        return Math.max(0, Math.round(b / 1048576)) + " MB";
    }

    function fmtPct(p) {
        if (p === null || p === undefined)
            return "–";
        return Math.round(p) + "%";
    }

    function fmtTemp(t) {
        if (t === null || t === undefined)
            return "–";
        return Math.round(t) + "°";
    }

    function fmtDuration(s) {
        if (s === null || s === undefined || s <= 0)
            return "";
        const h = Math.floor(s / 3600);
        const m = Math.floor((s % 3600) / 60);
        if (h > 0)
            return h + "h " + m + "m";
        return Math.max(1, m) + "m";
    }

    function fmtRemaining(s) {
        if (s <= 0)
            return "now";
        const d = Math.floor(s / 86400);
        const h = Math.floor((s % 86400) / 3600);
        const m = Math.floor((s % 3600) / 60);
        if (d > 0)
            return d + "d " + h + "h";
        if (h > 0)
            return h + "h " + m + "m";
        return m + "m";
    }

    function fmtClock(epoch) {
        return Qt.formatDateTime(new Date(epoch * 1000), "ddd HH:mm");
    }

    function fmtAgo(epoch) {
        if (!epoch)
            return "never";
        const s = Math.max(0, nowS - epoch);
        if (s < 60)
            return "just now";
        if (s < 3600)
            return Math.floor(s / 60) + " min ago";
        return Math.floor(s / 3600) + "h " + Math.floor((s % 3600) / 60) + "m ago";
    }

    function visibleWindows(p) {
        return (p.windows || []).filter(w => w.primary || root.showScoped);
    }

    function elapsedFrac(w) {
        if (!w.window_s || !w.resets_at)
            return 0;
        const remaining = w.resets_at - nowS;
        if (remaining <= 0)
            return 1;
        return Math.min(1, Math.max(0, 1 - remaining / w.window_s));
    }

    function remainingFrac(w) {
        if (!w.window_s || !w.resets_at)
            return 0;
        const remaining = w.resets_at - nowS;
        if (remaining <= 0)
            return 0;
        return Math.min(1, Math.max(0, remaining / w.window_s));
    }

    function usedPct(w) {
        return Math.min(100, Math.max(0, w.used ?? 0));
    }

    function leftPct(w) {
        return Math.min(100, Math.max(0, 100 - usedPct(w)));
    }

    function paceDelta(w) {
        return remainingFrac(w) * 100 - leftPct(w);
    }

    function windowLevel(w) {
        const used = usedPct(w);
        if (w.limit_reached || used >= quotaRedAt)
            return 2;
        if (used >= quotaAmberAt)
            return 1;
        if (w.window_s && used >= 30 && paceDelta(w) >= paceAhead)
            return 1;
        return 0;
    }

    function providerLevel(p) {
        let m = 0;
        for (const w of visibleWindows(p))
            m = Math.max(m, windowLevel(w));
        return m;
    }

    function worstWindow(p) {
        let best = null;
        for (const w of visibleWindows(p)) {
            if (!best)
                best = w;
            else if (windowLevel(w) > windowLevel(best) || (windowLevel(w) === windowLevel(best) && usedPct(w) > usedPct(best)))
                best = w;
        }
        return best;
    }

    function logo(p) {
        if (p.id === "antigravity")
            return Qt.resolvedUrl("assets/antigravity.png");
        const c = Theme.surfaceText;
        const variant = (0.2126 * c.r + 0.7152 * c.g + 0.0722 * c.b) > 0.5 ? "white" : "black";
        const brand = p.id === "claude" ? "claude" : (p.id === "codex" ? "codex" : "antigravity");
        return Qt.resolvedUrl("assets/" + brand + "-" + variant + ".svg");
    }

    function headerSummary() {
        let parts = [];
        if (power && power.system_w !== null && power.system_w !== undefined)
            parts.push(power.system_w.toFixed(1) + " W");
        if (battery && battery.present) {
            const st = String(battery.status || "");
            if (st.toLowerCase() === "discharging" && battery.time_s)
                parts.push(fmtDuration(battery.time_s) + " left");
            else if (st.toLowerCase() === "charging" && battery.time_s)
                parts.push("Charging · " + fmtDuration(battery.time_s));
            else if (batteryOnAc)
                parts.push("AC · " + st);
            else if (st)
                parts.push(st);
        }
        if (parts.length > 0)
            return parts.join(" · ");
        return sysError || ("Updated every " + refreshSeconds + " s");
    }

    // ── Data fetching ────────────────────────────────────────────────────
    function refreshAll() {
        refreshSys();
        refreshQuota();
    }

    function refreshSys() {
        if (sysLoading)
            return;
        sysLoading = true;
        sysWatchdog.restart();
        Proc.runCommand(sysCmdId, ["@python3@", "-I", "-B", sysScriptPath], (stdout, exitCode) => {
            sysWatchdog.stop();
            sysLoading = false;
            let parsed = null;
            try {
                parsed = JSON.parse(stdout);
                if (!parsed || !parsed.ok)
                    parsed = null;
            } catch (e) {
                parsed = null;
            }
            if (!parsed) {
                sysStale = true;
                sysFailStreak = Math.min(sysFailStreak + 1, 6);
                sysError = "sensor read failed (exit " + exitCode + ")";
                return;
            }
            sysData = parsed;
            sysStale = false;
            sysFailStreak = 0;
            sysError = "";
        }, 100, 10000, root);
    }

    function refreshQuota() {
        if (quotaLoading)
            return;
        quotaLoading = true;
        quotaWatchdog.restart();
        Proc.runCommand(quotaCmdId, ["@python3@", "-I", "-B", quotaScriptPath], (stdout, exitCode) => {
            quotaWatchdog.stop();
            quotaLoading = false;
            let parsed = null;
            try {
                parsed = JSON.parse(stdout);
                if (!parsed || !parsed.providers)
                    parsed = null;
            } catch (e) {
                parsed = null;
            }
            if (!parsed) {
                quotaError = "quota fetch failed (exit " + exitCode + ")";
                noteQuotaFailure();
                return;
            }
            quota = parsed;
            quotaError = "";
            const configured = parsed.providers.filter(p => !p.missing_creds);
            const allOk = configured.length === 0 || configured.every(p => p.ok);
            if (parsed.offline) {
                if (!offlineSince)
                    offlineSince = nowS;
            } else {
                offlineSince = 0;
            }
            if (allOk)
                noteQuotaSuccess();
            else
                noteQuotaFailure();
        }, 200, 45000, root);
    }

    function checkCredStamp() {
        if (quotaLoading)
            return;
        Proc.runCommand(stampCmdId, ["@python3@", "-I", "-B", quotaScriptPath, "--cred-stamp"], (stdout, exitCode) => {
            if (exitCode !== 0)
                return;
            const stamp = (stdout || "").trim();
            if (!stamp)
                return;
            if (lastCredStamp && stamp !== lastCredStamp) {
                lastCredStamp = stamp;
                root.refreshQuota();
            } else {
                lastCredStamp = stamp;
            }
        }, 100, 5000, root);
    }

    function noteQuotaSuccess() {
        quotaFailed = false;
        quotaFailStreak = 0;
        quotaRetryTimer.stop();
    }

    function noteQuotaFailure() {
        quotaFailed = true;
        quotaFailStreak = Math.min(quotaFailStreak + 1, 8);
        const base = 30000 * Math.pow(2, quotaFailStreak - 1);
        quotaRetryTimer.interval = Math.min(base, refreshMinutes * 60 * 1000);
        quotaRetryTimer.restart();
    }

    Component.onDestruction: {
        Proc.release(sysCmdId);
        Proc.release(quotaCmdId);
        Proc.release(stampCmdId);
    }

    // ── Timers & network hooks ───────────────────────────────────────────
    Timer {
        id: sysPollTimer
        interval: root.sysStale ? Math.min(30000, root.refreshSeconds * 1000 * Math.pow(2, Math.min(root.sysFailStreak, 3))) : root.refreshSeconds * 1000
        running: true
        repeat: true
        triggeredOnStart: true
        onTriggered: root.refreshSys()
    }

    Timer {
        id: sysWatchdog
        interval: 12000
        repeat: false
        onTriggered: {
            root.sysLoading = false;
            root.sysStale = true;
            root.sysError = "sensor read timed out";
        }
    }

    Timer {
        interval: root.refreshMinutes * 60 * 1000
        running: true
        repeat: true
        triggeredOnStart: true
        onTriggered: root.refreshQuota()
    }

    Timer {
        interval: 30000
        running: true
        repeat: true
        onTriggered: {
            const t = Date.now() / 1000;
            const gap = t - root.nowS;
            root.nowS = t;
            if (gap > 180)
                reconnectTimer.restart();
        }
    }

    Timer {
        id: quotaRetryTimer
        repeat: false
        onTriggered: root.refreshQuota()
    }

    Timer {
        id: reconnectTimer
        interval: 5000
        repeat: false
        onTriggered: root.refreshQuota()
    }

    Timer {
        interval: 10000
        running: true
        repeat: true
        triggeredOnStart: true
        onTriggered: root.checkCredStamp()
    }

    Timer {
        id: quotaWatchdog
        interval: 50000
        repeat: false
        onTriggered: {
            root.quotaLoading = false;
            root.quotaError = "quota fetch timed out";
            root.noteQuotaFailure();
        }
    }

    Connections {
        target: NetworkService

        function onNetworkStatusChanged() {
            if (NetworkService.networkStatus !== "disconnected")
                reconnectTimer.restart();
        }

        function onConnectionChanged() {
            reconnectTimer.restart();
        }
    }

    TextMetrics {
        id: valMetrics
        font.pixelSize: Theme.fontSizeSmall
        text: "100%"
    }

    // ── Top-level bar pills ──────────────────────────────────────────────
    horizontalBarPill: Component {
        Row {
            spacing: Theme.spacingS
            opacity: root.sysStale ? 0.55 : 1

            // Primary readout: RAM by default, or red critical culprit if swapOnCritical is enabled
            Row {
                spacing: 4
                anchors.verticalCenter: parent.verticalCenter

                Image {
                    visible: root.pillMode === "quota" && !!root.worstQuotaProvider
                    source: root.worstQuotaProvider ? root.logo(root.worstQuotaProvider) : ""
                    width: 15
                    height: 15
                    sourceSize.width: 30
                    sourceSize.height: 30
                    fillMode: Image.PreserveAspectFit
                    smooth: true
                    anchors.verticalCenter: parent.verticalCenter
                }

                StyledText {
                    visible: root.pillMode !== "quota"
                    text: root.pillMode === "battery" ? "BAT"
                        : (root.pillMode === "thermal" ? root.hottestLabel : "RAM")
                    font.pixelSize: Theme.fontSizeSmall - 1
                    font.weight: Font.Medium
                    color: root.pillMode === "ram" ? root.textColor(root.ramLevel) : Theme.error
                    anchors.verticalCenter: parent.verticalCenter
                }

                StyledText {
                    width: Math.ceil(valMetrics.advanceWidth)
                    horizontalAlignment: Text.AlignRight
                    text: {
                        if (root.pillMode === "battery")
                            return root.fmtPct(root.battery ? root.battery.pct : null);
                        if (root.pillMode === "thermal")
                            return root.maxTemp >= 0 ? root.fmtTemp(root.maxTemp) : "–";
                        if (root.pillMode === "quota" && root.worstQuotaProvider) {
                            const w = root.worstWindow(root.worstQuotaProvider);
                            return w ? Math.round(root.leftPct(w)) + "%" : "–";
                        }
                        return root.ram ? root.fmtPct(root.ram.pct) : "–";
                    }
                    font.pixelSize: Theme.fontSizeSmall
                    font.weight: root.pillMode !== "ram" || root.ramLevel > 0 ? Font.Medium : Font.Normal
                    color: root.pillMode === "ram" ? root.textColor(root.ramLevel) : Theme.error
                    anchors.verticalCenter: parent.verticalCenter
                }
            }

            // 3 horizontal status dots: [Thermals] [Battery] [LLM Quota]
            Row {
                spacing: 4
                anchors.verticalCenter: parent.verticalCenter

                Rectangle {
                    width: 6
                    height: 6
                    radius: 3
                    color: root.dotColor(root.thermalLevel, false)
                }

                Rectangle {
                    width: 6
                    height: 6
                    radius: 3
                    color: root.dotColor(root.batteryLevel, root.batteryCharging)
                }

                Rectangle {
                    width: 6
                    height: 6
                    radius: 3
                    color: root.dotColor(root.quotaLevel, false)
                }
            }
        }
    }

    verticalBarPill: Component {
        Column {
            spacing: 3
            opacity: root.sysStale ? 0.55 : 1

            StyledText {
                text: root.pillMode === "battery" ? "BAT"
                    : (root.pillMode === "thermal" ? root.hottestLabel
                    : (root.pillMode === "quota" ? "LLM" : "RAM"))
                font.pixelSize: Theme.fontSizeSmall - 2
                color: root.pillMode === "ram" ? root.textColor(root.ramLevel) : Theme.error
                anchors.horizontalCenter: parent.horizontalCenter
            }

            StyledText {
                text: {
                    if (root.pillMode === "battery")
                        return root.fmtPct(root.battery ? root.battery.pct : null);
                    if (root.pillMode === "thermal")
                        return root.maxTemp >= 0 ? root.fmtTemp(root.maxTemp) : "–";
                    if (root.pillMode === "quota" && root.worstQuotaProvider) {
                        const w = root.worstWindow(root.worstQuotaProvider);
                        return w ? Math.round(root.leftPct(w)) + "%" : "–";
                    }
                    return root.ram ? root.fmtPct(root.ram.pct) : "–";
                }
                font.pixelSize: Theme.fontSizeSmall - 2
                color: root.pillMode === "ram" ? root.textColor(root.ramLevel) : Theme.error
                anchors.horizontalCenter: parent.horizontalCenter
            }

            Row {
                spacing: 3
                anchors.horizontalCenter: parent.horizontalCenter

                Rectangle { width: 5; height: 5; radius: 2.5; color: root.dotColor(root.thermalLevel, false) }
                Rectangle { width: 5; height: 5; radius: 2.5; color: root.dotColor(root.batteryLevel, root.batteryCharging) }
                Rectangle { width: 5; height: 5; radius: 2.5; color: root.dotColor(root.quotaLevel, false) }
            }
        }
    }

    // ── Compact Thermal Arc Dial ─────────────────────────────────────────
    Component {
        id: miniDial

        Column {
            id: dialItem
            property string title: ""
            property var tempVal: null
            property var avgVal: null
            readonly property real frac: tempVal !== null && tempVal !== undefined
                ? Math.max(0, Math.min(1, (tempVal - 20) / 80))
                : 0
            readonly property color dialColor: root.tempDialColor(tempVal)

            spacing: 0

            Item {
                width: 82
                height: 74
                anchors.horizontalCenter: parent.horizontalCenter

                Canvas {
                    anchors.fill: parent
                    antialiasing: true

                    property real progress: dialItem.frac
                    property color strokeColor: dialItem.dialColor
                    property color trackColor: Theme.withAlpha(Theme.surfaceVariantText, 0.22)

                    onProgressChanged: requestPaint()
                    onStrokeColorChanged: requestPaint()
                    onTrackColorChanged: requestPaint()

                    onPaint: {
                        const ctx = getContext("2d");
                        ctx.reset();
                        const cx = width / 2;
                        const cy = height / 2 + 5;
                        const r = 31;
                        const startAngle = Math.PI * 0.75;
                        const sweep = Math.PI * 1.5;

                        ctx.lineWidth = 6;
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
                    anchors.verticalCenterOffset: 4
                    spacing: 0

                    StyledText {
                        anchors.horizontalCenter: parent.horizontalCenter
                        text: root.fmtTemp(dialItem.tempVal)
                        font.pixelSize: 16
                        font.weight: Font.Bold
                        color: dialItem.dialColor
                    }

                    StyledText {
                        anchors.horizontalCenter: parent.horizontalCenter
                        text: dialItem.title
                        font.pixelSize: Theme.fontSizeSmall - 2
                        font.weight: Font.Medium
                        color: Theme.surfaceVariantText
                    }
                }
            }

            StyledText {
                anchors.horizontalCenter: parent.horizontalCenter
                visible: dialItem.avgVal !== null && dialItem.avgVal !== undefined
                text: dialItem.avgVal !== null && dialItem.avgVal !== undefined
                    ? ("avg " + Math.round(dialItem.avgVal) + "°")
                    : ""
                font.pixelSize: Theme.fontSizeSmall - 2
                color: Theme.surfaceVariantText
            }
        }
    }

    // ── Bento Dashboard Popout ───────────────────────────────────────────
    popoutContent: Component {
        PopoutComponent {
            headerText: "System"
            detailsText: root.headerSummary()
            showCloseButton: true

            headerActions: Component {
                Row {
                    spacing: 2

                    Rectangle {
                        width: 32
                        height: 32
                        radius: 16
                        color: procBtnArea.containsMouse ? Theme.withAlpha(Theme.primary, 0.15) : "transparent"

                        DIcon {
                            anchors.centerIn: parent
                            name: "memory"
                            size: Theme.iconSize - 4
                            color: Theme.surfaceText
                        }

                        MouseArea {
                            id: procBtnArea
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: Qt.PointingHandCursor
                            onClicked: root.openProcesses()
                        }
                    }

                    Rectangle {
                        width: 32
                        height: 32
                        radius: 16
                        color: refreshArea.containsMouse ? Theme.withAlpha(Theme.primary, 0.15) : "transparent"

                        DIcon {
                            anchors.centerIn: parent
                            name: "refresh"
                            size: Theme.iconSize - 4
                            color: (root.sysLoading || root.quotaLoading) ? Theme.primary : Theme.surfaceText
                        }

                        MouseArea {
                            id: refreshArea
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: Qt.PointingHandCursor
                            onClicked: root.refreshAll()
                        }
                    }
                }
            }

            Column {
                width: parent.width
                spacing: Theme.spacingS

                // ── Row 1: Thermals + Battery & Power ────────────────────
                Row {
                    id: topBentoRow
                    width: parent.width
                    spacing: Theme.spacingS
                    readonly property real cardW: (width - spacing) / 2
                    readonly property real rowH: Math.max(thermCol.implicitHeight, batCol.implicitHeight) + Theme.spacingM * 2

                    // Thermals Card
                    StyledRect {
                        width: topBentoRow.cardW
                        height: topBentoRow.rowH
                        radius: Theme.cornerRadius
                        color: Theme.surfaceContainerHigh

                        Column {
                            id: thermCol
                            x: Theme.spacingM
                            y: Theme.spacingM
                            width: parent.width - Theme.spacingM * 2
                            spacing: Theme.spacingXS

                            Item {
                                width: parent.width
                                height: thermTitle.implicitHeight

                                StyledText {
                                    id: thermTitle
                                    anchors.left: parent.left
                                    text: "Thermals"
                                    font.pixelSize: Theme.fontSizeSmall
                                    font.weight: Font.Bold
                                    color: Theme.surfaceVariantText
                                }

                                Rectangle {
                                    width: 7
                                    height: 7
                                    radius: 3.5
                                    anchors.right: parent.right
                                    anchors.verticalCenter: parent.verticalCenter
                                    color: root.dotColor(root.thermalLevel, false)
                                }
                            }

                            Row {
                                anchors.horizontalCenter: parent.horizontalCenter
                                spacing: Theme.spacingS

                                Loader {
                                    sourceComponent: miniDial
                                    onLoaded: {
                                        item.title = "CPU";
                                        item.tempVal = Qt.binding(() => root.thermals ? root.thermals.cpu : null);
                                        item.avgVal = Qt.binding(() => root.thermals ? root.thermals.cpu_avg : null);
                                    }
                                }

                                Loader {
                                    sourceComponent: miniDial
                                    onLoaded: {
                                        item.title = "GPU";
                                        item.tempVal = Qt.binding(() => root.thermals ? root.thermals.gpu : null);
                                        item.avgVal = Qt.binding(() => root.thermals ? root.thermals.gpu_avg : null);
                                    }
                                }
                            }

                            // Collapsible board sensors toggle
                            Item {
                                visible: !!(root.thermals && root.thermals.extras && root.thermals.extras.length > 0)
                                width: parent.width
                                height: sensorToggleLbl.implicitHeight + 4

                                StyledText {
                                    id: sensorToggleLbl
                                    anchors.left: parent.left
                                    anchors.verticalCenter: parent.verticalCenter
                                    text: (root.boardSensorsExpanded ? "▾ " : "▸ ")
                                        + "Board sensors (" + (root.thermals && root.thermals.extras ? root.thermals.extras.length : 0) + ")"
                                    font.pixelSize: Theme.fontSizeSmall - 1
                                    color: sensorToggleArea.containsMouse ? Theme.primary : Theme.surfaceVariantText
                                }

                                MouseArea {
                                    id: sensorToggleArea
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.boardSensorsExpanded = !root.boardSensorsExpanded
                                }
                            }
                        }
                    }

                    // Battery & Power Card
                    StyledRect {
                        width: topBentoRow.cardW
                        height: topBentoRow.rowH
                        radius: Theme.cornerRadius
                        color: Theme.surfaceContainerHigh

                        Column {
                            id: batCol
                            x: Theme.spacingM
                            y: Theme.spacingM
                            width: parent.width - Theme.spacingM * 2
                            spacing: Theme.spacingS

                            Item {
                                width: parent.width
                                height: batTitle.implicitHeight

                                StyledText {
                                    id: batTitle
                                    anchors.left: parent.left
                                    text: (root.battery && root.battery.present) ? "Battery" : "Power"
                                    font.pixelSize: Theme.fontSizeSmall
                                    font.weight: Font.Bold
                                    color: Theme.surfaceVariantText
                                }

                                Rectangle {
                                    width: 7
                                    height: 7
                                    radius: 3.5
                                    anchors.right: parent.right
                                    anchors.verticalCenter: parent.verticalCenter
                                    color: root.dotColor(root.batteryLevel, root.batteryCharging)
                                }
                            }

                            Item {
                                visible: !!(root.battery && root.battery.present)
                                width: parent.width
                                height: batPctTxt.implicitHeight

                                StyledText {
                                    id: batPctTxt
                                    anchors.left: parent.left
                                    text: root.fmtPct(root.battery ? root.battery.pct : null)
                                    font.pixelSize: 22
                                    font.weight: Font.Bold
                                    color: root.batteryCharging ? Theme.primary : root.textColor(root.batteryLevel)
                                }

                                StyledText {
                                    anchors.right: parent.right
                                    anchors.baseline: batPctTxt.baseline
                                    text: root.battery ? (root.battery.status || "") : ""
                                    font.pixelSize: Theme.fontSizeSmall - 1
                                    color: Theme.surfaceVariantText
                                }
                            }

                            Rectangle {
                                visible: !!(root.battery && root.battery.present)
                                width: parent.width
                                height: 7
                                radius: 3.5
                                color: Theme.withAlpha(Theme.surfaceVariantText, 0.2)

                                Rectangle {
                                    width: parent.width * Math.max(0, Math.min(1, (root.battery && root.battery.pct !== null && root.battery.pct !== undefined) ? root.battery.pct / 100 : 0))
                                    height: parent.height
                                    radius: parent.radius
                                    color: root.batteryLevel >= 2 ? Theme.error : (root.batteryLevel === 1 ? Theme.warning : Theme.primary)
                                }
                            }

                            StyledText {
                                visible: !!(root.battery && root.battery.present)
                                width: parent.width
                                text: {
                                    if (!root.battery)
                                        return "–";
                                    const st = String(root.battery.status || "").toLowerCase();
                                    if (st === "discharging" && root.battery.time_s)
                                        return root.fmtDuration(root.battery.time_s) + " remaining";
                                    if (st === "charging" && root.battery.time_s)
                                        return root.fmtDuration(root.battery.time_s) + " to full";
                                    if (root.batteryOnAc)
                                        return "On AC power";
                                    return st || "–";
                                }
                                font.pixelSize: Theme.fontSizeSmall - 1
                                color: Theme.surfaceText
                            }

                            StyledText {
                                width: parent.width
                                text: {
                                    let segs = [];
                                    if (root.power && root.power.system_w !== null && root.power.system_w !== undefined)
                                        segs.push(root.power.system_w.toFixed(1) + " W sys");
                                    if (root.power && root.power.ac_w !== null && root.power.ac_w !== undefined && root.power.ac_w >= 1.0)
                                        segs.push(root.power.ac_w.toFixed(1) + " W AC");
                                    else if (root.power && root.power.heatpipe_w !== null && root.power.heatpipe_w !== undefined)
                                        segs.push(root.power.heatpipe_w.toFixed(1) + " W pipe");
                                    return segs.length > 0 ? segs.join(" · ") : "–";
                                }
                                font.pixelSize: Theme.fontSizeSmall - 1
                                color: Theme.surfaceVariantText
                            }

                            StyledText {
                                visible: !!(root.battery && root.battery.present && (root.battery.health_pct || root.battery.cycles))
                                width: parent.width
                                text: {
                                    let segs = [];
                                    if (root.battery && root.battery.health_pct)
                                        segs.push(Math.round(root.battery.health_pct) + "% health");
                                    if (root.battery && root.battery.cycles !== null && root.battery.cycles !== undefined)
                                        segs.push(root.battery.cycles + " cyc");
                                    return segs.join(" · ");
                                }
                                font.pixelSize: Theme.fontSizeSmall - 2
                                color: Theme.surfaceVariantText
                            }
                        }
                    }
                }

                // ── Collapsible Board Sensors Drawer ─────────────────────
                StyledRect {
                    visible: root.boardSensorsExpanded && !!(root.thermals && root.thermals.extras && root.thermals.extras.length > 0)
                    width: parent.width
                    radius: Theme.cornerRadius
                    color: Theme.surfaceContainerHigh
                    implicitHeight: extrasCol.implicitHeight + Theme.spacingM * 2

                    Column {
                        id: extrasCol
                        x: Theme.spacingM
                        y: Theme.spacingM
                        width: parent.width - Theme.spacingM * 2
                        spacing: Theme.spacingXS

                        StyledText {
                            text: "Board Sensors"
                            font.pixelSize: Theme.fontSizeSmall
                            font.weight: Font.Bold
                            color: Theme.surfaceVariantText
                        }

                        Repeater {
                            model: root.thermals ? (root.thermals.extras || []) : []

                            delegate: Column {
                                required property var modelData
                                width: extrasCol.width
                                spacing: 2

                                Item {
                                    width: parent.width
                                    height: exLbl.implicitHeight

                                    StyledText {
                                        id: exLbl
                                        anchors.left: parent.left
                                        text: modelData.label
                                        font.pixelSize: Theme.fontSizeSmall - 1
                                        color: Theme.surfaceText
                                    }

                                    StyledText {
                                        anchors.right: parent.right
                                        text: modelData.temp.toFixed(1) + " °C"
                                        font.pixelSize: Theme.fontSizeSmall - 1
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
                                        color: root.tempDialColor(modelData.temp)
                                    }
                                }
                            }
                        }
                    }
                }

                // ── Row 2: Memory Card (click to open Process List) ──────
                StyledRect {
                    width: parent.width
                    radius: Theme.cornerRadius
                    color: memArea.containsMouse
                        ? Theme.withAlpha(Theme.primary, 0.10)
                        : Theme.surfaceContainerHigh
                    implicitHeight: memCol.implicitHeight + Theme.spacingM * 2

                    MouseArea {
                        id: memArea
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: root.openProcesses()
                    }

                    Column {
                        id: memCol
                        x: Theme.spacingM
                        y: Theme.spacingM
                        width: parent.width - Theme.spacingM * 2
                        spacing: Theme.spacingXS

                        Item {
                            width: parent.width
                            height: memHdr.implicitHeight

                            StyledText {
                                id: memHdr
                                anchors.left: parent.left
                                text: "Memory"
                                font.pixelSize: Theme.fontSizeSmall
                                font.weight: Font.Bold
                                color: Theme.surfaceVariantText
                            }

                            StyledText {
                                anchors.right: parent.right
                                text: "Processes ›"
                                font.pixelSize: Theme.fontSizeSmall - 1
                                color: memArea.containsMouse ? Theme.primary : Theme.surfaceVariantText
                            }
                        }

                        Item {
                            width: parent.width
                            height: memUsedTxt.implicitHeight

                            Row {
                                anchors.left: parent.left
                                spacing: 6

                                StyledText {
                                    id: memUsedTxt
                                    text: root.ram ? root.fmtBytes(root.ram.used) : "–"
                                    font.pixelSize: Theme.fontSizeMedium
                                    font.weight: Font.Bold
                                    color: Theme.surfaceText
                                    anchors.verticalCenter: parent.verticalCenter
                                }

                                StyledText {
                                    text: root.ram ? ("of " + root.fmtBytes(root.ram.total)) : ""
                                    font.pixelSize: Theme.fontSizeSmall
                                    color: Theme.surfaceVariantText
                                    anchors.verticalCenter: parent.verticalCenter
                                }
                            }

                            StyledText {
                                anchors.right: parent.right
                                anchors.verticalCenter: parent.verticalCenter
                                text: root.ram ? root.fmtPct(root.ram.pct) : "–"
                                font.pixelSize: Theme.fontSizeMedium
                                font.weight: Font.Bold
                                color: root.textColor(root.ramLevel)
                            }
                        }

                        Rectangle {
                            width: parent.width
                            height: 7
                            radius: 3.5
                            color: Theme.withAlpha(Theme.surfaceVariantText, 0.2)

                            Rectangle {
                                width: parent.width * Math.max(0, Math.min(1, root.ram ? root.ram.pct / 100 : 0))
                                height: parent.height
                                radius: parent.radius
                                color: root.levelColor(root.ramLevel)
                            }
                        }

                        Item {
                            width: parent.width
                            height: memFreeLbl.implicitHeight

                            StyledText {
                                id: memFreeLbl
                                anchors.left: parent.left
                                text: root.ram ? ("Free " + root.fmtBytes(root.ram.available)) : "–"
                                font.pixelSize: Theme.fontSizeSmall - 1
                                color: Theme.surfaceVariantText
                            }

                            StyledText {
                                anchors.right: parent.right
                                text: root.ram ? ("Swap " + root.fmtBytes(root.ram.swap_used) + " / " + root.fmtBytes(root.ram.swap_total)) : "–"
                                font.pixelSize: Theme.fontSizeSmall - 1
                                color: Theme.surfaceVariantText
                            }
                        }
                    }
                }

                // ── Row 3: LLM Quota Card (Compact Horizontal Pace Bars) ─
                StyledRect {
                    visible: root.providers.length > 0
                    width: parent.width
                    radius: Theme.cornerRadius
                    color: Theme.surfaceContainerHigh
                    implicitHeight: quotaCol.implicitHeight + Theme.spacingM * 2

                    Column {
                        id: quotaCol
                        x: Theme.spacingM
                        y: Theme.spacingM
                        width: parent.width - Theme.spacingM * 2
                        spacing: Theme.spacingS

                        Item {
                            width: parent.width
                            height: qHdr.implicitHeight

                            Row {
                                id: qHdr
                                anchors.left: parent.left
                                spacing: 6

                                StyledText {
                                    text: "LLM Quota"
                                    font.pixelSize: Theme.fontSizeSmall
                                    font.weight: Font.Bold
                                    color: Theme.surfaceVariantText
                                    anchors.verticalCenter: parent.verticalCenter
                                }

                                Rectangle {
                                    width: 7
                                    height: 7
                                    radius: 3.5
                                    anchors.verticalCenter: parent.verticalCenter
                                    color: root.dotColor(root.quotaLevel, false)
                                }
                            }

                            StyledText {
                                anchors.right: parent.right
                                anchors.verticalCenter: parent.verticalCenter
                                text: {
                                    if (root.quotaLoading)
                                        return "Refreshing…";
                                    if (!root.quota)
                                        return root.quotaError || "Waiting…";
                                    if (root.offlineSince)
                                        return "Offline since " + root.fmtClock(root.offlineSince);
                                    return "Updated " + root.fmtAgo(root.quota.fetched_at);
                                }
                                font.pixelSize: Theme.fontSizeSmall - 1
                                color: Theme.surfaceVariantText
                            }
                        }

                        Repeater {
                            model: root.providers

                            delegate: Column {
                                id: provBlock
                                required property var modelData
                                required property int index
                                readonly property var p: modelData
                                width: quotaCol.width
                                spacing: 5

                                // Subtle divider between providers (hidden on first)
                                Rectangle {
                                    visible: index > 0
                                    width: parent.width
                                    height: 1
                                    color: Theme.withAlpha(Theme.surfaceVariantText, 0.14)
                                }

                                Item {
                                    width: parent.width
                                    height: provTitleRow.implicitHeight

                                    Row {
                                        id: provTitleRow
                                        anchors.left: parent.left
                                        spacing: 6

                                        Image {
                                            source: root.logo(provBlock.p)
                                            width: 15
                                            height: 15
                                            sourceSize.width: 30
                                            sourceSize.height: 30
                                            fillMode: Image.PreserveAspectFit
                                            smooth: true
                                            anchors.verticalCenter: parent.verticalCenter
                                        }

                                        StyledText {
                                            text: provBlock.p.name
                                            font.pixelSize: Theme.fontSizeSmall
                                            font.weight: Font.Bold
                                            color: Theme.surfaceText
                                            anchors.verticalCenter: parent.verticalCenter
                                        }

                                        StyledText {
                                            text: provBlock.p.plan ? String(provBlock.p.plan).toUpperCase() : ""
                                            font.pixelSize: Theme.fontSizeSmall - 2
                                            color: Theme.surfaceVariantText
                                            anchors.verticalCenter: parent.verticalCenter
                                        }
                                    }

                                    StyledText {
                                        anchors.right: parent.right
                                        anchors.verticalCenter: parent.verticalCenter
                                        text: provBlock.p.limit_reached ? "LIMIT REACHED" : ""
                                        font.pixelSize: Theme.fontSizeSmall - 1
                                        font.weight: Font.Bold
                                        color: Theme.error
                                        visible: text.length > 0
                                    }
                                }

                                Repeater {
                                    model: root.visibleWindows(provBlock.p)

                                    delegate: Item {
                                        id: winRow
                                        required property var modelData
                                        readonly property var w: modelData
                                        readonly property int lvl: root.windowLevel(w)
                                        readonly property real pctLeft: root.leftPct(w)
                                        readonly property real remFrac: root.remainingFrac(w)
                                        readonly property bool hasPace: !!w.window_s && !!w.resets_at
                                        width: provBlock.width
                                        height: Math.max(winLbl.implicitHeight, 16)

                                        StyledText {
                                            id: winLbl
                                            width: 56
                                            anchors.left: parent.left
                                            anchors.verticalCenter: parent.verticalCenter
                                            elide: Text.ElideRight
                                            text: winRow.w.label || ""
                                            font.pixelSize: Theme.fontSizeSmall - 1
                                            color: Theme.surfaceVariantText
                                        }

                                        Item {
                                            id: barWrap
                                            anchors.left: winLbl.right
                                            anchors.leftMargin: 6
                                            anchors.right: pctLbl.left
                                            anchors.rightMargin: 8
                                            anchors.verticalCenter: parent.verticalCenter
                                            height: 11

                                            Rectangle {
                                                anchors.left: parent.left
                                                anchors.right: parent.right
                                                anchors.verticalCenter: parent.verticalCenter
                                                height: 6
                                                radius: 3
                                                color: Theme.withAlpha(Theme.surfaceVariantText, 0.22)

                                                Rectangle {
                                                    width: parent.width * Math.min(1, winRow.pctLeft / 100)
                                                    height: parent.height
                                                    radius: parent.radius
                                                    color: root.levelColor(winRow.lvl)
                                                }
                                            }

                                            // Pace tick mark (expected % left for time remaining in the window)
                                            Rectangle {
                                                visible: winRow.hasPace
                                                width: 2
                                                height: 10
                                                radius: 1
                                                x: Math.max(0, Math.min(parent.width - width, parent.width * winRow.remFrac - width / 2))
                                                anchors.verticalCenter: parent.verticalCenter
                                                color: Theme.surfaceText
                                            }
                                        }

                                        StyledText {
                                            id: pctLbl
                                            width: 38
                                            horizontalAlignment: Text.AlignRight
                                            anchors.right: resetLbl.visible ? resetLbl.left : parent.right
                                            anchors.rightMargin: resetLbl.visible ? 6 : 0
                                            anchors.verticalCenter: parent.verticalCenter
                                            text: Math.round(winRow.pctLeft) + "%"
                                            font.pixelSize: Theme.fontSizeSmall - 1
                                            font.weight: Font.Bold
                                            color: root.textColor(winRow.lvl)
                                        }

                                        StyledText {
                                            id: resetLbl
                                            visible: !!winRow.w.resets_at
                                            width: 56
                                            horizontalAlignment: Text.AlignRight
                                            anchors.right: parent.right
                                            anchors.verticalCenter: parent.verticalCenter
                                            text: winRow.w.resets_at ? root.fmtRemaining(winRow.w.resets_at - root.nowS) : ""
                                            font.pixelSize: Theme.fontSizeSmall - 2
                                            color: Theme.surfaceVariantText
                                        }
                                    }
                                }

                                Repeater {
                                    model: provBlock.p.notes || []

                                    delegate: StyledText {
                                        required property var modelData
                                        width: provBlock.width
                                        text: modelData
                                        font.pixelSize: Theme.fontSizeSmall - 2
                                        color: Theme.surfaceVariantText
                                        wrapMode: Text.WordWrap
                                    }
                                }

                                StyledText {
                                    visible: !!provBlock.p.error && root.visibleWindows(provBlock.p).length === 0
                                    width: provBlock.width
                                    text: provBlock.p.error || ""
                                    font.pixelSize: Theme.fontSizeSmall - 2
                                    color: Theme.surfaceVariantText
                                    wrapMode: Text.WordWrap
                                }
                            }
                        }

                        StyledText {
                            visible: root.providers.length === 0
                            width: parent.width
                            text: root.quotaError || "No LLM providers enabled or waiting for first fetch."
                            font.pixelSize: Theme.fontSizeSmall - 1
                            color: Theme.surfaceVariantText
                            wrapMode: Text.WordWrap
                        }
                    }
                }
            }
        }
    }
}
