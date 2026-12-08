"""Build a standalone, read-only Dolbomjigi SQLite snapshot for release checks."""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time

TABLES = {'__drizzle_migrations','authors','bizinfo_programs','blog_posts','comparisons',
          'guides','info_articles','program_robots','regions','research_studies',
          'robot_region_availability','robots','support_programs'}


def stage_snapshot(source: Path, destination: Path) -> dict:
    if source.is_symlink() or not source.is_file():
        raise ValueError('unsafe_snapshot_source')
    if not destination.parent.is_dir() or destination.parent.is_symlink():
        raise ValueError('unsafe_snapshot_destination')
    if destination.exists() or destination.is_symlink():
        raise FileExistsError('snapshot_destination_exists')

    deadline = time.monotonic() + 60

    def check_deadline(_status, _remaining, _total):
        if time.monotonic() >= deadline:
            raise TimeoutError('sqlite_snapshot_timeout')

    with tempfile.TemporaryDirectory(prefix='.release-snapshot-', dir=destination.parent) as temporary:
        pending = Path(temporary) / 'app.sqlite'
        with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as live, \
             closing(sqlite3.connect(pending, timeout=5)) as snapshot:
            live.backup(snapshot, pages=256, progress=check_deadline, sleep=0.1)
            # A single-file, read-only bind cannot create WAL/SHM sidecars.
            if snapshot.execute('PRAGMA journal_mode=DELETE').fetchone() != ('delete',):
                raise ValueError('snapshot_journal_mode_invalid')
            if snapshot.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ValueError('snapshot_integrity_failed')
            if snapshot.execute('PRAGMA foreign_key_check').fetchone() is not None:
                raise ValueError('snapshot_foreign_keys_invalid')
            tables = {row[0] for row in snapshot.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not TABLES.issubset(tables):
                raise ValueError('snapshot_required_tables_missing')
        pending.chmod(0o444)
        with pending.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            os.fsync(stream.fileno())
        size = pending.stat().st_size
        os.link(pending, destination)
    return {'sha256': digest, 'bytes': size, 'journalMode': 'delete', 'requiredTables': len(TABLES)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    print(json.dumps(stage_snapshot(args.source, args.destination), sort_keys=True))


if __name__ == '__main__':
    main()
