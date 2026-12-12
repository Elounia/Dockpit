"""Fixed-memory host history and SQLite rollups; independent of Docker collection and HTTP clients."""
import math
import os
import sqlite3
import threading
import time
from array import array
from collections import deque
from contextlib import closing
from pathlib import Path


def format_bytes(bytes_val):
    if not bytes_val or bytes_val <= 0 or not math.isfinite(bytes_val):
        return "0 B"
    units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]
    i = min(len(units) - 1, int(math.floor(math.log(max(1, bytes_val), 1024))))
    return f"{bytes_val / (1024 ** i):.1f} {units[i]}"


def format_duration(seconds):
    if not seconds or seconds <= 0:
        return "0s"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    hours = seconds // 3600
    mins = (seconds % 3600) // 60
    if hours < 24:
        return f"{hours}h {mins}m" if mins else f"{hours}h"
    days = hours // 24
    rem_hours = hours % 24
    return f"{days}d {rem_hours}h" if rem_hours else f"{days}d"


def get_hidden_prefixes():
    raw = os.environ.get("DOCKPIT_HIDE_PREFIXES", "")
    return tuple(p.strip() for p in raw.split(",") if p.strip())


def is_hidden_name(name):
    clean = (name or "").lstrip("/")
    if not clean:
        return False
    return any(clean.startswith(prefix) for prefix in get_hidden_prefixes())


def get_default_stats_db_path():
    env_path = os.environ.get("DOCKPIT_STATS_DB")
    if env_path:
        return env_path
    home = os.environ.get("HOME")
    if home:
        try:
            dot_dir = Path(home) / ".dockpit"
            dot_dir.mkdir(parents=True, exist_ok=True)
            test_file = dot_dir / ".test_write"
            test_file.touch()
            test_file.unlink()
            return str(dot_dir / "stats.db")
        except Exception:
            pass
    try:
        tmp_db = Path("/tmp/dockpit_stats.db")
        tmp_db.touch()
        return str(tmp_db)
    except Exception:
        return ":memory:"


class HostSampler:
    def __init__(self):
        self.previous = None

    def read(self, proc_dir, timestamp):
        cpu = None
        try:
            with (Path(proc_dir) / 'stat').open() as source:
                fields = [int(value) for value in source.readline().split()[1:9]]
            total, idle = sum(fields), fields[3] + fields[4]
            if self.previous:
                elapsed = total - self.previous[0]
                if elapsed > 0:
                    cpu = max(0, min(100, 100 * (1 - (idle - self.previous[1]) / elapsed)))
            self.previous = total, idle
        except (OSError, ValueError, IndexError):
            self.previous = None
        memory = {}
        try:
            with (Path(proc_dir) / 'meminfo').open() as source:
                for line in source:
                    if line.startswith(('MemTotal:', 'MemAvailable:')):
                        key, value, *_ = line.split()
                        memory[key.rstrip(':')] = int(value) * 1024
        except (OSError, ValueError):
            pass
        total, available = memory.get('MemTotal', 0), memory.get('MemAvailable')
        pct = max(0, min(100, (total - available) / total * 100)) if total and available is not None else None
        return {'timestamp': timestamp, 'host_cpu': cpu, 'host_memory': pct,
                'mem_total_bytes': total, 'mem_available_bytes': available}


class TieredHistory:
    """300 one-second points and 330 ten-second aggregates; missing values stay missing."""
    capacity = 630

    def __init__(self):
        self.recent = deque(maxlen=300)
        self.coarse = deque(maxlen=330)

    def append(self, sample):
        point = {key: sample.get(key) for key in ('timestamp', 'host_cpu', 'host_memory', 'host_gpu', 'host_vram')}
        timestamp = point['timestamp']
        if self.recent and timestamp <= self.recent[-1]['timestamp']:
            return
        while self.recent and (self.recent[0]['timestamp'] <= timestamp - 300 or len(self.recent) == 300):
            old = self.recent.popleft()
            bucket = math.floor(old['timestamp'] / 10) * 10
            if not self.coarse or self.coarse[-1]['timestamp'] != bucket:
                self.coarse.append({'timestamp': bucket, 'sums': [0., 0., 0., 0.], 'counts': [0, 0, 0, 0]})
            aggregate = self.coarse[-1]
            for i, key in enumerate(('host_cpu', 'host_memory', 'host_gpu', 'host_vram')):
                if old[key] is not None:
                    aggregate['sums'][i] += old[key]
                    aggregate['counts'][i] += 1
        self.recent.append(point)
        while self.coarse and self.coarse[0]['timestamp'] < timestamp - 3600:
            self.coarse.popleft()

    def points(self, now, since=0):
        result = []
        for item in self.coarse:
            if max(now - 3600, since) < item['timestamp'] <= now - 300:
                result.append({'timestamp': item['timestamp'], 'counts': list(item['counts'][:2]), **{
                    key: item['sums'][i] / item['counts'][i] if item['counts'][i] else None
                    for i, key in enumerate(('host_cpu', 'host_memory', 'host_gpu', 'host_vram'))}})
        result.extend(dict(point) for point in self.recent if point['timestamp'] > max(now - 3600, since))
        return result

    def __len__(self):
        return len(self.recent) + len(self.coarse)

    def extend(self, samples):
        for sample in samples:
            self.append(sample)

    def clear(self):
        self.recent.clear()
        self.coarse.clear()


class ContainerSeries:
    RECENT_CAP = 300
    COARSE_CAP = 180

    def __init__(self, key, name, stack, service="", compose_project="", container_id="", full_id="", mem_limit_bytes=0, base_time=0.0):
        self.key = key
        self.name = name
        self.stack = stack
        self.service = service
        self.compose_project = compose_project
        self.container_id = container_id
        self.full_id = full_id
        self.mem_limit_bytes = int(mem_limit_bytes or 0)
        self.base_time = base_time or time.time()
        self.last_seen = 0.0

        self.r_time = array('f', [0.0] * self.RECENT_CAP)
        self.r_cpu = array('f', [-1.0] * self.RECENT_CAP)
        self.r_ram = array('f', [-1.0] * self.RECENT_CAP)
        self.r_gpu = array('f', [-1.0] * self.RECENT_CAP)
        self.r_vram = array('f', [-1.0] * self.RECENT_CAP)
        self.r_head = 0
        self.r_count = 0

        self.c_time = array('f', [0.0] * self.COARSE_CAP)
        self.c_cpu = array('f', [-1.0] * self.COARSE_CAP)
        self.c_ram = array('f', [-1.0] * self.COARSE_CAP)
        self.c_gpu = array('f', [-1.0] * self.COARSE_CAP)
        self.c_vram = array('f', [-1.0] * self.COARSE_CAP)
        self.c_head = 0
        self.c_count = 0

        self.cur_bucket = None
        self.cur_cpu_sum = 0.0
        self.cur_ram_sum = 0.0
        self.cur_samples = 0
        self.cur_gpu_sum = 0.0
        self.cur_gpu_samples = 0
        self.cur_vram_sum = 0.0
        self.cur_vram_samples = 0

    def append(self, timestamp, cpu, ram_bytes, mem_limit_bytes=0, gpu=None, vram_bytes=None):
        self.last_seen = timestamp
        if mem_limit_bytes:
            self.mem_limit_bytes = int(mem_limit_bytes)

        t_offset = timestamp - self.base_time
        self.r_time[self.r_head] = float(t_offset)
        self.r_cpu[self.r_head] = float(cpu) if cpu is not None and cpu >= 0 else -1.0
        self.r_ram[self.r_head] = float(ram_bytes) if ram_bytes is not None and ram_bytes >= 0 else -1.0
        self.r_gpu[self.r_head] = float(gpu) if gpu is not None and gpu >= 0 else -1.0
        self.r_vram[self.r_head] = float(vram_bytes) if vram_bytes is not None and vram_bytes >= 0 else -1.0
        self.r_head = (self.r_head + 1) % self.RECENT_CAP
        if self.r_count < self.RECENT_CAP:
            self.r_count += 1

        bucket = math.floor(timestamp / 20.0) * 20.0
        if self.cur_bucket is None:
            self.cur_bucket = bucket
            self.cur_cpu_sum = float(cpu) if cpu is not None and cpu >= 0 else 0.0
            self.cur_ram_sum = float(ram_bytes) if ram_bytes is not None and ram_bytes >= 0 else 0.0
            self.cur_samples = 1 if cpu is not None and cpu >= 0 else 0
            self.cur_gpu_sum = float(gpu) if gpu is not None and gpu >= 0 else 0.0
            self.cur_gpu_samples = 1 if gpu is not None and gpu >= 0 else 0
            self.cur_vram_sum = float(vram_bytes) if vram_bytes is not None and vram_bytes >= 0 else 0.0
            self.cur_vram_samples = 1 if vram_bytes is not None and vram_bytes >= 0 else 0
        elif bucket == self.cur_bucket:
            if cpu is not None and cpu >= 0:
                self.cur_cpu_sum += float(cpu)
                self.cur_ram_sum += float(ram_bytes or 0)
                self.cur_samples += 1
            if gpu is not None and gpu >= 0:
                self.cur_gpu_sum += float(gpu)
                self.cur_gpu_samples += 1
            if vram_bytes is not None and vram_bytes >= 0:
                self.cur_vram_sum += float(vram_bytes)
                self.cur_vram_samples += 1
        else:
            if self.cur_samples > 0:
                self.c_time[self.c_head] = float(self.cur_bucket - self.base_time)
                self.c_cpu[self.c_head] = float(self.cur_cpu_sum / self.cur_samples)
                self.c_ram[self.c_head] = float(self.cur_ram_sum / self.cur_samples)
                self.c_gpu[self.c_head] = float(self.cur_gpu_sum / self.cur_gpu_samples) if self.cur_gpu_samples else -1.0
                self.c_vram[self.c_head] = float(self.cur_vram_sum / self.cur_vram_samples) if self.cur_vram_samples else -1.0
                self.c_head = (self.c_head + 1) % self.COARSE_CAP
                if self.c_count < self.COARSE_CAP:
                    self.c_count += 1
            self.cur_bucket = bucket
            self.cur_cpu_sum = float(cpu) if cpu is not None and cpu >= 0 else 0.0
            self.cur_ram_sum = float(ram_bytes) if ram_bytes is not None and ram_bytes >= 0 else 0.0
            self.cur_samples = 1 if cpu is not None and cpu >= 0 else 0
            self.cur_gpu_sum = float(gpu) if gpu is not None and gpu >= 0 else 0.0
            self.cur_gpu_samples = 1 if gpu is not None and gpu >= 0 else 0
            self.cur_vram_sum = float(vram_bytes) if vram_bytes is not None and vram_bytes >= 0 else 0.0
            self.cur_vram_samples = 1 if vram_bytes is not None and vram_bytes >= 0 else 0

    def get_points(self, now, range_seconds=3600, since=0.0):
        cutoff = max(now - range_seconds, since)
        recent_cutoff = now - 300.0
        points = []

        if self.c_count > 0:
            start_idx = (self.c_head - self.c_count) % self.COARSE_CAP
            for i in range(self.c_count):
                idx = (start_idx + i) % self.COARSE_CAP
                t = self.base_time + self.c_time[idx]
                if cutoff < t <= recent_cutoff:
                    cpu_val = self.c_cpu[idx]
                    ram_val = self.c_ram[idx]
                    gpu_val = self.c_gpu[idx]
                    vram_val = self.c_vram[idx]
                    points.append({
                        'timestamp': round(float(t), 2),
                        'cpu': round(float(cpu_val), 2) if cpu_val >= 0 else None,
                        'memory': round(float(ram_val)) if ram_val >= 0 else None,
                        'gpu': round(float(gpu_val), 2) if gpu_val >= 0 else None,
                        'vram': round(float(vram_val)) if vram_val >= 0 else None,
                    })

        if self.r_count > 0:
            start_idx = (self.r_head - self.r_count) % self.RECENT_CAP
            for i in range(self.r_count):
                idx = (start_idx + i) % self.RECENT_CAP
                t = self.base_time + self.r_time[idx]
                if t > cutoff and (t > recent_cutoff or not points):
                    cpu_val = self.r_cpu[idx]
                    ram_val = self.r_ram[idx]
                    gpu_val = self.r_gpu[idx]
                    vram_val = self.r_vram[idx]
                    points.append({
                        'timestamp': round(float(t), 2),
                        'cpu': round(float(cpu_val), 2) if cpu_val >= 0 else None,
                        'memory': round(float(ram_val)) if ram_val >= 0 else None,
                        'gpu': round(float(gpu_val), 2) if gpu_val >= 0 else None,
                        'vram': round(float(vram_val)) if vram_val >= 0 else None,
                    })
        return points


class ResourceUsageTracker:
    """Persistent and in-memory long-term resource tracking for host, stacks, and containers."""
    BUCKET_SECONDS = 300  # 5-minute aggregation buckets

    def __init__(self, db_path=None):
        self.db_path = db_path if db_path is not None else get_default_stats_db_path()
        self.lock = threading.Lock()
        self._mem_conn = None
        if self.db_path == ":memory:":
            self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.active_bucket = None
        self.current_aggregates = {}  # (bucket_ts, key) -> dict
        self.host_aggregates = {}     # bucket_ts -> dict
        self.active_containers = {}   # container_key -> canonical running metadata
        self.known_keys = set()
        self.last_flush = time.time()
        self._init_db()

    def _execute(self, callback):
        """Execute a callback with a connection and ensure it is committed and closed if disk-based."""
        if self._mem_conn is not None:
            with self._mem_conn:
                return callback(self._mem_conn)
        conn = sqlite3.connect(self.db_path, timeout=5)
        try:
            with conn:
                return callback(conn)
        finally:
            conn.close()

    @staticmethod
    def _ensure_columns(conn, table_name, columns):
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}
        for col_name, col_def in columns:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}")

    def _init_db(self):
        try:
            def init_tables(conn):
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS container_rollups (
                        bucket_timestamp INTEGER NOT NULL,
                        container_key TEXT NOT NULL,
                        container_name TEXT NOT NULL,
                        stack TEXT NOT NULL,
                        service TEXT NOT NULL,
                        image TEXT DEFAULT '',
                        cpu_sum REAL NOT NULL,
                        cpu_max REAL NOT NULL,
                        cpu_count INTEGER NOT NULL,
                        mem_sum REAL NOT NULL,
                        mem_max REAL NOT NULL,
                        mem_limit INTEGER NOT NULL,
                        mem_count INTEGER NOT NULL,
                        gpu_sum REAL NOT NULL DEFAULT 0,
                        gpu_max REAL NOT NULL DEFAULT 0,
                        gpu_count INTEGER NOT NULL DEFAULT 0,
                        vram_sum REAL NOT NULL DEFAULT 0,
                        vram_max REAL NOT NULL DEFAULT 0,
                        vram_count INTEGER NOT NULL DEFAULT 0,
                        last_state TEXT DEFAULT 'running',
                        last_seen REAL NOT NULL,
                        PRIMARY KEY (bucket_timestamp, container_key)
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_rollups_time ON container_rollups(bucket_timestamp)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_rollups_key ON container_rollups(container_key)")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS host_rollups (
                        bucket_timestamp INTEGER PRIMARY KEY,
                        cpu_sum REAL NOT NULL,
                        cpu_max REAL NOT NULL DEFAULT 0,
                        cpu_count INTEGER NOT NULL,
                        mem_sum REAL NOT NULL,
                        mem_max REAL NOT NULL DEFAULT 0,
                        mem_count INTEGER NOT NULL,
                        gpu_sum REAL NOT NULL DEFAULT 0,
                        gpu_max REAL NOT NULL DEFAULT 0,
                        gpu_count INTEGER NOT NULL DEFAULT 0,
                        vram_sum REAL NOT NULL DEFAULT 0,
                        vram_max REAL NOT NULL DEFAULT 0,
                        vram_count INTEGER NOT NULL DEFAULT 0
                    )
                """)
                self._ensure_columns(conn, "container_rollups", [
                    ("gpu_sum", "REAL NOT NULL DEFAULT 0"),
                    ("gpu_max", "REAL NOT NULL DEFAULT 0"),
                    ("gpu_count", "INTEGER NOT NULL DEFAULT 0"),
                    ("vram_sum", "REAL NOT NULL DEFAULT 0"),
                    ("vram_max", "REAL NOT NULL DEFAULT 0"),
                    ("vram_count", "INTEGER NOT NULL DEFAULT 0"),
                ])
                self._ensure_columns(conn, "host_rollups", [
                    ("cpu_max", "REAL NOT NULL DEFAULT 0"),
                    ("mem_max", "REAL NOT NULL DEFAULT 0"),
                    ("gpu_sum", "REAL NOT NULL DEFAULT 0"),
                    ("gpu_max", "REAL NOT NULL DEFAULT 0"),
                    ("gpu_count", "INTEGER NOT NULL DEFAULT 0"),
                    ("vram_sum", "REAL NOT NULL DEFAULT 0"),
                    ("vram_max", "REAL NOT NULL DEFAULT 0"),
                    ("vram_count", "INTEGER NOT NULL DEFAULT 0"),
                ])
            self._execute(init_tables)
        except Exception:
            self.db_path = ":memory:"
            if self._mem_conn is None:
                self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
            try:
                self._execute(init_tables)
            except Exception:
                pass

    def record_host(self, system, timestamp, host_sample=None):
        if not system and not host_sample:
            return
        system = system or {}
        host_sample = host_sample or {}
        cpu = host_sample.get("host_cpu")
        if cpu is None:
            cpu = system.get("host_cpu_pct")
        mem = host_sample.get("host_memory")
        if mem is None:
            mem = system.get("mem_pct")
        gpu_info = system.get("gpu") or {}
        gpu = gpu_info.get("utilization_pct")
        vram = gpu_info.get("memory_used_bytes")
        if cpu is None and mem is None and gpu is None and vram is None:
            return

        bucket = int(math.floor(timestamp / self.BUCKET_SECONDS) * self.BUCKET_SECONDS)
        with self.lock:
            if bucket not in self.host_aggregates:
                self.host_aggregates[bucket] = {
                    "bucket": bucket,
                    "cpu_sum": 0.0, "cpu_max": 0.0, "cpu_count": 0,
                    "mem_sum": 0.0, "mem_max": 0.0, "mem_count": 0,
                    "gpu_sum": 0.0, "gpu_max": 0.0, "gpu_count": 0,
                    "vram_sum": 0.0, "vram_max": 0.0, "vram_count": 0,
                }
            agg = self.host_aggregates[bucket]
            if cpu is not None and math.isfinite(cpu) and cpu >= 0:
                val = float(cpu)
                agg["cpu_sum"] += val
                agg["cpu_max"] = max(agg["cpu_max"], val)
                agg["cpu_count"] += 1
            if mem is not None and math.isfinite(mem) and mem >= 0:
                val = float(mem)
                agg["mem_sum"] += val
                agg["mem_max"] = max(agg["mem_max"], val)
                agg["mem_count"] += 1
            if gpu is not None and math.isfinite(gpu) and gpu >= 0:
                val = float(gpu)
                agg["gpu_sum"] += val
                agg["gpu_max"] = max(agg["gpu_max"], val)
                agg["gpu_count"] += 1
            if vram is not None and math.isfinite(vram) and vram >= 0:
                val = float(vram)
                agg["vram_sum"] += val
                agg["vram_max"] = max(agg["vram_max"], val)
                agg["vram_count"] += 1

    def record_rows(self, rows, timestamp):
        bucket = int(math.floor(timestamp / self.BUCKET_SECONDS) * self.BUCKET_SECONDS)
        with self.lock:
            if self.active_bucket is None:
                self.active_bucket = bucket
            elif bucket > self.active_bucket or (timestamp - self.last_flush >= 60.0):
                self._flush_locked(timestamp)
                self.active_bucket = bucket

            known_keys = set()
            active_containers = {}
            for row in rows:
                name = row.get("name")
                if not name:
                    continue
                clean_name = name.lstrip("/")
                if is_hidden_name(clean_name):
                    continue
                project = (row.get("compose_project") or "").strip()
                service = (row.get("service") or "").strip() or clean_name
                key = f"{project}/{service}" if project and service else f"standalone/{clean_name}"
                known_keys.add(key)

                state = row.get("state") or "running"
                if state != "running":
                    continue

                stack = row.get("stack", "Standalone")
                image = row.get("image", "")
                active_containers[key] = {
                    "name": clean_name,
                    "stack": stack,
                    "service": service,
                    "image": image,
                    "state": state,
                }

                cpu = row.get("cpu_perc")
                ram = row.get("mem_used_bytes")
                mem_limit = row.get("mem_limit_bytes") or 0
                gpu = row.get("gpu_perc")
                vram = row.get("gpu_memory_bytes")

                agg_key = (bucket, key)
                if agg_key not in self.current_aggregates:
                    self.current_aggregates[agg_key] = {
                        "bucket": bucket,
                        "key": key,
                        "name": clean_name,
                        "stack": stack,
                        "service": service,
                        "image": image,
                        "cpu_sum": 0.0,
                        "cpu_max": 0.0,
                        "cpu_count": 0,
                        "mem_sum": 0.0,
                        "mem_max": 0.0,
                        "mem_limit": int(mem_limit),
                        "mem_count": 0,
                        "gpu_sum": 0.0,
                        "gpu_max": 0.0,
                        "gpu_count": 0,
                        "vram_sum": 0.0,
                        "vram_max": 0.0,
                        "vram_count": 0,
                        "last_state": state,
                        "last_seen": timestamp,
                    }
                agg = self.current_aggregates[agg_key]
                agg["name"] = clean_name
                agg["stack"] = stack
                agg["service"] = service
                if cpu is not None and math.isfinite(cpu) and cpu >= 0:
                    agg["cpu_sum"] += float(cpu)
                    agg["cpu_max"] = max(agg["cpu_max"], float(cpu))
                    agg["cpu_count"] += 1
                if ram is not None and math.isfinite(ram) and ram >= 0:
                    agg["mem_sum"] += float(ram)
                    agg["mem_max"] = max(agg["mem_max"], float(ram))
                    agg["mem_count"] += 1
                if gpu is not None and math.isfinite(gpu) and gpu >= 0:
                    agg["gpu_sum"] += float(gpu)
                    agg["gpu_max"] = max(agg["gpu_max"], float(gpu))
                    agg["gpu_count"] += 1
                if vram is not None and math.isfinite(vram) and vram >= 0:
                    agg["vram_sum"] += float(vram)
                    agg["vram_max"] = max(agg["vram_max"], float(vram))
                    agg["vram_count"] += 1
                if mem_limit:
                    agg["mem_limit"] = max(agg["mem_limit"], int(mem_limit))
                agg["last_state"] = state
                agg["last_seen"] = timestamp

            self.known_keys = known_keys
            self.active_containers = active_containers

    def _cleanup_rollups_locked(self, conn, now, active_snapshot, known_snapshot):
        for prefix in get_hidden_prefixes():
            like_pat = f"standalone/{prefix}%"
            name_pat = f"{prefix}%"
            conn.execute("""
                DELETE FROM container_rollups
                WHERE container_key LIKE ?
                   OR (container_name LIKE ? AND container_key LIKE 'standalone/%')
            """, (like_pat, name_pat))
        for key, info in active_snapshot.items():
            conn.execute("""
                UPDATE container_rollups
                SET container_name = ?, stack = ?, service = ?, last_state = ?
                WHERE container_key = ?
                  AND (container_name != ? OR stack != ? OR service != ? OR last_state != ?)
            """, (
                info["name"], info["stack"], info["service"], info["state"],
                key,
                info["name"], info["stack"], info["service"], info["state"],
            ))
        if known_snapshot:
            latest_states = {}
            agg_rows = conn.execute("""
                SELECT container_key, MIN(bucket_timestamp), MAX(last_seen)
                FROM container_rollups
                GROUP BY container_key
            """).fetchall()
            for r_key, r_state in conn.execute("SELECT container_key, last_state FROM container_rollups ORDER BY last_seen ASC"):
                latest_states[r_key] = r_state
            stale_keys = [
                k for k, first_ts, last_ts in agg_rows
                if k not in known_snapshot and (
                    latest_states.get(k) != "running"
                    or (float(last_ts or 0) < float(now - 86400) and (float(last_ts or 0) - float(first_ts or 0)) < 3600)
                )
            ]
            for sk in stale_keys:
                conn.execute("DELETE FROM container_rollups WHERE container_key = ?", (sk,))

    def _flush_locked(self, timestamp):
        if not self.current_aggregates and not self.host_aggregates:
            self.last_flush = timestamp
            return
        to_commit = list(self.current_aggregates.values())
        host_to_commit = list(self.host_aggregates.values())
        self.current_aggregates.clear()
        self.host_aggregates.clear()
        self.last_flush = timestamp
        active_snapshot = dict(self.active_containers)
        known_snapshot = set(self.known_keys)

        try:
            def do_flush(conn):
                for item in to_commit:
                    conn.execute("""
                        INSERT INTO container_rollups (
                            bucket_timestamp, container_key, container_name, stack, service, image,
                            cpu_sum, cpu_max, cpu_count, mem_sum, mem_max, mem_limit, mem_count,
                            gpu_sum, gpu_max, gpu_count, vram_sum, vram_max, vram_count,
                            last_state, last_seen
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(bucket_timestamp, container_key) DO UPDATE SET
                            container_name = excluded.container_name,
                            stack = excluded.stack,
                            service = excluded.service,
                            cpu_sum = cpu_sum + excluded.cpu_sum,
                            cpu_max = MAX(cpu_max, excluded.cpu_max),
                            cpu_count = cpu_count + excluded.cpu_count,
                            mem_sum = mem_sum + excluded.mem_sum,
                            mem_max = MAX(mem_max, excluded.mem_max),
                            mem_limit = MAX(mem_limit, excluded.mem_limit),
                            mem_count = mem_count + excluded.mem_count,
                            gpu_sum = gpu_sum + excluded.gpu_sum,
                            gpu_max = MAX(gpu_max, excluded.gpu_max),
                            gpu_count = gpu_count + excluded.gpu_count,
                            vram_sum = vram_sum + excluded.vram_sum,
                            vram_max = MAX(vram_max, excluded.vram_max),
                            vram_count = vram_count + excluded.vram_count,
                            last_state = excluded.last_state,
                            last_seen = excluded.last_seen
                    """, (
                        item["bucket"], item["key"], item["name"], item["stack"], item["service"], item["image"],
                        item["cpu_sum"], item["cpu_max"], item["cpu_count"],
                        item["mem_sum"], item["mem_max"], item["mem_limit"], item["mem_count"],
                        item["gpu_sum"], item["gpu_max"], item["gpu_count"],
                        item["vram_sum"], item["vram_max"], item["vram_count"],
                        item["last_state"], item["last_seen"]
                    ))
                for h in host_to_commit:
                    conn.execute("""
                        INSERT INTO host_rollups (
                            bucket_timestamp, cpu_sum, cpu_max, cpu_count,
                            mem_sum, mem_max, mem_count,
                            gpu_sum, gpu_max, gpu_count,
                            vram_sum, vram_max, vram_count
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(bucket_timestamp) DO UPDATE SET
                            cpu_sum = cpu_sum + excluded.cpu_sum,
                            cpu_max = MAX(cpu_max, excluded.cpu_max),
                            cpu_count = cpu_count + excluded.cpu_count,
                            mem_sum = mem_sum + excluded.mem_sum,
                            mem_max = MAX(mem_max, excluded.mem_max),
                            mem_count = mem_count + excluded.mem_count,
                            gpu_sum = gpu_sum + excluded.gpu_sum,
                            gpu_max = MAX(gpu_max, excluded.gpu_max),
                            gpu_count = gpu_count + excluded.gpu_count,
                            vram_sum = vram_sum + excluded.vram_sum,
                            vram_max = MAX(vram_max, excluded.vram_max),
                            vram_count = vram_count + excluded.vram_count
                    """, (
                        h["bucket"], h["cpu_sum"], h["cpu_max"], h["cpu_count"],
                        h["mem_sum"], h["mem_max"], h["mem_count"],
                        h["gpu_sum"], h["gpu_max"], h["gpu_count"],
                        h["vram_sum"], h["vram_max"], h["vram_count"],
                    ))
                self._cleanup_rollups_locked(conn, timestamp, active_snapshot, known_snapshot)
                cutoff_35d = int(timestamp - 35 * 86400)
                conn.execute("DELETE FROM container_rollups WHERE bucket_timestamp < ?", (cutoff_35d,))
                conn.execute("DELETE FROM host_rollups WHERE bucket_timestamp < ?", (cutoff_35d,))
            self._execute(do_flush)
        except Exception:
            for item in to_commit:
                k = (item["bucket"], item["key"])
                self.current_aggregates[k] = item
            for h in host_to_commit:
                self.host_aggregates[h["bucket"]] = h

    def flush(self):
        with self.lock:
            self._flush_locked(time.time())

    def get_host_history_series(self, now, range_seconds=86400):
        self.flush()
        cutoff = max(0, int(now - range_seconds)) if range_seconds > 0 else 0
        rows = []
        try:
            def query_host(conn):
                cur = conn.execute("""
                    SELECT bucket_timestamp, cpu_sum, cpu_max, cpu_count,
                           mem_sum, mem_max, mem_count,
                           gpu_sum, gpu_max, gpu_count,
                           vram_sum, vram_max, vram_count
                    FROM host_rollups
                    WHERE bucket_timestamp >= ?
                    ORDER BY bucket_timestamp ASC
                """, (cutoff,))
                return cur.fetchall()
            rows = self._execute(query_host)
        except Exception:
            rows = []

        if not rows:
            return []

        # Coarsen long windows (e.g. 30d) into 30-min or 1-hour steps for clean rendering
        step = 3600 if range_seconds > 14 * 86400 else 1800 if range_seconds > 3 * 86400 else self.BUCKET_SECONDS
        if step > self.BUCKET_SECONDS:
            grouped = {}
            for r in rows:
                b = int(math.floor(r[0] / step) * step)
                g = grouped.setdefault(b, [0.0, 0.0, 0, 0.0, 0.0, 0, 0.0, 0.0, 0, 0.0, 0.0, 0])
                g[0] += r[1]; g[1] = max(g[1], r[2]); g[2] += r[3]
                g[3] += r[4]; g[4] = max(g[4], r[5]); g[5] += r[6]
                g[6] += r[7]; g[7] = max(g[7], r[8]); g[8] += r[9]
                g[9] += r[10]; g[10] = max(g[10], r[11]); g[11] += r[12]
            rows = [(b, *vals) for b, vals in sorted(grouped.items())]

        points = []
        for r in rows:
            ts, c_sum, c_max, c_cnt, m_sum, m_max, m_cnt, g_sum, g_max, g_cnt, v_sum, v_max, v_cnt = r
            points.append({
                "timestamp": float(ts),
                "host_cpu": round(c_sum / c_cnt, 2) if c_cnt > 0 else None,
                "host_cpu_max": round(float(c_max), 2) if c_cnt > 0 else None,
                "host_memory": round(m_sum / m_cnt, 2) if m_cnt > 0 else None,
                "host_memory_max": round(float(m_max), 2) if m_cnt > 0 else None,
                "host_gpu": round(g_sum / g_cnt, 2) if g_cnt > 0 else None,
                "host_gpu_max": round(float(g_max), 2) if g_cnt > 0 else None,
                "host_vram": round(v_sum / v_cnt) if v_cnt > 0 else None,
            })
        return points

    def get_container_history_series(self, name_or_key, now, range_seconds=86400):
        self.flush()
        clean = (name_or_key or "").strip().lstrip("/")
        if not clean:
            return None
        clean_lower = clean.lower()
        cutoff = max(0, int(now - range_seconds)) if range_seconds > 0 else 0
        rows = []
        try:
            def query_container(conn):
                cur = conn.execute("""
                    SELECT bucket_timestamp, container_key, container_name, stack,
                           cpu_sum, cpu_max, cpu_count,
                           mem_sum, mem_max, mem_limit, mem_count,
                           gpu_sum, gpu_max, gpu_count,
                           vram_sum, vram_max, vram_count
                    FROM container_rollups
                    WHERE bucket_timestamp >= ?
                      AND (LOWER(container_key) = ? OR LOWER(container_name) = ? OR LOWER(service) = ?)
                    ORDER BY bucket_timestamp ASC
                """, (cutoff, clean_lower, clean_lower, clean_lower))
                return cur.fetchall()
            rows = self._execute(query_container)
        except Exception:
            rows = []

        if not rows:
            return None

        meta_key = rows[-1][1]
        meta_name = rows[-1][2]
        meta_stack = rows[-1][3]
        mem_limit = max(int(r[9] or 0) for r in rows)
        points = []
        for r in rows:
            ts, _, _, _, c_sum, c_max, c_cnt, m_sum, m_max, _, m_cnt, g_sum, g_max, g_cnt, v_sum, v_max, v_cnt = r
            points.append({
                "timestamp": float(ts),
                "cpu": round(c_sum / c_cnt, 2) if c_cnt > 0 else None,
                "cpu_max": round(float(c_max), 2) if c_cnt > 0 else None,
                "memory": round(m_sum / m_cnt) if m_cnt > 0 else None,
                "memory_max": round(float(m_max)) if m_cnt > 0 else None,
                "gpu": round(g_sum / g_cnt, 2) if g_cnt > 0 else None,
                "gpu_max": round(float(g_max), 2) if g_cnt > 0 else None,
                "vram": round(v_sum / v_cnt) if v_cnt > 0 else None,
            })
        return {
            "key": meta_key,
            "name": meta_name,
            "stack": meta_stack,
            "mem_limit_bytes": mem_limit,
            "retention_seconds": max(3600, range_seconds),
            "points": points,
            "cursor": points[-1]["timestamp"] if points else 0,
            "reset": False,
        }

    def get_stack_history_series(self, stack_name, now, range_seconds=86400, container_names=None):
        self.flush()
        norm_name = (stack_name or "").strip().lower()
        stripped_norm = norm_name.removeprefix("image: ").strip()
        c_set = {c.strip().lstrip("/").lower() for c in (container_names or []) if c and c.strip()}
        cutoff = max(0, int(now - range_seconds)) if range_seconds > 0 else 0

        rows = []
        try:
            def query_stack(conn):
                cur = conn.execute("""
                    SELECT bucket_timestamp, container_name, stack,
                           cpu_sum, cpu_count, mem_sum, mem_count,
                           gpu_sum, gpu_count, vram_sum, vram_count
                    FROM container_rollups
                    WHERE bucket_timestamp >= ?
                    ORDER BY bucket_timestamp ASC
                """, (cutoff,))
                return cur.fetchall()
            all_rows = self._execute(query_stack)
            for r in all_rows:
                cname = (r[1] or "").strip().lstrip("/").lower()
                st = (r[2] or "").strip().lower()
                if c_set:
                    if cname in c_set:
                        rows.append(r)
                elif st in (norm_name, stripped_norm):
                    rows.append(r)
        except Exception:
            rows = []

        if not rows:
            return None

        timeline = {}
        seen_containers = set()
        for r in rows:
            ts, cname, _, c_sum, c_cnt, m_sum, m_cnt, g_sum, g_cnt, v_sum, v_cnt = r
            seen_containers.add(cname)
            entry = timeline.setdefault(float(ts), {
                "timestamp": float(ts),
                "total_cpu": 0.0,
                "total_memory": 0,
                "total_gpu": 0.0,
                "total_vram": 0,
                "has_gpu": False,
                "by_container": {},
            })
            cpu_v = round(c_sum / c_cnt, 2) if c_cnt > 0 else 0.0
            ram_v = round(m_sum / m_cnt) if m_cnt > 0 else 0
            gpu_v = round(g_sum / g_cnt, 2) if g_cnt > 0 else None
            vram_v = round(v_sum / v_cnt) if v_cnt > 0 else None
            entry["total_cpu"] = round(entry["total_cpu"] + cpu_v, 2)
            entry["total_memory"] += ram_v
            if gpu_v is not None:
                entry["total_gpu"] = round(entry["total_gpu"] + gpu_v, 2)
                entry["has_gpu"] = True
            if vram_v is not None:
                entry["total_vram"] += vram_v
                entry["has_gpu"] = True
            entry["by_container"][cname] = {"cpu": cpu_v, "memory": ram_v, "gpu": gpu_v, "vram": vram_v}

        points = []
        for ts in sorted(timeline.keys()):
            pt = timeline[ts]
            if not pt.pop("has_gpu", False):
                pt["total_gpu"] = None
                pt["total_vram"] = None
            points.append(pt)

        return {
            "stack": stack_name,
            "containers": sorted(seen_containers),
            "retention_seconds": max(3600, range_seconds),
            "points": points,
            "cursor": points[-1]["timestamp"] if points else 0,
            "reset": False,
        }

    def get_top_containers(self, range_seconds=3600, sort_by="cpu", limit=50, now=None, live_series=None, group_by="container"):
        now = now or time.time()
        self.flush()
        with self.lock:
            active_snapshot = dict(self.active_containers)
            known_snapshot = set(self.known_keys)

        cutoff = 0 if not range_seconds or range_seconds <= 0 else max(0, int(now - range_seconds))
        stats_map = {}
        stack_bucket_totals = {}

        try:
            def query_stats(conn):
                self._cleanup_rollups_locked(conn, now, active_snapshot, known_snapshot)
                cur = conn.execute("""
                    SELECT
                        container_key,
                        container_name,
                        stack,
                        service,
                        image,
                        SUM(cpu_sum) AS total_cpu,
                        MAX(cpu_max) AS max_cpu,
                        SUM(cpu_count) AS cpu_count,
                        SUM(mem_sum) AS total_mem,
                        MAX(mem_max) AS max_mem,
                        MAX(mem_limit) AS mem_limit,
                        SUM(mem_count) AS mem_count,
                        SUM(gpu_sum) AS total_gpu,
                        MAX(gpu_max) AS max_gpu,
                        SUM(gpu_count) AS gpu_count,
                        SUM(vram_sum) AS total_vram,
                        MAX(vram_max) AS max_vram,
                        SUM(vram_count) AS vram_count,
                        MIN(bucket_timestamp) AS first_seen,
                        MAX(last_seen) AS last_seen,
                        last_state
                    FROM container_rollups
                    WHERE bucket_timestamp >= ?
                    GROUP BY container_key
                """, (cutoff,))
                for row in cur.fetchall():
                    key = row[0]
                    stats_map[key] = {
                        "key": key,
                        "name": row[1],
                        "stack": row[2],
                        "service": row[3],
                        "image": row[4],
                        "cpu_sum": float(row[5] or 0),
                        "cpu_max": float(row[6] or 0),
                        "cpu_count": int(row[7] or 0),
                        "mem_sum": float(row[8] or 0),
                        "mem_max": float(row[9] or 0),
                        "mem_limit": int(row[10] or 0),
                        "mem_count": int(row[11] or 0),
                        "gpu_sum": float(row[12] or 0),
                        "gpu_max": float(row[13] or 0),
                        "gpu_count": int(row[14] or 0),
                        "vram_sum": float(row[15] or 0),
                        "vram_max": float(row[16] or 0),
                        "vram_count": int(row[17] or 0),
                        "first_seen": float(row[18] or now),
                        "last_seen": float(row[19] or now),
                        "state": row[20] or "running",
                    }
                if (group_by or "container").lower() == "stack":
                    b_cur = conn.execute("""
                        SELECT stack, bucket_timestamp,
                               SUM(CASE WHEN cpu_count > 0 THEN cpu_sum / cpu_count ELSE 0 END) AS b_cpu,
                               SUM(CASE WHEN mem_count > 0 THEN mem_sum / mem_count ELSE 0 END) AS b_mem,
                               SUM(CASE WHEN gpu_count > 0 THEN gpu_sum / gpu_count ELSE 0 END) AS b_gpu,
                               SUM(CASE WHEN vram_count > 0 THEN vram_sum / vram_count ELSE 0 END) AS b_vram
                        FROM container_rollups
                        WHERE bucket_timestamp >= ?
                        GROUP BY stack, bucket_timestamp
                    """, (cutoff,))
                    for s_name, _b, b_cpu, b_mem, b_gpu, b_vram in b_cur.fetchall():
                        st = stack_bucket_totals.setdefault(s_name, {"max_cpu": 0.0, "max_mem": 0.0, "max_gpu": 0.0, "max_vram": 0.0})
                        st["max_cpu"] = max(st["max_cpu"], float(b_cpu or 0))
                        st["max_mem"] = max(st["max_mem"], float(b_mem or 0))
                        st["max_gpu"] = max(st["max_gpu"], float(b_gpu or 0))
                        st["max_vram"] = max(st["max_vram"], float(b_vram or 0))
            self._execute(query_stats)
        except Exception:
            pass

        if live_series:
            for key, series in live_series.items():
                pts = series.get_points(now, range_seconds=max(300, range_seconds or 3600), since=cutoff)
                if not pts:
                    continue
                valid_cpu = [p["cpu"] for p in pts if p.get("cpu") is not None and p["cpu"] >= 0]
                valid_mem = [p["memory"] for p in pts if p.get("memory") is not None and p["memory"] >= 0]
                valid_gpu = [p["gpu"] for p in pts if p.get("gpu") is not None and p["gpu"] >= 0]
                valid_vram = [p["vram"] for p in pts if p.get("vram") is not None and p["vram"] >= 0]
                if key not in stats_map:
                    first_t = pts[0]["timestamp"] if pts else now
                    last_t = pts[-1]["timestamp"] if pts else now
                    stats_map[key] = {
                        "key": key,
                        "name": series.name,
                        "stack": series.stack,
                        "service": series.service,
                        "image": "",
                        "cpu_sum": sum(valid_cpu),
                        "cpu_max": max(valid_cpu) if valid_cpu else 0.0,
                        "cpu_count": len(valid_cpu),
                        "mem_sum": sum(valid_mem),
                        "mem_max": max(valid_mem) if valid_mem else 0.0,
                        "mem_limit": series.mem_limit_bytes,
                        "mem_count": len(valid_mem),
                        "gpu_sum": sum(valid_gpu),
                        "gpu_max": max(valid_gpu) if valid_gpu else 0.0,
                        "gpu_count": len(valid_gpu),
                        "vram_sum": sum(valid_vram),
                        "vram_max": max(valid_vram) if valid_vram else 0.0,
                        "vram_count": len(valid_vram),
                        "first_seen": first_t,
                        "last_seen": last_t,
                        "state": "running",
                    }
                else:
                    if valid_cpu:
                        stats_map[key]["current_cpu"] = round(valid_cpu[-1], 1)
                    if valid_mem:
                        stats_map[key]["current_mem_bytes"] = round(valid_mem[-1])
                    if valid_gpu:
                        stats_map[key]["current_gpu"] = round(valid_gpu[-1], 1)
                    if valid_vram:
                        stats_map[key]["current_vram_bytes"] = round(valid_vram[-1])

        container_results = []
        highest_mem = max([s["mem_max"] for s in stats_map.values()], default=1) or 1

        for s in stats_map.values():
            if is_hidden_name(s["name"]):
                continue
            avg_cpu = round(s["cpu_sum"] / max(1, s["cpu_count"]), 1) if s["cpu_count"] > 0 else 0.0
            max_cpu = round(s["cpu_max"], 1)
            avg_mem = round(s["mem_sum"] / max(1, s["mem_count"])) if s["mem_count"] > 0 else 0
            max_mem = round(s["mem_max"])
            has_gpu = s["gpu_count"] > 0 or s["vram_count"] > 0
            avg_gpu = round(s["gpu_sum"] / s["gpu_count"], 1) if s["gpu_count"] > 0 else None
            max_gpu = round(s["gpu_max"], 1) if s["gpu_count"] > 0 else None
            avg_vram = round(s["vram_sum"] / s["vram_count"]) if s["vram_count"] > 0 else None
            max_vram = round(s["vram_max"]) if s["vram_count"] > 0 else None
            limit = s["mem_limit"]
            dur = max(0, int(s["last_seen"] - s["first_seen"]))
            if known_snapshot and s["key"] not in known_snapshot and s["state"] != "running" and dur < 3600:
                continue

            score = (min(100.0, avg_cpu) / 100.0) * 0.5 + (min(highest_mem, avg_mem) / highest_mem) * 0.5

            container_results.append({
                "key": s["key"],
                "name": s["name"],
                "stack": s["stack"],
                "service": s["service"],
                "image": s["image"],
                "state": s["state"],
                "avg_cpu": avg_cpu,
                "max_cpu": max_cpu,
                "avg_mem_bytes": avg_mem,
                "avg_mem_formatted": format_bytes(avg_mem),
                "max_mem_bytes": max_mem,
                "max_mem_formatted": format_bytes(max_mem),
                "mem_limit_bytes": limit,
                "mem_limit_formatted": format_bytes(limit) if limit else "—",
                "has_gpu": has_gpu,
                "avg_gpu": avg_gpu,
                "max_gpu": max_gpu,
                "avg_vram_bytes": avg_vram,
                "avg_vram_formatted": format_bytes(avg_vram) if avg_vram is not None else "—",
                "max_vram_bytes": max_vram,
                "max_vram_formatted": format_bytes(max_vram) if max_vram is not None else "—",
                "current_cpu": s.get("current_cpu", avg_cpu),
                "current_mem_formatted": format_bytes(s.get("current_mem_bytes", avg_mem)),
                "current_gpu": s.get("current_gpu", avg_gpu),
                "samples": s["cpu_count"],
                "first_seen": s["first_seen"],
                "last_seen": s["last_seen"],
                "duration_seconds": dur,
                "duration_formatted": format_duration(dur),
                "score": round(score, 3),
            })

        mode_group = (group_by or "container").lower()
        if mode_group == "stack":
            stack_groups = {}
            for item in container_results:
                st_name = item["stack"] or "Standalone"
                sg = stack_groups.setdefault(st_name, {
                    "key": st_name,
                    "name": st_name,
                    "stack": st_name,
                    "service": "",
                    "image": "",
                    "state": "running",
                    "avg_cpu": 0.0,
                    "max_cpu": 0.0,
                    "avg_mem_bytes": 0,
                    "max_mem_bytes": 0,
                    "mem_limit_bytes": 0,
                    "has_gpu": False,
                    "avg_gpu": 0.0,
                    "max_gpu": 0.0,
                    "gpu_seen": False,
                    "avg_vram_bytes": 0,
                    "max_vram_bytes": 0,
                    "vram_seen": False,
                    "current_cpu": 0.0,
                    "current_mem_bytes": 0,
                    "samples": 0,
                    "first_seen": item["first_seen"],
                    "last_seen": item["last_seen"],
                    "container_count": 0,
                    "containers": [],
                })
                sg["avg_cpu"] = round(sg["avg_cpu"] + item["avg_cpu"], 1)
                sg["max_cpu"] = round(sg["max_cpu"] + item["max_cpu"], 1)
                sg["avg_mem_bytes"] += item["avg_mem_bytes"]
                sg["max_mem_bytes"] += item["max_mem_bytes"]
                sg["mem_limit_bytes"] = max(sg["mem_limit_bytes"], item["mem_limit_bytes"])
                sg["current_cpu"] = round(sg["current_cpu"] + (item["current_cpu"] or 0), 1)
                if item["avg_gpu"] is not None:
                    sg["gpu_seen"] = True
                    sg["avg_gpu"] = round(sg["avg_gpu"] + item["avg_gpu"], 1)
                    sg["max_gpu"] = round(sg["max_gpu"] + (item["max_gpu"] or 0), 1)
                if item["avg_vram_bytes"] is not None:
                    sg["vram_seen"] = True
                    sg["avg_vram_bytes"] += item["avg_vram_bytes"]
                    sg["max_vram_bytes"] += item["max_vram_bytes"] or 0
                sg["samples"] += item["samples"]
                sg["first_seen"] = min(sg["first_seen"], item["first_seen"])
                sg["last_seen"] = max(sg["last_seen"], item["last_seen"])
                sg["container_count"] += 1
                sg["containers"].append(item["name"])
                if item["state"] != "running" and sg["container_count"] == 1:
                    sg["state"] = item["state"]
                elif item["state"] == "running":
                    sg["state"] = "running"

            results = []
            max_stack_mem = max([sg["avg_mem_bytes"] for sg in stack_groups.values()], default=1) or 1
            for st_name, sg in stack_groups.items():
                bt = stack_bucket_totals.get(st_name)
                if bt:
                    sg["max_cpu"] = round(max(bt["max_cpu"], sg["avg_cpu"]), 1)
                    sg["max_mem_bytes"] = max(round(bt["max_mem"]), sg["avg_mem_bytes"])
                    if sg["gpu_seen"]:
                        sg["max_gpu"] = round(max(bt["max_gpu"], sg["avg_gpu"]), 1)
                    if sg["vram_seen"]:
                        sg["max_vram_bytes"] = max(round(bt["max_vram"]), sg["avg_vram_bytes"])
                dur = max(0, int(sg["last_seen"] - sg["first_seen"]))
                has_gpu = sg["gpu_seen"] or sg["vram_seen"]
                score = (min(100.0, sg["avg_cpu"]) / 100.0) * 0.5 + (min(max_stack_mem, sg["avg_mem_bytes"]) / max_stack_mem) * 0.5
                results.append({
                    "key": st_name,
                    "name": st_name,
                    "stack": st_name,
                    "service": "",
                    "image": "",
                    "state": sg["state"],
                    "avg_cpu": sg["avg_cpu"],
                    "max_cpu": sg["max_cpu"],
                    "avg_mem_bytes": sg["avg_mem_bytes"],
                    "avg_mem_formatted": format_bytes(sg["avg_mem_bytes"]),
                    "max_mem_bytes": sg["max_mem_bytes"],
                    "max_mem_formatted": format_bytes(sg["max_mem_bytes"]),
                    "mem_limit_bytes": sg["mem_limit_bytes"],
                    "mem_limit_formatted": format_bytes(sg["mem_limit_bytes"]) if sg["mem_limit_bytes"] else "—",
                    "has_gpu": has_gpu,
                    "avg_gpu": sg["avg_gpu"] if sg["gpu_seen"] else None,
                    "max_gpu": sg["max_gpu"] if sg["gpu_seen"] else None,
                    "avg_vram_bytes": sg["avg_vram_bytes"] if sg["vram_seen"] else None,
                    "avg_vram_formatted": format_bytes(sg["avg_vram_bytes"]) if sg["vram_seen"] else "—",
                    "max_vram_bytes": sg["max_vram_bytes"] if sg["vram_seen"] else None,
                    "max_vram_formatted": format_bytes(sg["max_vram_bytes"]) if sg["vram_seen"] else "—",
                    "current_cpu": sg["current_cpu"],
                    "current_mem_formatted": format_bytes(sg["avg_mem_bytes"]),
                    "current_gpu": sg["avg_gpu"] if sg["gpu_seen"] else None,
                    "samples": sg["samples"],
                    "first_seen": sg["first_seen"],
                    "last_seen": sg["last_seen"],
                    "duration_seconds": dur,
                    "duration_formatted": format_duration(dur),
                    "container_count": sg["container_count"],
                    "containers": sg["containers"],
                    "score": round(score, 3),
                })
        else:
            results = container_results

        sort_mode = (sort_by or "cpu").lower()
        if sort_mode in ("mem", "memory"):
            results.sort(key=lambda x: (-(x["avg_mem_bytes"]), -(x["max_mem_bytes"]), x["name"].lower()))
        elif sort_mode == "gpu":
            results.sort(key=lambda x: (
                -(x["avg_gpu"] if x["avg_gpu"] is not None else -1.0),
                -(x["avg_vram_bytes"] if x["avg_vram_bytes"] is not None else -1),
                -(x["avg_cpu"]),
                x["name"].lower(),
            ))
        elif sort_mode == "combined":
            results.sort(key=lambda x: (-(x["score"]), -(x["avg_cpu"]), -(x["avg_mem_bytes"]), x["name"].lower()))
        elif sort_mode == "name":
            results.sort(key=lambda x: x["name"].lower())
        else:
            results.sort(key=lambda x: (-(x["avg_cpu"]), -(x["max_cpu"]), x["name"].lower()))

        range_labels = {
            3600: "1 hour",
            86400: "24 hours",
            604800: "7 days",
            2592000: "30 days",
            0: "All",
        }
        closest_label = range_labels.get(range_seconds)
        if not closest_label:
            if range_seconds == 0:
                closest_label = "All"
            elif range_seconds < 86400:
                closest_label = f"{round(range_seconds / 3600)}h"
            else:
                closest_label = f"{round(range_seconds / 86400)}d"

        any_gpu = any(r.get("has_gpu") for r in results)
        sliced = results[:limit]
        return {
            "group_by": mode_group,
            "range_seconds": range_seconds,
            "range_label": closest_label,
            "sort": sort_mode,
            "has_gpu": any_gpu,
            "since": cutoff,
            "until": round(now, 2),
            "timestamp": round(now, 2),
            "total_containers": len(container_results),
            "total_items": len(results),
            "items": sliced,
            "containers": sliced,
        }


class ContainerHistoryRecorder:
    def __init__(self, db_path=None):
        self.series = {}
        self.name_to_key = {}
        self.base_time = time.time()
        self.tracker = ResourceUsageTracker(db_path=db_path)

    def record_snapshot(self, rows, timestamp, system=None, host_sample=None):
        self.tracker.record_rows(rows, timestamp)
        if system is not None or host_sample is not None:
            self.tracker.record_host(system, timestamp, host_sample=host_sample)
        for row in rows:
            name = row.get("name")
            if not name:
                continue
            name_clean = name.lstrip("/")
            if is_hidden_name(name_clean):
                continue
            if (row.get("state") or "running") != "running":
                continue
            project = (row.get("compose_project") or "").strip()
            service = (row.get("service") or "").strip()
            key = f"{project}/{service}" if project and service else f"standalone/{name_clean}"

            cid = row.get("id") or ""
            fid = row.get("full_id") or ""
            disp = row.get("display_name") or ""

            for alias in (name, name_clean, name.lower(), name_clean.lower(), cid, cid.lower(), fid, fid.lower(), disp, disp.lower()):
                if alias:
                    self.name_to_key[alias] = key

            if key not in self.series:
                self.series[key] = ContainerSeries(
                    key=key,
                    name=name_clean,
                    stack=row.get("stack", "Standalone"),
                    service=service or name_clean,
                    compose_project=project,
                    container_id=cid,
                    full_id=fid,
                    mem_limit_bytes=row.get("mem_limit_bytes", 0),
                    base_time=self.base_time
                )
            series = self.series[key]
            series.name = name_clean
            series.stack = row.get("stack", "Standalone")
            series.service = service or name_clean
            series.compose_project = project
            if cid:
                series.container_id = cid
            if fid:
                series.full_id = fid
            series.append(
                timestamp=timestamp,
                cpu=row.get("cpu_perc"),
                ram_bytes=row.get("mem_used_bytes"),
                mem_limit_bytes=row.get("mem_limit_bytes", 0),
                gpu=row.get("gpu_perc"),
                vram_bytes=row.get("gpu_memory_bytes"),
            )

        expired = [k for k, s in self.series.items() if timestamp - s.last_seen > 3600]
        for k in expired:
            del self.series[k]
        self.name_to_key = {n: k for n, k in self.name_to_key.items() if k in self.series}

    def get_container_history(self, name_or_key, now, range_seconds=3600, since=0.0):
        if range_seconds > 3600 and since <= 0:
            db_res = self.tracker.get_container_history_series(name_or_key, now, range_seconds=range_seconds)
            if db_res and db_res.get("points"):
                return db_res
        clean = (name_or_key or "").strip().lstrip("/")
        clean_lower = clean.lower()
        key = (
            self.name_to_key.get(name_or_key) or
            self.name_to_key.get(clean) or
            self.name_to_key.get(clean_lower) or
            self.name_to_key.get(name_or_key.lower() if name_or_key else "") or
            name_or_key
        )
        series = self.series.get(key)
        if not series:
            for s in self.series.values():
                if (s.name.lower() == clean_lower or
                    s.key.lower() == clean_lower or
                    (s.service and s.service.lower() == clean_lower) or
                    (s.container_id and s.container_id.lower() == clean_lower) or
                    (s.full_id and s.full_id.lower().startswith(clean_lower))):
                    series = s
                    break
        if not series:
            if since <= 0:
                return self.tracker.get_container_history_series(name_or_key, now, range_seconds=range_seconds)
            return None
        points = series.get_points(now, range_seconds=range_seconds, since=since)
        return {
            "key": series.key,
            "name": series.name,
            "stack": series.stack,
            "mem_limit_bytes": series.mem_limit_bytes,
            "retention_seconds": 3600,
            "points": points,
            "cursor": points[-1]["timestamp"] if points else since,
            "reset": bool(points and since > points[-1]["timestamp"]),
        }

    def get_stack_history(self, stack_name, now, range_seconds=3600, since=0.0, container_names=None):
        if range_seconds > 3600 and since <= 0:
            db_res = self.tracker.get_stack_history_series(stack_name, now, range_seconds=range_seconds, container_names=container_names)
            if db_res and db_res.get("points"):
                return db_res
        matching = []
        if container_names:
            c_set = {c.strip().lstrip("/").lower() for c in container_names if c and c.strip()}
            matching = [
                s for s in self.series.values()
                if s.name.strip().lstrip("/").lower() in c_set or
                   (s.container_id and s.container_id.lower() in c_set) or
                   (s.service and s.service.lower() in c_set)
            ]

        if not matching:
            norm_name = (stack_name or "").strip().lower()
            stripped_norm = norm_name.removeprefix("image: ").strip()
            matching = [
                s for s in self.series.values()
                if (s.stack or "").strip().lower() == norm_name or
                   (s.compose_project or "").strip().lower() == norm_name or
                   (s.stack or "").strip().lower() == stripped_norm or
                   (s.compose_project or "").strip().lower() == stripped_norm
            ]

        if not matching:
            if since <= 0:
                return self.tracker.get_stack_history_series(stack_name, now, range_seconds=range_seconds, container_names=container_names)
            return None

        timeline = {}
        for s in matching:
            cname = s.name
            pts = s.get_points(now, range_seconds=range_seconds, since=since)
            for pt in pts:
                t = pt['timestamp']
                bucket = round(t / 2.0) * 2.0 if now - t <= 300 else round(t / 20.0) * 20.0
                if bucket not in timeline:
                    timeline[bucket] = {'timestamp': bucket, 'total_cpu': 0.0, 'total_memory': 0, 'total_gpu': 0.0, 'total_vram': 0, 'has_gpu': False, 'by_container': {}}
                entry = timeline[bucket]
                cpu_v = pt.get('cpu') or 0.0
                ram_v = pt.get('memory') or 0
                gpu_v = pt.get('gpu')
                vram_v = pt.get('vram')
                entry['total_cpu'] += cpu_v
                entry['total_memory'] += ram_v
                if gpu_v is not None:
                    entry['total_gpu'] += gpu_v
                    entry['has_gpu'] = True
                if vram_v is not None:
                    entry['total_vram'] += vram_v
                    entry['has_gpu'] = True
                entry['by_container'][cname] = {'cpu': cpu_v, 'memory': ram_v, 'gpu': gpu_v, 'vram': vram_v}

        sorted_buckets = sorted(timeline.keys())
        points = []
        for b in sorted_buckets:
            if b > max(now - range_seconds, since):
                pt = timeline[b]
                if not pt.pop('has_gpu', False):
                    pt['total_gpu'] = None
                    pt['total_vram'] = None
                points.append(pt)
        return {
            "stack": stack_name,
            "containers": [s.name for s in matching],
            "retention_seconds": 3600,
            "points": points,
            "cursor": points[-1]["timestamp"] if points else since,
            "reset": bool(points and since > points[-1]["timestamp"]),
        }

    def get_top_resources(self, range_seconds=3600, sort_by="cpu", limit=50, now=None, group_by="container"):
        return self.tracker.get_top_containers(
            range_seconds=range_seconds,
            sort_by=sort_by,
            limit=limit,
            now=now,
            live_series=self.series,
            group_by=group_by,
        )
