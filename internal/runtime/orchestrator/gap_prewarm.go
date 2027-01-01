package orchestrator

import (
	"automedia/internal/adapter/operationgate"
	"automedia/internal/runtime/playerguard"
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
	RequestID      string   `json:"requestId,omitempty"`
	Found          bool     `json:"-"`
	ArchivedJobIDs []string `json:"archivedJobIds,omitempty"`
	JobID          string   `json:"jobId"`
	JobIDs         []string `json:"jobIds"`
	AcceptedCount  int      `json:"acceptedCount"`
}
type gapRow struct {
	PlayerAuth *playerguard.Scope
	ID, SubID  string
	Episodes   []string
}
type gapReader interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}

// The request identity/accepted count are independent of removable history.
func readGapReceipt(ctx context.Context, q gapReader, key, fingerprint string) (GapReceipt, error) {
	var result GapReceipt
	var fp, allJSON, liveJSON string
	err := q.QueryRowContext(ctx, `
 SELECT r.fingerprint,r.accepted_count,r.job_ids_json,
  (SELECT json_group_array(j.id) FROM job_run j JOIN json_each(r.job_ids_json) e ON e.value=j.id)
 FROM gap_refresh_receipt r WHERE request_key=?`, key).Scan(&fp, &result.AcceptedCount, &allJSON, &liveJSON)
	if errors.Is(err, sql.ErrNoRows) {
		return result, nil
	}
	if err != nil {
		return result, err
	}
	if fingerprint != "" && fingerprint != fp {
		return GapReceipt{}, ErrGapRequestConflict
	}
	var all, live []string
	if fp == "" || result.AcceptedCount < 1 || json.Unmarshal([]byte(allJSON), &all) != nil || len(all) < 1 || json.Unmarshal([]byte(liveJSON), &live) != nil {
		return GapReceipt{}, fmt.Errorf("补搜回执不完整")
	}
	present := make(map[string]bool, len(live))
	for _, id := range live {
		present[id] = true
	}
	result.Found = true
	result.JobIDs = []string{}
	for _, id := range all {
		if present[id] {
			result.JobIDs = append(result.JobIDs, id)
		} else {
			result.ArchivedJobIDs = append(result.ArchivedJobIDs, id)
		}
	}
	if len(result.JobIDs) > 0 {
		result.JobID = result.JobIDs[0]
	}
	return result, nil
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
		if previous.Found {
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
			auth, e := playerguard.Capture(ctx, o.store.Core, subID)
			if errors.Is(e, operationgate.ErrRevoked) {
				auth = &playerguard.Scope{Subscription: subID}
			} else if e != nil {
				return e
			}
			jobID := newJobID("gap")
			raw, _ := json.Marshal(map[string]any{"playerAuthorization": auth, "subscription_id": subID, "source": "prewarm", "shadow_mode": o.cfg.ShadowMode, "gap_fingerprint": fingerprint, "gap_episode_ids": epIDs})
			if _, err := tx.ExecContext(ctx, `INSERT INTO job_run(id,lane,job_kind,dedupe_key,payload_json,status,priority,created_at,updated_at) VALUES(?,'express','subscription_reconcile',?,?,'queued',10,?,?)`, jobID, "gap-refresh:"+key, string(raw), now, now); err != nil {
				return err
			}
			jobs = append(jobs, gapRow{auth, jobID, subID, epIDs})
			result.JobIDs = append(result.JobIDs, jobID)
			result.AcceptedCount += len(epIDs)
		}
		sort.Strings(result.JobIDs)
		result.JobID = result.JobIDs[0]
		result.Found = true
		allJSON, err := json.Marshal(result.JobIDs)
		if err != nil {
			return err
		}
		_, err = tx.ExecContext(ctx, `INSERT INTO gap_refresh_receipt(request_key,fingerprint,accepted_count,job_ids_json,created_at) VALUES(?,?,?,?,?)`, key, fingerprint, result.AcceptedCount, string(allJSON), now)
		return err
	}); err != nil {
		return GapReceipt{}, err
	}
	for _, job := range jobs {
		scope := orderScope{episodes: map[string]bool{}, playerAuth: job.PlayerAuth}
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
