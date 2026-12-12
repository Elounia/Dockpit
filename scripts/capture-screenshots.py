"""Capture representative Dockpit screenshots in Chromium using synthetic, non-private data.

Requires Playwright and its Chromium browser. Run from any directory with:
    python3 scripts/capture-screenshots.py
No Docker connection or production data is used.
"""
import math
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import dockpit.app as app
from dockpit.history import ContainerHistoryRecorder

GIB = 1024**3
MIB = 1024**2


def sample_data():
    system = {
        'cpus': 16, 'host_cpu_pct': 34.2, 'mem_pct': 46.8,
        'mem_total_bytes': 32 * GIB, 'mem_used_bytes': int(15.0 * GIB),
        'mem_total_formatted': '32.0 GiB', 'mem_used_formatted': '15.0 GiB',
        'uptime_str': '18d 6h 42m',
        'availability': {'cpu': True, 'memory': True, 'storage': True},
        'root_disk': {'total_bytes': 1000 * 1000**3, 'used_bytes': 312 * 1000**3,
                      'free_bytes': 688 * 1000**3, 'pct': 31.2},
        'data_disk': {'total_bytes': 4000 * 1000**3, 'used_bytes': 1420 * 1000**3,
                      'free_bytes': 2580 * 1000**3, 'pct': 35.5},
        'gpu': {'utilization_pct': 54.0, 'memory_used_bytes': int(5.3 * GIB),
                'memory_total_bytes': 12 * GIB,
                'devices': [{'id': 'GPU-demo', 'name': 'NVIDIA GeForce RTX 3060',
                             'vendor': 'NVIDIA', 'utilization_pct': 54.0,
                             'memory_used_bytes': int(5.3 * GIB),
                             'memory_total_bytes': 12 * GIB,
                             'temperature_c': 61.0, 'power_w': 118.4}]},
    }
    # stack, container, image, CPU (Docker %), memory (MiB), health, gpu%, vram MiB, ports
    specs = [
        ('AI Services', 'ollama', 'ollama/ollama:latest', 184.5, 4280, 'healthy', 41.0, 4200, '127.0.0.1:11434->11434/tcp'),
        ('AI Services', 'open-webui', 'ghcr.io/open-webui/open-webui:main', 14.2, 740, 'healthy', 0.0, 0, '127.0.0.1:3000->8080/tcp'),
        ('Media', 'jellyfin', 'jellyfin/jellyfin:latest', 72.8, 1340, 'healthy', 13.0, 1120, '127.0.0.1:8096->8096/tcp'),
        ('Media', 'sonarr', 'lscr.io/linuxserver/sonarr:latest', 4.1, 312, 'healthy', 0.0, 0, ''),
        ('Media', 'radarr', 'lscr.io/linuxserver/radarr:latest', 2.6, 268, 'healthy', 0.0, 0, ''),
        ('Databases', 'postgres', 'postgres:17-alpine', 21.4, 1580, 'healthy', None, None, ''),
        ('Databases', 'redis', 'redis:7-alpine', 4.8, 142, 'healthy', None, None, ''),
        ('Monitoring', 'prometheus', 'prom/prometheus:latest', 11.2, 620, 'healthy', None, None, '127.0.0.1:9090->9090/tcp'),
        ('Monitoring', 'grafana', 'grafana/grafana:latest', 3.4, 248, 'healthy', None, None, '127.0.0.1:3001->3000/tcp'),
        ('Proxy & Security', 'traefik', 'traefik:v3', 3.1, 112, 'healthy', None, None, '0.0.0.0:443->443/tcp'),
        ('Proxy & Security', 'authelia', 'authelia/authelia:latest', 1.4, 96, 'healthy', None, None, ''),
        ('Backups', 'restic-backup', 'restic/restic:latest', 0.0, 0, 'exited', None, None, ''),
    ]
    rows = []
    for stack, name, image, cpu, memory, health, gpu_pct, vram_mib, ports in specs:
        state = 'exited' if health == 'exited' else 'running'
        row = app.container_metadata({
            'Id': name.ljust(64, '0'), 'Names': ['/' + name], 'Image': image,
            'State': state,
            'Status': 'Exited (0) 3 hours ago' if state == 'exited' else 'Up 18 days (healthy)',
            'Labels': {
                'dockpit.stack': stack,
                'com.docker.compose.project': stack.lower().replace(' ', '-'),
                'com.docker.compose.service': name,
            },
        })
        row.update(cpu_perc=cpu, mem_used_bytes=memory * MIB,
                   mem_used_formatted=app.format_bytes(memory * MIB),
                   mem_limit_bytes=8 * GIB, mem_limit_formatted='8.0 GiB',
                   mem_perc=memory / 8192 * 100, has_custom_limit=True,
                   stats_available=state == 'running', pids=18 if memory else 0,
                   ports=ports,
                   net_rx='1.8 GiB', net_tx='420.0 MiB', block_read='92.0 MiB',
                   block_write='184.0 MiB',
                   gpu_perc=gpu_pct,
                   gpu_memory_bytes=(vram_mib * MIB) if vram_mib is not None else None,
                   gpu_stats_available=gpu_pct is not None or vram_mib is not None)
        rows.append(row)
    with patch.object(app, 'attach_container_gpu'):
        return app.aggregate_snapshot(rows, system, 'socket'), rows


def seed_7d_rollups(recorder, rows, now):
    """Populate realistic 7-day 5-minute rollups in an isolated in-memory tracker."""
    start_bucket = int((now - 7 * 86400) // 300 * 300)
    end_bucket = int(now // 300 * 300)
    buckets = range(start_bucket, end_bucket + 1, 1800)  # 30-min steps for fast seeding

    def seed_conn(conn):
        for b in buckets:
            phase = (b - start_bucket) / 3600.0
            wave = 0.5 + 0.5 * math.sin(phase / 3.2)
            spike = 1.6 if int(phase) % 19 == 0 else 1.0
            h_cpu = round(min(92.0, 22.0 + 18.0 * wave * spike + 4.0 * math.sin(phase * 1.3)), 1)
            h_mem = round(43.0 + 5.5 * math.sin(phase / 9.0), 1)
            h_gpu = round(min(95.0, 18.0 + 38.0 * wave * spike), 1)
            h_vram = int((3.4 + 2.2 * wave) * GIB)
            conn.execute("""
                INSERT INTO host_rollups (
                    bucket_timestamp, cpu_sum, cpu_max, cpu_count,
                    mem_sum, mem_max, mem_count,
                    gpu_sum, gpu_max, gpu_count,
                    vram_sum, vram_max, vram_count
                ) VALUES (?, ?, ?, 1, ?, ?, 1, ?, ?, 1, ?, ?, 1)
            """, (b, h_cpu, h_cpu * 1.15, h_mem, h_mem + 1.5, h_gpu, min(100.0, h_gpu * 1.1), h_vram, h_vram))

            for r in rows:
                if r['state'] != 'running':
                    continue
                c_cpu = round(r['cpu_perc'] * (0.65 + 0.55 * wave) * (spike if r['name'] in ('ollama', 'jellyfin') else 1.0), 1)
                c_mem = int(r['mem_used_bytes'] * (0.9 + 0.14 * math.sin(phase / 7.0)))
                g_pct = r.get('gpu_perc')
                v_bytes = r.get('gpu_memory_bytes')
                has_g = g_pct is not None
                g_val = round(min(100.0, g_pct * (0.7 + 0.5 * wave) * spike), 1) if has_g else 0.0
                v_val = int(v_bytes * (0.85 + 0.15 * wave)) if v_bytes is not None else 0
                key = f"{r['compose_project']}/{r['service']}"
                conn.execute("""
                    INSERT INTO container_rollups (
                        bucket_timestamp, container_key, container_name, stack, service, image,
                        cpu_sum, cpu_max, cpu_count, mem_sum, mem_max, mem_limit, mem_count,
                        gpu_sum, gpu_max, gpu_count, vram_sum, vram_max, vram_count,
                        last_state, last_seen
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, 'running', ?)
                """, (
                    b, key, r['name'], r['stack'], r['service'], r['image'],
                    c_cpu, round(c_cpu * 1.25, 1), c_mem, int(c_mem * 1.12), r['mem_limit_bytes'],
                    g_val, min(100.0, round(g_val * 1.15, 1)), 1 if has_g else 0,
                    v_val, int(v_val * 1.08), 1 if v_bytes is not None else 0,
                    float(b + 120),
                ))

    recorder.tracker._execute(seed_conn)


def main():
    recorder = ContainerHistoryRecorder(db_path=':memory:')
    with patch.object(app, 'container_history', recorder):
        snapshot, rows = sample_data()
        app.cached_data = snapshot
        now = time.time()
        seed_7d_rollups(recorder, rows, now)
        app.history.clear()
        app.history.extend([
            {
                'timestamp': now - 300 + i,
                'host_cpu': 32.0 + 9.0 * math.sin(i / 22) + 3.5 * math.sin(i / 6),
                'host_memory': 46.5 + 1.4 * math.sin(i / 75),
                'host_gpu': 48.0 + 16.0 * math.sin(i / 28) + 4.0 * math.cos(i / 9),
                'host_vram': int(5.3 * GIB),
            }
            for i in range(301)
        ])
        app.poll_status.update(last_success=now, last_error=None, backend='socket')
        server = app.ThreadingHTTPServer(('127.0.0.1', 0), app.DockerCockpitHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, args=['--no-sandbox'])
                page = browser.new_page(viewport={'width': 1440, 'height': 960},
                                        device_scale_factor=2, reduced_motion='reduce')
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(f'http://127.0.0.1:{server.server_port}', wait_until='networkidle')
                page.evaluate('document.fonts.ready')
                page.wait_for_function("document.getElementById('sysCpu').textContent === '34.2%'")
                page.wait_for_timeout(450)
                assert page.locator('.stack-row').count() == 6
                assert page.locator('#dataWarning').is_hidden()
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                # Expand AI Services stack so GPU/VRAM + stack hierarchy is visible
                page.locator('.stack-row').first.click()
                page.wait_for_timeout(250)
                page.mouse.move(0, 0)
                page.screenshot(path=str(ROOT / 'assets/screenshot-overview.png'), full_page=True)

                # Switch to History view (By Stack, 7d) and capture
                page.locator('#navHistory').click()
                page.wait_for_function("() => !document.getElementById('historyView').hidden")
                page.wait_for_function("() => Boolean(document.querySelector('.stats-card'))")
                page.locator('[data-stats-range="604800"]').click()
                page.wait_for_function("() => document.querySelector('[data-stats-range=\"604800\"]')?.getAttribute('aria-pressed') === 'true'")
                page.wait_for_timeout(500)
                page.mouse.move(0, 0)
                page.screenshot(path=str(ROOT / 'assets/screenshot-history.png'), full_page=True)
                assert not errors, errors
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
    print('Captured overview and history Chromium screenshots with sample data; no browser errors.')


if __name__ == '__main__':
    main()
