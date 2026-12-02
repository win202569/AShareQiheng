"""Offline acceptance for the first publication of a genuine official candidate."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import unittest

from ashare_pipeline.formal_final_repository import FormalFinalRunRepository
from ashare_pipeline.formal_final_score_inputs import FormalFinalScoreInputRepository
from ashare_pipeline.formal_release_rendering import _render_release_package
from ashare_pipeline.formal_release_types import (
    PREPARATION_DOMAIN, REQUIRED_RELEASE_GATE_NAMES, VALIDATION_DOMAIN,
    load_preparation_bytes, load_validation_bytes, verify_release_signature,
)
from ashare_pipeline.formal_release_validator import FormalReleaseValidator
from tests.formal_final_scoring_fixtures import FinalScoringFixture
from tests.test_formal_final_integration import (
    complete_score_history, official_context_coverage, official_context_coverage_configuration,
)
from tests.test_formal_final_runner import configured_runner, run_arguments, runner_module
from tests.test_formal_release_audit import AuditSigner, AuditVerifier
from tests.test_formal_release_live_equivalence import phase


def durable_rows(store, tables):
    with closing(store._connect()) as connection:
        connection.execute('BEGIN')
        return {
            table: [dict(row) for row in connection.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]
            for table in tables
        }


def tree_bytes(target):
    return {p.relative_to(target).as_posix(): p.read_bytes() for p in target.rglob('*') if p.is_file()}


class GenuineOfficialPublicationTests(unittest.TestCase):
    def test_first_publication_and_durable_idempotent_retries(self):
        phase('build signed official candidate for first publication')
        fixture = FinalScoringFixture(peer_count=20, purpose='official', pending_ids=())
        self.addCleanup(fixture.close)
        fixture.populate_final_inputs()
        complete_score_history(fixture, sorted(fixture.templates))
        coverage = official_context_coverage(fixture)
        coverage.require_official_ready()
        revision = coverage.to_dict()['workspace_revision']
        runner, runs = configured_runner(runner_module(self), fixture, code_version=revision)
        receipt = runner.run_official_candidate(**run_arguments(fixture, coverage))
        self.assertEqual(receipt.status, 'preview_ready')
        run_id = receipt.run_id
        candidate = runs.get_run(run_id)
        self.assertEqual(candidate.mode, 'official_candidate')
        identity = {name: candidate.header[name] for name in (
            'contract_version', 'input_manifest_hash', 'result_hash', 'registry_manifest_hash',
            'frozen_input_hash', 'universe_hash')}
        expected = _render_release_package(
            {name: candidate.artifacts[name] for name in (
                'score_input_batch', 'scorecard_batch', 'eligibility_batch', 'pool_selection_batch')},
            candidate_identity=identity)
        manifest = json.loads(expected['release_manifest.json'])
        release_id = manifest['release_id']
        self.assertEqual(manifest['counts']['universe'], 20)
        self.assertEqual({name for name in expected if name.startswith('audit_cards/')},
                         {'audit_cards/' + member.security_id + '.json' for member in fixture.frozen.members})

        _, contract, status_path = official_context_coverage_configuration(fixture)
        root = (fixture.root / 'releases').resolve()
        root.mkdir()
        inputs = FormalFinalScoreInputRepository(
            fixture.feature_repository, fixture.context, fixture.range_store,
            registry_signature_verifier=fixture.verifier)
        config = dict(
            state_store=fixture.store, input_repository=inputs,
            run_repository=FormalFinalRunRepository(fixture.store, code_version=revision),
            registry_signature_verifier=fixture.verifier, coverage_contract=contract,
            coverage_contract_verifier=fixture.verifier, status_path=status_path,
            release_signer=AuditSigner(), release_signature_verifier=AuditVerifier(),
            release_key_id='isolated-audit', release_root=root)
        v9_tables = ('formal_release_validation', 'formal_release', 'formal_release_preparation',
                     'formal_release_file', 'formal_release_event')
        self.assertFalse(any(durable_rows(fixture.store, v9_tables).values()))
        self.assertEqual(list(root.iterdir()), [])

        phase('first public publish with fresh official evidence')
        service = FormalReleaseValidator(**config)
        self.assertEqual(service.publish(run_id), dict(status='published', release_id=release_id))
        saved = durable_rows(fixture.store, v9_tables)
        validation, = saved['formal_release_validation']
        preparation, = saved['formal_release_preparation']
        release, = saved['formal_release']
        for row, key, domain in ((validation, 'validation_hash', VALIDATION_DOMAIN),
                                 (preparation, 'preparation_hash', PREPARATION_DOMAIN)):
            raw = row['payload_json'].encode('utf-8')
            self.assertEqual(hashlib.sha256(raw).hexdigest(), row[key])
            verify_release_signature(raw, signature=row['signature'], key_id=row['key_id'],
                                     expected_key_id='isolated-audit', domain=domain,
                                     verifier=AuditVerifier())
        result = load_validation_bytes(validation['payload_json'].encode('utf-8'))
        self.assertEqual((result.purpose, result.run_id, validation['purpose'], validation['passed']),
                         ('publish', run_id, 'publish', 1))
        self.assertEqual(tuple(gate.name for gate in result.gates), REQUIRED_RELEASE_GATE_NAMES)
        self.assertTrue(all(gate.passed and gate.evidence_hashes and not gate.reason_codes
                            for gate in result.gates))
        prepared = load_preparation_bytes(preparation['payload_json'].encode('utf-8'))
        self.assertEqual(prepared.validation_hash, validation['validation_hash'])
        self.assertEqual(prepared.run_id, run_id)
        self.assertEqual(prepared.release_identity_hash, result.release_identity_hash)
        self.assertEqual(result.release_identity_hash, manifest['release_identity_hash'])
        self.assertEqual(release['validation_hash'], validation['validation_hash'])
        self.assertEqual(release['active_preparation_hash'], preparation['preparation_hash'])
        self.assertEqual((release['release_id'], release['run_id'], release['status']),
                         (release_id, run_id, 'published'))
        self.assertTrue(release['published_at'])
        self.assertIsNone(release['attempt_token'])
        target = root / release_id
        self.assertEqual(Path(prepared.target_path), target)
        self.assertEqual(Path(release['release_path']), target)
        self.assertEqual(tree_bytes(target), expected)
        self.assertEqual({p.relative_to(target).as_posix() for p in target.rglob('*') if p.is_dir()},
                         {'audit_cards'})
        self.assertEqual(prepared.manifest_json.encode('utf-8'), expected['release_manifest.json'])
        self.assertEqual(release['manifest_sha256'], hashlib.sha256(expected['release_manifest.json']).hexdigest())
        payloads = {name: (hashlib.sha256(data).hexdigest(), len(data))
                    for name, data in expected.items() if name != 'release_manifest.json'}
        self.assertEqual({item.path: (item.sha256, item.byte_size) for item in prepared.files}, payloads)
        self.assertEqual({row['path']: (row['sha256'], row['byte_size']) for row in saved['formal_release_file']},
                         payloads)
        for row in saved['formal_release_file']:
            self.assertEqual((row['release_id'], row['preparation_hash']),
                             (release_id, preparation['preparation_hash']))
        self.assertEqual(runs.get_run(run_id), candidate)

        phase('verify repeated public publish and recovery against durable state')
        restarted = FormalReleaseValidator(**config)
        for retry in (restarted.publish, restarted.recover):
            self.assertEqual(retry(run_id), dict(status='already_published', release_id=release_id))
            self.assertEqual(durable_rows(fixture.store, v9_tables), saved)
            self.assertEqual(tree_bytes(target), expected)
            self.assertEqual(runs.get_run(run_id), candidate)
        with closing(fixture.store._connect()) as connection:
            self.assertEqual(connection.execute('SELECT count(*) FROM formal_final_run').fetchone()[0], 1)
