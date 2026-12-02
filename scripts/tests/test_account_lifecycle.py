import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from account_lifecycle import (begin, evidence_path, extract_archive, library_memberships, operation_id,
                               private_json, read_plan, retire_ledger, reviewed_case)
from privacy_lifecycle import DeletionLedger, locked_store


class AccountLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup((temp := tempfile.TemporaryDirectory()).cleanup)
        self.root = Path(temp.name).resolve()
        self.backups = self.root / 'backups'
        self.backups.mkdir()
        journal = self.root / 'journal'
        journal.mkdir(mode=0o700)
        self.scope, self.account = (str(uuid.uuid4()) for _ in range(2))
        self.ledger = DeletionLedger(journal / 'deletions.db', self.backups, self.scope)
        self.ledger.initialize()

    def test_operator_access_does_not_require_deletion_consent(self):
        request = self.ledger.path.parent / 'case.json'
        private_json(request, {'caseId': str(uuid.uuid4()), 'scope': self.scope, 'accountId': self.account,
                              'authority': 'verified', 'verifiedEmail': 'a@fixture.invalid'})
        self.assertEqual(reviewed_case(request, self.account, self.scope)['accountId'], self.account)
        with self.assertRaisesRegex(ValueError, 'D14'):
            reviewed_case(request, self.account, self.scope, deletion=True)
        with self.assertRaisesRegex(ValueError, 'verified operator'):
            reviewed_case(request, str(uuid.uuid4()), self.scope)

    def test_plan_is_bound_to_immutable_subject_and_hash(self):
        plan = {'owned': {'users': [self.account]}}
        op = operation_id(self.scope, self.account, plan)
        begin(self.ledger, self.account, op, plan)
        self.assertEqual(read_plan(self.ledger, op, self.account), plan)
        with self.assertRaisesRegex(ValueError, 'integrity'):
            read_plan(self.ledger, op, str(uuid.uuid4()))
        evidence_path(self.ledger, op).write_text(json.dumps({'owned': {}}), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'integrity'):
            read_plan(self.ledger, op, self.account)

    def test_ledger_retirement_blocks_pending_or_available_copies_and_rejects_old_scope(self):
        plan = {}
        op = operation_id(self.scope, self.account, plan)
        begin(self.ledger, self.account, op, plan)
        clearance = {'scope': self.scope, 'retentionEnded': True, 'verifiedCase': str(uuid.uuid4()),
                     'copies': {'managed': [], 'predeploy': [], 'replicas': [], 'other': []}}
        check = self.ledger.checkpoint()
        with self.assertRaisesRegex(ValueError, 'Pending'):
            retire_ledger(self.ledger, self.backups, check, clearance | {'checkpoint': check})
        self.ledger.record_verification(op, self.account, '2099-12-01T10:00:00Z')
        check = self.ledger.checkpoint()
        clearance['checkpoint'] = check
        marker = self.backups / 'present'
        marker.touch()
        with self.assertRaisesRegex(ValueError, 'empty inventory'):
            retire_ledger(self.ledger, self.backups, check, clearance)
        marker.unlink()
        retire_ledger(self.ledger, self.backups, check, clearance)
        self.assertFalse(evidence_path(self.ledger, op).exists())
        with self.assertRaisesRegex(ValueError, 'scope mismatch'):
            self.ledger.checkpoint()

    def test_restore_refuses_unsafe_archive_before_writing_files(self):
        archive = self.root / 'archive.tgz'
        target = self.root / 'target'
        target.mkdir()
        with tarfile.open(archive, 'w:gz') as tar:
            data = b'a'
            normal = tarfile.TarInfo('lifecycle.mv.db')
            normal.size = len(data)
            tar.addfile(normal, io.BytesIO(data))
            entry = tarfile.TarInfo('../foreign')
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
        with self.assertRaisesRegex(ValueError, 'Unexpected snapshot'):
            extract_archive(archive, target, h2=True)
        self.assertEqual(list(target.iterdir()), [])

    def test_backup_lock_releases_after_interrupted_operator(self):
        source = """
import sys, time
sys.path.insert(0, sys.argv[1])
from privacy_lifecycle import locked_store
with locked_store(sys.argv[2]):
    print('locked', flush=True)
    time.sleep(20)
"""
        child = subprocess.Popen((sys.executable, '-c', source, str(Path(__file__).resolve().parents[1]),
                                  str(self.backups)), stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'locked')
            with self.assertRaises(OSError):
                with locked_store(self.backups):
                    self.fail('Exclusive lock was taken concurrently')
        finally:
            child.kill()
            child.wait(timeout=10)
            child.stdout.close()
        with locked_store(self.backups):
            self.assertTrue(self.backups.is_dir())

    def test_library_inventory_keeps_unattributed_permissions_for_review(self):
        id_value = self.account
        older_key = 'historical-key'

        class Fixture:
            def query(_, statement, account):
                self.assertIn('user_id <> ?', statement)
                self.assertEqual(account, id_value)
                return [('fixture', json.dumps({id_value: 'viewer', older_key: 'editor'})),
                        ('malformed', 'unable to parse')]

        confirmed, uncertain = library_memberships(Fixture(), id_value)
        self.assertEqual(confirmed, {'fixture': {id_value: 'viewer', older_key: 'editor'}})
        self.assertEqual(uncertain, ['fixture', 'malformed'])
