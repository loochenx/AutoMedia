package orchestrator

import (
	"automedia/internal/adapter/operationgate"
	"automedia/internal/runtime/playerguard"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"path"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/storage"
	"automedia/internal/adapter/strm"
	"automedia/internal/identity"
	"automedia/internal/pipeline"
	"automedia/internal/proxy"
	"automedia/internal/resourcehealth"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/storage/db"
)

// DeliveryDeps wires the production write-side pipeline (115 transfer -> organize -> signed STRM -> Emby refresh).
type DeliveryDeps struct {
	Executor         *pipeline.Executor
	Storage          any
	DriveID          string
	AccountBinding   string
	CloudTempRoot    string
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
		mode := "share_receive"
		if strings.HasPrefix(idempotencyKey, "inbox:") {
			mode = "local_adopt"
		}
		// Keep unresolved legacy intents effective even when the target set changes.
		shareKey, _, _ := strings.Cut(idempotencyKey, "/episodes/")
		if strings.TrimSpace(shareKey) == "" {
			return fmt.Errorf("转存防重键无效")
		}
		// Match the exact persisted source scope (not a fuzzy title or URL).
		// An older implementation could archive a failed-but-uncertain key
		// before the wrong state was detected; also recognize its original
		// source prefix even if the legacy canonical_link_key is inconsistent.
		episodePrefix := shareKey + "/episodes/"
		var existingID, existingState, existingErrorCode string
		err := tx.QueryRowContext(ctx, `SELECT id,state,error_code FROM transfer_execution
            WHERE idempotency_key = ? OR ((canonical_link_key = ? OR idempotency_key = ?)
                AND (state IN ('submitting','polling','unknown_remote','ready','preparing')
                     OR (state IN ('failed','cancelled') AND error_code='unknown_remote')))
             OR ((state='unknown_remote' OR (state IN ('failed','cancelled') AND error_code='unknown_remote'))
                 AND (substr(idempotency_key,1,length(?))=? OR idempotency_key=?||'/history/'||id))
            ORDER BY CASE
                WHEN state='unknown_remote' OR (state IN ('failed','cancelled') AND error_code='unknown_remote') THEN 0
                WHEN state IN ('failed','cancelled') THEN 2 ELSE 1 END, updated_at DESC,id ASC LIMIT 1`,
			idempotencyKey, shareKey, shareKey, episodePrefix, episodePrefix, idempotencyKey).Scan(&existingID, &existingState, &existingErrorCode)
		if err == nil {
			// A legacy row may have been marked failed/cancelled without a
			// conclusive remote receipt. Never archive/reissue that intent.
			if existingState == string(pipeline.TransferUnknownRemote) ||
				((existingState == string(pipeline.TransferFailed) || existingState == string(pipeline.TransferCancelled)) && existingErrorCode == "unknown_remote") {
				return fmt.Errorf("%w (existing=%s)", pipeline.ErrUnknownRemotePending, existingID)
			}
			switch existingState {
			case string(pipeline.TransferFailed), string(pipeline.TransferCancelled):
				// Preserve the previous attempt, its order links and manifest under its original ID.
				if _, err = tx.ExecContext(ctx, `UPDATE transfer_execution SET idempotency_key=idempotency_key||'/history/'||id WHERE id=?`, existingID); err != nil {
					return err
				}
			default:
				return fmt.Errorf("%w (existing=%s, state=%s)", pipeline.ErrTransferIdempotentConflict, existingID, existingState)
			}
		} else if !errors.Is(err, sql.ErrNoRows) {
			return err
		}
		_, err = tx.ExecContext(ctx, `
			INSERT INTO transfer_execution (
				id, provider, transfer_mode, canonical_link_key, source_url, access_code,
				idempotency_key, isolated_dir_path, state, created_at, updated_at
			) VALUES (?, 'pan115', ?, ?, '', '', ?, ?, 'submitting', ?, ?)
		`, transferID, mode, shareKey, idempotencyKey, isolatedDir, now, now)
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
			result, err := tx.ExecContext(ctx, `
				UPDATE transfer_execution
				SET source_url = COALESCE(NULLIF(?, ''), source_url),
				    access_code = COALESCE(NULLIF(?, ''), access_code),
				    updated_at = ?
				WHERE id = ?
			`, strings.TrimSpace(sourceURL), strings.TrimSpace(accessCode), now, transferID)
			if err := requireSingleRow(result, err); err != nil {
				return err
			}
		}
		for _, oid := range orderIDs {
			oid = strings.TrimSpace(oid)
			if oid == "" {
				continue
			}
			_, err := tx.ExecContext(ctx, `
				INSERT OR IGNORE INTO order_transfer_link (order_id, transfer_id)
				VALUES (?, ?)
			`, oid, transferID)
			if err != nil {
				return err
			}
		}
		return nil
	})
}

func requireSingleRow(res sql.Result, err error) error {
	if err != nil {
		return err
	}
	n, err := res.RowsAffected()
	if err != nil {
		return err
	}
	if n != 1 {
		return fmt.Errorf("transfer update affected %d rows", n)
	}
	return nil
}

func (s *SQLiteIntentStore) RecordDirectory(ctx context.Context, transferID, dirID string) error {
	if dirID == "" || dirID == "0" {
		return fmt.Errorf("转存目录无效")
	}
	return s.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		return requireSingleRow(tx.ExecContext(ctx, `UPDATE transfer_execution SET isolated_dir_cid=? WHERE id=? AND state='submitting' AND isolated_dir_cid=''`, dirID, transferID))
	})
}

// RecheckTransfer is a read-only provider operation bound to the original account and directory.
func (o *Orchestrator) RecheckTransfer(ctx context.Context, orderID, transferID, version string) (int, error) {
	if o.cfg.ShadowMode {
		return 0, fmt.Errorf("当前未启用 115 文件核对")
	}
	deps := o.getDelivery()
	if !o.CanRecheck(ctx, transferID, version) {
		return 0, fmt.Errorf("原转存账号未核实，未读取 115")
	}
	var dir, cid string
	err := o.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT t.isolated_dir_path,t.isolated_dir_cid FROM transfer_execution t JOIN order_transfer_link l ON l.transfer_id=t.id JOIN acquisition_order a ON a.id=l.order_id WHERE t.id=? AND t.updated_at=? AND l.order_id=? AND a.status='waiting_user' AND a.failure_code='unknown_remote'`, transferID, version, orderID).Scan(&dir, &cid)
	if err != nil {
		return 0, errors.New("原记录已变化，请刷新")
	}
	files, err := deps.Executor.InspectOriginal(ctx, transferID, dir, cid)
	if err != nil || len(files) == 0 {
		return 0, errors.New("未能确认原目录文件，未重新转存")
	}
	return len(files), NewSQLiteIntentStore(o.store).recordFiles(ctx, transferID, files, version)
}

func (o *Orchestrator) recordReceiveBoundary(ctx context.Context, id, binding, link, workID string, targets map[string]pipeline.EpisodeOrderTarget, selected map[string]storage.RemoteFile) error {
	raw, err := json.Marshal(receivePermit{Account: binding, Phase: "receive", Targets: targets, Selected: selected})
	if err != nil {
		return err
	}
	return o.store.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		dead, err := resourcehealth.IsDead(c, tx, link, workID)
		if err != nil {
			return errors.New("无法核对链接失效记录，未提交转存")
		}
		if dead {
			return errors.New("分享链接已失效，未提交转存")
		}
		return requireSingleRow(tx.ExecContext(c, `UPDATE transfer_execution SET permit_json=? WHERE id=? AND state='submitting' AND isolated_dir_cid<>''`, string(raw), id))
	})
}

func (o *Orchestrator) CanRecheck(ctx context.Context, id, version string) bool {
	d := o.getDelivery()
	if o.cfg.ShadowMode || d.AccountBinding == "" || d.Executor == nil {
		return false
	}
	var ok bool
	return o.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM transfer_execution WHERE id=? AND updated_at=? AND state='unknown_remote' AND isolated_dir_cid NOT IN ('','0') AND json_extract(permit_json,'$.account')=? AND json_extract(permit_json,'$.phase')='receive')`, id, version, d.AccountBinding).Scan(&ok) == nil && ok
}

func (s *SQLiteIntentStore) RecordReceivedFiles(ctx context.Context, transferID string, files []storage.RemoteFile) error {
	return s.recordFiles(ctx, transferID, files, "")
}

func (s *SQLiteIntentStore) recordFiles(ctx context.Context, transferID string, files []storage.RemoteFile, version string) error {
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
	now := time.Now().UTC().Format(time.RFC3339Nano)
	return s.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		res, err := tx.ExecContext(ctx, `
			UPDATE transfer_execution
			SET received_files_json = ?, updated_at = ?,permit_json=CASE WHEN ?!='' THEN json_set(permit_json,'$.verified',1) ELSE permit_json END
			WHERE id = ? AND (?='' OR (state='unknown_remote' AND updated_at=?))
		`, string(raw), now, version, transferID, version, version)
		return requireSingleRow(res, err)
	})
}

func (s *SQLiteIntentStore) MarkTransferState(ctx context.Context, transferID string, state pipeline.TransferState, errMsg string) error {
	if s.store == nil || s.store.Runtime == nil {
		return nil
	}
	now := time.Now().UTC().Format(time.RFC3339)
	return s.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		res, err := tx.ExecContext(ctx, `
			UPDATE transfer_execution
			SET state = ?, error_message = ?, updated_at = ?
			WHERE id = ?
		`, string(state), strings.TrimSpace(errMsg), now, transferID)
		return requireSingleRow(res, err)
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
	mediaType, category string,
	year int,
	subID string,
	planned []pipeline.PlannedOrder,
	candidates []pansou.ResourceHit,
	lane jobcenter.Lane,
	manualID string, selection ...ManualSelection,
) (int, error) {
	return o.executeRankedChase(ctx, workCtx, mediaType, category, year, subID, planned, candidates, lane, manualID, nil, selection...)
}

func (o *Orchestrator) executeRankedChase(ctx context.Context, workCtx identity.WorkContext, mediaType, category string, year int, subID string, planned []pipeline.PlannedOrder, candidates []pansou.ResourceHit, lane jobcenter.Lane, manualID string, ranking *selectionTrace, selection ...ManualSelection) (int, error) {
	if err := operationgate.Check(ctx); err != nil {
		return 0, err
	}
	if o.cfg.ShadowMode {
		return 0, nil
	}
	if !o.isSubscriptionActive(ctx, subID) {
		return 0, nil
	}
	deps := o.getDelivery()
	if deps.Executor == nil || len(planned) == 0 || len(candidates) == 0 {
		return 0, nil
	}

	// Ensure workCtx carries mediaType for movie S00E00 resolution.
	if workCtx.MediaType == "" {
		workCtx.MediaType = mediaType
	}

	// Filter to live 115 share links (preferred) followed by magnet/ed2k offline fallbacks.
	shareHits := make([]pansou.ResourceHit, 0, len(candidates))
	offlineHits := make([]pansou.ResourceHit, 0)
	seenLinks := make(map[string]bool)
	for _, h := range candidates {
		link := strings.TrimSpace(h.Link)
		if link == "" || seenLinks[link] {
			continue
		}
		isShare := isPan115ShareLink(link, h.LinkType)
		isOffline := isOfflineDownloadLink(link, h.LinkType)
		if !isShare && !isOffline {
			continue
		}
		if !o.sourceStillAllowed(ctx, h, workCtx.Title) {
			continue
		}
		if len(selection) == 0 || !selection[0].Inbox {
			dead, e := resourcehealth.IsDead(ctx, o.store.Runtime.ReadDB(), link, workCtx.WorkID)
			if e != nil {
				return 0, errors.New("无法核对链接失效记录，未提交转存")
			}
			if dead {
				continue
			}
		}
		seenLinks[link] = true
		if isShare {
			shareHits = append(shareHits, h)
		} else {
			offlineHits = append(offlineHits, h)
		}
	}
	shareHits = append(shareHits, offlineHits...)
	if len(shareHits) == 0 {
		return 0, nil
	}

	// Resolve episode coordinates from core.db.
	epIDs := make([]string, 0, len(planned))
	for _, a := range planned {
		epIDs = append(epIDs, a.CanonicalEpisodeID)
	}
	coords := o.loadEpisodeCoords(ctx, workCtx.WorkID, epIDs)
	if len(coords) == 0 {
		return 0, nil
	}

	// All coordinates and the account binding come from the same effective boot revision.
	// Never read a just-saved setting or choose the most recent cloud account mid-job.
	redirectBase := strings.TrimRight(deps.RedirectBaseURL, "/")
	var signingKey []byte
	if redirectBase != "" {
		var err error
		signingKey, err = proxy.LoadSigningKey(deps.STRMKeyPath)
		if err != nil || proxy.IsLoopbackBaseURL(redirectBase) || deps.DriveID == "" {
			return 0, errors.New("签名密钥、播放地址或账号不可用，未提交转存")
		}
	}
	driveID := deps.DriveID
	cloudLibRoot := deps.CloudLibraryRoot
	if cloudLibRoot == "" {
		cloudLibRoot = "/Media"
	}
	recycleRoot := deps.CloudRecycleRoot
	if recycleRoot == "" {
		recycleRoot = "/MediaRecycle"
	}

	// Keep the mount observed while building this plan across every candidate
	// attempt; a later same-name directory does not admit a fresh transfer.
	rootPin, rootErr := deps.Executor.PinStorageRoot()
	if rootPin != nil {
		defer rootPin.Close()
	}
	// A process may have crashed after exchanging a STRM and before its
	// catalog commit. Do not initiate a new acquisition while that local
	// operation requires reconciliation.
	if err := o.pendingVersionRestore(ctx); err != nil {
		o.releaseQueuedOrder(manualID, "failed", err.Error())
		return 0, err
	}
	// Infer existing show directory from core.db media_asset so new episodes land in the exact same folder.
	layout, err := o.workLayout(ctx, workCtx, mediaType, category, year, cloudLibRoot, deps.Executor)
	if err != nil {
		o.releaseQueuedOrder(manualID, "failed", err.Error())
		return 0, err
	}

	// A reviewed manual plan cannot adopt a fresh mount or an edited target
	// after confirmation. Compare with the exact descriptor that will be
	// retained through the remote write, local publication and receipt.
	if len(selection) > 0 && (selection[0].Decision != nil || selection[0].Destination != nil) {
		m := selection[0]
		if rootErr != nil || m.Destination == nil || len(coords) != 1 || len(m.Files) != 1 {
			return 0, strm.ErrRootChanged
		}
		f, ok := m.Files[coords[0].ID]
		if !ok {
			return 0, pipeline.ErrTargetScopeChanged
		}
		actual, err := o.freezeManualDestination(deps, rootPin, deliveryEpisodeTarget(workCtx, mediaType, year, layout, coords[0]), f, signingKey)
		if err != nil || actual != *m.Destination {
			return 0, strm.ErrRootChanged
		}
	}

	// Build target map & acquire per-episode acquisition_order locks in runtime.db.
	targets := make(map[string]pipeline.EpisodeOrderTarget, len(coords))
	orderIDs := make(map[string]string, len(coords))
	now := time.Now().UTC().Format(time.RFC3339)
	pipeLane := pipeline.LaneUnattended
	if lane == jobcenter.LaneExpress {
		pipeLane = pipeline.LaneExpress
	}

	for _, ep := range coords {
		ordID := manualID
		if ordID == "" {
			ordID = newJobID("ord")
		}
		err := o.store.Runtime.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
			if manualID != "" {
				return requireSingleRow(tx.ExecContext(wctx, `UPDATE acquisition_order SET stage='transfer',status='running',updated_at=?
                    WHERE id=? AND status='queued' AND active_lock_key=? AND trigger_ref_id=? AND work_id=?`, now, ordID, ep.ID, subID, workCtx.WorkID))
			}
			if e := requireSingleRow(tx.ExecContext(wctx, `
                INSERT OR IGNORE INTO acquisition_order (
                    id, work_id, canonical_episode_id, trigger_type, trigger_ref_id,
                    lane, stage, status, active_lock_key, created_at, updated_at
                ) VALUES (?, ?, ?, 'subscription', ?, ?, 'transfer', 'running', ?, ?, ?)
            `, ordID, workCtx.WorkID, ep.ID, subID, string(pipeLane), ep.ID, now, now)); e != nil {
				return e
			}
			if auth := playerguard.ScopeFrom(ctx); auth != nil {
				return requireSingleRow(tx.ExecContext(wctx, `INSERT INTO player_order_authorization(order_id,subscription_id,principal_id,revision,principal_generation,incarnation,protocol_binding) VALUES(?,?,?,?,?,?,?)`, ordID, subID, auth.Principal, auth.Revision, auth.PrincipalGeneration, auth.Incarnation, auth.ProtocolBinding))
			}
			return nil
		})
		if err != nil {
			continue
		}
		// Recheck inventory, airing and the exact live subscription after a search;
		// a held order is not permission to submit against an edited scope.
		if !o.eligibleMissingEpisode(ctx, subID, workCtx.WorkID, ep.ID) {
			o.finishOrder(context.Background(), ordID, ep.ID, "cancelled", "scope_changed", "订阅范围、播期或库存已变化，已停止转存")
			continue
		}
		orderIDs[ep.ID] = ordID
		t := deliveryEpisodeTarget(workCtx, mediaType, year, layout, ep)
		t.OrderID = ordID
		targets[ep.ID] = t
	}
	if len(targets) == 0 {
		return 0, nil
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
			if archivedStop || operationgate.Check(context.WithoutCancel(ctx)) != nil {
				o.finishOrder(context.Background(), ordID, epID, "cancelled", "subscription_archived", "订阅已归档，已停止自动转存")
				continue
			}
			o.finishOrder(context.Background(), ordID, epID, "waiting_resource", "no_deliverable_file", "本轮候选未命中目标集数")
		}
	}()

	if rootErr == nil {
		rootErr = rootPin.CheckIdentity()
	}
	if rootErr != nil {
		for ep, ord := range orderIDs {
			o.finishOrder(context.Background(), ord, ep, "waiting_user", "local_strm_conflict", "STRM 目录未核实，未提交转存，请检查媒体目录")
			reviewSet[ep] = true
		}
		return 0, rootErr
	}
	// Attempt up to 5 distinct candidate share links to skip expired shares while bounding 115 API usage.
	maxAttempts := 5
	if len(shareHits) < maxAttempts {
		maxAttempts = len(shareHits)
	}
	totalDelivered := 0
	var lastFailure error
	committedTransfers := map[string]bool{}

	for attempt := 0; attempt < maxAttempts && len(targets) > 0; attempt++ {
		if e := operationgate.Check(ctx); e != nil {
			archivedStop = true
			return totalDelivered, e
		}
		if !o.isSubscriptionActive(ctx, subID) {
			archivedStop = true
			o.log("INFO", "pipeline", fmt.Sprintf("《%s》订阅已归档，中止后续转存尝试", workCtx.Title))
			break
		}
		// Repeat the guard before every external attempt (including after a long
		// failed candidate). A removed target must not ride along in a shared pack.
		for id, target := range targets {
			if !o.eligibleMissingEpisode(ctx, subID, workCtx.WorkID, id) {
				o.finishOrder(context.Background(), target.OrderID, id, "cancelled", "scope_changed", "订阅范围、播期或库存已变化，已停止转存")
				delete(targets, id)
				delete(orderIDs, id)
			}
		}
		if len(targets) == 0 {
			break
		}
		hit := shareHits[attempt]
		if hit.SourceID != "" && !o.sourceStillAllowed(ctx, hit, workCtx.Title) {
			lastFailure = errors.New("来源已停用或变化，未提交转存")
			continue
		}
		if ranking != nil && !ranking.manual {
			o.sourceMu.Lock()
			guardErr := o.rateFence(ctx)
			if *o.sourceProtectionFailed {
				guardErr = errSourceProtection
			}
			o.sourceMu.Unlock()
			if guardErr != nil {
				return totalDelivered, guardErr
			}
		}
		transferID := newJobID("tr")
		var manual ManualSelection
		if len(selection) > 0 {
			manual = selection[0]
			if len(targets) != len(manual.Files) {
				return 0, errors.New("部分目标已变化，未提交转存")
			}
			transferID = manual.TransferID
		}
		episodes := make([]string, 0, len(targets))
		for id := range targets {
			episodes = append(episodes, id)
		}
		sort.Strings(episodes)
		idemKey := fmt.Sprintf("sub:%s:%s/episodes/%s", subID, resourceIDFor(workCtx.WorkID, hit.Link), resourceIDFor(workCtx.WorkID, strings.Join(episodes, "|")))

		var strmBuilder func(formalCloudPath string, file storage.RemoteFile) (string, error)
		if redirectBase != "" && len(signingKey) >= 32 {
			strmBuilder = func(formalCloudPath string, file storage.RemoteFile) (string, error) {
				pc := ""
				if file.ProviderMeta != nil {
					pc = strings.TrimSpace(file.ProviderMeta["pickcode"])
				}
				if pc == "" {
					return "", errors.New("未取得文件提取码，已暂停移动")
				}
				return proxy.BuildSTRMURL(redirectBase, formalCloudPath, pc, driveID, signingKey)
			}
		}

		acqMode := storage.AcquireShareReceive
		if !isPan115ShareLink(hit.Link, hit.LinkType) && isOfflineDownloadLink(hit.Link, hit.LinkType) {
			acqMode = storage.AcquireOfflineDownload
		}
		var requireExact func(context.Context) (bool, error)
		if acqMode == storage.AcquireShareReceive {
			requireExact = func(cbCtx context.Context) (bool, error) {
				var held bool
				// Whole shares can contain off-scope seasons of the same work.
				// A new subscription ID, inventory change or renamed episode ID
				// cannot erase the original unresolved external evidence.
				err := o.store.Core.ReadDB().QueryRowContext(cbCtx, `SELECT EXISTS(SELECT 1 FROM historical_episode_protection WHERE work_id=?)`, workCtx.WorkID).Scan(&held)
				return held, err
			}
		}
		// Persist per-episode receipt immediately, but defer claiming task
		// success until the executor has finished the root/cleanup fence.
		persisted := map[string]pipeline.DeliveredEpisode{}
		batchReq := pipeline.BatchExecutionRequest{SelectedFiles: manual.Files, ManualDecision: manual.Decision, StorageRoot: rootPin,
			StorageBindingValid: func() bool { return o.getDelivery() == deps },
			BeforeMove: func(c context.Context) error {
				if err := o.pendingVersionRestore(c); err != nil {
					return err
				}
				if e := operationgate.Check(c); e != nil {
					return e
				}
				if deps.AccountBinding == "" || manual.Inbox {
					return nil
				}
				return o.store.Runtime.Write(c, func(ctx context.Context, tx *sql.Tx) error {
					return requireSingleRow(tx.ExecContext(ctx, `UPDATE transfer_execution SET permit_json=json_set(permit_json,'$.phase','organize') WHERE id=? AND state='submitting'`, transferID))
				})
			},
			BeforeReceive: func(c context.Context) error {
				if err := o.pendingVersionRestore(c); err != nil {
					return err
				}
				if e := operationgate.Check(c); e != nil {
					return e
				}
				if hit.SourceID != "" && !o.sourceStillAllowed(c, hit, workCtx.Title) {
					return pipeline.ErrTargetScopeChanged
				}
				if ranking != nil && !ranking.manual {
					o.sourceMu.Lock()
					defer o.sourceMu.Unlock()
					if *o.sourceProtectionFailed {
						return errSourceProtection
					}
					if e := o.rateFence(c); e != nil {
						return e
					}
				}
				for _, t := range targets {
					if !o.eligibleMissingEpisode(c, subID, workCtx.WorkID, t.CanonicalEpisodeID) {
						return pipeline.ErrTargetScopeChanged
					}
				}
				return o.recordReceiveBoundary(c, transferID, deps.AccountBinding, hit.Link, workCtx.WorkID, targets, manual.Files)
			},
			TransferID:             transferID,
			IdempotencyKey:         idemKey,
			Lane:                   pipeLane,
			SourceOrigin:           hit.Source,
			Mode:                   acqMode,
			SourceURL:              hit.Link,
			AccessCode:             hit.Password,
			WorkCtx:                workCtx,
			Targets:                targets,
			RecycleDirPath:         recycleRoot,
			PlayBaseURL:            deps.PlayBaseURL,
			STRMURLBuilder:         strmBuilder,
			RequireExactShareFiles: requireExact,
			ValidateTarget: func(cbCtx context.Context, target pipeline.EpisodeOrderTarget) error {
				if err := o.pendingVersionRestore(cbCtx); err != nil {
					return err
				}
				if manual.Destination != nil {
					if len(coords) != 1 || target.CanonicalEpisodeID != coords[0].ID {
						return pipeline.ErrTargetScopeChanged
					}
					currentLayout, e := o.workLayout(cbCtx, workCtx, mediaType, category, year, cloudLibRoot, deps.Executor)
					if e != nil {
						return e
					}
					f, ok := manual.Files[target.CanonicalEpisodeID]
					if !ok {
						return pipeline.ErrTargetScopeChanged
					}
					actual, e := o.freezeManualDestination(deps, rootPin, deliveryEpisodeTarget(workCtx, mediaType, year, currentLayout, coords[0]), f, signingKey)
					if e != nil || actual != *manual.Destination {
						return strm.ErrRootChanged
					}
				}
				if e := operationgate.Check(cbCtx); e != nil {
					return e
				}
				if manual.Decision != nil && (target.CanonicalEpisodeID != manual.Decision.EpisodeID || manual.Decision.Validate == nil || manual.Decision.Validate(cbCtx) != nil) {
					return pipeline.ErrTargetScopeChanged
				}
				if !o.eligibleMissingEpisode(cbCtx, subID, workCtx.WorkID, target.CanonicalEpisodeID) {
					return fmt.Errorf("订阅范围、播期或库存已变化")
				}
				var locked bool
				err := o.store.Runtime.ReadDB().QueryRowContext(cbCtx, `SELECT EXISTS(SELECT 1 FROM acquisition_order WHERE id=? AND work_id=? AND trigger_ref_id=? AND canonical_episode_id=? AND active_lock_key=canonical_episode_id AND status='running')`, target.OrderID, workCtx.WorkID, subID, target.CanonicalEpisodeID).Scan(&locked)
				if err != nil || !locked {
					return fmt.Errorf("获取任务状态已变化")
				}
				return nil
			},

			OnEpisodeDelivered: func(cbCtx context.Context, del pipeline.DeliveredEpisode) error {
				if err := o.persistDeliveredAsset(context.WithoutCancel(cbCtx), workCtx.WorkID, transferID, deps.AccountBinding, del, manual.ReceiptGuard); err != nil {
					slog.Warn("failed to persist delivered media_asset", "episode", del.CanonicalEpisodeID, "error", err)
					return err
				}
				persisted[del.CanonicalEpisodeID] = del
				return nil
			},
		}

		o.log("INFO", "transfer", fmt.Sprintf("《%s》开始自动转存（候选 %d/%d，待补 %d 集）", workCtx.Title, attempt+1, maxAttempts, len(targets)))
		if manual.Inbox {
			batchReq.Mode = storage.AcquireLocalAdopt
			batchReq.IdempotencyKey = "inbox:" + resourceIDFor(manual.Binding, manual.Link)
			batchReq.SourceURL = ""
		}
		if !manual.Inbox {
			dead, e := resourcehealth.IsDead(ctx, o.store.Runtime.ReadDB(), hit.Link, workCtx.WorkID)
			if e != nil {
				return totalDelivered, errors.New("无法核对链接失效记录，未提交转存")
			}
			if dead {
				lastFailure = errors.New("分享链接已失效，未提交转存")
				continue
			}
		}
		if ranking != nil {
			ranking.record(workCtx.WorkID, hit)
		}
		if e := operationgate.Check(ctx); e != nil {
			archivedStop = true
			return totalDelivered, e
		}
		batchRes, err := deps.Executor.ExecuteBatch(ctx, batchReq)
		// The plan keeps its descriptor through the handoff from the executor
		// to runtime settlement, so a mount change here cannot claim success.
		rootErr := rootPin.CheckIdentity()
		if rootErr == nil && o.getDelivery() != deps {
			rootErr = strm.ErrRootChanged
		}
		if rootErr != nil {
			err = errors.Join(err, rootErr)
			switch batchRes.TransferState {
			case pipeline.TransferReady, pipeline.TransferCleaned, pipeline.TransferPolling:
				batchRes.TransferState = pipeline.TransferUnknownRemote
				if e := NewSQLiteIntentStore(o.store).MarkTransferState(context.WithoutCancel(ctx), transferID, pipeline.TransferUnknownRemote, rootErr.Error()); e != nil {
					err = errors.Join(err, e)
				}
			}
		}
		// A local adopt owns no disposable temporary directory. Settle its
		// successful ready state only after the immutable delivery receipt
		// and exact original leaf/order are proven; never run cloud cleanup.
		if manual.Inbox && err == nil && batchRes.TransferState == pipeline.TransferReady && len(persisted) == 1 {
			ledger := NewSQLiteIntentStore(o.store)
			for _, del := range persisted {
				err = ledger.closeLocalAdopt(ctx, transferID, deps.Executor.InboxPath(), deps.AccountBinding, manual.Files[del.CanonicalEpisodeID], del)
			}
			if err == nil {
				err = rootPin.CheckIdentity()
			}
			if err == nil && o.getDelivery() != deps {
				err = strm.ErrRootChanged
			}
			if err != nil {
				batchRes.TransferState = pipeline.TransferUnknownRemote
				if e := ledger.MarkTransferState(context.WithoutCancel(ctx), transferID, pipeline.TransferUnknownRemote, "人工入库终态未核实"); e != nil {
					err = errors.Join(err, e)
				}
			} else {
				batchRes.TransferState = pipeline.TransferCleaned
			}
		}

		if errors.Is(err, strm.ErrRootChanged) {
			// A historical receipt committed before a later root loss must
			// survive, but it is not proof of a live mounted inventory.
			committedTransfers[transferID] = true
			for tr := range committedTransfers {
				if e := o.unverifyDeliveryRoot(ctx, workCtx.WorkID, tr, deps.AccountBinding); e != nil {
					slog.Error("failed to mark root-lost asset unverified", "transfer", tr, "error", e)
					err = errors.Join(err, e)
				}
			}
			totalDelivered = 0
		} else if !(manual.Inbox && err != nil && batchRes.TransferState == pipeline.TransferUnknownRemote) {
			// Non-root partial errors still settle the episodes whose real
			// receipt committed, preserving existing partial delivery behavior.
			for _, del := range persisted {
				committedTransfers[transferID] = true
				deliveredSet[del.CanonicalEpisodeID] = true
				delete(targets, del.CanonicalEpisodeID)
				o.finishOrder(ctx, del.OrderID, del.CanonicalEpisodeID, "succeeded", "", "已自动转存并写入 STRM")
				totalDelivered++
			}
		}
		if err == nil && batchRes.TransferState == pipeline.TransferCleaned && len(batchRes.Delivered) == 0 {
			lastFailure = fmt.Errorf("转存文件未匹配目标分集")
		}
		if batchRes.TransferState == pipeline.TransferPolling {
			err = pipeline.ErrUnknownRemotePending
		}
		if err != nil {
			lastFailure = fmt.Errorf("转存未完成，请查看获取记录")
			slog.Warn("auto-chase transfer attempt failed", "work", workCtx.Title, "attempt", attempt+1, "error", err)
			o.log("WARNING", "transfer", fmt.Sprintf("《%s》转存失败：%v", workCtx.Title, err))
			if errors.Is(err, pipeline.ErrUnknownRemotePending) || batchRes.TransferState == pipeline.TransferUnknownRemote {
				for epID, ordID := range orderIDs {
					if deliveredSet[epID] {
						continue
					}
					lastFailure = fmt.Errorf("转存结果未确认，已暂停重复下载")
					reviewSet[epID] = true
					o.finishOrder(context.Background(), ordID, epID, "waiting_user", "unknown_remote", "远端转存状态未知，已阻止重复提交，请人工核验")
				}
				break
			}
			if errors.Is(err, operationgate.ErrRevoked) || operationgate.Check(ctx) != nil {
				archivedStop = true
				return totalDelivered, operationgate.ErrRevoked
			}
			if errors.Is(err, strm.ErrDestinationConflict) {
				// The local preflight failed before starting a transfer (or the
				// provider confirmed no receive was sent). Do not fan out to other
				// candidates. A late collision is handled by unknown_remote above.
				lastFailure = strm.ErrDestinationConflict
				for ep, ord := range orderIDs {
					if !deliveredSet[ep] {
						o.finishOrder(context.Background(), ord, ep, "waiting_user", "local_strm_conflict", "STRM 目标已有文件或目录未核实，未提交转存，请检查媒体目录")
						reviewSet[ep] = true
					}
				}
				break
			}
			if errors.Is(err, pan115.ErrSharePreflight) {
				lastFailure = pan115.ErrSharePreflight
				for ep, ord := range orderIDs {
					if !deliveredSet[ep] {
						o.finishOrder(context.Background(), ord, ep, "waiting_resource", "share_preflight", "分享预检未完成，未提交转存，可稍后重试")
						reviewSet[ep] = true
					}
				}
				break
			}
			if errors.Is(err, pipeline.ErrTargetScopeChanged) {
				// No remote submission occurred. Stop the complete batch rather than
				// resending a different target set under the old intent.
				lastFailure = fmt.Errorf("订阅范围、播期或库存已变化，已停止本轮转存")
				for epID, ordID := range orderIDs {
					if !o.eligibleMissingEpisode(ctx, subID, workCtx.WorkID, epID) {
						o.finishOrder(context.Background(), ordID, epID, "cancelled", "scope_changed", "订阅范围、播期或库存已变化，已停止转存")
						delete(orderIDs, epID)
						delete(targets, epID)
					}
				}
				return totalDelivered, lastFailure
			}

			if errors.Is(err, storage.ErrShareSelectionUnproven) {
				// No receive has been sent. Don't scan another share in this run.
				lastFailure = storage.ErrShareSelectionUnproven
				for epID, ordID := range orderIDs {
					if !deliveredSet[epID] && !reviewSet[epID] {
						o.finishOrder(context.Background(), ordID, epID, "waiting_resource", "historical_share_unproven", "无法确定分享中仅包含可安全转存的文件，未提交")
						reviewSet[epID] = true
					}
				}
				break
			}
			if errors.Is(err, pipeline.ErrTransferIdempotentConflict) {
				// Already submitting/polling/completed for this share link; skip without double-submitting.
				continue
			}
			if errors.Is(err, pan115.ErrCircuitOpen) || errors.Is(err, pan115.ErrRiskControl) || errors.Is(err, pan115.ErrAuthExpired) {
				break
			}
			// A bad access code is not a dead share. Never poison other accounts
			// or corrected credentials, and do not fan out an uncertain outcome.
			if errors.Is(err, pan115.ErrShareExpired) {
				if e := o.store.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
					return resourcehealth.MarkDead(c, tx, hit.Link, "share_invalid")
				}); e != nil {
					return totalDelivered, errors.New("无法保存失效记录，已停止后续尝试")
				}
			}
			continue
		}
	}

	if totalDelivered > 0 {
		o.log("INFO", "pipeline", fmt.Sprintf("《%s》自动追更完成：新入库 %d 集并已生成 STRM", workCtx.Title, totalDelivered))
	}
	if len(targets) > 0 {
		return totalDelivered, lastFailure
	}
	return totalDelivered, nil
}

func isPan115ShareLink(link, linkType string) bool {
	lt := strings.ToLower(strings.TrimSpace(linkType))
	if lt == "pan115_share" || lt == "115" {
		return true
	}
	lower := strings.ToLower(link)
	return strings.Contains(lower, "115.com/s/") || strings.Contains(lower, "115cdn.com/s/") || strings.Contains(lower, "anxia.com/s/") || strings.HasPrefix(lower, "code115://")
}

func isOfflineDownloadLink(link, linkType string) bool {
	lt := strings.ToLower(strings.TrimSpace(linkType))
	if lt == "magnet" || lt == "ed2k" {
		return true
	}
	lower := strings.ToLower(strings.TrimSpace(link))
	return strings.HasPrefix(lower, "magnet:?") || strings.HasPrefix(lower, "ed2k://")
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

type workLayout struct {
	dir       string
	localTMDB int
	seasons   map[int]string
}

var seasonFolder = regexp.MustCompile(`(?i)^season ([0-9]+)$`)
var folderMarker = regexp.MustCompile(`(?:\{tmdb-([0-9]+)\}|\[tmdbid=([0-9]+)\])$`)

// Every active asset must agree on the destination. Never choose a random
// latest row, or allow an imported relative STRM to become a 115 directory.
func (o *Orchestrator) workLayout(ctx context.Context, w identity.WorkContext, mediaType, category string, year int, root string, exec *pipeline.Executor) (workLayout, error) {
	out := workLayout{seasons: make(map[int]string)}
	conflict := errors.New("媒体路径不一致，请核对原目录后重试")
	rows, err := o.store.Core.ReadDB().QueryContext(ctx, `SELECT remote_path,strm_path FROM media_asset WHERE work_id=? AND status='active'`, w.WorkID)
	if err != nil {
		return out, err
	}
	defer rows.Close()
	for rows.Next() {
		var remote, local string
		if err := rows.Scan(&remote, &local); err != nil {
			return out, err
		}
		binding, err := exec.LocalBinding(remote, local, w.PrimaryTMDBID)
		if err != nil {
			return out, conflict
		}
		dir := path.Dir(remote)
		if mediaType != "movie" {
			if m := seasonFolder.FindStringSubmatch(path.Base(dir)); m != nil {
				sn, err := strconv.Atoi(m[1])
				if err != nil || (out.seasons[sn] != "" && out.seasons[sn] != m[0]) {
					return out, conflict
				}
				out.seasons[sn] = m[0]
				dir = path.Dir(dir)
			}
		}
		if dir == path.Clean(root) || !strings.HasPrefix(dir, strings.TrimSuffix(path.Clean(root), "/")+"/") {
			return out, conflict
		}
		if m := folderMarker.FindStringSubmatch(path.Base(dir)); m != nil && m[1]+m[2] != strconv.Itoa(w.PrimaryTMDBID) {
			return out, conflict
		}
		if out.dir != "" && (out.dir != dir || out.localTMDB != binding) {
			return out, conflict
		}
		out.dir, out.localTMDB = dir, binding
	}
	if err := rows.Err(); err != nil {
		return out, err
	}
	if out.dir != "" {
		return out, nil
	}
	switch category {
	case "电影", "动漫", "综艺", "剧集":
	default:
		category = "剧集"
		if mediaType == "movie" {
			category = "电影"
		}
	}
	folder := sanitizePathPart(w.Title)
	if year > 0 {
		folder = fmt.Sprintf("%s (%d)", folder, year)
	}
	if w.PrimaryTMDBID > 0 {
		folder = fmt.Sprintf("%s {tmdb-%d}", folder, w.PrimaryTMDBID)
	}
	out.dir = path.Join(root, category, folder)
	return out, nil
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

func (o *Orchestrator) finishOrder(ctx context.Context, orderID, epID, status, failCode, summary string) {
	now := time.Now().UTC().Format(time.RFC3339Nano)
	stage := "deliver"
	var lock any
	if status == "waiting_user" {
		stage = "transfer"
		lock = epID
	}
	reason := summary
	if status == "succeeded" {
		reason = ""
	}
	err := o.store.Runtime.Write(context.WithoutCancel(ctx), func(ctx context.Context, tx *sql.Tx) error {
		if err := requireSingleRow(tx.ExecContext(ctx, `UPDATE acquisition_order SET status=?,stage=?,active_lock_key=?,failure_code=?,failure_reason=?,updated_at=? WHERE id=? AND status='running'`, status, stage, lock, failCode, reason, now, orderID)); err != nil {
			return err
		}
		_, err := tx.ExecContext(ctx, `INSERT INTO order_event(order_id,canonical_episode_id,stage,event_type,summary,created_at) VALUES(?,?,?,?,?,?)`, orderID, epID, stage, status, summary, now)
		return err
	})
	if err != nil {
		slog.Error("settle order", "id", orderID, "error", err)
	}
}

// Re-read live local facts before an external submission; this is intentionally
// fail-closed. Never inspect remote files in order to determine eligibility.
func (o *Orchestrator) eligibleMissingEpisode(ctx context.Context, subID, workID, episodeID string) bool {
	var ok bool
	err := o.store.Core.ReadDB().QueryRowContext(ctx, `
 SELECT EXISTS(SELECT 1 FROM media_episode e JOIN subscription s ON s.work_id=e.work_id AND s.status='active'
 JOIN media_work w ON w.id=e.work_id
 WHERE s.id=? AND e.id=? AND e.work_id=? AND (w.media_type='movie' OR (`+pipeline.MatchesScopeSQL+`))
 AND `+pipeline.EligibleAirDateSQL+` AND NOT `+pipeline.HistoricalHoldSQL+`
 AND NOT EXISTS(SELECT 1 FROM media_asset a WHERE a.work_id=e.work_id AND a.episode_id=e.id AND a.status IN ('active','unverified')))
 `, subID, episodeID, workID, pipeline.SubscriptionToday()).Scan(&ok)
	return err == nil && ok
}

func (o *Orchestrator) pendingVersionRestore(ctx context.Context) error {
	if o.store == nil || o.store.Core == nil {
		return errors.New("无法核实本地恢复操作")
	}
	var busy bool
	if e := o.store.Core.ReadDB().QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM asset_restore_operation WHERE state IN('executing','review')) OR EXISTS(SELECT 1 FROM strm_quarantine WHERE state IN('moving','restoring','review'))").Scan(&busy); e != nil {
		return e
	}
	if busy {
		return errors.New("媒体恢复或隔离操作尚未核实，暂停新交付")
	}
	return nil
}
