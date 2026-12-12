#!/usr/bin/env python3
"""
Dockpit - Modern Docker Stack Cockpit & System Monitor
A fast, beautiful, real-time dashboard for Docker containers grouped by stack,
providing host system KPIs (CPU, RAM, Disks, Uptime), normalized 0-100% CPU,
deep safe container inspection, hardware inventory details, and hardened security.

Author: Carl-Emil Berg
License: MIT
"""

import sys
import os
import json
import time
import re
import socket
import http.client
import shutil
import subprocess
import threading
import selectors
from pathlib import Path
from collections import deque
from contextlib import closing
from . import __version__
from .history import HostSampler, TieredHistory, ContainerHistoryRecorder, is_hidden_name
from .gpu import get_gpu_metrics, attach_container_gpu
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# Configuration via environment variables
PORT = int(os.environ.get("DOCKPIT_PORT", os.environ.get("DOCKER_MONITOR_PORT", 8989)))
HOST = os.environ.get("DOCKPIT_HOST", "0.0.0.0" if os.path.exists("/.dockerenv") else "127.0.0.1")
DOCKER_SOCKET = os.environ.get("DOCKPIT_DOCKER_SOCKET", "/var/run/docker.sock")
POLL_INTERVAL = float(os.environ.get("DOCKPIT_POLL_INTERVAL", 2.0))
if not 0.5 <= POLL_INTERVAL <= 3600:
    raise ValueError("DOCKPIT_POLL_INTERVAL must be between 0.5 and 3600 seconds")
MAX_LOG_BYTES = 1024 * 1024
STALE_AFTER = max(30, POLL_INTERVAL * 3)
STALE_CONTAINER_TTL = max(0, int(os.environ.get("DOCKPIT_STALE_CONTAINER_TTL", 86400)))
EPHEMERAL_CONTAINER_TTL = max(0, int(os.environ.get("DOCKPIT_EPHEMERAL_CONTAINER_TTL", 3600)))
AUTO_PRUNE_STALE = os.environ.get("DOCKPIT_AUTO_PRUNE_STALE", "0").strip().lower() in ("1", "true", "yes")
HIDE_LABELS = tuple(k.strip() for k in os.environ.get("DOCKPIT_HIDE_LABELS", "").split(",") if k.strip())
_last_prune_time = 0.0
_prune_lock = threading.Lock()
history = TieredHistory()
container_history = ContainerHistoryRecorder()
host_sampler = HostSampler()
host_sample = {}
api_slots = threading.BoundedSemaphore(4)
poll_status = {"last_attempt": None, "last_success": None, "last_error": None, "backend": None}
poll_durations = deque(maxlen=60)
_process_previous = (time.monotonic(), time.process_time())
stop_event = threading.Event()

PROC_DIR = os.environ.get(
    "DOCKPIT_PROC_DIR",
    "/host/proc" if os.path.exists("/host/proc/stat") else "/proc"
)
ROOT_DIR = os.environ.get(
    "DOCKPIT_ROOT_DIR",
    "/host/root" if os.path.exists("/host/root/etc") else "/"
)

SECONDARY_STORAGE_PATH = os.environ.get("DOCKPIT_SECONDARY_STORAGE_PATH")
if not SECONDARY_STORAGE_PATH:
    # Check default secondary mount points if available
    for candidate in ("/srv/data", "/mnt/data", "/data"):
        check_path = os.path.join(ROOT_DIR, candidate.lstrip("/"))
        if os.path.exists(check_path):
            SECONDARY_STORAGE_PATH = check_path
            break
SECONDARY_STORAGE_LABEL = os.environ.get("DOCKPIT_SECONDARY_STORAGE_LABEL", "Data Storage")


# Helper for Docker Unix Socket communication
class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path=DOCKER_SOCKET, timeout=5):
        super().__init__('localhost', timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


cached_data = {
    "timestamp": 0,
    "system": {},
    "docker_total_cpu": 0.0,
    "docker_total_mem_bytes": 0,
    "docker_total_mem_str": "0 B",
    "docker_total_mem_perc": 0.0,
    "total_containers": 0,
    "total_stacks": 0,
    "total_pids": 0,
    "stacks": {}
}
cache_lock = threading.Lock()

# Persistent CPU cache to measure container deltas accurately across polls
_container_cpu_cache = {}
_cpu_cache_lock = threading.Lock()

# Hardware cache to avoid heavy repetitive disk/proc scanning on rapid polls
_hw_cache = {
    "cpu": None,
    "disks": None,
    "docker": None,
    "last_disk_scan": 0,
    "last_docker_scan": 0,
}


def get_host_resources():
    """Compatibility view of the same measured host metrics used by both backends."""
    system = get_system_metrics()
    return {
        "cpu_count": system["cpus"], "cpu_perc": system["host_cpu_pct"],
        "mem_total_bytes": system["mem_total_bytes"],
        "mem_available_bytes": system["details"]["memory"]["available_bytes"],
        "disk_total_bytes": system["root_disk"]["total_bytes"],
        "disk_free_bytes": system["root_disk"]["free_bytes"],
        "disk_used_perc": system["root_pct"],
    }


def get_host_memory_bytes():
    return get_mem_hardware_details()["total_bytes"]


def container_health(state, status):
    if state != 'running':
        return state or 'unknown'
    if 'unhealthy' in status:
        return 'unhealthy'
    if '(healthy)' in status:
        return 'healthy'
    if 'starting' in status:
        return 'starting'
    return 'running'


def parse_bytes(s):
    if not s:
        return 0.0
    s = s.strip()
    match = re.match(r'^([\d\.]+)\s*([a-zA-Z]+)$', s)
    if not match:
        return 0.0
    val, unit = float(match.group(1)), match.group(2).lower()
    units = {
        'b': 1, 'kb': 1e3, 'kib': 1024,
        'mb': 1e6, 'mib': 1024**2,
        'gb': 1e9, 'gib': 1024**3,
        'tb': 1e12, 'tib': 1024**4
    }
    return val * units.get(unit, 1)


def parse_labels(label_str):
    res = {}
    if not label_str:
        return res
    for part in label_str.split(','):
        if '=' in part:
            k, v = part.split('=', 1)
            res[k.strip()] = v.strip()
    return res


def format_bytes(num_bytes):
    if num_bytes is None:
        return "Unavailable"
    if num_bytes <= 0:
        return "0 B"
    units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]
    i = 0
    val = float(num_bytes)
    while val >= 1024.0 and i < len(units) - 1:
        val /= 1024.0
        i += 1
    return f"{val:.1f} {units[i]}"


def get_cpu_hardware_details():
    if _hw_cache["cpu"]:
        return _hw_cache["cpu"]
    details = {
        "model_name": "Unknown Processor",
        "vendor_id": "Unknown",
        "cache_size": "",
        "cpu_mhz": "",
        "cores_per_socket": 0,
        "threads_total": os.cpu_count() or 1,
        "flags": []
    }
    cpuinfo_path = os.path.join(PROC_DIR, "cpuinfo")
    if os.path.exists(cpuinfo_path):
        try:
            with open(cpuinfo_path) as f:
                for line in f:
                    if ":" in line:
                        k, v = [x.strip() for x in line.split(":", 1)]
                        if k == "model name" and details["model_name"] == "Unknown Processor":
                            details["model_name"] = v
                        elif k == "vendor_id" and details["vendor_id"] == "Unknown":
                            details["vendor_id"] = v
                        elif k == "cpu MHz" and not details["cpu_mhz"]:
                            details["cpu_mhz"] = v
                        elif k == "cache size" and not details["cache_size"]:
                            details["cache_size"] = v
                        elif k == "cpu cores" and not details["cores_per_socket"]:
                            try:
                                details["cores_per_socket"] = int(v)
                            except ValueError:
                                pass
                        elif k == "flags" and not details["flags"]:
                            details["flags"] = v.split()[:24]
        except Exception:
            pass
    _hw_cache["cpu"] = details
    return details


def get_mem_hardware_details():
    mem = {}
    mem_file = os.path.join(PROC_DIR, "meminfo")
    if os.path.exists(mem_file):
        try:
            with open(mem_file) as f:
                for line in f:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        parts = v.strip().split()
                        val = int(parts[0]) * 1024 if len(parts) > 1 and parts[1].lower() == "kb" else int(parts[0])
                        mem[k.strip()] = val
        except Exception:
            pass
    total = mem.get("MemTotal", 0)
    avail = mem.get("MemAvailable", 0)
    free = mem.get("MemFree", 0)
    buffers = mem.get("Buffers", 0)
    cached = mem.get("Cached", 0)
    active = mem.get("Active", 0)
    inactive = mem.get("Inactive", 0)
    shmem = mem.get("Shmem", 0)
    sreclaim = mem.get("SReclaimable", 0)
    swap_total = mem.get("SwapTotal", 0)
    swap_free = mem.get("SwapFree", 0)
    swap_used = max(0, swap_total - swap_free)
    swap_pct = round((swap_used / max(1, swap_total)) * 100.0, 1) if swap_total > 0 else 0.0

    return {
        "available": bool(total and "MemAvailable" in mem),
        "total_bytes": total,
        "total_formatted": format_bytes(total),
        "available_bytes": avail,
        "available_formatted": format_bytes(avail),
        "free_bytes": free,
        "free_formatted": format_bytes(free),
        "used_bytes": max(0, total - avail),
        "used_formatted": format_bytes(max(0, total - avail)),
        "buffers_bytes": buffers,
        "buffers_formatted": format_bytes(buffers),
        "cached_bytes": cached,
        "cached_formatted": format_bytes(cached),
        "active_bytes": active,
        "active_formatted": format_bytes(active),
        "inactive_bytes": inactive,
        "inactive_formatted": format_bytes(inactive),
        "shmem_bytes": shmem,
        "shmem_formatted": format_bytes(shmem),
        "sreclaimable_bytes": sreclaim,
        "sreclaimable_formatted": format_bytes(sreclaim),
        "swap_total_bytes": swap_total,
        "swap_total_formatted": format_bytes(swap_total),
        "swap_used_bytes": swap_used,
        "swap_used_formatted": format_bytes(swap_used),
        "swap_free_bytes": swap_free,
        "swap_free_formatted": format_bytes(swap_free),
        "swap_pct": swap_pct
    }


def get_block_devices():
    now = time.time()
    if _hw_cache["disks"] and (now - _hw_cache["last_disk_scan"]) < 10.0:
        return _hw_cache["disks"]

    devices = []

    # 1. Device by-id mapping (find persistent, human-readable IDs like ata-... or nvme-...)
    dev_by_id_path = None
    for cand in (
        os.path.join(ROOT_DIR, "dev/disk/by-id") if ROOT_DIR != "/" else "/dev/disk/by-id",
        "/host/root/dev/disk/by-id",
        "/dev/disk/by-id"
    ):
        if os.path.exists(cand):
            dev_by_id_path = cand
            break

    by_id = {}
    if dev_by_id_path:
        try:
            def _id_score(name):
                score = 0
                if name.startswith(("ata-", "nvme-", "scsi-")):
                    score += 10
                if not name.startswith(("wwn-", "eui-")):
                    score += 5
                if not name.endswith("_1"):
                    score += 2
                return score

            for entry in sorted(os.listdir(dev_by_id_path)):
                link_path = os.path.join(dev_by_id_path, entry)
                try:
                    target_name = os.path.basename(os.readlink(link_path))
                    p_dev = f"/dev/{target_name}"
                    if p_dev not in by_id or _id_score(entry) > _id_score(by_id[p_dev]):
                        by_id[p_dev] = entry
                except Exception:
                    pass
        except Exception:
            pass

    # 2. Udev database lookup helper
    udev_data_dir = None
    for cand in (
        os.path.join(ROOT_DIR, "run/udev/data") if ROOT_DIR != "/" else "/run/udev/data",
        "/host/root/run/udev/data",
        "/run/udev/data"
    ):
        if os.path.exists(cand):
            udev_data_dir = cand
            break

    def _read_udev_info(b_or_p_path):
        dev_file = os.path.join(b_or_p_path, "dev")
        info = {}
        if not udev_data_dir or not os.path.exists(dev_file):
            return info
        try:
            with open(dev_file) as f:
                dev_num = f.read().strip()
            ufile = os.path.join(udev_data_dir, f"b{dev_num}")
            if os.path.exists(ufile):
                with open(ufile) as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith("E:"):
                            k, _, v = line[2:].partition("=")
                            info[k] = v
        except Exception:
            pass
        return info

    # 3. Mounts & mountinfo mapping
    mount_candidates = [
        os.path.join(PROC_DIR, "1/mountinfo"),
        os.path.join(PROC_DIR, "mountinfo"),
        "/proc/1/mountinfo",
        "/proc/mountinfo",
        os.path.join(PROC_DIR, "1/mounts"),
        os.path.join(PROC_DIR, "mounts"),
        "/proc/1/mounts",
        "/proc/mounts",
    ]

    mounts = {}
    for cand in mount_candidates:
        if not os.path.exists(cand):
            continue
        try:
            with open(cand) as f:
                lines = f.readlines()
            is_mountinfo = "mountinfo" in cand
            for line in lines:
                parts = line.split()
                if is_mountinfo:
                    try:
                        sep_idx = parts.index("-")
                    except ValueError:
                        continue
                    fs_root = parts[3]
                    mp = parts[4]
                    fstype = parts[sep_idx + 1]
                    dev = parts[sep_idx + 2]
                    mount_id = int(parts[0]) if parts[0].isdigit() else 999999
                else:
                    if len(parts) < 3:
                        continue
                    dev = parts[0]
                    mp = parts[1]
                    fstype = parts[2]
                    fs_root = "/"
                    mount_id = 999999

                if not dev.startswith("/dev/"):
                    continue
                # Skip container-internal and overlay mounts
                if mp in ("/etc/hosts", "/etc/hostname", "/etc/resolv.conf"):
                    continue
                if any(x in mp for x in ("/var/lib/docker/overlay2", "/var/lib/docker/containers", "/containerd/")):
                    continue

                # Clean host mp if running with ROOT_DIR prefix in mount table
                host_mp = mp
                if ROOT_DIR != "/" and host_mp.startswith(ROOT_DIR.rstrip("/") + "/"):
                    host_mp = host_mp[len(ROOT_DIR.rstrip("/")):]
                elif host_mp == ROOT_DIR:
                    host_mp = "/"

                is_root_fs = (fs_root == "/")

                # Prioritize:
                # 1. is_root_fs (mount of partition root rather than sub-bind mount)
                # 2. Shorter mount point path
                # 3. Lower mount ID (original mount)
                if dev not in mounts:
                    mounts[dev] = {
                        "mount": host_mp,
                        "raw_mp": mp,
                        "fstype": fstype,
                        "is_root_fs": is_root_fs,
                        "mount_id": mount_id
                    }
                else:
                    curr = mounts[dev]
                    if not curr["is_root_fs"] and is_root_fs:
                        mounts[dev] = {"mount": host_mp, "raw_mp": mp, "fstype": fstype, "is_root_fs": is_root_fs, "mount_id": mount_id}
                    elif curr["is_root_fs"] == is_root_fs:
                        if len(host_mp) < len(curr["mount"]) or (len(host_mp) == len(curr["mount"]) and mount_id < curr["mount_id"]):
                            mounts[dev] = {"mount": host_mp, "raw_mp": mp, "fstype": fstype, "is_root_fs": is_root_fs, "mount_id": mount_id}
            if mounts:
                break
        except Exception:
            pass

    # 4. Sys block inspection
    sys_block_dir = None
    for cand in (
        "/host/sys/block",
        os.path.join(ROOT_DIR, "sys/block") if ROOT_DIR != "/" else "/sys/block",
        "/sys/block"
    ):
        if os.path.exists(cand):
            sys_block_dir = cand
            break

    if sys_block_dir and os.path.exists(sys_block_dir):
        try:
            for b in sorted(os.listdir(sys_block_dir)):
                if b.startswith(("loop", "ram", "dm-")):
                    continue
                b_path = os.path.join(sys_block_dir, b)
                dev_path = os.path.join(b_path, "device")
                b_udev = _read_udev_info(b_path)

                model = ""
                for mf in (os.path.join(dev_path, "model"), os.path.join(b_path, "model")):
                    if os.path.exists(mf):
                        try:
                            with open(mf) as f:
                                model = f.read().strip()
                            break
                        except Exception:
                            pass
                if not model:
                    model = b_udev.get("ID_MODEL", "")

                serial = ""
                for sf in (os.path.join(dev_path, "serial"), os.path.join(b_path, "serial")):
                    if os.path.exists(sf):
                        try:
                            with open(sf) as f:
                                serial = f.read().strip()
                            break
                        except Exception:
                            pass

                # SCSI VPD Page 0x80 (Unit Serial Number) for SATA / SCSI drives
                if not serial:
                    vpd = os.path.join(dev_path, "vpd_pg80")
                    if os.path.exists(vpd):
                        try:
                            with open(vpd, "rb") as f:
                                vdata = f.read()
                                if len(vdata) >= 4 and vdata[1] == 0x80:
                                    plen = int.from_bytes(vdata[2:4], "big")
                                    ser = vdata[4:4 + plen].decode("latin1", errors="ignore").strip()
                                    if ser:
                                        serial = ser
                        except Exception:
                            pass

                if not serial:
                    serial = b_udev.get("ID_SERIAL_SHORT") or b_udev.get("ID_SCSI_SERIAL") or ""

                rot = "NVMe SSD" if "nvme" in b else "SSD"
                rot_file = os.path.join(b_path, "queue/rotational")
                if os.path.exists(rot_file):
                    try:
                        with open(rot_file) as f:
                            if f.read().strip() == "1":
                                rot = "HDD"
                    except Exception:
                        pass

                size_bytes = 0
                size_file = os.path.join(b_path, "size")
                if os.path.exists(size_file):
                    try:
                        with open(size_file) as f:
                            size_bytes = int(f.read().strip()) * 512
                    except Exception:
                        pass

                disk_id = by_id.get(f"/dev/{b}", serial or b)

                parts = []
                for p in sorted(os.listdir(b_path)):
                    if p.startswith(b) and p != b:
                        p_dev = f"/dev/{p}"
                        p_path = os.path.join(b_path, p)
                        p_udev = _read_udev_info(p_path)

                        p_size = 0
                        p_size_file = os.path.join(p_path, "size")
                        if os.path.exists(p_size_file):
                            try:
                                with open(p_size_file) as f:
                                    p_size = int(f.read().strip()) * 512
                            except Exception:
                                pass

                        m_info = mounts.get(p_dev, {})
                        mount_pt = m_info.get("mount", "")
                        fstype = m_info.get("fstype", "") or p_udev.get("ID_FS_TYPE", "")

                        usage = None
                        if mount_pt:
                            target_path = os.path.join(ROOT_DIR, mount_pt.lstrip("/")) if ROOT_DIR != "/" else mount_pt
                            if os.path.exists(target_path):
                                try:
                                    u = shutil.disk_usage(target_path)
                                    usage = {
                                        "total_bytes": u.total,
                                        "total_formatted": format_bytes(u.total),
                                        "used_bytes": u.used,
                                        "used_formatted": format_bytes(u.used),
                                        "free_bytes": u.free,
                                        "free_formatted": format_bytes(u.free),
                                        "pct": round((u.used / max(1, u.total)) * 100.0, 1)
                                    }
                                except Exception:
                                    pass

                        parts.append({
                            "name": p,
                            "device": p_dev,
                            "size_bytes": p_size,
                            "size_formatted": format_bytes(p_size),
                            "mount": mount_pt,
                            "fstype": fstype,
                            "usage": usage,
                            "id": by_id.get(p_dev, p_udev.get("ID_PART_ENTRY_UUID", p))
                        })

                # Handle whole unpartitioned disk that is directly mounted
                if not parts and f"/dev/{b}" in mounts:
                    m_info = mounts[f"/dev/{b}"]
                    mount_pt = m_info.get("mount", "")
                    fstype = m_info.get("fstype", "") or b_udev.get("ID_FS_TYPE", "")
                    usage = None
                    if mount_pt:
                        target_path = os.path.join(ROOT_DIR, mount_pt.lstrip("/")) if ROOT_DIR != "/" else mount_pt
                        if os.path.exists(target_path):
                            try:
                                u = shutil.disk_usage(target_path)
                                usage = {
                                    "total_bytes": u.total,
                                    "total_formatted": format_bytes(u.total),
                                    "used_bytes": u.used,
                                    "used_formatted": format_bytes(u.used),
                                    "free_bytes": u.free,
                                    "free_formatted": format_bytes(u.free),
                                    "pct": round((u.used / max(1, u.total)) * 100.0, 1)
                                }
                            except Exception:
                                pass
                    parts.append({
                        "name": b,
                        "device": f"/dev/{b}",
                        "size_bytes": size_bytes,
                        "size_formatted": format_bytes(size_bytes),
                        "mount": mount_pt,
                        "fstype": fstype,
                        "usage": usage,
                        "id": disk_id
                    })

                devices.append({
                    "device": f"/dev/{b}",
                    "name": b,
                    "model": model or "Generic Block Device",
                    "serial": serial or "N/A",
                    "id": disk_id,
                    "type": rot,
                    "size_bytes": size_bytes,
                    "size_formatted": format_bytes(size_bytes),
                    "partitions": parts
                })
        except Exception:
            pass

    _hw_cache["disks"] = devices
    _hw_cache["last_disk_scan"] = now
    return devices


def get_docker_engine_details():
    now = time.time()
    if _hw_cache["docker"] and (now - _hw_cache["last_docker_scan"]) < 30.0:
        return _hw_cache["docker"]

    info = {
        "docker_version": "Unknown",
        "api_version": "Unknown",
        "kernel_version": "Unknown",
        "os": "Linux",
        "arch": "Unknown",
        "driver": "Unknown",
        "cgroup_version": "Unknown",
        "containerd_version": "",
        "runc_version": ""
    }
    try:
        if os.path.exists(DOCKER_SOCKET):
            version = docker_json("/version", 1024 * 1024)
            daemon = docker_json("/info", 4 * 1024 * 1024)
            info.update(docker_version=version.get("Version", "Unknown"), api_version=version.get("ApiVersion", "Unknown"), kernel_version=version.get("KernelVersion", "Unknown"), os=daemon.get("OperatingSystem", version.get("Os", "Unknown")), arch=version.get("Arch", "Unknown"), driver=daemon.get("Driver", "Unknown"), cgroup_version=str(daemon.get("CgroupVersion", "Unknown")))
            for component in version.get("Components", []):
                if component.get("Name") in ("containerd", "runc"):
                    info[component["Name"] + "_version"] = component.get("Version", "Unknown")
    except (OSError, ValueError, RuntimeError, http.client.HTTPException):
        pass

    _hw_cache["docker"] = info
    _hw_cache["last_docker_scan"] = now
    return info


def get_system_metrics():
    cpus = os.cpu_count() or 1

    # The independent sampler owns /proc CPU deltas; Docker polling only reads its snapshot.
    with cache_lock:
        sampled = dict(host_sample)
    if not sampled:
        sampled = HostSampler().read(PROC_DIR, time.time())
    host_cpu_pct = sampled.get("host_cpu")

    # Load avg
    try:
        l1, l5, l15 = os.getloadavg()
    except Exception:
        l1, l5, l15 = 0.0, 0.0, 0.0

    # Uptime
    uptime_sec = 0
    try:
        with open(os.path.join(PROC_DIR, "uptime"), "r") as f:
            uptime_sec = float(f.readline().split()[0])
    except Exception:
        pass
    d = int(uptime_sec // 86400)
    h = int((uptime_sec % 86400) // 3600)
    m = int((uptime_sec % 3600) // 60)
    uptime_str = f"{d}d {h}h {m}m" if d > 0 else f"{h}h {m}m"

    mem_total = sampled.get("mem_total_bytes", 0)
    mem_avail = sampled.get("mem_available_bytes")
    memory_available = bool(mem_total) and mem_avail is not None
    mem_used = mem_total - (mem_avail or 0)
    mem_pct = sampled.get("host_memory")

    # 3. System Storage / Disks (Root system disk and optional secondary data disk)
    try:
        du_root = shutil.disk_usage(ROOT_DIR)
        root_total = du_root.total
        root_used = du_root.used
        root_free = du_root.free
        root_pct = round((root_used / max(1, root_total)) * 100.0, 1)
    except Exception:
        root_total, root_used, root_free, root_pct = None, None, None, None

    root_disk = {
        "name": "System Disk",
        "mount": "/",
        "type": "Root Storage",
        "total_bytes": root_total,
        "used_bytes": root_used,
        "free_bytes": root_free,
        "total_formatted": format_bytes(root_total),
        "used_formatted": format_bytes(root_used),
        "free_formatted": format_bytes(root_free),
        "pct": root_pct
    }

    data_disk = None
    if SECONDARY_STORAGE_PATH and os.path.exists(SECONDARY_STORAGE_PATH):
        try:
            du_data = shutil.disk_usage(SECONDARY_STORAGE_PATH)
            display_mount = SECONDARY_STORAGE_PATH
            if ROOT_DIR != "/" and display_mount.startswith(ROOT_DIR.rstrip("/") + "/"):
                display_mount = display_mount[len(ROOT_DIR.rstrip("/")):]
            data_disk = {
                "name": SECONDARY_STORAGE_LABEL,
                "mount": display_mount,
                "type": "Secondary Storage",
                "total_bytes": du_data.total,
                "used_bytes": du_data.used,
                "free_bytes": du_data.free,
                "total_formatted": format_bytes(du_data.total),
                "used_formatted": format_bytes(du_data.used),
                "free_formatted": format_bytes(du_data.free),
                "pct": round((du_data.used / max(1, du_data.total)) * 100.0, 1)
            }
        except Exception:
            pass

    gpu = get_gpu_metrics(ROOT_DIR)
    # Detailed hardware inventories for modal popups
    details = {
        "cpu": get_cpu_hardware_details(),
        "memory": get_mem_hardware_details(),
        "storage": {
            "devices": get_block_devices(),
            "data_root": os.environ.get("DOCKPIT_DATA_ROOT", "/var/lib/docker")
        },
        "docker": get_docker_engine_details()
    }

    return {
        "cpus": cpus,
        "host_cpu_pct": round(host_cpu_pct, 1) if host_cpu_pct is not None else None,
        "gpu": gpu,
        "availability": {"cpu": host_cpu_pct is not None, "memory": memory_available, "storage": root_total is not None},
        "load": [round(l1, 2), round(l5, 2), round(l15, 2)],
        "load_str": f"{l1:.2f}, {l5:.2f}, {l15:.2f}",
        "uptime_str": uptime_str,
        "mem_used_bytes": mem_used,
        "mem_total_bytes": mem_total,
        "mem_used_formatted": format_bytes(mem_used if memory_available else None),
        "mem_total_formatted": format_bytes(mem_total if memory_available else None),
        "mem_pct": mem_pct,
        "root_disk": root_disk,
        "root_total_formatted": format_bytes(root_total),
        "root_used_formatted": format_bytes(root_used),
        "root_free_formatted": format_bytes(root_free),
        "root_pct": root_pct,
        "data_disk": data_disk,
        "details": details
    }


def docker_json(path, limit=16 * 1024 * 1024):
    with closing(UnixHTTPConnection(timeout=5)) as conn:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Docker API returned HTTP {response.status}")
        body = response.read(limit + 1)
        if len(body) > limit:
            raise RuntimeError("Docker API response exceeded size limit")
        return json.loads(body)


def capitalize_name(s):
    if not s or not isinstance(s, str):
        return ""
    s = s.strip().lstrip("/")
    if not s:
        return ""
    return s[0].upper() + s[1:]


def container_metadata(c):
    labels = c.get("Labels") or {}
    name = (c.get("Names") or [c["Id"][:12]])[0].lstrip("/")
    ports = []
    for port in c.get("Ports", []):
        private = f'{port.get("PrivatePort", "")}/{port.get("Type", "tcp")}'
        ports.append(f'{port.get("IP", "")}:{port["PublicPort"]}->{private}' if port.get("PublicPort") else private)
    sources = [m.get("Source", "") for m in c.get("Mounts", []) if isinstance(m, dict)]
    # Docker reports host paths, while statvfs uses the mounted host root.
    secondary = SECONDARY_STORAGE_PATH
    if secondary and ROOT_DIR != "/" and secondary.startswith(ROOT_DIR.rstrip("/") + "/"):
        secondary = secondary[len(ROOT_DIR.rstrip("/")):]
    is_secondary = lambda src: bool(secondary and (src == secondary or src.startswith(secondary.rstrip("/") + "/")))
    uses_secondary = any(is_secondary(src) for src in sources)
    uses_root = any(src and not is_secondary(src) for src in sources)
    url = labels.get("dockpit.url", "")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username or len(url) > 2048 or any(ord(ch) < 32 for ch in url):
        url = ""
    icon = labels.get("dockpit.icon", "fa-cube")
    if not re.fullmatch(r"fa-[a-z0-9-]{1,60}", icon):
        icon = "fa-cube"
    return {
        "id": c["Id"][:12], "full_id": c["Id"], "name": name,
        "display_name": capitalize_name(labels.get("dockpit.name", name)[:120]), "url": url, "icon": icon,
        "stack": labels.get("dockpit.stack", "").strip()[:120] or labels.get("com.docker.compose.project") or labels.get("com.docker.stack.namespace") or "Standalone",
        "stack_source": "label" if labels.get("dockpit.stack", "").strip() else "compose" if labels.get("com.docker.compose.project") else "swarm" if labels.get("com.docker.stack.namespace") else "standalone",
        "compose_project": labels.get("com.docker.compose.project", ""),
        "image": c.get("Image", ""), "state": c.get("State", "unknown"),
        "status": c.get("Status", ""), "created": c.get("Status", ""),
        "health": container_health(c.get("State"), c.get("Status", "")),
        "ports": ", ".join(ports), "service": labels.get("com.docker.compose.service", name),
        "storage_tier": "Root + Secondary" if uses_secondary and uses_root else "Secondary Storage" if uses_secondary else "Root Storage",
    }


def fetch_single_container_stats(c, host_mem_bytes, cpus):
    row = container_metadata(c)
    st = {}
    if c.get("State") == "running":
        try:
            st = docker_json(f'/containers/{c["Id"]}/stats?stream=false&one-shot=true')
        except (OSError, ValueError, RuntimeError, http.client.HTTPException):
            pass
    available = bool(st.get("cpu_stats") or st.get("memory_stats"))
    cpu = st.get("cpu_stats", {})
    previous = st.get("precpu_stats", {})
    current_total = cpu.get("cpu_usage", {}).get("total_usage", 0)
    current_system = cpu.get("system_cpu_usage", 0)
    with _cpu_cache_lock:
        prior = _container_cpu_cache.get(c["Id"])
        previous_total, previous_system = prior[:2] if prior else (previous.get("cpu_usage", {}).get("total_usage", 0), previous.get("system_cpu_usage", 0))
        if available:
            _container_cpu_cache[c["Id"]] = (current_total, current_system, time.time())
    delta, system_delta = current_total - previous_total, current_system - previous_system
    online = cpu.get("online_cpus") or len(cpu.get("cpu_usage", {}).get("percpu_usage") or []) or cpus
    cpu_percent = max(0, delta / system_delta * online * 100) if delta > 0 and system_delta > 0 else 0
    mem = st.get("memory_stats", {})
    cache = mem.get("stats", {}).get("inactive_file", mem.get("stats", {}).get("total_inactive_file", 0))
    used = max(0, mem.get("usage", 0) - cache)
    limit = mem.get("limit") or host_mem_bytes or 0
    net = st.get("networks", {})
    block = st.get("blkio_stats", {}).get("io_service_bytes_recursive") or []
    row.update({
        "cpu_perc": round(cpu_percent, 2), "stats_available": available,
        "mem_used_bytes": used, "mem_limit_bytes": limit,
        "mem_used_formatted": format_bytes(used), "mem_limit_formatted": format_bytes(limit),
        "mem_perc": round(used / limit * 100, 2) if limit else 0,
        "has_custom_limit": bool(limit and host_mem_bytes and limit < host_mem_bytes),
        "pids": st.get("pids_stats", {}).get("current", 0),
        "net_rx": format_bytes(sum(n.get("rx_bytes", 0) for n in net.values())),
        "net_tx": format_bytes(sum(n.get("tx_bytes", 0) for n in net.values())),
        "block_read": format_bytes(sum(b.get("value", 0) for b in block if b.get("op", "").lower() == "read")),
        "block_write": format_bytes(sum(b.get("value", 0) for b in block if b.get("op", "").lower() == "write")),
    })
    return row


def aggregate_snapshot(rows, system, backend):
    attach_container_gpu(rows, system.get("gpu", {}), PROC_DIR)
    group_standalone_containers(rows)
    container_history.record_snapshot(rows, time.time(), system=system, host_sample=host_sample)
    stacks = {}
    for row in rows:
        stack = stacks.setdefault(row["stack"], {"name": row["stack"], "containers": [], "total_cpu": 0, "total_mem_bytes": 0, "total_pids": 0, "healthy_count": 0, "total_containers": 0})
        stack["containers"].append(row)
        stack["total_cpu"] += row["cpu_perc"]
        stack["total_mem_bytes"] += row["mem_used_bytes"]
        stack["total_pids"] += row["pids"]
        stack["total_containers"] += 1
        stack["healthy_count"] += row["health"] in ("healthy", "running")
    cpu = round(sum(r["cpu_perc"] for r in rows), 2)
    memory = sum(r["mem_used_bytes"] for r in rows)
    host_memory = system["mem_total_bytes"]
    host_cpu = round(cpu / max(1, system["cpus"]), 1)
    mem_percent = round(memory / host_memory * 100, 1) if host_memory else None
    for stack in stacks.values():
        stack["total_cpu"] = round(stack["total_cpu"], 2)
        stack["total_mem_formatted"] = format_bytes(stack["total_mem_bytes"])
        stack["host_mem_perc"] = round(stack["total_mem_bytes"] / host_memory * 100, 2) if host_memory else None
        stack["docker_mem_share"] = round(stack["total_mem_bytes"] / memory * 100, 1) if memory else 0
        stack["containers"].sort(key=lambda r: (r["health"] not in ("unhealthy", "dead", "restarting"), -r["cpu_perc"]))
    return {
        "timestamp": time.time(), "system": system, "backend": backend,
        "docker_total_cpu": cpu, "docker_host_cpu_perc": host_cpu,
        "total_cpu": cpu, "total_cpu_host_perc": host_cpu,
        "docker_total_mem_bytes": memory, "docker_total_mem_str": format_bytes(memory),
        "docker_total_mem_perc": mem_percent, "total_mem_bytes": memory,
        "total_mem_str": format_bytes(memory), "total_mem_perc": mem_percent,
        "host_total_mem_bytes": host_memory, "host_total_mem_str": format_bytes(host_memory or None),
        "running_containers": sum(r["state"] == "running" for r in rows),
        "unhealthy_containers": sum(r["health"] == "unhealthy" for r in rows),
        "total_containers": len(rows), "total_stacks": len(stacks),
        "total_pids": sum(r["pids"] for r in rows), "stacks": stacks,
    }


def group_standalone_containers(rows):
    """Group unassigned containers by image repository, preserving explicit stacks."""
    images = {}
    for row in rows:
        if row.get("stack_source") != "standalone":
            continue
        image = row.get("image", "").lower().split("@", 1)[0]
        # Strip tags without stripping a registry's port. IDs have no repository.
        repository = image.rsplit("/", 1)[-1].split(":", 1)[0]
        if not repository or image.startswith("sha256:") or re.fullmatch(r"[a-f0-9]{12,64}", repository):
            continue
        image = image.rsplit("/", 1)[0] + "/" + repository if "/" in image else repository
        image = image.removeprefix("docker.io/").removeprefix("index.docker.io/")
        image = image.removeprefix("library/")
        images.setdefault(image, []).append(row)
    reserved = {row["stack"] for row in rows if row.get("stack_source") != "standalone"}
    for image, members in images.items():
        if len(members) < 2 and image != "cubecoders/ampbase":
            continue
        name = "AMP" if image == "cubecoders/ampbase" else image
        # Inference must not silently join an explicitly assigned stack.
        while name in reserved:
            name = "Image: " + name
        for row in members:
            row.update(stack=name, stack_source="image")


_EPHEMERAL_MARKER_RE = re.compile(
    r"(?:^|[-_./])(?:test|canary|worktree|transition|before|old|bak|scratch|tmp)(?:$|[-_./0-9])",
    re.IGNORECASE,
)


def parse_status_age_seconds(status_str):
    """Parse Docker human duration suffix (e.g. 'Exited (0) 2 days ago') into seconds."""
    if not status_str or not isinstance(status_str, str):
        return 0
    s = status_str.strip().lower()
    if not s.endswith("ago") or "less than" in s:
        return 0
    match = re.search(r"(\d+|an?|about\s+an?)\s+(second|minute|hour|day|week|month|year)s?\s+ago$", s)
    if not match:
        return 0
    raw_num, unit = match.group(1), match.group(2)
    num = 1 if raw_num.startswith(("a", "about")) else int(raw_num)
    multipliers = {
        "second": 1,
        "minute": 60,
        "hour": 3600,
        "day": 86400,
        "week": 7 * 86400,
        "month": 30 * 86400,
        "year": 365 * 86400,
    }
    return num * multipliers.get(unit, 0)


def is_helper_container(name, labels):
    """Identify hidden or internal helper containers configured via labels or prefixes."""
    labels = labels or {}
    if labels.get("dockpit.hide", "").strip().lower() == "true":
        return True
    for label_key in HIDE_LABELS:
        if labels.get(label_key, "").strip().lower() == "true":
            return True
    if is_hidden_name(name):
        return True
    return False


def is_stale_ephemeral_container(name, state, status, labels, running_compose_services, created_ts=None, now=None):
    """Detect exited/dead/created one-off, test, superseded, or long-stopped containers."""
    if state == "running" or state not in ("exited", "dead", "created"):
        return False
    labels = labels or {}
    if labels.get("dockpit.keep", "").strip().lower() == "true":
        return False
    age = parse_status_age_seconds(status)
    if age == 0 and state == "created" and isinstance(created_ts, (int, float)) and created_ts > 0:
        age = max(0, (now if now is not None else time.time()) - created_ts)
    if age <= 0:
        return False

    project = labels.get("com.docker.compose.project", "").strip()
    service = labels.get("com.docker.compose.service", "").strip()
    oneoff = labels.get("com.docker.compose.oneoff", "").strip().lower() == "true"

    if oneoff and age >= 600:
        return True
    if project and service and (project, service) in running_compose_services and age >= 300:
        return True
    if state in ("exited", "dead") and age >= EPHEMERAL_CONTAINER_TTL:
        is_standalone = not (
            project
            or labels.get("com.docker.stack.namespace", "").strip()
            or labels.get("dockpit.stack", "").strip()
        )
        if is_standalone:
            return True
        fields = (
            (name or "").lstrip("/"),
            project,
            service,
            labels.get("com.docker.compose.project.working_dir", ""),
            labels.get("com.docker.compose.project.config_files", ""),
        )
        if any(_EPHEMERAL_MARKER_RE.search(field) for field in fields if field):
            return True
    if state in ("exited", "dead") and age >= STALE_CONTAINER_TTL:
        return True
    if state == "created" and age >= EPHEMERAL_CONTAINER_TTL:
        return True
    return False


def _filter_containers(items, extract_fn):
    """Exclude helper/hidden containers and identify stale ephemeral containers to prune."""
    now = time.time()
    extracted = [(item, *extract_fn(item, now)) for item in items]
    running_compose_services = {
        (labels.get("com.docker.compose.project", "").strip(), labels.get("com.docker.compose.service", "").strip())
        for _, _, _, state, _, labels, _ in extracted
        if state == "running" and labels.get("com.docker.compose.project", "").strip() and labels.get("com.docker.compose.service", "").strip()
    }
    visible = []
    stale_ids = []
    for item, cid, name, state, status, labels, created_ts in extracted:
        if is_helper_container(name, labels):
            continue
        if is_stale_ephemeral_container(name, state, status, labels, running_compose_services, created_ts=created_ts, now=now):
            if cid:
                stale_ids.append(cid)
            continue
        visible.append(item)
    return visible, stale_ids


def prune_stale_containers(stale_ids):
    """Automatically remove stale one-off/test/superseded containers from Docker."""
    global _last_prune_time
    if not AUTO_PRUNE_STALE or not stale_ids:
        return []
    now = time.monotonic()
    with _prune_lock:
        if now - _last_prune_time < 30.0:
            return []
        _last_prune_time = now
    removed = []
    use_socket = os.path.exists(DOCKER_SOCKET)
    for cid in stale_ids:
        if not cid or not re.fullmatch(r"[a-zA-Z0-9_.-]+", str(cid)):
            continue
        try:
            if use_socket:
                with closing(UnixHTTPConnection(timeout=5)) as conn:
                    conn.request("DELETE", f"/containers/{cid}?v=0")
                    resp = conn.getresponse()
                    resp.read()
                    if resp.status in (200, 204, 404):
                        removed.append(cid)
            elif shutil.which("docker"):
                subprocess.run(
                    ["docker", "rm", cid],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=True,
                    timeout=5,
                )
                removed.append(cid)
        except Exception:
            pass
    return removed


def _fetch_docker_metrics_socket():
    system = get_system_metrics()
    containers = docker_json("/containers/json?all=1")
    total_inventory = len(containers)
    containers, stale_ids = _filter_containers(
        containers,
        lambda c, _now: (
            c.get("Id", ""),
            (c.get("Names") or [c.get("Id", "")[:12]])[0].lstrip("/"),
            c.get("State", ""),
            c.get("Status", ""),
            c.get("Labels") or {},
            c.get("Created"),
        ),
    )
    running_ids = {c["Id"] for c in containers if c.get("State") == "running"}
    with _cpu_cache_lock:
        for cid in list(_container_cpu_cache):
            if cid not in running_ids:
                del _container_cpu_cache[cid]
    with ThreadPoolExecutor(max_workers=16) as pool:
        rows = list(pool.map(lambda c: fetch_single_container_stats(c, system["mem_total_bytes"], system["cpus"]), containers))
    snapshot = aggregate_snapshot(rows, system, "socket")
    snapshot.update(hidden_containers=total_inventory - len(rows), inventory_total=total_inventory, _stale_ids=stale_ids)
    return snapshot


def _extract_cli_container(container, now):
    labels = parse_labels(container.get("Labels", ""))
    name = container.get("Names", "")
    name = name[0].lstrip("/") if isinstance(name, list) else name.lstrip("/")
    state = container.get("State", "")
    rf_age = parse_status_age_seconds(container.get("RunningFor", "")) if state == "created" else 0
    created_ts = (now - rf_age) if rf_age > 0 else None
    return container.get("ID", ""), name, state, container.get("Status", ""), labels, created_ts


def _fetch_docker_metrics_subprocess():
    system = get_system_metrics()
    def read_cli(args):
        result = subprocess.run(["docker"] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True, timeout=20)
        return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    containers = read_cli(["ps", "--all", "--format", "{{json .}}"])
    total_inventory = len(containers)
    containers, stale_ids = _filter_containers(containers, _extract_cli_container)
    stats = {s["Name"]: s for s in read_cli(["stats", "--no-stream", "--format", "{{json .}}"])}
    rows = []
    for container in containers:
        labels = parse_labels(container.get("Labels", ""))
        name = container.get("Names", "")
        name = name[0].lstrip("/") if isinstance(name, list) else name.lstrip("/")
        # Construct the same metadata as the socket backend without requesting stats.
        c = {"Id": container["ID"], "Names": [name], "Labels": labels, "Image": container.get("Image", ""), "State": container.get("State"), "Status": container.get("Status", "")}
        row = container_metadata(c)
        stat = stats.get(name, {}) if c["State"] == "running" else {}
        used, _, limit = stat.get("MemUsage", "0B / 0B").partition("/")
        used_bytes, limit_bytes = parse_bytes(used), parse_bytes(limit)
        row.update({
            "cpu_perc": float(stat.get("CPUPerc", "0%").rstrip("%") or 0),
            "mem_used_bytes": used_bytes, "mem_limit_bytes": limit_bytes,
            "mem_used_formatted": format_bytes(used_bytes), "mem_limit_formatted": format_bytes(limit_bytes),
            "mem_perc": float(stat.get("MemPerc", "0%").rstrip("%") or 0),
            "has_custom_limit": bool(limit_bytes and system["mem_total_bytes"] and limit_bytes < system["mem_total_bytes"]),
            "pids": int(stat.get("PIDs", "0") or 0), "stats_available": bool(stat),
            "ports": container.get("Ports", ""), "net_rx": "Unavailable", "net_tx": "Unavailable",
            "block_read": "Unavailable", "block_write": "Unavailable",
        })
        rows.append(row)
    snapshot = aggregate_snapshot(rows, system, "cli")
    snapshot.update(hidden_containers=total_inventory - len(rows), inventory_total=total_inventory, _stale_ids=stale_ids)
    return snapshot


def fetch_docker_metrics():
    if os.path.exists(DOCKER_SOCKET):
        try:
            return _fetch_docker_metrics_socket()
        except (OSError, ValueError, RuntimeError, http.client.HTTPException):
            if not shutil.which("docker"):
                raise
    return _fetch_docker_metrics_subprocess()


def poll_once():
    global cached_data
    attempted = time.time()
    started = time.monotonic()
    try:
        data = fetch_docker_metrics()
        if not data:
            raise RuntimeError("No Docker snapshot returned")
        stale_ids = data.pop("_stale_ids", []) if isinstance(data, dict) else []
        with cache_lock:
            cached_data = data
            poll_status.update(last_attempt=attempted, last_success=data["timestamp"], last_error=None, backend=data["backend"])
        if stale_ids:
            prune_stale_containers(stale_ids)
        return True
    except Exception as error:
        # Keep the worker alive; do not log daemon payloads or command output.
        message = "Docker access failed. Check socket path, permissions and daemon availability."
        print(f"{message} ({type(error).__name__})", file=sys.stderr)
        with cache_lock:
            poll_status.update(last_attempt=attempted, last_error=message)
        return False
    finally:
        elapsed = (time.monotonic() - started) * 1000
        with cache_lock:
            poll_durations.append(elapsed)
            poll_status["poll_timing"] = {"last_ms": elapsed, "average_ms": sum(poll_durations) / len(poll_durations)}
            poll_status["process"] = process_metrics()


def process_metrics():
    """Process CPU as one-core percent and resident memory, without another subprocess."""
    global _process_previous
    wall, cpu = time.monotonic(), time.process_time()
    prev_wall, prev_cpu = _process_previous
    _process_previous = (wall, cpu)
    try:
        pages = int(Path("/proc/self/statm").read_text().split()[1])
        ram = pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        ram = None
    return {"cpu_pct": max(0, (cpu - prev_cpu) / max(.001, wall - prev_wall) * 100), "ram_bytes": ram}


def diagnostics_payload(data, status, stale, points):
    system = data.get("system", {})
    gpu = system.get("gpu", {})
    devices = gpu.get("devices", [])
    measurements = {}
    for name, key, reason, hint in (
        ("CPU", "host_cpu_pct", "CPU counters unavailable or warming up.", "Check DOCKPIT_PROC_DIR/stat is readable; wait for two samples."),
        ("RAM", "mem_pct", "Host memory counters unavailable.", "Mount host /proc read-only and check DOCKPIT_PROC_DIR/meminfo."),
        ("Storage", "root_pct", "Root filesystem usage unavailable.", "Check the host root mount and DOCKPIT_ROOT_DIR permissions."),
    ):
        ok = system.get(key) is not None
        measurements[name] = {"ok": ok, "reason": "Measured." if ok else reason, "hint": "" if ok else hint}
    gpu_ok = gpu.get("utilization_pct") is not None
    gpu_reason = "Measured." if gpu_ok else ((", ".join(d.get("name", "GPU") for d in devices) + " detected, no usage metrics.") if devices else "No GPU detected.")
    gpu_hint = "" if gpu_ok else ("/dev/dri is not mounted. Mount it to expose GPU device counters." if devices and not os.path.exists("/dev/dri") and any(d.get("vendor") in ("Intel", "AMD") for d in devices) else "Check GPU device mounts and driver metric support." if devices else "If a GPU is expected, check device mounts and driver visibility.")
    measurements["GPU"] = {"ok": gpu_ok, "reason": gpu_reason, "hint": gpu_hint}
    connected = bool(data.get("timestamp")) and not status.get("last_error")
    host_timestamp = points[-1]["timestamp"] if points else None
    host_fresh = host_timestamp is not None and time.time() - host_timestamp <= 5
    freshness = {"ok": not stale and host_fresh,
                 "reason": "Measurements are current." if not stale and host_fresh else "Docker measurements are stale." if stale else "Host sampler has no recent data.",
                 "hint": "Check Docker daemon access and the poll interval." if stale else "Check host /proc mounts and restart Dockpit if the sampler has stopped." if not host_fresh else ""}
    return {"version": __version__, "poll_interval": POLL_INTERVAL, "stale": stale,
            "socket_exists": os.path.exists(DOCKER_SOCKET), "socket_accessible": os.access(DOCKER_SOCKET, os.R_OK | os.W_OK),
            "docker": {"ok": connected, "reason": "Connected." if connected else "Docker connection unavailable.", "hint": "" if connected else "Check daemon availability, socket mount and socket group permissions."},
            "measurements": measurements, "freshness": freshness, "host_last_sample": host_timestamp,
            "hidden_containers": data.get("hidden_containers", 0), "total_containers": data.get("inventory_total", data.get("total_containers", 0)),
            "history": {"size": len(points), "capacity": history.capacity},
            "poll_timing": status.get("poll_timing", {"last_ms": None, "average_ms": None}),
            "process": status.get("process", {"cpu_pct": None, "ram_bytes": None}),
            "last_error_hint": "Check Docker daemon, socket mount and group permissions." if status.get("last_error") else "",
            **status}


def sample_host_once():
    global host_sample
    now = time.time()
    sample = host_sampler.read(PROC_DIR, now)
    with cache_lock:
        gpu = cached_data.get("system", {}).get("gpu") if isinstance(cached_data, dict) else None
        if isinstance(gpu, dict):
            if gpu.get("utilization_pct") is not None:
                sample["host_gpu"] = gpu.get("utilization_pct")
            if gpu.get("memory_used_bytes") is not None:
                sample["host_vram"] = gpu.get("memory_used_bytes")
        host_sample = sample
        history.append(sample)
        container_history.tracker.record_host(cached_data.get("system") if isinstance(cached_data, dict) else None, now, host_sample=sample)


def background_host_sampler():
    # Fixed cadence independent of the (potentially slow) Docker stats collection.
    deadline = time.monotonic()
    while not stop_event.is_set():
        sample_host_once()
        deadline += 1
        if deadline < time.monotonic():
            deadline = time.monotonic() + 1
        if stop_event.wait(max(0, deadline - time.monotonic())):
            break


def background_poller():
    while not stop_event.wait(POLL_INTERVAL):
        poll_once()


STATIC_DIR = Path(__file__).with_name("static")
HTML_PAGE = (STATIC_DIR / "index.html").read_text(encoding="utf-8")



def docker_api_inspect(name):
    if os.path.exists(DOCKER_SOCKET):
        return docker_json(f"/containers/{name}/json", 4 * 1024 * 1024)
    result = subprocess.run(["docker", "inspect", name], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True, timeout=8)
    items = json.loads(result.stdout)
    return items[0] if items else None


def cli_logs(name, tail, timestamps=False):
    args = ["docker", "logs", "--tail", str(tail)]
    if timestamps:
        args.append("--timestamps")
    args.append(name)
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
        chunks, size = [], 0
        deadline = time.monotonic() + 10
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while size < MAX_LOG_BYTES:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise TimeoutError("Log request timed out")
                    chunk = os.read(proc.stdout.fileno(), min(65536, MAX_LOG_BYTES - size))
                    if not chunk:
                        proc.wait(timeout=max(0.1, deadline - time.monotonic()))
                        if proc.returncode:
                            raise RuntimeError("Logs could not be retrieved")
                        break
                    chunks.append(chunk)
                    size += len(chunk)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        return b"".join(chunks).decode("utf-8", errors="replace")


def docker_api_logs(name, tail=100, timestamps=False):
    if not os.path.exists(DOCKER_SOCKET):
        return cli_logs(name, tail, timestamps)
    tty = bool((docker_api_inspect(name) or {}).get("Config", {}).get("Tty"))
    with closing(UnixHTTPConnection(timeout=8)) as conn:
        conn.request("GET", f"/containers/{name}/logs?stdout=1&stderr=1&tail={tail}&timestamps={int(timestamps)}")
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError("Logs could not be retrieved")
        if tty:
            return response.read(MAX_LOG_BYTES).decode("utf-8", errors="replace")
        chunks, size, frames = [], 0, 0
        deadline = time.monotonic() + 10
        while size < MAX_LOG_BYTES and frames < 8192:
            if time.monotonic() >= deadline:
                raise TimeoutError("Log request timed out")
            header = response.read(8)
            if not header:
                break
            if len(header) != 8 or header[0] not in (0, 1, 2) or header[1:4] != b"\0\0\0":
                raise RuntimeError("Malformed Docker log stream")
            length = int.from_bytes(header[4:], "big")
            payload = response.read(min(length, MAX_LOG_BYTES - size))
            chunks.append(payload)
            size += len(payload)
            frames += 1
            if len(payload) < length:
                break
        return b"".join(chunks).decode("utf-8", errors="replace")


class DockerCockpitHandler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, format, *args):
        pass

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def send_body(self, body, content_type, code=200):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # Expected when a hidden tab aborts an in-flight request.

    def send_json(self, data, code=200):
        self.send_body(json.dumps(data).encode("utf-8"), "application/json; charset=utf-8", code)

    def do_HEAD(self):
        self.do_GET()

    def known_container(self, name):
        if not name or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", name):
            return False
        with cache_lock:
            return any(name in (c.get("name"), c.get("id"), c.get("full_id")) for stack in cached_data.get("stacks", {}).values() for c in stack.get("containers", []))

    def do_GET(self):
        limited = urlparse(self.path).path in ("/api/inspect", "/api/logs")
        if limited and not api_slots.acquire(blocking=False):
            self.send_json({"error": "Too many concurrent Docker requests"}, 429)
            return
        try:
            self.handle_get()
        finally:
            if limited:
                api_slots.release()

    def handle_get(self):
        parsed = urlparse(self.path)
        path, params = parsed.path, parse_qs(parsed.query)
        if path in ("/", "/index.html"):
            self.send_body((STATIC_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
            return
        if path == "/favicon.ico":
            target = STATIC_DIR / "favicon.ico"
            if target.is_file():
                self.send_body(target.read_bytes(), "image/x-icon")
                return
        if path.startswith("/static/"):
            target = (STATIC_DIR / path[len("/static/"):]).resolve()
            types = {
                ".js": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".woff2": "font/woff2",
                ".svg": "image/svg+xml",
                ".png": "image/png",
                ".ico": "image/x-icon",
            }
            if STATIC_DIR.resolve() not in target.parents or not target.is_file() or target.suffix not in types:
                self.send_json({"error": "Not found"}, 404)
                return
            self.send_body(target.read_bytes(), types[target.suffix])
            return
        if path in ("/healthz", "/readyz", "/api/diagnostics", "/api/history", "/api/history/container", "/api/history/stack", "/api/history/top", "/api/stats", "/api/stats/top"):
            with cache_lock:
                data = dict(cached_data)
                status = dict(poll_status)
                points = history.points(time.time()) if path in ("/api/history", "/api/diagnostics") else []
                sampled_host = dict(host_sample)
            timestamp = data.get("timestamp", 0)
            stale = not timestamp or time.time() - timestamp > STALE_AFTER
            if path == "/healthz":
                self.send_json({"status": "ok", "version": __version__})
            elif path == "/readyz":
                self.send_json({"ready": not stale, "stale": stale}, 503 if stale else 200)
            elif path in ("/api/stats/top", "/api/history/top"):
                try:
                    range_param = params.get("range", ["3600"])[0]
                    range_sec = 0 if range_param.lower() in ("0", "all") else max(0, int(range_param))
                    sort_by = params.get("sort", ["cpu"])[0].lower()
                    group_by = params.get("group_by", ["container"])[0].lower()
                    if group_by not in ("container", "stack"):
                        raise ValueError()
                    limit = min(200, max(1, int(params.get("limit", ["50"])[0])))
                except (ValueError, TypeError):
                    self.send_json({"error": "Invalid range or sort parameters"}, 400)
                    return
                with cache_lock:
                    res = container_history.get_top_resources(range_seconds=range_sec, sort_by=sort_by, limit=limit, now=time.time(), group_by=group_by)
                self.send_json(res)
            elif path == "/api/history/container" or (path == "/api/history" and "container" in params):
                name = params.get("name", [params.get("container", [""])[0]])[0]
                try:
                    since = float(params.get("since", ["0"])[0])
                    range_sec = int(params.get("range", ["3600"])[0])
                    if not 0 <= since <= time.time() + 60 or not 0 < range_sec <= 35 * 86400:
                        raise ValueError()
                except ValueError:
                    self.send_json({"error": "Invalid history cursor or range"}, 400)
                    return
                with cache_lock:
                    host_mem_total = sampled_host.get("mem_total_bytes") or data.get("system", {}).get("mem_total_bytes") or 0
                    res = container_history.get_container_history(name, time.time(), range_sec, since)
                    if res is None:
                        target = (name or "").strip().lstrip("/").lower()
                        known_c = None
                        for stack in data.get("stacks", {}).values():
                            for c in stack.get("containers", []):
                                c_name = (c.get("name") or "").strip().lstrip("/").lower()
                                c_id = (c.get("id") or "").strip().lower()
                                c_fid = (c.get("full_id") or "").strip().lower()
                                c_disp = (c.get("display_name") or "").strip().lower()
                                if target in (c_name, c_id, c_fid, c_disp) or (c_fid and c_fid.startswith(target)):
                                    known_c = c
                                    break
                            if known_c:
                                break
                        if known_c:
                            res = {
                                "key": known_c.get("name"),
                                "name": known_c.get("name"),
                                "stack": known_c.get("stack", "Standalone"),
                                "mem_limit_bytes": known_c.get("mem_limit_bytes", 0),
                                "retention_seconds": max(3600, range_sec),
                                "points": [],
                                "cursor": since,
                                "reset": False,
                            }
                if res is None:
                    self.send_json({"error": "Container not found", "points": [], "cursor": 0}, 404)
                else:
                    res["capacity"] = {
                        "cpu_threads": data.get("system", {}).get("cpus") or os.cpu_count() or 1,
                        "memory_bytes": host_mem_total or None,
                        "mem_limit_bytes": res.get("mem_limit_bytes") or None,
                        "has_custom_limit": bool(res.get("mem_limit_bytes") and host_mem_total and res.get("mem_limit_bytes") < host_mem_total),
                    }
                    self.send_json(res)
            elif path == "/api/history/stack" or (path == "/api/history" and "stack" in params):
                name = params.get("name", [params.get("stack", [""])[0]])[0]
                container_names = [c.strip() for c in params.get("containers", [""])[0].split(",") if c.strip()]
                try:
                    since = float(params.get("since", ["0"])[0])
                    range_sec = int(params.get("range", ["3600"])[0])
                    if not 0 <= since <= time.time() + 60 or not 0 < range_sec <= 35 * 86400:
                        raise ValueError()
                except ValueError:
                    self.send_json({"error": "Invalid history cursor or range"}, 400)
                    return
                with cache_lock:
                    host_mem_total = sampled_host.get("mem_total_bytes") or data.get("system", {}).get("mem_total_bytes") or 0
                    res = container_history.get_stack_history(name, time.time(), range_sec, since, container_names=container_names)
                    if res is None:
                        target_name = (name or "").strip().lower()
                        target_stripped = target_name.removeprefix("image: ").strip()
                        known_stack = None
                        for s_name, s_data in data.get("stacks", {}).items():
                            sn = s_name.strip().lower()
                            if sn == target_name or sn == target_stripped:
                                known_stack = s_data
                                break
                        if not known_stack and container_names:
                            known_c = [c.get("name") for stack in data.get("stacks", {}).values() for c in stack.get("containers", []) if c.get("name") in container_names]
                            if known_c:
                                known_stack = {"name": name, "containers": [{"name": cn} for cn in known_c]}
                        if known_stack is not None:
                            c_names = [c.get("name") for c in known_stack.get("containers", []) if c.get("name")]
                            res = {
                                "stack": name,
                                "containers": c_names,
                                "retention_seconds": max(3600, range_sec),
                                "points": [],
                                "cursor": since,
                                "reset": False,
                            }
                if res is None:
                    self.send_json({"error": "Stack not found", "points": [], "cursor": 0}, 404)
                else:
                    res["capacity"] = {
                        "cpu_threads": data.get("system", {}).get("cpus") or os.cpu_count() or 1,
                        "memory_bytes": host_mem_total or None,
                    }
                    self.send_json(res)
            elif path == "/api/history":
                try:
                    since = float(params.get("since", ["0"])[0])
                    range_sec = int(params.get("range", ["3600"])[0])
                    if not 0 <= since <= time.time() + 60 or not 0 < range_sec <= 35 * 86400:
                        raise ValueError()
                except ValueError:
                    self.send_json({"error": "Invalid history cursor"}, 400)
                    return
                if range_sec > 3600:
                    db_points = container_history.tracker.get_host_history_series(time.time(), range_seconds=range_sec)
                    if db_points:
                        filtered = [p for p in db_points if p["timestamp"] > since]
                        self.send_json({
                            "retention_seconds": range_sec,
                            "points": filtered,
                            "reset": False,
                            "cursor": filtered[-1]["timestamp"] if filtered else since,
                            "source": "sqlite",
                            "capacity": {
                                "cpu_threads": data.get("system", {}).get("cpus") or os.cpu_count() or 1,
                                "memory_bytes": sampled_host.get("mem_total_bytes") or data.get("system", {}).get("mem_total_bytes") or None,
                            },
                        })
                        return
                # A restart can put the client's cursor ahead of the new history.
                reset = bool(points and since > points[-1]["timestamp"])
                self.send_json({"retention_seconds": 3600, "points": [p for p in points if reset or p["timestamp"] > since],
                                "reset": reset, "cursor": points[-1]["timestamp"] if points else 0,
                                "capacity": {"cpu_threads": data.get("system", {}).get("cpus") or os.cpu_count() or 1,
                                             "memory_bytes": sampled_host.get("mem_total_bytes") or data.get("system", {}).get("mem_total_bytes") or None}})
            elif path == "/api/diagnostics":
                diagnostic_data = {**data, "system": {**data.get("system", {}), **({"host_cpu_pct": sampled_host.get("host_cpu"), "mem_pct": sampled_host.get("host_memory")} if sampled_host else {})}}
                self.send_json(diagnostics_payload(diagnostic_data, status, stale, points))
            else:
                if sampled_host:
                    system = dict(data.get("system", {}))
                    system.update(host_cpu_pct=sampled_host.get("host_cpu"), mem_pct=sampled_host.get("host_memory"))
                    data["system"] = system
                data.update(stale=stale, stale_after=STALE_AFTER, poll_interval=POLL_INTERVAL, last_error=status.get("last_error"))
                self.send_json(data, 200 if timestamp else 503)
            return
        if path in ("/api/inspect", "/api/logs"):
            name = params.get("name", [None])[0]
            if not self.known_container(name):
                self.send_json({"error": "Unknown or missing container name"}, 400)
                return
            if path == "/api/logs":
                try:
                    tail = min(500, max(1, int(params.get("tail", ["100"])[0])))
                except ValueError:
                    self.send_json({"error": "Invalid tail line count"}, 400)
                    return
                try:
                    output = docker_api_logs(name, tail, params.get("timestamps", ["0"])[0] == "1")
                    self.send_body(output.encode("utf-8")[:MAX_LOG_BYTES], "text/plain; charset=utf-8")
                except Exception:
                    self.send_json({"error": "Container logs could not be retrieved"}, 502)
                return
            try:
                item = docker_api_inspect(name)
                if not item:
                    self.send_json({"error": "Container not found"}, 404)
                    return
                state = item.get("State", {})
                health = state.get("Health", {})
                self.send_json({
                    "Name": item.get("Name"),
                    "State": {key: state.get(key) for key in ("Status", "OOMKilled", "StartedAt", "FinishedAt", "ExitCode", "Pid")},
                    "Health": {"Status": health.get("Status"), "FailingStreak": health.get("FailingStreak", 0)},
                    "RestartCount": item.get("RestartCount", 0),
                    "Resources": {key: item.get("HostConfig", {}).get(key) for key in ("Memory", "NanoCpus", "CpuQuota", "CpuPeriod", "PidsLimit", "ShmSize", "RestartPolicy")},
                    "Mounts": item.get("Mounts", []),
                    "NetworkSettings": item.get("NetworkSettings", {}),
                })
            except Exception:
                self.send_json({"error": "Container inspection failed"}, 502)
            return
        self.send_json({"error": "Not found"}, 404)


def main():
    print(f"Starting Dockpit {__version__}")
    stop_event.clear()
    sampler = threading.Thread(target=background_host_sampler, daemon=True)
    sampler.start()
    poll_once()
    poller = threading.Thread(target=background_poller, daemon=True)
    poller.start()
    server = ThreadingHTTPServer((HOST, PORT), DockerCockpitHandler)
    print(f"Dashboard running at http://{HOST}:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.server_close()
        poller.join(timeout=1)
        sampler.join(timeout=1)


if __name__ == "__main__":
    main()
