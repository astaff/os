#!/usr/bin/env python3
"""Apple Silicon MacBook SMC thermal fan-curve daemon.

Silent (0 rpm, SMC automatic mode FxMd=3 / Ftst=0) below 55 C; enters manual
mode after >= 3 consecutive samples >= 60 C (or immediately >= 78 C), ramps
linearly from FxMn at 60 C to FxMx at 95 C in >= 200 rpm steps, holds quiet
FxMn during brief dips, and hands control back to SMC after 90 s continuously
below 55 C or immediately on SIGTERM/SIGINT/exit. Exits 0 cleanly on fanless
MacBook Airs where macsmc-hwmon exposes no fan*_target sysfs nodes.
Standard library only; state written to tmpfs (/run/os-fancurve/state.json).
"""
import json
import math
import os
from pathlib import Path
import signal
import sys
import time

CURVE_ON_C = 60.0
CURVE_URGENT_C = 78.0
EMERGENCY_C = 92.0
CURVE_OFF_C = 55.0
CURVE_MAX_C = 95.0
CURVE_STEP = 200
CURVE_ENTER_SAMPLES = 3
CURVE_COOLDOWN_S = 90.0
ATTR_WAIT = 90.0
LEASE_REFRESH_MAX_S = 45.0
LEASE_PARAM_PATH = '/sys/module/macsmc_hwmon/parameters/fan_lease_s'
EMA_TAU_UP_S = 6.0
EMA_TAU_DOWN_S = 10.0
RAMP_UP_RPM_PER_S = 350.0
RAMP_DOWN_RPM_PER_S = 150.0
READBACK_SETTLE_S = 3.0
AUTO_SETTLE_S = 6.0
SUSPEND_GAP_S = 8.0
ERROR_BACKOFF_BASE_S = 15.0
ERROR_BACKOFF_MAX_S = 60.0
MAX_SENSOR_MISSES = 2
TARGET_DRIFT_RPM = 150
DESYNC_SAMPLES = 3
RESYNC_COOLDOWN_S = 30.0


def lease_refresh_interval(param_path=LEASE_PARAM_PATH):
    try:
        lease_s = float(Path(param_path).read_text().strip())
        if lease_s > 0:
            return min(LEASE_REFRESH_MAX_S, max(5.0, lease_s / 3.0))
    except (OSError, ValueError):
        pass
    return LEASE_REFRESH_MAX_S


def boottime():
    """Monotonic clock including time spent in S2R deep sleep."""
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return time.monotonic()


def uptime(path='/proc/uptime'):
    try:
        return float(Path(path).read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name('.' + path.name + '.tmp')
    tmp.write_text(json.dumps(value, indent=1, sort_keys=True) + '\n')
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def _macsmc_hwmon_dirs(hwmon_root='/sys/class/hwmon'):
    dirs = []
    for name in sorted(Path(hwmon_root).glob('hwmon*/name')):
        try:
            if name.read_text().strip() == 'macsmc_hwmon':
                dirs.append(name.parent)
        except OSError:
            continue
    return dirs


def hottest_sensor(hwmon_root='/sys/class/hwmon'):
    best = None
    for d in _macsmc_hwmon_dirs(hwmon_root):
        for label in d.glob('temp*_label'):
            try:
                text = label.read_text().strip()
                if not text.startswith(('CPU ', 'GPU ')):
                    continue
                val = int(label.with_name(label.name.replace('_label', '_input')).read_text()) / 1000.0
            except (OSError, ValueError):
                continue
            best = val if best is None else max(best, val)
    return best


def curve_target(temp, fan_min, fan_max, manual):
    if temp is None:
        return fan_max
    if temp < (CURVE_OFF_C if manual else CURVE_ON_C):
        return 0
    frac = min(1.0, max(0.0, (temp - CURVE_ON_C) / (CURVE_MAX_C - CURVE_ON_C)))
    return max(fan_min, min(fan_max, int(round((fan_min + (fan_max - fan_min) * frac) / 50.0) * 50)))


def smooth_temp(raw_temp, prev_ema, dt_s):
    """Filter brief single-core micro-boost spikes with asymmetric heatpipe EMA,
    bypassing immediately on sensor loss or EMERGENCY_C."""
    if raw_temp is None:
        return None
    if raw_temp >= EMERGENCY_C or prev_ema is None or dt_s <= 0.0:
        return raw_temp
    tau = EMA_TAU_UP_S if raw_temp >= prev_ema else EMA_TAU_DOWN_S
    alpha = 1.0 - math.exp(-min(dt_s, 30.0) / tau)
    return prev_ema + alpha * (raw_temp - prev_ema)


def smooth_target(raw_want, cur_target, elapsed_s, fan_min, fan_max, urgent=False):
    """Rate-limit upward and downward fan RPM transitions for smooth acoustics,
    bypassing upward rate limits under urgent/sensor-loss conditions."""
    if raw_want <= 0:
        return 0
    if urgent and raw_want >= cur_target:
        return raw_want
    if cur_target <= 0:
        init_cap = min(fan_max, int(round((fan_min + RAMP_UP_RPM_PER_S) / 50.0) * 50))
        return min(raw_want, max(fan_min, init_cap))
    if raw_want > cur_target:
        up_dt = min(max(0.0, elapsed_s), 1.2)
        allowed_rise = RAMP_UP_RPM_PER_S * max(1.0, up_dt)
        ceil_val = min(fan_max, int(round((cur_target + allowed_rise) / 50.0) * 50))
        return min(raw_want, max(cur_target, ceil_val))
    if raw_want < cur_target:
        down_dt = min(max(0.0, elapsed_s), 2.2)
        allowed_drop = RAMP_DOWN_RPM_PER_S * down_dt
        floor_val = max(fan_min, int(round((cur_target - allowed_drop) / 50.0) * 50))
        return max(raw_want, floor_val)
    return raw_want


def desired_targets(temp, mono_now, minima, maxima, current, ctx):
    any_manual = any(v > 0 for v in current.values())
    if not any_manual:
        ctx['cool_since'] = None
        if temp is None or temp >= CURVE_URGENT_C:
            ctx['hot_streak'] = CURVE_ENTER_SAMPLES
        elif temp >= CURVE_ON_C:
            ctx['hot_streak'] = ctx.get('hot_streak', 0) + 1
        else:
            ctx['hot_streak'] = 0
        if ctx['hot_streak'] < CURVE_ENTER_SAMPLES:
            return {label: 0 for label in minima}
        return {label: curve_target(temp, minima[label], maxima[label], False) for label in minima}

    ctx['hot_streak'] = CURVE_ENTER_SAMPLES
    if temp is not None and temp < CURVE_OFF_C:
        if ctx.get('cool_since') is None:
            ctx['cool_since'] = mono_now
        if mono_now - ctx['cool_since'] >= CURVE_COOLDOWN_S:
            ctx['cool_since'] = None
            ctx['hot_streak'] = 0
            return {label: 0 for label in minima}
        return {label: minima[label] for label in minima}

    ctx['cool_since'] = None
    return {label: curve_target(temp, minima[label], maxima[label], True) for label in minima}


def find_fans(hwmon_root='/sys/class/hwmon'):
    fans = {}
    search_dirs = _macsmc_hwmon_dirs(hwmon_root)
    plat_glob = sorted(Path('/sys/bus/platform/devices/macsmc-hwmon/hwmon').glob('hwmon*'))
    if not search_dirs and hwmon_root == '/sys/class/hwmon':
        search_dirs = plat_glob
    for d in search_dirs:
        for target in sorted(d.glob('fan*_target')):
            n = target.name[3:-len('_target')]
            label = d / ('fan%s_label' % n)
            try:
                text = label.read_text().strip() if label.exists() else 'fan' + n
                if target.stat().st_mode & 0o200:
                    fans[text] = {'dir': str(d), 'n': n}
            except OSError:
                continue
    return fans


def _any_fan_target_nodes(hwmon_root='/sys/class/hwmon'):
    for d in _macsmc_hwmon_dirs(hwmon_root):
        if any(d.glob('fan*_target')):
            return True
    if hwmon_root == '/sys/class/hwmon':
        if any(Path('/sys/bus/platform/devices/macsmc-hwmon/hwmon').glob('hwmon*/fan*_target')):
            return True
    return False


def read_attr(fan, attr):
    try:
        return int((Path(fan['dir']) / ('fan%s_%s' % (fan['n'], attr))).read_text())
    except (OSError, ValueError):
        return None


def write_target(fan, value):
    try:
        (Path(fan['dir']) / ('fan%s_target' % fan['n'])).write_text('%d\n' % value)
        return 'ok'
    except OSError as error:
        return 'error %s' % error.errno


def handback_all(hwmon_root='/sys/class/hwmon'):
    fans = find_fans(hwmon_root)
    results = {}
    for label, fan in fans.items():
        cur = read_attr(fan, 'target')
        if cur is None or cur > 0:
            results[label] = write_target(fan, 0)
        else:
            results[label] = 'already_auto'
    return results


def serve(state_path, hwmon_root='/sys/class/hwmon', uptime_file='/proc/uptime'):
    stop = False

    def handle_stop(*_):
        nonlocal stop
        stop = True

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, handle_stop)

    state = {'mode': 'curve', 'phase': 'starting', 'ok': None, 'curve_writes': []}
    fans = {}
    deadline = boottime() + ATTR_WAIT
    fanless_seen_at = None
    while not fans and boottime() < deadline and not stop:
        fans = find_fans(hwmon_root)
        if fans:
            break
        if _macsmc_hwmon_dirs(hwmon_root) and not _any_fan_target_nodes(hwmon_root):
            if fanless_seen_at is None:
                fanless_seen_at = boottime()
            elif boottime() - fanless_seen_at >= 2.0:
                state.update(ok=True, phase='fanless', fans={}, uptime=round(uptime(uptime_file), 1))
                atomic_json(state_path, state)
                return 0
        time.sleep(1.0)
    if not fans:
        if not _any_fan_target_nodes(hwmon_root):
            state.update(ok=True, phase='fanless', fans={}, uptime=round(uptime(uptime_file), 1))
            atomic_json(state_path, state)
            return 0
        state.update(ok=False, phase='no_writable_fans', uptime=round(uptime(uptime_file), 1))
        atomic_json(state_path, state)
        return 1

    minima = {label: read_attr(f, 'min') for label, f in fans.items()}
    maxima = {label: read_attr(f, 'max') for label, f in fans.items()}
    if any(not minima[k] or not maxima[k] or minima[k] <= 0 or maxima[k] < minima[k] for k in fans):
        state.update(ok=False, phase='invalid_fan_range', minima=minima, maxima=maxima,
                     uptime=round(uptime(uptime_file), 1))
        atomic_json(state_path, state)
        return 1

    current = {label: 0 for label in fans}
    last_write = {label: 0.0 for label in fans}
    last_change = {label: 0.0 for label in fans}
    # Start with a full post-AUTO settle window so a daemon restart right after
    # SIGTERM handback (Ftst=0) lets the Apple SMC finish re-entering SYSTEM (3)
    # before any manual Ftst=1 takeover is attempted.
    last_auto = boottime()
    backoff_until = 0.0
    error_streak = 0
    sensor_misses = 0
    last_valid_raw = None
    desync_streak = 0
    last_resync = None
    resync_count = 0
    refresh_s = lease_refresh_interval()

    state.update(
        ok=True,
        phase='active',
        lease_refresh_s=round(refresh_s, 1),
        resyncs=0,
        fans={label: {'min': minima[label], 'max': maxima[label]} for label in fans},
    )

    ctx = {'hot_streak': 0, 'cool_since': None}
    ema_temp = None
    prev_mono = None
    sleep_start_mono = None
    try:
        while not stop:
            mono_now = boottime()
            resumed = sleep_start_mono is not None and (mono_now - sleep_start_mono) >= SUSPEND_GAP_S

            raw_sample = hottest_sensor(hwmon_root)
            if raw_sample is None:
                sensor_misses = 1 if resumed else (sensor_misses + 1)
                raw_temp = None if resumed else (
                    last_valid_raw if (last_valid_raw is not None and sensor_misses <= MAX_SENSOR_MISSES) else None
                )
            else:
                sensor_misses = 0
                last_valid_raw = raw_sample
                raw_temp = raw_sample

            # macsmc_hwmon_suspend() releases all manual fan targets to SMC (Ftst=0)
            # on S2R deep sleep. Reset stale pre-sleep thermal EMA and manual ownership
            # so waking a cold MacBook stays silent with zero bogus spin-up or resync.
            if resumed:
                for label in fans:
                    current[label] = 0
                    last_write[label] = 0.0
                    last_change[label] = mono_now
                ctx = {'hot_streak': 0, 'cool_since': None}
                ema_temp = raw_temp
                prev_mono = mono_now
                last_auto = mono_now
                backoff_until = 0.0
                error_streak = 0
                desync_streak = 0

            dt_s = 0.0 if prev_mono is None else (mono_now - prev_mono)
            prev_mono = mono_now
            ema_temp = smooth_temp(raw_temp, ema_temp, dt_s)
            temp = ema_temp
            urgent = raw_temp is None or raw_temp >= EMERGENCY_C

            any_manual = any(v > 0 for v in current.values())
            if not any_manual and raw_temp is not None and raw_temp < CURVE_OFF_C:
                error_streak = 0
                backoff_until = 0.0

            pre_targets = {label: read_attr(f, 'target') for label, f in fans.items()}
            wants = desired_targets(temp, mono_now, minima, maxima, current, ctx)

            in_backoff = (not any_manual) and (mono_now < backoff_until)
            smc_already_higher = (
                not any_manual
                and any(wants[l] > 0 for l in fans)
                and all(pre_targets[l] is not None and pre_targets[l] >= wants[l] for l in fans)
            )

            if not in_backoff and not smc_already_higher:
                for label, fan in fans.items():
                    manual = current[label] > 0
                    call_mono = boottime()
                    want = smooth_target(
                        wants[label],
                        current[label],
                        call_mono - last_change[label],
                        minima[label],
                        maxima[label],
                        urgent=urgent,
                    )
                    if want == 0 and manual:
                        res = write_target(fan, 0)
                        post_mono = boottime()
                        current[label] = 0
                        last_write[label] = 0.0
                        last_change[label] = post_mono
                        last_auto = post_mono
                        state['curve_writes'].append([round(uptime(uptime_file), 1), label, 0, res])
                    elif want > 0:
                        if not manual and last_auto > 0.0 and (call_mono - last_auto) < AUTO_SETTLE_S:
                            continue
                        change_due = (
                            not manual
                            or abs(want - current[label]) >= CURVE_STEP
                            or (want == minima[label] and current[label] != minima[label])
                            or (want == maxima[label] and current[label] != maxima[label])
                        )
                        refresh_due = manual and (call_mono - last_write[label]) >= refresh_s
                        if change_due or refresh_due:
                            target_val = want if change_due else current[label]
                            res = write_target(fan, target_val)
                            post_mono = boottime()
                            if res == 'ok':
                                error_streak = 0
                                backoff_until = 0.0
                                if target_val != current[label]:
                                    last_change[label] = post_mono
                                current[label] = target_val
                                last_write[label] = post_mono
                                if change_due:
                                    state['curve_writes'].append([round(uptime(uptime_file), 1), label, target_val, res])
                            else:
                                state['curve_writes'].append([round(uptime(uptime_file), 1), label, target_val, res])
                                error_streak += 1
                                backoff_s = min(
                                    ERROR_BACKOFF_MAX_S,
                                    ERROR_BACKOFF_BASE_S * (2 ** min(error_streak - 1, 2)),
                                )
                                # Release any sibling fan so Ftst returns to 0 and Apple's SMC
                                # thermal loop runs uninterrupted during backoff.
                                for other_label, other_fan in fans.items():
                                    if current[other_label] > 0:
                                        r2 = write_target(other_fan, 0)
                                        current[other_label] = 0
                                        last_write[other_label] = 0.0
                                        last_change[other_label] = boottime()
                                        state['curve_writes'].append(
                                            [round(uptime(uptime_file), 1), other_label, 0, 'backoff:' + r2]
                                        )
                                done_mono = boottime()
                                last_auto = done_mono
                                backoff_until = done_mono + backoff_s
                                break
                    del state['curve_writes'][:-120]

            post_loop_mono = boottime()
            # Detect silent SMC override / lost manual lock (e.g. after a failed
            # kernel relock or suspend/resume) once SMC readback has had
            # READBACK_SETTLE_S to latch our last target change.
            actual_targets = {label: read_attr(f, 'target') for label, f in fans.items()}
            drifted = any(
                current[label] > 0
                and (post_loop_mono - last_change[label]) >= READBACK_SETTLE_S
                and actual_targets[label] is not None
                and actual_targets[label] < current[label] - TARGET_DRIFT_RPM
                for label in fans
            )
            if drifted:
                desync_streak += 1
            else:
                desync_streak = 0
            if desync_streak >= DESYNC_SAMPLES and (last_resync is None or (post_loop_mono - last_resync) >= RESYNC_COOLDOWN_S):
                last_resync = post_loop_mono
                desync_streak = 0
                resync_count += 1
                for label, fan in fans.items():
                    res = write_target(fan, 0)
                    current[label] = 0
                    last_write[label] = 0.0
                    last_change[label] = boottime()
                    last_auto = last_change[label]
                    state['curve_writes'].append([round(uptime(uptime_file), 1), label, 0, 'resync:' + res])
                del state['curve_writes'][:-120]
                ctx['hot_streak'] = CURVE_ENTER_SAMPLES

            speeds = {label: read_attr(f, 'input') for label, f in fans.items()}
            any_manual = any(v > 0 for v in current.values())
            rem_backoff = max(0.0, backoff_until - boottime()) if not any_manual else 0.0
            state.update(
                uptime=round(uptime(uptime_file), 1),
                hot_c=round(temp, 2) if temp is not None else None,
                raw_hot_c=round(raw_temp, 2) if raw_temp is not None else None,
                targets=dict(current),
                actual_targets=actual_targets,
                speeds=speeds,
                manual=any_manual,
                resyncs=resync_count,
                smc_backoff_s=round(rem_backoff, 1),
            )
            atomic_json(state_path, state)
            sleep_start_mono = boottime()
            time.sleep(2.0 if rem_backoff > 0.0 else (1.0 if (any_manual or urgent or (temp is not None and temp >= CURVE_OFF_C)) else 2.0))
    finally:
        handback = {}
        for label, fan in fans.items():
            if current.get(label, 0) > 0:
                handback[label] = write_target(fan, 0)
                current[label] = 0
        state.update(
            phase='stopped',
            manual=False,
            targets=dict(current),
            handback_writes=handback,
            uptime=round(uptime(uptime_file), 1),
        )
        atomic_json(state_path, state)
    return 0


def main(argv):
    if len(argv) >= 2 and argv[1] == '--handback':
        hwmon = argv[2] if len(argv) >= 3 else '/sys/class/hwmon'
        handback_all(hwmon)
        return 0
    state_path = argv[1] if len(argv) >= 2 else '/run/os-fancurve/state.json'
    hwmon = argv[2] if len(argv) >= 3 else '/sys/class/hwmon'
    return serve(state_path, hwmon_root=hwmon)


if __name__ == '__main__':
    sys.exit(main(sys.argv))
