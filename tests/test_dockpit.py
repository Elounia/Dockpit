"""
Unit and regression tests for Dockpit.
Verifies health checks, metrics normalization, read-only API security,
server-side secret stripping, and injection prevention.
"""

import json
import io
import os
import tempfile
import sys
from pathlib import Path
import subprocess
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import dockpit.app as monitor


def system_fixture():
    return {'cpus': 12, 'mem_total_bytes': 48 * 1024**3, 'host_cpu_pct': 20, 'mem_pct': 30, 'availability': {'cpu': True, 'memory': True, 'storage': True}}


def container_fixture(name='known', state='running', status='Up 1 hour (healthy)', labels=None):
    return {'Id': name.ljust(64, 'a'), 'Names': ['/' + name], 'Image': 'demo:1', 'Labels': labels or {'com.docker.compose.project': 'demo'}, 'State': state, 'Status': status}


class MetricsTests(unittest.TestCase):
    def test_stack_labels_take_precedence_over_compose_and_swarm(self):
        labels = {'dockpit.stack': ' Games ', 'com.docker.compose.project': 'demo', 'com.docker.stack.namespace': 'swarm'}
        row = monitor.container_metadata(container_fixture(labels=labels))
        self.assertEqual((row['stack'], row['stack_source'], row['compose_project']), ('Games', 'label', 'demo'))
        labels['dockpit.stack'] = ' '
        self.assertEqual(monitor.container_metadata(container_fixture(labels=labels))['stack'], 'demo')
        del labels['com.docker.compose.project']
        row = monitor.container_metadata(container_fixture(labels=labels))
        self.assertEqual((row['stack'], row['stack_source']), ('swarm', 'swarm'))

    def test_automatic_image_groups_preserve_explicit_projects(self):
        def row(name, image, labels=None):
            c = container_fixture(name)
            c.update(Image=image, Labels=labels or {})
            return monitor.container_metadata(c)
        rows = [row('AMP_Valheim01', 'cubecoders/ampbase:debian'),
                row('AMP_Enshrouded01', 'cubecoders/ampbase@sha256:abcd'),
                row('worker1', 'localhost:5000/team/worker:1'),
                row('worker2', 'localhost:5000/team/worker:2'),
                row('other-worker', 'other/worker:1'),
                row('web1', 'docker.io/library/nginx:1'), row('web2', 'nginx:2'),
                row('redis1', 'redis:1', {'com.docker.compose.project': 'first'}),
                row('redis2', 'redis:1', {'com.docker.compose.project': 'second'}),
                row('unknown1', 'sha256:abcd'), row('unknown2', 'sha256:abcd')]
        monitor.group_standalone_containers(rows)
        stacks = {r['name']: r['stack'] for r in rows}
        self.assertEqual(stacks['AMP_Valheim01'], 'AMP')
        self.assertEqual(stacks['AMP_Enshrouded01'], 'AMP')
        self.assertEqual(rows[0]['stack_source'], 'image')
        self.assertEqual(stacks['worker1'], stacks['worker2'])
        self.assertEqual(stacks['worker1'], 'localhost:5000/team/worker')
        self.assertEqual(stacks['other-worker'], 'Standalone')
        self.assertEqual(stacks['web1'], stacks['web2'])
        self.assertEqual((stacks['redis1'], stacks['redis2']), ('first', 'second'))
        self.assertEqual(stacks['unknown1'], 'Standalone')

    def test_inferred_stack_cannot_merge_with_explicit_stack(self):
        rows = [{'stack': 'AMP', 'stack_source': 'compose'},
                {'stack': 'Standalone', 'stack_source': 'standalone', 'image': 'cubecoders/ampbase:debian'}]
        monitor.group_standalone_containers(rows)
        self.assertEqual(rows[1]['stack'], 'Image: AMP')

    def test_image_grouping_matches_in_socket_and_cli_snapshots(self):
        containers = [dict(container_fixture(name, 'exited', 'Exited (0)'), Image='cubecoders/ampbase:debian', Labels={}) for name in ('AMP_one', 'AMP_two')]
        cli_containers = [dict(ID=c['Id'], Names=c['Names'][0], Image=c['Image'], Labels='', State=c['State'], Status=c['Status']) for c in containers]
        with patch.object(monitor, 'get_system_metrics', return_value=system_fixture()), patch.object(monitor, 'docker_json', return_value=containers):
            socket = monitor._fetch_docker_metrics_socket()
        responses = [subprocess.CompletedProcess([], 0, '\n'.join(map(json.dumps, rows))) for rows in (cli_containers, [])]
        with patch.object(monitor, 'get_system_metrics', return_value=system_fixture()), patch.object(monitor.subprocess, 'run', side_effect=responses):
            cli = monitor._fetch_docker_metrics_subprocess()
        for data in (socket, cli):
            self.assertEqual(data['total_stacks'], 1)
            self.assertEqual(data['stacks']['AMP']['total_containers'], 2)
            self.assertEqual({c['stack_source'] for c in data['stacks']['AMP']['containers']}, {'image'})

    def test_health_stopped_containers_and_whole_host_cpu(self):
        containers = [
            dict(Names=['broken'], ID='abc123456789', State='running', Status='Up 1 hour (unhealthy)', Labels='com.docker.compose.project=demo'),
            dict(Names=['worker'], ID='def456789012', State='running', Status='Up 1 hour', Labels='com.docker.compose.project=demo'),
            dict(Names=['stopped'], ID='aaa111222333', State='exited', Status='Exited (0)', Labels='com.docker.compose.project=demo'),
        ]
        stats = [dict(Name='broken', CPUPerc='120.00%', MemUsage='1GiB / 4GiB', MemPerc='25%', PIDs='3')]
        responses = [subprocess.CompletedProcess([], 0, '\n'.join(map(json.dumps, rows))) for rows in (containers, stats)]
        with patch.object(monitor.subprocess, 'run', side_effect=responses), \
             patch.object(monitor, 'get_system_metrics', return_value=system_fixture()):
            result = monitor._fetch_docker_metrics_subprocess()
        cs = {c['name']: c for c in result['stacks']['demo']['containers']}
        self.assertEqual(result['total_cpu_host_perc'], 10)
        self.assertEqual(result['unhealthy_containers'], 1)
        self.assertEqual(result['running_containers'], 2)
        self.assertEqual(result['total_containers'], 3)
        self.assertEqual(cs['broken']['health'], 'unhealthy')
        self.assertEqual(cs['worker']['health'], 'running')
        self.assertFalse(cs['worker']['stats_available'])
        self.assertEqual(cs['stopped']['health'], 'exited')
        self.assertEqual(cs['stopped']['mem_used_bytes'], 0)

    def test_empty_daemon_is_a_valid_snapshot(self):
        with patch.object(monitor.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '')):
            result = monitor._fetch_docker_metrics_subprocess()
        self.assertIsNotNone(result)
        self.assertEqual(result['stacks'], {})
        self.assertEqual(result['total_containers'], 0)

    def test_system_hardware_and_disk_details(self):
        sys_metrics = monitor.get_system_metrics()
        self.assertIn('details', sys_metrics)
        details = sys_metrics['details']
        self.assertIn('cpu', details)
        self.assertIn('memory', details)
        self.assertIn('storage', details)
        self.assertIn('docker', details)
        self.assertIn('devices', details['storage'])
        self.assertIsInstance(details['storage']['devices'], list)


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = monitor.ThreadingHTTPServer(('127.0.0.1', 0), monitor.DockerCockpitHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        monitor.cached_data = {
            'timestamp': time.time() - 60,
            'stacks': {
                'demo': {
                    'containers': [
                        dict(name='known', id='abc123', full_id='abc123456789')
                    ]
                }
            }
        }


class ApiTests(ServerTests):
    def test_dashboard_html_returns_200(self):
        with urlopen(self.url + '/') as res:
            self.assertEqual(res.status, 200)
            body = res.read().decode('utf-8')
            self.assertIn('Dockpit', body)
            self.assertIn('Host CPU', body)

    def test_stale_snapshot_is_marked(self):
        with urlopen(self.url + '/api/stats') as res:
            self.assertTrue(json.load(res)['stale'])

    def test_unknown_names_and_invalid_tail_never_invoke_docker(self):
        with patch.object(monitor.subprocess, 'run') as run:
            for path in ['/api/logs?name=--help', '/api/inspect?name=unknown', '/api/logs?name=known&tail=all']:
                with self.assertRaises(HTTPError) as error:
                    urlopen(self.url + path)
                self.assertEqual(error.exception.code, 400)
                error.exception.close()
            run.assert_not_called()

    def test_inspection_excludes_secrets(self):
        item = dict(
            Name='/known',
            State={'Status': 'running', 'Health': {'Status': 'healthy', 'Log': [{'Output': 'private_health_token'}]}},
            RestartCount=0,
            HostConfig={},
            Config={'Env': ['PASSWORD=super_secret_password', 'API_KEY=xyz123']}
        )
        with patch.object(monitor, 'docker_api_inspect', return_value=item):
            with urlopen(self.url + '/api/inspect?name=known') as res:
                body = res.read().decode('utf-8')
        self.assertNotIn('super_secret_password', body)
        self.assertNotIn('API_KEY', body)
        self.assertNotIn('Env', body)
        self.assertNotIn('private_health_token', body)
        self.assertIn('Resources', body)

    def test_logs_are_capped(self):
        with patch.object(monitor, 'docker_api_logs', return_value='sample log stream') as run:
            with urlopen(self.url + '/api/logs?name=known&tail=99999') as res:
                self.assertEqual(res.read(), b'sample log stream')
        run.assert_called_once_with('known', 500, False)


class SocketTests(unittest.TestCase):
    def test_socket_includes_stopped_and_unhealthy_containers(self):
        containers = [container_fixture('broken', status='Up (unhealthy)'), container_fixture('stopped', 'exited', 'Exited (1)')]
        stats = {'cpu_stats': {'cpu_usage': {'total_usage': 200}, 'system_cpu_usage': 1000, 'online_cpus': 12}, 'precpu_stats': {'cpu_usage': {'total_usage': 100}, 'system_cpu_usage': 0}, 'memory_stats': {'usage': 2000, 'stats': {'inactive_file': 500}, 'limit': 4000}}
        def docker(path, *args):
            return containers if path.startswith('/containers/json') else stats
        monitor._container_cpu_cache.clear()
        with patch.object(monitor, 'get_system_metrics', return_value=system_fixture()), patch.object(monitor, 'docker_json', side_effect=docker) as request:
            result = monitor._fetch_docker_metrics_socket()
        rows = {row['name']: row for row in result['stacks']['demo']['containers']}
        self.assertEqual(result['total_containers'], 2)
        self.assertEqual(set(rows), {'broken', 'stopped'})
        self.assertEqual(rows['broken']['health'], 'unhealthy')
        self.assertEqual(result['unhealthy_containers'], 1)
        self.assertEqual(result['total_cpu_host_perc'], 10)
        self.assertEqual(rows['broken']['mem_used_bytes'], 1500)
        self.assertFalse(rows['stopped']['stats_available'])
        self.assertEqual(rows['stopped']['health'], 'exited')
        self.assertEqual(request.call_count, 2)

    def test_missing_stats_are_not_reported_as_available(self):
        with patch.object(monitor, 'docker_json', side_effect=OSError('unavailable')):
            row = monitor.fetch_single_container_stats(container_fixture(), 10000, 12)
        self.assertFalse(row['stats_available'])
        self.assertEqual(row['cpu_perc'], 0)

    def test_schema_matches_cli_and_empty_daemon(self):
        with patch.object(monitor, 'get_system_metrics', return_value=system_fixture()), patch.object(monitor, 'docker_json', return_value=[]):
            socket = monitor._fetch_docker_metrics_socket()
        with patch.object(monitor, 'get_system_metrics', return_value=system_fixture()), patch.object(monitor.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '')):
            cli = monitor._fetch_docker_metrics_subprocess()
        self.assertEqual(set(socket), set(cli))
        self.assertEqual(cli['docker_total_cpu'], 0)
        self.assertIn('system', cli)

    def test_socket_failure_uses_cli_when_available(self):
        with patch.object(monitor.os.path, 'exists', return_value=True), patch.object(monitor.shutil, 'which', return_value='/usr/bin/docker'), patch.object(monitor, '_fetch_docker_metrics_socket', side_effect=OSError()), patch.object(monitor, '_fetch_docker_metrics_subprocess', return_value={'backend': 'cli'}) as cli:
            self.assertEqual(monitor.fetch_docker_metrics()['backend'], 'cli')
            cli.assert_called_once()

    def test_labels_validate_url_and_icon(self):
        row = monitor.container_metadata(container_fixture(labels={'dockpit.name': '<test>', 'dockpit.url': 'javascript:alert(1)', 'dockpit.icon': 'fa-x" onclick="bad'}))
        self.assertEqual(row['display_name'], '<test>')
        self.assertEqual(row['url'], '')
        self.assertEqual(row['icon'], 'fa-cube')
        row = monitor.container_metadata(container_fixture(labels={'dockpit.url': 'https://example.com/app'}))
        self.assertEqual(row['url'], 'https://example.com/app')

    def test_container_display_name_capitalized(self):
        row = monitor.container_metadata(container_fixture(name='nginx_web', labels={}))
        self.assertEqual(row['display_name'], 'Nginx_web')
        row = monitor.container_metadata(container_fixture(name='redis', labels={'dockpit.name': 'redis-cache'}))
        self.assertEqual(row['display_name'], 'Redis-cache')

    def test_hidden_containers_are_excluded(self):
        with patch.object(monitor, 'get_system_metrics', return_value=system_fixture()), patch.object(monitor, 'docker_json', return_value=[container_fixture(labels={'dockpit.hide': 'true'})]):
            self.assertEqual(monitor._fetch_docker_metrics_socket()['total_containers'], 0)

    def test_helper_and_stale_ephemeral_containers_are_filtered_and_queued_for_prune(self):
        now = time.time()
        app_running = container_fixture('web_app', 'running', 'Up 5 hours (healthy)', {'com.docker.compose.project': 'web', 'com.docker.compose.service': 'app'})
        guard_helper = container_fixture('helper-guard-123', 'created', 'Created', {'custom.helper': 'true', 'com.docker.compose.project': 'web', 'com.docker.compose.service': 'app'})
        guard_helper['Created'] = now - 7200
        superseded = container_fixture('web_app-before-frontend', 'exited', 'Exited (0) 2 days ago', {'com.docker.compose.project': 'web', 'com.docker.compose.service': 'app'})
        oneoff = container_fixture('demo_run_1', 'exited', 'Exited (0) 15 minutes ago', {'com.docker.compose.project': 'demo', 'com.docker.compose.service': 'run', 'com.docker.compose.oneoff': 'true'})
        canary = container_fixture('demo-v289-test', 'exited', 'Exited (1) 2 hours ago', {'com.docker.compose.project': 'demo-canary', 'com.docker.compose.service': 'app-test'})
        long_stopped = container_fixture('old_worker', 'exited', 'Exited (0) 3 days ago', {'com.docker.compose.project': 'demo', 'com.docker.compose.service': 'worker'})
        fresh_stopped = container_fixture('fresh_worker', 'exited', 'Exited (0) 2 minutes ago', {'com.docker.compose.project': 'demo', 'com.docker.compose.service': 'fresh'})
        synthetic_stopped = container_fixture('synthetic', 'exited', 'Exited (1)', {'com.docker.compose.project': 'demo', 'com.docker.compose.service': 'other'})
        containers = [app_running, guard_helper, superseded, oneoff, canary, long_stopped, fresh_stopped, synthetic_stopped]

        def docker(path, *args):
            return containers if path.startswith('/containers/json') else {}

        with patch.object(monitor, 'HIDE_LABELS', ('custom.helper',)), patch.object(monitor, 'get_system_metrics', return_value=system_fixture()), patch.object(monitor, 'docker_json', side_effect=docker):
            result = monitor._fetch_docker_metrics_socket()

        visible_names = {c['name'] for s in result['stacks'].values() for c in s['containers']}
        self.assertEqual(visible_names, {'web_app', 'fresh_worker', 'synthetic'})
        self.assertEqual(result['running_containers'], 1)
        self.assertEqual(result['total_containers'], 3)
        self.assertEqual(result['hidden_containers'], 5)
        self.assertEqual(
            set(result['_stale_ids']),
            {superseded['Id'], oneoff['Id'], canary['Id'], long_stopped['Id']},
        )
        self.assertNotIn(guard_helper['Id'], result['_stale_ids'])

    def test_cli_filters_stale_created_and_poll_once_prunes_without_exposing_stale_ids(self):
        containers = [
            {'ID': 'run1', 'Names': 'app', 'Image': 'demo:1', 'Labels': 'com.docker.compose.project=demo,com.docker.compose.service=app', 'State': 'running', 'Status': 'Up 2 hours', 'RunningFor': '2 hours ago'},
            {'ID': 'abandoned1', 'Names': 'abandoned', 'Image': 'demo:1', 'Labels': '', 'State': 'created', 'Status': 'Created', 'RunningFor': '2 hours ago'},
            {'ID': 'guard1', 'Names': 'helper-guard-abc', 'Image': 'demo:1', 'Labels': 'dockpit.hide=true', 'State': 'created', 'Status': 'Created', 'RunningFor': '5 hours ago'},
        ]
        responses = [subprocess.CompletedProcess([], 0, '\n'.join(map(json.dumps, rows))) for rows in (containers, [])]
        with patch.object(monitor.subprocess, 'run', side_effect=responses), patch.object(monitor, 'get_system_metrics', return_value=system_fixture()):
            cli = monitor._fetch_docker_metrics_subprocess()
        self.assertEqual(cli['total_containers'], 1)
        self.assertEqual(cli['_stale_ids'], ['abandoned1'])

        with patch.object(monitor, 'fetch_docker_metrics', return_value=cli), patch.object(monitor, 'prune_stale_containers') as prune:
            self.assertTrue(monitor.poll_once())
            prune.assert_called_once_with(['abandoned1'])
            self.assertNotIn('_stale_ids', monitor.cached_data)

    def test_missing_host_measurements_have_no_fabricated_capacity(self):
        with tempfile.TemporaryDirectory() as root, patch.object(monitor, 'PROC_DIR', root), patch.object(monitor, 'ROOT_DIR', root + '/missing'), patch.object(monitor, 'get_docker_engine_details', return_value={}), patch.object(monitor, 'get_block_devices', return_value=[]):
            result = monitor.get_system_metrics()
            self.assertEqual(result['mem_total_bytes'], 0)
            self.assertIsNone(result['mem_pct'])
            self.assertIsNone(result['root_disk']['total_bytes'])
            self.assertEqual(result['mem_total_formatted'], 'Unavailable')
            self.assertFalse(result['availability']['memory'])

    def test_poller_recovers_and_keeps_last_snapshot_on_failure(self):
        snapshot = monitor.aggregate_snapshot([], system_fixture(), 'socket')
        with patch.object(monitor, 'fetch_docker_metrics', side_effect=[snapshot, OSError('private token'), snapshot]):
            self.assertTrue(monitor.poll_once())
            self.assertFalse(monitor.poll_once())
            self.assertEqual(monitor.cached_data, snapshot)
            self.assertNotIn('private token', monitor.poll_status['last_error'])
            self.assertTrue(monitor.poll_once())
            self.assertIsNone(monitor.poll_status['last_error'])


class LogTests(unittest.TestCase):
    def read_logs(self, payload, tty=False):
        response = io.BytesIO(payload)
        response.status = 200
        connection = unittest.mock.MagicMock()
        connection.getresponse.return_value = response
        with patch.object(monitor.os.path, 'exists', return_value=True), patch.object(monitor, 'UnixHTTPConnection', return_value=connection), patch.object(monitor, 'docker_api_inspect', return_value={'Config': {'Tty': tty}}):
            return monitor.docker_api_logs('known')

    def test_tty_logs_preserve_raw_text(self):
        self.assertEqual(self.read_logs(b'hello world\nsecond line\n', tty=True), 'hello world\nsecond line\n')

    def test_framed_stdout_and_stderr(self):
        def frame(stream, body):
            return bytes([stream, 0, 0, 0]) + len(body).to_bytes(4, 'big') + body
        self.assertEqual(self.read_logs(frame(1, b'hello\n') + frame(2, b'error\n')), 'hello\nerror\n')

    def test_large_tty_and_framed_payloads_are_bounded(self):
        payload = b'x' * (monitor.MAX_LOG_BYTES * 2)
        self.assertEqual(len(self.read_logs(payload, tty=True)), monitor.MAX_LOG_BYTES)
        frame = bytes([1, 0, 0, 0]) + len(payload).to_bytes(4, 'big') + payload
        self.assertEqual(len(self.read_logs(frame)), monitor.MAX_LOG_BYTES)

    def test_cli_logs_bound_memory_and_collect_both_streams(self):
        original_popen = subprocess.Popen
        def start(command, **kwargs):
            return original_popen([sys.executable, '-c', "import sys; print('stderr line', file=sys.stderr, flush=True); sys.stdout.write('x' * (2 * 1024 * 1024))"], **kwargs)
        with patch.object(monitor.subprocess, 'Popen', side_effect=start):
            result = monitor.cli_logs('known', 100)
        self.assertIn('stderr line', result)
        self.assertEqual(len(result.encode()), monitor.MAX_LOG_BYTES)

    def test_cli_log_failures_do_not_expose_command_output(self):
        original_popen = subprocess.Popen
        with patch.object(monitor.subprocess, 'Popen', side_effect=lambda command, **kwargs: original_popen([sys.executable, '-c', "import sys; print('private failure'); sys.exit(1)"], **kwargs)):
            with self.assertRaisesRegex(RuntimeError, '^Logs could not be retrieved$'):
                monitor.cli_logs('known', 100)

    def test_malformed_log_header_is_rejected(self):
        with self.assertRaises(RuntimeError):
            self.read_logs(b'bad')


class HttpHardeningTests(ServerTests):
    def test_response_security_and_same_origin(self):
        with urlopen(self.url + '/api/stats') as response:
            self.assertIsNone(response.headers.get('Access-Control-Allow-Origin'))
            self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
            self.assertIn("script-src 'self'", response.headers['Content-Security-Policy'])

    def test_assets_and_traversal(self):
        for asset in ['app.js', 'app.css', 'icon.svg', 'favicon.ico', 'vendor/fontawesome/webfonts/fa-solid-900.woff2']:
            with urlopen(self.url + '/static/' + asset) as response:
                self.assertEqual(response.status, 200)
        with urlopen(self.url + '/favicon.ico') as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers['Content-Type'], 'image/x-icon')
        with urlopen(self.url + '/') as response:
            body = response.read().decode('utf-8')
            self.assertIn('/static/icon.svg', body)
            self.assertIn('app-footer', body)
            self.assertIn('https://github.com/Elounia/Dockpit', body)
        with self.assertRaises(HTTPError) as error:
            urlopen(self.url + '/static/../../pyproject.toml')
        self.assertEqual(error.exception.code, 404)
        error.exception.close()

    def test_readiness_detects_stale_snapshot_but_liveness_is_ok(self):
        with self.assertRaises(HTTPError) as error:
            urlopen(self.url + '/readyz')
        self.assertEqual(error.exception.code, 503)
        error.exception.close()
        with urlopen(self.url + '/healthz') as response:
            self.assertEqual(json.load(response)['status'], 'ok')

    def test_head_has_no_body(self):
        with urlopen(Request(self.url + '/api/stats', method='HEAD')) as response:
            self.assertEqual(response.read(), b'')
            self.assertGreater(int(response.headers['Content-Length']), 0)

    def test_concurrent_docker_requests_are_limited(self):
        for _ in range(4):
            self.assertTrue(monitor.api_slots.acquire(blocking=False))
        try:
            with self.assertRaises(HTTPError) as error:
                urlopen(self.url + '/api/logs?name=known')
            self.assertEqual(error.exception.code, 429)
            error.exception.close()
        finally:
            for _ in range(4):
                monitor.api_slots.release()

    def test_history_and_diagnostics(self):
        for endpoint in ['history', 'diagnostics']:
            with urlopen(self.url + '/api/' + endpoint) as response:
                self.assertIsInstance(json.load(response), dict)


class BlockDeviceTests(unittest.TestCase):
    def test_block_device_resolution_and_mounts(self):
        with tempfile.TemporaryDirectory() as root:
            # Setup mock sys/block, dev/disk/by-id, run/udev/data, and proc
            sys_block = os.path.join(root, "sys/block")
            os.makedirs(os.path.join(sys_block, "sda", "sda1"), exist_ok=True)
            os.makedirs(os.path.join(sys_block, "sda", "device"), exist_ok=True)
            os.makedirs(os.path.join(sys_block, "sda", "queue"), exist_ok=True)
            
            # Disk model and rotational
            with open(os.path.join(sys_block, "sda", "device", "model"), "w") as f:
                f.write("TEST_HDD_MODEL\n")
            with open(os.path.join(sys_block, "sda", "queue", "rotational"), "w") as f:
                f.write("1\n")
            with open(os.path.join(sys_block, "sda", "size"), "w") as f:
                f.write("1000000\n")
            with open(os.path.join(sys_block, "sda", "sda1", "size"), "w") as f:
                f.write("1000000\n")
            with open(os.path.join(sys_block, "sda", "dev"), "w") as f:
                f.write("8:0\n")
            with open(os.path.join(sys_block, "sda", "sda1", "dev"), "w") as f:
                f.write("8:1\n")

            # SCSI VPD page 0x80 for sda serial
            vpd_payload = b"\x00\x80\x00\x08TESTSER1"
            with open(os.path.join(sys_block, "sda", "device", "vpd_pg80"), "wb") as f:
                f.write(vpd_payload)

            # dev/disk/by-id
            by_id = os.path.join(root, "dev/disk/by-id")
            os.makedirs(by_id, exist_ok=True)
            os.symlink("../../sda", os.path.join(by_id, "ata-TEST_HDD_MODEL_TESTSER1"))
            os.symlink("../../sda1", os.path.join(by_id, "ata-TEST_HDD_MODEL_TESTSER1-part1"))

            # proc/1/mountinfo
            proc_dir = os.path.join(root, "proc")
            os.makedirs(os.path.join(proc_dir, "1"), exist_ok=True)
            mountinfo_content = (
                "50 1 8:1 / /data ext4 rw - ext4 /dev/sda1 rw\n"
                "99 1 8:1 /etc/hosts /etc/hosts ext4 ro - ext4 /dev/sda1 ro\n"
            )
            with open(os.path.join(proc_dir, "1", "mountinfo"), "w") as f:
                f.write(mountinfo_content)

            # Target mount directory for disk_usage
            data_dir = os.path.join(root, "data")
            os.makedirs(data_dir, exist_ok=True)

            monitor._hw_cache["disks"] = None
            monitor._hw_cache["last_disk_scan"] = 0
            with patch.object(monitor, "ROOT_DIR", root), patch.object(monitor, "PROC_DIR", proc_dir):
                devices = monitor.get_block_devices()

            self.assertEqual(len(devices), 1)
            dev = devices[0]
            self.assertEqual(dev["device"], "/dev/sda")
            self.assertEqual(dev["type"], "HDD")
            self.assertEqual(dev["model"], "TEST_HDD_MODEL")
            self.assertEqual(dev["serial"], "TESTSER1")
            self.assertEqual(dev["id"], "ata-TEST_HDD_MODEL_TESTSER1")
            self.assertEqual(len(dev["partitions"]), 1)
            part = dev["partitions"][0]
            self.assertEqual(part["device"], "/dev/sda1")
            self.assertEqual(part["mount"], "/data")
            self.assertEqual(part["id"], "ata-TEST_HDD_MODEL_TESTSER1-part1")
            self.assertIsNotNone(part["usage"])


if __name__ == '__main__':
    unittest.main()

