"""Contract tests, no SSH, Docker, credentials, API calls or production writes."""
import copy
import contextlib
import http.server
import importlib.util
import io
import json
import os
import pathlib
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('deploy', pathlib.Path(__file__).resolve().parents[1] / 'scripts/ovh-autodeploy.py')
DEPLOY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DEPLOY)
SNAPSHOT_SPEC = importlib.util.spec_from_file_location('snapshot', pathlib.Path(__file__).resolve().parents[1] /
                                                       'scripts/ovh-autodeploy-sqlite-snapshot.py')
SNAPSHOT = importlib.util.module_from_spec(SNAPSHOT_SPEC)
SNAPSHOT_SPEC.loader.exec_module(SNAPSHOT)
REVISION = 'a' * 40


@contextlib.contextmanager
def fixture_scratch():
    with tempfile.TemporaryDirectory() as directory:
        yield pathlib.Path(directory)


class SQLiteCanaryTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'fork') and os.geteuid() == 0,
                         'root POSIX tmpfs recovery contract')
    def test_sigkill_recovers_only_owned_tmpfs_scratch(self):
        root = pathlib.Path('/run') / f'dolbomjigi-sqlite-canary-test-{os.getpid()}'
        with patch.object(DEPLOY, 'SQLITE_SCRATCH', root):
            self.assertFalse(root.exists())
            pid = os.fork()
            if pid == 0:
                root.mkdir(mode=0o700)
                (root / 'app.sqlite').write_bytes(b'synthetic')
                (root / 'app.sqlite').chmod(0o444)
                pending = root / '.release-snapshot-abc123'
                pending.mkdir(mode=0o700)
                (pending / 'app.sqlite').write_bytes(b'interrupted')
                (pending / 'app.sqlite').chmod(0o600)
                os.kill(os.getpid(), signal.SIGKILL)
            _, status = os.waitpid(pid, 0)
            self.assertEqual(os.WTERMSIG(status), signal.SIGKILL)
            with patch.object(DEPLOY, 'inspect_optional', return_value=None):
                DEPLOY.recover_sqlite_scratch()
            self.assertFalse(root.exists())

    @unittest.skipUnless(os.name == 'posix' and hasattr(os, 'fork') and os.geteuid() == 0,
                         'root POSIX hardlink recovery contract')
    def test_sigkill_after_snapshot_hardlink_recovers_exact_pair(self):
        root = pathlib.Path('/run') / f'dolbomjigi-sqlite-canary-test-{os.getpid()}'
        with patch.object(DEPLOY, 'SQLITE_SCRATCH', root):
            pid = os.fork()
            if pid == 0:
                root.mkdir(mode=0o700)
                pending = root / '.release-snapshot-abc123'
                pending.mkdir(mode=0o700)
                source = pending / 'app.sqlite'
                source.write_bytes(b'synthetic')
                source.chmod(0o444)
                os.link(source, root / 'app.sqlite')
                os.kill(os.getpid(), signal.SIGKILL)
            _, status = os.waitpid(pid, 0)
            self.assertEqual(os.WTERMSIG(status), signal.SIGKILL)
            self.assertEqual((root / 'app.sqlite').stat().st_nlink, 2)
            with patch.object(DEPLOY, 'inspect_optional', return_value=None):
                DEPLOY.recover_sqlite_scratch()
            self.assertFalse(root.exists())

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() == 0, 'root POSIX tmpfs recovery contract')
    def test_scratch_rejects_links_mounts_and_foreign_content(self):
        root = pathlib.Path('/run') / f'dolbomjigi-sqlite-canary-test-{os.getpid()}'
        with tempfile.TemporaryDirectory(dir='/run') as outside, patch.object(DEPLOY, 'SQLITE_SCRATCH', root):
            target = pathlib.Path(outside) / 'untouched'
            target.write_bytes(b'outside')
            root.mkdir(mode=0o700)
            try:
                linked = root / 'app.sqlite'
                os.link(target, linked)
                with self.assertRaisesRegex(DEPLOY.DeploymentError, 'scratch_content_invalid'):
                    DEPLOY.clear_scratch()
                linked.unlink()
                linked.symlink_to(target)
                with self.assertRaisesRegex(DEPLOY.DeploymentError, 'scratch_content_invalid'):
                    DEPLOY.clear_scratch()
                linked.unlink()
                linked.write_bytes(b'synthetic')
                linked.chmod(0o444)
                with patch.object(DEPLOY, 'scratch_mounts', return_value={str(linked)}):
                    with self.assertRaisesRegex(DEPLOY.DeploymentError, 'scratch_mount_found'):
                        DEPLOY.clear_scratch()
                contaminant = root / 'foreign'
                contaminant.write_bytes(b'foreign')
                with self.assertRaisesRegex(DEPLOY.DeploymentError, 'scratch_content_invalid'):
                    DEPLOY.clear_scratch()
                self.assertEqual(target.read_bytes(), b'outside')
                self.assertTrue(contaminant.exists())
            finally:
                (root / 'foreign').unlink(missing_ok=True)
                (root / 'app.sqlite').unlink(missing_ok=True)
                root.rmdir()

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() == 0, 'root POSIX tmpfs contract')
    def test_active_swap_blocks_new_scratch(self):
        root = pathlib.Path('/run') / f'dolbomjigi-sqlite-canary-test-{os.getpid()}'
        real_read = pathlib.Path.read_text
        def read(path, *args, **kwargs):
            if str(path) == '/proc/swaps':
                return 'Filename Type Size Used Priority\n/dev/swap partition 1000 0 -2\n'
            return real_read(path, *args, **kwargs)
        with patch.object(DEPLOY, 'SQLITE_SCRATCH', root), patch.object(pathlib.Path, 'read_text', read):
            with self.assertRaisesRegex(DEPLOY.DeploymentError, 'scratch_swap_unsafe'):
                with DEPLOY.sqlite_scratch():
                    pass
        self.assertFalse(root.exists())

    def test_docker_inspect_distinguishes_absence_from_daemon_failure(self):
        name = DEPLOY.CANARY
        missing = subprocess.CompletedProcess([], 1, b'', f'Error: No such object: {name}\n'.encode())
        unavailable = subprocess.CompletedProcess([], 1, b'', b'Cannot connect to the Docker daemon')
        observed = subprocess.CompletedProcess([], 1, b'[]\n', f'error: no such object: {name}\n'.encode())
        for result in (missing, observed):
            with self.subTest(stderr=result.stderr), patch.object(DEPLOY.subprocess, 'run', return_value=result):
                self.assertIsNone(DEPLOY.inspect_optional(name))
        with patch.object(DEPLOY.subprocess, 'run', return_value=unavailable):
            with self.assertRaisesRegex(DEPLOY.DeploymentError, 'docker_inspect_unverified'):
                DEPLOY.inspect_optional(name)

    @unittest.skipUnless(os.name == 'posix', 'POSIX scratch context contract')
    def test_scratch_preserves_operation_and_cleanup_reason_codes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / 'owned'
            real_read = pathlib.Path.read_text
            def read(path, *args, **kwargs):
                if str(path) == '/proc/swaps':
                    return 'Filename Type Size Used Priority\n'
                return real_read(path, *args, **kwargs)
            with patch.object(DEPLOY, 'SQLITE_SCRATCH', root), \
                 patch.object(DEPLOY, 'validate_scratch', side_effect=[False, True]), \
                 patch.object(DEPLOY, 'recover_sqlite_scratch',
                              side_effect=DEPLOY.DeploymentError('docker_inspect_unverified')), \
                 patch.object(pathlib.Path, 'read_text', read), \
                 patch.object(DEPLOY.shutil, 'disk_usage', return_value=type('Usage', (), {'free': 1024**3})()):
                with self.assertRaisesRegex(DEPLOY.DeploymentError,
                                            'operation_build_failed__cleanup_docker_inspect_unverified'):
                    with DEPLOY.sqlite_scratch():
                        raise DEPLOY.DeploymentError('build_failed')

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() == 0, 'root POSIX tmpfs recovery contract')
    def test_recovery_requires_exact_canary_mount_before_deletion(self):
        root = pathlib.Path('/run') / f'dolbomjigi-sqlite-canary-test-{os.getpid()}'
        with patch.object(DEPLOY, 'SQLITE_SCRATCH', root):
            root.mkdir(mode=0o700)
            snapshot = root / 'app.sqlite'
            snapshot.write_bytes(b'synthetic')
            snapshot.chmod(0o444)
            item = {'Image': 'sha256:synthetic', 'Config': {'Labels': {'ovh.autodeploy': 'dolbomjigi'}},
                    'HostConfig': {'NetworkMode': 'none'}, 'Mounts': [
                        {'Type': 'bind', 'Source': str(snapshot), 'Destination': '/data/app.sqlite', 'RW': False}]}
            try:
                item['Mounts'][0]['Source'] = '/run/foreign/app.sqlite'
                with patch.object(DEPLOY, 'inspect_optional', return_value=item), \
                     patch.object(DEPLOY, 'remove_canary') as stop:
                    with self.assertRaisesRegex(DEPLOY.DeploymentError, 'scratch_canary_identity_invalid'):
                        DEPLOY.recover_sqlite_scratch()
                    stop.assert_not_called()
                self.assertTrue(snapshot.exists())
                item['Mounts'][0]['Source'] = str(snapshot)
                with patch.object(DEPLOY, 'inspect_optional', side_effect=[item, None, None]), \
                     patch.object(DEPLOY, 'remove_canary') as stop:
                    DEPLOY.recover_sqlite_scratch()
                    stop.assert_called_once_with('sha256:synthetic')
                self.assertFalse(root.exists())
            finally:
                snapshot.unlink(missing_ok=True)
                if root.exists():
                    root.rmdir()

    @unittest.skipUnless(os.name == 'posix', 'POSIX SQLite snapshot contract')
    def test_snapshot_includes_committed_wal_and_is_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            source = pathlib.Path(directory) / 'live.sqlite'
            snapshot = pathlib.Path(directory) / 'snapshot.sqlite'
            with contextlib.closing(sqlite3.connect(source)) as db:
                self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))
                for name in sorted(SNAPSHOT.TABLES):
                    db.execute(f'CREATE TABLE "{name}" (id INTEGER PRIMARY KEY)')
                db.execute('INSERT INTO robots VALUES (42)')
                db.commit()
                self.assertTrue(pathlib.Path(str(source) + '-wal').exists())
                result = SNAPSHOT.stage_snapshot(source, snapshot)
                with contextlib.closing(sqlite3.connect(snapshot)) as copy_db:
                    self.assertEqual(copy_db.execute('SELECT id FROM robots').fetchone(), (42,))
                    self.assertEqual(copy_db.execute('PRAGMA journal_mode').fetchone(), ('delete',))
                self.assertEqual(snapshot.stat().st_mode & 0o777, 0o444)
                self.assertEqual(result['sha256'], __import__('hashlib').sha256(snapshot.read_bytes()).hexdigest())
                with self.assertRaises(FileExistsError):
                    SNAPSHOT.stage_snapshot(source, snapshot)

    def test_sqlite_canary_rejects_nonisolated_runtime(self):
        snapshot = pathlib.Path('/synthetic/app.sqlite')
        mounts = [{'Type': 'bind', 'Source': str(snapshot), 'Destination': '/data/app.sqlite', 'RW': False}]
        variants = [({'NetworkMode': 'bridge'}, mounts),
                    ({'NetworkMode': 'none'}, [{**mounts[0], 'RW': True}]),
                    ({'NetworkMode': 'none'}, mounts + [dict(mounts[0])])]
        for host_config, actual_mounts in variants:
            with self.subTest(host_config=host_config, mounts=actual_mounts), \
                 patch.object(DEPLOY, 'inspect_optional', return_value=None), \
                 patch.object(DEPLOY, 'command', return_value=b''), \
                 patch.object(DEPLOY, 'inspect', return_value={'HostConfig': host_config, 'Mounts': actual_mounts}), \
                 patch.object(DEPLOY, 'wait_healthy') as healthy:
                with self.assertRaisesRegex(DEPLOY.DeploymentError, 'canary_isolation_invalid'):
                    DEPLOY.canary(pathlib.Path('/release'), 'sha256:synthetic', snapshot)
                healthy.assert_not_called()

    @unittest.skipUnless(shutil.which('node'), 'Node required for the canary probe')
    def test_loopback_probe_executes_all_expected_routes(self):
        requested = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requested.append(self.path)
                self.send_response(401 if self.path == '/api/cron/index-published' else 200)
                self.end_headers()
                self.wfile.write(b'fixture-robot')

            def log_message(self, *args):
                pass

        with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def execute_probe(args, *, timeout):
                    self.assertEqual(args[:3], ['docker', 'exec', DEPLOY.CANARY])
                    script = args[-2].replace('/data/app.sqlite', str(snapshot)).replace(
                        'http://127.0.0.1:3000', f'http://127.0.0.1:{server.server_port}')
                    result = subprocess.run(['node', '--experimental-sqlite', '-e', script, args[-1]],
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            check=True, timeout=timeout)
                    return result.stdout
                with tempfile.TemporaryDirectory() as directory:
                    snapshot = pathlib.Path(directory) / 'app.sqlite'
                    with sqlite3.connect(snapshot) as database:
                        database.execute('CREATE TABLE robots (slug TEXT NOT NULL)')
                        database.execute('INSERT INTO robots VALUES (?)', ('fixture-robot',))
                    with patch.object(DEPLOY, 'command', side_effect=execute_probe):
                        checks = DEPLOY.smoke_in_canary()
                self.assertEqual(len(checks), 7)
                self.assertEqual(checks[3], {'route': 3, 'status': 401})
                self.assertEqual(requested, ['/', '/authors', '/robot/fixture-robot',
                    '/api/cron/index-published', '/sitemap.xml', '/api/feed', '/feed.xml'])
            finally:
                server.shutdown()
                thread.join()

    @unittest.skipUnless(shutil.which('node'), 'Node required for the canary probe')
    def test_loopback_probe_rejects_oversized_response(self):
        def execute_probe(args, *, timeout):
            fake_fetch = ("global.fetch=async()=>({status:200,body:(async function*(){"
                          "yield new Uint8Array(8*1024*1024+1)})()});")
            script = (fake_fetch + args[-2]).replace('/data/app.sqlite', snapshot.as_posix())
            result = subprocess.run(['node', '--experimental-sqlite', '-e', script, args[-1]],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b'FAIL:0:oversized')
            return result.stdout
        with tempfile.TemporaryDirectory() as directory:
            snapshot = pathlib.Path(directory) / 'app.sqlite'
            with sqlite3.connect(snapshot) as database:
                database.execute('CREATE TABLE robots (slug TEXT NOT NULL)')
                database.execute('INSERT INTO robots VALUES (?)', ('fixture-robot',))
            with patch.object(DEPLOY, 'command', side_effect=execute_probe):
                with self.assertRaisesRegex(DEPLOY.DeploymentError, 'http_route_0_oversized'):
                    DEPLOY.smoke_in_canary()

    @unittest.skipUnless(shutil.which('node'), 'Node required for the canary probe')
    def test_loopback_probe_identifies_failed_status_without_response_content(self):
        def execute_probe(args, *, timeout):
            fake_fetch = 'global.fetch=async()=>({status:503});'
            script = (fake_fetch + args[-2]).replace('/data/app.sqlite', snapshot.as_posix())
            result = subprocess.run(['node', '--experimental-sqlite', '-e', script, args[-1]],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    check=True, timeout=timeout)
            self.assertEqual(result.stdout, b'FAIL:0:status')
            return result.stdout
        with tempfile.TemporaryDirectory() as directory:
            snapshot = pathlib.Path(directory) / 'app.sqlite'
            with sqlite3.connect(snapshot) as database:
                database.execute('CREATE TABLE robots (slug TEXT NOT NULL)')
                database.execute('INSERT INTO robots VALUES (?)', ('fixture-robot',))
            with patch.object(DEPLOY, 'command', side_effect=execute_probe):
                with self.assertRaisesRegex(DEPLOY.DeploymentError, 'http_route_0_status'):
                    DEPLOY.smoke_in_canary()

    def test_sqlite_canary_uses_no_network_or_host_port(self):
        snapshot = pathlib.Path('/synthetic/app.sqlite')
        checks = [{'path': '/', 'status': 200}]
        with (patch.object(DEPLOY, 'inspect_optional', return_value=None),
              patch.object(DEPLOY, 'command', return_value=b'') as command,
              patch.object(DEPLOY, 'inspect', return_value={'HostConfig': {'NetworkMode': 'none'},
                  'Mounts': [{'Type': 'bind', 'Source': str(snapshot), 'Destination': '/data/app.sqlite', 'RW': False}]}),
              patch.object(DEPLOY, 'wait_healthy'),
              patch.object(DEPLOY, 'smoke_in_canary', return_value=checks) as smoke,
              patch.object(DEPLOY, 'write_json')):
            result = DEPLOY.canary(pathlib.Path('/release'), 'sha256:synthetic', snapshot)
        args = command.call_args.args[0]
        self.assertEqual(args[args.index('--network') + 1], 'none')
        self.assertNotIn('-p', args)
        self.assertIn('type=bind,source=/synthetic/app.sqlite,target=/data/app.sqlite,readonly', args)
        smoke.assert_called_once_with(None)
        self.assertIsNone(result)

    @unittest.skipUnless(shutil.which('node'), 'Node required for the canary probe')
    def test_canary_probe_keeps_database_values_inside_container(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot = pathlib.Path(directory) / 'app.sqlite'
            with sqlite3.connect(snapshot) as database:
                database.execute('CREATE TABLE robots (slug TEXT NOT NULL)')
                database.execute('INSERT INTO robots VALUES (?)', ('ci-robot',))
            original = snapshot.read_bytes()
            captured = []

            def execute_probe(args, *, timeout):
                captured.append(args)
                self.assertEqual(args[:3], ['docker', 'exec', DEPLOY.CANARY])
                self.assertNotIn('-i', args)
                self.assertNotIn(str(snapshot), repr(args))
                self.assertNotIn('ci-robot', args[-2])
                fake_fetch = ("global.fetch=async url=>({status:url.endsWith('index-published')?401:200,"
                              "body:(async function*(){yield Buffer.from('ci-robot')})()});")
                script = (fake_fetch + args[-2]).replace('/data/app.sqlite', snapshot.as_posix())
                result = subprocess.run(['node', '--experimental-sqlite', '-e', script, args[-1]],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        check=True, timeout=timeout)
                self.assertIn(result.stdout, (b'PASS', b'FAIL:db'))
                self.assertNotIn(b'ci-robot', result.stdout + result.stderr)
                self.assertNotIn(b'/robot/', result.stdout + result.stderr)
                self.assertNotIn(str(snapshot).encode(), result.stdout + result.stderr)
                return result.stdout

            with patch.object(DEPLOY, 'command', side_effect=execute_probe):
                self.assertEqual(len(DEPLOY.smoke_in_canary('ci-robot')), 7)
                self.assertEqual(snapshot.read_bytes(), original)
                with sqlite3.connect(snapshot) as database:
                    database.execute("UPDATE robots SET slug='fixture-robot'")
                with self.assertRaisesRegex(DEPLOY.DeploymentError, 'canary_database_failed'):
                    DEPLOY.smoke_in_canary('ci-robot')
            self.assertEqual([args[-1] for args in captured], ['ci-robot', 'ci-robot'])

    @unittest.skipUnless(shutil.which('node'), 'Node required for the canary probe')
    def test_canary_probe_fails_closed_on_missing_or_unsafe_slug(self):
        for slug in (None, '../unsafe'):
            with self.subTest(slug=slug), tempfile.TemporaryDirectory() as directory:
                snapshot = pathlib.Path(directory) / 'app.sqlite'
                with sqlite3.connect(snapshot) as database:
                    database.execute('CREATE TABLE robots (slug TEXT NOT NULL)')
                    if slug is not None:
                        database.execute('INSERT INTO robots VALUES (?)', (slug,))

                def execute_probe(args, *, timeout):
                    script = args[-2].replace('/data/app.sqlite', snapshot.as_posix())
                    result = subprocess.run(['node', '--experimental-sqlite', '-e', script, args[-1]],
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            check=True, timeout=timeout)
                    self.assertEqual(result.stdout, b'FAIL:db')
                    self.assertNotIn(b'unsafe', result.stdout + result.stderr)
                    self.assertNotIn(str(snapshot).encode(), result.stdout + result.stderr)
                    return result.stdout

                with patch.object(DEPLOY, 'command', side_effect=execute_probe):
                    with self.assertRaisesRegex(DEPLOY.DeploymentError, 'canary_database_failed'):
                        DEPLOY.smoke_in_canary()

    def test_canary_probe_rejects_unrecognized_child_output(self):
        for output in (b'FAIL:7:status', b'FAIL:0:secrets', b'FAIL:0:status\nsecret', b'robot-secret'):
            with self.subTest(output=output), patch.object(DEPLOY, 'command', return_value=output):
                with self.assertRaisesRegex(DEPLOY.DeploymentError, '^canary_health_failed$'):
                    DEPLOY.smoke_in_canary()

    @unittest.skipUnless(shutil.which('node'), 'Node required for the canary probe')
    def test_canary_probe_reports_only_whitelisted_route_failures(self):
        cases = (
            ("global.fetch=async url=>({status:url.endsWith('index-published')?401:200,"
             "body:(async function*(){yield Buffer.from('wrong-body')})()});", 'FAIL:2:body'),
            ("global.fetch=async()=>{throw Error('private request details')};", 'FAIL:0:request'),
            ("global.fetch=async()=>{throw new DOMException('private timeout details','TimeoutError')};",
             'FAIL:0:timeout'),
        )
        with tempfile.TemporaryDirectory() as directory:
            snapshot = pathlib.Path(directory) / 'app.sqlite'
            with sqlite3.connect(snapshot) as database:
                database.execute('CREATE TABLE robots (slug TEXT NOT NULL)')
                database.execute('INSERT INTO robots VALUES (?)', ('fixture-robot',))
            for fake_fetch, code in cases:
                with self.subTest(code=code):
                    def execute_probe(args, *, timeout):
                        script = (fake_fetch + args[-2]).replace('/data/app.sqlite', snapshot.as_posix())
                        result = subprocess.run(['node', '--experimental-sqlite', '-e', script, args[-1]],
                                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                                check=True, timeout=timeout)
                        self.assertEqual(result.stdout, code.encode())
                        self.assertNotIn(b'private', result.stdout + result.stderr)
                        self.assertNotIn(b'fixture-robot', result.stdout + result.stderr)
                        return result.stdout

                    with patch.object(DEPLOY, 'command', side_effect=execute_probe):
                        with self.assertRaisesRegex(DEPLOY.DeploymentError,
                                                    '^http_route_' + code[5:].replace(':', '_') + '$'):
                            DEPLOY.smoke_in_canary()

    def test_canary_stages_without_live_build_credentials(self):
        with (patch.object(DEPLOY, 'locks', return_value=contextlib.nullcontext()),
              patch.object(DEPLOY, 'sqlite_scratch', side_effect=fixture_scratch),
              patch.object(DEPLOY, 'resources'),
              patch.object(DEPLOY, 'command', return_value=b'{}'),
              patch.object(DEPLOY, 'stage', side_effect=DEPLOY.DeploymentError('stop_after_stage')) as stage):
            with self.assertRaisesRegex(DEPLOY.DeploymentError, 'stop_after_stage'):
                DEPLOY.sqlite_canary(REVISION, {})
        stage.assert_called_once_with(REVISION, {}, include_build_env=False)

    def test_canary_checks_capacity_before_snapshot_or_build(self):
        calls = []

        def fail_capacity(args):
            calls.append(args)
            raise DEPLOY.DeploymentError('child_failed')

        with (patch.object(DEPLOY, 'locks', return_value=contextlib.nullcontext()),
              patch.object(DEPLOY, 'sqlite_scratch', side_effect=fixture_scratch),
              patch.object(DEPLOY, 'resources'),
              patch.object(DEPLOY, 'command', side_effect=fail_capacity),
              patch.object(DEPLOY, 'stage') as stage,
              patch.object(DEPLOY, 'build') as build):
            with self.assertRaises(DEPLOY.DeploymentError):
                DEPLOY.sqlite_canary(REVISION, {})
        self.assertEqual(calls, [['python3', '-I', '/usr/local/lib/ovh-operations/build-capacity-guard.py']])
        stage.assert_not_called()
        build.assert_not_called()

    def test_canary_rechecks_capacity_before_build(self):
        gate = ['python3', '-I', '/usr/local/lib/ovh-operations/build-capacity-guard.py']
        calls = []

        def fail_second_gate(args):
            calls.append(args)
            if args == gate and calls.count(gate) == 2:
                raise DEPLOY.DeploymentError('child_failed')
            return b'{}'

        with (patch.object(DEPLOY, 'locks', return_value=contextlib.nullcontext()),
              patch.object(DEPLOY, 'sqlite_scratch', side_effect=fixture_scratch),
              patch.object(DEPLOY, 'resources'),
              patch.object(DEPLOY, 'command', side_effect=fail_second_gate),
              patch.object(DEPLOY, 'stage', return_value=pathlib.Path('/release')) as stage,
              patch.object(DEPLOY, 'build') as build):
            with self.assertRaises(DEPLOY.DeploymentError):
                DEPLOY.sqlite_canary(REVISION, {})
        self.assertEqual(calls.count(gate), 2)
        stage.assert_called_once()
        build.assert_not_called()

    def test_canary_shares_snapshot_and_never_promotes(self):
        import hashlib
        sample = b'synthetic SQLite snapshot'
        digest = hashlib.sha256(sample).hexdigest()
        calls = []

        def snapshot_command(args):
            calls.append(args)
            if len(args) > 2 and args[2].endswith('ovh-autodeploy-sqlite-snapshot.py'):
                pathlib.Path(args[-1]).write_bytes(sample)
                return json.dumps({'sha256': digest}).encode()
            return b''

        with (patch.object(DEPLOY, 'locks', return_value=contextlib.nullcontext()),
              patch.object(DEPLOY, 'sqlite_scratch', side_effect=fixture_scratch),
              patch.object(DEPLOY, 'resources') as resources,
              patch.object(DEPLOY, 'command', side_effect=snapshot_command),
              patch.object(DEPLOY, 'stage', return_value=pathlib.Path('/release')),
              patch.object(DEPLOY, 'build', return_value='image') as build,
              patch.object(DEPLOY, 'canary', return_value='robot') as canary,
              patch.object(DEPLOY, 'remove_canary') as cleanup,
              patch.object(DEPLOY, 'promote') as promote):
            result = DEPLOY.sqlite_canary(REVISION, {})
        snapshot = build.call_args.args[-1]
        self.assertEqual(canary.call_args.args[-1], snapshot)
        self.assertFalse(snapshot.exists())
        self.assertEqual(result['outcome'], 'sqlite_canary_pass')
        self.assertEqual(resources.call_count, 2)
        self.assertEqual(calls.count(['python3', '-I', '/usr/local/lib/ovh-operations/build-capacity-guard.py']), 2)
        cleanup.assert_called_once_with('image')
        promote.assert_not_called()


def ci_run(**changes):
    result = {'head_sha': REVISION, 'head_branch': 'main', 'event': 'push',
              'status': 'completed', 'conclusion': 'success', 'path': '.github/workflows/ci.yml',
              'repository': {'full_name': 'lsk7209/dolbomjigi'},
              'head_repository': {'full_name': 'lsk7209/dolbomjigi'},
              'run_number': 1, 'run_attempt': 1}
    result.update(changes)
    return result


def archive(extra=None):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:') as output:
        for name in ('package.json', 'pnpm-lock.yaml', 'next.config.ts'):
            item = tarfile.TarInfo(name)
            item.size = 2
            output.addfile(item, io.BytesIO(b'{}'))
        if extra:
            item, content = extra
            output.addfile(item, io.BytesIO(content) if item.isfile() else None)
    return stream.getvalue()


class CiGateTests(unittest.TestCase):
    def test_exact_success(self):
        self.assertTrue(DEPLOY.ci_passed({'workflow_runs': [ci_run()]}, REVISION))

    def test_no_runs_never_approves(self):
        self.assertFalse(DEPLOY.ci_passed({'workflow_runs': []}, REVISION))

    def test_non_success_or_wrong_provenance_never_approves(self):
        variants = [{'head_sha': 'b' * 40}, {'head_branch': 'release'}, {'event': 'pull_request'},
                    {'status': 'in_progress'}, {'conclusion': 'failure'}, {'conclusion': 'skipped'},
                    {'path': '.github/workflows/other.yml'},
                    {'repository': {'full_name': 'fork/dolbomjigi'}},
                    {'head_repository': {'full_name': 'fork/dolbomjigi'}}]
        for variant in variants:
            with self.subTest(variant=variant):
                self.assertFalse(DEPLOY.ci_passed({'workflow_runs': [ci_run(**variant)]}, REVISION))

    def test_new_failed_or_pending_rerun_overrides_older_success(self):
        for changes in ({'conclusion': 'failure'}, {'status': 'in_progress', 'conclusion': None}):
            runs = [ci_run(), ci_run(run_attempt=2, **changes)]
            self.assertFalse(DEPLOY.ci_passed({'workflow_runs': runs}, REVISION))

    def test_receipt_selection_uses_exact_latest_valid_attempt(self):
        runs = [ci_run(id=1), ci_run(id=2, run_attempt=2),
                ci_run(id=3, run_number=99, repository={'full_name': 'fork/dolbomjigi'})]
        self.assertEqual(DEPLOY.selected_ci_run({'workflow_runs': runs}, REVISION)['id'], 2)


class SourceSafetyTests(unittest.TestCase):
    def test_sqlite_stage_rejects_unapproved_snapshot_helper(self):
        for candidate in (None, b'print("unexpected")'):
            with self.subTest(candidate=candidate), tempfile.TemporaryDirectory() as directory:
                root = pathlib.Path(directory)
                (root / 'releases').mkdir()
                (root / 'source').mkdir()
                for name in ('Dockerfile', 'buildkitd.toml', 'source/healthcheck.cjs'):
                    (root / name).write_text('fixture')
                files = {'next.config.ts': b'const nextConfig: NextConfig = {}',
                         'package.json': b'{}', 'pnpm-lock.yaml': b'fixture',
                         'scripts/ovh-autodeploy-sqlite.Dockerfile':
                             (pathlib.Path(__file__).resolve().parents[1] / 'scripts/ovh-autodeploy-sqlite.Dockerfile').read_bytes()}
                if candidate is not None:
                    files['scripts/ovh-autodeploy-sqlite-snapshot.py'] = candidate
                with (patch.object(DEPLOY, 'ROOT', root),
                      patch.object(DEPLOY, 'bounded_archive', return_value=b'fixture'),
                      patch.object(DEPLOY, 'archive_files', return_value=files),
                      patch.object(DEPLOY, 'private') as private):
                    with self.assertRaisesRegex(DEPLOY.DeploymentError, 'sqlite_snapshot_helper_unapproved'):
                        DEPLOY.stage(REVISION, {}, include_build_env=False)
                    private.assert_not_called()
                    self.assertEqual(list((root / 'releases').iterdir()), [])

    def test_sqlite_stage_rejects_unapproved_dockerfile(self):
        for candidate in (None, b'FROM scratch\n'):
            with self.subTest(candidate=candidate), tempfile.TemporaryDirectory() as directory:
                root = pathlib.Path(directory)
                (root / 'releases').mkdir()
                (root / 'source').mkdir()
                for name in ('Dockerfile', 'buildkitd.toml', 'source/healthcheck.cjs'):
                    (root / name).write_text('fixture')
                files = {'next.config.ts': b'const nextConfig: NextConfig = {}',
                         'package.json': b'{}', 'pnpm-lock.yaml': b'fixture'}
                if candidate is not None:
                    files['scripts/ovh-autodeploy-sqlite.Dockerfile'] = candidate
                with (patch.object(DEPLOY, 'ROOT', root),
                      patch.object(DEPLOY, 'bounded_archive', return_value=b'fixture'),
                      patch.object(DEPLOY, 'archive_files', return_value=files),
                      patch.object(DEPLOY, 'private') as private):
                    with self.assertRaisesRegex(DEPLOY.DeploymentError, 'sqlite_dockerfile_unapproved'):
                        DEPLOY.stage(REVISION, {}, include_build_env=False)
                    private.assert_not_called()
                    self.assertEqual(list((root / 'releases').iterdir()), [])

    def test_sqlite_stage_rejects_unapproved_healthcheck(self):
        for candidate in (None, b'process.exit(0)'):
            with self.subTest(candidate=candidate), tempfile.TemporaryDirectory() as directory:
                root = pathlib.Path(directory)
                (root / 'releases').mkdir()
                scripts = pathlib.Path(__file__).resolve().parents[1] / 'scripts'
                files = {'next.config.ts': b'const nextConfig: NextConfig = {}',
                         'package.json': b'{}', 'pnpm-lock.yaml': b'fixture',
                         'scripts/ovh-autodeploy-sqlite.Dockerfile':
                             (scripts / 'ovh-autodeploy-sqlite.Dockerfile').read_bytes(),
                         'scripts/ovh-autodeploy-sqlite-snapshot.py':
                             (scripts / 'ovh-autodeploy-sqlite-snapshot.py').read_bytes()}
                if candidate is not None:
                    files['scripts/ovh-autodeploy-healthcheck.cjs'] = candidate
                with (patch.object(DEPLOY, 'ROOT', root),
                      patch.object(DEPLOY, 'bounded_archive', return_value=b'fixture'),
                      patch.object(DEPLOY, 'archive_files', return_value=files),
                      patch.object(DEPLOY, 'private') as private):
                    with self.assertRaisesRegex(DEPLOY.DeploymentError, 'sqlite_healthcheck_unapproved'):
                        DEPLOY.stage(REVISION, {}, include_build_env=False)
                    private.assert_not_called()
                    self.assertEqual(list((root / 'releases').iterdir()), [])

    def test_stage_reads_build_environment_only_for_normal_release(self):
        for sqlite in (True, False):
            with self.subTest(sqlite=sqlite), tempfile.TemporaryDirectory() as directory:
                root = pathlib.Path(directory)
                (root / 'releases').mkdir()
                (root / 'source').mkdir()
                for name in ('Dockerfile', 'buildkitd.toml', 'source/healthcheck.cjs'):
                    (root / name).write_text('fixture')
                files = {'next.config.ts': b'const nextConfig: NextConfig = {}',
                         'package.json': b'{}', 'pnpm-lock.yaml': b'fixture',
                         'scripts/ovh-autodeploy-sqlite.Dockerfile':
                             (pathlib.Path(__file__).resolve().parents[1] / 'scripts/ovh-autodeploy-sqlite.Dockerfile').read_bytes(),
                         'scripts/ovh-autodeploy-sqlite-snapshot.py':
                             (pathlib.Path(__file__).resolve().parents[1] / 'scripts/ovh-autodeploy-sqlite-snapshot.py').read_bytes(),
                         'scripts/ovh-autodeploy-healthcheck.cjs':
                             (pathlib.Path(__file__).resolve().parents[1] / 'scripts/ovh-autodeploy-healthcheck.cjs').read_bytes()}
                with (patch.object(DEPLOY, 'ROOT', root),
                      patch.object(DEPLOY, 'bounded_archive', return_value=b'fixture'),
                      patch.object(DEPLOY, 'archive_files', return_value=files),
                      patch.object(DEPLOY, 'private', return_value=b'{"EXAMPLE":"fixture"}') as private):
                    staged = DEPLOY.stage(REVISION, {}, include_build_env=not sqlite)
                if sqlite:
                    private.assert_not_called()
                    self.assertFalse((staged / 'build.json').exists())
                    self.assertEqual((staged / 'Dockerfile').read_bytes(), files['scripts/ovh-autodeploy-sqlite.Dockerfile'])
                    self.assertEqual((staged / 'source/healthcheck.cjs').read_bytes(), files['scripts/ovh-autodeploy-healthcheck.cjs'])
                    self.assertIn(b'RUN --network=none --mount=type=bind,from=sqlite-draft',
                                  (staged / 'Dockerfile').read_bytes())
                else:
                    private.assert_called_once_with(root / 'build.json')
                    self.assertEqual(json.loads((staged / 'build.json').read_text())['EXAMPLE'], 'fixture')
                    self.assertEqual((staged / 'Dockerfile').read_bytes(), b'fixture')

    def test_regular_archive(self):
        self.assertEqual(set(DEPLOY.archive_files(archive())), {'package.json', 'pnpm-lock.yaml', 'next.config.ts'})

    def test_root_env_example_is_excluded_from_source(self):
        entry = tarfile.TarInfo('.env.example')
        entry.size = 7
        files = DEPLOY.archive_files(archive((entry, b'example')))
        self.assertNotIn('.env.example', files)

    def test_traversal_absolute_and_environment_paths_rejected(self):
        for name in ('../outside', '/outside', 'a/../../outside', 'a\\outside', '.env', 'nested/.env.production', 'nested/.env.example', '.git/config'):
            with self.subTest(name=name):
                entry = tarfile.TarInfo(name)
                entry.size = 1
                with self.assertRaises(RuntimeError):
                    DEPLOY.archive_files(archive((entry, b'x')))

    def test_symlink_and_hardlink_rejected(self):
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
            entry = tarfile.TarInfo('safe-name')
            entry.type = kind
            entry.linkname = '/etc/passwd'
            with self.assertRaises(RuntimeError):
                DEPLOY.archive_files(archive((entry, b'')))

    @unittest.skipUnless(os.name == 'posix', 'production pipe selector is POSIX; exercised on OVH/CI')
    def test_streaming_limit_aborts_large_archive_before_capture(self):
        with self.assertRaisesRegex(DEPLOY.DeploymentError, 'source_archive_too_large'):
            DEPLOY.bounded_archive([sys.executable, '-c', "import sys;sys.stdout.buffer.write(b'x'*65536)"], limit=1024)

    @unittest.skipUnless(os.name == 'posix', 'production pipe selector is POSIX; exercised on OVH/CI')
    def test_streaming_archive_small_output_and_timeout(self):
        self.assertEqual(DEPLOY.bounded_archive([sys.executable, '-c', "print('archive')"], limit=1024), b'archive\n')
        with self.assertRaisesRegex(DEPLOY.DeploymentError, 'archive_timeout'):
            DEPLOY.bounded_archive([sys.executable, '-c', 'import time;time.sleep(3)'], timeout=0.05)


class BuildFailureTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node is required for the image audit scanner')
    def test_sqlite_audit_scanner_detects_synthetic_contamination(self):
        names = ('CRON_SECRET', 'GSC_SERVICE_ACCOUNT_KEY', 'TURSO_AUTH_TOKEN', 'TURSO_DATABASE_URL')
        secrets = {name: 'synthetic-' + name for name in names}
        builder = {'State': {'Running': False, 'OOMKilled': False}}
        image = {'Id': 'sha256:synthetic', 'Os': 'linux', 'Config': {'User': '1001:1001',
                 'Labels': {'org.opencontainers.image.revision': REVISION}, 'Env': []}}
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            app = root / 'app'
            app.mkdir()
            (app / 'database').write_bytes(b'SQLite format 3\x00' + b'fixture')
            (app / 'leak.txt').write_text(secrets['CRON_SECRET'])
            (app / '.env.test').write_text('fixture')
            (root / 'build-resource-limits.json').write_text(json.dumps({'oomKilled': False,
                'memoryBytes': 2 * 1024**3, 'cpuQuota': 100000, 'cpuPeriod': 100000}))
            clean = {'filesScanned': 1, 'matches': [], 'envFiles': [], 'sqliteFiles': []}
            with (patch.object(DEPLOY, 'private', return_value=json.dumps(secrets).encode()),
                  patch.object(DEPLOY, 'inspect', side_effect=[builder, image]),
                  patch.object(DEPLOY, 'command', return_value=json.dumps(clean).encode()) as command,
                  patch.object(DEPLOY, 'write_json')):
                DEPLOY.audit_sqlite_image(root, image['Id'], REVISION)
            scanner = command.call_args.args[0][-1].replace("walk('/app')", 'walk(' + json.dumps(str(app)) + ')')
            result = subprocess.run(['node', '-e', scanner], input=json.dumps(secrets).encode(),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=10)
            report = json.loads(result.stdout)
            self.assertEqual(len(report['sqliteFiles']), 1)
            self.assertEqual(len(report['envFiles']), 1)
            self.assertEqual([item['name'] for item in report['matches']], ['CRON_SECRET'])

    def test_sqlite_audit_rejects_identity_and_image_environment_drift(self):
        names = ('CRON_SECRET', 'GSC_SERVICE_ACCOUNT_KEY', 'TURSO_AUTH_TOKEN', 'TURSO_DATABASE_URL')
        secrets = {name: 'synthetic-' + name for name in names}
        builder = {'State': {'Running': False, 'OOMKilled': False}}
        image = {'Id': 'sha256:synthetic', 'Os': 'linux', 'Config': {'User': '1001:1001',
                 'Labels': {'org.opencontainers.image.revision': REVISION}, 'Env': ['NODE_ENV=production']}}
        variants = []
        wrong_revision = copy.deepcopy(image)
        wrong_revision['Config']['Labels']['org.opencontainers.image.revision'] = 'b' * 40
        variants.append(wrong_revision)
        leaked = copy.deepcopy(image)
        leaked['Config']['Env'].append('LEAK=' + secrets['CRON_SECRET'])
        variants.append(leaked)
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / 'build-resource-limits.json').write_text(json.dumps({'oomKilled': False,
                'memoryBytes': 2 * 1024**3, 'cpuQuota': 100000, 'cpuPeriod': 100000}))
            for variant in variants:
                with self.subTest(variant=variant), patch.object(DEPLOY, 'private', return_value=json.dumps(secrets).encode()), \
                     patch.object(DEPLOY, 'inspect', side_effect=[builder, variant]), \
                     patch.object(DEPLOY, 'command') as command:
                    with self.assertRaises(DEPLOY.DeploymentError):
                        DEPLOY.audit_sqlite_image(root, 'sha256:synthetic', REVISION)
                    command.assert_not_called()

    def test_sqlite_image_audit_fails_closed_and_does_not_stage_secrets(self):
        secret_names = ('CRON_SECRET', 'GSC_SERVICE_ACCOUNT_KEY', 'TURSO_AUTH_TOKEN', 'TURSO_DATABASE_URL')
        secrets = {name: 'synthetic-' + name for name in secret_names}
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / 'build-resource-limits.json').write_text(json.dumps({'oomKilled': False,
                'memoryBytes': 2 * 1024**3, 'cpuQuota': 100000, 'cpuPeriod': 100000}))
            for result, allowed in (({'filesScanned': 5, 'matches': [], 'envFiles': [], 'sqliteFiles': []}, True),
                                    ({'filesScanned': 5, 'matches': ['match'], 'envFiles': [], 'sqliteFiles': []}, False),
                                    ({'filesScanned': 5, 'matches': [], 'envFiles': [], 'sqliteFiles': ['db']}, False),
                                    ({'filesScanned': 0, 'matches': [], 'envFiles': [], 'sqliteFiles': []}, False)):
                with self.subTest(result=result), patch.object(DEPLOY, 'private', return_value=json.dumps(secrets).encode()), \
                     patch.object(DEPLOY, 'inspect', side_effect=[{'State': {'Running': False, 'OOMKilled': False}},
                         {'Id': 'sha256:synthetic', 'Os': 'linux', 'Config': {'User': '1001:1001',
                         'Labels': {'org.opencontainers.image.revision': REVISION}, 'Env': ['NODE_ENV=production']}}]), \
                     patch.object(DEPLOY, 'command', return_value=json.dumps(result).encode()) as command, \
                     patch.object(DEPLOY, 'write_json') as write:
                    if allowed:
                        DEPLOY.audit_sqlite_image(root, 'sha256:synthetic', REVISION)
                        payload = json.loads(command.call_args.kwargs['data'])
                        self.assertEqual(payload, secrets)
                        self.assertIn('--network', command.call_args.args[0])
                        write.assert_called_once()
                        self.assertNotIn('synthetic-CRON_SECRET', str(write.call_args))
                    else:
                        with self.assertRaises(DEPLOY.DeploymentError):
                            DEPLOY.audit_sqlite_image(root, 'sha256:synthetic', REVISION)
                        write.assert_not_called()

    def test_builder_shutdown_checked_even_if_build_preparation_fails(self):
        with patch.object(DEPLOY, 'resources'), patch.object(DEPLOY, 'preserved', return_value={}), \
             patch.object(DEPLOY, 'ensure_builder', side_effect=DEPLOY.DeploymentError('prepare_failed')), \
             patch.object(DEPLOY, 'command', return_value=b'') as command, \
             patch.object(DEPLOY, 'inspect', return_value={'State': {'Running': True, 'OOMKilled': False}}), \
             patch.object(DEPLOY, 'check_preserved') as preserved:
            with self.assertRaisesRegex(DEPLOY.DeploymentError, 'builder_not_stopped'):
                DEPLOY.build(pathlib.Path('/unused'), REVISION)
            self.assertIn(['docker', 'buildx', 'stop', DEPLOY.BUILDER], [x.args[0] for x in command.call_args_list])
            preserved.assert_called_once_with({})

    def test_sqlite_build_never_passes_runtime_snapshot_to_buildkit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            snapshot = pathlib.Path('/sensitive-runtime-snapshot/app.sqlite')
            with (patch.object(DEPLOY, 'resources'),
                  patch.object(DEPLOY, 'preserved', return_value={}),
                  patch.object(DEPLOY, 'ensure_builder'),
                  patch.object(DEPLOY, 'command', return_value=b''),
                  patch.object(DEPLOY, 'inspect', return_value={'State': {'Running': False, 'OOMKilled': False}}),
                  patch.object(DEPLOY, 'check_preserved'),
                  patch.object(DEPLOY.subprocess, 'Popen') as popen):
                popen.return_value.poll.return_value = 1
                popen.return_value.returncode = 1
                with self.assertRaisesRegex(DEPLOY.DeploymentError, 'build_failed'):
                    DEPLOY.build(root, REVISION, snapshot)
            args = popen.call_args.args[0]
            self.assertIn('DOLBOM_BUILD_MODE=sqlite', args)
            self.assertNotIn('--build-context', args)
            self.assertFalse(any('sensitive-runtime-snapshot' in arg for arg in args))


class OperationsTests(unittest.TestCase):
    def test_existing_operations_pins_follow_exact_source_manifest(self):
        old = dict(productionSha='a' * 40, packageSha256='b' * 64, sourceArchiveSha256='c' * 64, packagedFiles=605)
        new = dict(productionSha='d' * 40, packageSha256='e' * 64, sourceArchiveSha256='f' * 64, packagedFiles=610)
        original = ("IMAGE_SHA = '" + old['productionSha'] + "'\nPACKAGE_SHA = '" + old['packageSha256']
                    + "'\nSOURCE_SHA = '" + old['sourceArchiveSha256'] + "'\nassert 605 == 605\nassert 605 == 605\n")
        result = DEPLOY.update_operations(original.encode(), old, new).decode()
        self.assertIn(new['productionSha'], result)
        self.assertIn(new['sourceArchiveSha256'], result)
        self.assertEqual(result.count('== 610'), 2)

    def test_unexpected_operations_changes_block_deployment(self):
        old = dict(productionSha='a', packageSha256='b', sourceArchiveSha256='c', packagedFiles=1)
        with self.assertRaises(RuntimeError):
            DEPLOY.update_operations(b'# changed operator contract', old, old)


class RuntimeContractTests(unittest.TestCase):
    def setUp(self):
        self.old = {'Config': {'User': '1001:1001'}, 'HostConfig': {
            'PortBindings': {'3000/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '18109'}]},
            'Memory': 805306368, 'NanoCpus': 1000000000, 'PidsLimit': 128,
            'CapDrop': ['ALL'], 'SecurityOpt': ['no-new-privileges:true']}}
        self.live = copy.deepcopy(self.old)
        self.live['Config']['Env'] = ['NEXT_PUBLIC_LOCAL_PREVIEW=0', 'KEY=exact=value']
        self.live['NetworkSettings'] = {'Networks': {'dolbomjigi-production-runtime': {'Aliases': ['dolbomjigi-web']}}}
        self.wanted = {'NEXT_PUBLIC_LOCAL_PREVIEW': '0', 'KEY': 'exact=value'}

    def test_exact_contract(self):
        DEPLOY.runtime_contract(self.old, self.live, self.wanted)

    def test_port_resource_or_secret_drift_rejected(self):
        for key, value in [('Memory', 0), ('CapDrop', []), ('PortBindings', {})]:
            live = copy.deepcopy(self.live)
            live['HostConfig'][key] = value
            with self.assertRaises(RuntimeError):
                DEPLOY.runtime_contract(self.old, live, self.wanted)
        live = copy.deepcopy(self.live)
        live['Config']['Env'] = ['NEXT_PUBLIC_LOCAL_PREVIEW=1', 'KEY=exact=value']
        with self.assertRaises(RuntimeError):
            DEPLOY.runtime_contract(self.old, live, self.wanted)


class ExecutionGateTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'posix', 'production symlink behavior exercised on Linux')
    def test_dangling_database_marker_blocks_hosted_deployment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            auto = root / 'autodeploy'
            auto.mkdir()
            (root / 'LOCAL_DATABASE_ENABLED').symlink_to(root / 'missing-marker')
            live = {'Image': 'image-id', 'State': {'Running': True, 'OOMKilled': False,
                    'Health': {'Status': 'healthy'}}, 'RestartCount': 0,
                    'Config': {'Labels': {'org.opencontainers.image.revision': 'b' * 40}}}
            with (patch.object(DEPLOY, 'ROOT', root), patch.object(DEPLOY, 'AUTO', auto),
                  patch.object(DEPLOY, 'require_host'), patch.object(DEPLOY.os, 'umask'),
                  patch.object(DEPLOY, 'locks', return_value=contextlib.nullcontext()),
                  patch.object(DEPLOY, 'fetch_main', return_value=REVISION),
                  patch.object(DEPLOY, 'inspect', return_value=live),
                  patch.object(DEPLOY, 'recover_sqlite_scratch'),
                  patch.object(DEPLOY, 'clean_interrupted_canary'),
                  patch.object(DEPLOY, 'clean_interrupted_builder'),
                  patch.object(DEPLOY, 'ci_receipt', return_value={'revision': REVISION}),
                  patch.object(DEPLOY, 'stage') as stage):
                with self.assertRaisesRegex(DEPLOY.Deferred, 'local_database_promotion_unverified'):
                    DEPLOY.execute()
                stage.assert_not_called()

    def test_explicit_sqlite_probe_checks_even_when_revision_is_current(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            auto = root / 'autodeploy'
            auto.mkdir()
            (root / 'LOCAL_DATABASE_ENABLED').write_text('fixture')
            live = {'Image': 'image-id', 'State': {'Running': True, 'OOMKilled': False,
                    'Health': {'Status': 'healthy'}}, 'RestartCount': 0,
                    'Config': {'Labels': {'org.opencontainers.image.revision': REVISION}}}
            with (patch.object(DEPLOY, 'ROOT', root), patch.object(DEPLOY, 'AUTO', auto),
                  patch.object(DEPLOY, 'require_host'), patch.object(DEPLOY.os, 'umask'),
                  patch.object(DEPLOY, 'locks', return_value=contextlib.nullcontext()),
                  patch.object(DEPLOY, 'fetch_main', return_value=REVISION),
                  patch.object(DEPLOY, 'inspect', return_value=live),
                  patch.object(DEPLOY, 'recover_sqlite_scratch'),
                  patch.object(DEPLOY, 'clean_interrupted_canary'),
                  patch.object(DEPLOY, 'clean_interrupted_builder'),
                  patch.object(DEPLOY, 'ci_receipt', return_value={'revision': REVISION}) as ci,
                  patch.object(DEPLOY, 'sqlite_canary', return_value={'outcome': 'sqlite_canary_pass'}) as canary):
                self.assertEqual(DEPLOY.execute(sqlite_probe=True)['outcome'], 'sqlite_canary_pass')
                ci.assert_called_once_with(REVISION)
                canary.assert_called_once_with(REVISION, {'revision': REVISION})

    def scenario(self, current, failed=False, check=False):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            auto = root / 'autodeploy'
            auto.mkdir()
            if failed:
                (auto / 'failed-revision.json').write_text(json.dumps({'revision': REVISION}))
            live = {'Image': 'image-id', 'State': {'Running': True, 'OOMKilled': False,
                    'Health': {'Status': 'healthy'}}, 'RestartCount': 0,
                    'Config': {'Labels': {'org.opencontainers.image.revision': current}}}
            with contextlib.ExitStack() as stack:
                for obj, name, value in ((DEPLOY, 'ROOT', root), (DEPLOY, 'AUTO', auto)):
                    stack.enter_context(patch.object(obj, name, value))
                stack.enter_context(patch.object(DEPLOY, 'require_host'))
                stack.enter_context(patch.object(DEPLOY.os, 'umask'))
                stack.enter_context(patch.object(DEPLOY, 'locks', side_effect=lambda names: contextlib.nullcontext()))
                stack.enter_context(patch.object(DEPLOY, 'fetch_main', return_value=REVISION))
                stack.enter_context(patch.object(DEPLOY, 'inspect', return_value=live))
                stack.enter_context(patch.object(DEPLOY, 'recover_sqlite_scratch'))
                stack.enter_context(patch.object(DEPLOY, 'clean_interrupted_canary'))
                stack.enter_context(patch.object(DEPLOY, 'clean_interrupted_builder'))
                ci = stack.enter_context(patch.object(DEPLOY, 'ci_receipt', return_value={'revision': REVISION}))
                stage = stack.enter_context(patch.object(DEPLOY, 'stage'))
                build = stack.enter_context(patch.object(DEPLOY, 'build'))
                if failed:
                    with self.assertRaises(DEPLOY.Deferred):
                        DEPLOY.execute(check_only=check)
                    ci.assert_not_called()
                else:
                    result = DEPLOY.execute(check_only=check)
                    self.assertEqual(result['outcome'], 'current' if current == REVISION else 'eligible')
                stage.assert_not_called()
                build.assert_not_called()

    def test_unchanged_revision_never_builds_or_queries_ci(self):
        self.scenario(REVISION)

    def test_check_mode_does_not_build_eligible_revision(self):
        self.scenario('b' * 40, check=True)

    def test_failed_revision_is_quarantined(self):
        self.scenario('b' * 40, failed=True)


class RollbackTests(unittest.TestCase):
    def exercise(self, healthy=True):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary) / 'app'
            auto = root / 'autodeploy'
            release = root / 'releases/auto-example'
            backup = release / 'rollback'
            auto.mkdir(parents=True)
            backup.mkdir(parents=True)
            (backup / 'source').mkdir()
            (backup / 'source/old.txt').write_text('old immutable source')
            (root / 'source').mkdir()
            (root / 'source/partial.txt').write_text('incomplete replacement')
            files = {'compose.yaml': True, 'build.json': True, 'database-preflight.json': True,
                     'health-observation.json': False, 'current-release.json': True}
            contents = {'compose.yaml': 'old image', 'build.json': '{}',
                        'database-preflight.json': '{"sampleRobotSlug":"dasom-k"}',
                        'current-release.json': '{"revision":"old"}'}
            for name, content in contents.items():
                (backup / name).write_text(content)
                (root / name).write_text('new incomplete receipt')
            (root / 'health-observation.json').write_text('new health receipt')
            (root / 'health-observation.pending').write_text('partial observation')
            (auto / 'inflight.json').write_text('{}')
            (backup / 'transaction.json').write_text(json.dumps({'files': files, 'oldImage': 'old-image',
                                                               'oldRuntime': {}, 'revision': REVISION}))
            # Directory fsync is Linux-specific. Test rollback state transitions on Windows too.
            with patch.object(DEPLOY, 'ROOT', root), patch.object(DEPLOY, 'AUTO', auto), \
                 patch.object(DEPLOY, 'atomic', lambda p, data: p.write_bytes(data)), \
                 patch.object(DEPLOY, 'compose_up') as compose, \
                 patch.object(DEPLOY, 'runtime_contract') as contract, \
                 patch.object(DEPLOY, 'smoke') as smoke, \
                 patch.object(DEPLOY, 'wait_healthy', side_effect=None if healthy else RuntimeError('unhealthy'), return_value={}):
                if not healthy:
                    with self.assertRaises(RuntimeError):
                        DEPLOY.restore(release)
                    self.assertTrue((auto / 'inflight.json').exists())
                    self.assertFalse((release / 'rollback.json').exists())
                    return
                DEPLOY.restore(release)
                compose.assert_called_once()
                contract.assert_called_once()
                self.assertEqual(smoke.call_count, 2)
                self.assertTrue(smoke.call_args.kwargs['public'])
            self.assertEqual((root / 'source/old.txt').read_text(), 'old immutable source')
            self.assertFalse((root / 'source/partial.txt').exists())
            self.assertEqual((release / 'failed-source/partial.txt').read_text(), 'incomplete replacement')
            for name, content in contents.items():
                self.assertEqual((root / name).read_text(), content)
            self.assertFalse((root / 'health-observation.json').exists())
            self.assertFalse((root / 'health-observation.pending').exists())
            self.assertFalse((auto / 'inflight.json').exists())
            self.assertEqual(json.loads((auto / 'failed-revision.json').read_text())['revision'], REVISION)

    def test_partial_source_and_receipts_restore_before_success(self):
        self.exercise()

    def test_unhealthy_rollback_retains_recovery_marker_and_never_claims_pass(self):
        self.exercise(healthy=False)


if __name__ == '__main__':
    unittest.main()
