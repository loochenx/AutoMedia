//go:build linux || darwin

package strm

import (
	"errors"
	"fmt"
	"golang.org/x/sys/unix"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

const ExclusiveRootEnv = "AUTOMEDIA_STRM_DEDICATED_WRITER"

// Deployment attests that the exact local mount is owned by an exclusive service UID:
// no SMB share, alternate writer, legacy process or writable alias. Never inferred from mode.
func HasDedicatedLease(path string) bool {
	i, e := os.Lstat(path)
	if e != nil || !i.IsDir() {
		return false
	}
	st, ok := i.Sys().(*syscall.Stat_t)
	return ok && os.Geteuid() != 0 && st.Uid == uint32(os.Geteuid()) && i.Mode().Perm() == 0700 &&
		os.Getenv(ExclusiveRootEnv) == fmt.Sprintf("v1:%d:%d:%d:%s", st.Uid, st.Dev, st.Ino, path)
}

var ErrNotPrivate = errors.New("未核实为服务独占的本地目录，未移动文件")

const HeldDirectory = ".automedia-strm-hold"

func checkTrustedFD(f *os.File, directory bool) error {
	i, e := f.Stat()
	if e != nil {
		return e
	}
	st, ok := i.Sys().(*syscall.Stat_t)
	if !ok || st.Uid != uint32(os.Geteuid()) || i.Mode()&os.ModeSetuid != 0 || i.Mode()&os.ModeSetgid != 0 {
		return ErrNotPrivate
	}
	if directory && (!i.IsDir() || i.Mode().Perm()&0022 != 0) || !directory && (!i.Mode().IsRegular() || i.Mode().Perm()&0022 != 0 || st.Nlink != 1) {
		return ErrNotPrivate
	}
	return checkLocalACL(int(f.Fd()))
}
func dirFD(parent *os.File, name string) (*os.File, error) {
	fd, e := unix.Openat(int(parent.Fd()), name, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if e != nil {
		return nil, e
	}
	f := os.NewFile(uintptr(fd), name)
	if e = checkTrustedFD(f, true); e != nil {
		f.Close()
		return nil, e
	}
	return f, nil
}

// RootLease pins + serializes with all delivery workers on this configured
// inode, across processes. No lockfiles (which could be swapped by pathname).
func RootLease(path string, exclusive bool) (*os.File, error) {
	if !HasDedicatedLease(path) || !trustedRootParents(path) {
		return nil, ErrNotPrivate
	}
	real, e := filepath.EvalSymlinks(path)
	if e != nil || real != path {
		return nil, ErrNotPrivate
	}
	fd, e := unix.Open(path, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if e != nil {
		return nil, e
	}
	f := os.NewFile(uintptr(fd), path)
	i, e1 := f.Stat()
	named, e2 := os.Lstat(path)
	if e1 != nil || e2 != nil || !os.SameFile(i, named) || !HasDedicatedLease(path) || checkTrustedFD(f, true) != nil {
		f.Close()
		return nil, ErrNotPrivate
	}
	how := unix.LOCK_SH
	if exclusive {
		how = unix.LOCK_EX
	}
	if e = unix.Flock(fd, how|unix.LOCK_NB); e != nil {
		f.Close()
		return nil, e
	}
	return f, nil
}
func openQuarantineParent(root *os.File, rel string) (*os.File, string, string, error) {
	if !filepath.IsLocal(rel) || rel != filepath.Clean(rel) || strings.Contains(rel, "\\") {
		return nil, "", "", ErrNotPrivate
	}
	parts := strings.Split(rel, "/")
	for _, p := range parts {
		if p == "" || strings.HasPrefix(p, ".") || strings.ContainsAny(p, "\r\n\x00") {
			return nil, "", "", ErrNotPrivate
		}
	}
	if !strings.EqualFold(filepath.Ext(rel), ".strm") {
		return nil, "", "", ErrNotPrivate
	}
	parent, e := dirFD(root, ".")
	if e != nil {
		return nil, "", "", e
	}
	var rt unix.Stat_t
	if e = unix.Fstat(int(root.Fd()), &rt); e != nil {
		parent.Close()
		return nil, "", "", e
	}
	var chain strings.Builder
	for _, p := range parts[:len(parts)-1] {
		n, e := dirFD(parent, p)
		parent.Close()
		if e != nil {
			return nil, "", "", e
		}
		parent = n
		var st unix.Stat_t
		if unix.Fstat(int(n.Fd()), &st) != nil || st.Dev != rt.Dev {
			parent.Close()
			return nil, "", "", ErrNotPrivate
		}
		fmt.Fprintf(&chain, "%d:%d/", st.Dev, st.Ino)
	}
	return parent, parts[len(parts)-1], chain.String(), nil
}

// No untrusted account may rename an ancestor out from under the absolute
// configured name. Sticky system temp parents are allowed only if every
// subsequent component is itself owned by this UID or the administrator.
// Walk with directory descriptors and do not follow symlinks.
func trustedRootParents(path string) bool {
	if !filepath.IsAbs(path) || path == "/" || filepath.Clean(path) != path {
		return false
	}
	fd, e := unix.Open("/", unix.O_RDONLY|unix.O_DIRECTORY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if e != nil {
		return false
	}
	defer func() { unix.Close(fd) }()
	for _, part := range strings.Split(strings.TrimPrefix(path, "/"), "/") {
		var a unix.Stat_t
		if unix.Fstat(fd, &a) != nil || (a.Uid != 0 && a.Uid != uint32(os.Geteuid())) || a.Mode&0022 != 0 && a.Mode&unix.S_ISVTX == 0 || noExtendedACL(fd) != nil {
			return false
		}
		next, e := unix.Openat(fd, part, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
		if e != nil {
			return false
		}
		unix.Close(fd)
		fd = next
	}
	var leaf unix.Stat_t
	return unix.Fstat(fd, &leaf) == nil && leaf.Uid == uint32(os.Geteuid()) && leaf.Mode&0777 == 0700
}
