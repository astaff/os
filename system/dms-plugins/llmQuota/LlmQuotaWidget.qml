import QtQuick
import qs.Common
import qs.Widgets
import qs.Services
import qs.Modules.Plugins

PluginComponent {
    id: root

    property var popoutService: null

    readonly property string scriptPath: Qt.resolvedUrl("fetch.py").toString().replace(/^file:\/\//, "")
    // Proc debounces globally by ID. Every display/bar needs its own callback.
    readonly property string fetchCommandId: "llmQuota.fetch." + Date.now() + "." + Math.random().toString(36).slice(2)
    readonly property string stampCommandId: "llmQuota.stamp." + Date.now() + "." + Math.random().toString(36).slice(2)
    property var quota: null
    property bool loading: false
    property string lastCredStamp: ""
    property string loadError: ""
    property bool fetchFailed: false      // last fetch produced no usable JSON or every provider failed
    property int failStreak: 0
    property real offlineSince: 0         // epoch seconds, 0 when online
    property real nowS: Date.now() / 1000

    readonly property int refreshMinutes: Math.max(1, pluginData.refreshMinutes ?? 5)
    readonly property int amberAt: pluginData.amberAt ?? 70
    readonly property int redAt: pluginData.redAt ?? 90
    readonly property int paceAhead: pluginData.paceAhead ?? 15
    readonly property bool showScoped: pluginData.showScoped ?? true
    readonly property bool showClaude: pluginData.showClaude ?? true
    readonly property bool showCodex: pluginData.showCodex ?? true
    readonly property bool showAntigravity: pluginData.showAntigravity ?? true

    readonly property var providers: {
        if (!quota || !quota.providers)
            return [];
        return quota.providers.filter(p =>
            (p.id === "claude" && showClaude) ||
            (p.id === "codex" && showCodex) ||
            (p.id === "antigravity" && showAntigravity) ||
            (p.id !== "claude" && p.id !== "codex" && p.id !== "antigravity"));
    }

    popoutWidth: 400
    pillRightClickAction: () => root.refresh()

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

    function usedPct(w) {
        return Math.min(100, Math.max(0, w.used ?? 0));
    }

    function paceDelta(w) {
        return usedPct(w) - elapsedFrac(w) * 100;
    }

    // 0 = fine, 1 = amber, 2 = red
    function windowLevel(w) {
        const used = usedPct(w);
        if (w.limit_reached || used >= redAt)
            return 2;
        if (used >= amberAt)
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

    function levelColor(level) {
        return level >= 2 ? Theme.error : (level === 1 ? Theme.warning : Theme.primary);
    }

    function textColor(level) {
        return level > 0 ? levelColor(level) : Theme.surfaceText;
    }

    function logo(p) {
        // The antigravity icon is the actual brand mark (colorful PNG shipped
        // with the agy editor package); it is theme-independent, unlike the
        // one-color claude/codex SVGs.
        if (p.id === "antigravity")
            return Qt.resolvedUrl("assets/antigravity.png");
        const c = Theme.surfaceText;
        const variant = (0.2126 * c.r + 0.7152 * c.g + 0.0722 * c.b) > 0.5 ? "white" : "black";
        const brand = p.id === "claude" ? "claude" : (p.id === "codex" ? "codex" : "antigravity");
        return Qt.resolvedUrl("assets/" + brand + "-" + variant + ".svg");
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
        return Math.floor(s / 3600) + " h " + Math.floor((s % 3600) / 60) + " min ago";
    }

    function paceText(w) {
        if (!w.window_s || !w.resets_at)
            return "";
        const e = Math.round(elapsedFrac(w) * 100);
        const d = Math.round(paceDelta(w));
        if (Math.abs(d) < 5)
            return e + "% of window elapsed · on pace";
        if (d > 0)
            return e + "% of window elapsed · " + d + " pts ahead of pace";
        return e + "% of window elapsed · " + (-d) + " pts under pace";
    }

    function refresh() {
        if (loading)
            return;
        loading = true;
        fetchWatchdog.restart();
        Proc.runCommand(fetchCommandId, ["@python3@", "-I", scriptPath], (stdout, exitCode) => {
            fetchWatchdog.stop();
            loading = false;
            let parsed = null;
            try {
                parsed = JSON.parse(stdout);
                if (!parsed || !parsed.providers)
                    parsed = null;
            } catch (e) {
                parsed = null;
            }
            if (!parsed) {
                // keep the last good data on screen, but say the fetcher itself broke
                loadError = "fetch.py gave no usable JSON (exit " + exitCode + ")";
                noteFailure();
                return;
            }
            quota = parsed;
            loadError = "";
            const allOk = parsed.providers.length > 0 && parsed.providers.every(p => p.ok);
            if (parsed.offline) {
                if (!offlineSince)
                    offlineSince = nowS;
            } else {
                offlineSince = 0;
            }
            if (allOk)
                noteSuccess();
            else
                noteFailure();
        }, 200, 45000, root);
    }

    function checkCredStamp() {
        if (loading)
            return;
        Proc.runCommand(stampCommandId, ["@python3@", "-I", scriptPath, "--cred-stamp"], (stdout, exitCode) => {
            if (exitCode !== 0)
                return;
            const stamp = (stdout || "").trim();
            if (!stamp)
                return;
            if (lastCredStamp && stamp !== lastCredStamp) {
                lastCredStamp = stamp;
                root.refresh();
            } else {
                lastCredStamp = stamp;
            }
        }, 100, 5000, root);
    }

    Component.onDestruction: {
        Proc.release(fetchCommandId);
        Proc.release(stampCommandId);
    }

    function noteSuccess() {
        fetchFailed = false;
        failStreak = 0;
        retryTimer.stop();
    }

    // Retry at 30 s, 1 min, 2 min, 4 min... capped at the normal interval, so a
    // boot-time or transient outage recovers quickly without hammering anything.
    function noteFailure() {
        fetchFailed = true;
        failStreak = Math.min(failStreak + 1, 8);
        const base = 30000 * Math.pow(2, failStreak - 1);
        retryTimer.interval = Math.min(base, refreshMinutes * 60 * 1000);
        retryTimer.restart();
    }

    function offlineText() {
        if (!offlineSince)
            return "";
        return "offline " + fmtAgo(offlineSince).replace(/ ago$/, "");
    }

    Timer {
        interval: root.refreshMinutes * 60 * 1000
        running: true
        repeat: true
        triggeredOnStart: true
        onTriggered: root.refresh()
    }

    Timer {
        interval: 30000
        running: true
        repeat: true
        onTriggered: {
            const t = Date.now() / 1000;
            const gap = t - root.nowS;
            root.nowS = t;
            if (gap > 180)   // clock jumped: resume from suspend, refresh once the network settles
                reconnectTimer.restart();
        }
    }

    Timer {
        id: retryTimer
        repeat: false
        onTriggered: root.refresh()
    }

    Timer {
        id: reconnectTimer
        interval: 5000
        repeat: false
        onTriggered: root.refresh()
    }

    Timer {
        id: credWatchTimer
        interval: 10000
        running: true
        repeat: true
        triggeredOnStart: true
        onTriggered: root.checkCredStamp()
    }

    Timer {
        id: fetchWatchdog
        interval: 50000
        repeat: false
        onTriggered: {
            root.loading = false;
            root.loadError = "fetch.py timed out";
            root.noteFailure();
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
        id: pctMetrics
        font.pixelSize: Theme.fontSizeSmall
        text: "100%"
    }

    horizontalBarPill: Component {
        Row {
            spacing: Theme.spacingS

            Repeater {
                model: root.providers

                delegate: Row {
                    id: cell
                    required property var modelData
                    readonly property var p: modelData
                    readonly property int lvl: root.providerLevel(p)
                    readonly property var worst: root.worstWindow(p)
                    spacing: Theme.spacingXS
                    anchors.verticalCenter: parent.verticalCenter

                    Image {
                        source: root.logo(cell.p)
                        width: 20
                        height: 20
                        sourceSize.width: 40
                        sourceSize.height: 40
                        fillMode: Image.PreserveAspectFit
                        smooth: true
                        anchors.verticalCenter: parent.verticalCenter
                    }

                    StyledText {
                        width: Math.ceil(pctMetrics.advanceWidth)
                        horizontalAlignment: Text.AlignRight
                        text: cell.worst ? Math.round(root.usedPct(cell.worst)) + "%" : "–"
                        font.pixelSize: Theme.fontSizeSmall
                        color: root.textColor(cell.lvl)
                        anchors.verticalCenter: parent.verticalCenter
                    }
                }
            }

            StyledText {
                visible: root.providers.length === 0
                text: root.loading ? "LLM …" : "LLM ?"
                font.pixelSize: Theme.fontSizeSmall
                color: Theme.surfaceVariantText
                anchors.verticalCenter: parent.verticalCenter
            }
        }
    }

    verticalBarPill: Component {
        Column {
            spacing: Theme.spacingXS

            Repeater {
                model: root.providers

                delegate: Column {
                    id: vcell
                    required property var modelData
                    readonly property var p: modelData
                    readonly property int lvl: root.providerLevel(p)
                    readonly property var worst: root.worstWindow(p)
                    anchors.horizontalCenter: parent.horizontalCenter

                    Image {
                        source: root.logo(vcell.p)
                        width: 20
                        height: 20
                        sourceSize.width: 40
                        sourceSize.height: 40
                        fillMode: Image.PreserveAspectFit
                        smooth: true
                        anchors.horizontalCenter: parent.horizontalCenter
                    }

                    StyledText {
                        text: vcell.worst ? Math.round(root.usedPct(vcell.worst)) + "%" : "–"
                        font.pixelSize: Theme.fontSizeSmall - 2
                        color: root.textColor(vcell.lvl)
                        anchors.horizontalCenter: parent.horizontalCenter
                    }
                }
            }
        }
    }

    popoutContent: Component {
        PopoutComponent {
            headerText: "LLM quota"
            detailsText: {
                if (root.loading)
                    return "Refreshing…";
                if (!root.quota)
                    return root.loadError || "No data yet";
                let s = root.offlineSince ? "Offline since " + root.fmtClock(root.offlineSince)
                                          : "Updated " + root.fmtAgo(root.quota.fetched_at) + " · every " + root.refreshMinutes + " min";
                return s;
            }
            showCloseButton: true

            headerActions: Component {
                Rectangle {
                    width: 32
                    height: 32
                    radius: 16
                    color: refreshArea.containsMouse ? Theme.withAlpha(Theme.primary, 0.15) : "transparent"

                    DankIcon {
                        anchors.centerIn: parent
                        name: "refresh"
                        size: Theme.iconSize - 4
                        color: root.loading ? Theme.primary : Theme.surfaceText
                    }

                    MouseArea {
                        id: refreshArea
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: root.refresh()
                    }
                }
            }

            Column {
                width: parent.width
                spacing: Theme.spacingS

                Repeater {
                    model: root.providers
                    delegate: providerCard
                }

                StyledText {
                    visible: root.providers.length === 0
                    width: parent.width
                    text: root.loadError || "Nothing to show. All providers are hidden in the plugin settings, or the first fetch has not finished."
                    font.pixelSize: Theme.fontSizeSmall
                    color: Theme.surfaceVariantText
                    wrapMode: Text.WordWrap
                }
            }
        }
    }

    Component {
        id: providerCard

        StyledRect {
            id: card
            required property var modelData
            readonly property var p: modelData
            readonly property int lvl: root.providerLevel(p)

            width: parent.width
            radius: Theme.cornerRadius
            color: Theme.surfaceContainerHigh
            implicitHeight: body.implicitHeight + Theme.spacingM * 2

            Column {
                id: body
                x: Theme.spacingM
                y: Theme.spacingM
                width: parent.width - Theme.spacingM * 2
                spacing: Theme.spacingS

                Item {
                    width: parent.width
                    height: title.implicitHeight

                    Row {
                        id: title
                        spacing: Theme.spacingS
                        anchors.left: parent.left

                        Image {
                            source: root.logo(card.p)
                            width: 16
                            height: 16
                            sourceSize.width: 32
                            sourceSize.height: 32
                            fillMode: Image.PreserveAspectFit
                            smooth: true
                            anchors.verticalCenter: parent.verticalCenter
                        }

                        StyledText {
                            text: card.p.name
                            font.pixelSize: Theme.fontSizeMedium
                            font.weight: Font.Bold
                            color: Theme.surfaceText
                            anchors.verticalCenter: parent.verticalCenter
                        }

                        StyledText {
                            text: card.p.plan ? String(card.p.plan).toUpperCase() : ""
                            font.pixelSize: Theme.fontSizeSmall
                            color: Theme.surfaceVariantText
                            anchors.verticalCenter: parent.verticalCenter
                        }
                    }

                    StyledText {
                        anchors.right: parent.right
                        anchors.verticalCenter: parent.verticalCenter
                        text: card.p.limit_reached ? "LIMIT REACHED" : ""
                        font.pixelSize: Theme.fontSizeSmall
                        font.weight: Font.Bold
                        color: Theme.error
                        visible: text.length > 0
                    }
                }

                Row {
                    visible: root.visibleWindows(card.p).length > 0
                    anchors.horizontalCenter: parent.horizontalCenter
                    spacing: Theme.spacingM

                    Repeater {
                        model: root.visibleWindows(card.p)
                        delegate: windowDial
                    }
                }

                Repeater {
                    model: card.p.notes || []

                    delegate: StyledText {
                        required property var modelData
                        width: body.width
                        text: modelData
                        font.pixelSize: Theme.fontSizeSmall
                        color: Theme.surfaceVariantText
                        wrapMode: Text.WordWrap
                    }
                }

                StyledText {
                    visible: !!card.p.error && root.visibleWindows(card.p).length === 0
                    width: parent.width
                    text: card.p.error || ""
                    font.pixelSize: Theme.fontSizeSmall
                    color: Theme.surfaceVariantText
                    wrapMode: Text.WordWrap
                }
            }
        }
    }

    Component {
        id: windowDial

        Column {
            id: wdial
            required property var modelData
            readonly property var w: modelData
            readonly property int lvl: root.windowLevel(w)
            readonly property real used: root.usedPct(w)
            readonly property real elapsed: root.elapsedFrac(w)
            readonly property bool hasPace: !!w.window_s && !!w.resets_at
            readonly property color dialColor: root.levelColor(lvl)

            width: 96
            spacing: 2

            Item {
                width: 92
                height: 82
                anchors.horizontalCenter: parent.horizontalCenter

                Canvas {
                    id: qCanvas
                    anchors.fill: parent
                    antialiasing: true

                    property real progress: wdial.used / 100
                    property real pace: wdial.hasPace ? wdial.elapsed : -1
                    property color strokeColor: wdial.dialColor
                    property color trackColor: Theme.withAlpha(Theme.surfaceVariantText, 0.22)
                    property color tickColor: Theme.surfaceText

                    onProgressChanged: requestPaint()
                    onPaceChanged: requestPaint()
                    onStrokeColorChanged: requestPaint()
                    onTrackColorChanged: requestPaint()

                    onPaint: {
                        const ctx = getContext("2d");
                        ctx.reset();
                        const cx = width / 2;
                        const cy = height / 2 + 6;
                        const r = 34;
                        const startAngle = Math.PI * 0.75;   // 135 deg
                        const sweep = Math.PI * 1.5;         // 270 deg

                        ctx.lineWidth = 7;
                        ctx.lineCap = "round";

                        ctx.beginPath();
                        ctx.strokeStyle = trackColor;
                        ctx.arc(cx, cy, r, startAngle, startAngle + sweep, false);
                        ctx.stroke();

                        if (progress > 0.005) {
                            ctx.beginPath();
                            ctx.strokeStyle = strokeColor;
                            ctx.arc(cx, cy, r, startAngle, startAngle + sweep * Math.min(1, progress), false);
                            ctx.stroke();
                        }

                        if (pace >= 0) {
                            const ang = startAngle + sweep * Math.min(1, Math.max(0, pace));
                            ctx.beginPath();
                            ctx.lineWidth = 2;
                            ctx.strokeStyle = tickColor;
                            ctx.moveTo(cx + (r - 5) * Math.cos(ang), cy + (r - 5) * Math.sin(ang));
                            ctx.lineTo(cx + (r + 5) * Math.cos(ang), cy + (r + 5) * Math.sin(ang));
                            ctx.stroke();
                        }
                    }
                }

                Column {
                    anchors.centerIn: parent
                    anchors.verticalCenterOffset: 5
                    spacing: 0

                    StyledText {
                        anchors.horizontalCenter: parent.horizontalCenter
                        text: Math.round(wdial.used) + "%"
                        font.pixelSize: 17
                        font.weight: Font.Bold
                        color: wdial.dialColor
                    }

                    StyledText {
                        anchors.horizontalCenter: parent.horizontalCenter
                        text: wdial.w.label
                        font.pixelSize: Theme.fontSizeSmall - 1
                        color: Theme.surfaceVariantText
                    }
                }
            }

            StyledText {
                anchors.horizontalCenter: parent.horizontalCenter
                visible: !!wdial.w.resets_at
                text: wdial.w.resets_at ? ("in " + root.fmtRemaining(wdial.w.resets_at - root.nowS)) : ""
                font.pixelSize: Theme.fontSizeSmall - 1
                color: Theme.surfaceVariantText
            }
        }
    }
}
