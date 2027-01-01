package orchestrator

import (
	"context"
	"database/sql"
	"errors"
	"time"
)

// Player cancellation/disable/rotation changes the declaration version before
// a worker may start. A queued job from an earlier declaration must not run
// merely because the player restored the subscription before execution.
// Admin-adopted subscriptions retain their ordinary management lifecycle.
func (o *Orchestrator) playerJobCurrent(ctx context.Context, jobID, subID string) bool {
	var changed string
	var enabled bool
	err := o.store.Core.ReadDB().QueryRowContext(ctx, `SELECT s.updated_at,
      EXISTS(SELECT 1 FROM app_config c JOIN player_principal d ON d.id=p.principal_id AND d.enabled=1
        WHERE c.section='player_subscriptions' AND c.key='protocol_v1' AND CASE WHEN json_valid(c.value_json) THEN json_extract(c.value_json,'$.enabled')=1 AND json_extract(c.value_json,'$.autoFollow')=1 ELSE 0 END)
      FROM subscription s JOIN player_subscription_origin p ON p.subscription_id=s.id WHERE s.id=? AND p.managed=0`, subID).Scan(&changed, &enabled)
	if errors.Is(err, sql.ErrNoRows) {
		return true
	}
	if err != nil || !enabled {
		return false
	}
	var created string
	if err = o.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT created_at FROM job_run WHERE id=?`, jobID).Scan(&created); err != nil {
		return false
	}
	t, e := time.Parse(time.RFC3339Nano, created)
	v, e2 := time.Parse(time.RFC3339Nano, changed)
	return e == nil && e2 == nil && !t.Before(v)
}
