package strm

import (
	"crypto/sha256"
	"errors"
	"fmt"
	"golang.org/x/sys/unix"
	"io"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"unicode/utf8"
)

type Fingerprint struct {
	Root, Parent, Chain, File, SHA string
	Bytes, MTime                   int64
}
type QuarantineFS struct {
	rootPath, rel, name string
	root, parent        *os.File
}

func id(f os.FileInfo) string {
	s := f.Sys().(*syscall.Stat_t)
	return fmt.Sprintf("%d:%d", s.Dev, s.Ino)
}
func OpenQuarantine(root, rel string) (*QuarantineFS, error) {
	f, e := RootLease(root, true)
	if e != nil {
		return nil, e
	}
	p, n, _, e := openQuarantineParent(f, rel)
	if e != nil {
		f.Close()
		return nil, e
	}
	return &QuarantineFS{root, rel, n, f, p}, nil
}
func (q *QuarantineFS) Close() { q.parent.Close(); q.root.Close() }
func (q *QuarantineFS) bound() (Fingerprint, error) {
	var x Fingerprint
	a, e := os.Lstat(q.rootPath)
	if e != nil {
		return x, e
	}
	b, e := q.root.Stat()
	if e != nil || !os.SameFile(a, b) || (!HasDedicatedLease(q.rootPath) || !trustedRootParents(q.rootPath)) {
		return x, ErrNotPrivate
	}
	p, _, chain, e := openQuarantineParent(q.root, q.rel)
	if e != nil {
		return x, e
	}
	defer p.Close()
	pa, e1 := p.Stat()
	pb, e2 := q.parent.Stat()
	if e1 != nil || e2 != nil || !os.SameFile(pa, pb) {
		return x, ErrNotPrivate
	}
	x.Root = id(b)
	x.Parent = id(pb)
	x.Chain = chain
	return x, nil
}
func stamp(p *os.File, name string, x Fingerprint) (Fingerprint, error) {
	var before unix.Stat_t
	if e := unix.Fstatat(int(p.Fd()), name, &before, unix.AT_SYMLINK_NOFOLLOW); e != nil {
		return x, e
	}
	if before.Mode&unix.S_IFMT != unix.S_IFREG {
		return x, ErrNotPrivate
	}
	fd, e := unix.Openat(int(p.Fd()), name, unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_NONBLOCK|unix.O_CLOEXEC, 0)
	if e != nil {
		return x, e
	}
	f := os.NewFile(uintptr(fd), name)
	defer f.Close()
	if e = checkTrustedFD(f, false); e != nil {
		return x, e
	}
	info, e := f.Stat()
	if e != nil || info.Size() < 1 || info.Size() > 16384 {
		return x, ErrNotPrivate
	}
	data, e := io.ReadAll(io.LimitReader(f, 16385))
	if e != nil || int64(len(data)) != info.Size() || !utf8.Valid(data) {
		return x, ErrNotPrivate
	}
	raw := strings.TrimSuffix(strings.TrimSuffix(string(data), "\n"), "\r")
	u, e := url.Parse(raw)
	if e != nil || strings.ContainsAny(raw, "\n\r\x00") || u.Host == "" || (u.Scheme != "https" && u.Scheme != "http") {
		return x, ErrNotPrivate
	}
	after, e := f.Stat()
	if e != nil || after.ModTime() != info.ModTime() || after.Size() != info.Size() || after.Sys().(*syscall.Stat_t).Nlink != 1 {
		return x, ErrNotPrivate
	}
	var named unix.Stat_t
	if unix.Fstatat(int(p.Fd()), name, &named, unix.AT_SYMLINK_NOFOLLOW) != nil || fmt.Sprintf("%d:%d", named.Dev, named.Ino) != id(info) {
		return x, ErrNotPrivate
	}
	if !strings.HasPrefix(id(info), strings.SplitN(x.Root, ":", 2)[0]+":") {
		return x, ErrNotPrivate
	}
	x.File = id(info)
	x.MTime = info.ModTime().UnixNano()
	x.Bytes = info.Size()
	x.SHA = fmt.Sprintf("%x", sha256.Sum256(data))
	return x, nil
}
func (q *QuarantineFS) Source() (Fingerprint, error) {
	x, e := q.bound()
	if e != nil {
		return x, e
	}
	return stamp(q.parent, q.name, x)
}
func (q *QuarantineFS) hold(create bool) (*os.File, error) {
	h, e := dirFD(q.root, HeldDirectory)
	if create && errors.Is(e, os.ErrNotExist) {
		if e = unix.Mkdirat(int(q.root.Fd()), HeldDirectory, 0700); e != nil && !errors.Is(e, os.ErrExist) {
			return nil, e
		}
		if e = q.root.Sync(); e != nil {
			return nil, e
		}
		h, e = dirFD(q.root, HeldDirectory)
	}
	if e != nil {
		return nil, e
	}
	i, e1 := h.Stat()
	j, e2 := q.root.Stat()
	if e1 != nil || e2 != nil || i.Mode().Perm() != 0700 || i.Sys().(*syscall.Stat_t).Dev != j.Sys().(*syscall.Stat_t).Dev {
		h.Close()
		return nil, ErrNotPrivate
	}
	return h, nil
}
func (q *QuarantineFS) inspect(key string) (Fingerprint, error, Fingerprint, error) {
	x, e := q.bound()
	if e != nil {
		return x, e, x, e
	}
	src, se := stamp(q.parent, q.name, x)
	h, he := q.hold(false)
	if he != nil {
		return src, se, x, he
	}
	defer h.Close()
	dst, de := stamp(h, key, x)
	return src, se, dst, de
}
func (q *QuarantineFS) State(key string, want Fingerprint) string {
	if filepath.Base(key) != key || len(key) != 32 {
		return "review"
	}
	src, se, dst, de := q.inspect(key)
	switch {
	case src == want && se == nil && errors.Is(de, os.ErrNotExist):
		return "source"
	case dst == want && de == nil && errors.Is(se, os.ErrNotExist):
		return "held"
	default:
		return "review"
	}
}

// Move never overwrites either name. No unlink fallback on unsupported filesystems.
// Both names remain pinned and an uncertain outcome is reconciled read-only.
func (q *QuarantineFS) Move(key string, want Fingerprint, restore bool) error {
	expected, end := "source", "held"
	if restore {
		expected, end = end, expected
	}
	if q.State(key, want) != expected {
		return ErrNotPrivate
	}
	h, e := q.hold(!restore)
	if e != nil {
		return e
	}
	defer h.Close()
	if q.State(key, want) != expected {
		return ErrNotPrivate
	}
	a, b, from, to := q.parent, h, q.name, key
	if restore {
		a, b, from, to = b, a, to, from
	}
	if e = renameNoReplace(int(a.Fd()), from, int(b.Fd()), to); e != nil {
		return e
	}
	if e = a.Sync(); e != nil {
		return e
	}
	if e = b.Sync(); e != nil {
		return e
	}
	if q.State(key, want) != end {
		return ErrNotPrivate
	}
	return nil
}

// Before acknowledging a recovered interrupted rename, re-establish durability.
func (q *QuarantineFS) SyncDirs() error {
	if e := q.parent.Sync(); e != nil {
		return e
	}
	h, e := q.hold(false)
	if errors.Is(e, os.ErrNotExist) {
		return q.root.Sync()
	}
	if e != nil {
		return e
	}
	defer h.Close()
	if e = h.Sync(); e != nil {
		return e
	}
	return q.root.Sync()
}

// VerifiedCopy proves a separately named, normal, still present canonical
// pointer has the exact same bytes, without following or requesting its URL.
func (q *QuarantineFS) VerifiedCopy(rel, digest, otherID string) bool {
	base, e := q.bound()
	if e != nil {
		return false
	}
	p, name, _, e := openQuarantineParent(q.root, rel)
	if e != nil {
		return false
	}
	defer p.Close()
	v, e := stamp(p, name, base)
	return e == nil && v.SHA == digest && v.File != otherID
}
