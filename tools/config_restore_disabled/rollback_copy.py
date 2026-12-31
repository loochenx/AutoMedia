"""Used only on a fresh O_CREAT|O_EXCL|O_NOFOLLOW rollback file, before copying bytes."""
import os
import stat

def normalize_new_private(fd):
    def check(s):
        return (stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and
                s.st_size == 0 and s.st_uid == os.geteuid())
    before = os.fstat(fd)
    mode = stat.S_IMODE(before.st_mode)
    if not check(before) or mode not in (0o600, 0o700):
        raise ValueError("invalid-new-private-file")
    if mode == 0o700:
        os.fchmod(fd, 0o600)
    after = os.fstat(fd)
    if not (check(after) and os.path.samestat(before, after) and stat.S_IMODE(after.st_mode) == 0o600):
        raise ValueError("new-private-file-mode")
