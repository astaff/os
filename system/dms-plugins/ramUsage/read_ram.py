#!/usr/bin/env python3
"""Read memory usage from /proc/meminfo. Always exits 0 with JSON."""
import json
import time


def read_meminfo():
    values = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if ":" not in line:
                    continue
                key, _, rest = line.partition(":")
                parts = rest.split()
                try:
                    values[key] = int(parts[0]) * 1024  # kB -> bytes
                except (IndexError, ValueError):
                    pass
    except OSError:
        return None
    return values


def main():
    try:
        info = read_meminfo()
        if not info or "MemTotal" not in info:
            print(json.dumps({"ok": False, "ts": int(time.time())}, separators=(",", ":")))
            return
        total = info["MemTotal"]
        available = info.get("MemAvailable", total)
        used = max(0, total - available)
        pct = (used / total * 100.0) if total > 0 else 0.0

        swap_total = info.get("SwapTotal", 0)
        swap_free = info.get("SwapFree", 0)
        swap_used = max(0, swap_total - swap_free)

        out = {
            "ok": True,
            "ts": int(time.time()),
            "total": total,
            "used": used,
            "available": available,
            "pct": round(pct, 1),
            "swap_total": swap_total,
            "swap_used": swap_used,
        }
        print(json.dumps(out, separators=(",", ":")))
    except Exception as e:
        print(json.dumps({"ok": False, "ts": int(time.time()), "error": str(e)}, separators=(",", ":")))


if __name__ == "__main__":
    main()
