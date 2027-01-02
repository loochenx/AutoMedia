package strm

import (
	"io/fs"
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
