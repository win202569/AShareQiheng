"""Replay historical candidates and retain genuine sources across live checks."""
import re
from hashlib import sha256
from .formal_release_types import canonical_release_bytes
from contextlib import contextmanager
import inspect
from pathlib import Path
from types import MethodType

from .formal_final_repository import FormalFinalRunSnapshot, _coverage_postwrite_gate
from .formal_final_score_inputs import (
    FormalFinalScoreInputRepository, PolicyAdjustedScoreInputBatch, _prepare_final_inputs,
)
from .formal_final_scoring import build_final_score_card_batch, FinalScoreCardBatch
from .formal_final_eligibility import build_formal_eligibility_batch, FormalEligibilityBatch
from .formal_pool import select_formal_pools, PoolSelectionBatch
from .formal_scoring_registry import FormalScoringRegistry
from .formal_policy_registry import FormalPolicyRegistry
from .formal_valuation_adapter_contract import FormalValuationAdapterRegistry
from .formal_coverage_manifest import VerifiedCoverageManifest
from .state_store import StateStore


_COMPUTATION_KINDS = ('score_input_batch', 'scorecard_batch',
                      'eligibility_batch', 'pool_selection_batch')
_FREEZE = '2026-08-31T07:00:00+00:00'
_FREEZE_REPRESENTATIONS = frozenset((_FREEZE, '2026-08-31T15:00:00+08:00'))
_HASH = re.compile(r'[0-9a-f]{64}')
_CODE = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
_SECURITY = re.compile(r'(?:SH|SZ|BJ)[0-9]{6}')


def _check_candidate_binding(snapshot, *, run_id, code_version, contract_version,
                             registry_manifest_hash, frozen_input_hash,
                             universe_hash, security_ids):
    """Check historical selection data against separately obtained identities.

    Returns None, deliberately not a proof. Expected identities must come from
    the configured validator's trusted reads, never user-supplied overrides.
    """
    if type(snapshot) is not FormalFinalRunSnapshot:
        raise ValueError('candidate requires detached V8 history data')
    if (type(run_id) is not str or not run_id or run_id.strip() != run_id
            or type(contract_version) is not str or not contract_version
            or contract_version.strip() != contract_version
            or type(code_version) is not str or _CODE.fullmatch(code_version) is None):
        raise ValueError('candidate expected run/code/contract identity is invalid')
    for value in (registry_manifest_hash, frozen_input_hash, universe_hash):
        if type(value) is not str or _HASH.fullmatch(value) is None:
            raise ValueError('candidate expected root/frozen/universe identity is invalid')
    if (type(security_ids) is not tuple or not security_ids
            or any(type(sid) is not str or _SECURITY.fullmatch(sid) is None
                   for sid in security_ids)
            or tuple(sorted(set(security_ids))) != security_ids
            or {sid[:2] for sid in security_ids} != {'SH', 'SZ', 'BJ'}):
        raise ValueError('candidate requires exact sorted SH/SZ/BJ frozen members')
    header = snapshot.header
    if header.get('mode') != 'official_candidate' or header.get('status') != 'preview_ready':
        raise ValueError('candidate must be an official preview_ready V8 run')
    expected = dict(run_id=run_id, contract_version=contract_version,
                    registry_manifest_hash=registry_manifest_hash,
                    frozen_input_hash=frozen_input_hash, universe_hash=universe_hash)
    # Match only the two representations admitted by the trusted universe.
    # Never rewrite historical signed bytes or accept arbitrary ISO timestamps.
    if (type(header.get('as_of_utc')) is not str
            or header['as_of_utc'] not in _FREEZE_REPRESENTATIONS):
        raise ValueError('candidate identity mismatch: as_of_utc')
    for name, value in expected.items():
        if header.get(name) != value:
            raise ValueError('candidate identity mismatch: ' + name)
    if header.get('code_version') != code_version:
        raise ValueError('candidate_changed: current code requires a new Stage D candidate')
    try:
        input_ids = tuple(row['security_id'] for row in snapshot.inputs)
        status_ids = tuple(row['security_id'] for row in snapshot.statuses)
        states = tuple(row['state'] for row in snapshot.statuses)
    except (KeyError, TypeError) as exc:
        raise ValueError('candidate member or classification data is malformed') from exc
    if input_ids != security_ids or status_ids != security_ids:
        raise ValueError('candidate members/classifications differ from the exact frozen universe')
    if any(state not in ('formal_scored', 'pool_vetoed') for state in states):
        raise ValueError('candidate contains pending, out-of-scope or unknown classifications')


def _compare_candidate_replay(snapshot, computation_bytes):
    """Name changed computation artifacts, excluding operational coverage bytes.

    Input bytes are data, not proofs. The live validator must acquire them from
    authenticated D1/D2/D3/pool producers and retain their source checkpoints.
    An empty tuple means byte equality only; it confers no release authority.
    """
    if type(snapshot) is not FormalFinalRunSnapshot:
        raise ValueError('replay comparison requires detached V8 history data')
    if type(computation_bytes) is not dict or set(computation_bytes) != set(_COMPUTATION_KINDS):
        raise ValueError('replay comparison requires exactly four computation artifacts')
    changed = []
    for name in _COMPUTATION_KINDS:
        current, original = computation_bytes[name], snapshot.artifacts.get(name)
        if type(current) is not bytes or type(original) is not bytes:
            raise ValueError('replay comparison requires immutable raw bytes: ' + name)
        if current != original:
            changed.append(name)
    return tuple(changed)


def _canonical_replay_evidence(*, source_bytes, registry_bytes, computation_bytes, coverage_bytes):
    """Data-only commitment; callers cannot turn fabricated bytes into live proof."""
    def digest(raw):
        if type(raw) is not bytes:
            raise ValueError('replay evidence requires immutable bytes')
        return sha256(raw).hexdigest()
    if (type(source_bytes) is not tuple or len(source_bytes) != 3
            or type(registry_bytes) is not tuple or len(registry_bytes) != 4
            or type(computation_bytes) is not dict or set(computation_bytes) != set(_COMPUTATION_KINDS)):
        raise ValueError('replay evidence requires complete source and computation sets')
    roles = registry_bytes[1]
    if type(roles) is not tuple or any(type(row) is not tuple or len(row) != 2
            or type(row[0]) is not str or not row[0] for row in roles):
        raise ValueError('replay registry roles malformed')
    if len({row[0] for row in roles}) != len(roles):
        raise ValueError('replay registry roles duplicated')
    sources = dict(schema='formal-release-source-evidence-v1',
        upstream={role:digest(raw) for role,raw in zip(('base','policy','valuation'),source_bytes,strict=True)},
        registry=dict(root=digest(registry_bytes[0]),roles={role:digest(raw) for role,raw in roles},
                      policy=digest(registry_bytes[2]),valuation_adapter=digest(registry_bytes[3])),
        computation={name:digest(raw) for name,raw in computation_bytes.items()})
    return canonical_release_bytes(dict(schema='formal-release-replay-evidence-v1',
        sources=sources,source_dependency_hash=digest(canonical_release_bytes(sources)),
        coverage_manifest_hash=digest(coverage_bytes)))


def _install_official_replay():
    from threading import get_ident
    active_scopes = {}
    token_type = object

    """Capture producers; expose a data-only replay, not their private proofs."""
    authority = inspect.getclosurevars(_prepare_final_inputs).nonlocals
    record, dependencies = authority['record'], authority['dependencies']
    verify_sources, registry_snapshot = authority['verify_sources'], authority['registry_snapshot']
    build_inputs = FormalFinalScoreInputRepository.build_batch
    build_scores, build_eligibility, build_pools = (
        build_final_score_card_batch, build_formal_eligibility_batch, select_formal_pools)
    check, compare = _check_candidate_binding, _compare_candidate_replay
    evidence_bytes = _canonical_replay_evidence
    owner = globals()
    bindings = tuple((name, owner[name]) for name in (
        'FormalFinalRunSnapshot', '_coverage_postwrite_gate', 'FormalFinalScoreInputRepository',
        'PolicyAdjustedScoreInputBatch', 'FinalScoreCardBatch', 'FormalEligibilityBatch',
        'PoolSelectionBatch', 'FormalScoringRegistry', 'FormalPolicyRegistry',
        'FormalValuationAdapterRegistry', 'VerifiedCoverageManifest',
        'build_final_score_card_batch', 'build_formal_eligibility_batch',
        'select_formal_pools', '_check_candidate_binding', '_compare_candidate_replay',
        '_canonical_replay_evidence', 'canonical_release_bytes', 'sha256',
        'Path', 'MethodType', 'StateStore', '_COMPUTATION_KINDS', '_FREEZE', '_FREEZE_REPRESENTATIONS',
        '_HASH', '_CODE', '_SECURITY'))
    methods = tuple((cls, name, getattr(cls, name)) for cls, names in (
        (FormalFinalScoreInputRepository, ('__init__', 'build_batch')),
        (VerifiedCoverageManifest, ('require_verified', 'require_official_ready',
                                   'to_dict', 'canonical_bytes')),
        (StateStore, ('get_verified_formal_frozen_universe',)),
    ) for name in names)
    functions = (_coverage_postwrite_gate, build_inputs, build_scores, build_eligibility, build_pools,
                 evidence_bytes, canonical_release_bytes, check, compare, record, dependencies, verify_sources, registry_snapshot)
    codes = tuple((function, function.__code__) for function in functions) + tuple(
        (method, method.__code__) for _, _, method in methods)

    def interfaces():
        if (any(owner.get(name) is not original for name, original in live_bindings)
                or any(function.__code__ is not code for function, code in live_codes)
                or any(cell.cell_contents is not body for cell, body in live_cells)
                or any(owner.get(name) is not original for name, original in bindings)
                or any(getattr(cls, name) is not original for cls, name, original in methods)
                or any(function.__code__ is not code for function, code in codes)):
            raise ValueError('official replay producer authority changed')

    @contextmanager
    def hold_publication_replay(snapshot, *, run_id, input_repository, scoring_registry,
               policy_registry, valuation_adapter_registry, coverage_manifest,
               contract_version='formal-final-v1'):
        """Hold source protection around replay and the caller; yield bytes and diff.

        Internal building block. Coverage is a genuine freshly audited proof
        supplied by the future configured validator, never a public override.
        This function cannot sign, mint a release capability or publish files.
        """
        interfaces()
        for value, cls in ((snapshot, FormalFinalRunSnapshot),
                           (input_repository, FormalFinalScoreInputRepository),
                           (scoring_registry, FormalScoringRegistry),
                           (policy_registry, FormalPolicyRegistry),
                           (valuation_adapter_registry, FormalValuationAdapterRegistry),
                           (coverage_manifest, VerifiedCoverageManifest)):
            if type(value) is not cls:
                raise ValueError('official replay requires genuine repository/registry/coverage types')
        feature, _, _, verifier, _, _, _ = dependencies(input_repository)
        method = getattr(input_repository, 'build_batch')
        if (type(method) is not MethodType or method.__self__ is not input_repository
                or method.__func__ is not build_inputs):
            raise ValueError('official replay repository entry point changed')
        coverage_manifest.require_official_ready()
        wire = coverage_manifest.to_dict()
        frozen_hash = snapshot.header.get('frozen_input_hash')
        frozen = feature._store.get_verified_formal_frozen_universe(frozen_hash)
        if frozen is None:
            raise ValueError('official replay frozen candidate was not found')
        ids = tuple(sorted(member.security_id for member in frozen.members))
        check(snapshot, run_id=run_id, code_version=wire.get('workspace_revision'),
              contract_version=contract_version, registry_manifest_hash=frozen.registry_manifest_hash,
              frozen_input_hash=frozen.frozen_input_hash, universe_hash=frozen.universe_hash,
              security_ids=ids)
        if (wire.get('registry_manifest_hash') != frozen.registry_manifest_hash
                or wire.get('frozen_input_hash') != frozen.frozen_input_hash
                or wire.get('universe_records_hash') != frozen.universe_hash
                or wire.get('freeze_at_utc') != _FREEZE
                or wire.get('member_count') != len(ids)
                or Path(wire.get('db_path', '')).resolve() != Path(feature._store.db_path).resolve()
                or {row['security_id'] for row in wire['rows']} != set(ids)):
            raise ValueError('official replay coverage belongs to another candidate/source store')
        bundle, registry_bytes = registry_snapshot(feature, verifier, frozen.registry_manifest_hash,
            scoring_registry, policy_registry, valuation_adapter_registry, expected_purpose='official')
        bundle.require_official()
        inputs = build_inputs(input_repository, frozen_hash, scoring_registry=scoring_registry,
            policy_registry=policy_registry, valuation_adapter_registry=valuation_adapter_registry,
            expected_purpose='official')
        saved = record(inputs, PolicyAdjustedScoreInputBatch)
        retention = saved[5]
        if retention[0] is not input_repository or retention[4] != 'official':
            raise ValueError('official replay input owner or purpose differs')
        checkpoint = retention[3][0]
        with checkpoint.hold():
            source_bytes = verify_sources(retention[1])
            scores = build_scores(inputs)
            eligibility = build_eligibility(inputs, scores)
            pools = build_pools(eligibility)
            batches = (inputs, scores, eligibility, pools)
            for batch, cls in zip(batches, (PolicyAdjustedScoreInputBatch, FinalScoreCardBatch,
                                          FormalEligibilityBatch, PoolSelectionBatch), strict=True):
                if type(batch) is not cls:
                    raise ValueError('official replay producer returned a non-genuine batch')
                batch.require_verified()
            if any(row['state'] not in ('formal_scored', 'pool_vetoed')
                   for row in eligibility.to_dict()['eligibilities']):
                raise ValueError('candidate_changed: official replay has pending scoring evidence')
            raw = dict(zip(_COMPUTATION_KINDS,
                           (batch.canonical_bytes() for batch in batches), strict=True))
            changed = compare(snapshot, raw)
            postwrite_started = False
            final_checked = False

            def recheck():
                interfaces()
                dependencies(input_repository)
                if verify_sources(retention[1]) != source_bytes:
                    raise ValueError('candidate_changed: official replay sources changed')
                for proof in retention[2]:
                    proof.require_verified()
                _, current_registry = registry_snapshot(feature, verifier, frozen.registry_manifest_hash,
                    scoring_registry, policy_registry, valuation_adapter_registry, expected_purpose='official')
                if current_registry != registry_bytes:
                    raise ValueError('candidate_changed: official replay registry changed')
                for name, batch in zip(_COMPUTATION_KINDS, batches, strict=True):
                    batch.require_verified()
                    if batch.canonical_bytes() != raw[name]:
                        raise ValueError('candidate_changed: official replay batch changed')
                if postwrite_started:
                    _coverage_postwrite_gate(coverage_manifest, 'official_candidate')
                else:
                    coverage_manifest.require_official_ready()
                checkpoint.recheck()
            recheck()
            fresh_coverage_bytes = coverage_manifest.canonical_bytes()
            evidence = evidence_bytes(source_bytes=source_bytes, registry_bytes=registry_bytes,
                computation_bytes=raw, coverage_bytes=fresh_coverage_bytes)
            def recheck_current():
                recheck()
                if coverage_manifest.canonical_bytes() != fresh_coverage_bytes:
                    raise ValueError('candidate_changed: fresh coverage commitment changed')

            def check_publication(postwrite=False, *, final=False):
                nonlocal postwrite_started, final_checked
                if type(postwrite) is not bool or type(final) is not bool or (final and not postwrite):
                    raise ValueError('invalid live publication check')
                postwrite_started = postwrite_started or postwrite
                recheck_live(token, run_id=run_id, input_repository=input_repository)
                final_checked = final

            token = token_type()
            active_scopes[id(token)] = (token, run_id, input_repository, get_ident(), recheck_current)
            try:
                # Opaque identity permits only a current source recheck, never a write.
                yield dict(raw), changed, evidence, token, check_publication
            finally:
                active_scopes.pop(id(token), None)
                # Publication performs its final check under the writer fence.
                # The surrounding checkpoint still holds the provider lock through commit.
                if not final_checked:
                    recheck_current()

    def recheck_live(token, *, run_id, input_repository):
        try:
            interfaces()
        except BaseException:
            active_scopes.pop(id(token), None)
            raise
        saved = active_scopes.get(id(token))
        if (saved is None or saved[0] is not token or type(run_id) is not str
                or saved[1] != run_id or saved[2] is not input_repository
                or saved[3] != get_ident()):
            raise ValueError('live replay scope is absent, expired or belongs to another owner')
        try:
            saved[4]()
        except BaseException:
            active_scopes.pop(id(token), None)
            raise

    @contextmanager
    def hold_live_evidence(snapshot, *, run_id, input_repository, scoring_registry,
                      policy_registry, valuation_adapter_registry, coverage_manifest,
                      contract_version='formal-final-v1'):
        with hold_publication_replay(snapshot, run_id=run_id, input_repository=input_repository,
                scoring_registry=scoring_registry, policy_registry=policy_registry,
                valuation_adapter_registry=valuation_adapter_registry,
                coverage_manifest=coverage_manifest, contract_version=contract_version) as result:
            yield result[:4]

    @contextmanager
    def hold_evidence(snapshot, *, run_id, input_repository, scoring_registry,
                      policy_registry, valuation_adapter_registry, coverage_manifest,
                      contract_version='formal-final-v1'):
        with hold_live_evidence(snapshot, run_id=run_id, input_repository=input_repository,
                scoring_registry=scoring_registry, policy_registry=policy_registry,
                valuation_adapter_registry=valuation_adapter_registry,
                coverage_manifest=coverage_manifest, contract_version=contract_version) as result:
            yield result[:3]

    @contextmanager
    def hold(snapshot, *, run_id, input_repository, scoring_registry,
             policy_registry, valuation_adapter_registry, coverage_manifest,
             contract_version='formal-final-v1'):
        with hold_evidence(snapshot, run_id=run_id, input_repository=input_repository,
                scoring_registry=scoring_registry, policy_registry=policy_registry,
                valuation_adapter_registry=valuation_adapter_registry,
                coverage_manifest=coverage_manifest, contract_version=contract_version) as result:
            yield result[0], result[1]

    def replay(snapshot, *, run_id, input_repository, scoring_registry,
               policy_registry, valuation_adapter_registry, coverage_manifest,
               contract_version='formal-final-v1'):
        with hold(snapshot, run_id=run_id, input_repository=input_repository,
                  scoring_registry=scoring_registry, policy_registry=policy_registry,
                  valuation_adapter_registry=valuation_adapter_registry,
                  coverage_manifest=coverage_manifest, contract_version=contract_version) as result:
            return result

    live_bindings = tuple(zip(('_replay_official_candidate', '_hold_official_candidate',
        '_hold_official_evidence', '_hold_official_live_evidence', '_recheck_official_live_evidence', '_hold_publication_replay'),
        (replay, hold, hold_evidence, hold_live_evidence, recheck_live, hold_publication_replay), strict=True))
    live_cells = tuple((function.__closure__[function.__code__.co_freevars.index('func')],
                        inspect.getclosurevars(function).nonlocals['func'])
                       for function in (hold, hold_evidence, hold_live_evidence, hold_publication_replay))
    live_codes = tuple((function, function.__code__)
        for function in (replay, hold, hold_evidence, hold_live_evidence, recheck_live, hold_publication_replay,
                         *(body for _, body in live_cells)))
    return replay, hold, hold_evidence, hold_live_evidence, recheck_live, hold_publication_replay


(_replay_official_candidate, _hold_official_candidate, _hold_official_evidence,
 _hold_official_live_evidence, _recheck_official_live_evidence, _hold_publication_replay) = _install_official_replay()
del _install_official_replay

__all__ = []
