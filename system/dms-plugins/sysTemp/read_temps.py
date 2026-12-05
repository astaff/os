#!/usr/bin/env python3
"""Read CPU, GPU, and board temperatures from Linux hwmon/thermal sysfs.

Dynamically discovers hwmon devices by name and sensor label so hwmon index
changes across reboots never break it. Always exits 0 with JSON.
"""
import glob
import json
import os
import time


def read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def read_temp_c(path):
    raw = read_text(path)
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    # sysfs hwmon/thermal reports millidegrees C
    if abs(val) > 1000:
        val /= 1000.0
    if val <= -50 or val >= 200:
        return None
    return val


def collect():
    cpu_die_max = None
    cpu_temps = []
    gpu_temps = []
    extras = []

    for hdir in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        name = read_text(os.path.join(hdir, "name")).lower()
        for inp in sorted(glob.glob(os.path.join(hdir, "temp*_input"))):
            temp = read_temp_c(inp)
            if temp is None:
                continue
            label = read_text(inp.replace("_input", "_label"))
            low_label = label.lower()

            if name == "macsmc_hwmon":
                if low_label == "cpu die max":
                    cpu_die_max = temp
                elif low_label.startswith("cpu"):
                    cpu_temps.append(temp)
                elif low_label.startswith("gpu"):
                    gpu_temps.append(temp)
                elif label:
                    extras.append({"label": label, "temp": round(temp, 1)})
            elif name in ("coretemp", "k10temp", "zenpower", "cpu_thermal"):
                cpu_temps.append(temp)
            elif name in ("amdgpu", "nouveau", "radeon", "xe", "i915"):
                gpu_temps.append(temp)
            elif name == "nvme" and (low_label == "composite" or not label):
                extras.append({"label": "NVMe", "temp": round(temp, 1)})

    if cpu_die_max is None and not cpu_temps:
        for tpath in sorted(glob.glob("/sys/class/thermal/thermal_zone*/temp")):
            temp = read_temp_c(tpath)
            if temp is not None:
                cpu_temps.append(temp)

    cpu = cpu_die_max if cpu_die_max is not None else (max(cpu_temps) if cpu_temps else None)
    cpu_avg = (sum(cpu_temps) / len(cpu_temps)) if cpu_temps else cpu
    gpu = max(gpu_temps) if gpu_temps else None
    gpu_avg = (sum(gpu_temps) / len(gpu_temps)) if gpu_temps else gpu

    return {
        "ok": cpu is not None or gpu is not None,
        "ts": int(time.time()),
        "cpu": round(cpu, 1) if cpu is not None else None,
        "cpu_avg": round(cpu_avg, 1) if cpu_avg is not None else None,
        "gpu": round(gpu, 1) if gpu is not None else None,
        "gpu_avg": round(gpu_avg, 1) if gpu_avg is not None else None,
        "extras": extras[:6],
    }


def main():
    try:
        out = collect()
    except Exception as e:
        out = {"ok": False, "ts": int(time.time()), "error": str(e), "cpu": None, "gpu": None, "extras": []}
    print(json.dumps(out, separators=(",", ":")))


if __name__ == "__main__":
    main()
