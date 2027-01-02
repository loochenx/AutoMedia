package orchestrator

import (
	"automedia/internal/runtime/jobcenter"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"time"
)

type InventoryRunner func(context.Context, string) (map[string]any, error)

func (o *Orchestrator) SetInventoryRunner(f InventoryRunner) {
	o.mu.Lock()
	defer o.mu.Unlock()
	o.inventoryRunner = f
}
func (o *Orchestrator) enqueueInventory(ctx context.Context, root, kind, source, id string) (string, error) {
	o.mu.Lock()
	fn := o.inventoryRunner
	o.mu.Unlock()
	if fn == nil || o.store == nil || o.jc == nil {
		return "", errors.New("目录盘点执行器未就绪")
	}
	if id == "" {
		id = newJobID("scan")
	}
	at := time.Now().UTC().Format(time.RFC3339Nano)
	payload, _ := json.Marshal(map[string]string{"rootId": root, "targetId": root, "source": source})
	isNew := false
	err := o.store.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		res, e := tx.ExecContext(c, `INSERT INTO job_run(id,job_kind,lane,payload_json,status,created_at,updated_at)VALUES(?,?,'unattended',?,'queued',?,?) ON CONFLICT(id) DO NOTHING`, id, kind, string(payload), at, at)
		if e != nil {
			return e
		}
		n, e := res.RowsAffected()
		isNew = n == 1
		return e
	})
	if err != nil || !isNew {
		return id, err
	}
	err = o.jc.Submit(jobcenter.Job{ID: id, Lane: jobcenter.LaneUnattended, Kind: kind, Run: func(c context.Context) error {
		if source == "scheduled" {
			var raw string
			var schedule InventorySchedule
			if err := o.store.Core.ReadDB().QueryRowContext(c, "SELECT value_json FROM app_config WHERE section='inventory_schedule' AND key=?", root).Scan(&raw); err != nil || json.Unmarshal([]byte(raw), &schedule) != nil || !schedule.Enabled {
				return o.markJobStatus(c, id, "cancelled", "计划已停用或不可读", nil)
			}
		}
		if e := o.markJobStatus(c, id, "running", "", nil); e != nil {
			return e
		}
		summary, e := fn(c, root)
		if summary == nil {
			summary = map[string]any{}
		}
		summary["source"] = source
		summary["rootId"] = root
		summary["targetId"] = root
		if e != nil {
			_ = o.markJobStatus(context.WithoutCancel(c), id, "failed", "目录盘点未完成", summary)
			return e
		}
		return o.markJobStatus(c, id, "succeeded", "", summary)
	}})
	if err != nil {
		_ = o.markJobStatus(context.WithoutCancel(ctx), id, "failed", "作业队列不可用", nil)
	}
	return id, err
}

type InventorySchedule struct {
	Enabled bool      `json:"enabled"`
	Next    time.Time `json:"nextScanAt,omitempty"`
}

func NextInventory(now time.Time) time.Time {
	return now.UTC().Truncate(15 * time.Minute).Add(15 * time.Minute)
}
func InventoryDue(v InventorySchedule, updated string, now time.Time) time.Time {
	if !v.Next.IsZero() {
		return v.Next
	}
	t, e := time.Parse(time.RFC3339Nano, updated)
	if e != nil {
		return NextInventory(now)
	}
	return NextInventory(t)
}
func (o *Orchestrator) runInventorySchedules(ctx context.Context, now time.Time) error {
	rows, err := o.store.Core.ReadDB().QueryContext(ctx, "SELECT key,value_json,updated_at FROM app_config WHERE section='inventory_schedule'")
	if err != nil {
		return err
	}
	type due struct {
		id, raw string
		at      time.Time
	}
	var all []due
	for rows.Next() {
		var key, raw, updated string
		var s InventorySchedule
		if err := rows.Scan(&key, &raw, &updated); err != nil {
			rows.Close()
			return err
		}
		if err = json.Unmarshal([]byte(raw), &s); err != nil {
			rows.Close()
			return err
		}
		at := InventoryDue(s, updated, now)
		if s.Enabled && !at.After(now) {
			all = append(all, due{key, raw, at})
		}
	}
	err = rows.Err()
	rows.Close()
	if err != nil {
		return err
	}
	var errs []error
	for _, d := range all {
		id := fmt.Sprintf("asched_%x", sha256.Sum256([]byte(d.id+"@"+d.at.UTC().Format(time.RFC3339Nano))))
		if _, err = o.enqueueInventory(ctx, d.id, "asset_inventory_scan", "scheduled", id); err != nil {
			errs = append(errs, err)
			continue
		}
		v, _ := json.Marshal(InventorySchedule{true, NextInventory(now)})
		if err = o.store.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
			_, e := tx.ExecContext(c, "UPDATE app_config SET value_json=?,updated_at=? WHERE section='inventory_schedule' AND key=? AND value_json=?", string(v), now.UTC().Format(time.RFC3339Nano), d.id, d.raw)
			return e
		}); err != nil {
			errs = append(errs, err)
		}
	}
	return errors.Join(errs...)
}
