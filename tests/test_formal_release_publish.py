"""First publication requires a genuine candidate, configured owner and closed evidence."""
from contextlib import closing
import unittest

from tests import test_formal_release_recovery as fixtures


class PublicationEntryTests(unittest.TestCase):
    setUp = fixtures.ReleaseRecoveryTests.setUp
    records = fixtures.ReleaseRecoveryTests.records
    service = fixtures.ConfiguredRecoveryTests.service

    def test_missing_run_does_not_create_directory_or_intent(self):
        self.release_root = self.fixture.root / 'releases'
        with self.assertRaisesRegex(ValueError, 'candidate.*not found'):
            self.service().publish('missing')
        self.assertFalse(self.release_root.exists())
        with closing(self.fixture.store._connect()) as connection:
            self.assertEqual(connection.execute('SELECT count(*) FROM formal_release').fetchone()[0], 0)

    def test_existing_target_requires_durable_publication_signature(self):
        self.records('audit')
        with self.assertRaisesRegex(ValueError, 'audit'):
            self.service().publish(self.run_id)
        with closing(self.fixture.store._connect()) as connection:
            self.assertEqual(connection.execute('SELECT status FROM formal_release').fetchone()[0], 'publishing')

    def test_existing_durable_target_recovers_before_live_replay(self):
        self.records()
        result = self.service().publish(self.run_id)
        self.assertEqual(result['status'], 'recovered')
        self.assertEqual(self.service().publish(self.run_id)['status'], 'already_published')

    def test_direct_writer_refuses_injected_live_proof(self):
        from ashare_pipeline.formal_release_publish import _publish
        with self.assertRaisesRegex(ValueError, 'owner'):
            _publish(None, 'run', None, None, None, None, None, None, None)
