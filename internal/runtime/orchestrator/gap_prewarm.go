package orchestrator

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"time"

	"automedia/internal/runtime/jobcenter"
)

var ErrGapRequestConflict = errors.New("补搜请求编号已绑定到其他选集")

type GapTarget struct {
	SubscriptionID string
	EpisodeID      string
}
type GapReceipt struct {
	JobID         string   `json:"jobId"`
	JobIDs        []string `json:"jobIds"`
	AcceptedCount int      `json:"acceptedCount"`
}
type gapRow struct {
	ID, SubID string
	Episodes  []string
}
type gapMetadata struct {
	Fingerprint string   `json:"gap_fingerprint"`
	EpisodeIDs  []string `json:"gap_episode_ids"`
}
type gapReader interface {
	QueryContext(context.Context, string, ...any) (*sql.Rows, error)
}

// Metadata remains immutable across worker status/summary updates. Replaying a
// request after completion or a lost HTTP response cannot schedule another job.
func readGapReceipt(ctx context.Context, q gapReader, key, fingerprint string) (GapReceipt, error) {
	var result GapReceipt
	rows, err := q.QueryContext(ctx, `SELECT id,payload_json FROM job_run WHERE dedupe_key=? AND job_kind='subscription_reconcile' ORDER BY id`, "gap-refresh:"+key)
	if err != nil {
		return result, err
	}
	defer rows.Close()
	for rows.Next() {
		var id, raw string
		var data gapMetadata
		if err := rows.Scan(&id, &raw); err != nil {
			return GapReceipt{}, err
		}
		if err := json.Unmarshal([]byte(raw), &data); err != nil || data.Fingerprint == "" || len(data.EpisodeIDs) == 0 {
			return GapReceipt{}, fmt.Errorf("补搜回执不完整")
		}
		if fingerprint != "" && data.Fingerprint != fingerprint {
			return GapReceipt{}, ErrGapRequestConflict
		}
		if result.JobID == "" {
			result.JobID = id
		}
		result.JobIDs = append(result.JobIDs, id)
		result.AcceptedCount += len(data.EpisodeIDs)
	}
	return result, rows.Err()
}

func (o *Orchestrator) GapReceipt(ctx context.Context, key, fingerprint string) (GapReceipt, error) {
	return readGapReceipt(ctx, o.store.Runtime.ReadDB(), key, fingerprint)
}

// EnqueueGapPrewarm records every selected subscription group in one transaction,
// before submitting any read-only work. It never upgrades a gap search to auto-chase.
func (o *Orchestrator) EnqueueGapPrewarm(ctx context.Context, key, fingerprint string, targets []GapTarget) (GapReceipt, error) {
	var result GapReceipt
	if o.store == nil || o.jc == nil || key == "" || fingerprint == "" || len(targets) == 0 {
		return result, fmt.Errorf("未指定可补搜的分集")
	}
	grouped := map[string]map[string]bool{}
	for _, t := range targets {
		if t.SubscriptionID == "" || t.EpisodeID == "" {
			return result, fmt.Errorf("补搜范围无效")
		}
		if grouped[t.SubscriptionID] == nil {
			grouped[t.SubscriptionID] = map[string]bool{}
		}
		grouped[t.SubscriptionID][t.EpisodeID] = true
	}
	var subIDs []string
	for id := range grouped {
		subIDs = append(subIDs, id)
	}
	sort.Strings(subIDs)
	jobs := []gapRow{}
	if err := o.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		previous, err := readGapReceipt(ctx, tx, key, fingerprint)
		if err != nil {
			return err
		}
		if previous.JobID != "" {
			result = previous
			return nil
		}
		now := time.Now().UTC().Format(time.RFC3339Nano)
		for _, subID := range subIDs {
			epIDs := []string{}
			for ep := range grouped[subID] {
				epIDs = append(epIDs, ep)
			}
			sort.Strings(epIDs)
			jobID := newJobID("gap")
			raw, _ := json.Marshal(map[string]any{"subscription_id": subID, "source": "prewarm", "shadow_mode": o.cfg.ShadowMode, "gap_fingerprint": fingerprint, "gap_episode_ids": epIDs})
			if _, err := tx.ExecContext(ctx, `INSERT INTO job_run(id,lane,job_kind,dedupe_key,payload_json,status,priority,created_at,updated_at) VALUES(?,'express','subscription_reconcile',?,?,'queued',10,?,?)`, jobID, "gap-refresh:"+key, string(raw), now, now); err != nil {
				return err
			}
			jobs = append(jobs, gapRow{jobID, subID, epIDs})
			result.JobIDs = append(result.JobIDs, jobID)
			result.AcceptedCount += len(epIDs)
		}
		sort.Strings(result.JobIDs)
		result.JobID = result.JobIDs[0]
		return nil
	}); err != nil {
		return GapReceipt{}, err
	}
	for _, job := range jobs {
		scope := orderScope{episodes: map[string]bool{}}
		for _, ep := range job.Episodes {
			scope.episodes[ep] = true
		}
		err := o.jc.Submit(jobcenter.Job{ID: job.ID, Lane: jobcenter.LaneExpress, Kind: "subscription_reconcile", Run: func(ctx context.Context) error {
			return o.runReconcile(ctx, job.ID, job.SubID, jobcenter.LaneExpress, "prewarm", scope)
		}})
		if err != nil {
			_ = o.markJobStatus(context.Background(), job.ID, "failed", "补搜队列暂不可用", nil)
		}
	}
	return result, nil
}
