import json
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from operational_lab import artifact_sha256
from privacy_lifecycle import (
    DeletionLedger, GENESIS, PROFILE_ARTIFACTS, main, publish_snapshot, rotate_snapshots,
    rotation_digest, rotation_plan, verified_snapshot,
)


class PrivacyLifecycleTest(unittest.TestCase):
    SCOPE = 'c897340a-aa1f-4613-85e0-4378c0947122'
    ACCOUNT = '1ca22a84-5053-4f4f-8f89-1b500edf70b9'
    RE_REGISTERED_ACCOUNT = 'de7e901b-e3be-4762-ab6b-1b15235b11d1'
    OPERATION = 'c0031762-f59f-4d34-a150-c67651c94358'
    NOW = '2026-12-02T10:00:00+00:00'

    def setUp(self):
        self.addCleanup((temp := tempfile.TemporaryDirectory()).cleanup)
        root = Path(temp.name).resolve()
        self.backups = root / 'snapshots'
        self.backups.mkdir()
        independent = root / 'independent'
        independent.mkdir(mode=0o700)
        self.ledger = DeletionLedger(independent / 'deletions.db', self.backups, self.SCOPE)
        self.ledger.initialize()

    def snapshot(self, created, profile='postgres'):
        snapshot_id = str(uuid.uuid4())
        root = self.backups / snapshot_id
        root.mkdir()
        artifacts = {}
        for name in sorted(PROFILE_ARTIFACTS[profile]):
            artifact = root / name
            artifact.write_bytes(name.encode())
            artifacts[name] = {'sha256': artifact_sha256(artifact), 'byteLength': artifact.stat().st_size}
        (root / 'manifest.json').write_text(json.dumps({
            'version': 1, 'scope': self.SCOPE, 'snapshotId': snapshot_id,
            'createdAt': created, 'ledgerCheckpoint': self.ledger.checkpoint(),
            'artifacts': artifacts, 'profile': profile,
        }), encoding='utf-8')
        return root

    def test_confirmed_and_pending_operations_are_replayed_by_immutable_id(self):
        self.ledger.record_intent(self.OPERATION, self.ACCOUNT, self.NOW)
        after_intent = self.ledger.checkpoint()
        self.ledger.record_intent(self.OPERATION, self.ACCOUNT, self.NOW)
        self.assertEqual(self.ledger.checkpoint(), after_intent)
        self.assertEqual(self.ledger.restore_intents(GENESIS, after_intent), [(self.OPERATION, self.ACCOUNT)])
        self.ledger.record_verification(self.OPERATION, self.ACCOUNT, self.NOW)
        recovered = DeletionLedger(self.ledger.path, self.backups, self.SCOPE)
        check = recovered.checkpoint()
        self.assertEqual(recovered.restore_intents(after_intent, check), [(self.OPERATION, self.ACCOUNT)])
        with self.assertRaisesRegex(ValueError, 'different account'):
            recovered.record_intent(self.OPERATION, self.RE_REGISTERED_ACCOUNT, self.NOW)
        with self.assertRaisesRegex(ValueError, 'preceding intent'):
            recovered.record_verification(str(uuid.uuid4()), self.ACCOUNT, self.NOW)

    def test_stale_copy_tampering_and_rollback_scope_are_rejected(self):
        stale = DeletionLedger(self.ledger.path.with_name('stale.db'), self.backups, self.SCOPE)
        shutil.copyfile(self.ledger.path, stale.path)
        stale.path.chmod(0o600)
        self.ledger.record_intent(self.OPERATION, self.ACCOUNT, self.NOW)
        head = self.ledger.checkpoint()
        with self.assertRaisesRegex(ValueError, 'checkpoint does not match'):
            stale.restore_intents(GENESIS, head)
        with self.assertRaisesRegex(ValueError, 'checkpoint is unknown'):
            self.ledger.restore_intents('f' * 64, head)
        with self.assertRaisesRegex(ValueError, 'independent'):
            DeletionLedger(self.backups / 'ledger.db', self.backups, self.SCOPE)
        with closing(sqlite3.connect(self.ledger.path)) as db, db:
            db.execute('UPDATE events SET entity_id = ?', (self.RE_REGISTERED_ACCOUNT,))
        with self.assertRaisesRegex(ValueError, 'integrity verification'):
            self.ledger.restore_intents(GENESIS, head)

    def test_backup_profiles_require_both_service_stores_and_intact_artifacts(self):
        h2 = self.snapshot(self.NOW, 'h2')
        verified_snapshot(h2, self.SCOPE)
        (h2 / 'routing-data.tgz').unlink()
        with self.assertRaisesRegex(ValueError, 'routing-data'):
            verified_snapshot(h2, self.SCOPE)
        pg = self.snapshot(self.NOW)
        verified_snapshot(pg, self.SCOPE)
        (pg / 'database.dump').write_bytes(b'x' * len('database.dump'))
        with self.assertRaisesRegex(RuntimeError, 'checksum mismatch'):
            verified_snapshot(pg, self.SCOPE)
        with self.assertRaisesRegex(ValueError, 'scope mismatch'):
            verified_snapshot(pg, str(uuid.uuid4()))

    def test_backup_is_published_only_after_complete_capture_at_current_checkpoint(self):
        stage = self.backups.parent / str(uuid.uuid4())
        stage.mkdir()
        with self.assertRaisesRegex(ValueError, 'exactly the backup artifacts'):
            publish_snapshot(stage, self.backups, 'h2', self.ledger, GENESIS, self.NOW)
        for name in PROFILE_ARTIFACTS['h2']:
            (stage / name).write_bytes(name.encode())
        self.ledger.record_intent(self.OPERATION, self.ACCOUNT, self.NOW)
        with self.assertRaisesRegex(ValueError, 'Ledger changed'):
            publish_snapshot(stage, self.backups, 'h2', self.ledger, GENESIS, self.NOW)
        self.assertEqual(list(self.backups.iterdir()), [])
        target = publish_snapshot(stage, self.backups, 'h2', self.ledger, self.ledger.checkpoint(), self.NOW)
        manifest, _ = verified_snapshot(target, self.SCOPE)
        self.assertEqual(manifest['ledgerCheckpoint'], self.ledger.checkpoint())
        self.assertFalse(stage.exists())

    def test_rotation_respects_expiring_hold_and_blocks_incomplete_inventory(self):
        old = self.snapshot('2026-11-02T10:00:00+00:00')
        with self.assertRaisesRegex(ValueError, 'No verified snapshot'):
            rotation_plan(self.backups, self.SCOPE, datetime.fromisoformat(self.NOW), {})
        self.snapshot(self.NOW, 'h2')
        now = datetime.fromisoformat(self.NOW).astimezone(timezone.utc)
        self.assertEqual(rotation_plan(self.backups, self.SCOPE, now,
                                       {old.name: '2026-12-03T10:00:00+00:00'}), [])
        self.assertEqual(rotation_plan(self.backups, self.SCOPE, now, {old.name: self.NOW}), [old.name])
        (self.backups / 'unknown-backup').mkdir()
        with self.assertRaisesRegex(ValueError, 'manifest is missing'):
            rotation_plan(self.backups, self.SCOPE, now, {})

    def test_rotation_requires_confirmed_inventory_and_removes_only_verified_expired_snapshot(self):
        old = self.snapshot('2026-11-02T10:00:00+00:00')
        recent = self.snapshot(self.NOW)
        sibling = self.backups.parent / 'unrelated.txt'
        sibling.write_text('leave intact', encoding='utf-8')
        now = datetime.fromisoformat(self.NOW)
        retained_sha = artifact_sha256(recent / 'manifest.json')
        approved_plan = rotation_digest(self.backups, self.SCOPE, [old.name])
        with self.assertRaisesRegex(ValueError, 'not confirmed'):
            rotate_snapshots(self.backups, self.SCOPE, now, {}, '0' * 64, recent.name, retained_sha)
        with self.assertRaisesRegex(ValueError, 'independently verified'):
            rotate_snapshots(self.backups, self.SCOPE, now, {}, approved_plan, recent.name, '0' * 64)
        self.assertTrue(old.is_dir())
        self.assertEqual(rotate_snapshots(self.backups, self.SCOPE, now, {}, approved_plan,
                                          recent.name, retained_sha), [old.name])
        self.assertFalse(old.exists())
        self.assertTrue(recent.is_dir())
        self.assertEqual(sibling.read_text(encoding='utf-8'), 'leave intact')

    def test_restore_command_never_indicates_readiness_before_replay(self):
        target = self.snapshot(self.NOW)
        self.ledger.record_intent(self.OPERATION, self.ACCOUNT, self.NOW)
        args = ['--snapshot-root', str(self.backups), '--scope', self.SCOPE, 'check-restore',
                '--snapshot-id', target.name, '--ledger', str(self.ledger.path), '--current-checkpoint']
        self.assertEqual(main(args + [self.ledger.checkpoint()]), 2)
        self.assertEqual(main(args + [GENESIS]), 2)

    def test_initialization_command_requires_new_independent_file(self):
        path = self.ledger.path.with_name('new.db')
        args = ['--snapshot-root', str(self.backups), '--scope', self.SCOPE, 'init-ledger', '--ledger', str(path)]
        self.assertEqual(main(args), 0)
        self.assertEqual(main(args), 2)
        self.assertEqual(DeletionLedger(path, self.backups, self.SCOPE).checkpoint(), GENESIS)
