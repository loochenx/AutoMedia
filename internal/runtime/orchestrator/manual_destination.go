package orchestrator

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path"
	"path/filepath"

	"automedia/internal/adapter/storage"
	"automedia/internal/adapter/strm"
	"automedia/internal/identity"
	"automedia/internal/pipeline"
	"automedia/internal/proxy"
)

// ManualDestination is the actual local mount identity and canonical path
// computed by the same builder as the real delivery. It does not confer
// authority by itself; the authenticated plan still binds account and leaf.
type ManualDestination struct {
	Root                                         strm.RootIdentity
	LocalSTRM, FormalDir, Filename, PolicyDigest string
	FolderTMDB                                   int
}

func deliveryEpisodeTarget(w identity.WorkContext, mediaType string, year int, layout workLayout, ep episodeCoord) pipeline.EpisodeOrderTarget {
	formalDir := layout.dir
	if mediaType != "movie" {
		season := layout.seasons[ep.Season]
		if season == "" {
			season = fmt.Sprintf("Season %d", ep.Season)
		}
		formalDir = path.Join(layout.dir, season)
	}
	return pipeline.EpisodeOrderTarget{CanonicalEpisodeID: ep.ID, FormalDirPath: formalDir, LocalFolderTMDB: layout.localTMDB, FormalFilenameBase: buildFormalBaseName(w.Title, year, mediaType, ep.Season, ep.Episode)}
}

func (o *Orchestrator) freezeManualDestination(deps DeliveryDeps, pin *strm.PinnedRoot, t pipeline.EpisodeOrderTarget, f storage.RemoteFile, signingKey []byte) (ManualDestination, error) {
	var d ManualDestination
	if pin == nil || deps.Executor == nil || o.getDelivery() != deps || !pipeline.IsManualVideoLeaf(f) {
		return d, strm.ErrRootChanged
	}
	root, err := pin.Identity()
	if err != nil {
		return d, err
	}
	if !pin.MatchesPath(deps.Executor.DeliveryPaths().LocalSTRMRoot) {
		return d, strm.ErrRootChanged
	}
	local, err := deps.Executor.DeliveryTargetPath(t, filepath.Ext(f.Name))
	if err != nil {
		return d, err
	}
	if err = pin.CheckDestination(local); err != nil {
		return d, err
	}
	// Freeze effective path mappings, account and playback configuration.
	// Key contents are hashed, never persisted. A next-boot config save
	// is not used in place of the effective runtime configuration.
	var keyHash string
	if deps.RedirectBaseURL != "" {
		if len(signingKey) < 32 || deps.DriveID == "" || proxy.IsLoopbackBaseURL(deps.RedirectBaseURL) {
			return d, errors.New("签名配置未核实")
		}
		x := sha256.Sum256(signingKey)
		keyHash = hex.EncodeToString(x[:])
	} else if deps.PlayBaseURL == "" {
		return d, errors.New("播放地址未配置")
	}
	raw, _ := json.Marshal([]any{deps.Executor.DeliveryPaths(), deps.DriveID, deps.AccountBinding, deps.CloudLibraryRoot, deps.CloudRecycleRoot, deps.RedirectBaseURL, deps.PlayBaseURL, deps.STRMKeyPath, keyHash, os.Getenv(strm.ExclusiveRootEnv)})
	b := sha256.Sum256(raw)
	d = ManualDestination{Root: root, LocalSTRM: local, FormalDir: t.FormalDirPath, Filename: t.FormalFilenameBase + filepath.Ext(f.Name), FolderTMDB: t.LocalFolderTMDB, PolicyDigest: hex.EncodeToString(b[:])}
	if err = pin.CheckIdentity(); err != nil || o.getDelivery() != deps {
		return ManualDestination{}, strm.ErrRootChanged
	}
	return d, nil
}

// PreviewManualDestination performs only local metadata/filesystem checks,
// under the same shared root lease used by the executor.
func (o *Orchestrator) PreviewManualDestination(ctx context.Context, sub, workID, episode, binding string, f storage.RemoteFile) (ManualDestination, error) {
	var zero ManualDestination
	if o == nil || o.cfg.ShadowMode {
		return zero, strm.ErrDestinationConflict
	}
	deps := o.getDelivery()
	if deps.Executor == nil || deps.AccountBinding == "" || deps.AccountBinding != binding {
		return zero, strm.ErrRootChanged
	}
	w, category, err := o.ManualWork(ctx, sub)
	if err != nil || w.WorkID != workID || !o.eligibleMissingEpisode(ctx, sub, workID, episode) {
		return zero, pipeline.ErrTargetScopeChanged
	}
	coords := o.loadEpisodeCoords(ctx, workID, []string{episode})
	if len(coords) != 1 {
		return zero, pipeline.ErrTargetScopeChanged
	}
	pin, err := deps.Executor.PinStorageRoot()
	if err != nil {
		return zero, err
	}
	defer pin.Close()
	if err = o.pendingVersionRestore(ctx); err != nil {
		return zero, err
	}
	cloudRoot := deps.CloudLibraryRoot
	if cloudRoot == "" {
		cloudRoot = "/Media"
	}
	layout, err := o.workLayout(ctx, w, w.MediaType, category, w.Year, cloudRoot, deps.Executor)
	if err != nil {
		return zero, err
	}
	t := deliveryEpisodeTarget(w, w.MediaType, w.Year, layout, coords[0])
	var signingKey []byte
	if deps.RedirectBaseURL != "" {
		signingKey, err = proxy.LoadSigningKey(deps.STRMKeyPath)
		if err != nil {
			return zero, err
		}
	}
	return o.freezeManualDestination(deps, pin, t, f, signingKey)
}
