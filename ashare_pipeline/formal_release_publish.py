"""First publication of a verified package and dispatch to durable recovery."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from uuid import uuid4

from .formal_release_types import (
    PREPARATION_DOMAIN, VALIDATION_DOMAIN, ReleasePreparationPayload, ReleaseFile,
    canonical_preparation_bytes, canonical_validation_bytes, signature_message,
    verify_release_signature,
)
from . import formal_release_stage as stage_module
from . import formal_release_tree as tree_module
from . import formal_release_recovery as recovery_module


def _now():
    return datetime.now(timezone.utc)


def _signed(raw, domain, signing):
    key_id, methods = signing
    signer, _, sign, _ = methods[0]
    signature = sign(signer, signature_message(domain, key_id, raw), key_id=key_id)
    verify_release_signature(raw, signature=signature, key_id=key_id,
                             expected_key_id=key_id, domain=domain, verifier=methods[1][0])
    return sha256(raw).hexdigest(), signature, key_id


def _existing(connection, run_id):
    rows = connection.execute('SELECT * FROM formal_release WHERE run_id=?', (run_id,)).fetchall()
    if len(rows) > 1:
        raise ValueError('ambiguous release history')
    return dict(rows[0]) if rows else None


def _check_attempt(row, target):
    if row['release_path'] != target.as_posix() or row['status'] != 'publishing':
        raise ValueError('release cannot start a new publishing attempt')
    if row['attempt_token'] is not None:
        expiry = datetime.fromisoformat(row['attempt_expires_at'])
        if expiry.tzinfo is None or expiry > _now():
            raise ValueError('active publication lease')


@contextmanager
def _attempt_cleanup(store, transaction, audit_schema, record, service, release_id, token):
    """On a handled failure, release only this attempt and journal the failure."""
    try:
        yield
    except Exception as error:
        try:
            record(service)
            with transaction(store, immediate=True) as connection:
                audit_schema(connection)
                changed = connection.execute("""UPDATE formal_release SET attempt_token=NULL,
                    attempt_expires_at=NULL WHERE release_id=? AND status='publishing' AND attempt_token=?""",
                    (release_id, token))
                if changed.rowcount:
                    detail = json.dumps({'error': type(error).__name__}, sort_keys=True, separators=(',', ':'))
                    connection.execute("""INSERT INTO formal_release_event VALUES(?,?,?,
                        (SELECT validation_hash FROM formal_release WHERE release_id=?),?,?,?)""",
                        (uuid4().hex, release_id, 'retryable_error', release_id, detail,
                         sha256(detail.encode()).hexdigest(), _now().isoformat()))
                record(service)
        except Exception as cleanup_error:
            error.add_note('Attempt cleanup failed: ' + type(cleanup_error).__name__)
        raise


def _publish(service, run_id, config, root, signing, live, audit_schema, record, transaction_wrapper):
    from .formal_release_inputs import _ReleaseInputRefresh
    import sys
    caller = sys._getframe(1)
    if (type(service) is not _ReleaseInputRefresh or caller.f_code is not _ReleaseInputRefresh.publish.__code__
            or caller.f_locals.get('self') is not service):
        raise ValueError('configured publication owner required')
    supplied = dict(config=config, root=root, signing=signing, live=live, audit_schema=audit_schema,
                    record=record, transaction_wrapper=transaction_wrapper, run_id=run_id)
    if any(caller.f_locals.get(name) is not value for name, value in supplied.items()):
        raise ValueError('publication arguments differ from configured owner')
    del caller
    record(service)
    if type(run_id) is not str or not run_id or run_id.strip() != run_id or root is None or signing is None:
        raise ValueError('publication requires exact run id, release root and signing configuration')
    store = config[0]
    with transaction_wrapper(store) as connection:
        audit_schema(connection)
        old = _existing(connection, run_id)
    if old:
        target = root / ('20260831-formal-v3-' + old['release_identity_hash'])
        if old['status'] == 'published' or os.path.lexists(target):
            return service.recover(run_id)
        _check_attempt(old, target)

    with live(service, run_id) as (validation, package, check):
        if validation.run_id != run_id or validation.purpose != 'publish' or not all(g.passed for g in validation.gates):
            raise ValueError('live publish validation required')
        identity = validation.release_identity_hash
        rid = '20260831-formal-v3-' + identity
        target = root / rid
        if os.path.lexists(target):
            raise FileExistsError(target)
        raw = canonical_validation_bytes(validation)
        vh, vsig, key = _signed(raw, VALIDATION_DOMAIN, signing)
        manifest_raw = package['release_manifest.json']
        manifest = json.loads(manifest_raw)
        files = tuple(ReleaseFile(**item) for item in manifest['files'])
        prepared = ReleasePreparationPayload(identity, run_id, vh, validation.input_manifest_hash,
            validation.result_hash, sha256(manifest_raw).hexdigest(), len(manifest_raw),
            manifest['renderer_version'], target.as_posix(), files, manifest_raw.decode())
        prep_raw = canonical_preparation_bytes(prepared)
        ph, psig, _ = _signed(prep_raw, PREPARATION_DOMAIN, signing)
        record(service)
        token = uuid4().hex
        with _attempt_cleanup(store, transaction_wrapper, audit_schema, record, service, rid, token), stage_module._stage(root, prepared, package) as staged:
            with transaction_wrapper(store, immediate=True) as connection:
                audit_schema(connection)
                check()
                record(service)
                prior = _existing(connection, run_id)
                generation = 1
                if prior:
                    _check_attempt(prior, target)
                    if (prior['release_id'] != rid or prior['input_manifest_hash'] != validation.input_manifest_hash
                            or prior['result_hash'] != validation.result_hash):
                        raise ValueError('prior candidate differs')
                    generation = prior['fencing_generation'] + 1
                if os.path.lexists(target):
                    raise FileExistsError(target)
                now = _now()
                # Rechecks may replay many stocks. Lease is still tested immediately before rename.
                expiry = now + timedelta(hours=24)
                connection.execute("""INSERT INTO formal_release_validation
                    VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(validation_hash) DO NOTHING""",
                    (vh,run_id,identity,'publish',1,raw.decode(),vsig,key,now.isoformat()))
                if prior:
                    connection.execute("""UPDATE formal_release SET validation_hash=?,attempt_token=?,
                        attempt_expires_at=?,fencing_generation=? WHERE release_id=?""",
                        (vh,token,expiry.isoformat(),generation,rid))
                else:
                    connection.execute("""INSERT INTO formal_release(release_id,release_identity_hash,run_id,
                        input_manifest_hash,result_hash,validation_hash,status,release_path,attempt_token,
                        attempt_expires_at,fencing_generation,created_at) VALUES(?,?,?,?,?,?,'publishing',?,?,?,?,?)""",
                        (rid,identity,run_id,validation.input_manifest_hash,validation.result_hash,vh,
                         target.as_posix(),token,expiry.isoformat(),generation,now.isoformat()))
                connection.execute("""INSERT INTO formal_release_preparation VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(preparation_hash) DO NOTHING""",
                    (ph,rid,run_id,identity,vh,prep_raw.decode(),psig,key,prepared.manifest_json,
                     prepared.manifest_sha256,prepared.manifest_byte_size,generation,now.isoformat()))
                connection.execute('UPDATE formal_release SET active_preparation_hash=? WHERE release_id=?',(ph,rid))
                _verify_attempt(connection, run_id, root, signing, prepared, token, generation, ph)
                record(service)
            with transaction_wrapper(store, immediate=True) as connection:
                audit_schema(connection)
                _verify_attempt(connection, run_id, root, signing, prepared, token, generation, ph)
                check(postwrite=True)
                record(service)
                if _now() >= expiry:
                    raise ValueError('publication lease expired before rename')
                staged.commit()
                tree_module._verify_release_tree(target, prepared)
                connection.executemany('INSERT INTO formal_release_file VALUES(?,?,?,?,?)',
                    ((rid,ph,item.path,item.sha256,item.byte_size) for item in files))
                if connection.execute("""UPDATE formal_release SET status='published',manifest_sha256=?,
                    published_at=?,attempt_token=NULL,attempt_expires_at=NULL WHERE release_id=?
                    AND status='publishing' AND attempt_token=? AND fencing_generation=? AND active_preparation_hash=?""",
                    (prepared.manifest_sha256,_now().isoformat(),rid,token,generation,ph)).rowcount != 1:
                    raise ValueError('publication attempt lost ownership')
                check(postwrite=True, final=True)
                record(service)
    return dict(status='published', release_id=rid)


def _verify_attempt(connection, run_id, root, signing, expected, token, generation, prep_hash):
    row, saved = recovery_module._read_recovery_candidate(connection, run_id=run_id, release_root=root,
        verifier=signing[1][1][0], key_id=signing[0])
    if (saved != expected or row['active_preparation_hash'] != prep_hash or row['status'] != 'publishing'
            or row['attempt_token'] != token or row['fencing_generation'] != generation
            or datetime.fromisoformat(row['attempt_expires_at']) <= _now()):
        raise ValueError('publication preparation or lease changed')
