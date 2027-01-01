package orchestrator

import (
	"automedia/internal/adapter/operationgate"
	"automedia/internal/runtime/playerguard"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"automedia/internal/runtime/jobcenter"
)

type refreshItem struct {
	PlayerAuth     *playerguard.Scope `json:"playerAuthorization,omitempty"`
	JobID          string             `json:"jobId"`
	SubscriptionID string             `json:"subscriptionId"`
	State          string             `json:"state"`
	Error          string             `json:"error,omitempty"`
	SourceResults  []sourceRead       `json:"sourceResults,omitempty"`
}
type refreshBatch struct {
	Source    string        `json:"source"`
	Items     []refreshItem `json:"items"`
	Planned   int           `json:"planned"`
	Succeeded int           `json:"succeeded"`
	Failed    int           `json:"failed"`
	Cancelled int           `json:"cancelled"`
	Partial   int           `json:"partial"`
	Summary   string        `json:"summary"`
}

// EnqueuePrewarmBatch preserves the historical API. The returned ID is now
// the batch receipt, not its first subscription.
func (o *Orchestrator) EnqueuePrewarmBatch(ctx context.Context, limit int, trigger string) (string, int, error) {
	slot := ""
	if trigger == "scheduled" {
		slot = time.Now().UTC().Truncate(time.Minute).Format(time.RFC3339)
	}
	id, n, _, e := o.enqueueRefreshBatchReceipt(ctx, limit, trigger, slot)
	return id, n, e
}
func (o *Orchestrator) enqueueRefreshBatch(ctx context.Context, limit int, trigger, slot string) (string, int, error) {
	id, n, _, e := o.enqueueRefreshBatchReceipt(ctx, limit, trigger, slot)
	return id, n, e
}
func (o *Orchestrator) EnqueueManualRefreshReceipt(ctx context.Context, limit int) (string, int, bool, error) {
	return o.enqueueRefreshBatchReceipt(ctx, limit, "manual", "")
}
func (o *Orchestrator) enqueueRefreshBatchReceipt(ctx context.Context, limit int, trigger, slot string) (string, int, bool, error) {
	if o.store == nil || o.jc == nil {
		return "", 0, false, errors.New("后台调度器未就绪")
	}
	if limit <= 0 || limit > 10 {
		limit = 5
	}
	batch := refreshBatch{Source: trigger}
	var parent string
	newBatch := false
	request := ctx
	e := o.store.Runtime.Write(context.WithoutCancel(ctx), func(ctx context.Context, tx *sql.Tx) error {
		if request.Err() != nil {
			return request.Err()
		}
		var cursor, lastSlot, lastJob string
		e := tx.QueryRowContext(ctx, "SELECT after_id,scheduled_slot,job_id FROM resource_refresh_cursor WHERE singleton=1").Scan(&cursor, &lastSlot, &lastJob)
		if e != nil && !errors.Is(e, sql.ErrNoRows) {
			return e
		}
		var raw string
		if slot != "" && lastSlot != "" && slot <= lastSlot {
			if slot < lastSlot {
				return nil
			}
			parent = lastJob
			if parent == "" {
				return nil
			}
			e = tx.QueryRowContext(ctx, "SELECT payload_json FROM job_run WHERE id=?", parent).Scan(&raw)
			if errors.Is(e, sql.ErrNoRows) {
				return nil
			}
			if e != nil {
				return e
			}
			return json.Unmarshal([]byte(raw), &batch)
		}
		// Concurrent clicks and scheduler ticks return the same active receipt.
		e = tx.QueryRowContext(ctx, `SELECT id,payload_json FROM job_run WHERE job_kind='resource_refresh' AND status IN ('queued','running') ORDER BY rowid DESC LIMIT 1`).Scan(&parent, &raw)
		if e == nil {
			if e := json.Unmarshal([]byte(raw), &batch); e != nil {
				return e
			}
			if slot != "" && slot != lastSlot {
				_, e = tx.ExecContext(ctx, "UPDATE resource_refresh_cursor SET scheduled_slot=?,job_id=? WHERE singleton=1", slot, parent)
			}
			return e
		}
		if !errors.Is(e, sql.ErrNoRows) {
			return e
		}
		// Stable keyset traversal, including wrap, independent of changing updated_at.
		// A deleted/archived cursor is still a valid boundary.
		rows, e := o.store.Core.ReadDB().QueryContext(ctx, `SELECT id FROM subscription WHERE status='active' ORDER BY (id<=?),id LIMIT ?`, cursor, limit)
		if e != nil {
			return e
		}
		defer rows.Close()
		for rows.Next() {
			var id string
			if e = rows.Scan(&id); e != nil {
				return e
			}
			auth, e := playerguard.Capture(ctx, o.store.Core, id)
			if errors.Is(e, operationgate.ErrRevoked) {
				auth = &playerguard.Scope{Subscription: id}
			} else if e != nil {
				return e
			}
			batch.Items = append(batch.Items, refreshItem{JobID: newJobID("rfi"), SubscriptionID: id, State: "queued", PlayerAuth: auth})
		}
		if e = rows.Err(); e != nil {
			return e
		}
		if len(batch.Items) == 0 {
			return nil
		}
		parent = newJobID("rf")
		batch.Planned = len(batch.Items)
		batch.Summary = fmt.Sprintf("计划刷新 %d 个订阅", batch.Planned)
		rawBytes, e := json.Marshal(batch)
		if e != nil {
			return e
		}
		now := time.Now().UTC().Format(time.RFC3339Nano)
		if _, e = tx.ExecContext(ctx, `INSERT INTO job_run(id,lane,job_kind,dedupe_key,payload_json,status,priority,created_at,updated_at) VALUES(?,'unattended','resource_refresh','resource.refresh',?,'queued',100,?,?)`, parent, string(rawBytes), now, now); e != nil {
			return e
		}
		for _, item := range batch.Items {
			raw, _ := json.Marshal(map[string]any{"source": "prewarm", "subscription_id": item.SubscriptionID, "parentJobId": parent, "playerAuthorization": item.PlayerAuth})
			if _, e = tx.ExecContext(ctx, `INSERT INTO job_run(id,lane,job_kind,dedupe_key,payload_json,status,priority,created_at,updated_at) VALUES(?,'unattended','resource_refresh_item',?,?,'queued',100,?,?)`, item.JobID, "resource.refresh:"+item.SubscriptionID, string(raw), now, now); e != nil {
				return e
			}
		}
		scheduledJob := parent
		if slot == "" {
			slot = lastSlot
			scheduledJob = lastJob
		}
		_, e = tx.ExecContext(ctx, `INSERT INTO resource_refresh_cursor(singleton,after_id,scheduled_slot,job_id) VALUES(1,?,?,?) ON CONFLICT(singleton) DO UPDATE SET after_id=excluded.after_id,scheduled_slot=excluded.scheduled_slot,job_id=excluded.job_id`, batch.Items[len(batch.Items)-1].SubscriptionID, slot, scheduledJob)
		if e == nil {
			newBatch = true
		}
		return e
	})
	if e != nil {
		return "", 0, false, e
	}
	if !newBatch {
		return parent, batch.Planned, parent != "", nil
	}
	// Execute sequentially in one lane worker. There are no child submissions
	// or waits for the same worker pool, and thus no stranded partial batch.
	err := o.jc.Submit(jobcenter.Job{ID: parent, Lane: jobcenter.LaneUnattended, Kind: "resource_refresh", Run: func(ctx context.Context) error { return o.runRefreshBatch(ctx, parent, batch) }})
	if err != nil {
		for i := range batch.Items {
			batch.Items[i].State = "failed"
			batch.Items[i].Error = "刷新队列暂不可用"
			_ = o.markJobStatus(context.Background(), batch.Items[i].JobID, "failed", batch.Items[i].Error, nil)
		}
		batch.Failed = batch.Planned
		batch.Summary = "刷新队列暂不可用"
		_ = o.markJobStatus(context.Background(), parent, "failed", batch.Summary, batch)
		return parent, batch.Planned, false, err
	}
	return parent, batch.Planned, false, nil
}
func (o *Orchestrator) runRefreshBatch(ctx context.Context, parent string, batch refreshBatch) error {
	if e := o.markJobStatus(ctx, parent, "running", "", batch); e != nil {
		return e
	}
	protected := false
	for i := range batch.Items {
		item := &batch.Items[i]
		var runErr error
		if protected || ctx.Err() != nil {
			item.Error = "本批已停止，未执行检索"
			_ = o.markJobStatus(context.WithoutCancel(ctx), item.JobID, "cancelled", item.Error, nil)
		} else {
			runErr = o.runReconcile(ctx, item.JobID, item.SubscriptionID, jobcenter.LaneUnattended, "prewarm", orderScope{scheduledRefresh: batch.Source == "scheduled", playerAuth: item.PlayerAuth})
			if errors.Is(runErr, errSourceProtection) {
				protected = true
			}
		}
		var raw string
		e := o.store.Runtime.ReadDB().QueryRowContext(context.WithoutCancel(ctx), "SELECT status,last_error,payload_json FROM job_run WHERE id=?", item.JobID).Scan(&item.State, &item.Error, &raw)
		if e != nil || item.State == "running" || item.State == "queued" {
			item.State = "failed"
			item.Error = "刷新结果无法确认"
			_ = o.markJobStatus(context.WithoutCancel(ctx), item.JobID, "failed", item.Error, nil)
		}
		var result ReconcileSummary
		_ = json.Unmarshal([]byte(raw), &result)
		item.SourceResults = result.SourceResults
		switch item.State {
		case "succeeded":
			batch.Succeeded++
			for _, r := range item.SourceResults {
				if r.State == "error" || r.State == "not_searched" {
					batch.Partial++
					break
				}
			}
		case "cancelled":
			batch.Cancelled++
		default:
			batch.Failed++
		}
		batch.Summary = fmt.Sprintf("已处理 %d/%d（成功 %d，失败 %d，未执行 %d）", i+1, batch.Planned, batch.Succeeded, batch.Failed, batch.Cancelled)
		if e := o.markJobStatus(context.WithoutCancel(ctx), parent, "running", "", batch); e != nil {
			return e
		}
	}
	state := "succeeded"
	reason := ""
	if batch.Failed > 0 || batch.Partial > 0 || batch.Cancelled > 0 || protected {
		state = "failed"
		reason = "部分资源刷新未完成"
	}
	if batch.Cancelled == batch.Planned {
		state = "cancelled"
		reason = "本批未执行"
	}
	if e := o.markJobStatus(context.WithoutCancel(ctx), parent, state, reason, batch); e != nil {
		return e
	}
	if state == "failed" {
		return errors.New(reason)
	}
	return nil
}

// Boot recovery preserves actual completed child receipts and marks only the
// unfinished work interrupted; it never silently replays a batch or its writes.
func recoverRefreshBatches(ctx context.Context, tx *sql.Tx, stamp string) error {
	rows, e := tx.QueryContext(ctx, `SELECT id,payload_json FROM job_run WHERE job_kind='resource_refresh' AND status='failed' AND last_error='服务重启，原任务已中断'`)
	if e != nil {
		return e
	}
	type record struct {
		id string
		b  refreshBatch
	}
	var recs []record
	for rows.Next() {
		var id, raw string
		if e = rows.Scan(&id, &raw); e != nil {
			rows.Close()
			return e
		}
		var b refreshBatch
		if e = json.Unmarshal([]byte(raw), &b); e != nil {
			rows.Close()
			return e
		}
		recs = append(recs, record{id, b})
	}
	if e = rows.Err(); e != nil {
		rows.Close()
		return e
	}
	rows.Close()
	for _, r := range recs {
		b := r.b
		b.Succeeded, b.Failed, b.Cancelled, b.Partial = 0, 0, 0, 0
		for i := range b.Items {
			item := &b.Items[i]
			var raw string
			e = tx.QueryRowContext(ctx, "SELECT status,last_error,payload_json FROM job_run WHERE id=?", item.JobID).Scan(&item.State, &item.Error, &raw)
			if e != nil && !errors.Is(e, sql.ErrNoRows) {
				return e
			}
			if errors.Is(e, sql.ErrNoRows) {
				item.State = "failed"
				item.Error = "分项回执不存在，结果未核实"
			}
			var result ReconcileSummary
			_ = json.Unmarshal([]byte(raw), &result)
			item.SourceResults = result.SourceResults
			switch item.State {
			case "succeeded":
				b.Succeeded++
				for _, r := range item.SourceResults {
					if r.State == "error" || r.State == "not_searched" {
						b.Partial++
						break
					}
				}
			case "cancelled":
				b.Cancelled++
			default:
				b.Failed++
			}
		}
		b.Summary = fmt.Sprintf("服务重启，成功 %d，失败或中断 %d，未执行 %d", b.Succeeded, b.Failed, b.Cancelled)
		raw, e := json.Marshal(b)
		if e != nil {
			return e
		}
		if _, e = tx.ExecContext(ctx, "UPDATE job_run SET payload_json=?,updated_at=?,last_error='服务重启，批次结果已核对' WHERE id=?", string(raw), stamp, r.id); e != nil {
			return e
		}
	}
	return nil
}
