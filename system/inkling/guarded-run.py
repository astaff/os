#!/usr/bin/env python3
"""Run one GPU command under a kernel-log watch; SIGKILL it on any GPU fault.

Usage: guarded-run.py [--timeout SECONDS] NAME -- COMMAND...
       guarded-run.py --test-pattern KERNEL_LOG

Holds ~/memo/results/benchmark.lock so it cannot overlap a whisper run. Logs are
fsynced to ~/llama/results/<UTC>-NAME/ so they survive a hang. Exit status is the
command's, or 70 for a GPU fault, 71 for a timeout, 72 if the watch was lost, 73 for
the temperature limit.

This limits the damage from a fault; it cannot guarantee the driver recovers.
"""
import argparse
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time

LOCK = Path.home() / 'memo/results/benchmark.lock'
RESULTS = Path.home() / 'llama/results'
ICD = '/run/opengl-driver/share/vulkan/icd.d/asahi_icd.aarch64.json'

# Failure messages taken from the strings in this kernel's aurora.ko (G15-G17 paths).
FAULT = re.compile(
    rb'G1[5-7]: (?:GPU )?recovery|G1[5-7]: restart storm|G1[5-7]: fail-stop|G1[5-7]: render retired'
    rb'|G1[5-7]: (?:additional failed session|cannot keep the failed session|could not deliver wedged)'
    rb'|GPU firmware crashed|GPU runtime stopped|GPU is crashed|crashed, device lost|Cannot recover'
    rb'|command deadline exceeded|Job timed out|sticky error|Fault info'
    rb'|(?:aurora|asahi).*(?:GPU fault|GPU timeout|\bfault\b)', re.I)


def hottest_sensor():
    """Returns (name, degrees C) of the hottest SMC sensor, or None without an SMC."""
    for name_file in Path('/sys/class/hwmon').glob('hwmon*/name'):
        if name_file.read_text().strip() != 'macsmc_hwmon':
            continue
        readings = []
        for label in name_file.parent.glob('temp*_label'):
            name = label.read_text().strip()
            if 'NAND' in name:  # Rated differently from the SoC sensors.
                continue
            try:
                readings.append((int(label.with_name(label.name.replace('_label', '_input')).read_text()) / 1000, name))
            except (OSError, ValueError):
                continue
        if readings:
            value, name = max(readings)
            return name, value
    return None


def durable_copy(pipe, path, on_line=None):
    with path.open('wb') as out:
        for line in iter(pipe.readline, b''):
            out.write(line)
            out.flush()
            os.fsync(out.fileno())
            if on_line:
                on_line(line)
    pipe.close()


def test_pattern(path):
    lines = Path(path).read_bytes().splitlines()
    hits = [line for line in lines if FAULT.search(line)]
    print(f'{len(hits)} of {len(lines)} lines match')
    for line in hits[:3]:
        print(line[:150].decode(errors='replace'))
    return 0 if hits else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--timeout', type=float, default=600, help='seconds; 0 means no limit')
    parser.add_argument('--max-temp-c', type=float, help='kill the command if any SMC sensor reaches this temperature')
    parser.add_argument('--test-pattern', metavar='KERNEL_LOG')
    parser.add_argument('name', nargs='?')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.test_pattern:
        return test_pattern(args.test_pattern)
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not args.name or not command:
        parser.error('NAME and COMMAND are required')

    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    output = RESULTS / f'{stamp}-{args.name}'
    output.mkdir(parents=True)

    LOCK.parent.mkdir(parents=True, exist_ok=True)
    lock = LOCK.open('a+')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('Another GPU run holds benchmark.lock', file=sys.stderr)
        return 75

    fault = threading.Event()

    def check_kernel_line(line):
        if FAULT.search(line):
            fault.set()

    journal = subprocess.Popen(
        ['journalctl', '-k', '-b', '-f', '-n', '0', '-o', 'short-monotonic', '--no-pager'],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    journal_thread = threading.Thread(
        target=durable_copy, args=(journal.stdout, output / 'kernel.log', check_kernel_line), daemon=True)
    journal_thread.start()
    time.sleep(0.5)

    # Default to the host Borealis ICD, but honour a driver the caller chose (e.g. a Mesa build under test).
    env = dict(os.environ)
    if not env.get('VK_DRIVER_FILES') and not env.get('VK_ICD_FILENAMES'):
        env['VK_DRIVER_FILES'] = ICD
    started = time.monotonic()
    child = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    copies = [threading.Thread(target=durable_copy, args=(pipe, output / name), daemon=True)
              for pipe, name in ((child.stdout, 'stdout'), (child.stderr, 'stderr'))]
    for thread in copies:
        thread.start()

    # The child has its own session, so Ctrl-C and SIGTERM must be forwarded by hand.
    stop = threading.Event()
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda *_: stop.set())

    status = None
    forwarded_at = None
    next_temperature_check = 0.0
    too_hot = None
    while child.poll() is None:
        if args.max_temp_c and time.monotonic() >= next_temperature_check:
            next_temperature_check = time.monotonic() + 1
            hottest = hottest_sensor()
            if hottest and hottest[1] >= args.max_temp_c:
                too_hot = hottest
        if fault.is_set():
            status = 'kernel_gpu_fault'
        elif journal.poll() is not None:
            status = 'kernel_watch_lost'
        elif too_hot:
            status = 'thermal_limit'
        elif args.timeout and time.monotonic() - started > args.timeout:
            status = 'timeout'
        if status:
            os.killpg(child.pid, signal.SIGKILL)
            break
        if stop.is_set():
            if forwarded_at is None:
                forwarded_at = time.monotonic()
                status_on_exit = 'stopped_by_user'
                os.killpg(child.pid, signal.SIGTERM)
            elif time.monotonic() - forwarded_at > 15:
                os.killpg(child.pid, signal.SIGKILL)
        time.sleep(0.05)
    child.wait()
    if forwarded_at is not None and status is None:
        status = status_on_exit
    wall = time.monotonic() - started
    for thread in copies:
        thread.join(timeout=10)

    # Delayed recoveries showed up after process exit in the Nov 2 incident.
    time.sleep(2)
    if fault.is_set():
        status = 'kernel_gpu_fault'
    journal.terminate()
    journal.wait(timeout=5)
    journal_thread.join(timeout=5)

    status = status or ('passed' if child.returncode == 0 else 'failed')
    report = {'status': status, 'exit_code': child.returncode, 'wall_seconds': round(wall, 2),
              'command': command, 'results': str(output),
              'vk_driver_files': env.get('VK_DRIVER_FILES') or env.get('VK_ICD_FILENAMES')}
    if too_hot:
        report['hottest_sensor'] = {'name': too_hot[0], 'celsius': too_hot[1]}
    (output / 'result.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report), file=sys.stderr)
    return {'kernel_gpu_fault': 70, 'timeout': 71, 'kernel_watch_lost': 72, 'thermal_limit': 73}.get(status, child.returncode)


if __name__ == '__main__':
    raise SystemExit(main())
