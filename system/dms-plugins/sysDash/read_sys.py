#!/usr/bin/env python3
"""Read RAM, CPU/GPU/board temperatures, SMC power, and battery in one fast pass.

Always exits 0 with a single JSON object.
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


def read_int(path):
    raw = read_text(path)
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def read_temp_c(path):
    raw = read_text(path)
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    if abs(val) > 1000:
        val /= 1000.0
    if val <= -50 or val >= 200:
        return None
    return val


def collect_ram():
    values = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if ":" not in line:
                    continue
                key, _, rest = line.partition(":")
                parts = rest.split()
                try:
                    values[key] = int(parts[0]) * 1024
                except (IndexError, ValueError):
                    pass
    except OSError:
        return None

    if "MemTotal" not in values:
        return None
    total = values["MemTotal"]
    available = values.get("MemAvailable", total)
    used = max(0, total - available)
    pct = (used / total * 100.0) if total > 0 else 0.0
    swap_total = values.get("SwapTotal", 0)
    swap_free = values.get("SwapFree", 0)
    swap_used = max(0, swap_total - swap_free)
    return {
        "total": total,
        "used": used,
        "available": available,
        "pct": round(pct, 1),
        "swap_total": swap_total,
        "swap_used": swap_used,
    }


def collect_thermals_and_power():
    cpu_die_max = None
    cpu_temps = []
    gpu_temps = []
    extras = []
    power = {"system_w": None, "heatpipe_w": None, "ac_w": None}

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

        if name == "macsmc_hwmon":
            for pinp in sorted(glob.glob(os.path.join(hdir, "power*_input"))):
                uw = read_int(pinp)
                if uw is None:
                    continue
                plabel = read_text(pinp.replace("_input", "_label")).lower()
                watts = round(uw / 1_000_000.0, 1)
                if "total system" in plabel:
                    power["system_w"] = watts
                elif "heatpipe" in plabel:
                    power["heatpipe_w"] = watts
                elif "ac input" in plabel:
                    power["ac_w"] = watts

    if cpu_die_max is None and not cpu_temps:
        for tpath in sorted(glob.glob("/sys/class/thermal/thermal_zone*/temp")):
            temp = read_temp_c(tpath)
            if temp is not None:
                cpu_temps.append(temp)

    cpu = cpu_die_max if cpu_die_max is not None else (max(cpu_temps) if cpu_temps else None)
    cpu_avg = (sum(cpu_temps) / len(cpu_temps)) if cpu_temps else cpu
    gpu = max(gpu_temps) if gpu_temps else None
    gpu_avg = (sum(gpu_temps) / len(gpu_temps)) if gpu_temps else gpu

    thermals = {
        "cpu": round(cpu, 1) if cpu is not None else None,
        "cpu_avg": round(cpu_avg, 1) if cpu_avg is not None else None,
        "gpu": round(gpu, 1) if gpu is not None else None,
        "gpu_avg": round(gpu_avg, 1) if gpu_avg is not None else None,
        "extras": extras[:6],
    }
    return thermals, power


def collect_battery():
    base = "/sys/class/power_supply"
    bat_dir = None
    ac_online = None

    if os.path.isdir(base):
        entries = sorted(os.listdir(base))
        # Prefer macsmc-battery / macsmc-ac first, then generic Battery / Mains
        for name in entries:
            p = os.path.join(base, name)
            ptype = read_text(os.path.join(p, "type")).lower()
            if ptype == "battery":
                if bat_dir is None or "macsmc" in name.lower():
                    bat_dir = p
            elif ptype == "mains":
                online = read_int(os.path.join(p, "online"))
                if online is not None and (ac_online is None or "macsmc" in name.lower()):
                    ac_online = bool(online)

    if not bat_dir:
        return {"present": False, "ac_online": bool(ac_online) if ac_online is not None else True}

    pct = read_int(os.path.join(bat_dir, "capacity"))
    status = read_text(os.path.join(bat_dir, "status")) or "Unknown"
    power_uw = read_int(os.path.join(bat_dir, "power_now"))
    energy_uwh = read_int(os.path.join(bat_dir, "energy_now"))
    energy_full_uwh = read_int(os.path.join(bat_dir, "energy_full"))
    energy_design_uwh = read_int(os.path.join(bat_dir, "energy_full_design"))
    cycles = read_int(os.path.join(bat_dir, "cycle_count"))
    charge_limit = read_int(os.path.join(bat_dir, "charge_control_end_threshold"))

    low_status = status.lower()
    if ac_online is None:
        ac_online = low_status in ("charging", "full", "not charging")

    time_s = None
    if low_status == "discharging":
        t = read_int(os.path.join(bat_dir, "time_to_empty_now"))
        if t and t > 0:
            time_s = t
        elif energy_uwh and power_uw and abs(power_uw) > 100_000:
            time_s = int(energy_uwh / abs(power_uw) * 3600)
    elif low_status == "charging":
        t = read_int(os.path.join(bat_dir, "time_to_full_now"))
        if t and t > 0:
            time_s = t
        elif energy_uwh is not None and energy_full_uwh and power_uw and abs(power_uw) > 100_000:
            rem = max(0, energy_full_uwh - energy_uwh)
            time_s = int(rem / abs(power_uw) * 3600)

    health_pct = None
    if energy_full_uwh and energy_design_uwh and energy_design_uwh > 0:
        health_pct = round(energy_full_uwh / energy_design_uwh * 100.0, 1)

    return {
        "present": True,
        "pct": pct,
        "status": status,
        "ac_online": bool(ac_online),
        "power_w": round(power_uw / 1_000_000.0, 1) if power_uw is not None else None,
        "energy_wh": round(energy_uwh / 1_000_000.0, 1) if energy_uwh is not None else None,
        "energy_full_wh": round(energy_full_uwh / 1_000_000.0, 1) if energy_full_uwh is not None else None,
        "health_pct": health_pct,
        "time_s": time_s,
        "cycles": cycles,
        "charge_limit": charge_limit,
    }


def main():
    try:
        ram = collect_ram()
        thermals, power = collect_thermals_and_power()
        battery = collect_battery()
        out = {
            "ok": ram is not None or thermals["cpu"] is not None or battery.get("present", False),
            "ts": int(time.time()),
            "ram": ram,
            "thermals": thermals,
            "power": power,
            "battery": battery,
        }
    except Exception as e:
        out = {"ok": False, "ts": int(time.time()), "error": str(e)}
    print(json.dumps(out, separators=(",", ":")))


if __name__ == "__main__":
    main()
