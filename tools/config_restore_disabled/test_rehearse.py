import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import rehearse


class SourceScopeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.cold = root / "cold-data"
        self.cold.mkdir()
        (root / "private-files").mkdir()
        self.witness = root / "witness.json"
        self.frozen = root / "old.frozen.db"
        self.data = b"synthetic cold snapshot"
        self.frozen_data = b"synthetic repacked snapshot"
        self.cfg = b'{"ordinaryConfig":true}'
        (self.cold / "automedia.sqlite").write_bytes(self.data)
        self.frozen.write_bytes(self.frozen_data)
        (self.cold / "config.json").write_bytes(self.cfg)
        (root / "old-db.sha256").write_text(rehearse.sha(self.data) + "  data/automedia.sqlite")
        (root / "private-files" / "docker-compose.yml").write_text("environment:\n  TZ: Asia/Shanghai\n")
        self.evidence = {"Format": "automedia-v68-recovery-copy/1", "Tombstones": {}, "V6Zone": "",
                         "V6": {"SourceInstance": "1"*64, "ConfigSHA256": rehearse.sha(self.cfg), "DatabaseSHA256": rehearse.sha(self.frozen_data)}, "V7Instance": "2"*64}
        self.witness.write_text(json.dumps(self.evidence))
        self.witness_sha = rehearse.file_digest(self.witness)
        self.groups = [
            [[f"tg-{i}", str(10000+i), f"old channel {i}", f"ch{i}", "public", "", 90, int(i<17)] for i in range(19)],
            [[f"rss-{i}", f"old feed {i}", "rss", 1, "https://source.example.test", f"external.{i:032x}", 0, 0] for i in range(5)],
            [["subscription.reconcile", "*/30 * * * *", 1], ["resource.refresh", "15 */12 * * *", 1], ["temp.organize", "40 4 * * *", 1]],
            [["root1", 900, 1]],
        ]
        self.vault = {f"external.{i:032x}": json.dumps({"kind":"rss","url":f"https://source.example.test/PRIVATE_PATH_{i}?secret=PRIVATE_VALUE_{i}", "token":"", "enclosurePath":""}) for i in range(5)}
        self.secret = self.cold / "secrets.json"
        self.secret.write_text(json.dumps(self.vault))
        self.secret.chmod(0o600)

    def collect(self, change=None, frozen_groups=None):
        with patch.object(rehearse.subprocess, "run") as mocked:
            def project(*args,**kwargs):
                is_frozen=args[0][1]==str(self.frozen)
                if change and not is_frozen:
                    change()
                return SimpleNamespace(stdout=json.dumps(frozen_groups if is_frozen and frozen_groups is not None else self.groups).encode(), returncode=0)
            mocked.side_effect = project
            return rehearse.make_items(self.cold, self.witness, Path("/synthetic-projector"),frozen=self.frozen,witness_sha=self.witness_sha,original_sha=rehearse.sha(self.data))

    def test_exact_scope_does_not_copy_credential_payload(self):
        items, scope = self.collect()
        self.assertEqual(len(items), 28)
        self.assertEqual(scope["keys"], sorted(items))
        self.assertEqual(scope["records"], rehearse.sha(rehearse.pack(items).encode()))
        self.assertTrue(all(not x["enabled"] for x in items.values()))
        self.assertEqual(sum(x["historicallyEnabled"] for x in items.values() if x["group"] == "telegram_channels"), 17)
        blob = rehearse.pack([items, scope])
        self.assertFalse(any(key in blob for key in ["https://", "PRIVATE_PATH", "PRIVATE_VALUE", "enclosurePath", '"token"']))
        self.assertEqual({x["zone"] for x in items.values() if x["group"] == "operation_schedule"}, {"Asia/Shanghai"})

    def test_known_deletion_cannot_be_overridden(self):
        self.evidence["Tombstones"] = {"telegram_channels":["tg-2"]}
        self.witness.write_text(json.dumps(self.evidence))
        self.witness_sha=rehearse.file_digest(self.witness)
        with self.assertRaisesRegex(rehearse.Guard,"known-deletion"):
            self.collect()

    def test_fingerprint_checked_before_collection(self):
        (self.cold / "automedia.sqlite").write_bytes(b"different")
        with self.assertRaisesRegex(rehearse.Guard,"cold-source-digest"):
            self.collect()

    def test_snapshot_must_stay_stable_across_projection(self):
        def changed():
            (self.cold / "automedia.sqlite").write_bytes(b"different")
        with self.assertRaisesRegex(rehearse.Guard,"source-changed"):
            self.collect(changed)

    def test_duplicate_peer_rejected(self):
        self.groups[0][1][1]=self.groups[0][0][1]
        with self.assertRaisesRegex(rehearse.Guard,"channel-conflict"):
            self.collect()

    def test_rss_type_or_binding_mismatch_rejected(self):
        self.groups[1][0][2]="torznab"
        with self.assertRaisesRegex(rehearse.Guard,"feed-bundle-mismatch"):
            self.collect()

    def test_private_file_permissions_required(self):
        self.secret.chmod(0o644)
        with self.assertRaisesRegex(rehearse.Guard,"source-private-storage"):
            self.collect()

    def test_witness_byte_pin_prevents_replacement(self):
        self.witness.write_text(json.dumps(self.evidence)+" ")
        with self.assertRaisesRegex(rehearse.Guard,"witness-digest-mismatch"):
            self.collect()

    def test_real_frozen_digest_must_match_witness(self):
        self.evidence["V6"]["DatabaseSHA256"]="9"*64
        self.witness.write_text(json.dumps(self.evidence))
        self.witness_sha=rehearse.file_digest(self.witness)
        with self.assertRaisesRegex(rehearse.Guard,"frozen-source-digest-mismatch"):
            self.collect()

    def test_projection_must_match_repacked_db(self):
        other=json.loads(json.dumps(self.groups))
        other[0][0][2]="different old title"
        with self.assertRaisesRegex(rehearse.Guard,"frozen-projection-mismatch"):
            self.collect(frozen_groups=other)

    def test_hardlinked_source_rejected(self):
        (self.cold/"automedia.sqlite").link_to(self.cold/"alias.sqlite")
        with self.assertRaisesRegex(rehearse.Guard,"file-not-regular"):
            self.collect()


if __name__ == "__main__":
    unittest.main()
