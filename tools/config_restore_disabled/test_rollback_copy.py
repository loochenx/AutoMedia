import os
import stat
import tempfile
import unittest
from pathlib import Path
from rollback_copy import normalize_new_private

class TestRollbackMode(unittest.TestCase):
    def test_only_new_owner_only(self):
        for mode, kind, allowed in [(0o600,"empty",True), (0o700,"empty",True),
                                    (0o640,"empty",False), (0o400,"empty",False),
                                    (0o700,"bytes",False), (0o700,"alias",False)]:
            with self.subTest(mode=mode, kind=kind), tempfile.TemporaryDirectory() as td:
                p = Path(td) / "test"
                with p.open("xb") as f:
                    os.fchmod(f.fileno(),mode)
                    if kind == "bytes":
                        f.write(b"test"); f.flush()
                    if kind == "alias":
                        os.link(p,p.with_suffix(".alias"))
                    s = os.fstat(f.fileno())
                    if allowed:
                        normalize_new_private(f.fileno())
                    else:
                        with self.assertRaises(ValueError):
                            normalize_new_private(f.fileno())
                    a=os.fstat(f.fileno())
                    self.assertTrue(os.path.samestat(s,a))
                    self.assertEqual(a.st_size,s.st_size)
                    self.assertEqual(stat.S_IMODE(a.st_mode),0o600 if allowed else mode)
