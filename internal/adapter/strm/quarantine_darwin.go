package strm

import (
	"bytes"
	"golang.org/x/sys/unix"
	"runtime"
	"syscall"
	"unsafe"
)

// Darwin fgetattrlist reads the extended ACL for the *actual open vnode*.
// A pathname such as /dev/fd/N can display synthetic permissions and must not
// serve as proof. An absent extended security attribute is returned as a
// 12-byte length+attrreference (offset 8, payload length 0). Reject unknown
// shapes, errors, or any ACL, even if it might happen to be read-only.
func checkLocalACL(fd int) error {
	var s unix.Statfs_t
	if unix.Fstatfs(fd, &s) != nil || s.Flags&unix.MNT_LOCAL == 0 || string(bytes.TrimRight(s.Fstypename[:], "\x00")) != "apfs" {
		return ErrNotPrivate
	}
	return noExtendedACL(fd)
}
func noExtendedACL(fd int) error {
	attr := struct {
		Count, Reserved                 uint16
		Common, Volume, Dir, File, Fork uint32
	}{Count: 5, Common: unix.ATTR_CMN_EXTENDED_SECURITY}
	var out [3]uint32
	_, _, e := syscall.Syscall6(unix.SYS_FGETATTRLIST, uintptr(fd), uintptr(unsafe.Pointer(&attr)), uintptr(unsafe.Pointer(&out)), unsafe.Sizeof(out), 0, 0)
	runtime.KeepAlive(&out)
	runtime.KeepAlive(&attr)
	if e != 0 || out != [3]uint32{12, 8, 0} {
		return ErrNotPrivate
	}
	return nil
}
func renameNoReplace(a int, from string, b int, to string) error {
	return unix.RenameatxNp(a, from, b, to, unix.RENAME_EXCL)
}

func renameExchange(a int, from string, b int, to string) error {
	return unix.RenameatxNp(a, from, b, to, unix.RENAME_SWAP)
}
