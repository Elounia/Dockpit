"""Fixed-memory host history; independent of Docker collection and HTTP clients."""
import math
import time
from array import array
from collections import deque
from pathlib import Path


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


class ContainerHistoryRecorder:
    def __init__(self):
        self.series = {}
        self.name_to_key = {}
        self.base_time = time.time()

    def record_snapshot(self, rows, timestamp):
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
