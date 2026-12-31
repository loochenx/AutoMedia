import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

from rehearse import Guard, file_digest, sha
from verify_install import identity, canonical_proof, verify_ready

class OperatorVerificationTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.volume=Path(self.tmp.name).resolve()
        self.volume.chmod(0o700)
        self.target=self.volume/"core.db"
        self.stage=self.volume/".am-disabled-install-test"
        self.stage.mkdir(mode=0o700)
        self.candidate=self.stage/"core.db.candidate"
        self.report=self.stage/"report.json"
        self.host=b"operator-fixture-host"
        self.cid="1"*64
        self.scope="2"*64
        self.selection="3"*64
        self.ticket="4"*64
        self.target.touch(mode=0o600)
        with sqlite3.connect(self.target) as d:
            d.execute("create table mock_config(id text primary key, enabled int)")
        shutil.copyfile(self.target,self.candidate)
        self.candidate.chmod(0o600)
        with sqlite3.connect(self.candidate) as d:
            d.executemany("insert into mock_config values(?,0)",[(str(i),) for i in range(28)])
        self.old=identity(self.target)
        self.new=identity(self.candidate)
        anchor=sha(b"AutoMedia-independent-inventory-v1\x00"+self.host+b"v7:attached-canonical-volume:"+str(self.volume).encode())
        self.data={
            "ticket":self.ticket,"scopeDigest":self.scope,"selectionDigest":self.selection,
            "volumeAnchor":anchor,"containerId":self.cid,"candidatePath":str(self.candidate),
            "targetIdentity":self.old,"candidateIdentity":self.new,"targetSnapshotSHA":self.old["Digest"],"candidateSHA":self.new["Digest"],
            "targetProofDigest":sha(canonical_proof(self.cid,anchor,self.old)),
            "recreatedDisabled":28,"outputRetained":True,"newActiveConfigurations":0,"productionWrite":False,"alreadyInstalled":False,"replayWrites":0,"unchangedOtherContents":True,"FK":"ok","integrity":"ok",
            "scope":{"telegram_channels":19,"external_sources":5,"operation_schedule":3,"inventory_schedule":1},
        }
        self.report.write_text(json.dumps(self.data))
        self.report.chmod(0o600)
        self.report_sha=file_digest(self.report)

    def verify(self,**kw):
        return verify_ready(self.report,self.report_sha,kw.get("ticket",self.ticket),kw.get("scope",self.scope),self.selection, volume_resolver=kw.get("resolver",lambda _c:self.volume),host=self.host)

    def test_read_only_handoff(self):
        v=self.verify()
        self.assertTrue(v["verified"])
        self.assertFalse(v["productionWrite"])
        self.assertEqual(identity(self.target),self.old)
        self.assertEqual(identity(self.candidate),self.new)

    def test_report_or_ticket_mismatch(self):
        with self.assertRaisesRegex(Guard,"operator-scope-approval"):
            self.verify(ticket="5"*64)
        self.report.write_text(json.dumps(self.data)+" ")
        with self.assertRaisesRegex(Guard,"operator-report-digest"):
            self.verify()

    def test_replaced_same_bytes_denied(self):
        other=self.stage/"replacement.db"
        shutil.copyfile(self.target,other)
        other.chmod(0o600)
        os.replace(other,self.target)
        with self.assertRaisesRegex(Guard,"operator-stale"):
            self.verify()

    def test_hardlink_denied(self):
        os.link(self.candidate,self.stage/"bad-link.db")
        with self.assertRaises(Guard):
            self.verify()

    def test_container_not_stopped_denied(self):
        def fail(_):
            raise Guard("operator-container-not-stopped")
        with self.assertRaisesRegex(Guard,"container-not-stopped"):
            self.verify(resolver=fail)

    def test_operator_atomic_swap_and_cold_rollback_only_in_fixture(self):
        v=self.verify()
        rollback=self.stage/"rollback.core.db"
        fd=os.open(rollback,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,"wb") as out, open(self.target,"rb") as src:
            shutil.copyfileobj(src,out)
            out.flush();os.fsync(out.fileno())
        self.assertEqual(identity(rollback)["Digest"],self.old["Digest"])
        # Operator re-verifies the exact raw report immediately before rename.
        self.assertEqual(self.verify(),v)
        os.replace(self.candidate,self.target)
        self.assertEqual(identity(self.target),self.new)
        # Read-only query confirms the mock change; there has been no startup
        # or other write. Production never runs these test steps.
        with sqlite3.connect(self.target.as_uri()+"?mode=ro&immutable=1",uri=True) as db:
            self.assertEqual(db.execute("select count(*) from mock_config where enabled=0").fetchone()[0],28)
        self.assertEqual(identity(self.target),self.new)
        self.assertEqual(identity(rollback)["Digest"],self.old["Digest"])
        os.replace(rollback,self.target)
        self.assertEqual(identity(self.target)["Digest"],self.old["Digest"])

if __name__=="__main__":
    unittest.main()
