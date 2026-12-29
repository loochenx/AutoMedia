package orchestrator

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"path"
	"regexp"
	"strings"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/storage"
	"automedia/internal/identity"
	"automedia/internal/pipeline"
	"automedia/internal/proxy"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/storage/db"
)

// DeliveryDeps wires the production write-side pipeline (115 transfer -> organize -> signed STRM -> Emby refresh).
type DeliveryDeps struct {
	Executor         *pipeline.Executor
	DriveID          string
	CloudLibraryRoot string
	CloudRecycleRoot string
	RedirectBaseURL  string
	STRMKeyPath      string
	PlayBaseURL      string
}

// SetDelivery attaches the production write-side delivery dependencies to the orchestrator.
func (o *Orchestrator) SetDelivery(deps DeliveryDeps) {
	o.mu.Lock()
	o.delivery = deps
	o.mu.Unlock()
}

func (o *Orchestrator) getDelivery() DeliveryDeps {
	o.mu.Lock()
	defer o.mu.Unlock()
	return o.delivery
}

// SQLiteIntentStore implements pipeline.IntentStore and pipeline.TransferLedgerStore
// backed by runtime.db transfer_execution & order_transfer_link.
type SQLiteIntentStore struct {
	store *db.DualStore
}

func NewSQLiteIntentStore(store *db.DualStore) *SQLiteIntentStore {
	return &SQLiteIntentStore{store: store}
}

func (s *SQLiteIntentStore) RecordSubmitting(ctx context.Context, transferID, idempotencyKey, isolatedDir string) error {
	if s.store == nil || s.store.Runtime == nil {
		return nil
	}
	now := time.Now().UTC().Format(time.RFC3339)
	return s.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		var existingID, existingState string
		err := tx.QueryRowContext(ctx,
			`SELECT id, state FROM transfer_execution WHERE idempotency_key = ?`,
			idempotencyKey,
		).Scan(&existingID, &existingState)
		if err == nil {
			switch existingState {
			case string(pipeline.TransferUnknownRemote):
				return fmt.Errorf("%w (existing=%s)", pipeline.ErrUnknownRemotePending, existingID)
			case string(pipeline.TransferSubmitting),
				string(pipeline.TransferPolling),
				string(pipeline.TransferReady),
				string(pipeline.TransferCleaned):
				return fmt.Errorf("%w (existing=%s, state=%s)", pipeline.ErrTransferIdempotentConflict, existingID, existingState)
			case string(pipeline.TransferFailed), string(pipeline.TransferCancelled):
				// Explicitly settled failure/cancel may be retried with a fresh transfer attempt.
				_, uErr := tx.ExecContext(ctx, `
					UPDATE transfer_execution
					SET isolated_dir_path = ?, state = 'submitting', error_code = '', error_message = '', updated_at = ?
					WHERE idempotency_key = ?
				`, isolatedDir, now, idempotencyKey)
				return uErr
			default:
				return fmt.Errorf("%w (existing=%s, state=%s)", pipeline.ErrTransferIdempotentConflict, existingID, existingState)
			}
		}
		if !errors.Is(err, sql.ErrNoRows) {
			return err
		}
		_, err = tx.ExecContext(ctx, `
			INSERT INTO transfer_execution (
				id, provider, transfer_mode, canonical_link_key, source_url, access_code,
				idempotency_key, isolated_dir_path, state, created_at, updated_at
			) VALUES (?, 'pan115', 'share_receive', ?, '', '', ?, ?, 'submitting', ?, ?)
		`, transferID, idempotencyKey, idempotencyKey, isolatedDir, now, now)
		return err
	})
}

func (s *SQLiteIntentStore) RecordTransferMeta(ctx context.Context, transferID, sourceURL, accessCode string, orderIDs []string) error {
	if s.store == nil || s.store.Runtime == nil {
		return nil
	}
	now := time.Now().UTC().Format(time.RFC3339)
	return s.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		if strings.TrimSpace(sourceURL) != "" || strings.TrimSpace(accessCode) != "" {
			_, _ = tx.ExecContext(ctx, `
				UPDATE transfer_execution
				SET source_url = COALESCE(NULLIF(?, ''), source_url),
				    access_code = COALESCE(NULLIF(?, ''), access_code),
				    updated_at = ?
				WHERE id = ?
			`, strings.TrimSpace(sourceURL), strings.TrimSpace(accessCode), now, transferID)
		}
		for _, oid := range orderIDs {
			oid = strings.TrimSpace(oid)
			if oid == "" {
				continue
			}
			_, _ = tx.ExecContext(ctx, `
				INSERT OR IGNORE INTO order_transfer_link (order_id, transfer_id)
				VALUES (?, ?)
			`, oid, transferID)
		}
		return nil
	})
}

func (s *SQLiteIntentStore) RecordReceivedFiles(ctx context.Context, transferID string, files []storage.RemoteFile) error {
	if s.store == nil || s.store.Runtime == nil || len(files) == 0 {
		return nil
	}
	type manifestFile struct {
		ID        string `json:"id"`
		Name      string `json:"name"`
		Path      string `json:"path"`
		SizeBytes int64  `json:"sizeBytes"`
		Pickcode  string `json:"pickcode,omitempty"`
		IsDir     bool   `json:"isDir"`
		State     string `json:"state"`
	}
	manifest := make([]manifestFile, 0, len(files))
	for _, f := range files {
		if f.IsDir {
			continue
		}
		pc := ""
		if f.ProviderMeta != nil {
			pc = strings.TrimSpace(f.ProviderMeta["pickcode"])
		}
		p := strings.TrimSpace(f.Path)
		if p == "" {
			p = f.Name
		}
		manifest = append(manifest, manifestFile{
			ID:        f.RemoteID,
			Name:      f.Name,
			Path:      p,
			SizeBytes: f.SizeBytes,
			Pickcode:  pc,
			IsDir:     f.IsDir,
			State:     "received",
		})
	}
	raw, err := json.Marshal(manifest)
	if err != nil {
		return err
	}
	now := time.Now().UTC().Format(time.RFC3339)
	return s.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `
			UPDATE transfer_execution
			SET received_files_json = ?, updated_at = ?
			WHERE id = ?
		`, string(raw), now, transferID)
		return err
	})
}

func (s *SQLiteIntentStore) MarkTransferState(ctx context.Context, transferID string, state pipeline.TransferState, errMsg string) error {
	if s.store == nil || s.store.Runtime == nil {
		return nil
	}
	now := time.Now().UTC().Format(time.RFC3339)
	return s.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `
			UPDATE transfer_execution
			SET state = ?, error_message = ?, updated_at = ?
			WHERE id = ? OR idempotency_key = ?
		`, string(state), strings.TrimSpace(errMsg), now, transferID, transferID)
		return err
	})
}

type episodeCoord struct {
	ID      string
	Season  int
	Episode int
}

var unsafePathRe = regexp.MustCompile(`[\\/:*?"<>|]+`)

func sanitizePathPart(s string) string {
	clean := strings.TrimSpace(unsafePathRe.ReplaceAllString(s, " "))
	clean = strings.Join(strings.Fields(clean), " ")
	if clean == "" {
		return "Untitled"
	}
	return clean
}

func (o *Orchestrator) isSubscriptionActive(ctx context.Context, subID string) bool {
	if strings.TrimSpace(subID) == "" || o.store == nil || o.store.Core == nil {
		return true
	}
	var st string
	err := o.store.Core.ReadDB().QueryRowContext(ctx, `SELECT status FROM subscription WHERE id = ?`, subID).Scan(&st)
	if err != nil {
		return false
	}
	return st == "active"
}

// executeAutoChase runs the real production write pipeline for missing planned episodes:
// subscription active check -> acquisition_order lock -> 115 isolated transfer (strict idempotency) ->
// Core 1 selective organize -> signed v6.8-compatible .strm write -> immediate per-episode core.db media_asset upsert -> Emby refresh.
func (o *Orchestrator) executeAutoChase(
	ctx context.Context,
	workCtx identity.WorkContext,
	mediaType string,
	year int,
	subID string,
	planned []pipeline.PlannedOrder,
	candidates []pansou.ResourceHit,
	lane jobcenter.Lane,
) int {
	if o.cfg.ShadowMode {
		return 0
	}
	if !o.isSubscriptionActive(ctx, subID) {
		return 0
	}
	deps := o.getDelivery()
	if deps.Executor == nil || len(planned) == 0 || len(candidates) == 0 {
		return 0
	}

	// Ensure workCtx carries mediaType for movie S00E00 resolution.
	if workCtx.MediaType == "" {
		workCtx.MediaType = mediaType
	}

	// Filter to live 115 share links not in negative cache.
	shareHits := make([]pansou.ResourceHit, 0, len(candidates))
	seenLinks := make(map[string]bool)
	for _, h := range candidates {
		link := strings.TrimSpace(h.Link)
		if link == "" || seenLinks[link] {
			continue
		}
		if !isPan115ShareLink(link, h.LinkType) {
			continue
		}
		if o.negCache.IsDead(link, time.Now()) {
			continue
		}
		seenLinks[link] = true
		shareHits = append(shareHits, h)
	}
	if len(shareHits) == 0 {
		return 0
	}

	// Resolve episode coordinates from core.db.
	epIDs := make([]string, 0, len(planned))
	for _, a := range planned {
		epIDs = append(epIDs, a.CanonicalEpisodeID)
	}
	coords := o.loadEpisodeCoords(ctx, workCtx.WorkID, epIDs)
	if len(coords) == 0 {
		return 0
	}

	// Resolve runtime redirect base URL & signing key (prefer persisted settings, fallback to env/deps).
	redirectBase := o.resolveRedirectBaseURL(ctx, deps.RedirectBaseURL)
	var signingKey []byte
	if deps.STRMKeyPath != "" {
		if k, err := proxy.LoadSigningKey(deps.STRMKeyPath); err == nil {
			signingKey = k
		}
	}
	driveID := o.resolvePrimaryDriveID(ctx, deps.DriveID)
	cloudLibRoot := deps.CloudLibraryRoot
	if cloudLibRoot == "" {
		cloudLibRoot = "/Media"
	}
	recycleRoot := deps.CloudRecycleRoot
	if recycleRoot == "" {
		recycleRoot = "/MediaRecycle"
	}

	// Infer existing show directory from core.db media_asset so new episodes land in the exact same folder.
	showBaseDir := o.inferWorkCloudDir(ctx, workCtx, mediaType, year, cloudLibRoot)

	// Build target map & acquire per-episode acquisition_order locks in runtime.db.
	targets := make(map[string]pipeline.EpisodeOrderTarget, len(coords))
	orderIDs := make(map[string]string, len(coords))
	now := time.Now().UTC().Format(time.RFC3339)
	pipeLane := pipeline.LaneUnattended
	if lane == jobcenter.LaneExpress {
		pipeLane = pipeline.LaneExpress
	}

	for _, ep := range coords {
		ordID := newJobID("ord")
		inserted := false
		_ = o.store.Runtime.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
			res, err := tx.ExecContext(wctx, `
				INSERT OR IGNORE INTO acquisition_order (
					id, work_id, canonical_episode_id, trigger_type, trigger_ref_id,
					lane, stage, status, active_lock_key, created_at, updated_at
				) VALUES (?, ?, ?, 'subscription', ?, ?, 'transfer', 'running', ?, ?, ?)
			`, ordID, workCtx.WorkID, ep.ID, subID, string(pipeLane), ep.ID, now, now)
			if err != nil {
				return err
			}
			if n, _ := res.RowsAffected(); n > 0 {
				inserted = true
			}
			return nil
		})
		if !inserted {
			continue
		}
		orderIDs[ep.ID] = ordID
		formalDir := showBaseDir
		baseName := buildFormalBaseName(workCtx.Title, year, mediaType, ep.Season, ep.Episode)
		if mediaType != "movie" {
			formalDir = path.Join(showBaseDir, fmt.Sprintf("Season %d", ep.Season))
		}
		targets[ep.ID] = pipeline.EpisodeOrderTarget{
			OrderID:            ordID,
			CanonicalEpisodeID: ep.ID,
			FormalDirPath:      formalDir,
			FormalFilenameBase: baseName,
		}
	}
	if len(targets) == 0 {
		return 0
	}

	// Track per-order terminal state so unknown_remote stays waiting_user for manual review rather than blind re-queue.
	deliveredSet := make(map[string]bool)
	reviewSet := make(map[string]bool)
	archivedStop := false
	defer func() {
		for epID, ordID := range orderIDs {
			if deliveredSet[epID] || reviewSet[epID] {
				continue
			}
			if archivedStop {
				o.finishOrder(context.Background(), ordID, epID, "cancelled", "subscription_archived", "订阅已归档，已停止自动转存")
				continue
			}
			o.finishOrder(context.Background(), ordID, epID, "waiting_resource", "no_deliverable_file", "本轮候选未命中目标集数")
		}
	}()

	// Attempt up to 5 distinct candidate share links to skip expired shares while bounding 115 API usage.
	maxAttempts := 5
	if len(shareHits) < maxAttempts {
		maxAttempts = len(shareHits)
	}
	totalDelivered := 0

	for attempt := 0; attempt < maxAttempts && len(targets) > 0; attempt++ {
		if !o.isSubscriptionActive(ctx, subID) {
			archivedStop = true
			o.log("INFO", "pipeline", fmt.Sprintf("《%s》订阅已归档，中止后续转存尝试", workCtx.Title))
			break
		}
		hit := shareHits[attempt]
		transferID := newJobID("tr")
		idemKey := fmt.Sprintf("sub:%s:%s", subID, resourceIDFor(workCtx.WorkID, hit.Link))

		var strmBuilder func(formalCloudPath string, file storage.RemoteFile) (string, error)
		if redirectBase != "" && len(signingKey) >= 32 {
			strmBuilder = func(formalCloudPath string, file storage.RemoteFile) (string, error) {
				pc := ""
				if file.ProviderMeta != nil {
					pc = strings.TrimSpace(file.ProviderMeta["pickcode"])
				}
				if pc == "" {
					pc = file.RemoteID
				}
				return proxy.BuildSTRMURL(redirectBase, formalCloudPath, pc, driveID, signingKey)
			}
		}

		batchReq := pipeline.BatchExecutionRequest{
			TransferID:     transferID,
			IdempotencyKey: idemKey,
			Lane:           pipeLane,
			SourceOrigin:   hit.Source,
			Mode:           storage.AcquireShareReceive,
			SourceURL:      hit.Link,
			AccessCode:     hit.Password,
			WorkCtx:        workCtx,
			Targets:        targets,
			RecycleDirPath: recycleRoot,
			PlayBaseURL:    deps.PlayBaseURL,
			STRMURLBuilder: strmBuilder,
			OnEpisodeDelivered: func(cbCtx context.Context, del pipeline.DeliveredEpisode) error {
				if err := o.persistDeliveredAsset(cbCtx, workCtx.WorkID, del); err != nil {
					slog.Warn("failed to persist delivered media_asset", "episode", del.CanonicalEpisodeID, "error", err)
					return err
				}
				deliveredSet[del.CanonicalEpisodeID] = true
				delete(targets, del.CanonicalEpisodeID)
				o.finishOrder(cbCtx, del.OrderID, del.CanonicalEpisodeID, "succeeded", "", "已自动转存并写入 STRM")
				totalDelivered++
				return nil
			},
		}

		o.log("INFO", "transfer", fmt.Sprintf("《%s》开始自动转存（候选 %d/%d，待补 %d 集）", workCtx.Title, attempt+1, maxAttempts, len(targets)))
		batchRes, err := deps.Executor.ExecuteBatch(ctx, batchReq)
		if err != nil {
			slog.Warn("auto-chase transfer attempt failed", "work", workCtx.Title, "attempt", attempt+1, "error", err)
			o.log("WARNING", "transfer", fmt.Sprintf("《%s》转存失败：%v", workCtx.Title, err))
			if errors.Is(err, pipeline.ErrUnknownRemotePending) || batchRes.TransferState == pipeline.TransferUnknownRemote {
				for epID, ordID := range orderIDs {
					if deliveredSet[epID] {
						continue
					}
					reviewSet[epID] = true
					o.finishOrder(context.Background(), ordID, epID, "waiting_user", "unknown_remote", "远端转存状态未知，已阻止重复提交，请人工核验")
				}
				break
			}
			if errors.Is(err, pipeline.ErrTransferIdempotentConflict) {
				// Already submitting/polling/completed for this share link; skip without double-submitting.
				continue
			}
			if errors.Is(err, pan115.ErrShareExpired) || errors.Is(err, pan115.ErrAccessCodeInvalid) {
				o.recordDeadLink(ctx, hit.Link, "share_invalid")
			}
			if errors.Is(err, pan115.ErrCircuitOpen) || errors.Is(err, pan115.ErrRiskControl) {
				break
			}
			continue
		}
	}

	if totalDelivered > 0 {
		o.log("INFO", "pipeline", fmt.Sprintf("《%s》自动追更完成：新入库 %d 集并已生成 STRM", workCtx.Title, totalDelivered))
	}
	return totalDelivered
}

func isPan115ShareLink(link, linkType string) bool {
	lt := strings.ToLower(strings.TrimSpace(linkType))
	if lt == "pan115_share" || lt == "115" {
		return true
	}
	lower := strings.ToLower(link)
	return strings.Contains(lower, "115.com/s/") || strings.Contains(lower, "115cdn.com/s/") || strings.HasPrefix(lower, "code115://")
}

func (o *Orchestrator) loadEpisodeCoords(ctx context.Context, workID string, epIDs []string) []episodeCoord {
	if len(epIDs) == 0 || o.store == nil || o.store.Core == nil {
		return nil
	}
	want := make(map[string]bool, len(epIDs))
	for _, id := range epIDs {
		want[id] = true
	}
	rows, err := o.store.Core.ReadDB().QueryContext(ctx,
		`SELECT id, season_number, episode_number FROM media_episode WHERE work_id = ? ORDER BY season_number ASC, episode_number ASC`,
		workID,
	)
	if err != nil {
		return nil
	}
	defer rows.Close()
	out := make([]episodeCoord, 0, len(epIDs))
	for rows.Next() {
		var c episodeCoord
		if rows.Scan(&c.ID, &c.Season, &c.Episode) == nil && want[c.ID] {
			out = append(out, c)
		}
	}
	return out
}

func (o *Orchestrator) inferWorkCloudDir(ctx context.Context, workCtx identity.WorkContext, mediaType string, year int, cloudLibRoot string) string {
	if o.store != nil && o.store.Core != nil {
		var existingPath string
		err := o.store.Core.ReadDB().QueryRowContext(ctx,
			`SELECT remote_path FROM media_asset WHERE work_id = ? AND status = 'active' AND remote_path != '' ORDER BY updated_at DESC LIMIT 1`,
			workCtx.WorkID,
		).Scan(&existingPath)
		if err == nil && strings.TrimSpace(existingPath) != "" {
			dir := path.Dir(existingPath)
			base := path.Base(dir)
			if strings.HasPrefix(strings.ToLower(base), "season ") {
				return path.Dir(dir)
			}
			return dir
		}
	}
	category := "剧集"
	if mediaType == "movie" {
		category = "电影"
	}
	folder := sanitizePathPart(workCtx.Title)
	if year > 0 {
		folder = fmt.Sprintf("%s (%d)", folder, year)
	}
	if workCtx.PrimaryTMDBID > 0 {
		folder = fmt.Sprintf("%s [tmdbid=%d]", folder, workCtx.PrimaryTMDBID)
	}
	return path.Join(cloudLibRoot, category, folder)
}

func buildFormalBaseName(title string, year int, mediaType string, season, episode int) string {
	parts := []string{sanitizePathPart(title)}
	if year > 0 {
		parts = append(parts, fmt.Sprintf("%d", year))
	}
	if mediaType != "movie" {
		parts = append(parts, fmt.Sprintf("S%02dE%02d", season, episode), fmt.Sprintf("第%d集", episode))
	}
	return strings.Join(parts, ".")
}

func (o *Orchestrator) resolveRedirectBaseURL(ctx context.Context, fallback string) string {
	if o.store != nil && o.store.Core != nil {
		var raw string
		if err := o.store.Core.ReadDB().QueryRowContext(ctx,
			`SELECT value_json FROM app_config WHERE section = 'runtime_settings' AND key = 'v7'`,
		).Scan(&raw); err == nil && strings.TrimSpace(raw) != "" {
			var cfg struct {
				RedirectBaseURL string `json:"redirectBaseURL"`
			}
			if json.Unmarshal([]byte(raw), &cfg) == nil && strings.TrimSpace(cfg.RedirectBaseURL) != "" {
				return strings.TrimRight(strings.TrimSpace(cfg.RedirectBaseURL), "/")
			}
		}
	}
	return strings.TrimRight(strings.TrimSpace(fallback), "/")
}

func (o *Orchestrator) resolvePrimaryDriveID(ctx context.Context, fallback string) string {
	if strings.TrimSpace(fallback) != "" {
		return strings.TrimSpace(fallback)
	}
	if o.store != nil && o.store.Core != nil {
		var raw string
		if err := o.store.Core.ReadDB().QueryRowContext(ctx,
			`SELECT value_json FROM app_config WHERE section = 'cloud_drives' ORDER BY updated_at DESC LIMIT 1`,
		).Scan(&raw); err == nil && strings.TrimSpace(raw) != "" {
			var d struct {
				ID string `json:"id"`
			}
			if json.Unmarshal([]byte(raw), &d) == nil && strings.TrimSpace(d.ID) != "" {
				return strings.TrimSpace(d.ID)
			}
		}
	}
	return "default"
}

func (o *Orchestrator) persistDeliveredAsset(ctx context.Context, workID string, del pipeline.DeliveredEpisode) error {
	now := time.Now().UTC().Format(time.RFC3339)
	assetID := newJobID("ast")
	metaBytes, _ := json.Marshal(map[string]string{"pickcode": del.Pickcode})
	return o.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(wctx, `
			INSERT INTO media_asset (
				id, work_id, episode_id, provider, remote_id, remote_path,
				provider_meta_json, file_size_bytes, strm_path, status, created_at, updated_at
			) VALUES (?, ?, ?, 'pan115', ?, ?, ?, ?, ?, 'active', ?, ?)
		`, assetID, workID, del.CanonicalEpisodeID, del.RemoteID, del.FormalCloudPath,
			string(metaBytes), del.SizeBytes, del.LocalSTRMPath, now, now)
		return err
	})
}

func (o *Orchestrator) finishOrder(ctx context.Context, orderID, epID, status, failCode, summary string) {
	if o.store == nil || o.store.Runtime == nil {
		return
	}
	now := time.Now().UTC().Format(time.RFC3339)
	_ = o.store.Runtime.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, _ = tx.ExecContext(wctx, `
			UPDATE acquisition_order
			SET status = ?, stage = 'deliver', active_lock_key = NULL,
				failure_code = ?, failure_reason = ?, updated_at = ?
			WHERE id = ?
		`, status, failCode, summary, now, orderID)
		_, _ = tx.ExecContext(wctx, `
			INSERT INTO order_event (order_id, canonical_episode_id, stage, event_type, summary, created_at)
			VALUES (?, ?, 'deliver', ?, ?, ?)
		`, orderID, epID, status, summary, now)
		return nil
	})
}

func (o *Orchestrator) recordDeadLink(ctx context.Context, link, reasonCode string) {
	o.negCache.MarkDead(link, reasonCode, 0, time.Now())
	if o.store == nil || o.store.Runtime == nil {
		return
	}
	now := time.Now().UTC().Format(time.RFC3339)
	_ = o.store.Runtime.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(wctx, `
			INSERT INTO link_negative_cache (canonical_link_key, reason_code, expires_at, created_at)
			VALUES (?, ?, NULL, ?)
			ON CONFLICT(canonical_link_key) DO UPDATE SET reason_code = excluded.reason_code
		`, link, reasonCode, now)
		return err
	})
}
