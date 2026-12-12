"""Host sampling, retention, delta cursors, and actionable diagnostics."""
import json
import threading
from urllib.request import urlopen
from urllib.error import HTTPError
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from dockpit import app
from dockpit.history import HostSampler, TieredHistory


class SamplingTests(unittest.TestCase):
    def test_cpu_deltas_memory_and_missing_proc(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'stat').write_text('cpu  100 0 100 800 0 0 0 0\n')
            (root/'meminfo').write_text('MemTotal: 1000 kB\nMemAvailable: 250 kB\n')
            sampler = HostSampler()
            first = sampler.read(directory, 1)
            self.assertIsNone(first['host_cpu'])
            self.assertEqual(first['host_memory'], 75)
            (root/'stat').write_text('cpu  120 0 110 870 0 0 0 0\n')
            second = sampler.read(directory, 2)
            self.assertAlmostEqual(second['host_cpu'], 30)
            (root/'stat').unlink()
            (root/'meminfo').unlink()
            missing = sampler.read(directory, 3)
            self.assertIsNone(missing['host_cpu'])
            self.assertIsNone(missing['host_memory'])

    def test_fixed_capacity_retention_and_ten_second_averages(self):
        history = TieredHistory()
        for timestamp in range(1, 8001):
            history.append({'timestamp':timestamp, 'host_cpu':timestamp % 10, 'host_memory':None})
        points = history.points(8000)
        self.assertLessEqual(len(history), 630)
        self.assertEqual(len(history.recent), 300)
        self.assertTrue(all(p['timestamp'] > 4400 for p in points))
        self.assertEqual(points[-1]['timestamp'], 8000)
        full_bucket = next(p for p in points if p['timestamp'] == 6000)
        self.assertEqual(full_bucket['host_cpu'], 4.5)
        self.assertIsNone(full_bucket['host_memory'])
        self.assertEqual([p['timestamp'] for p in history.points(8000, since=7997)], [7998,7999,8000])
        history.append({'timestamp':8000, 'host_cpu':99})
        self.assertEqual(history.points(8000)[-1]['host_cpu'], 0)

    def test_host_sampler_does_not_call_docker_or_hardware_inventory(self):
        with patch.object(app, 'fetch_docker_metrics') as docker, patch.object(app, 'get_system_metrics') as inventory, patch.object(app, 'history', TieredHistory()), patch.object(app, 'host_sample', {}):
            app.sample_host_once()
            self.assertTrue(app.host_sample)
            self.assertEqual(len(app.history), 1)
            docker.assert_not_called()
            inventory.assert_not_called()

    def test_poll_failure_is_timed_and_keeps_last_snapshot(self):
        with patch.object(app, 'fetch_docker_metrics', side_effect=OSError()), patch.object(app, 'cached_data', {'timestamp':123}), patch.object(app, 'poll_status', {}):
            self.assertFalse(app.poll_once())
            self.assertEqual(app.cached_data['timestamp'], 123)
            self.assertGreaterEqual(app.poll_status['poll_timing']['last_ms'], 0)
            self.assertIn('ram_bytes', app.poll_status['process'])

    def test_history_api_delta_cursor_reset_and_validation(self):
        now = time.time()
        history = TieredHistory()
        history.extend([{'timestamp':now-1,'host_cpu':10,'host_memory':20}, {'timestamp':now,'host_cpu':30,'host_memory':40}])
        server = app.ThreadingHTTPServer(('127.0.0.1', 0), app.DockerCockpitHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f'http://127.0.0.1:{server.server_port}/api/history'
        try:
            with patch.object(app, 'history', history), patch.object(app, 'cached_data', {'system': {'cpus':8, 'mem_total_bytes':16 * 1024**3}}), patch.object(app, 'host_sample', {}):
                with urlopen(url) as response:
                    first = json.load(response)
                self.assertEqual(len(first['points']), 2)
                self.assertEqual(first['capacity'], {'cpu_threads':8, 'memory_bytes':16 * 1024**3})
                with urlopen(url + '?since=' + str(first['cursor'])) as response:
                    self.assertEqual(json.load(response)['points'], [])
                with urlopen(url + '?since=' + str(now + 1)) as response:
                    reset = json.load(response)
                self.assertTrue(reset['reset'])
                self.assertEqual(len(reset['points']), 2)
                for cursor in ['nan', '-1', 'inf', 'bad']:
                    with self.assertRaises(HTTPError) as error:
                        urlopen(url + '?since=' + cursor)
                    self.assertEqual(error.exception.code, 400)
                    error.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_html_edits_are_served_without_restarting(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            page = root / 'index.html'
            page.write_text('<html>First version</html>')
            server = app.ThreadingHTTPServer(('127.0.0.1', 0), app.DockerCockpitHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(app, 'STATIC_DIR', root):
                    url = f'http://127.0.0.1:{server.server_port}/'
                    with urlopen(url) as response:
                        self.assertIn(b'First version', response.read())
                        self.assertEqual(response.headers['Cache-Control'], 'no-store')
                    page.write_text('<html>Updated version</html>')
                    with urlopen(url) as response:
                        self.assertIn(b'Updated version', response.read())
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_missing_measurements_and_gpu_have_reasons_and_fixes(self):
        data = {'system': {'gpu': {'devices':[{'name':'Intel iGPU','vendor':'Intel'}]}}, 'hidden_containers':2, 'inventory_total':5}
        with patch('dockpit.app.os.path.exists', return_value=False):
            diagnostics = app.diagnostics_payload(data, {'last_error':'Docker access failed'}, True, [])
        for measurement in diagnostics['measurements'].values():
            self.assertFalse(measurement['ok'])
            self.assertTrue(measurement['reason'])
            self.assertTrue(measurement['hint'])
        self.assertIn('/dev/dri', diagnostics['measurements']['GPU']['hint'])
        self.assertEqual((diagnostics['hidden_containers'],diagnostics['total_containers']), (2,5))
        self.assertTrue(diagnostics['last_error_hint'])

    def test_container_and_stack_history_recording_and_endpoints(self):
        from dockpit.history import ContainerHistoryRecorder
        recorder = ContainerHistoryRecorder()
        now = time.time()
        # Row with compose project + service survives recreate
        rows1 = [
            {'name': 'web_1', 'compose_project': 'proj', 'service': 'web', 'stack': 'proj', 'cpu_perc': 10.0, 'mem_used_bytes': 100 * 1024**2, 'mem_limit_bytes': 512 * 1024**2},
            {'name': 'db_1', 'compose_project': 'proj', 'service': 'db', 'stack': 'proj', 'cpu_perc': 20.0, 'mem_used_bytes': 200 * 1024**2, 'mem_limit_bytes': 0},
        ]
        recorder.record_snapshot(rows1, now - 10)

        # Container is recreated with new container name 'web_2'
        rows2 = [
            {'name': 'web_2', 'compose_project': 'proj', 'service': 'web', 'stack': 'proj', 'cpu_perc': 15.0, 'mem_used_bytes': 110 * 1024**2, 'mem_limit_bytes': 512 * 1024**2},
            {'name': 'db_1', 'compose_project': 'proj', 'service': 'db', 'stack': 'proj', 'cpu_perc': 25.0, 'mem_used_bytes': 210 * 1024**2, 'mem_limit_bytes': 0},
        ]
        recorder.record_snapshot(rows2, now)

        # Key 'proj/web' has 2 samples, history survived recreate
        hist = recorder.get_container_history('web_2', now)
        self.assertIsNotNone(hist)
        self.assertEqual(hist['key'], 'proj/web')
        self.assertEqual(len(hist['points']), 2)
        self.assertEqual(hist['mem_limit_bytes'], 512 * 1024**2)

        # Stack query sums series at read time
        stack_hist = recorder.get_stack_history('proj', now)
        self.assertIsNotNone(stack_hist)
        self.assertEqual(set(stack_hist['containers']), {'web_2', 'db_1'})
        self.assertTrue(len(stack_hist['points']) >= 1)
        latest_pt = stack_hist['points'][-1]
        self.assertAlmostEqual(latest_pt['total_cpu'], 40.0)
        self.assertEqual(latest_pt['total_memory'], 320 * 1024**2)

        # Dropping series inactive for >1h
        old_time = now + 3601
        recorder.record_snapshot([{'name': 'new_1', 'compose_project': 'proj', 'service': 'new', 'stack': 'proj', 'cpu_perc': 5.0, 'mem_used_bytes': 50 * 1024**2}], old_time)
        self.assertNotIn('proj/web', recorder.series)
        self.assertNotIn('proj/db', recorder.series)
        self.assertIn('proj/new', recorder.series)

        # HTTP API endpoints
        server = app.ThreadingHTTPServer(('127.0.0.1', 0), app.DockerCockpitHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f'http://127.0.0.1:{server.server_port}'
        try:
            with patch.object(app, 'container_history', recorder), patch.object(app, 'cached_data', {'system': {'cpus': 4, 'mem_total_bytes': 1024**3}}):
                # Container endpoint
                with urlopen(f'{url}/api/history/container?name=new_1') as res:
                    cdata = json.load(res)
                    self.assertEqual(cdata['name'], 'new_1')
                    self.assertEqual(len(cdata['points']), 1)
                    self.assertEqual(cdata['capacity']['cpu_threads'], 4)

                # Stack endpoint - case insensitive matching
                with urlopen(f'{url}/api/history/stack?name=proj') as res:
                    sdata = json.load(res)
                    self.assertEqual(sdata['stack'], 'proj')
                    self.assertIn('new_1', sdata['containers'])

                with urlopen(f'{url}/api/history/stack?name=Proj') as res:
                    sdata = json.load(res)
                    self.assertEqual(sdata['stack'], 'Proj')
                    self.assertIn('new_1', sdata['containers'])

                # Stack endpoint with container_names param
                with urlopen(f'{url}/api/history/stack?name=custom-stack&containers=new_1') as res:
                    sdata = json.load(res)
                    self.assertEqual(sdata['stack'], 'custom-stack')
                    self.assertIn('new_1', sdata['containers'])

                # Container endpoint - leading slash and case insensitivity
                with urlopen(f'{url}/api/history/container?name=/new_1') as res:
                    cdata = json.load(res)
                    self.assertEqual(cdata['name'], 'new_1')

                with urlopen(f'{url}/api/history/container?name=New_1') as res:
                    cdata = json.load(res)
                    self.assertEqual(cdata['name'], 'new_1')

                # Known in cached_data but empty history returns 200 with points: []
                with patch.object(app, 'cached_data', {
                    'system': {'cpus': 4, 'mem_total_bytes': 1024**3},
                    'stacks': {
                        'Sourcehub-console': {
                            'name': 'Sourcehub-console',
                            'containers': [{'name': 'sourcehub-console_web_1', 'stack': 'sourcehub-console'}]
                        }
                    }
                }):
                    with urlopen(f'{url}/api/history/stack?name=Sourcehub-console') as res:
                        empty_stack = json.load(res)
                        self.assertEqual(empty_stack['points'], [])
                        self.assertIn('sourcehub-console_web_1', empty_stack['containers'])

                    with urlopen(f'{url}/api/history/container?name=sourcehub-console_web_1') as res:
                        empty_cont = json.load(res)
                        self.assertEqual(empty_cont['points'], [])
                        self.assertEqual(empty_cont['name'], 'sourcehub-console_web_1')

                # Test /api/stats/top endpoint
                with urlopen(f'{url}/api/stats/top?range=3600&sort=cpu') as res:
                    top_stats = json.load(res)
                    self.assertEqual(top_stats['range_label'], '1 hour')
                    self.assertIn('containers', top_stats)
                    self.assertGreaterEqual(len(top_stats['containers']), 1)
                    names = [c['name'] for c in top_stats['containers']]
                    self.assertIn('db_1', names)
                    first_c = top_stats['containers'][0]
                    self.assertEqual(first_c['name'], 'db_1')
                    self.assertGreater(first_c['avg_cpu'], 0)
                    self.assertIn('max_cpu', first_c)
                    self.assertIn('avg_mem_formatted', first_c)

                # Test 24h, 7d, 30d range labels and sort modes
                for r_sec, expected_label in [(86400, '24 hours'), (604800, '7 days'), (2592000, '30 days'), (0, 'All')]:
                    with urlopen(f'{url}/api/stats/top?range={r_sec}&sort=mem') as res:
                        data = json.load(res)
                        self.assertEqual(data['range_label'], expected_label)
                        self.assertEqual(data['sort'], 'mem')

                # Test invalid range/sort parameter validation
                with self.assertRaises(HTTPError) as err:
                    urlopen(f'{url}/api/stats/top?range=invalid')
                self.assertEqual(err.exception.code, 400)
                err.exception.close()

                # 404 for unknown container/stack
                with self.assertRaises(HTTPError) as err:
                    urlopen(f'{url}/api/history/container?name=nonexistent')
                self.assertEqual(err.exception.code, 404)
                err.exception.close()

                with self.assertRaises(HTTPError) as err:
                    urlopen(f'{url}/api/history/stack?name=nonexistent')
                self.assertEqual(err.exception.code, 404)
                err.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_helper_and_non_running_containers_do_not_pollute_rollups_or_series(self):
        from dockpit.history import ContainerHistoryRecorder
        with patch.dict('os.environ', {'DOCKPIT_HIDE_PREFIXES': 'helper-guard-'}):
            recorder = ContainerHistoryRecorder(db_path=":memory:")
            now = time.time()
            bucket = int((now - 600) // 300 * 300)

            def seed(conn):
                conn.execute("""
                    INSERT INTO container_rollups (
                        bucket_timestamp, container_key, container_name, stack, service, image,
                        cpu_sum, cpu_max, cpu_count, mem_sum, mem_max, mem_limit, mem_count,
                        last_state, last_seen
                    ) VALUES
                        (?, 'web/web', 'helper-guard-abc', 'web', 'web', 'img', 15.0, 15.0, 1, 1000, 1000, 2000, 1, 'created', ?),
                        (?, 'standalone/helper-guard-xyz', 'helper-guard-xyz', 'Standalone', 'helper-guard-xyz', 'img', 0.0, 0.0, 1, 0, 0, 0, 1, 'created', ?),
                        (?, 'standalone/old-transition', 'old-transition', 'Standalone', 'old-transition', 'img', 0.0, 0.0, 1, 0, 0, 0, 1, 'exited', ?)
                """, (bucket, now - 600, bucket, now - 600, bucket, now - 600))

            recorder.tracker._execute(seed)

            rows = [
                {'name': 'web', 'compose_project': 'web', 'service': 'web', 'stack': 'web', 'state': 'running', 'cpu_perc': 15.0, 'mem_used_bytes': 1000, 'mem_limit_bytes': 2000},
                {'name': 'helper-guard-abc', 'compose_project': 'web', 'service': 'web', 'stack': 'web', 'state': 'created', 'cpu_perc': 0.0, 'mem_used_bytes': 0, 'mem_limit_bytes': 2000},
                {'name': 'stopped_worker', 'compose_project': 'demo', 'service': 'worker', 'stack': 'demo', 'state': 'exited', 'cpu_perc': 0.0, 'mem_used_bytes': 0, 'mem_limit_bytes': 0},
            ]
            recorder.record_snapshot(rows, now)

            self.assertEqual(set(recorder.series.keys()), {'web/web'})
            self.assertIsNone(recorder.get_container_history('helper-guard-abc', now))
            self.assertIsNone(recorder.get_container_history('stopped_worker', now))

            top = recorder.get_top_resources(range_seconds=0, now=now)
            self.assertEqual(top['total_containers'], 1)
            entry = top['containers'][0]
            self.assertEqual(entry['key'], 'web/web')
            self.assertEqual(entry['name'], 'web')
            self.assertEqual(entry['state'], 'running')
            self.assertEqual(entry['avg_cpu'], 15.0)

    def test_gpu_host_rollups_stack_grouping_and_sqlite_long_range_series(self):
        from dockpit.history import ContainerHistoryRecorder
        recorder = ContainerHistoryRecorder(db_path=":memory:")
        now = time.time()
        b1 = int((now - 7200) // 300 * 300)
        b2 = int((now - 3600) // 300 * 300)
        system = {'host_cpu_pct': 34.5, 'mem_pct': 48.0, 'gpu': {'utilization_pct': 62.0, 'memory_used_bytes': 4 * 1024**3}}

        rows1 = [
            {'name': 'ollama', 'compose_project': 'ai', 'service': 'ollama', 'stack': 'AI', 'state': 'running', 'cpu_perc': 80.0, 'mem_used_bytes': 2 * 1024**3, 'mem_limit_bytes': 8 * 1024**3, 'gpu_perc': 62.0, 'gpu_memory_bytes': 4 * 1024**3},
            {'name': 'webui', 'compose_project': 'ai', 'service': 'webui', 'stack': 'AI', 'state': 'running', 'cpu_perc': 10.0, 'mem_used_bytes': 512 * 1024**2, 'mem_limit_bytes': 2 * 1024**3, 'gpu_perc': 0.0, 'gpu_memory_bytes': 0},
        ]
        recorder.record_snapshot(rows1, b1 + 30, system=system)
        recorder.record_snapshot(rows1, b2 + 30, system=system)
        recorder.tracker.flush()

        # Host 24h SQLite series
        host_24h = recorder.tracker.get_host_history_series(now, range_seconds=86400)
        self.assertGreaterEqual(len(host_24h), 2)
        self.assertAlmostEqual(host_24h[-1]['host_gpu'], 62.0)
        self.assertEqual(host_24h[-1]['host_vram'], 4 * 1024**3)

        # Container & Stack 24h SQLite series
        c_24h = recorder.get_container_history('ollama', now, range_seconds=86400)
        self.assertIsNotNone(c_24h)
        self.assertGreaterEqual(len(c_24h['points']), 2)
        self.assertAlmostEqual(c_24h['points'][-1]['gpu'], 62.0)

        s_24h = recorder.get_stack_history('AI', now, range_seconds=86400)
        self.assertIsNotNone(s_24h)
        self.assertGreaterEqual(len(s_24h['points']), 2)
        self.assertAlmostEqual(s_24h['points'][-1]['total_cpu'], 90.0)
        self.assertAlmostEqual(s_24h['points'][-1]['total_gpu'], 62.0)

        # Stack-grouped top ranking & GPU sorting
        top_stacks = recorder.get_top_resources(range_seconds=86400, sort_by='gpu', group_by='stack', now=now)
        self.assertEqual(top_stacks['group_by'], 'stack')
        self.assertTrue(top_stacks['has_gpu'])
        self.assertEqual(len(top_stacks['items']), 1)
        ai_stack = top_stacks['items'][0]
        self.assertEqual(ai_stack['name'], 'AI')
        self.assertEqual(ai_stack['container_count'], 2)
        self.assertAlmostEqual(ai_stack['avg_cpu'], 90.0)
        self.assertAlmostEqual(ai_stack['avg_gpu'], 62.0)

        # HTTP endpoint check for /api/stats/top?group_by=stack&sort=gpu and /api/history?range=86400
        server = app.ThreadingHTTPServer(('127.0.0.1', 0), app.DockerCockpitHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f'http://127.0.0.1:{server.server_port}'
            with patch.object(app, 'container_history', recorder), patch.object(app, 'cached_data', {'system': {'cpus': 8, 'mem_total_bytes': 16 * 1024**3}}):
                with urlopen(f'{url}/api/stats/top?range=86400&group_by=stack&sort=gpu') as res:
                    payload = json.load(res)
                    self.assertEqual(payload['group_by'], 'stack')
                    self.assertEqual(payload['sort'], 'gpu')
                    self.assertEqual(payload['items'][0]['name'], 'AI')
                with urlopen(f'{url}/api/history?range=86400') as res:
                    hpayload = json.load(res)
                    self.assertEqual(hpayload['source'], 'sqlite')
                    self.assertGreaterEqual(len(hpayload['points']), 2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
