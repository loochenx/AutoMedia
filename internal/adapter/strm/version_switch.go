package strm

import (
	"errors"
	"fmt"
	"golang.org/x/sys/unix"
	"os"
	"regexp"
)

var switchKey = regexp.MustCompile("^[0-9a-f]{32}$")

// StageVersion creates a private, exclusive same-volume replacement. It does
// not touch the canonical pointer. The caller journals the staged fingerprint
// before attempting an exchange; uncertain files are never deleted.
func (q *QuarantineFS) StageVersion(key string, current Fingerprint, raw []byte) (Fingerprint, error) {
	var zero Fingerprint
	if !switchKey.MatchString(key) || len(raw) == 0 || len(raw) > 16384 {
		return zero, ErrNotPrivate
	}
	if v, e := q.Source(); e != nil || v != current {
		return zero, ErrNotPrivate
	}
	h, e := q.hold(true)
	if e != nil {
		return zero, e
	}
	defer h.Close()
	name := "restore-" + key
	fd, e := unix.Openat(int(h.Fd()), name, unix.O_CREAT|unix.O_EXCL|unix.O_WRONLY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0600)
	if e != nil {
		return zero, e
	}
	f := os.NewFile(uintptr(fd), name)
	n, e := f.Write(raw)
	if e == nil && n != len(raw) {
		e = fmt.Errorf("short staged STRM write")
	}
	if e == nil {
		e = f.Sync()
	}
	ce := f.Close()
	if e == nil {
		e = ce
	}
	if e != nil {
		return zero, e
	}
	if e = h.Sync(); e != nil {
		return zero, e
	}
	base, e := q.bound()
	if e != nil {
		return zero, e
	}
	return stamp(h, name, base)
}

// VersionState only observes the two names. It cannot manufacture a success
// from an absent/changed file, and never mutates either file.
func (q *QuarantineFS) VersionState(key string, current, staged Fingerprint) string {
	if !switchKey.MatchString(key) {
		return "review"
	}
	base, e := q.bound()
	if e != nil {
		return "review"
	}
	src, se := stamp(q.parent, q.name, base)
	h, he := q.hold(false)
	if errors.Is(he, os.ErrNotExist) && se == nil && src == current {
		return "initial"
	}
	if he != nil {
		return "review"
	}
	defer h.Close()
	other, oe := stamp(h, "restore-"+key, base)
	switch {
	case se == nil && src == current && errors.Is(oe, os.ErrNotExist):
		return "initial"
	case se == nil && src == current && staged.File == "":
		// The exchange cannot have been attempted without a durable
		// staged fingerprint. Preserve a partial/unrecorded private stage;
		// the unchanged exact original permits a truthful not-executed result.
		return "uncommitted_stage"
	case se == nil && oe == nil && src == current && other == staged && staged.File != "":
		return "staged"
	case se == nil && oe == nil && src == staged && other == current && staged.File != "":
		return "switched"
	}
	return "review"
}

// ExchangeVersion uses the kernel atomic exchange primitive under the exact
// private-root lease. Both original and replacement survive; there is no
// non-atomic rename/overwrite fallback.
func (q *QuarantineFS) ExchangeVersion(key string, current, staged Fingerprint) error {
	if q.VersionState(key, current, staged) != "staged" {
		return ErrNotPrivate
	}
	h, e := q.hold(false)
	if e != nil {
		return e
	}
	defer h.Close()
	if q.VersionState(key, current, staged) != "staged" {
		return ErrNotPrivate
	}
	if e = renameExchange(int(q.parent.Fd()), q.name, int(h.Fd()), "restore-"+key); e != nil {
		return e
	}
	if e = q.parent.Sync(); e != nil {
		return e
	}
	if e = h.Sync(); e != nil {
		return e
	}
	if q.VersionState(key, current, staged) != "switched" {
		return ErrNotPrivate
	}
	return nil
}
