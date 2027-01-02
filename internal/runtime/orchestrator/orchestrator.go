package orchestrator

import (
	"automedia/internal/adapter/operationgate"
	"automedia/internal/runtime/playerguard"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"sync"
	"time"

	"automedia/internal/adapter/pansou"
	"automedia/internal/identity"
	"automedia/internal/pipeline"
	"automedia/internal/resourcehealth"
	"automedia/internal/runtime/airing"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/logbuf"
	"automedia/internal/storage/db"
)

// Config controls the background scheduler and shadow-safety boundary.
type Config struct {
	Interval   time.Duration
	ShadowMode bool
}

// ReconcileSummary captures the outcome of one subscription reconciliation run.
type ReconcileSummary struct {
	PlayerAuthorization *playerguard.Scope `json:"playerAuthorization,omitempty"`
	SourceResults       []sourceRead       `json:"source_results,omitempty"`
	CandidateAttempts   []candidateAttempt `json:"candidate_attempts,omitempty"`
	JobID               string             `json:"job_id"`
	SubscriptionID      string             `json:"subscription_id"`
	WorkID              string             `json:"work_id"`
	WorkTitle           string             `json:"work_title"`
	Source              string             `json:"source,omitempty"`
	PresentEpisodes     int                `json:"present_episodes"`
	PlannedOrders       int                `json:"planned_orders"`
	PanSouHits          int                `json:"pansou_hits"`
	MatchedHits         int                `json:"matched_hits"`
	DeadHits            int                `json:"dead_hits,omitempty"`
	BlockedHits         int                `json:"blocked_hits,omitempty"`
	DeliveredCount      int                `json:"delivered_count,omitempty"`
	SampleHits          []string           `json:"sample_hits,omitempty"`
	ShadowMode          bool               `json:"shadow_mode"`
	CompletedAt         string             `json:"completed_at"`
}

// Orchestrator connects Core 1 (identity), Core 2 (reconciler + coalescer + executor),
// and Core 3 (DualStore + JobCenter + SSE) into a live background execution loop.
type Orchestrator struct {
	store    *db.DualStore
	jc       *jobcenter.Center
	pansou   *pansou.Client
	events   pipeline.EventPublisher
	logs     *logbuf.Buffer
	cfg      Config
	delivery DeliveryDeps

	mu                     sync.Mutex
	stopCh                 chan struct{}
	doneCh                 chan struct{}
	started                bool
	inventoryRunner        InventoryRunner
	airingPlanner          func(context.Context) (*jobcenter.Job, error)
	telegramPlanner        func(context.Context) (*jobcenter.Job, error)
	telegramCatalog        telegramCatalog
	sourceMu               *sync.Mutex
	sourceProtectionFailed *bool
}

func New(
	store *db.DualStore,
	jc *jobcenter.Center,
	ps *pansou.Client,
	events pipeline.EventPublisher,
	cfg Config,
) *Orchestrator {
	if cfg.Interval <= 0 {
		cfg.Interval = 15 * time.Minute
	}
	scope := &db.SourceRequestScope{}
	if store != nil {
		scope = store.SourceRequests()
	}
	return &Orchestrator{
		sourceMu: &scope.Mu, sourceProtectionFailed: &scope.Failed,
		store:  store,
		jc:     jc,
		pansou: ps,
		events: events,
		cfg:    cfg,
		stopCh: make(chan struct{}),
		doneCh: make(chan struct{}),
	}
}

// SetLogBuffer attaches a structured log ring buffer for runtime observability.
func (o *Orchestrator) SetLogBuffer(b *logbuf.Buffer) {
	o.mu.Lock()
	o.logs = b
	o.mu.Unlock()
}

// IsShadowMode reports whether destructive 115/STRM/metadata mutations are disabled.
func (o *Orchestrator) IsShadowMode() bool {
	return o.cfg.ShadowMode
}

// JobCenterStats returns live lane utilization from the underlying JobCenter.
func (o *Orchestrator) JobCenterStats() (jobcenter.CenterStats, bool) {
	if o == nil || o.jc == nil {
		return jobcenter.CenterStats{}, false
	}
	return o.jc.Stats(), true
}

func (o *Orchestrator) log(level, category, message string) {
	o.mu.Lock()
	b := o.logs
	o.mu.Unlock()
	if b != nil {
		b.Add(level, category, message)
	}
}

// RecoverInterrupted is called at boot, before any jobs are admitted. In-memory
// jobs cannot be resumed. Preserve ambiguous transfers for explicit inspection.
func (o *Orchestrator) RecoverInterrupted(ctx context.Context) error {
	now := time.Now().UTC().Format(time.RFC3339Nano)
	return o.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		statements := []string{
			`UPDATE transfer_execution SET state='unknown_remote',error_code='interrupted',updated_at=? WHERE state IN ('submitting','polling')`,
			`UPDATE acquisition_order SET status='waiting_user',failure_code='unknown_remote',failure_reason='上次转存中断，请核对原目录',updated_at=?
             WHERE trigger_type='subscription' AND status IN ('running','queued') AND EXISTS(
               SELECT 1 FROM order_transfer_link l JOIN transfer_execution t ON t.id=l.transfer_id
               WHERE l.order_id=acquisition_order.id AND t.state IN ('unknown_remote','polling','ready'))`,
			`UPDATE acquisition_order SET status='failed',active_lock_key=NULL,failure_code='interrupted',
            failure_reason='上次任务已中断，请核对后重试',updated_at=? WHERE trigger_type='subscription' AND status IN ('queued','running')`,
			`UPDATE job_run SET status='failed',last_error='服务重启，原任务已中断',updated_at=?
             WHERE job_kind IN ('subscription_reconcile','telegram_sync','telegram_index_recent','pack_scan','temp_import_run','strm_generate_apply','metadata_rebuild','library_scrape','pack_delivery','confirm_file','asset_inventory_scan','library_scan','strm_generate_preview','resource_refresh','resource_refresh_item','temp_import_group_action','episode_identity_sync') AND status IN ('queued','running')`,
		}
		for _, q := range statements {
			if _, err := tx.ExecContext(ctx, q, now); err != nil {
				return err
			}
		}
		return recoverRefreshBatches(ctx, tx, now)
	})
}

func (o *Orchestrator) SetAiringPlanner(plan func(context.Context) (*jobcenter.Job, error)) {
	o.mu.Lock()
	defer o.mu.Unlock()
	o.airingPlanner = plan
}

func (o *Orchestrator) enqueueAiring(ctx context.Context) error {
	o.mu.Lock()
	plan := o.airingPlanner
	o.mu.Unlock()
	if o.cfg.ShadowMode || plan == nil || o.jc == nil {
		return nil
	}
	job, e := plan(ctx)
	if e != nil || job == nil {
		return e
	}
	return o.jc.Submit(*job)
}

// SetTelegramPlanner shares the existing sweep clock and unattended lane.
func (o *Orchestrator) SetTelegramPlanner(plan func(context.Context) (*jobcenter.Job, error)) {
	o.mu.Lock()
	defer o.mu.Unlock()
	o.telegramPlanner = plan
}

func (o *Orchestrator) enqueueTelegram(ctx context.Context) error {
	o.mu.Lock()
	plan := o.telegramPlanner
	o.mu.Unlock()
	if o.cfg.ShadowMode || plan == nil || o.jc == nil {
		return nil
	}
	job, err := plan(ctx)
	if err != nil || job == nil {
		return err
	}
	return o.jc.Submit(*job)
}

// Start launches the periodic unattended subscription sweep loop.
func (o *Orchestrator) Start() {
	o.mu.Lock()
	if o.started {
		o.mu.Unlock()
		return
	}
	o.started = true
	o.mu.Unlock()

	go func() {
		defer close(o.doneCh)
		ticker := time.NewTicker(o.cfg.Interval)
		defer ticker.Stop()
		// Align calendar jobs with the same wall-clock minute shown by the UI.
		timer := time.NewTimer(time.Until(time.Now().Truncate(time.Minute).Add(time.Minute)))
		defer timer.Stop()

		for {
			select {
			case <-o.stopCh:
				return
			case <-timer.C:
				now := time.Now()
				ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
				if err := o.runSchedules(ctx, now); err != nil {
					slog.Warn("calendar scheduling failed", "error", err)
				}
				cancel()
				timer.Reset(time.Until(time.Now().Truncate(time.Minute).Add(time.Minute)))
			case <-ticker.C:
				ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
				if err := o.enqueueAiring(ctx); err != nil {
					slog.Warn("airing observation scheduling failed", "error", err)
				}
				if err := o.enqueueTelegram(ctx); err != nil {
					slog.Warn("telegram scheduling failed", "error", err)
				}
				cancel()
			}
		}
	}()
}

// Stop terminates the periodic sweep loop gracefully.
func (o *Orchestrator) Stop(ctx context.Context) error {
	o.mu.Lock()
	if !o.started {
		o.mu.Unlock()
		return nil
	}
	select {
	case <-o.stopCh:
	default:
		close(o.stopCh)
	}
	o.mu.Unlock()

	select {
	case <-o.doneCh:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func newJobID(prefix string) string {
	b := make([]byte, 6)
	_, _ = rand.Read(b)
	return prefix + "_" + hex.EncodeToString(b)
}

// EnqueueReconcile persists a job_run in runtime.db and schedules it on the requested lane.
func (o *Orchestrator) EnqueueReconcile(ctx context.Context, subID string, lane jobcenter.Lane, triggerSource string) (string, error) {
	return o.enqueue(ctx, subID, lane, triggerSource, orderScope{})
}

type orderScope struct {
	playerAuth       *playerguard.Scope // immutable at enqueue; never recaptured to renew authorization
	scheduledRefresh bool
	id, episode      string
	selected         *pansou.ResourceHit
	episodes         map[string]bool // immutable selected gap-prewarm targets; nil means ordinary reconcile
}

// EnqueueOrder preserves the original reservation, target and selected source through execution.
func (o *Orchestrator) EnqueueOrder(ctx context.Context, subID, orderID, episode, source string, lane jobcenter.Lane) (string, error) {
	scope := orderScope{id: orderID, episode: episode}
	submit := func() (string, error) {
		if _, e := playerguard.Capture(ctx, o.store.Core, subID); e != nil {
			return "", e
		}
		if o.cfg.ShadowMode || !o.isSubscriptionActive(ctx, subID) || o.getDelivery().Executor == nil {
			return "", fmt.Errorf("订阅未启用或转存服务未就绪")
		}
		var work, id string
		err := o.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT work_id,selected_resource_id FROM acquisition_order
            WHERE id=? AND trigger_ref_id=? AND canonical_episode_id=? AND active_lock_key=canonical_episode_id AND status='queued'`, orderID, subID, episode).Scan(&work, &id)
		if err != nil {
			return "", fmt.Errorf("任务状态已变化，请刷新")
		}
		if id != "" {
			var h pansou.ResourceHit
			err := o.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT title,share_url,access_code,source_name,link_type
                FROM discovered_resource WHERE id=? AND work_id=? AND blocked=0 AND `+resourcehealth.StateExpr+`!='permanent_invalid'`, id, work).Scan(&h.Title, &h.Link, &h.Password, &h.Source, &h.LinkType)
			if err != nil || !isPan115ShareLink(h.Link, h.LinkType) {
				return "", fmt.Errorf("所选资源不可用，请重新选源")
			}
			scope.selected = &h
		}
		return o.enqueue(ctx, subID, lane, source, scope)
	}
	job, err := submit()
	if err != nil {
		if errors.Is(err, operationgate.ErrRevoked) {
			o.releaseRevokedPlayerOrder(orderID, subID, "failed", err.Error())
		} else {
			o.releaseQueuedOrder(orderID, "failed", err.Error())
		}
	}
	return job, err
}

func (o *Orchestrator) releaseQueuedOrder(id, status, reason string) {
	o.releaseQueuedOrderWithPlayerProof(id, status, reason, "")
}

// Missing old order-generation evidence must not turn a known player-owned
// subscription transfer into an unprotected retry. Require live unmanaged
// player origin plus an exact subscription trigger reference; never infer
// provenance from an order text/title or change ordinary management orders.
func (o *Orchestrator) releaseRevokedPlayerOrder(id, subID, status, reason string) {
	if id == "" {
		return
	}
	var owned bool
	e := o.store.Core.ReadDB().QueryRow(`SELECT EXISTS(SELECT 1 FROM player_subscription_origin WHERE subscription_id=? AND managed=0)`, subID).Scan(&owned)
	if e != nil {
		slog.Warn("stale player order ownership unavailable; retaining existing order")
		return
	}
	proof := ""
	if owned {
		proof = subID
	}
	o.releaseQueuedOrderWithPlayerProof(id, status, reason, proof)
}
func (o *Orchestrator) releaseQueuedOrderWithPlayerProof(id, status, reason, provenPlayer string) {
	if id == "" {
		return
	}
	err := o.store.Runtime.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
		now := time.Now().UTC().Format(time.RFC3339Nano)
		// A stale player order may contain an already accepted/uncertain
		// receive. Never turn that protection into a failed unlocked retry
		// merely because an operator tried to requeue an old declaration.
		if _, e := tx.ExecContext(ctx, `UPDATE acquisition_order SET status='waiting_user',failure_code='unknown_remote',failure_reason='远端状态未确认，旧播放器授权已失效',updated_at=?
           WHERE id=? AND status='queued' AND (EXISTS(SELECT 1 FROM player_order_authorization p WHERE p.order_id=acquisition_order.id) OR (?<>'' AND trigger_type='subscription' AND trigger_ref_id=?))
           AND (failure_code='unknown_remote' OR EXISTS(SELECT 1 FROM order_transfer_link l JOIN transfer_execution t ON t.id=l.transfer_id WHERE l.order_id=acquisition_order.id AND t.state IN ('submitting','polling','ready','unknown_remote')))`, now, id, provenPlayer, provenPlayer); e != nil {
			return e
		}
		_, err := tx.ExecContext(ctx, `UPDATE acquisition_order SET status=?,active_lock_key=NULL,failure_reason=?,updated_at=? WHERE id=? AND status='queued'`, status, reason, now, id)
		return err
	})
	if err != nil {
		slog.Error("release queued order", "error", err)
	}
}

func (o *Orchestrator) enqueue(ctx context.Context, subID string, lane jobcenter.Lane, triggerSource string, scope orderScope) (string, error) {
	if o.store == nil || o.jc == nil {
		return "", fmt.Errorf("orchestrator not initialized")
	}
	auth, authErr := o.capturePlayerJobScope(ctx, subID, scope.id)
	if authErr != nil {
		return "", authErr
	}
	scope.playerAuth = auth
	jobID := newJobID("job")
	now := time.Now().UTC().Format(time.RFC3339Nano)
	payloadBytes, _ := json.Marshal(map[string]any{
		"subscription_id":     subID,
		"order_id":            scope.id,
		"source":              triggerSource,
		"playerAuthorization": scope.playerAuth,
		"shadow_mode":         o.cfg.ShadowMode,
	})

	if err := o.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `
			INSERT INTO job_run (id, lane, job_kind, dedupe_key, payload_json, status, priority, created_at, updated_at)
			VALUES (?, ?, 'subscription_reconcile', ?, ?, 'queued', ?, ?, ?)
		`, jobID, string(lane), "reconcile:"+subID, string(payloadBytes), priorityForLane(lane), now, now)
		return err
	}); err != nil {
		return "", err
	}

	err := o.jc.Submit(jobcenter.Job{
		ID:   jobID,
		Lane: lane,
		Kind: "subscription_reconcile",
		Run: func(runCtx context.Context) error {
			return o.runReconcile(runCtx, jobID, subID, lane, triggerSource, scope)
		},
	})
	if err != nil {
		_ = o.markJobStatus(context.Background(), jobID, "failed", err.Error(), nil)
		return jobID, err
	}
	return jobID, nil
}

// EnqueueLibraryScan persists and runs a lightweight core.db asset audit job.
func (o *Orchestrator) EnqueueLibraryScan(ctx context.Context, triggerSource string) (string, error) {
	return o.enqueueInventory(ctx, "", "library_scan", triggerSource, "")
}

// EnqueuePreviewOp runs a shadow-safe read-only preview operation (e.g. temp_organize_preview, strm_generate_preview).
func (o *Orchestrator) EnqueuePreviewOp(ctx context.Context, opKind, summaryText, triggerSource string) (string, error) {
	if opKind == "strm_generate_preview" {
		return o.enqueueInventory(ctx, "", opKind, triggerSource, "")
	}
	if o.store == nil || o.jc == nil {
		return "", fmt.Errorf("orchestrator not initialized")
	}
	jobID := newJobID("op")
	now := time.Now().UTC().Format(time.RFC3339)
	payloadBytes, _ := json.Marshal(map[string]any{
		"source":      triggerSource,
		"shadow_mode": o.cfg.ShadowMode,
		"summary":     summaryText,
	})
	if err := o.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `
			INSERT INTO job_run (id, lane, job_kind, dedupe_key, payload_json, status, priority, created_at, updated_at)
			VALUES (?, 'express', ?, ?, ?, 'queued', 30, ?, ?)
		`, jobID, opKind, opKind, string(payloadBytes), now, now)
		return err
	}); err != nil {
		return "", err
	}
	err := o.jc.Submit(jobcenter.Job{
		ID:   jobID,
		Lane: jobcenter.LaneExpress,
		Kind: opKind,
		Run: func(runCtx context.Context) error {
			_ = o.markJobStatus(runCtx, jobID, "running", "", nil)
			var works, assets int
			_ = o.store.Core.ReadDB().QueryRowContext(runCtx, `SELECT COUNT(*) FROM media_work`).Scan(&works)
			_ = o.store.Core.ReadDB().QueryRowContext(runCtx, `SELECT COUNT(*) FROM media_asset WHERE status = 'active'`).Scan(&assets)
			msg := fmt.Sprintf("%s（%d 部作品 · %d 条活跃资产 · 只读预演）", summaryText, works, assets)
			summary := map[string]any{
				"source":       triggerSource,
				"works":        works,
				"assets":       assets,
				"summary":      msg,
				"shadow_mode":  o.cfg.ShadowMode,
				"completed_at": time.Now().UTC().Format(time.RFC3339),
			}
			o.log("INFO", "operations", msg)
			_ = o.markJobStatus(runCtx, jobID, "succeeded", "", summary)
			return nil
		},
	})
	if err != nil {
		_ = o.markJobStatus(context.Background(), jobID, "failed", err.Error(), nil)
		return jobID, err
	}
	return jobID, nil
}

// EnqueueSweepAll schedules unattended reconciliations for all active subscriptions.
func (o *Orchestrator) EnqueueSweepAll(ctx context.Context) (int, error) {
	_, cnt, err := o.EnqueueSweepAllWithSource(ctx, "scheduled")
	return cnt, err
}

// EnqueueSweepAllWithSource schedules reconciliations for active subscriptions with an explicit trigger source.
func (o *Orchestrator) EnqueueSweepAllWithSource(ctx context.Context, triggerSource string) (string, int, error) {
	rows, err := o.store.Core.ReadDB().QueryContext(ctx, `SELECT id FROM subscription WHERE status = 'active' ORDER BY created_at DESC`)
	if err != nil {
		return "", 0, err
	}
	defer rows.Close()
	subIDs := make([]string, 0)
	for rows.Next() {
		var id string
		if rows.Scan(&id) == nil && id != "" {
			subIDs = append(subIDs, id)
		}
	}
	count := 0
	var firstJobID string
	for _, id := range subIDs {
		if jid, err := o.EnqueueReconcile(ctx, id, jobcenter.LaneUnattended, triggerSource); err == nil {
			if firstJobID == "" {
				firstJobID = jid
			}
			count++
		}
	}
	o.log("INFO", "operations", fmt.Sprintf("已排入 %d 个活跃订阅对账作业（来源：%s）", count, triggerSource))
	return firstJobID, count, nil
}

func (o *Orchestrator) runReconcile(ctx context.Context, jobID, subID string, lane jobcenter.Lane, triggerSource string, scope orderScope) error {
	releaseReason := "暂未找到可用资源"
	defer func() { o.releaseQueuedOrder(scope.id, "waiting_resource", releaseReason) }()
	_ = o.markJobStatus(ctx, jobID, "running", "", nil)

	if triggerSource == "scheduled" || scope.scheduledRefresh {
		key := "subscription.reconcile"
		if scope.scheduledRefresh {
			key = "resource.refresh"
		}
		v, err := o.schedule(ctx, key)
		if err != nil || !v.Enabled {
			_ = o.markJobStatus(ctx, jobID, "cancelled", "定时已停用或配置不可用", nil)
			return err
		}
	}
	var workID, title, originalTitle, mediaType, subStatus, qualityPolicyJSON, sourcePolicyJSON string
	var tmdbID int
	var year, seasonNum sql.NullInt64
	err := o.store.Core.ReadDB().QueryRowContext(ctx, `
		SELECT s.work_id, w.title, COALESCE(w.original_title, ''), w.media_type, w.primary_tmdb_id, w.year,
		       s.status, s.season_number, COALESCE(s.quality_policy_json, ''), COALESCE(s.source_pref_json,'')
		FROM subscription s
		JOIN media_work w ON w.id = s.work_id
		WHERE s.id = ?
	`, subID).Scan(&workID, &title, &originalTitle, &mediaType, &tmdbID, &year, &subStatus, &seasonNum, &qualityPolicyJSON, &sourcePolicyJSON)
	if err != nil {
		_ = o.markJobStatus(ctx, jobID, "failed", "subscription not found: "+err.Error(), nil)
		return err
	}
	guardedCtx, guardErr := playerguard.Bind(ctx, o.store.Core, subID, scope.playerAuth)
	if subStatus != "active" || guardErr != nil {
		if errors.Is(guardErr, operationgate.ErrRevoked) {
			o.releaseRevokedPlayerOrder(scope.id, subID, "cancelled", "播放器订阅授权已变化")
		} else {
			o.releaseQueuedOrder(scope.id, "cancelled", "订阅已停用")
		}
		reason := "subscription is not active: " + subStatus
		if subStatus == "active" {
			reason = "player subscription declaration changed before job started"
		}
		_ = o.markJobStatus(ctx, jobID, "cancelled", reason, map[string]any{
			"job_id":              jobID,
			"subscription_id":     subID,
			"work_id":             workID,
			"work_title":          title,
			"status":              subStatus,
			"source":              triggerSource,
			"skipped":             true,
			"playerAuthorization": scope.playerAuth,
		})
		o.log("INFO", "pipeline", fmt.Sprintf("《%s》订阅未获当前执行授权，跳过对账与自动转存", title))
		return nil
	}

	ctx = operationgate.WithReference(guardedCtx, operationgate.Reference{JobID: jobID})

	// Parse optional start_episode / startEpisode bound from subscription quality_policy_json.
	var category string
	if strings.TrimSpace(qualityPolicyJSON) != "" {
		var policy map[string]any
		if json.Unmarshal([]byte(qualityPolicyJSON), &policy) == nil {
			category, _ = policy["category"].(string)
			if policy["syncEpisodes"] == true && mediaType == "tv" && !o.cfg.ShadowMode && triggerSource != "prewarm" && scope.id == "" {
				if err := airing.Register(ctx, o.store.Core, subID, time.Now()); err != nil {
					_ = o.markJobStatus(ctx, jobID, "failed", "核对新增分集失败", nil)
					return err
				}
			}
		}
	}

	o.publish("order.stage", map[string]any{
		"job_id":     jobID,
		"lane":       string(lane),
		"stage":      "reconcile",
		"work_title": title,
		"message":    fmt.Sprintf("正在对账《%s》的现有集数与缺集计划…", title),
	})

	// 1. Load known episodes & active assets from core.db (4-layer fact separation),
	// strictly scoped by subscription season_number and start_episode bounds.
	desired := make([]string, 0)
	assetStates := make(map[string]pipeline.AssetStatus)
	presentCount := 0
	epRows, err := o.store.Core.ReadDB().QueryContext(ctx, `
    SELECT e.id, CASE WHEN EXISTS(SELECT 1 FROM media_asset a WHERE a.work_id=e.work_id AND a.episode_id=e.id AND a.status='active') THEN 'active'
      WHEN EXISTS(SELECT 1 FROM media_asset a WHERE a.work_id=e.work_id AND a.episode_id=e.id AND a.status='unverified') THEN 'unverified' ELSE 'missing' END,
      COALESCE(`+pipeline.EligibleAirDateSQL+` AND NOT `+pipeline.HistoricalHoldSQL+`,0)
    FROM media_episode e JOIN subscription s ON s.work_id=e.work_id AND s.id=? AND s.status='active'
    JOIN media_work w ON w.id=e.work_id
    WHERE e.work_id=? AND (w.media_type='movie' OR (`+pipeline.MatchesScopeSQL+`))
    ORDER BY e.season_number, e.episode_number
  `, pipeline.SubscriptionToday(), subID, workID)
	if err != nil {
		_ = o.markJobStatus(ctx, jobID, "failed", "读取已播订阅范围失败", nil)
		return err
	}
	for epRows.Next() {
		var epID, st string
		var due bool
		if err := epRows.Scan(&epID, &st, &due); err != nil {
			epRows.Close()
			_ = o.markJobStatus(ctx, jobID, "failed", "读取集数失败", nil)
			return err
		}
		if scope.episode != "" && scope.episode != epID || scope.episodes != nil && !scope.episodes[epID] {
			continue
		}
		if st == "active" {
			presentCount++
			assetStates[epID] = pipeline.AssetActive
		}
		if st == "unverified" {
			assetStates[epID] = pipeline.AssetUnverified
		}
		if due {
			desired = append(desired, epID)
		}
	}
	epRows.Close()
	if err := epRows.Err(); err != nil {
		_ = o.markJobStatus(ctx, jobID, "failed", "读取集数失败", nil)
		return err
	}

	// 2. Load active locks from runtime.db acquisition_order.
	activeLocks := make(map[string]bool)
	lockRows, err := o.store.Runtime.ReadDB().QueryContext(ctx,
		`SELECT canonical_episode_id FROM acquisition_order WHERE work_id = ? AND id<>?
        AND (active_lock_key IS NOT NULL OR (failure_code='unknown_remote' AND status='waiting_user'))`, workID, scope.id,
	)
	if err != nil {
		releaseReason = "无法核对当前剧集锁"
		_ = o.markJobStatus(ctx, jobID, "failed", releaseReason, nil)
		return err
	}
	{
		defer lockRows.Close()
		for lockRows.Next() {
			var key string
			if err := lockRows.Scan(&key); err != nil {
				releaseReason = "读取剧集锁失败"
				_ = o.markJobStatus(ctx, jobID, "failed", releaseReason, nil)
				return err
			}
			activeLocks[key] = true
		}
	}

	if err := lockRows.Err(); err != nil {
		releaseReason = "读取剧集锁失败"
		_ = o.markJobStatus(ctx, jobID, "failed", releaseReason, nil)
		return err
	}
	pipeLane := pipeline.LaneUnattended
	if lane == jobcenter.LaneExpress {
		pipeLane = pipeline.LaneExpress
	}
	planned := pipeline.ReconcileDesiredEpisodes(desired, assetStates, activeLocks, pipeLane, 3)

	// 3. Live read-only PanSou search + Core 1 deterministic resolution (runs when missing episodes exist or prewarm is triggered).
	pansouHits := 0
	matchedHits := 0
	blockedHits := 0
	deadHits := 0
	pref := readSourcePolicy(sourcePolicyJSON, qualityPolicyJSON)
	trace := selectionTrace{policy: pref, manual: scope.selected != nil}
	deliveredCount := 0
	var chaseErr error
	var sourceResults []sourceRead
	sampleHits := make([]string, 0, 3)
	matchedResources := make([]pansou.ResourceHit, 0)
	wantedSet := make(map[string]bool, len(planned))
	for _, ep := range planned {
		wantedSet[ep.CanonicalEpisodeID] = true
	}
	workCtx := identity.WorkContext{
		WorkID:        workID,
		PrimaryTMDBID: tmdbID,
		Title:         title,
		OriginalTitle: originalTitle,
		MediaType:     mediaType,
		Year:          int(year.Int64),
	}
	if err := o.loadWorkIdentityContext(ctx, &workCtx); err != nil {
		releaseReason = "剧集身份依据读取失败，未检索或提交转存"
		_ = o.markJobStatus(ctx, jobID, "failed", releaseReason, nil)
		return fmt.Errorf("%s: %w", releaseReason, err)
	}
	if scope.selected != nil {
		matchedResources = append(matchedResources, *scope.selected)
	} else if len(planned) > 0 && (!o.cfg.ShadowMode || o.SourceAvailable(ctx) || triggerSource == "prewarm") || triggerSource == "prewarm" && scope.episodes == nil {
		o.publish("order.stage", map[string]any{"job_id": jobID, "lane": string(lane), "stage": "search", "work_title": title, "message": "正在检索启用的资源来源"})
		lookup := o.lookupSources(ctx, title, pref)
		if lookup.err == nil {
			lookup.err = operationgate.Check(ctx)
		}
		sourceResults = lookup.reads
		pansouHits = lookup.pansouHits
		if lookup.err != nil {
			chaseErr = lookup.err
			releaseReason = chaseErr.Error()
		} else {
			hits := lookup.hits
			pref.rank(hits)
			seenResources := map[string]bool{}
			identityClaims := map[string]string{}
			identityConflicts := map[string]bool{}
			for _, h := range hits {
				r := identity.ResolveDeterministically(workCtx, identity.ResolveInput{SourceOrigin: h.Source, RawText: h.Title})
				if r.Matched {
					key := strings.TrimSpace(h.Link)
					if prev := identityClaims[key]; prev != "" && prev != r.CanonicalEpisodeID {
						identityConflicts[key] = true
					}
					identityClaims[key] = r.CanonicalEpisodeID
				}
			}
			persisted := make([]discoveredRow, 0, len(hits))
			refs := make([]string, 0, len(hits))
			for _, h := range hits {
				refs = append(refs, strings.TrimSpace(h.Link))
			}
			deadLinks, readErr := resourcehealth.DeadSet(ctx, o.store.Runtime.ReadDB(), workID, refs)
			if readErr != nil {
				releaseReason = "无法核对链接失效记录，未提交转存"
				_ = o.markJobStatus(ctx, jobID, "failed", releaseReason, nil)
				return errors.New(releaseReason)
			}
			for _, h := range hits {
				dead := deadLinks[strings.TrimSpace(h.Link)]
				if dead {
					deadHits++
				}
				res := identity.ResolveDeterministically(workCtx, identity.ResolveInput{
					SourceOrigin: h.Source,
					RawText:      h.Title,
				})
				if h.Provider != "pansou" && res.Reason == "title_mismatch" {
					continue
				}
				if seenResources[strings.TrimSpace(h.Link)] {
					continue
				}
				seenResources[strings.TrimSpace(h.Link)] = true
				if known := identityClaims[strings.TrimSpace(h.Link)]; known != "" && !res.Matched && !identityConflicts[strings.TrimSpace(h.Link)] {
					delete(seenResources, strings.TrimSpace(h.Link))
					continue
				}
				if identityConflicts[strings.TrimSpace(h.Link)] {
					res.Matched = false
					res.Reason = "conflicting_source_identity"
				}
				blocked := strings.HasPrefix(res.Reason, "blocked_sibling") || res.Reason == "conflicting_source_identity"
				if !dead {
					if res.Matched {
						if len(wantedSet) == 0 || wantedSet[res.CanonicalEpisodeID] {
							matchedHits++
							matchedResources = append(matchedResources, h)
							if len(sampleHits) < 3 {
								sampleHits = append(sampleHits, fmt.Sprintf("[%s] %s（%s）", h.Source, h.Title, pref.explain(h)))
							}
						}
					} else if blocked {
						blockedHits++
					}
				}
				cov := ""
				if res.Matched && res.Coord.Episode > 0 {
					cov = fmt.Sprintf("S%02dE%02d", res.Coord.Season, res.Coord.Episode)
				}
				linkState := "unchecked"
				if dead {
					linkState = "permanent_invalid"
				}
				if len(persisted) < 200 {
					persisted = append(persisted, discoveredRow{
						Hit:           h,
						Matched:       res.Matched,
						Blocked:       blocked,
						ResolveReason: res.Reason,
						CoverageLabel: cov,
						LinkState:     linkState,
					})
				}
			}
			if len(persisted) > 0 {
				if err := o.persistDiscoveredResources(ctx, workID, title, subID, persisted); err != nil {
					chaseErr = errors.New("资源结果保存失败，未提交转存")
				}
			}
		}
	}

	if chaseErr == nil {
		chaseErr = operationgate.Check(ctx)
	}

	// 4. Production write-side auto-chase loop (skipped in shadow mode and on read-only prewarm).
	// A same-title result without a proven coordinate is still searchable in
	// the catalog, but is not proof of a season pack. Never auto-submit it.
	chaseCandidates := matchedResources

	if chaseErr == nil && !o.cfg.ShadowMode && triggerSource != "prewarm" && len(planned) > 0 && len(chaseCandidates) > 0 {
		o.sourceMu.Lock()
		if *o.sourceProtectionFailed {
			chaseErr = errSourceProtection
		} else {
			chaseErr = o.rateFence(ctx)
		}
		o.sourceMu.Unlock()
		if chaseErr == nil {
			workYear := 0
			if year.Valid {
				workYear = int(year.Int64)
			}
			deliveredCount, chaseErr = o.executeRankedChase(ctx, workCtx, mediaType, category, workYear, subID, planned, chaseCandidates, lane, scope.id, &trace)
		}
	}

	if e := operationgate.Check(ctx); e != nil && !errors.Is(chaseErr, errSourceProtection) {
		chaseErr = errors.Join(chaseErr, e)
	}
	summary := ReconcileSummary{
		PlayerAuthorization: scope.playerAuth,
		SourceResults:       sourceResults,
		CandidateAttempts:   trace.attempts,
		JobID:               jobID,
		SubscriptionID:      subID,
		WorkID:              workID,
		WorkTitle:           title,
		Source:              triggerSource,
		PresentEpisodes:     presentCount,
		PlannedOrders:       len(planned),
		PanSouHits:          pansouHits,
		MatchedHits:         matchedHits,
		BlockedHits:         blockedHits,
		DeadHits:            deadHits,
		DeliveredCount:      deliveredCount,
		SampleHits:          sampleHits,
		ShadowMode:          o.cfg.ShadowMode,
		CompletedAt:         time.Now().UTC().Format(time.RFC3339),
	}

	if (scope.id != "" && deliveredCount == 0) || chaseErr != nil {
		if chaseErr != nil {
			status := "failed"
			if errors.Is(chaseErr, operationgate.ErrRevoked) {
				status = "cancelled"
				releaseReason = "播放器订阅授权变更，已停止后续操作"
				o.releaseRevokedPlayerOrder(scope.id, subID, "cancelled", releaseReason)
			}
			_ = o.markJobStatus(context.WithoutCancel(ctx), jobID, status, chaseErr.Error(), summary)
			return chaseErr
		}
		if len(planned) == 0 {
			o.releaseQueuedOrder(scope.id, "cancelled", "剧集已入库或不在当前订阅范围内")
		}
		err := fmt.Errorf("本次任务未入库，请查看剧集处理状态")
		_ = o.markJobStatus(context.WithoutCancel(ctx), jobID, "failed", err.Error(), summary)
		return err
	}
	_ = o.markJobStatus(ctx, jobID, "succeeded", "", summary)
	if deliveredCount > 0 {
		o.log("INFO", "pipeline", fmt.Sprintf("《%s》对账并入库完成：原有 %d 集，新入库 %d 集（盘搜命中 %d）", title, presentCount, deliveredCount, matchedHits))
	} else if pansouHits > 0 {
		o.log("INFO", "pansou", fmt.Sprintf("《%s》对账完成：库中 %d 集，待补 %d 集 · 盘搜 %d 条（命中 %d，拦截 %d）", title, presentCount, len(planned), pansouHits, matchedHits, blockedHits))
	} else {
		o.log("INFO", "pipeline", fmt.Sprintf("《%s》对账完成：库中 %d 集，待补 %d 集", title, presentCount, len(planned)))
	}

	// Emit completion SSE event so ExpressLivePill updates in real time.
	if lane == jobcenter.LaneExpress {
		msg := fmt.Sprintf("《%s》对账完成：库中已有 %d 集，待补 %d 集", title, presentCount, len(planned))
		if deliveredCount > 0 {
			msg += fmt.Sprintf(" · 已自动入库 %d 集", deliveredCount)
		} else if pansouHits > 0 {
			msg += fmt.Sprintf(" · 盘搜 %d 条，识别命中 %d 条", pansouHits, matchedHits)
			if blockedHits > 0 {
				msg += fmt.Sprintf("（拦截同族 %d 条）", blockedHits)
			}
		}
		if o.cfg.ShadowMode {
			msg += "（影子只读）"
		}
		eventType := "express.completed"
		if deliveredCount > 0 {
			eventType = "express.ready"
		}
		o.publish(eventType, map[string]any{
			"source":          triggerSource,
			"job_id":          jobID,
			"lane":            string(lane),
			"work_title":      title,
			"count":           presentCount + deliveredCount,
			"delivered_count": deliveredCount,
			"pansou_hits":     pansouHits,
			"matched_hits":    matchedHits,
			"blocked_hits":    blockedHits,
			"message":         msg,
		})
	}
	return nil
}

type discoveredRow struct {
	Hit           pansou.ResourceHit
	Matched       bool
	Blocked       bool
	ResolveReason string
	CoverageLabel string
	LinkState     string
}

func resourceIDFor(workID, shareURL string) string {
	sum := sha256.Sum256([]byte(workID + "\x00" + strings.TrimSpace(shareURL)))
	return "res_" + hex.EncodeToString(sum[:8])
}

func (o *Orchestrator) persistDiscoveredResources(ctx context.Context, workID, workTitle, subID string, rows []discoveredRow) error {
	if o.store == nil || o.store.Runtime == nil || len(rows) == 0 {
		return nil
	}
	now := time.Now().UTC().Format(time.RFC3339)
	return o.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		for _, r := range rows {
			id := resourceIDFor(workID, r.Hit.Link)
			provider := r.Hit.Provider
			if provider == "" {
				provider = "pansou"
			}
			matchedInt := 0
			if r.Matched {
				matchedInt = 1
			}
			blockedInt := 0
			if r.Blocked {
				blockedInt = 1
			}
			var existed bool
			if err := tx.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM discovered_resource WHERE id=?)", id).Scan(&existed); err != nil {
				return err
			}
			if _, err := tx.ExecContext(ctx, `
				INSERT INTO discovered_resource (
					id, work_id, work_title, subscription_id, title, share_url, access_code,
					link_type, provider, source_name, matched, blocked, resolve_reason,
					coverage_label, link_state, published_at, created_at, updated_at
				) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
				ON CONFLICT(id) DO UPDATE SET
					work_title = excluded.work_title,
					subscription_id = excluded.subscription_id,
					title = excluded.title,
					provider = excluded.provider,
					source_name = excluded.source_name,
					matched = excluded.matched,
					blocked = excluded.blocked,
					resolve_reason = excluded.resolve_reason,
					coverage_label = excluded.coverage_label,
					published_at = CASE WHEN excluded.published_at != '' THEN excluded.published_at ELSE discovered_resource.published_at END,
					updated_at = excluded.updated_at WHERE discovered_resource.resolve_reason!='manual_binding'
			`, id, workID, workTitle, subID, r.Hit.Title, r.Hit.Link, r.Hit.Password,
				r.Hit.LinkType, provider, r.Hit.Source, matchedInt, blockedInt, r.ResolveReason,
				r.CoverageLabel, r.LinkState, r.Hit.PublishedAt, now, now); err != nil {
				return err
			}
			if !existed && r.Hit.Source != "" {
				_, _ = tx.ExecContext(ctx, `
					INSERT INTO source_reputation (source_origin, matched_count, failed_count, spec_verified_hits, score, updated_at)
					VALUES (?, ?, 0, 0, 0.5, ?)
					ON CONFLICT(source_origin) DO UPDATE SET
						matched_count = source_reputation.matched_count + excluded.matched_count,
						updated_at = excluded.updated_at
				`, r.Hit.Source, matchedInt, now)
			}
		}
		return nil
	})
}

// loadWorkIdentityContext takes one consistent local read snapshot. A missing
// table, malformed row or cancelled query must not drop safeguards silently.
func (o *Orchestrator) loadWorkIdentityContext(ctx context.Context, w *identity.WorkContext) error {
	if o == nil || o.store == nil || o.store.Core == nil || w == nil || w.WorkID == "" {
		return errors.New("work identity context unavailable")
	}
	tx, err := o.store.Core.ReadDB().BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		return err
	}
	defer tx.Rollback()
	next := *w
	if err := LoadWorkIdentityContextTx(ctx, tx, &next); err != nil {
		return err
	}
	if err := tx.Commit(); err != nil {
		return err
	}
	*w = next
	return nil
}

// LoadWorkIdentityContextTx loads all resolver evidence in the caller's local
// SQLite snapshot. The API uses the same path as automatic acquisition.
func LoadWorkIdentityContextTx(ctx context.Context, tx *sql.Tx, w *identity.WorkContext) error {
	if tx == nil || w == nil || w.WorkID == "" {
		return errors.New("work identity context unavailable")
	}
	// Build separately; callers never see fragments from failed snapshots.
	next := *w
	next.Siblings = []identity.SiblingEntry{}
	next.Anchors = []identity.ExternalAnchor{}
	next.Segments = []identity.NumberingSegment{}
	next.Redirects = map[string]string{}
	next.RedirectCoordinates = map[string]identity.EpisodeCoord{}
	read := func(q string, scan func(*sql.Rows) error) error {
		rows, err := tx.QueryContext(ctx, q, w.WorkID)
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			if err := scan(rows); err != nil {
				return err
			}
		}
		return rows.Err()
	}
	if err := read(`SELECT sibling_tmdb_id,title,marker FROM tmdb_sibling WHERE owner_work_id=? AND role='blocked' ORDER BY sibling_tmdb_id,id`, func(rows *sql.Rows) error {
		var sib identity.SiblingEntry
		if err := rows.Scan(&sib.SiblingTMDBID, &sib.Title, &sib.Marker); err != nil {
			return err
		}
		sib.Role = identity.SiblingBlocked
		next.Siblings = append(next.Siblings, sib)
		return nil
	}); err != nil {
		return err
	}
	if err := read(`SELECT id,primary_work_id,provider,external_id,COALESCE(title,''),COALESCE(aliases_json,'[]'),COALESCE(first_air_date,''),episode_count,mapped_season FROM work_external_anchor WHERE primary_work_id=? AND state='active' ORDER BY id`, func(rows *sql.Rows) error {
		var a identity.ExternalAnchor
		var provider, aliases string
		var count, season sql.NullInt64
		if err := rows.Scan(&a.ID, &a.PrimaryWorkID, &provider, &a.ExternalID, &a.Title, &aliases, &a.FirstAirDate, &count, &season); err != nil {
			return err
		}
		if err := json.Unmarshal([]byte(aliases), &a.Aliases); err != nil {
			return fmt.Errorf("invalid anchor aliases: %w", err)
		}
		a.Provider = identity.AnchorProvider(provider)
		if count.Valid {
			v := int(count.Int64)
			a.EpisodeCount = &v
		}
		if season.Valid {
			v := int(season.Int64)
			a.MappedSeason = &v
		}
		a.Active = true
		next.Anchors = append(next.Anchors, a)
		return nil
	}); err != nil {
		return err
	}
	if err := read(`SELECT id,work_id,source_origin,source_season,source_ep_start,source_ep_end,target_season,target_ep_start FROM numbering_segment_rule WHERE work_id=? AND state='active' ORDER BY id`, func(rows *sql.Rows) error {
		var seg identity.NumberingSegment
		var sourceSeason sql.NullInt64
		if err := rows.Scan(&seg.ID, &seg.WorkID, &seg.SourceOrigin, &sourceSeason, &seg.SourceEpStart, &seg.SourceEpEnd, &seg.TargetSeason, &seg.TargetEpStart); err != nil {
			return err
		}
		if sourceSeason.Valid {
			v := int(sourceSeason.Int64)
			seg.SourceSeason = &v
		}
		seg.Active = true
		next.Segments = append(next.Segments, seg)
		return nil
	}); err != nil {
		return err
	}
	if err := read(`SELECT r.alias_provider,r.alias_external_id,r.alias_season,r.alias_episode,r.canonical_episode_id,e.work_id,e.season_number,e.episode_number FROM episode_redirect r JOIN work_external_anchor a ON a.id=r.anchor_id JOIN media_episode e ON e.id=r.canonical_episode_id WHERE a.primary_work_id=? AND a.state='active' AND r.state='active'`, func(rows *sql.Rows) error {
		var provider, external, target, targetWork string
		var season, ep int
		var actual identity.EpisodeCoord
		if err := rows.Scan(&provider, &external, &season, &ep, &target, &targetWork, &actual.Season, &actual.Episode); err != nil {
			return err
		}
		if provider == string(identity.ProviderTMDBAlias) {
			provider = w.MediaType
			if provider == "" {
				provider = "tv"
			}
		}
		key := identity.CanonicalEpisodeID(provider+":"+external, identity.EpisodeCoord{Season: season, Episode: ep})
		if old, ok := next.Redirects[key]; ok && old != target {
			return errors.New("conflicting episode redirect evidence")
		}
		if targetWork != w.WorkID {
			return errors.New("episode redirect crosses work identity")
		}
		next.Redirects[key] = target
		next.RedirectCoordinates[target] = actual
		return nil
	}); err != nil {
		return err
	}
	*w = next
	return nil
}
func (o *Orchestrator) markJobStatus(ctx context.Context, jobID, status, lastErr string, summary any) error {
	now := time.Now().UTC().Format(time.RFC3339)
	return o.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		if summary != nil {
			raw, _ := json.Marshal(summary)
			_, err := tx.ExecContext(ctx,
				`UPDATE job_run SET status = ?, last_error = ?, payload_json = CASE WHEN dedupe_key LIKE 'gap-refresh:%' OR job_kind='resource_refresh_item' THEN json_patch(payload_json,?) ELSE ? END, updated_at = ? WHERE id = ?`,
				status, strings.TrimSpace(lastErr), string(raw), string(raw), now, jobID,
			)
			return err
		}
		_, err := tx.ExecContext(ctx,
			`UPDATE job_run SET status = ?, last_error = ?, updated_at = ? WHERE id = ?`,
			status, strings.TrimSpace(lastErr), now, jobID,
		)
		return err
	})
}

func (o *Orchestrator) publish(eventType string, payload any) {
	if o.events != nil {
		o.events.Publish(eventType, payload)
	}
}

func priorityForLane(lane jobcenter.Lane) int {
	if lane == jobcenter.LaneExpress {
		return 10
	}
	return 100
}
