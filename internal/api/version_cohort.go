package api

import (
	"automedia/internal/storage/pathmap"
	"context"
	"path"
	"strings"
)

// Other immutable, distinct same-episode versions may share the canonical
// STRM name. The active pointer belongs to exactly one live row; never treat
// ordinary retained history as an active alias or a reason to choose a version.
func (s *Server) versionCohort(ctx context.Context, q versionQuery, old, cur grantAsset) (map[string]bool, error) {
	allowed := map[string]bool{old.ID: true, cur.ID: true}
	ids := map[string]string{old.RemoteID: old.ID, cur.RemoteID: cur.ID}
	paths := map[string]string{strings.ToLower(old.RemotePath): old.ID, strings.ToLower(cur.RemotePath): cur.ID}
	digests := map[string]string{versionProofDigest(old): old.ID, versionProofDigest(cur): cur.ID}
	rows, e := q.QueryContext(ctx, `SELECT id,work_id,episode_id,status,strm_path,provider,remote_id,remote_path FROM media_asset
 WHERE id NOT IN(?,?) AND (lower(strm_path)=lower(?) OR episode_id=? AND status='active' OR provider=? AND (remote_id IN(?,?) OR lower(remote_path) IN(lower(?),lower(?))))`,
		old.ID, cur.ID, old.LocalPath, old.EpisodeID, old.Provider, old.RemoteID, cur.RemoteID, old.RemotePath, cur.RemotePath)
	if e != nil {
		return nil, e
	}
	var extra []string
	for rows.Next() {
		var id, work, ep, status, local, provider, fid, remote string
		if e = rows.Scan(&id, &work, &ep, &status, &local, &provider, &fid, &remote); e != nil {
			rows.Close()
			return nil, e
		}
		if local != old.LocalPath || work != old.WorkID || ep != old.EpisodeID || (status != "replaced" && status != "recycled") || provider != old.Provider || fid == "" || remote == "" {
			rows.Close()
			return nil, errVersionRestore
		}
		extra = append(extra, id)
		if len(extra) > 2000 {
			rows.Close()
			return nil, errVersionRestore
		}
	}
	e = rows.Err()
	rows.Close()
	if e != nil {
		return nil, e
	}
	for _, id := range extra {
		a, e := s.readVersionAsset(ctx, q, id)
		if e != nil {
			return nil, errVersionRestore
		}
		if _, e = s.grantIdentity(a); e != nil {
			return nil, errVersionRestore
		}
		if ids[a.RemoteID] != "" || paths[strings.ToLower(a.RemotePath)] != "" || digests[versionProofDigest(a)] != "" {
			return nil, errVersionRestore
		}
		ids[a.RemoteID] = id
		paths[strings.ToLower(a.RemotePath)] = id
		digests[versionProofDigest(a)] = id
		allowed[id] = true
	}
	// An unregistered historical receipt may retain the same canonical name;
	// retain and protect it, but only accept its exact unique coordinates. A
	// row elsewhere or mismatching the original account is an unresolved alias.
	rows, e = q.QueryContext(ctx, `SELECT asset_id,work_id,episode_id,provider,account_binding,remote_id,remote_path,strm_path,strm_digest FROM asset_delivery_receipt
 WHERE lower(strm_path)=lower(?) OR provider=? AND (remote_id IN(?,?) OR lower(remote_path) IN(lower(?),lower(?)))
 UNION ALL SELECT asset_id,work_id,episode_id,provider,account_binding,remote_id,remote_path,strm_path,strm_digest FROM version_candidate
 WHERE lower(strm_path)=lower(?) OR provider=? AND (remote_id IN(?,?) OR lower(remote_path) IN(lower(?),lower(?)))`,
		old.LocalPath, old.Provider, old.RemoteID, cur.RemoteID, old.RemotePath, cur.RemotePath,
		old.LocalPath, old.Provider, old.RemoteID, cur.RemoteID, old.RemotePath, cur.RemotePath)
	if e != nil {
		return nil, e
	}
	defer rows.Close()
	for rows.Next() {
		var id, work, ep, provider, account, fid, remote, local, digest string
		if e = rows.Scan(&id, &work, &ep, &provider, &account, &fid, &remote, &local, &digest); e != nil {
			return nil, e
		}
		if work != old.WorkID || ep != old.EpisodeID || provider != old.Provider || account != s.assetGrant.account || local != old.LocalPath || len(digest) != 64 || fid == "" || remote == "" {
			return nil, errVersionRestore
		}
		if allowed[id] {
			if ids[fid] != id || paths[strings.ToLower(remote)] != id || digests[digest] != id {
				return nil, errVersionRestore
			}
			continue
		}
		var exists bool
		if e = q.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM media_asset WHERE id=?)", id).Scan(&exists); e != nil || exists {
			return nil, errVersionRestore
		}
		resolver, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: s.effectiveConfig.String("targetDir"), CloudTempRoot: s.effectiveConfig.String("tempDir"), LocalSTRMRoot: s.configuredLocalMediaRoot(ctx)})
		if err != nil || !path.IsAbs(remote) || path.Clean(remote) != remote {
			return nil, errVersionRestore
		}
		if _, err = resolver.LocalBinding(remote, local, old.TMDB); err != nil {
			return nil, errVersionRestore
		}
		for p := range paths {
			if strings.EqualFold(p, remote) {
				return nil, errVersionRestore
			}
		}
		if ids[fid] != "" || digests[digest] != "" {
			return nil, errVersionRestore
		}
		ids[fid] = id
		paths[strings.ToLower(remote)] = id
		digests[digest] = id
		allowed[id] = true
	}
	return allowed, rows.Err()
}
