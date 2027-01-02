package strm

import (
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

// WriteAtomic is the compatibility entry for an already-existing trusted
// directory. It no longer replaces files. Deliveries with a configured
// library root use WriteNewWithDigest to bind the entire traversal.
func WriteAtomic(targetPath, targetURL string) error {
	_, err := WriteWithDigest(targetPath, targetURL)
	return err
}

func WriteWithDigest(targetPath, targetURL string) (string, error) {
	return WriteNewWithDigest(filepath.Dir(targetPath), targetPath, targetURL)
}

// ReplaceAtomic atomically replaces a regular .strm file (or creates it) strictly inside rootPath.
// Symlinks and directories at targetPath are rejected.
func ReplaceAtomic(rootPath, targetPath, targetURL string) error {
	cleanRoot := filepath.Clean(rootPath)
	cleanTarget := filepath.Clean(targetPath)
	rel, err := filepath.Rel(cleanRoot, cleanTarget)
	if err != nil || rel == "." || rel == ".." || strings.HasPrefix(rel, ".."+string(os.PathSeparator)) {
		return ErrDestinationConflict
	}
	if info, err := os.Lstat(cleanTarget); err == nil {
		if info.Mode()&os.ModeSymlink != 0 || !info.Mode().IsRegular() {
			return ErrDestinationConflict
		}
	} else if !os.IsNotExist(err) {
		return err
	}
	dir := filepath.Dir(cleanTarget)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(dir, ".automedia-strm-*")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	cleanup := func() { _ = os.Remove(tmpName) }
	if _, err := tmp.WriteString(strings.TrimSpace(targetURL) + "\n"); err != nil {
		_ = tmp.Close()
		cleanup()
		return err
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		cleanup()
		return err
	}
	if err := tmp.Chmod(0o644); err != nil {
		_ = tmp.Close()
		cleanup()
		return err
	}
	if err := tmp.Close(); err != nil {
		cleanup()
		return err
	}
	if err := os.Rename(tmpName, cleanTarget); err != nil {
		cleanup()
		return err
	}
	return nil
}

// FindOrphans scans strmRoot and returns .strm files not present in activePaths.
// Caller must only invoke orphan deletion when asset scan succeeded (never on unverified scans).
func FindOrphans(strmRoot string, activePaths map[string]struct{}) ([]string, error) {
	orphans := make([]string, 0)
	err := filepath.WalkDir(strmRoot, func(p string, d fs.DirEntry, walkErr error) error {
		if walkErr != nil {
			return walkErr
		}
		if d.IsDir() || !strings.EqualFold(filepath.Ext(d.Name()), ".strm") {
			return nil
		}
		clean := filepath.Clean(p)
		if _, ok := activePaths[clean]; !ok {
			orphans = append(orphans, clean)
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	sort.Strings(orphans)
	return orphans, nil
}
