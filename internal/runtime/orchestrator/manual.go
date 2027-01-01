package orchestrator

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"time"

	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/storage"
	"automedia/internal/identity"
	"automedia/internal/pipeline"
	"automedia/internal/runtime/jobcenter"
)

// ManualJob carries a durable input. A restart fails interrupted jobs instead
// of replaying a potentially irreversible action.
type ManualJob struct {
	ID, Kind, Key string
	Input         any
	ResumeImport  bool
	Guard         func(context.Context, *sql.Tx) error
	Run           func(context.Context) (any, error)
}

func (o *Orchestrator) EnqueueManual(ctx context.Context, jobs ...ManualJob) error {
	if o == nil || o.jc == nil || o.cfg.ShadowMode || len(jobs) == 0 {
		return errors.New("执行服务不可用")
	}
	now := time.Now().UTC().Format(time.RFC3339Nano)
	err := o.store.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		for _, j := range jobs {
			if j.Kind == "temp_import_run" || j.Kind == "temp_import_group_action" {
				var busy bool
				if err := tx.QueryRowContext(c, `SELECT EXISTS(SELECT 1 FROM job_run WHERE job_kind IN ('temp_import_run','temp_import_group_action') AND status IN ('queued','running'))`).Scan(&busy); err != nil {
					return err
				}
				if busy {
					return errors.New("已有人工入库正在进行")
				}
				if j.ResumeImport {
					// A previous run with group outcomes may already have moved files.
					// Only retry a failed preflight, with the exact same directory snapshot.
					if err := requireSingleRow(tx.ExecContext(c, `UPDATE job_run SET status='queued',last_error='',updated_at=? WHERE id=? AND job_kind='temp_import_run' AND dedupe_key=? AND status='failed' AND payload_json='null'`, now, j.ID, j.Key)); err != nil {
						return err
					}
					continue
				}
			}
			if j.Guard != nil {
				if err := j.Guard(c, tx); err != nil {
					return err
				}
			}
			raw, err := json.Marshal(j.Input)
			if err != nil {
				return err
			}
			if _, err = tx.ExecContext(c, `INSERT INTO job_run(id,lane,job_kind,dedupe_key,payload_json,status,priority,created_at,updated_at) VALUES(?,'express',?,?,?,'queued',10,?,?)`, j.ID, j.Kind, j.Key, string(raw), now, now); err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		return err
	}
	for _, j := range jobs {
		err = o.jc.Submit(jobcenter.Job{ID: j.ID, Kind: j.Kind, Lane: jobcenter.LaneExpress, Run: func(c context.Context) (runErr error) {
			var result any
			defer func() {
				if recover() != nil {
					runErr = errors.New("作业中断，请核对原记录")
				}
				if runErr != nil {
					_ = o.updateManual(j.ID, "failed", runErr.Error(), result)
				}
			}()
			if err := o.updateManual(j.ID, "running", "", nil); err != nil {
				return err
			}
			result, runErr = j.Run(c)
			if runErr != nil {
				return runErr
			}
			return o.updateManual(j.ID, "succeeded", "", result)
		}})
		if err != nil {
			_ = o.updateManual(j.ID, "failed", "工作队列不可用", nil)
			if len(jobs) == 1 {
				return err
			}
		}
	}
	return nil
}
func (o *Orchestrator) updateManual(id, state, msg string, result any) error {
	var raw any
	if result != nil {
		b, err := json.Marshal(result)
		if err != nil {
			return err
		}
		raw = string(b)
	}
	return o.store.Runtime.Write(context.Background(), func(c context.Context, tx *sql.Tx) error {
		return requireSingleRow(tx.ExecContext(c, `UPDATE job_run SET status=?,last_error=?,payload_json=coalesce(?,payload_json),updated_at=? WHERE id=? AND status IN ('queued','running')`, state, msg, raw, time.Now().UTC().Format(time.RFC3339Nano), id))
	})
}

type ManualSelection struct {
	TransferID, SubscriptionID, Link, Binding, WorkID string
	Inbox                                             bool
	Files                                             map[string]storage.RemoteFile
	Decision                                          *pipeline.ManualDecision
	ReceiptGuard                                      func(context.Context, *sql.Tx) error
	// Explicitly confirmed one-leaf plans carry the exact destination witness.
	Destination *ManualDestination
}

func (o *Orchestrator) ManualWork(ctx context.Context, sub string) (identity.WorkContext, string, error) {
	var w identity.WorkContext
	var category string
	err := o.store.Core.ReadDB().QueryRowContext(ctx, `SELECT w.id,w.title,w.original_title,w.media_type,w.primary_tmdb_id,coalesce(w.year,0),coalesce(json_extract(s.quality_policy_json,'$.category'),'') FROM subscription s JOIN media_work w ON w.id=s.work_id WHERE s.id=? AND s.status='active'`, sub).Scan(&w.WorkID, &w.Title, &w.OriginalTitle, &w.MediaType, &w.PrimaryTMDBID, &w.Year, &category)
	if err == nil {
		w.Siblings = o.loadBlockedSiblings(ctx, w.WorkID)
	}
	return w, category, err
}
func (o *Orchestrator) ManualProvider() (*pipeline.Executor, string) {
	if o == nil || o.cfg.ShadowMode {
		return nil, ""
	}
	deps := o.getDelivery()
	if deps.AccountBinding == "" {
		return nil, ""
	}
	return deps.Executor, deps.AccountBinding
}

func (o *Orchestrator) DeliverSelection(ctx context.Context, m ManualSelection) (any, error) {
	executor, binding := o.ManualProvider()
	w, category, err := o.ManualWork(ctx, m.SubscriptionID)
	if err != nil || w.WorkID != m.WorkID || executor == nil || binding != m.Binding || len(m.Files) == 0 {
		return nil, errors.New("账号或订阅已变化，请重新扫描")
	}
	planned := make([]pipeline.PlannedOrder, 0, len(m.Files))
	for ep, f := range m.Files {
		id, ok := pipeline.ManualCoordinate(w, f)
		if m.Decision != nil {
			id = m.Decision.EpisodeID
			ok = m.Inbox && len(m.Files) == 1 && m.Destination != nil && pipeline.IsManualVideoLeaf(f) && m.Decision.Validate != nil && m.Decision.Validate(ctx) == nil
		}
		if !ok || ep != id || !o.eligibleMissingEpisode(ctx, m.SubscriptionID, w.WorkID, id) {
			return nil, errors.New("分集或文件已变化，请重新扫描")
		}
		planned = append(planned, pipeline.PlannedOrder{CanonicalEpisodeID: ep, Lane: pipeline.LaneExpress})
	}
	n, err := o.executeAutoChase(ctx, w, w.MediaType, category, w.Year, m.SubscriptionID, planned, []pansou.ResourceHit{{Link: m.Link, Source: "manual", LinkType: "pan115_share"}}, jobcenter.LaneExpress, "", m)
	if err != nil {
		return nil, err
	}
	if n != len(m.Files) {
		return nil, errors.New("未全部入库，请查看获取记录")
	}
	return map[string]any{"transferId": m.TransferID, "episodeCount": n, "subscriptionId": m.SubscriptionID}, nil
}
