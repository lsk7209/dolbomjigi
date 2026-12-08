"""Exercise the release stage, SQLite image and network-isolated canary in CI.

The database is created from migrations and a synthetic row; no production
database, credentials, host ports or deployed containers are used.
"""
import importlib.util
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    if os.environ.get('GITHUB_ACTIONS') != 'true' or os.environ.get('CI') != 'true':
        raise RuntimeError('github_actions_only')
    workspace = Path(os.environ['GITHUB_WORKSPACE']).resolve(strict=True)
    revision = os.environ['GITHUB_SHA']
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise RuntimeError('invalid_revision')
    if subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=workspace, text=True).strip() != revision:
        raise RuntimeError('checkout_revision_mismatch')

    deploy = load('ovh_autodeploy', workspace / 'scripts/ovh-autodeploy.py')
    snapshot_helper = load('ovh_snapshot', workspace / 'scripts/ovh-autodeploy-sqlite-snapshot.py')
    # Use a CI-only container name, never the production runner's fixed name.
    deploy.CANARY = 'dolbom-sqlite-ci-canary'
    with tempfile.TemporaryDirectory(prefix='dolbom-sqlite-ci-') as directory:
        root = Path(directory)
        (root / 'releases').mkdir()
        (root / 'buildkitd.toml').write_text('')
        deploy.ROOT = root
        deploy.REPO = workspace / '.git'
        staged = deploy.stage(revision, {'source': 'github-actions-synthetic'}, include_build_env=False)

        source = root / 'synthetic.sqlite'
        with sqlite3.connect(source) as db:
            for migration in sorted((workspace / 'drizzle').glob('[0-9]*.sql')):
                db.executescript(migration.read_text(encoding='utf-8'))
            db.execute('CREATE TABLE IF NOT EXISTS __drizzle_migrations '
                       '(id INTEGER PRIMARY KEY, hash TEXT NOT NULL, created_at INTEGER)')
            db.execute("INSERT INTO robots (slug,name_ko,manufacturer,manufacturer_country,category) "
                       "VALUES ('ci-robot','CI robot','CI','KR','companion')")
        snapshot_dir = root / 'snapshot'
        snapshot_dir.mkdir()
        snapshot = snapshot_dir / 'app.sqlite'
        snapshot_helper.stage_snapshot(source, snapshot)

        tag = 'dolbom-sqlite-ci:' + revision
        subprocess.run(['docker', 'buildx', 'build', '--load', '--progress=plain',
                        '--build-arg', 'DOLBOM_BUILD_MODE=sqlite',
                        '--build-context', 'dolbom_snapshot=' + str(snapshot_dir),
                        '--build-arg', 'REVISION=' + revision,
                        '-f', str(staged / 'Dockerfile'), '-t', tag, str(staged / 'source')],
                       check=True, timeout=2700)
        image = subprocess.check_output(['docker', 'image', 'inspect', '--format', '{{.Id}}', tag],
                                        text=True).strip()
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', image):
            raise RuntimeError('invalid_image_identity')
        inspected = deploy.inspect(image)
        if (inspected['Id'] != image or inspected['Os'] != 'linux'
                or inspected['Config']['User'] != '1001:1001'
                or inspected['Config']['Labels'].get('org.opencontainers.image.revision') != revision):
            raise RuntimeError('image_identity_invalid')
        # Use synthetic markers: CI never reads production credentials.
        markers = {name: 'synthetic-ci-audit-7ff9a52f-' + name for name in
                   ('CRON_SECRET', 'GSC_SERVICE_ACCOUNT_KEY', 'TURSO_AUTH_TOKEN', 'TURSO_DATABASE_URL')}
        if any(value in env for value in markers.values() for env in (inspected['Config'].get('Env') or [])):
            raise RuntimeError('image_environment_secret')
        deploy.scan_sqlite_image(image, markers)
        try:
            deploy.canary(staged, image, snapshot)
        finally:
            deploy.remove_canary(image)
        print('Synthetic SQLite image and isolated canary passed')


if __name__ == '__main__':
    main()
