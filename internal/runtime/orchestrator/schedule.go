package orchestrator

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/robfig/cron/v3"
)

type Schedule struct {
	Enabled bool   `json:"enabled"`
	Cron    string `json:"cron"`
}

var scheduleParser = cron.NewParser(cron.Minute | cron.Hour | cron.Dom | cron.Month | cron.Dow)

func NextRun(spec string, after time.Time) (time.Time, error) {
	if len(spec) > 256 {
		return time.Time{}, fmt.Errorf("计划过长")
	}
	spec = strings.TrimSpace(spec)
	if len(strings.Fields(spec)) != 5 || strings.HasPrefix(spec, "TZ=") || strings.HasPrefix(spec, "CRON_TZ=") {
		return time.Time{}, fmt.Errorf("请输入五段式定时计划")
	}
	rule, err := scheduleParser.Parse(spec)
	if err != nil {
		return time.Time{}, err
	}
	next := rule.Next(after)
	if next.IsZero() {
		return next, fmt.Errorf("无有效执行时间")
	}
	return next, nil
}
func (o *Orchestrator) schedule(ctx context.Context, key string) (Schedule, error) {
	var raw string
	err := o.store.Core.ReadDB().QueryRowContext(ctx, "SELECT value_json FROM app_config WHERE section='operation_schedule' AND key=?", key).Scan(&raw)
	if errors.Is(err, sql.ErrNoRows) {
		return Schedule{Enabled: key == "subscription.reconcile", Cron: "*/15 * * * *"}, nil
	}
	var v Schedule
	if err != nil {
		return v, err
	}
	err = json.Unmarshal([]byte(raw), &v)
	return v, err
}
func (o *Orchestrator) runSchedules(ctx context.Context, now time.Time) error {
	var errs []error
	for _, key := range []string{"subscription.reconcile", "resource.refresh"} {
		v, err := o.schedule(ctx, key)
		if err != nil {
			errs = append(errs, err)
			continue
		}
		if !v.Enabled {
			continue
		}
		minute := now.Truncate(time.Minute)
		next, err := NextRun(v.Cron, minute.Add(-time.Minute))
		if err != nil {
			errs = append(errs, err)
			continue
		}
		if !minute.Equal(next) {
			continue
		}
		if key == "subscription.reconcile" {
			_, err = o.EnqueueSweepAll(ctx)
		} else if o.SourceAvailable(ctx) {
			_, _, err = o.enqueueRefreshBatch(ctx, 5, "scheduled", minute.UTC().Format(time.RFC3339))
		}
		if err != nil {
			errs = append(errs, err)
		}
	}
	if err := o.runInventorySchedules(ctx, now); err != nil {
		errs = append(errs, err)
	}
	return errors.Join(errs...)
}
