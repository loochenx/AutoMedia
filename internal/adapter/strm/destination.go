package strm

import (
	"crypto/rand"
	"crypto/sha256"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

// ErrDestinationConflict covers a pre-existing target (including dangling
// symlinks), an invalid path binding, or an unavailable local storage root.
// It is not authority to erase a file, infer a delivery or retry a transfer.
var ErrDestinationConflict = errors.New("STRM 目标已有文件或目录未核实，已保护原文件")

// destination uses an open filesystem root, not a lexical prefix check alone.
// In particular, an attacker-controlled symlink beneath the configured NAS
// mount cannot redirect our write outside that mount.
type destination struct {
	root *os.Root
	rel  string
}

func openDestination(rootPath, targetPath string) (*destination, error) {
	rel, err := filepath.Rel(rootPath, targetPath)
	if err != nil || !filepath.IsAbs(rootPath) || !filepath.IsAbs(targetPath) ||
		!filepath.IsLocal(rel) || rel == "." || filepath.Ext(rel) != ".strm" {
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
	opened, err := root.Stat(".")
	if err != nil || !os.SameFile(info, opened) {
		root.Close()
		return nil, ErrDestinationConflict
	}
	return &destination{root: root, rel: rel}, nil
}

// CheckDestination performs a read-only preflight. Missing descendants are
// permissible; a missing root itself may mean a detached NAS mount.
func CheckDestination(rootPath, targetPath string) error {
	d, err := openDestination(rootPath, targetPath)
	if err != nil {
		return err
	}
	defer d.root.Close()
	return d.check(false)
}

func (d *destination) check(createDirs bool) error {
	parent := "."
	parts := strings.Split(filepath.Dir(d.rel), string(filepath.Separator))
	for _, part := range parts {
		parent = filepath.Join(parent, part)
		info, err := d.root.Lstat(parent)
		if errors.Is(err, os.ErrNotExist) {
			if !createDirs {
				return nil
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
	return nil
}

// WriteNewWithDigest publishes an entire new STRM, never replacing existing
// bytes. A same-directory hard link is the atomic no-replace commit point:
// unlike Rename, Link fails if another writer has claimed the name. Filesystems
// without hard-link support fail closed (no copying/rename overwrite fallback).
func WriteNewWithDigest(rootPath, targetPath, targetURL string) (string, error) {
	d, err := openDestination(rootPath, targetPath)
	if err != nil {
		return "", err
	}
	defer d.root.Close()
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
		info, err := parent.Lstat(tmp)
		if err == nil && os.SameFile(created, info) {
			_ = parent.Remove(tmp)
		}
	}()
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
	if err = d.root.Link(filepath.Join(relDir, tmp), d.rel); err != nil {
		return "", fmt.Errorf("%w: %v", ErrDestinationConflict, err)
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
	return fmt.Sprintf("%x", sha256.Sum256([]byte(content))), nil
}
