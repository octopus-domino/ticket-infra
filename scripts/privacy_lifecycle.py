#!/usr/bin/env python3
"""Verify lifecycle metadata for an isolated restore before the applications start."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import uuid

from operational_lab import artifact_sha256, require_restore_inputs


GENESIS = hashlib.sha256(b'CoDoc deletion ledger v1').hexdigest()
MAX_AGE = timedelta(days=30)
PROFILE_ARTIFACTS = {
    'h2': {'document-data.tgz', 'routing-data.tgz', 'document.jar', 'routing.jar'},
    'postgres': {'database.dump', 'document-files.tgz', 'routing-files.tgz', 'document.jar', 'routing.jar'},
}


def utc(value):
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() != timedelta(0):
        raise ValueError('UTC time required')
    return instant


def identifier(value):
    if str(uuid.UUID(value)) != value:
        raise ValueError('A canonical immutable UUID is required')
    return value


def digest(value):
    return hashlib.sha256(json.dumps(value, separators=(',', ':'), sort_keys=True).encode()).hexdigest()


class DeletionLedger:
    """Local transactional journal. Its current checkpoint must also be kept independently."""

    def __init__(self, path, snapshot_root, scope):
        self.path = Path(path).absolute()
        self.scope = identifier(scope)
        root = Path(snapshot_root).resolve(strict=True)
        if self.path.is_symlink() or self.path.parent.resolve(strict=True) != self.path.parent:
            raise ValueError('Ledger path must be a physical directory and file')
        if self.path.is_relative_to(root) or root.is_relative_to(self.path.parent):
            raise ValueError('The ledger and backup store must be independent')
        if os.name == 'posix' and self.path.parent.stat().st_mode & 0o077:
            raise ValueError('Ledger directory must be private')

    def initialize(self):
        descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        with self.connect(write=True) as db:
            db.execute('CREATE TABLE ledger (scope TEXT PRIMARY KEY NOT NULL)')
            db.execute('INSERT INTO ledger VALUES (?)', (self.scope,))
            db.execute('''
                CREATE TABLE events (
                    seq INTEGER PRIMARY KEY, operation_id TEXT NOT NULL, entity_id TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('INTENT', 'VERIFIED')), at_utc TEXT NOT NULL,
                    checksum TEXT NOT NULL, UNIQUE (operation_id, status)
                )
            ''')

    @contextmanager
    def connect(self, *, write=False):
        if not self.path.is_file() or self.path.is_symlink():
            raise ValueError('The independent ledger is missing')
        if os.name == 'posix' and self.path.stat().st_mode & 0o077:
            raise ValueError('Ledger file must be private')
        with closing(sqlite3.connect(f'{self.path.as_uri()}?mode={"rw" if write else "ro"}', uri=True)) as db:
            with db:
                if write:
                    db.execute('PRAGMA synchronous=FULL')
                    db.execute('BEGIN IMMEDIATE')
                yield db

    def _checked_events(self, db):
        if db.execute('SELECT scope FROM ledger').fetchall() != [(self.scope,)]:
            raise ValueError('Ledger scope mismatch')
        rows = db.execute(
            'SELECT seq, operation_id, entity_id, status, at_utc, checksum FROM events ORDER BY seq'
        ).fetchall()
        previous = GENESIS
        intents = {}
        for expected, (seq, op, entity, status, at, actual) in enumerate(rows, start=1):
            utc(at)
            identifier(op)
            identifier(entity)
            if status == 'INTENT':
                intents[op] = (entity, at)
            elif status != 'VERIFIED' or op not in intents or intents[op][0] != entity or utc(at) < utc(intents[op][1]):
                raise ValueError('Invalid deletion progression')
            if seq != expected or actual != digest([self.scope, seq, op, entity, status, at, previous]):
                raise ValueError('Ledger chain failed integrity verification')
            previous = actual
        return rows

    def _append(self, operation_id, account_id, status, at):
        operation_id, account_id = identifier(operation_id), identifier(account_id)
        utc(at)
        with self.connect(write=True) as db:
            rows = self._checked_events(db)
            matching = [row for row in rows if row[1] == operation_id]
            if matching and matching[0][2] != account_id:
                raise ValueError('Operation belongs to a different account')
            if any(row[3] == status for row in matching):
                return
            if status == 'VERIFIED' and (not matching or utc(at) < utc(matching[0][4])):
                raise ValueError('Verification requires a preceding intent')
            seq = len(rows) + 1
            previous = rows[-1][-1] if rows else GENESIS
            checksum = digest([self.scope, seq, operation_id, account_id, status, at, previous])
            db.execute('INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)',
                       (seq, operation_id, account_id, status, at, checksum))

    def record_intent(self, operation_id, account_id, at):
        self._append(operation_id, account_id, 'INTENT', at)

    def record_verification(self, operation_id, account_id, at):
        self._append(operation_id, account_id, 'VERIFIED', at)

    def checkpoint(self):
        with self.connect() as db:
            rows = self._checked_events(db)
        return rows[-1][-1] if rows else GENESIS

    def restore_intents(self, snapshot_checkpoint, current_checkpoint):
        with self.connect() as db:
            rows = self._checked_events(db)
        head = rows[-1][-1] if rows else GENESIS
        if head != current_checkpoint:
            raise ValueError('Current independently confirmed ledger checkpoint does not match')
        if snapshot_checkpoint not in {GENESIS, *(row[-1] for row in rows)}:
            raise ValueError('Snapshot ledger checkpoint is unknown')
        # Replay older and incomplete operations as well, because a watermark alone
        # cannot establish that all setters and storage writers had stopped.
        return [(op, entity) for _, op, entity, status, _, _ in rows if status == 'INTENT']


def verified_snapshot(directory, scope):
    directory = Path(directory).absolute()
    if directory.resolve(strict=True) != directory:
        raise ValueError('Use a physical snapshot directory')
    manifest_path = directory / 'manifest.json'
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError('Snapshot manifest is missing')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    if manifest.get('version') != 1 or manifest.get('scope') != identifier(scope):
        raise ValueError('Snapshot version or scope mismatch')
    if manifest.get('snapshotId') != directory.name:
        raise ValueError('Snapshot identity mismatch')
    identifier(directory.name)
    created = utc(manifest['createdAt'])
    if not re.fullmatch(r'[0-9a-f]{64}', manifest.get('ledgerCheckpoint', '')):
        raise ValueError('Invalid snapshot ledger checkpoint')
    entries = manifest['artifacts']
    if manifest.get('profile') not in PROFILE_ARTIFACTS or set(entries) != PROFILE_ARTIFACTS[manifest['profile']]:
        raise ValueError('Snapshot lacks required database, file or service release artifacts')
    if {item.name for item in directory.iterdir()} - {'manifest.json', *entries}:
        raise ValueError('Snapshot contains an unknown entry')
    artifacts = {name: directory / name for name in entries}
    for name, path in artifacts.items():
        if path.is_symlink() or not path.is_file() or path.stat().st_size != entries[name]['byteLength']:
            raise ValueError(f'Unexpected artifact size or type: {name}')
    require_restore_inputs({name: entry['sha256'] for name, entry in entries.items()}, artifacts)
    return manifest, created


@contextmanager
def locked_store(root):
    root = Path(root).absolute()
    if root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError('Use a physical backup store')
    lock = root.parent / f'.{root.name}.codoc-snapshot.lock'
    if lock.is_symlink():
        raise ValueError('Use a physical lock file')
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield root
    finally:
        # Kernel locks are released even if the operator process is interrupted.
        # Keep the inode stable so waiters always lock the same file.
        os.close(descriptor)


def publish_snapshot(staging, root, profile, ledger, checkpoint, created):
    """Seal files captured by a quiesced backup, then publish by directory rename."""
    with locked_store(root) as store:
        return _publish_snapshot(staging, store, profile, ledger, checkpoint, created)


def _publish_snapshot(staging, root, profile, ledger, checkpoint, created):
    staging = Path(staging).absolute()
    if staging.resolve(strict=True) != staging:
        raise ValueError('Use a physical staging directory')
    if staging.is_relative_to(root) or root.is_relative_to(staging) or ledger.path.is_relative_to(staging):
        raise ValueError('Staging, backup and ledger must be independent')
    snapshot_id = identifier(staging.name)
    target = root / snapshot_id
    if target.exists() or target.is_symlink():
        raise ValueError('Snapshot identity already exists')
    if ledger.checkpoint() != checkpoint:
        raise ValueError('Ledger changed during capture')
    utc(created)
    entries = {item.name: item for item in staging.iterdir()}
    if set(entries) != PROFILE_ARTIFACTS[profile]:
        raise ValueError('Staging requires exactly the backup artifacts for the selected profile')
    artifacts = {}
    for name, item in entries.items():
        if not item.is_file() or item.is_symlink() or item.stat().st_size == 0:
            raise ValueError(f'Unexpected artifact type or size: {name}')
        artifacts[name] = {'sha256': artifact_sha256(item), 'byteLength': item.stat().st_size}
    if ledger.checkpoint() != checkpoint:
        raise ValueError('Ledger changed while verifying capture')
    manifest = {'version': 1, 'scope': ledger.scope, 'snapshotId': snapshot_id, 'profile': profile,
                'createdAt': created, 'ledgerCheckpoint': checkpoint, 'artifacts': artifacts}
    with (staging / 'manifest.json').open('x', encoding='utf-8') as output:
        json.dump(manifest, output, sort_keys=True)
        output.write('\n')
        output.flush()
        os.fsync(output.fileno())
    verified_snapshot(staging, ledger.scope)
    staging.rename(target)
    return target


def rotation_plan(root, scope, now, holds):
    """Unknown, incomplete or expired-only inventories require operator attention."""
    root = Path(root).absolute()
    if root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError('Use a physical backup store')
    verified = {}
    for directory in root.iterdir():
        if not directory.is_dir() or directory.is_symlink():
            raise ValueError('Backup inventory contains an unknown entry')
        _, created = verified_snapshot(directory, scope)
        if created > now:
            raise ValueError('Snapshot time is in the future')
        verified[directory.name] = created
    if not set(holds).issubset(verified):
        raise ValueError('A retention exception refers to an unknown snapshot')
    deadlines = {name: utc(deadline) for name, deadline in holds.items()}
    if not any(now - created < MAX_AGE for created in verified.values()):
        raise ValueError('No verified snapshot within the retention window')
    return sorted(name for name, at in verified.items()
                  if now - at >= MAX_AGE and (name not in deadlines or deadlines[name] <= now))


def rotation_digest(root, scope, planned):
    manifests = [(name, artifact_sha256(Path(root) / name / 'manifest.json')) for name in planned]
    return digest([scope, str(Path(root).absolute()), manifests])


def rotate_snapshots(root, scope, now, holds, confirmed, retained_id, retained_manifest_digest):
    with locked_store(root) as store:
        planned = rotation_plan(store, scope, now, holds)
        if rotation_digest(store, scope, planned) != confirmed:
            raise ValueError('Rotation plan changed or was not confirmed')
        retained = store / identifier(retained_id)
        _, created = verified_snapshot(retained, scope)
        if now - created >= MAX_AGE or artifact_sha256(retained / 'manifest.json') != retained_manifest_digest:
            raise ValueError('An independently verified recent snapshot must be retained')
        for snapshot_id in planned:
            directory = store / snapshot_id
            manifest, _ = verified_snapshot(directory, scope)
            for name in manifest['artifacts']:
                (directory / name).unlink()
            (directory / 'manifest.json').unlink()
            directory.rmdir()
        return planned


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot-root', required=True, type=Path)
    parser.add_argument('--scope', required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init-ledger')
    init.add_argument('--ledger', required=True, type=Path)
    restore = commands.add_parser('check-restore')
    restore.add_argument('--snapshot-id', required=True)
    restore.add_argument('--ledger', required=True, type=Path)
    restore.add_argument('--current-checkpoint', required=True)
    rotation = commands.add_parser('plan-rotation')
    rotation.add_argument('--holds', required=True, type=Path, help='JSON map of snapshot IDs to UTC expiration')
    apply_rotation = commands.add_parser('apply-rotation')
    apply_rotation.add_argument('--holds', required=True, type=Path)
    apply_rotation.add_argument('--confirm', required=True, help='Digest from plan-rotation')
    apply_rotation.add_argument('--retain', required=True, help='Independently verified recent snapshot ID')
    apply_rotation.add_argument('--retain-manifest-sha', required=True, help='SHA-256 recorded by the independent verification')
    seal = commands.add_parser('seal-snapshot')
    seal.add_argument('--staging', required=True, type=Path)
    seal.add_argument('--profile', required=True, choices=PROFILE_ARTIFACTS)
    seal.add_argument('--ledger', required=True, type=Path)
    seal.add_argument('--current-checkpoint', required=True)
    args = parser.parse_args(argv)
    try:
        if args.command in ('plan-rotation', 'apply-rotation'):
            holds = json.loads(args.holds.read_text(encoding='utf-8'))
            now = datetime.now(timezone.utc)
            if args.command == 'plan-rotation':
                planned = rotation_plan(args.snapshot_root, args.scope, now, holds)
                print(json.dumps({'snapshotIds': planned, 'digest': rotation_digest(args.snapshot_root, args.scope, planned)}))
            else:
                removed = rotate_snapshots(args.snapshot_root, args.scope, now, holds, args.confirm,
                                           args.retain, args.retain_manifest_sha)
                print(json.dumps({'removed': removed}))
            return 0
        ledger = DeletionLedger(args.ledger, args.snapshot_root, args.scope)
        if args.command == 'init-ledger':
            ledger.initialize()
            print(f'New ledger checkpoint: {ledger.checkpoint()}')
            return 0
        if args.command == 'seal-snapshot':
            target = publish_snapshot(args.staging, args.snapshot_root, args.profile, ledger,
                                      args.current_checkpoint, datetime.now(timezone.utc).isoformat())
            print(f'Published backup manifest: {target.name}')
            return 0
        directory = args.snapshot_root / identifier(args.snapshot_id)
        manifest, _ = verified_snapshot(directory, args.scope)
        intents = ledger.restore_intents(manifest['ledgerCheckpoint'], args.current_checkpoint)
        print(f'Quarantine required. Verified snapshot metadata. Account operations to replay: {len(intents)}.')
        return 2
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error) as error:
        print(f'Lifecycle verification failed: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
