"""Boundary samples for local Asahi experiments. No polling thread."""
import os
from collections import Counter
from pathlib import Path
import time


def counters(path):
    if not path.is_file():
        return {}
    return {key.rstrip(":"): int(value) for key, value, *_ in
            (line.split() for line in path.read_text().splitlines() if len(line.split()) >= 2)
            if value.isdecimal()}


def clients(proc):
    """Read compute timestamps and resident bytes once per DRM client."""
    result = {}
    try:
        entries = list((proc / "fd").iterdir())
    except OSError:
        return {}
    for fd in entries:
        try:
            if not os.readlink(fd).startswith("/dev/dri/renderD"):
                continue
            info = (proc / "fdinfo" / fd.name).read_text()
        except OSError:
            continue
        fields = dict(line.split(":", 1) for line in info.splitlines() if line.startswith("drm-") and ":" in line)
        if fields.get("drm-driver", "").strip() not in ("asahi", "aurora"):
            continue
        key = fields.get("drm-client-id", "").strip()
        engine = fields.get("drm-engine-compute", "").split()
        size = fields.get("drm-resident-system", "").split()
        if not key.isdecimal() or len(engine) != 2 or engine[1] != "ns" or not engine[0].isdecimal():
            continue
        resident = None
        if size and size[0].isdecimal():
            scale = {"B": 1, "bytes": 1, "KiB": 1024, "MiB": 1024 ** 2}.get(size[1] if len(size) > 1 else "B")
            if scale:
                resident = int(size[0]) * scale
        # Multiple descriptors can refer to the same file description.
        result[key] = (int(engine[0]), resident)
    return result


def client_delta(start, end):
    if not start or start.keys() != end.keys() or any(end[k][0] < v[0] for k, v in start.items()):
        return None, None
    ns = sum(end[k][0] - v[0] for k, v in start.items())
    sizes = [v[1] for v in end.values()]
    return ns * 1e-9, sum(sizes) if None not in sizes else None


class Meter:
    def __init__(self, pid):
        self.proc = Path(f"/proc/{pid}")
        self.card = next((p.parent for p in Path("/sys/class/drm").glob("card*/device/agx_stats")), None)
        self.zones = {}
        for p in Path("/sys/class/thermal").glob("thermal_zone*/type"):
            name = p.read_text().strip()
            if name == "cpu-die-thermal" or name.startswith("gpu"):
                self.zones[name] = p.parent / "temp"
        self.hz = os.sysconf("SC_CLK_TCK")

    def read(self):
        proc = self.proc.joinpath("stat").read_text().rsplit(")", 1)[1].split()
        system = list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
        mem = counters(Path("/proc/meminfo"))
        cpu = sum(system[:3]) + sum(system[5:])
        stats = counters(self.card / "agx_stats") if self.card else {}
        bo = counters(self.card / "gpu_memory") if self.card else {}
        temp = {}
        for name, file in self.zones.items():
            try:
                temp[name] = int(file.read_text()) / 1000
            except (OSError, ValueError):
                pass
        drm = clients(self.proc)
        return dict(at=time.monotonic(), system=cpu, ticks=sum(system), drm=drm,
                    process=int(proc[11]) + int(proc[12]), major_faults=int(proc[9]),
                    read_bytes=counters(self.proc / "io")["read_bytes"],
                    available_mib=mem["MemAvailable"] // 1024, resident_bytes=bo.get("user_resident"),
                    busy_ns=stats.get("busy_ns"), gpu_hz=stats.get("achieved_frequency_hz"),
                    gpu_c=max((v for k, v in temp.items() if k.startswith("gpu")), default=None),
                    cpu_c=temp.get("cpu-die-thermal"))

    def finish(self, before):
        after = self.read()
        dt = after["at"] - before["at"]
        process = (after["process"] - before["process"]) / self.hz
        ticks = after["ticks"] - before["ticks"]
        cpu = (after["system"] - before["system"]) / self.hz
        gpu = None
        if after["busy_ns"] is not None and before["busy_ns"] is not None:
            gpu = (after["busy_ns"] - before["busy_ns"]) * 1e-9 / dt
        compute, resident = client_delta(before["drm"], after["drm"])
        edges = ("gpu_hz", "gpu_c", "cpu_c", "available_mib", "resident_bytes")
        masks = Counter()
        for entry in self.proc.joinpath("task").glob("*/status"):
            try:
                mask = next(line.split()[1] for line in entry.read_text().splitlines()
                            if line.startswith("Cpus_allowed_list:"))
                masks[mask] += 1
            except (OSError, StopIteration):
                pass
        return dict(server_cpu_s=process, interval_s=dt, other_cpu_cores=(cpu - process) / dt,
                    client_compute_s=compute, client_resident_bytes=resident,
                    thread_masks=dict(masks),
                    cpu_fraction=cpu * self.hz / max(1, ticks), gpu_busy_fraction=gpu,
                    major_faults=after["major_faults"] - before["major_faults"],
                    read_bytes=after["read_bytes"] - before["read_bytes"],
                    **{key: [before[key], after[key]] for key in edges})
