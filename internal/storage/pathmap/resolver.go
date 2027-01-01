package pathmap

import (
	"errors"
	"path"
	"path/filepath"
	"strconv"
	"strings"
)

var (
	ErrOutsideRoot = errors.New("path is outside configured root")
	ErrInvalidRoot = errors.New("root path must be absolute")
)

// Config defines the three synchronized coordinate roots across 115 cloud, container local STRM, and Emby.
type Config struct {
	CloudLibraryRoot string // e.g. "/Media"
	CloudTempRoot    string // e.g. "/MediaTemp"
	CloudRecycleRoot string // e.g. "/MediaRecycle"
	LocalSTRMRoot    string // e.g. "/strm"
	EmbyMediaRoot    string // e.g. "/media/strm"
}

// Resolver is the single source of truth translating between cloud, container STRM, and Emby paths.
type Resolver struct {
	cfg Config
}

func NewResolver(cfg Config) (*Resolver, error) {
	clean := func(p string) string {
		p = strings.TrimSpace(p)
		if p == "" {
			return ""
		}
		return path.Clean("/" + strings.TrimPrefix(filepath.ToSlash(p), "/"))
	}
	cfg.CloudLibraryRoot = clean(cfg.CloudLibraryRoot)
	cfg.CloudTempRoot = clean(cfg.CloudTempRoot)
	cfg.CloudRecycleRoot = clean(cfg.CloudRecycleRoot)
	cfg.LocalSTRMRoot = clean(cfg.LocalSTRMRoot)
	cfg.EmbyMediaRoot = clean(cfg.EmbyMediaRoot)

	if cfg.CloudLibraryRoot == "" || cfg.CloudTempRoot == "" || cfg.LocalSTRMRoot == "" {
		return nil, ErrInvalidRoot
	}
	return &Resolver{cfg: cfg}, nil
}

// IsolatedTempDir returns the per-transfer isolated directory under CloudTempRoot.
func (r *Resolver) IsolatedTempDir(transferID string) string {
	return IsolatedTempDir(r.cfg.CloudTempRoot, transferID)
}

// IsolatedTempDir names a transfer staging directory under a validated,
// effective cloud root. Reuse the same spelling in submission and delivery.
func IsolatedTempDir(cloudTempRoot, transferID string) string {
	safeID := strings.ReplaceAll(strings.TrimSpace(transferID), "/", "_")
	return path.Join(cloudTempRoot, "_am_job_"+safeID)
}

// CloudToLocalSTRM maps a formal cloud video path to its local .strm file path.
func (r *Resolver) CloudToLocalSTRM(cloudPath string) (string, error) {
	rel, err := relativeUnder(r.cfg.CloudLibraryRoot, cloudPath)
	if err != nil {
		return "", err
	}
	ext := path.Ext(rel)
	base := strings.TrimSuffix(rel, ext)
	return path.Join(r.cfg.LocalSTRMRoot, base+".strm"), nil
}

// DeliverySTRM keeps the remote path used in the signed URL intact. Only
// an existing asset pair can opt a work into the v6 local spelling.
func (r *Resolver) DeliverySTRM(cloudPath string, localTMDB int) (string, error) {
	if path.Clean(cloudPath) != cloudPath || !path.IsAbs(cloudPath) || strings.Contains(cloudPath, "\\") {
		return "", ErrOutsideRoot
	}
	if localTMDB != 0 {
		rel, err := relativeUnder(r.cfg.CloudLibraryRoot, cloudPath)
		if err != nil {
			return "", err
		}
		parts := strings.Split(rel, "/")
		tag := strconv.Itoa(localTMDB)
		suffix := " [tmdbid=" + tag + "]"
		if len(parts) < 3 || !strings.HasSuffix(parts[1], suffix) {
			return "", ErrOutsideRoot
		}
		parts[1] = strings.TrimSuffix(parts[1], suffix) + " {tmdb-" + tag + "}"
		cloudPath = path.Join(r.cfg.CloudLibraryRoot, strings.Join(parts, "/"))
	}
	return r.CloudToLocalSTRM(cloudPath)
}

// LocalBinding accepts only an exact root-relative match or the same
// work with the original NAS folder marker. Arbitrary aliases are invalid.
func (r *Resolver) LocalBinding(remote, local string, tmdb int) (int, error) {
	if strings.EqualFold(path.Ext(remote), ".strm") || path.Ext(remote) == "" {
		return 0, ErrOutsideRoot
	}
	expected, err := r.DeliverySTRM(remote, 0)
	if err != nil {
		return 0, err
	}
	if local == "" || expected == local {
		return 0, nil
	}
	if tmdb > 0 {
		if alt, err := r.DeliverySTRM(remote, tmdb); err == nil && alt == local {
			return tmdb, nil
		}
	}
	return 0, ErrOutsideRoot
}

// STRMRoot identifies the configured local delivery mount. The writer opens
// the root to confine filesystem operations, rather than trusting a path prefix.
func (r *Resolver) STRMRoot() string { return r.cfg.LocalSTRMRoot }

// DeliveryConfig is the canonical, effective path-policy snapshot.
func (r *Resolver) DeliveryConfig() Config { return r.cfg }

// LocalSTRMToEmby maps a container STRM path to the Emby-visible path for targeted refresh.
func (r *Resolver) LocalSTRMToEmby(localSTRMPath string) (string, error) {
	rel, err := relativeUnder(r.cfg.LocalSTRMRoot, localSTRMPath)
	if err != nil {
		return "", err
	}
	embyRoot := r.cfg.EmbyMediaRoot
	if embyRoot == "" {
		embyRoot = r.cfg.LocalSTRMRoot
	}
	return path.Join(embyRoot, rel), nil
}

// MigrationImpact summarizes the Dry-Run impact before applying a root path config change.
type MigrationImpact struct {
	TotalAssets     int
	AffectedSTRMs   int
	UnmappablePaths []string
}

// PreviewMigration checks how many existing cloud assets would remap cleanly under nextCfg.
func PreviewMigration(nextCfg Config, existingCloudPaths []string) (MigrationImpact, error) {
	nextResolver, err := NewResolver(nextCfg)
	if err != nil {
		return MigrationImpact{}, err
	}
	impact := MigrationImpact{
		TotalAssets:     len(existingCloudPaths),
		UnmappablePaths: make([]string, 0),
	}
	for _, p := range existingCloudPaths {
		if _, err := nextResolver.CloudToLocalSTRM(p); err != nil {
			impact.UnmappablePaths = append(impact.UnmappablePaths, p)
		} else {
			impact.AffectedSTRMs++
		}
	}
	return impact, nil
}

func relativeUnder(root, target string) (string, error) {
	cleanRoot := path.Clean(filepath.ToSlash(root))
	cleanTarget := path.Clean(filepath.ToSlash(target))
	if cleanTarget == cleanRoot {
		return "", ErrOutsideRoot
	}
	prefix := cleanRoot
	if !strings.HasSuffix(prefix, "/") {
		prefix += "/"
	}
	if !strings.HasPrefix(cleanTarget, prefix) {
		return "", ErrOutsideRoot
	}
	return strings.TrimPrefix(cleanTarget, prefix), nil
}
