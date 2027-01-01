package strm

import (
	"crypto/rand"
	"crypto/sha256"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"

	"golang.org/x/sys/unix"
)

// ErrDestinationConflict covers a pre-existing target (including dangling
// symlinks), an invalid path binding, or an unavailable local storage root.
// It is not authority to erase a file, infer a delivery or retry a transfer.
var ErrDestinationConflict = errors.New("STRM 目标已有文件或目录未核实，已保护原文件")

// ErrRootChanged is also a destination conflict, but after an accepted
// transfer it must freeze the original intent, not permit a fresh attempt.
var ErrRootChanged = fmt.Errorf("%w: 本地媒体根目录身份已变化", ErrDestinationConflict)

// PinnedRoot is opened once for the whole delivery. Its descriptor confines
// IO; the live pathname comparison ensures we never accept a replacement
// mount at the same configured name. An observed mismatch is irreversible
// for this execution, even if the original pathname is later restored.
type PinnedRoot struct {
	path     string
	root     *os.Root
	identity os.FileInfo
	changed  atomic.Bool
	lease    *os.File
}

func OpenPinnedRoot(rootPath string) (*PinnedRoot, error) {
	if !filepath.IsAbs(rootPath) {
		return nil, ErrDestinationConflict
	}
	info, err := os.Lstat(rootPath)
	if err != nil || !info.IsDir() {
		return nil, ErrDestinationConflict
	}
	root, err := os.OpenRoot(rootPath)
	if err != nil {
		return nil, ErrDestinationConflict
	}
	p := &PinnedRoot{path: rootPath, root: root, identity: info}
	// A delivery must always take the shared inode lease, even when the
	// quarantine feature is currently disabled or the same inode is named
	// through a different trusted mount. A configured exclusive service
	// root retains all its additional owner/permission checks.
	if configured := os.Getenv(ExclusiveRootEnv); configured != "" && strings.HasSuffix(configured, ":"+rootPath) {
		p.lease, err = RootLease(rootPath, false)
	} else {
		p.lease, err = root.Open(".")
		if err == nil {
			err = unix.Flock(int(p.lease.Fd()), unix.LOCK_SH|unix.LOCK_NB)
		}
	}
	if err == nil {
		held, e := p.lease.Stat()
		if e != nil || !os.SameFile(held, info) {
			err = ErrRootChanged
		}
	}
	if err != nil {
		if p.lease != nil {
			p.lease.Close()
		}
		root.Close()
		return nil, ErrDestinationConflict
	}
	if err = p.CheckIdentity(); err != nil {
		p.Close()
		return nil, err
	}
	return p, nil
}

func (p *PinnedRoot) Close() error {
	defer func() {
		if p.lease != nil {
			p.lease.Close()
		}
	}()
	return p.root.Close()
}

// Identity is the persistent, root-specific witness used to bind a reviewed
// plan to the same directory between separate HTTP requests. The worker
// still pins the actual descriptor and checks it across the whole delivery.
type RootIdentity struct{ Path, RealPath, FileID, Birth string }

func (p *PinnedRoot) Identity() (RootIdentity, error) {
	if err := p.CheckIdentity(); err != nil {
		return RootIdentity{}, err
	}
	// A preview outlives its descriptor; creation identity also prevents
	// accepting a newly created directory reusing an old inode. Filesystems
	// without that witness cannot safely support a deferred explicit plan.
	birth, err := rootBirth(p.lease)
	if err != nil {
		return RootIdentity{}, ErrRootChanged
	}
	real, err := filepath.EvalSymlinks(p.path)
	if err != nil || p.CheckIdentity() != nil {
		return RootIdentity{}, ErrRootChanged
	}
	return RootIdentity{Path: p.path, RealPath: real, FileID: id(p.identity), Birth: birth}, nil
}

// MatchesPath prevents reusing a pinned plan with a different effective root.
func (p *PinnedRoot) MatchesPath(path string) bool { return p.path == path }

func (p *PinnedRoot) CheckIdentity() error {
	if p.changed.Load() {
		return ErrRootChanged
	}
	current, err := os.Lstat(p.path)
	opened, rootErr := p.root.Stat(".")
	if err != nil || rootErr != nil || !current.IsDir() || !os.SameFile(p.identity, current) || !os.SameFile(p.identity, opened) {
		p.changed.Store(true)
		return ErrRootChanged
	}
	return nil
}

type destination struct {
	mount *PinnedRoot
	root  *os.Root
	rel   string
}

func (p *PinnedRoot) destination(targetPath string) (*destination, error) {
	if err := p.CheckIdentity(); err != nil {
		return nil, err
	}
	rel, err := filepath.Rel(p.path, targetPath)
	if err != nil || !filepath.IsAbs(targetPath) || !filepath.IsLocal(rel) || rel == "." || strings.HasPrefix(rel, HeldDirectory+"/") || filepath.Ext(rel) != ".strm" {
		return nil, ErrDestinationConflict
	}
	return &destination{mount: p, root: p.root, rel: rel}, nil
}

// CheckDestination performs a read-only preflight. Missing descendants are
// permissible; a missing root itself may mean a detached NAS mount.
func CheckDestination(rootPath, targetPath string) error {
	p, err := OpenPinnedRoot(rootPath)
	if err != nil {
		return err
	}
	defer p.Close()
	return p.CheckDestination(targetPath)
}

func (p *PinnedRoot) CheckDestination(targetPath string) error {
	d, err := p.destination(targetPath)
	if err != nil {
		return err
	}
	return d.check(false)
}

func (d *destination) check(createDirs bool) error {
	if err := d.mount.CheckIdentity(); err != nil {
		return err
	}
	parent := "."
	parts := strings.Split(filepath.Dir(d.rel), string(filepath.Separator))
	for _, part := range parts {
		parent = filepath.Join(parent, part)
		info, err := d.root.Lstat(parent)
		if errors.Is(err, os.ErrNotExist) {
			if !createDirs {
				return d.mount.CheckIdentity()
			}
			if err := d.mount.CheckIdentity(); err != nil {
				return err
			}
			// Mkdir with a root-relative pathname is protected against symlink
			// escapes even if another process changes an earlier component.
			if err := d.root.Mkdir(parent, 0o755); err != nil && !errors.Is(err, os.ErrExist) {
				return ErrDestinationConflict
			}
			info, err = d.root.Lstat(parent)
		}
		// Do not accept even in-root symlink aliases.
		if err != nil || !info.IsDir() {
			return ErrDestinationConflict
		}
	}
	if _, err := d.root.Lstat(d.rel); !errors.Is(err, os.ErrNotExist) {
		return ErrDestinationConflict
	}
	return d.mount.CheckIdentity()
}

// WriteNewWithDigest publishes an entire new STRM, never replacing existing
// bytes. A same-directory hard link is the atomic no-replace commit point:
// unlike Rename, Link fails if another writer has claimed the name. Filesystems
// without hard-link support fail closed (no copying/rename overwrite fallback).
func WriteNewWithDigest(rootPath, targetPath, targetURL string) (string, error) {
	p, err := OpenPinnedRoot(rootPath)
	if err != nil {
		return "", err
	}
	defer p.Close()
	return p.WriteNewWithDigest(targetPath, targetURL)
}

func (p *PinnedRoot) WriteNewWithDigest(targetPath, targetURL string) (digest string, resultErr error) {
	// Even an otherwise routine path error must not hide a root switch.
	defer func() {
		if err := p.CheckIdentity(); err != nil {
			digest = ""
			resultErr = errors.Join(resultErr, err)
		}
	}()
	d, err := p.destination(targetPath)
	if err != nil {
		return "", err
	}
	if err := d.check(true); err != nil {
		return "", err
	}

	relDir := filepath.Dir(d.rel)
	parentInfo, err := d.root.Lstat(relDir)
	if err != nil || !parentInfo.IsDir() {
		return "", ErrDestinationConflict
	}
	parent, err := d.root.OpenRoot(relDir)
	if err != nil {
		return "", ErrDestinationConflict
	}
	defer parent.Close()
	opened, err := parent.Stat(".")
	if err != nil || !os.SameFile(parentInfo, opened) {
		return "", ErrDestinationConflict
	}
	random := make([]byte, 16)
	if _, err := rand.Read(random); err != nil {
		return "", err
	}
	tmp := fmt.Sprintf(".automedia-strm-%x.tmp", random)
	if err := p.CheckIdentity(); err != nil {
		return "", err
	}
	file, err := parent.OpenFile(tmp, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o644)
	if err != nil {
		return "", fmt.Errorf("create temp strm: %w", err)
	}
	defer file.Close()
	created, err := file.Stat()
	if err != nil {
		return "", err
	}
	defer func() {
		// Do not remove another process's file if our randomly named
		// staging entry has been exchanged while the writer was running.
		if p.CheckIdentity() != nil {
			return
		}
		info, err := parent.Lstat(tmp)
		if err == nil && os.SameFile(created, info) {
			_ = parent.Remove(tmp)
		}
	}()
	if err := p.CheckIdentity(); err != nil {
		return "", err
	}
	content := strings.TrimSpace(targetURL) + "\n"
	if _, err = file.WriteString(content); err != nil {
		return "", fmt.Errorf("write temp strm: %w", err)
	}
	if err = file.Sync(); err != nil {
		return "", fmt.Errorf("sync temp strm: %w", err)
	}
	written, err := file.Stat()
	if err != nil {
		return "", err
	}
	if err = file.Close(); err != nil {
		return "", err
	}

	// Verify the pinned parent is still the intended directory and the temp
	// name still references our regular file. Link refuses an existing
	// destination atomically even after this last preflight.
	if err := d.check(false); err != nil {
		return "", err
	}
	current, err := d.root.Lstat(relDir)
	if err != nil || !os.SameFile(opened, current) {
		return "", ErrDestinationConflict
	}
	staged, err := parent.Lstat(tmp)
	if err != nil || !staged.Mode().IsRegular() || !os.SameFile(written, staged) {
		return "", ErrDestinationConflict
	}
	if err := p.CheckIdentity(); err != nil {
		return "", err
	}
	if err = d.root.Link(filepath.Join(relDir, tmp), d.rel); err != nil {
		return "", fmt.Errorf("%w: %v", ErrDestinationConflict, err)
	}
	if err := p.CheckIdentity(); err != nil {
		return "", err
	}
	// Flush the directory entry before handing any evidence to the ledger.
	// If the filesystem cannot provide this guarantee, retain the file for
	// reconciliation and do not claim a successful delivery.
	dirFile, err := parent.Open(".")
	if err != nil {
		return "", err
	}
	err = dirFile.Sync()
	_ = dirFile.Close()
	if err != nil {
		return "", err
	}
	// Confirm the published name remains bound to the file written by us
	// before handing any evidence to the receipt writer. Never delete target
	// on failure: another process may now own that name.
	published, err := d.root.Lstat(d.rel)
	if err != nil || !published.Mode().IsRegular() || !os.SameFile(written, published) {
		return "", ErrDestinationConflict
	}
	if err := p.CheckIdentity(); err != nil {
		return "", err
	}
	return fmt.Sprintf("%x", sha256.Sum256([]byte(content))), nil
}
