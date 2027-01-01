package strm

import (
	"crypto/sha256"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

// WriteAtomic writes a .strm file via same-directory temp file + rename so Emby
// never observes a truncated or half-written file even on sudden power loss.
func WriteAtomic(targetPath, targetURL string) error {
	_, err := WriteWithDigest(targetPath, targetURL)
	return err
}

// WriteWithDigest returns a content digest only after the atomic rename succeeds.
func WriteWithDigest(targetPath, targetURL string) (string, error) {
	dir := filepath.Dir(targetPath)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return "", fmt.Errorf("mkdir strm dir: %w", err)
	}
	tmp, err := os.CreateTemp(dir, ".automedia-strm-*.tmp")
	if err != nil {
		return "", fmt.Errorf("create temp strm: %w", err)
	}
	tmpName := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpName)
		}
	}()

	content := strings.TrimSpace(targetURL) + "\n"
	if _, err := tmp.WriteString(content); err != nil {
		_ = tmp.Close()
		return "", fmt.Errorf("write temp strm: %w", err)
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return "", fmt.Errorf("sync temp strm: %w", err)
	}
	if err := tmp.Close(); err != nil {
		return "", fmt.Errorf("close temp strm: %w", err)
	}
	if err := os.Chmod(tmpName, 0o644); err != nil {
		return "", fmt.Errorf("chmod temp strm: %w", err)
	}
	if err := os.Rename(tmpName, targetPath); err != nil {
		return "", fmt.Errorf("atomic rename strm: %w", err)
	}
	cleanup = false
	return fmt.Sprintf("%x", sha256.Sum256([]byte(content))), nil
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
