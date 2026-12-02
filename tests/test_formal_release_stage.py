from hashlib import sha256
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ashare_pipeline.formal_release_stage import _stage
from ashare_pipeline.formal_release_types import ReleaseFile, ReleasePreparationPayload


@unittest.skipUnless(os.name == 'nt', 'Windows release filesystem')
class ReleaseStageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'releases'
        self.target = self.root / ('20260831-formal-v3-' + 'a' * 64)
        self.package = {'audit_cards/SH600000.json': b'{}', 'scores.csv': b'a,b\n',
                        'release_manifest.json': b'{}'}
        files = tuple(ReleaseFile(name, sha256(raw).hexdigest(), len(raw))
                      for name, raw in self.package.items() if name != 'release_manifest.json')
        self.prepared = ReleasePreparationPayload(
            'a'*64, 'run', 'b'*64, 'c'*64, 'd'*64, sha256(b'{}').hexdigest(),
            2, 'v1', self.target.as_posix(), files, '{}')

    def stage(self):
        return _stage(self.root, self.prepared, self.package)

    def test_commit_preserves_exact_payload_and_is_single_use(self):
        with self.stage() as stage:
            self.assertEqual(stage.path.parent, self.root)
            self.assertFalse(self.target.exists())
            stage.commit()
            with self.assertRaises(ValueError):
                stage.commit()
        self.assertEqual(list(self.root.iterdir()), [self.target])
        for name, raw in self.package.items():
            self.assertEqual((self.target / name).read_bytes(), raw)

    def test_existing_empty_target_is_never_replaced(self):
        with self.assertRaises(OSError):
            with self.stage() as stage:
                self.target.mkdir()
                stage.commit()
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertEqual(list(self.root.iterdir()), [self.target])

    def test_precommit_tampering_and_unowned_files(self):
        with self.assertRaises(ValueError):
            with self.stage() as stage:
                unknown = stage.path / 'unknown'
                unknown.write_bytes(b'foreign')
                stage.commit()
        self.assertEqual(unknown.read_bytes(), b'foreign')
        self.assertEqual(list(unknown.parent.iterdir()), [unknown])
        self.assertFalse(self.target.exists())

    def test_manifest_last_and_fsync_failure_cleans_only_ours(self):
        seen = []
        original = Path.open

        def observe(path, mode='r', *args, **kwargs):
            if mode == 'xb':
                seen.append(path.name)
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, 'open', observe):
            with self.stage():
                pass
        self.assertEqual(seen[-1], 'release_manifest.json')
        self.assertEqual(list(self.root.iterdir()), [])
        with patch('os.fsync', side_effect=OSError('flush failure')), self.assertRaises(OSError):
            with self.stage():
                self.fail()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_corrupt_payload_prevents_manifest_write(self):
        self.package['scores.csv'] = b'different'
        with self.assertRaises(ValueError):
            with self.stage():
                self.fail()
        self.assertEqual(list(self.root.iterdir()), [])


    def test_junction_release_root_is_rejected(self):
        import _winapi
        elsewhere = self.root.parent / 'elsewhere'
        elsewhere.mkdir()
        _winapi.CreateJunction(str(elsewhere), str(self.root))
        with self.assertRaises(ValueError):
            with self.stage():
                self.fail()
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_cleanup_keeps_replaced_file_with_foreign_bytes(self):
        with self.stage() as stage:
            path = stage.path / 'scores.csv'
            original = self.root / 'original'
            path.rename(original)
            path.write_bytes(b'foreign')
        self.assertEqual(path.read_bytes(), b'foreign')
        self.assertEqual(original.read_bytes(), self.package['scores.csv'])

    def test_staging_root_is_pinned_through_commit(self):
        with self.stage() as stage:
            with self.assertRaises(OSError):
                stage.path.rename(self.root / 'moved')
            stage.commit()

    def test_target_created_at_rename_is_preserved(self):
        from ashare_pipeline.formal_release_stage import _OwnedHandle
        rename = _OwnedHandle.rename

        def collide(handle, target):
            target.mkdir()
            (target / 'winner').write_bytes(b'winner')
            return rename(handle, target)

        with self.stage() as stage, patch.object(_OwnedHandle, 'rename', collide):
            with self.assertRaises(FileExistsError):
                stage.commit()
        self.assertEqual(list(self.root.iterdir()), [self.target])
        self.assertEqual((self.target / 'winner').read_bytes(), b'winner')
