"""Fixed-memory host history; independent of Docker collection and HTTP clients."""
import math
import os
import sqlite3
import threading
import time
from array import array
from collections import deque
from pathlib import Path


from contextlib import closing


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
        point = {key: sample.get(key) for key in ('timestamp', 'host_cpu', 'host_memory')}
        timestamp = point['timestamp']
        if self.recent and timestamp <= self.recent[-1]['timestamp']:
            return
        while self.recent and (self.recent[0]['timestamp'] <= timestamp - 300 or len(self.recent) == 300):
            old = self.recent.popleft()
            bucket = math.floor(old['timestamp'] / 10) * 10
            if not self.coarse or self.coarse[-1]['timestamp'] != bucket:
                self.coarse.append({'timestamp': bucket, 'sums': [0., 0.], 'counts': [0, 0]})
            aggregate = self.coarse[-1]
            for i, key in enumerate(('host_cpu', 'host_memory')):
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
                result.append({'timestamp': item['timestamp'], 'counts': list(item['counts']), **{
                    key: item['sums'][i] / item['counts'][i] if item['counts'][i] else None
                    for i, key in enumerate(('host_cpu', 'host_memory'))}})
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
        self.r_cpu = array('f', [0.0] * self.RECENT_CAP)
        self.r_ram = array('f', [0.0] * self.RECENT_CAP)
        self.r_head = 0
        self.r_count = 0

        self.c_time = array('f', [0.0] * self.COARSE_CAP)
        self.c_cpu = array('f', [0.0] * self.COARSE_CAP)
        self.c_ram = array('f', [0.0] * self.COARSE_CAP)
        self.c_head = 0
        self.c_count = 0

        self.cur_bucket = None
        self.cur_cpu_sum = 0.0
        self.cur_ram_sum = 0.0
        self.cur_samples = 0

    def append(self, timestamp, cpu, ram_bytes, mem_limit_bytes=0):
        self.last_seen = timestamp
        if mem_limit_bytes:
            self.mem_limit_bytes = int(mem_limit_bytes)

        t_offset = timestamp - self.base_time
        self.r_time[self.r_head] = float(t_offset)
        self.r_cpu[self.r_head] = float(cpu) if cpu is not None else -1.0
        self.r_ram[self.r_head] = float(ram_bytes) if ram_bytes is not None else -1.0
        self.r_head = (self.r_head + 1) % self.RECENT_CAP
        if self.r_count < self.RECENT_CAP:
            self.r_count += 1

        bucket = math.floor(timestamp / 20.0) * 20.0
        if self.cur_bucket is None:
            self.cur_bucket = bucket
            self.cur_cpu_sum = float(cpu) if cpu is not None else 0.0
            self.cur_ram_sum = float(ram_bytes) if ram_bytes is not None else 0.0
            self.cur_samples = 1 if cpu is not None else 0
        elif bucket == self.cur_bucket:
            if cpu is not None:
                self.cur_cpu_sum += float(cpu)
                self.cur_ram_sum += float(ram_bytes)
                self.cur_samples += 1
        else:
            if self.cur_samples > 0:
                avg_cpu = self.cur_cpu_sum / self.cur_samples
                avg_ram = self.cur_ram_sum / self.cur_samples
                self.c_time[self.c_head] = float(self.cur_bucket - self.base_time)
                self.c_cpu[self.c_head] = float(avg_cpu)
                self.c_ram[self.c_head] = float(avg_ram)
                self.c_head = (self.c_head + 1) % self.COARSE_CAP
                if self.c_count < self.COARSE_CAP:
                    self.c_count += 1
            self.cur_bucket = bucket
            self.cur_cpu_sum = float(cpu) if cpu is not None else 0.0
            self.cur_ram_sum = float(ram_bytes) if ram_bytes is not None else 0.0
            self.cur_samples = 1 if cpu is not None else 0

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
                    points.append({
                        'timestamp': round(float(t), 2),
                        'cpu': round(float(cpu_val), 2) if cpu_val >= 0 else None,
                        'memory': round(float(ram_val)) if ram_val >= 0 else None,
                    })

        if self.r_count > 0:
            start_idx = (self.r_head - self.r_count) % self.RECENT_CAP
            for i in range(self.r_count):
                idx = (start_idx + i) % self.RECENT_CAP
                t = self.base_time + self.r_time[idx]
                if t > cutoff and (t > recent_cutoff or not points):
                    cpu_val = self.r_cpu[idx]
                    ram_val = self.r_ram[idx]
                    points.append({
                        'timestamp': round(float(t), 2),
                        'cpu': round(float(cpu_val), 2) if cpu_val >= 0 else None,
                        'memory': round(float(ram_val)) if ram_val >= 0 else None,
                    })
        return points


class ResourceUsageTracker:
    """Persistent and in-memory long-term resource tracking for containers over hours, days, weeks, months."""
    BUCKET_SECONDS = 300  # 5-minute aggregation buckets

    def __init__(self, db_path=None):
        self.db_path = db_path if db_path is not None else get_default_stats_db_path()
        self.lock = threading.Lock()
        self._mem_conn = None
        if self.db_path == ":memory:":
            self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.active_bucket = None
        self.current_aggregates = {}  # (bucket_ts, key) -> dict
        self.last_flush = time.time()
        self._init_db()

    def _execute(self, callback):
        """Execute a callback with a connection and ensure it is committed and closed if disk-based."""
        if self._mem_conn is not None:
            with self._mem_conn:
                return callback(self._mem_conn)
        else:
            conn = sqlite3.connect(self.db_path, timeout=5)
            try:
                with conn:
                    return callback(conn)
            finally:
                conn.close()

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
                        last_state TEXT DEFAULT 'running',
                        last_seen REAL NOT NULL,
                        PRIMARY KEY (bucket_timestamp, container_key)
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_rollups_time ON container_rollups(bucket_timestamp)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_rollups_key ON container_rollups(container_key)")
            self._execute(init_tables)
        except Exception:
            self.db_path = ":memory:"
            if self._mem_conn is None:
                self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
            try:
                self._execute(init_tables)
            except Exception:
                pass

    def record_rows(self, rows, timestamp):
        bucket = int(math.floor(timestamp / self.BUCKET_SECONDS) * self.BUCKET_SECONDS)
        with self.lock:
            if self.active_bucket is None:
                self.active_bucket = bucket
            elif bucket > self.active_bucket or (timestamp - self.last_flush >= 60.0):
                self._flush_locked(timestamp)
                self.active_bucket = bucket

            for row in rows:
                name = row.get("name")
                if not name:
                    continue
                clean_name = name.lstrip("/")
                project = (row.get("compose_project") or "").strip()
                service = (row.get("service") or "").strip() or clean_name
                key = f"{project}/{service}" if project and service else f"standalone/{clean_name}"
                stack = row.get("stack", "Standalone")
                image = row.get("image", "")
                state = row.get("state", "running")
                cpu = row.get("cpu_perc")
                ram = row.get("mem_used_bytes")
                mem_limit = row.get("mem_limit_bytes") or 0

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
                        "last_state": state,
                        "last_seen": timestamp,
                    }
                agg = self.current_aggregates[agg_key]
                if cpu is not None and cpu >= 0:
                    agg["cpu_sum"] += float(cpu)
                    agg["cpu_max"] = max(agg["cpu_max"], float(cpu))
                    agg["cpu_count"] += 1
                if ram is not None and ram >= 0:
                    agg["mem_sum"] += float(ram)
                    agg["mem_max"] = max(agg["mem_max"], float(ram))
                    agg["mem_count"] += 1
                if mem_limit:
                    agg["mem_limit"] = max(agg["mem_limit"], int(mem_limit))
                agg["last_state"] = state
                agg["last_seen"] = timestamp

    def _flush_locked(self, timestamp):
        if not self.current_aggregates:
            self.last_flush = timestamp
            return
        to_commit = list(self.current_aggregates.values())
        self.current_aggregates.clear()
        self.last_flush = timestamp

        try:
            def do_flush(conn):
                for item in to_commit:
                    conn.execute("""
                        INSERT INTO container_rollups (
                            bucket_timestamp, container_key, container_name, stack, service, image,
                            cpu_sum, cpu_max, cpu_count, mem_sum, mem_max, mem_limit, mem_count,
                            last_state, last_seen
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(bucket_timestamp, container_key) DO UPDATE SET
                            cpu_sum = cpu_sum + excluded.cpu_sum,
                            cpu_max = MAX(cpu_max, excluded.cpu_max),
                            cpu_count = cpu_count + excluded.cpu_count,
                            mem_sum = mem_sum + excluded.mem_sum,
                            mem_max = MAX(mem_max, excluded.mem_max),
                            mem_limit = MAX(mem_limit, excluded.mem_limit),
                            mem_count = mem_count + excluded.mem_count,
                            last_state = excluded.last_state,
                            last_seen = excluded.last_seen
                    """, (
                        item["bucket"], item["key"], item["name"], item["stack"], item["service"], item["image"],
                        item["cpu_sum"], item["cpu_max"], item["cpu_count"],
                        item["mem_sum"], item["mem_max"], item["mem_limit"], item["mem_count"],
                        item["last_state"], item["last_seen"]
                    ))
                # Purge older than 35 days
                conn.execute("DELETE FROM container_rollups WHERE bucket_timestamp < ?", (int(timestamp - 35 * 86400),))
            self._execute(do_flush)
        except Exception:
            for item in to_commit:
                k = (item["bucket"], item["key"])
                self.current_aggregates[k] = item

    def flush(self):
        with self.lock:
            self._flush_locked(time.time())

    def get_top_containers(self, range_seconds=3600, sort_by="cpu", limit=50, now=None, live_series=None):
        now = now or time.time()
        self.flush()

        cutoff = 0 if not range_seconds or range_seconds <= 0 else max(0, int(now - range_seconds))
        stats_map = {}

        try:
            def query_stats(conn):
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
                        "first_seen": float(row[12] or now),
                        "last_seen": float(row[13] or now),
                        "state": row[14] or "running",
                    }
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
                        "first_seen": first_t,
                        "last_seen": last_t,
                        "state": "running",
                    }
                else:
                    if valid_cpu:
                        stats_map[key]["current_cpu"] = round(valid_cpu[-1], 1)
                    if valid_mem:
                        stats_map[key]["current_mem_bytes"] = round(valid_mem[-1])

        results = []
        highest_mem = max([s["mem_max"] for s in stats_map.values()], default=1) or 1

        for s in stats_map.values():
            avg_cpu = round(s["cpu_sum"] / max(1, s["cpu_count"]), 1) if s["cpu_count"] > 0 else 0.0
            max_cpu = round(s["cpu_max"], 1)
            avg_mem = round(s["mem_sum"] / max(1, s["mem_count"])) if s["mem_count"] > 0 else 0
            max_mem = round(s["mem_max"])
            limit = s["mem_limit"]
            dur = max(0, int(s["last_seen"] - s["first_seen"]))

            score = (min(100.0, avg_cpu) / 100.0) * 0.5 + (min(highest_mem, avg_mem) / highest_mem) * 0.5

            results.append({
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
                "current_cpu": s.get("current_cpu", avg_cpu),
                "current_mem_formatted": format_bytes(s.get("current_mem_bytes", avg_mem)),
                "samples": s["cpu_count"],
                "first_seen": s["first_seen"],
                "last_seen": s["last_seen"],
                "duration_seconds": dur,
                "duration_formatted": format_duration(dur),
                "score": round(score, 3),
            })

        sort_mode = (sort_by or "cpu").lower()
        if sort_mode in ("mem", "memory"):
            results.sort(key=lambda x: (-(x["avg_mem_bytes"]), -(x["max_mem_bytes"]), x["name"].lower()))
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

        return {
            "range_seconds": range_seconds,
            "range_label": closest_label,
            "sort": sort_mode,
            "since": cutoff,
            "until": round(now, 2),
            "timestamp": round(now, 2),
            "total_containers": len(results),
            "containers": results[:limit],
        }


class ContainerHistoryRecorder:
    def __init__(self, db_path=None):
        self.series = {}
        self.name_to_key = {}
        self.base_time = time.time()
        self.tracker = ResourceUsageTracker(db_path=db_path)

    def record_snapshot(self, rows, timestamp):
        self.tracker.record_rows(rows, timestamp)
        for row in rows:
            name = row.get("name")
            if not name:
                continue
            name_clean = name.lstrip("/")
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
                mem_limit_bytes=row.get("mem_limit_bytes", 0)
            )

        expired = [k for k, s in self.series.items() if timestamp - s.last_seen > 3600]
        for k in expired:
            del self.series[k]
        self.name_to_key = {n: k for n, k in self.name_to_key.items() if k in self.series}

    def get_container_history(self, name_or_key, now, range_seconds=3600, since=0.0):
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
            return None

        timeline = {}
        for s in matching:
            cname = s.name
            pts = s.get_points(now, range_seconds=range_seconds, since=since)
            for pt in pts:
                t = pt['timestamp']
                bucket = round(t / 2.0) * 2.0 if now - t <= 300 else round(t / 20.0) * 20.0
                if bucket not in timeline:
                    timeline[bucket] = {'timestamp': bucket, 'total_cpu': 0.0, 'total_memory': 0, 'by_container': {}}
                entry = timeline[bucket]
                cpu_v = pt.get('cpu') or 0.0
                ram_v = pt.get('memory') or 0
                entry['total_cpu'] += cpu_v
                entry['total_memory'] += ram_v
                entry['by_container'][cname] = {'cpu': cpu_v, 'memory': ram_v}

        sorted_buckets = sorted(timeline.keys())
        points = [timeline[b] for b in sorted_buckets if b > max(now - range_seconds, since)]
        return {
            "stack": stack_name,
            "containers": [s.name for s in matching],
            "retention_seconds": 3600,
            "points": points,
            "cursor": points[-1]["timestamp"] if points else since,
            "reset": bool(points and since > points[-1]["timestamp"]),
        }

    def get_top_resources(self, range_seconds=3600, sort_by="cpu", limit=50, now=None):
        return self.tracker.get_top_containers(
            range_seconds=range_seconds,
            sort_by=sort_by,
            limit=limit,
            now=now,
            live_series=self.series,
        )

