#!/usr/bin/env python3
"""CI-gated dolbomjigi deployment. Only stdlib; secrets stay on the host.

Installed separately from the shared runner so other applications are unaffected.
The app lock covers a whole run; host build/backup locks protect every mutation.
"""
import argparse
import contextlib
import datetime as dt
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import selectors
import secrets
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import tarfile
import time
import urllib.error
import urllib.request

ROOT = Path('/opt/dolbomjigi-production')
AUTO = ROOT / 'autodeploy'
REPO = AUTO / 'repo.git'
REMOTE = 'https://github.com/lsk7209/dolbomjigi.git'
API = 'https://api.github.com/repos/lsk7209/dolbomjigi'
BASELINE = 'e0c404ec4579f95f62ff22fa298357d7c7b3db91'
NAME = 'dolbomjigi-production-web'
CANARY = 'dolbomjigi-autodeploy-canary'
BUILDER = 'dolbomjigi-autodeploy-bounded'
HOST = 'dolbomjigi.ehon365.kr'
SQLITE_DOCKERFILE_SHA256 = '72db2de29d40805ce131d3ee5bf3cb2da3156d0cd790f693bc3edfcc2d446d25'
SQLITE_SNAPSHOT_SHA256 = 'fc9b7f2795ef2d5aa898ecb43407b43a9296106a9ef46c71ef5ed457d08d23c3'
SQLITE_HEALTHCHECK_SHA256 = '644c767b6793f68634a768e3dbc6226c9275d295ba6214ef20f50cc2acb43af0'
LOCKS = ('ovh-dolbomjigi-build.lock', 'ovh-foundation.lock',
         'ovh-b2-backup.lock', 'ovh-dolbomjigi-cron.lock')
SHA = re.compile(r'[0-9a-f]{40}')
PRIVATE_FILES = ('compose.yaml', 'runtime.env', 'build.json', 'image.json',
                 'source-manifest.json', 'source.tgz', 'runtime.json',
                 'image-security.json', 'private-parity.json', 'database-preflight.json',
                 'dolbomjigi-operations.remote.py', 'cron-ownership.json')
OPTIONAL_FILES = ('current-release.json', 'health-observation.json')
SQLITE_SCRATCH = Path('/run/dolbomjigi-sqlite-canary')


class Deferred(Exception):
    pass


class DeploymentError(RuntimeError):
    """Only fixed, nonsecret reason codes may be used here."""


def require(condition, code):
    if not condition:
        raise DeploymentError(code)


def require_host():
    require(socket.gethostname() == 'vps-ce781f0f' and os.geteuid() == 0, 'wrong_host')
    require(ROOT.is_dir() and not ROOT.is_symlink() and ROOT.stat().st_uid == 0, 'unsafe_root')


def command(args, *, data=None, timeout=120, env=None):
    result = subprocess.run(args, input=data, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=timeout, env=env)
    require(result.returncode == 0, 'child_failed')
    return result.stdout


def read_json(path):
    return json.loads(path.read_text())


def private(path):
    info = path.lstat()
    require(path.is_file() and not path.is_symlink() and info.st_uid == 0
            and info.st_mode & 0o077 == 0, 'protected_file_required')
    return path.read_bytes()


def atomic(path, data):
    pending = path.with_name(path.name + '.autodeploy-pending')
    with pending.open('xb') as stream:
        os.chmod(pending, 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(pending, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path, value):
    atomic(path, (json.dumps(value, indent=2) + '\n').encode())


@contextlib.contextmanager
def locks(names):
    import fcntl
    with contextlib.ExitStack() as stack:
        for name in names:
            handle = stack.enter_context(open('/run/lock/' + name, 'a'))
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Deferred('lock_busy') from None
        yield


def inspect(name):
    return json.loads(command(['docker', 'inspect', name]))[0]


def healthy(item, image=None):
    require(item['State']['Running'] and not item['State']['OOMKilled']
            and item['State'].get('Health', {}).get('Status') == 'healthy'
            and item['RestartCount'] == 0, 'container_unhealthy')
    if image:
        require(item['Image'] == image, 'runtime_image_mismatch')


def git(*args):
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0')
    return command(['git', '--git-dir', str(REPO), *args], env=env).decode().strip()


def fetch_main():
    require(REPO.is_dir() and not REPO.is_symlink(), 'bare_repo_missing')
    require(git('rev-parse', '--is-bare-repository') == 'true', 'bare_repo_required')
    require(git('config', '--get', 'remote.origin.url') == REMOTE, 'origin_mismatch')
    git('fetch', '--no-tags', 'origin', '+refs/heads/main:refs/remotes/origin/main')
    revision = git('rev-parse', 'refs/remotes/origin/main')
    require(SHA.fullmatch(revision), 'invalid_revision')
    git('merge-base', '--is-ancestor', BASELINE, revision)
    return revision


def selected_ci_run(document, revision):
    runs = [run for run in document.get('workflow_runs', [])
            if run.get('head_sha') == revision and run.get('head_branch') == 'main'
            and run.get('event') == 'push'
            and run.get('path') == '.github/workflows/ci.yml'
            and run.get('repository', {}).get('full_name') == 'lsk7209/dolbomjigi'
            and run.get('head_repository', {}).get('full_name') == 'lsk7209/dolbomjigi']
    if not runs:
        return None
    # A successful old attempt must not override a newer failed/pending rerun.
    return max(runs, key=lambda value: (value.get('run_number', 0), value.get('run_attempt', 0)))


def ci_passed(document, revision):
    """Accept exact main push run, never a PR run, fork, stale ref or skipped CI."""
    run = selected_ci_run(document, revision)
    if not run:
        return False
    return (run.get('head_sha') == revision and run.get('head_branch') == 'main'
               and run.get('event') == 'push' and run.get('status') == 'completed'
               and run.get('conclusion') == 'success'
               and run.get('path') == '.github/workflows/ci.yml'
               and run.get('repository', {}).get('full_name') == 'lsk7209/dolbomjigi'
               and run.get('head_repository', {}).get('full_name') == 'lsk7209/dolbomjigi'
               )


def ci_receipt(revision):
    url = API + '/actions/workflows/ci.yml/runs?branch=main&event=push&per_page=20'
    headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'dolbomjigi-ovh-autodeploy'}
    # Public repository: no new token or account permission is necessary.
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=25) as response:
            body = json.load(response)
    except (urllib.error.URLError, ValueError):
        raise Deferred('ci_api_unavailable') from None
    if not ci_passed(body, revision):
        raise Deferred('ci_not_successful')
    run = selected_ci_run(body, revision)
    return {'revision': revision, 'runId': run['id'], 'url': run['html_url']}


def resources():
    memory = int(next(x.split()[1] for x in Path('/proc/meminfo').read_text().splitlines()
                      if x.startswith('MemAvailable:'))) * 1024
    if memory < 3 * 1024**3 or shutil.disk_usage(ROOT).free < 10 * 1024**3:
        raise Deferred('insufficient_resources')


def archive_files(blob):
    files = {}
    require(len(blob) <= 200 * 1024**2, 'source_archive_too_large')
    with tarfile.open(fileobj=io.BytesIO(blob), mode='r:') as archive:
        members = archive.getmembers()
        require(len(members) <= 10000, 'too_many_source_entries')
        for member in members:
            path = PurePosixPath(member.name)
            require(not path.is_absolute() and path.as_posix() == member.name.rstrip('/')
                    and not any(x in ('..', '.', '.git', '.tmp', '.goal-harness') for x in path.parts)
                    and '\\' not in member.name, 'unsafe_archive_path')
            require(member.isdir() or member.isfile(), 'archive_link_or_device')
            # The tracked root example is documentation, never a build input.
            if member.name == '.env.example' and member.isfile():
                continue
            require(not any(x.startswith('.env') for x in path.parts), 'environment_file_in_source')
            if member.isfile():
                require(member.name not in files and member.size <= 32 * 1024**2, 'invalid_source_file')
                files[member.name] = archive.extractfile(member).read()
    require({'package.json', 'pnpm-lock.yaml', 'next.config.ts'} <= files.keys(), 'source_incomplete')
    return files


def bounded_archive(args, limit=200 * 1024**2, timeout=120):
    """Bound stdout during production, before buffering a possibly huge archive."""
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    chunks = []
    size = 0
    deadline = time.monotonic() + timeout
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                require(time.monotonic() < deadline, 'archive_timeout')
                if not selector.select(timeout=min(1, max(0, deadline - time.monotonic()))):
                    continue
                chunk = os.read(process.stdout.fileno(), min(65536, limit - size + 1))
                if not chunk:
                    break
                size += len(chunk)
                require(size <= limit, 'source_archive_too_large')
                chunks.append(chunk)
        require(process.wait(timeout=10) == 0, 'archive_failed')
        return b''.join(chunks)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        process.stdout.close()


def stage(revision, receipt, *, include_build_env=True):
    blob = bounded_archive(['git', '--git-dir', str(REPO), 'archive', '--format=tar', revision])
    files = archive_files(blob)
    if not include_build_env:
        dockerfile = files.get('scripts/ovh-autodeploy-sqlite.Dockerfile', b'')
        require(hashlib.sha256(dockerfile).hexdigest() == SQLITE_DOCKERFILE_SHA256,
                'sqlite_dockerfile_unapproved')
        snapshot_helper = files.get('scripts/ovh-autodeploy-sqlite-snapshot.py', b'')
        require(hashlib.sha256(snapshot_helper).hexdigest() == SQLITE_SNAPSHOT_SHA256,
                'sqlite_snapshot_helper_unapproved')
        healthcheck = files.get('scripts/ovh-autodeploy-healthcheck.cjs', b'')
        require(hashlib.sha256(healthcheck).hexdigest() == SQLITE_HEALTHCHECK_SHA256,
                'sqlite_healthcheck_unapproved')
    root = ROOT / 'releases' / ('auto-' + revision[:12] + '-' + dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S'))
    root.mkdir(mode=0o700)
    source = root / 'source'
    source.mkdir(mode=0o700)
    config = files['next.config.ts'].decode()
    require(config.count('const nextConfig: NextConfig = {') == 1
            and not re.search(r'\b(output|experimental)\s*:', config), 'standalone_overlay_needs_review')
    config = config.replace('const nextConfig: NextConfig = {',
                            'const nextConfig: NextConfig = {\n  output: "standalone",\n  experimental: { cpus: 1 },', 1)
    files['next.config.ts'] = config.encode()
    files['healthcheck.cjs'] = ((ROOT / 'source/healthcheck.cjs').read_bytes() if include_build_env
                                else healthcheck)
    files['.dockerignore'] = b'node_modules\n.next\n.git\n.env*\n.goal-harness\n.tmp\n'
    for name, content in files.items():
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz') as archive:
        for name, content in sorted(files.items()):
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            entry.mode = 0o644
            archive.addfile(entry, io.BytesIO(content))
    package = stream.getvalue()
    manifest = {'productionSha': revision, 'sourceArchiveSha256': hashlib.sha256(blob).hexdigest(),
                'packageSha256': hashlib.sha256(package).hexdigest(), 'packagedFiles': len(files),
                'files': [{'path': name, 'sha256': hashlib.sha256(content).hexdigest()}
                          for name, content in sorted(files.items())],
                'overlays': ['next.config.ts standalone/cpus1', 'healthcheck.cjs', '.dockerignore']}
    write_json(root / 'source-manifest.json', manifest)
    atomic(root / 'source.tgz', package)
    write_json(root / 'ci.json', receipt)
    if include_build_env:
        dockerfile = (ROOT / 'Dockerfile').read_bytes()
    atomic(root / 'Dockerfile', dockerfile)
    atomic(root / 'buildkitd.toml', (ROOT / 'buildkitd.toml').read_bytes())
    if include_build_env:
        values = json.loads(private(ROOT / 'build.json'))
        require(all(isinstance(x, str) for x in values.values()), 'environment_values_invalid')
        values.update(VERCEL_GIT_COMMIT_SHA=revision, NEXT_PUBLIC_LOCAL_PREVIEW='0')
        write_json(root / 'build.json', values)
    return root


def preserved(exclude=()):
    ids = command(['docker', 'ps', '-q']).decode().split()
    if not ids:
        return {}
    return {x['Id']: (x['State']['StartedAt'], x['RestartCount'])
            for x in json.loads(command(['docker', 'inspect', *ids]))
            if x['Name'].lstrip('/') not in exclude and not x['HostConfig'].get('AutoRemove')}


def check_preserved(before):
    for cid, state in before.items():
        current = inspect(cid)
        require(current['State']['Running'] and (current['State']['StartedAt'], current['RestartCount']) == state,
                'other_workload_changed')


def load_runtime(root, revision):
    spec = importlib.util.spec_from_file_location('runtime', ROOT / 'dolbomjigi-runtime.remote.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.ROOT, module.SHA, module.BUILDER = root, revision, BUILDER
    module.environment = lambda: json.loads(private(root / 'build.json'))
    return module


def scan_sqlite_image(image, values):
    names = ('CRON_SECRET', 'GSC_SERVICE_ACCOUNT_KEY', 'TURSO_AUTH_TOKEN', 'TURSO_DATABASE_URL')
    require(isinstance(values, dict) and all(isinstance(values.get(k), str) and len(values[k]) >= 8 for k in names), 'audit_environment_invalid')
    code = r'''const fs=require('node:fs'),path=require('node:path');
const secrets=JSON.parse(fs.readFileSync(0,'utf8'));
const envFiles=[],matches=[],sqliteFiles=[];let count=0;
function walk(dir){for(const e of fs.readdirSync(dir,{withFileTypes:true})){const p=path.join(dir,e.name);if(e.isSymbolicLink())continue;if(e.isDirectory())walk(p);else if(e.isFile()){count++;if(e.name.startsWith('.env')||e.name==='build.json'||e.name==='runtime.env')envFiles.push(p);
const data=fs.readFileSync(p);if(data.subarray(0,16).equals(Buffer.from('SQLite format 3\0')))sqliteFiles.push(p);for(const [name,value] of Object.entries(secrets)){const raw=Buffer.from(value);const escaped=Buffer.from(JSON.stringify(value).slice(1,-1));if(data.includes(raw)||(escaped.compare(raw)!==0&&data.includes(escaped)))matches.push({name,path:p});}}}}
walk('/app');console.log(JSON.stringify({filesScanned:count,matches,envFiles,sqliteFiles}));'''
    result = json.loads(command(['docker', 'run', '--rm', '-i', '--network', 'none', '--read-only',
        '--user', '1001:1001', '--memory', '512m', '--cpus', '1', '--pids-limit', '64',
        '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true', '--entrypoint',
        'node', image, '-e', code], data=json.dumps({k: values[k] for k in names}).encode()))
    require(type(result.get('filesScanned')) is int and result['filesScanned'] > 0
            and result.get('matches') == [] and result.get('envFiles') == []
            and result.get('sqliteFiles') == [], 'image_audit_failed')
    return result


def audit_sqlite_image(root, image, revision):
    """Audit a local-database image without importing the fenced legacy deploy module."""
    limits = read_json(root / 'build-resource-limits.json')
    require(limits.get('oomKilled') is False and limits.get('memoryBytes') == 2 * 1024**3
            and limits.get('cpuQuota') == limits.get('cpuPeriod') == 100000, 'invalid_build_limits')
    builder = inspect('buildx_buildkit_' + BUILDER + '0')
    require(not builder['State']['Running'] and not builder['State']['OOMKilled'], 'builder_not_stopped')
    values = json.loads(private(ROOT / 'build.json'))
    names = ('CRON_SECRET', 'GSC_SERVICE_ACCOUNT_KEY', 'TURSO_AUTH_TOKEN', 'TURSO_DATABASE_URL')
    require(isinstance(values, dict) and all(isinstance(values.get(k), str) and len(values[k]) >= 8 for k in names), 'audit_environment_invalid')
    inspected = inspect(image)
    config = inspected['Config']
    require(inspected['Id'] == image and inspected['Os'] == 'linux' and config['User'] == '1001:1001'
            and config['Labels']['org.opencontainers.image.revision'] == revision, 'image_identity_invalid')
    require(all(values[k] not in env for env in (config.get('Env') or []) for k in names), 'image_environment_secret')
    result = scan_sqlite_image(image, values)
    write_json(root / 'image-security.json', {'imageId': image, **result})


def ensure_builder(root):
    probe = subprocess.run(['docker', 'buildx', 'inspect', BUILDER], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
    if probe.returncode:
        command(['docker', 'buildx', 'create', '--name', BUILDER, '--driver', 'docker-container',
                 '--driver-opt', 'memory=2g', '--driver-opt', 'cpu-period=100000',
                 '--driver-opt', 'cpu-quota=100000', '--driver-opt', 'restart-policy=no',
                 '--buildkitd-config', str(root / 'buildkitd.toml')])
    command(['docker', 'buildx', 'inspect', '--bootstrap', BUILDER])
    item = inspect('buildx_buildkit_' + BUILDER + '0')
    require(item['HostConfig']['Memory'] == 2 * 1024**3
            and item['HostConfig']['CpuQuota'] == item['HostConfig']['CpuPeriod'] == 100000,
            'builder_limits_invalid')


def build(root, revision, snapshot=None):
    resources()
    before = preserved()
    image = 'ovh-dolbomjigi-production:' + revision + ('-sqlite-canary' if snapshot else '')
    build_inputs = (['--build-arg', 'DOLBOM_BUILD_MODE=sqlite'] if snapshot else
                    ['--secret', 'id=buildenv,src=' + str(root / 'build.json')])
    try:
        ensure_builder(root)
        with (root / 'build.log').open('xb') as log:
            process = subprocess.Popen(['docker', 'buildx', 'build', '--builder', BUILDER,
                '--load', '--progress=plain', *build_inputs,
                '--build-arg', 'REVISION=' + revision, '-f', str(root / 'Dockerfile'),
                '-t', image, str(root / 'source')], stdout=log, stderr=subprocess.STDOUT)
            deadline = time.monotonic() + 2700
            try:
                while process.poll() is None:
                    available = int(next(x.split()[1] for x in Path('/proc/meminfo').read_text().splitlines()
                                         if x.startswith('MemAvailable:'))) * 1024
                    require(available >= 1024**3 and shutil.disk_usage(ROOT).free >= 5 * 1024**3,
                            'resource_reserve_low')
                    require(time.monotonic() < deadline, 'build_timeout')
                    time.sleep(3)
                require(process.returncode == 0, 'build_failed')
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=30)
    finally:
        try:
            command(['docker', 'buildx', 'stop', BUILDER], timeout=60)
            stopped = inspect('buildx_buildkit_' + BUILDER + '0')
            require(not stopped['State']['Running'] and not stopped['State']['OOMKilled'], 'builder_not_stopped')
        finally:
            check_preserved(before)
    builder = inspect('buildx_buildkit_' + BUILDER + '0')
    require(not builder['State']['Running'] and not builder['State']['OOMKilled'], 'builder_not_stopped')
    write_json(root / 'build-resource-limits.json', {'memoryBytes': 2 * 1024**3,
               'cpuQuota': 100000, 'cpuPeriod': 100000, 'oomKilled': False})
    item = json.loads(command(['docker', 'image', 'inspect', image]))[0]
    require(item['Config']['User'] == '1001:1001'
            and item['Config']['Labels']['org.opencontainers.image.revision'] == revision,
            'image_identity_invalid')
    write_json(root / 'image.json', {'image': image, 'imageId': item['Id'], 'revision': revision})
    if snapshot:
        audit_sqlite_image(root, item['Id'], revision)
    else:
        load_runtime(root, revision).audit()
    return item['Id']

def probe(port, path, *, status=200, contains=None, public=False):
    url = ('https://' + HOST if public else 'http://127.0.0.1:' + str(port)) + path
    request = urllib.request.Request(url, headers={'Host': HOST, 'User-Agent': 'dolbomjigi-deploy-health'})
    try:
        response = urllib.request.urlopen(request, timeout=25)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        body = response.read(8 * 1024**2).decode()
        require(response.status == status and (not contains or contains in body), 'http_health_failed')
        return {'path': path, 'status': response.status}


def smoke(port, sample_slug, public=False):
    checks = [probe(port, '/', public=public), probe(port, '/authors', public=public),
              probe(port, '/robot/' + sample_slug, contains=sample_slug, public=public),
              probe(port, '/api/cron/index-published', status=401, public=public)]
    for path in ('/sitemap.xml', '/api/feed', '/feed.xml'):
        checks.append(probe(port, path, public=public))
    return checks


def smoke_in_canary(sample_slug):
    """Probe the SQLite canary from its own network namespace, without a host port."""
    paths = [('/', 200), ('/authors', 200), ('/robot/' + sample_slug, 200),
             ('/api/cron/index-published', 401), ('/sitemap.xml', 200),
             ('/api/feed', 200), ('/feed.xml', 200)]
    script = r'''const fs=require('node:fs');
const {slug,paths}=JSON.parse(fs.readFileSync(0,'utf8'));
(async()=>{const results=[];for(let i=0;i<paths.length;i++){
  const [path,status]=paths[i];try{
    const r=await fetch('http://127.0.0.1:3000'+path,{headers:{Host:'dolbomjigi.ehon365.kr','User-Agent':'dolbomjigi-deploy-health'},signal:AbortSignal.timeout(25000)});
    if(r.status!==status){process.stdout.write(JSON.stringify({failed:i,reason:'status'}));return;}
    const chunks=[];let size=0;if(r.body)for await(const chunk of r.body){size+=chunk.length;if(size>8*1024*1024)throw Error('oversized');chunks.push(chunk);}
    const body=Buffer.concat(chunks).toString('utf8');if(path==='/robot/'+slug&&!body.includes(slug)){process.stdout.write(JSON.stringify({failed:i,reason:'body'}));return;}
    results.push({path,status:r.status});
  }catch(e){const reason=e.message==='oversized'?'oversized':e.name==='TimeoutError'?'timeout':'request';process.stdout.write(JSON.stringify({failed:i,reason}));return;}}
  process.stdout.write(JSON.stringify(results));
})().catch(()=>{process.stdout.write('{}')});'''
    checks = json.loads(command(['docker', 'exec', '-i', CANARY, 'node', '-e', script],
                                data=json.dumps({'slug': sample_slug, 'paths': paths}).encode(), timeout=240))
    if (isinstance(checks, dict) and set(checks) == {'failed', 'reason'} and
            type(checks['failed']) is int and 0 <= checks['failed'] < len(paths) and
            checks['reason'] in ('status', 'body', 'oversized', 'timeout', 'request')):
        raise DeploymentError('http_route_' + str(checks['failed']) + '_' + checks['reason'])
    require(checks == [{'path': path, 'status': status} for path, status in paths], 'http_health_failed')
    return checks


def wait_healthy(name, image):
    for _ in range(90):
        item = inspect(name)
        require(item['State']['Running'] and not item['State']['OOMKilled'], 'runtime_stopped')
        if item['State'].get('Health', {}).get('Status') == 'healthy':
            healthy(item, image)
            return item
        time.sleep(1)
    raise DeploymentError('runtime_health_timeout')


def remove_canary(image):
    item = inspect_optional(CANARY)
    if item is None:
        return
    require(item['Image'] == image and item['Config'].get('Labels', {}).get('ovh.autodeploy') == 'dolbomjigi',
            'canary_not_owned')
    command(['docker', 'stop', '--time', '15', CANARY], timeout=25)
    command(['docker', 'rm', CANARY])
    require(inspect_optional(CANARY) is None, 'canary_removal_unverified')


def inspect_optional(name):
    probe = subprocess.run(['docker', 'inspect', name], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if probe.returncode:
        missing = (b'error: no such object: ' + name.encode(),
                   b'error: no such container: ' + name.encode())
        require(probe.returncode == 1 and probe.stdout.strip() in (b'', b'[]')
                and probe.stderr.strip().lower() in missing,
                'docker_inspect_unverified')
        return None
    items = json.loads(probe.stdout)
    require(isinstance(items, list) and len(items) == 1, 'docker_inspect_unverified')
    return items[0]


def clean_interrupted_canary():
    item = inspect_optional(CANARY)
    if item is not None:
        with locks(LOCKS):
            remove_canary(item['Image'])  # requires exact name and ownership label


def clean_interrupted_builder():
    name = 'buildx_buildkit_' + BUILDER + '0'
    item = inspect_optional(name)
    if item is not None and item['State']['Running']:
        with locks(LOCKS):
            item = inspect(name)
            require(item['HostConfig']['Memory'] == 2 * 1024**3
                    and item['HostConfig']['CpuQuota'] == item['HostConfig']['CpuPeriod'] == 100000,
                    'builder_recovery_identity_failed')
            command(['docker', 'buildx', 'stop', BUILDER], timeout=60)
            require(not inspect(name)['State']['Running'], 'builder_recovery_failed')


def scratch_mounts():
    """Mountpoints are checked separately: lstat alone accepts bind mounts."""
    mounts = set()
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        fields = line.split()
        require('-' in fields, 'scratch_mountinfo_invalid')
        mounts.add(fields[4].replace('\\040', ' '))
    return mounts


def validate_scratch(root=None):
    root = root or SQLITE_SCRATCH
    require(root.is_absolute() and root.parent == Path('/run')
            and root.name == SQLITE_SCRATCH.name, 'scratch_path_invalid')
    mount_lines = Path('/proc/self/mountinfo').read_text().splitlines()
    run_mounts = [line.split(' - ', 1)[1].split() for line in mount_lines
                  if ' - ' in line and line.split()[4] == '/run']
    require(len(run_mounts) == 1 and run_mounts[0][0] == 'tmpfs', 'scratch_tmpfs_required')
    mounts = scratch_mounts()
    require(str(root) not in mounts, 'scratch_mount_found')
    parent = root.parent.lstat()
    require(stat.S_ISDIR(parent.st_mode) and parent.st_uid == 0
            and not root.parent.is_symlink(), 'scratch_parent_invalid')
    if not root.exists() and not root.is_symlink():
        return False
    info = root.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
            and info.st_mode & 0o777 == 0o700
            and info.st_dev == parent.st_dev, 'scratch_identity_invalid')
    children = list(root.iterdir())
    require(info.st_nlink == 2 + sum(child.is_dir() and not child.is_symlink() for child in children),
            'scratch_identity_invalid')
    snapshot_files = []
    for child in children:
        require(str(child) not in mounts, 'scratch_mount_found')
        details = child.lstat()
        if child.name == 'app.sqlite':
            require(stat.S_ISREG(details.st_mode) and details.st_uid == 0
                    and details.st_nlink in (1, 2) and details.st_mode & 0o777 in (0o600, 0o444),
                    'scratch_content_invalid')
            snapshot_files.append(details)
        elif re.fullmatch(r'\.release-snapshot-[a-z0-9_]+', child.name):
            require(stat.S_ISDIR(details.st_mode) and details.st_uid == 0
                    and details.st_nlink == 2 and details.st_mode & 0o777 == 0o700,
                    'scratch_content_invalid')
            contents = list(child.iterdir())
            require(len(contents) <= 4, 'scratch_content_invalid')
            for pending in contents:
                info = pending.lstat()
                require(pending.name in ('app.sqlite', 'app.sqlite-journal', 'app.sqlite-wal',
                                         'app.sqlite-shm') and str(pending) not in mounts
                        and stat.S_ISREG(info.st_mode) and info.st_uid == 0
                        and info.st_nlink in (1, 2) and info.st_mode & 0o777 in (0o600, 0o444),
                        'scratch_content_invalid')
                if pending.name == 'app.sqlite':
                    snapshot_files.append(info)
                else:
                    require(info.st_nlink == 1, 'scratch_content_invalid')
        else:
            raise DeploymentError('scratch_content_invalid')
    linked = [info for info in snapshot_files if info.st_nlink == 2]
    require(not linked or (len(linked) == 2 and len(snapshot_files) == 2
            and linked[0].st_dev == linked[1].st_dev and linked[0].st_ino == linked[1].st_ino),
            'scratch_content_invalid')
    return True


def clear_scratch(root=None):
    root = root or SQLITE_SCRATCH
    """Called only with app and host locks, after container/builder recovery."""
    if not validate_scratch(root):
        return
    # Descriptor-relative deletion closes the path-replacement window.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        require(os.fstat(fd).st_ino == root.lstat().st_ino, 'scratch_identity_changed')
        for child in root.iterdir():
            if child.name == 'app.sqlite':
                os.unlink(child.name, dir_fd=fd)
            else:
                nested = os.open(child.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    for pending in child.iterdir():
                        os.unlink(pending.name, dir_fd=nested)
                finally:
                    os.close(nested)
                os.rmdir(child.name, dir_fd=fd)
    finally:
        os.close(fd)
    root.rmdir()


def recover_sqlite_scratch(root=None):
    root = root or SQLITE_SCRATCH
    if not validate_scratch(root):
        return
    item = inspect_optional(CANARY)
    if item is not None:
        mounts = item.get('Mounts', [])
        require(item['Config'].get('Labels', {}).get('ovh.autodeploy') == 'dolbomjigi'
                and item['HostConfig']['NetworkMode'] == 'none' and len(mounts) == 1
                and mounts[0]['Type'] == 'bind' and mounts[0]['Source'] == str(root / 'app.sqlite')
                and mounts[0]['Destination'] == '/data/app.sqlite' and mounts[0]['RW'] is False,
                'scratch_canary_identity_invalid')
        remove_canary(item['Image'])
        require(inspect_optional(CANARY) is None, 'scratch_canary_active')
    item = inspect_optional('buildx_buildkit_' + BUILDER + '0')
    if item is not None:
        require(item['HostConfig']['Memory'] == 2 * 1024**3
                and item['HostConfig']['CpuQuota'] == item['HostConfig']['CpuPeriod'] == 100000,
                'scratch_builder_identity_invalid')
        if item['State']['Running']:
            command(['docker', 'buildx', 'stop', BUILDER], timeout=60)
            require(not inspect('buildx_buildkit_' + BUILDER + '0')['State']['Running'],
                    'scratch_builder_active')
    clear_scratch(root)


@contextlib.contextmanager
def sqlite_scratch():
    require(not validate_scratch(), 'scratch_recovery_required')
    require(not Path('/proc/swaps').read_text().splitlines()[1:], 'scratch_swap_unsafe')
    require(shutil.disk_usage('/run').free >= 32 * 1024**2, 'scratch_capacity_low')
    SQLITE_SCRATCH.mkdir(mode=0o700)
    require(validate_scratch(), 'scratch_identity_invalid')
    try:
        yield SQLITE_SCRATCH
    except BaseException as operation_error:
        try:
            recover_sqlite_scratch()
        except BaseException as cleanup_error:
            def safe_reason(error, fallback):
                reason = str(error) if isinstance(error, DeploymentError) else ''
                return reason if re.fullmatch(r'[a-z0-9_]+', reason) else fallback
            raise DeploymentError('operation_' + safe_reason(operation_error, 'failed')
                                  + '__cleanup_' + safe_reason(cleanup_error, 'failed')) from cleanup_error
        raise
    else:
        recover_sqlite_scratch()


def sqlite_sample_slug(snapshot):
    require(snapshot.is_file() and not snapshot.is_symlink(), 'snapshot_missing')
    with contextlib.closing(sqlite3.connect(snapshot.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as database:
        row = database.execute('SELECT slug FROM robots ORDER BY slug LIMIT 1').fetchone()
    require(row is not None and isinstance(row[0], str) and re.fullmatch(r'[a-z0-9-]+', row[0]),
            'invalid_health_slug')
    return row[0]


def canary(root, image, snapshot=None):
    require(inspect_optional(CANARY) is None, 'canary_already_exists')
    values = (dict(TURSO_DATABASE_URL='file:/data/app.sqlite', TURSO_AUTH_TOKEN='local-file-unused',
                   CRON_SECRET=secrets.token_urlsafe(32)) if snapshot else
              json.loads(private(root / 'build.json')))
    args = ['docker', 'run', '-d', '--name', CANARY, '--label', 'ovh.autodeploy=dolbomjigi',
            '--network', 'none' if snapshot else 'dolbomjigi-production-runtime']
    if not snapshot:
        args += ['-p', '127.0.0.1:18119:3000']
    args += ['--init', '--user', '1001:1001', '--memory', '768m', '--cpus', '1', '--pids-limit', '128',
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
            '--log-opt', 'max-size=5m', '--log-opt', 'max-file=2']
    if snapshot:
        args += ['--mount', f'type=bind,source={snapshot},target=/data/app.sqlite,readonly']
    for key in values:
        args += ['--env', key]
    command(args + [image], env=dict(os.environ, **values))
    if snapshot:
        item = inspect(CANARY)
        mounts = [m for m in item['Mounts'] if m['Destination'] == '/data/app.sqlite']
        require(item['HostConfig']['NetworkMode'] == 'none' and len(item['Mounts']) == 1
                and len(mounts) == 1 and mounts[0]['Type'] == 'bind'
                and mounts[0]['Source'] == str(snapshot) and mounts[0]['RW'] is False,
                'canary_isolation_invalid')
    wait_healthy(CANARY, image)
    slug = (sqlite_sample_slug(snapshot) if snapshot else
            json.loads(private(ROOT / 'database-preflight.json'))['sampleRobotSlug'])
    require(re.fullmatch(r'[a-z0-9-]+', slug), 'invalid_health_slug')
    checks = smoke_in_canary(slug) if snapshot else smoke(18119, slug)
    write_json(root / 'canary.json', {'result': 'PASS', 'imageId': image, 'checks': checks})
    return slug


def update_operations(original, old, new):
    text = original.decode()
    for name, field in (('IMAGE_SHA', 'productionSha'), ('PACKAGE_SHA', 'packageSha256'),
                        ('SOURCE_SHA', 'sourceArchiveSha256')):
        token = name + ' = ' + repr(old[field])
        require(text.count(token) == 1, 'operations_pin_drift')
        text = text.replace(token, name + ' = ' + repr(new[field]))
    token = '== ' + str(old['packagedFiles'])
    require(text.count(token) == 2, 'operations_count_drift')
    text = text.replace(token, '== ' + str(new['packagedFiles']))
    compile(text, 'operations.py', 'exec')
    return text.encode()


def compose_up():
    command(['docker', 'compose', '--project-directory', str(ROOT), '-f', str(ROOT / 'compose.yaml'),
             'up', '-d', '--no-deps', 'web'], timeout=120)


def runtime_contract(old, live, wanted):
    require(live['Config']['User'] == old['Config']['User'] == '1001:1001', 'runtime_user_changed')
    for key in ('PortBindings', 'Memory', 'NanoCpus', 'PidsLimit', 'CapDrop', 'SecurityOpt'):
        require(live['HostConfig'][key] == old['HostConfig'][key], 'runtime_contract_changed')
    require('dolbomjigi-web' in live['NetworkSettings']['Networks']['dolbomjigi-production-runtime']['Aliases'],
            'network_alias_changed')
    values = dict(x.split('=', 1) for x in live['Config']['Env'])
    require(all(values.get(k) == v for k, v in wanted.items()), 'runtime_environment_changed')


def restore(root):
    """Recover a recorded interrupted transaction before any new deployment."""
    backup = root / 'rollback'
    transaction = read_json(backup / 'transaction.json')
    for name, existed in transaction['files'].items():
        target = ROOT / name
        pending = target.with_name(target.name + '.autodeploy-pending')
        if pending.exists():
            pending.unlink()
        if existed:
            atomic(target, (backup / name).read_bytes())
        elif target.exists():
            target.unlink()
    if (ROOT / 'health-observation.pending').exists():
        (ROOT / 'health-observation.pending').unlink()
    if (backup / 'source').exists():
        if (ROOT / 'source').exists():
            failed = root / 'failed-source'
            require(not failed.exists(), 'failed_source_exists')
            os.rename(ROOT / 'source', failed)
        os.rename(backup / 'source', ROOT / 'source')
    compose_up()
    live = wait_healthy(NAME, transaction['oldImage'])
    runtime_contract(transaction['oldRuntime'], live, read_json(backup / 'build.json'))
    slug = read_json(backup / 'database-preflight.json')['sampleRobotSlug']
    smoke(18109, slug)
    smoke(0, slug, public=True)
    write_json(root / 'rollback.json', {'result': 'PASS', 'imageId': transaction['oldImage']})
    (AUTO / 'inflight.json').unlink()
    write_json(AUTO / 'failed-revision.json', {'revision': transaction['revision'], 'reason': 'promotion_rolled_back'})


def promote(root, revision, image, slug):
    with locks(LOCKS):
        # Do not install a revision overtaken by another main push during build.
        require(fetch_main() == revision, 'main_advanced_during_build')
        ci_receipt(revision)
        old = inspect(NAME)
        healthy(old)
        before = preserved(exclude=(NAME, CANARY))
        ingress = Path('/opt/todaypharm-production/Caddyfile')
        ingress_hash = hashlib.sha256(ingress.read_bytes()).hexdigest()
        timers = {name: command(['systemctl', 'is-active', 'dolbomjigi-production-' + name + '.timer']).strip()
                  for name in ('health', 'backup', 'cron-etl-daily', 'cron-etl-weekly', 'cron-index-published')}
        backup = root / 'rollback'
        backup.mkdir(mode=0o700)
        paths = {name: True for name in PRIVATE_FILES}
        paths.update({name: (ROOT / name).exists() for name in OPTIONAL_FILES})
        for name, exists in paths.items():
            if exists:
                atomic(backup / name, private(ROOT / name))
            require(not (ROOT / (name + '.autodeploy-pending')).exists(), 'stale_pending_file')
        require(not (ROOT / 'health-observation.pending').exists(), 'health_already_running')
        old_runtime = {'Config': {'User': old['Config']['User']},
                       'HostConfig': {key: old['HostConfig'][key] for key in
                                      ('PortBindings', 'Memory', 'NanoCpus', 'PidsLimit', 'CapDrop', 'SecurityOpt')}}
        write_json(backup / 'transaction.json', {'revision': revision, 'oldImage': old['Image'],
                   'oldRuntime': old_runtime, 'files': paths})
        # Durable marker precedes source/config mutation, including crash recovery.
        write_json(AUTO / 'inflight.json', {'release': str(root)})
        try:
            os.rename(ROOT / 'source', backup / 'source')
            shutil.copytree(root / 'source', ROOT / 'source')
            new = read_json(root / 'source-manifest.json')
            old_manifest = read_json(backup / 'source-manifest.json')
            for name in ('source-manifest.json', 'source.tgz', 'build.json', 'image.json', 'image-security.json'):
                atomic(ROOT / name, private(root / name))
            env = (backup / 'runtime.env').read_text().splitlines()
            require(sum(x.startswith('VERCEL_GIT_COMMIT_SHA=') for x in env) == 1, 'runtime_revision_missing')
            env = ['VERCEL_GIT_COMMIT_SHA=' + json.dumps(revision) if x.startswith('VERCEL_GIT_COMMIT_SHA=') else x
                   for x in env if not x.startswith('NEXT_PUBLIC_LOCAL_PREVIEW=')]
            env.append('NEXT_PUBLIC_LOCAL_PREVIEW="0"')
            atomic(ROOT / 'runtime.env', ('\n'.join(env) + '\n').encode())
            compose = (backup / 'compose.yaml').read_text()
            require(compose.count(old['Image']) == 1, 'compose_image_drift')
            atomic(ROOT / 'compose.yaml', compose.replace(old['Image'], image).encode())
            atomic(ROOT / 'dolbomjigi-operations.remote.py', update_operations(
                (backup / 'dolbomjigi-operations.remote.py').read_bytes(), old_manifest, new))
            # Preserve historical handoff/uncertain markers; bind the owner to the new image.
            owner = read_json(backup / 'cron-ownership.json')
            require(owner['status'] == 'PASS' and owner['handoffSha256'] == hashlib.sha256(private(ROOT / 'cron-handoff.json')).hexdigest(),
                    'cron_handoff_drift')
            owner.update(imageId=image, releaseRevision=revision)
            write_json(ROOT / 'cron-ownership.json', owner)
            compose_up()
            live = wait_healthy(NAME, image)
            runtime_contract(old, live, read_json(root / 'build.json'))
            checks = smoke(18109, slug)
            public_checks = smoke(0, slug, public=True)
            namespace = {'__name__': 'autodeploy_operations'}
            exec(compile((ROOT / 'dolbomjigi-operations.remote.py').read_text(), 'operations.py', 'exec'), namespace)
            require(namespace['verify_restored_source'](ROOT / 'source', namespace['source_entries'](new)) == new['packagedFiles'],
                    'installed_source_mismatch')
            namespace['health']()
            require(hashlib.sha256(ingress.read_bytes()).hexdigest() == ingress_hash, 'ingress_changed')
            for name, state in timers.items():
                require(command(['systemctl', 'is-active', 'dolbomjigi-production-' + name + '.timer']).strip() == state,
                        'timer_changed')
            check_preserved(before)
            result = {'result': 'PASS', 'revision': revision, 'imageId': image, 'containerId': live['Id'],
                      'healthy': True, 'restarts': 0, 'oomKilled': False, 'privateChecks': checks,
                      'publicChecks': public_checks, 'rollbackDirectory': str(backup), 'otherContainersPreserved': len(before)}
            write_json(ROOT / 'runtime.json', {**result, 'status': 'PRIVATE_HTTP_READY', 'container': NAME,
                       'containerHealth': 'healthy', 'publicIngressChanged': False, 'dnsChanged': False})
            write_json(ROOT / 'private-parity.json', {'status': 'PASS', 'readOnly': True, 'checkedRoutes': checks, 'revision': revision})
            write_json(ROOT / 'current-release.json', result)
            write_json(root / 'promotion.json', result)
            (AUTO / 'inflight.json').unlink()
            return result
        except BaseException:
            restore(root)
            raise


def sqlite_canary(revision, receipt):
    with locks(LOCKS), sqlite_scratch() as tmp:
        resources()
        command(['python3', '-I', '/usr/local/lib/ovh-operations/build-capacity-guard.py'])
        command(['python3', str(ROOT / 'dolbomjigi-db-guard.py')])
        root = stage(revision, receipt, include_build_env=False)
        snapshot = tmp / 'app.sqlite'
        result = json.loads(command(['python3', '-I', str(root / 'source/scripts/ovh-autodeploy-sqlite-snapshot.py'),
            '/srv/ovh-data/dolbomjigi-db/app.sqlite', str(snapshot)]))
        resources()
        command(['python3', '-I', '/usr/local/lib/ovh-operations/build-capacity-guard.py'])
        image = build(root, revision, snapshot)
        try:
            slug = canary(root, image, snapshot)
            with snapshot.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            require(digest == result['sha256'],
                    'canary_snapshot_changed')
            return {'outcome': 'sqlite_canary_pass', 'revision': revision, 'imageId': image, 'sampleSlug': slug}
        finally:
            remove_canary(image)


def execute(check_only=False, sqlite_probe=False):
    require_host()
    os.umask(0o077)
    with locks(('ovh-dolbomjigi-autodeploy.lock',)):
        if not check_only:
            with locks(LOCKS):
                recover_sqlite_scratch()
        marker = AUTO / 'inflight.json'
        if marker.exists():
            if check_only or sqlite_probe:
                raise Deferred('recovery_required')
            root = Path(read_json(marker)['release'])
            require(root.parent == ROOT / 'releases' and root.name.startswith('auto-')
                    and not root.is_symlink(), 'invalid_recovery_path')
            with locks(LOCKS):
                restore(root)
            clean_interrupted_canary()
            raise Deferred('previous_transaction_recovered')
        if not check_only:
            clean_interrupted_canary()
            clean_interrupted_builder()
        revision = fetch_main()
        live = inspect(NAME)
        healthy(live)
        current = live['Config'].get('Labels', {}).get('org.opencontainers.image.revision')
        if current == revision and not sqlite_probe:
            return {'outcome': 'current', 'revision': revision, 'imageId': live['Image']}
        failed = AUTO / 'failed-revision.json'
        if failed.exists() and read_json(failed)['revision'] == revision:
            raise Deferred('failed_revision_requires_operator_review')
        receipt = ci_receipt(revision)
        if check_only:
            return {'outcome': 'eligible', 'revision': revision, 'ci': receipt}
        if sqlite_probe:
            marker = ROOT / 'LOCAL_DATABASE_ENABLED'
            require(marker.is_file() and not marker.is_symlink(), 'local_database_marker_missing')
            return sqlite_canary(revision, receipt)
        marker = ROOT / 'LOCAL_DATABASE_ENABLED'
        if marker.exists() or marker.is_symlink():
            raise Deferred('local_database_promotion_unverified')
        resources()
        root = None
        image = None
        try:
            with locks(LOCKS):
                resources()
                root = stage(revision, receipt)
                image = build(root, revision)
            with locks(LOCKS):
                slug = canary(root, image)
            result = promote(root, revision, image, slug)
            return {'outcome': 'deployed', **result, 'ci': receipt}
        except Deferred:
            raise
        except Exception:
            write_json(AUTO / 'failed-revision.json', {'revision': revision, 'release': str(root) if root else None, 'reason': 'deployment_failed'})
            raise
        finally:
            if image:
                remove_canary(image)


def interrupted(signum, frame):
    raise DeploymentError('deployment_interrupted')


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='fetch/check CI; never build or replace runtime')
    mode.add_argument('--sqlite-canary', action='store_true', help='build and validate a read-only SQLite canary')
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    try:
        result = execute(args.check, args.sqlite_canary)
    except Deferred as error:
        result = {'outcome': 'deferred', 'reason': str(error)}
    except Exception as error:
        # Never print exception text/tracebacks: child output may contain secrets.
        result = {'outcome': 'failed', 'category': type(error).__name__}
        if isinstance(error, DeploymentError):
            result['reason'] = str(error)
        print(json.dumps(result), flush=True)
        return 1
    print(json.dumps(result), flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
