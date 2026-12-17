"""Read-only observations for Orchard process groups on macOS and Linux."""

import csv
import ctypes as C
import plistlib
import subprocess
import sys
import time
from pathlib import Path


def output(*args):
    return subprocess.check_output(
        args, timeout=2, stderr=subprocess.DEVNULL, env={"LC_ALL": "C"}
    )


def disk(pid):
    # sys/resource.h rusage_info_v2, including the initial 16-byte UUID.
    usage = (C.c_uint64 * 20)()
    if C.CDLL(None).proc_pid_rusage(pid, 2, C.byref(usage)) == 0:
        return usage[18], usage[19]


def gpu_ns(pid):
    # mach/task_info.h TASK_POWER_INFO_V2. Only a task name port is needed.
    lib = C.CDLL(None)
    me = C.c_uint.in_dll(lib, "mach_task_self_")
    port = C.c_uint()
    if lib.task_name_for_pid(me, pid, C.byref(port)):
        return None
    try:
        info = (C.c_uint64 * 16)()
        count = C.c_uint(C.sizeof(info) // 4)
        if (
            lib.task_info(port, 26, C.byref(info), C.byref(count)) == 0
            and count.value >= 14
        ):
            return info[6]
    finally:
        lib.mach_port_deallocate(me, port)


def device():
    try:
        devices = plistlib.loads(
            output("/usr/sbin/ioreg", "-r", "-c", "IOAccelerator", "-d", "1", "-a")
        )
        return max(d["PerformanceStatistics"]["Device Utilization %"] for d in devices)
    except (
        KeyError,
        ValueError,
        plistlib.InvalidFileException,
        OSError,
        subprocess.SubprocessError,
    ):
        return None


def network(pids):
    args = [arg for pid in pids for arg in ("-p", str(pid))]
    try:
        data = output(
            "/usr/bin/nettop",
            "-n",
            "-P",
            "-L",
            "1",
            "-x",
            "-J",
            "bytes_in,bytes_out",
            *args,
        )
        result = {}
        for row in csv.reader(data.decode(errors="replace").splitlines()):
            if len(row) >= 3 and row[0].rpartition(".")[2].isdigit():
                result[int(row[0].rpartition(".")[2])] = (int(row[1]), int(row[2]))
        return result
    except (ValueError, OSError, subprocess.SubprocessError):
        return {}


def linux_disk(pid):
    try:
        values = dict(
            line.split(": ", 1)
            for line in Path(f"/proc/{pid}/io").read_text().splitlines()
        )
        return int(values["read_bytes"]), int(values["write_bytes"])
    except (KeyError, ValueError, OSError):
        return None


def observe(running, stop):
    previous = {}
    while not stop.wait(0.5):
        groups = {}
        for run in list(running.values()):
            proc = run.proc
            if proc and proc.poll() is None:
                groups[proc.pid] = run
        if not groups:
            previous = {}
            continue
        try:
            raw = output("/bin/ps", "-axo", "pgid=,pid=,pcpu=,rss=,ucomm=")
            processes = {pg: [] for pg in groups}
            for line in raw.decode(errors="replace").splitlines():
                fields = line.split(None, 4)
                if len(fields) == 5 and int(fields[0]) in groups:
                    pg, pid, cpu, rss, name = fields
                    processes[int(pg)].append(
                        {
                            "pid": int(pid),
                            "name": name[:128],
                            "cpu": float(cpu),
                            "rss": int(rss) * 1024,
                        }
                    )
            mac = sys.platform == "darwin"
            net = (
                network([p["pid"] for ps in processes.values() for p in ps][:256])
                if mac
                else {}
            )
            host_gpu = device() if mac else None
            now = time.monotonic()
            current = {}
            for pg, ps in processes.items():
                if not ps:
                    continue
                run = groups[pg]
                pids = [p["pid"] for p in ps]
                stats = [disk(pid) if mac else linux_disk(pid) for pid in pids]
                traffic = [net[pid] for pid in pids if pid in net]
                times = []
                for pid in pids:
                    ns = gpu_ns(pid) if mac else None
                    if ns is not None:
                        current[pid] = (ns, now)
                        if pid in previous:
                            before, when = previous[pid]
                            times.append(max(0, ns - before) / 1e7 / (now - when))
                run.metrics = {
                    "elapsed": round(now - run.start, 3),
                    "cpu": round(sum(p["cpu"] for p in ps), 2),
                    "rss": sum(p["rss"] for p in ps),
                    "gpu": round(sum(times), 2) if times else None,
                    "host_gpu": host_gpu,
                    "read": sum(s[0] for s in stats) if stats and all(stats) else None,
                    "written": sum(s[1] for s in stats)
                    if stats and all(stats)
                    else None,
                    "received": sum(s[0] for s in traffic) if traffic else None,
                    "sent": sum(s[1] for s in traffic) if traffic else None,
                    "processes": sorted(ps, key=lambda p: -p["cpu"])[:64],
                }
            previous = current
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
            # An unsupported counter must never block lease renewal.
            pass
        stop.wait(1)
