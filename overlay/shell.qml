//@ pragma Env QS_NO_RELOAD_POPUP=1
//@ pragma Env QT_QUICK_CONTROLS_STYLE=Basic
// Dictation overlay: a pill at the bottom centre of the focused monitor, a caption with the live
// transcript above it, and a soft gradient glow in the wallpaper's colours along the bottom edge. Spawned per dictation by dictate.py
// (`qs -p .../shell.qml`), so it is a separate quickshell instance that never touches the main shell.
// Reads JSON lines from $DICTATE_FIFO:
//   {"s":"listening"} {"b":[16 floats],"t":1.2,"v":0|1,"l":0..1} {"g":["#hex",...]}
//   {"s":"transcribing"} {"s":"done"} {"s":"empty"|"error","msg":"..."} {"s":"cancelled"}
//   {"c":"confirmed text","h":"tentative text"}   (live transcript tail)
// b = spectrum bands, v = someone is speaking, l = loudness, g = glow colours from the wallpaper.
// Left click = stop & transcribe, right click = cancel.
import QtQuick
import QtQuick.Shapes
import Quickshell
import Quickshell.Io
import Quickshell.Wayland
import Quickshell.Hyprland

ShellRoot {
    id: root

    readonly property string fifo: Quickshell.env("DICTATE_FIFO") ?? ""
    readonly property string ownerPid: Quickshell.env("DICTATE_PID") ?? ""
    readonly property int bottomMargin: parseInt(Quickshell.env("DICTATE_MARGIN") ?? "56") || 56
    readonly property bool glowOn: (Quickshell.env("DICTATE_GLOW") ?? "1") !== "0"

    property string phase: "starting" // starting|listening|transcribing|done|empty|error|cancelled
    property string message: ""
    property real elapsed: 0
    property var bands: new Array(16).fill(0)
    property bool speaking: false
    property real loudness: 0
    property bool closing: false
    property string liveConfirmed: ""
    property string liveTentative: ""
    readonly property bool recording: phase === "listening" || phase === "starting"

    // ---- theme: matugen-style colors.json ($DICTATE_COLORS) when present, sane dark fallback otherwise
    property var palette: ({})
    readonly property color cBg: palette.surface_container_low ?? palette.surface_container ?? "#1b1b1d"
    readonly property color cFg: palette.on_surface ?? "#e5e1e3"
    readonly property color cMuted: palette.on_surface_variant ?? "#c9c5ca"
    readonly property color cAccent: palette.primary ?? "#c8bfff"
    readonly property color cRec: palette.error ?? "#ffb4ab"

    // ---- glow colours: wallpaper hues from dictate.py; until they arrive, vivid versions of the theme
    function vivid(c) { return Qt.hsla(c.hslHue < 0 ? 0.7 : c.hslHue, Math.max(c.hslSaturation, 0.7), 0.66, 1); }
    property var glowColors: [
        vivid(palette.primary ?? "#8ab4f8"), vivid(palette.tertiary ?? "#d96570"), vivid(palette.secondary ?? "#9b72cb")
    ]
    property color g0: glowColors[0]
    property color g1: glowColors[1 % glowColors.length]
    property color g2: glowColors[2 % glowColors.length]
    Behavior on g0 { ColorAnimation { duration: 400 } }
    Behavior on g1 { ColorAnimation { duration: 400 } }
    Behavior on g2 { ColorAnimation { duration: 400 } }

    FileView {
        path: Quickshell.env("DICTATE_COLORS") ?? ""
        blockLoading: true
        onLoaded: {
            try { root.palette = JSON.parse(text()); } catch (e) {}
        }
    }

    // ---- message stream from dictate.py
    Process {
        running: root.fifo !== ""
        command: ["cat", root.fifo]
        stdout: SplitParser {
            onRead: line => root.handle(line)
        }
        onExited: root.close()
    }

    function handle(line) {
        let m;
        try { m = JSON.parse(line); } catch (e) { return; }
        if (m.g && m.g.length) root.glowColors = m.g.map(c => Qt.color(c));
        if (m.c !== undefined || m.h !== undefined) {
            root.liveConfirmed = m.c ?? "";
            root.liveTentative = m.h ?? "";
        }
        if (m.b) {
            root.bands = m.b;
            root.elapsed = m.t ?? root.elapsed;
            root.speaking = !!m.v;
            root.loudness = m.l ?? 0;
            if (root.phase === "starting") root.phase = "listening";
        }
        if (m.s) {
            root.phase = m.s;
            root.message = m.msg ?? "";
            if (!root.recording) { root.speaking = false; root.loudness = 0; }
            if (m.s === "cancelled") root.close();
        }
    }

    function esc(t) { return t.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"); }

    function close() {
        if (root.closing) return;
        root.closing = true;
        quitTimer.start();
    }

    function signalOwner(sig) {
        if (root.ownerPid !== "") Quickshell.execDetached(["kill", sig, root.ownerPid]);
    }

    Timer {
        id: quitTimer
        interval: 240
        onTriggered: Qt.quit()
    }
    Timer { // safety net: never outlive the dictation process
        interval: 180000
        running: true
        onTriggered: Qt.quit()
    }

    PanelWindow {
        id: win
        screen: Quickshell.screens.find(s => s.name === Hyprland.focusedMonitor?.name) ?? Quickshell.screens[0]
        // full-width strip along the bottom edge: the glow fades out well inside it, so it has no edges
        anchors.bottom: true
        anchors.left: true
        anchors.right: true
        exclusiveZone: 0
        implicitHeight: 320
        color: "transparent"
        WlrLayershell.namespace: "dictate"
        WlrLayershell.layer: WlrLayer.Overlay
        WlrLayershell.keyboardFocus: WlrKeyboardFocus.None // never steal focus from the text box
        mask: Region { item: pill } // clicks anywhere else go to the windows underneath

        Item {
            id: stage
            anchors.fill: parent
            opacity: root.closing ? 0 : 1
            Behavior on opacity { NumberAnimation { duration: 220; easing.type: Easing.OutCubic } }

            Component.onCompleted: enter.start()
            ParallelAnimation {
                id: enter
                NumberAnimation { target: lift; property: "y"; from: 18; to: 0; duration: 360; easing.type: Easing.OutBack; easing.overshoot: 1.4 }
                NumberAnimation { target: stage; property: "opacity"; from: 0; to: 1; duration: 260 }
            }

            // ---------------------------------------------------------------- glow
            // three wide radial washes rising from the bottom edge of the screen, drifting slowly.
            // Taller and brighter while you speak, breathing while transcribing. Radial gradients
            // fade to nothing on their own, so there is no blur and no box around them.
            Item {
                id: glow
                anchors.fill: parent
                visible: root.glowOn
                property real drift: 0
                NumberAnimation on drift { from: 0; to: Math.PI * 2; duration: 9000; loops: Animation.Infinite }
                property real breath: 0
                SequentialAnimation on breath {
                    running: root.phase === "transcribing"
                    loops: Animation.Infinite
                    NumberAnimation { from: 0; to: 1; duration: 700; easing.type: Easing.InOutSine }
                    NumberAnimation { from: 1; to: 0; duration: 700; easing.type: Easing.InOutSine }
                }
                property real energy: {
                    switch (root.phase) {
                    case "starting":
                    case "listening": return 0.3 + 0.7 * root.loudness;
                    case "transcribing": return 0.45 + 0.3 * breath;
                    case "done": return 0.75;
                    case "error": return 0.2;
                    default: return 0.3;
                    }
                }
                Behavior on energy { NumberAnimation { duration: 140; easing.type: Easing.OutQuad } }
                opacity: 0.5 + 0.5 * energy

                Repeater {
                    model: 3
                    Shape {
                        id: blob
                        required property int index
                        readonly property real r: 240
                        readonly property color c: index === 0 ? root.g0 : index === 1 ? root.g1 : root.g2
                        readonly property real wobble: Math.sin(glow.drift + index * 2.1)
                        width: 2 * r
                        height: 2 * r
                        x: glow.width * (0.16 + 0.34 * index) - r + wobble * glow.width * 0.06
                        y: glow.height - r // centred on the screen's bottom edge
                        transform: Scale {
                            origin.x: blob.r
                            origin.y: blob.r
                            xScale: glow.width * 0.32 / blob.r
                            yScale: 0.5 + 0.5 * glow.energy + 0.06 * Math.cos(glow.drift * 2 + blob.index * 1.7)
                        }
                        ShapePath {
                            strokeWidth: -1
                            strokeColor: "transparent"
                            fillGradient: RadialGradient {
                                centerX: blob.r; centerY: blob.r; centerRadius: blob.r
                                focalX: blob.r; focalY: blob.r
                                GradientStop { position: 0.0; color: Qt.rgba(blob.c.r, blob.c.g, blob.c.b, 0.7) }
                                GradientStop { position: 0.3; color: Qt.rgba(blob.c.r, blob.c.g, blob.c.b, 0.4) }
                                GradientStop { position: 0.6; color: Qt.rgba(blob.c.r, blob.c.g, blob.c.b, 0.12) }
                                GradientStop { position: 1.0; color: Qt.rgba(blob.c.r, blob.c.g, blob.c.b, 0.0) }
                            }
                            startX: 0; startY: 0
                            PathLine { x: 2 * blob.r; y: 0 }
                            PathLine { x: 2 * blob.r; y: 2 * blob.r }
                            PathLine { x: 0; y: 2 * blob.r }
                            PathLine { x: 0; y: 0 }
                        }
                    }
                }
            }

            Item {
                id: cluster // pill, ring and caption rise together on entrance
                anchors.fill: parent
                transform: Translate { id: lift; y: 18 }

                // live transcript: the last few words, settled ones bright, still-changing ones dim
                Rectangle {
                    id: caption
                    readonly property bool has: root.liveConfirmed !== "" || root.liveTentative !== ""
                    anchors.horizontalCenter: pill.horizontalCenter
                    anchors.bottom: pill.top
                    anchors.bottomMargin: 12
                    width: Math.min(captionText.implicitWidth, 640) + 32
                    height: captionText.implicitHeight + 18
                    radius: 18
                    color: Qt.rgba(root.cBg.r, root.cBg.g, root.cBg.b, 0.9)
                    opacity: has && (root.recording || root.phase === "transcribing") ? 1 : 0
                    visible: opacity > 0
                    Behavior on opacity { NumberAnimation { duration: 200 } }
                    Behavior on width { NumberAnimation { duration: 160; easing.type: Easing.OutCubic } }
                    Text {
                        id: captionText
                        anchors.centerIn: parent
                        width: Math.min(implicitWidth, 640)
                        textFormat: Text.StyledText
                        wrapMode: Text.WordWrap
                        maximumLineCount: 2
                        horizontalAlignment: Text.AlignHCenter
                        color: root.cFg
                        font.pixelSize: 15
                        text: root.esc(root.liveConfirmed)
                            + (root.liveTentative ? (root.liveConfirmed ? " " : "") + "<font color=\"" + root.cMuted + "\">" + root.esc(root.liveTentative) + "</font>" : "")
                    }
                }

                // gradient hairline ring, peeking 1.5 px around the pill
                Rectangle {
                    id: ring
                    anchors.centerIn: pill
                    width: pill.width + 3
                    height: pill.height + 3
                    radius: height / 2
                    opacity: root.glowOn ? 0.55 + 0.45 * glow.energy : 0
                    gradient: Gradient {
                        orientation: Gradient.Horizontal
                        GradientStop { position: 0.0; color: root.g0 }
                        GradientStop { position: 0.5; color: root.g1 }
                        GradientStop { position: 1.0; color: root.g2 }
                    }
                }

                // ---------------------------------------------------------------- pill
                Rectangle {
                    id: pill
                    anchors.horizontalCenter: parent.horizontalCenter
                    anchors.bottom: parent.bottom
                    anchors.bottomMargin: root.bottomMargin
                    height: 52
                    radius: height / 2
                    width: {
                        switch (root.phase) {
                        case "transcribing": return 196;
                        case "done": return 104;
                        case "empty":
                        case "error": return Math.min(380, msg.implicitWidth + 72);
                        default: return 300;
                        }
                    }
                    Behavior on width { NumberAnimation { duration: 260; easing.type: Easing.OutCubic } }
                    color: Qt.rgba(root.cBg.r, root.cBg.g, root.cBg.b, 0.97)
                    clip: true

                    // faint top sheen so the pill reads as a rounded surface, not a flat slab
                    Rectangle {
                        anchors.fill: parent
                        radius: parent.radius
                        gradient: Gradient {
                            GradientStop { position: 0.0; color: Qt.rgba(1, 1, 1, 0.07) }
                            GradientStop { position: 0.5; color: Qt.rgba(1, 1, 1, 0.0) }
                        }
                    }

                    // status dot: breathing red while recording, accent while working
                    Rectangle {
                        id: dot
                        visible: root.phase !== "empty" && root.phase !== "error" && root.phase !== "done"
                        width: 10; height: 10; radius: 5
                        anchors.left: parent.left
                        anchors.leftMargin: 22
                        anchors.verticalCenter: parent.verticalCenter
                        color: root.recording ? root.cRec : Qt.lighter(root.g0, 1.3)
                        Behavior on color { ColorAnimation { duration: 200 } }
                        scale: root.speaking ? 1.15 : 1
                        Behavior on scale { NumberAnimation { duration: 160 } }
                        SequentialAnimation on opacity {
                            running: !root.speaking
                            loops: Animation.Infinite
                            NumberAnimation { to: 0.35; duration: 700; easing.type: Easing.InOutSine }
                            NumberAnimation { to: 1; duration: 700; easing.type: Easing.InOutSine }
                            onStopped: dot.opacity = 1
                        }
                    }

                    // idle hint while recording but nobody is speaking
                    Text {
                        anchors.centerIn: parent
                        anchors.horizontalCenterOffset: -6
                        text: "Listening"
                        color: root.cMuted
                        font.pixelSize: 13
                        font.letterSpacing: 0.4
                        opacity: root.recording && !root.speaking ? 0.85 : 0
                        Behavior on opacity { NumberAnimation { duration: 220; easing.type: Easing.OutCubic } }
                    }

                    // waveform: only while someone is speaking. 12 bands mirrored around the centre
                    // (low freqs in the middle) as rounded capsules tinted across the glow gradient.
                    Row {
                        id: wave
                        anchors.centerIn: parent
                        anchors.horizontalCenterOffset: -6
                        spacing: 3
                        readonly property int n: 24
                        opacity: root.recording && root.speaking ? 1 : 0
                        scale: root.recording && root.speaking ? 1 : 0.6
                        visible: opacity > 0
                        Behavior on opacity { NumberAnimation { duration: 180; easing.type: Easing.OutCubic } }
                        Behavior on scale { NumberAnimation { duration: 220; easing.type: Easing.OutBack } }
                        Repeater {
                            model: wave.n
                            Rectangle {
                                required property int index
                                readonly property real t: index / (wave.n - 1)
                                readonly property int band: Math.round(Math.floor(Math.abs(index - (wave.n - 1) / 2)) * 15 / (wave.n / 2 - 1))
                                readonly property real level: Math.min(1, (root.bands[band] ?? 0) * (0.7 + 0.4 * root.loudness))
                                width: 4
                                radius: 2
                                height: 4 + level * 30
                                anchors.verticalCenter: parent.verticalCenter
                                color: Qt.tint(root.cFg, t < 0.5
                                    ? Qt.rgba(root.g0.r * (1 - 2 * t) + root.g1.r * 2 * t, root.g0.g * (1 - 2 * t) + root.g1.g * 2 * t, root.g0.b * (1 - 2 * t) + root.g1.b * 2 * t, 0.55)
                                    : Qt.rgba(root.g1.r * (2 - 2 * t) + root.g2.r * (2 * t - 1), root.g1.g * (2 - 2 * t) + root.g2.g * (2 * t - 1), root.g1.b * (2 - 2 * t) + root.g2.b * (2 * t - 1), 0.55))
                                opacity: 0.55 + 0.45 * level
                                Behavior on height { NumberAnimation { duration: 90; easing.type: Easing.OutQuad } }
                            }
                        }
                    }

                    // transcribing: a soft travelling wave of dots
                    Row {
                        id: dots
                        anchors.centerIn: parent
                        anchors.horizontalCenterOffset: 8
                        spacing: 5
                        opacity: root.phase === "transcribing" ? 1 : 0
                        visible: opacity > 0
                        Behavior on opacity { NumberAnimation { duration: 200 } }
                        property real wave: 0
                        NumberAnimation on wave {
                            running: root.phase === "transcribing"
                            from: 0; to: Math.PI * 2; duration: 1000; loops: Animation.Infinite
                        }
                        Repeater {
                            model: 7
                            Rectangle {
                                required property int index
                                readonly property real k: 0.5 + 0.5 * Math.sin(dots.wave - index * 0.8)
                                width: 6
                                height: 6 + k * 10
                                radius: 3
                                anchors.verticalCenter: parent.verticalCenter
                                color: Qt.lighter(index < 3 ? root.g0 : index < 5 ? root.g1 : root.g2, 1.25)
                                opacity: 0.5 + 0.5 * k
                            }
                        }
                    }

                    Text {
                        id: clock
                        visible: root.recording
                        anchors.right: parent.right
                        anchors.rightMargin: 22
                        anchors.verticalCenter: parent.verticalCenter
                        text: Math.floor(root.elapsed / 60) + ":" + String(Math.floor(root.elapsed % 60)).padStart(2, "0")
                        color: root.cMuted
                        font.pixelSize: 12
                        font.family: "monospace"
                    }

                    Text {
                        visible: root.phase === "done"
                        anchors.centerIn: parent
                        text: "✓"
                        color: Qt.lighter(root.g0, 1.4)
                        font.pixelSize: 20
                        font.bold: true
                    }

                    Text {
                        id: msg
                        visible: root.phase === "empty" || root.phase === "error"
                        anchors.centerIn: parent
                        width: Math.min(implicitWidth, 320)
                        elide: Text.ElideRight
                        text: root.message || (root.phase === "error" ? "Something went wrong" : "No speech heard")
                        color: root.phase === "error" ? root.cRec : root.cMuted
                        font.pixelSize: 13
                    }

                    MouseArea {
                        anchors.fill: parent
                        acceptedButtons: Qt.LeftButton | Qt.RightButton
                        cursorShape: Qt.PointingHandCursor
                        onClicked: mouse => root.signalOwner(mouse.button === Qt.RightButton ? "-USR2" : "-USR1")
                    }
                }
            }
        }
    }
}
