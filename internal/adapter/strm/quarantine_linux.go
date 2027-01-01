package strm

import "golang.org/x/sys/unix"

func checkLocalACL(fd int) error {
	var s unix.Statfs_t
	if unix.Fstatfs(fd, &s) != nil {
		return ErrNotPrivate
	}
	switch s.Type {
	case unix.EXT4_SUPER_MAGIC, unix.BTRFS_SUPER_MAGIC, unix.XFS_SUPER_MAGIC, unix.TMPFS_MAGIC:
	default:
		return ErrNotPrivate
	}
	return noExtendedACL(fd)
}
func noExtendedACL(fd int) error {
	for _, key := range []string{"system.posix_acl_access", "system.posix_acl_default"} {
		_, e := unix.Fgetxattr(fd, key, nil)
		if e != unix.ENODATA && e != unix.ENOTSUP {
			return ErrNotPrivate
		}
	}
	return nil
}
func renameNoReplace(a int, from string, b int, to string) error {
	return unix.Renameat2(a, from, b, to, unix.RENAME_NOREPLACE)
}

func renameExchange(a int, from string, b int, to string) error {
	return unix.Renameat2(a, from, b, to, unix.RENAME_EXCHANGE)
}
