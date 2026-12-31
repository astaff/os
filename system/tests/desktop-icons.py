"""Run with python3 against a built system's sw/share or the current profile."""
import configparser
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

share = Path(sys.argv[1] if len(sys.argv) > 1 else "/run/current-system/sw/share").resolve()
entries = {}
for path in sorted((share / "applications").rglob("*.desktop")):
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.read(path)
    entry = parser["Desktop Entry"]
    if entry.get("Type") == "Application":
        entries[path.name] = entry.get("Icon", "")

if not entries:
    sys.exit(f"No applications under {share}")
# Also check the identifiers requested outside the launcher.
entries["Orca window class"] = "orca-slicer"
entries["Orca desktop ID"] = "com.orcaslicer.OrcaSlicer"
if "anomaly.hex.desktop" in entries:
    entries["Hex tray"] = "anomaly.hex-symbolic"

# A fresh user must be able to load icons without a populated theme cache.
qml = """
import QtQuick
import Quickshell
ShellRoot {
    Instantiator {
        model: ICONS
        delegate: Image {
            required property string modelData
            source: Quickshell.iconPath(modelData, true)
            sourceSize: Qt.size(48, 48)
            onStatusChanged: if (status === Image.Ready) console.warn("ICON_OK", modelData)
        }
    }
    Timer { running: true; interval: 1000; onTriggered: Qt.quit() }
}
"""
with tempfile.TemporaryDirectory() as tmp:
    shell = Path(tmp) / "shell.qml"
    shell.write_text(qml.replace("ICONS", json.dumps(sorted(set(entries.values()) - {""}))))
    result = subprocess.run(
        ["qs", "-p", str(shell)], text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, timeout=15,
        env=dict(os.environ, XDG_DATA_DIRS=str(share), XDG_DATA_HOME=tmp,
                 XDG_CACHE_HOME=tmp, XDG_CONFIG_HOME=tmp, XDG_RUNTIME_DIR=tmp,
                 QT_QPA_PLATFORM="offscreen", QT_QPA_PLATFORMTHEME="generic",
                 QT_QPA_PLATFORMTHEME_QT6="generic", NO_COLOR="1"),
    )
    if result.returncode or "ICON_OK " not in result.stdout:
        sys.exit(result.stdout or "No Quickshell test output")
    loaded = {line.split("ICON_OK ", 1)[1].strip() for line in result.stdout.splitlines()
              if "ICON_OK " in line}
for name, icon in entries.items():
    print("OK  " if icon in loaded else "FAIL", name, icon or "(missing Icon key)")
sys.exit(int(not loaded.issuperset(entries.values())))
