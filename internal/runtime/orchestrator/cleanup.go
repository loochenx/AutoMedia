package orchestrator

import (
	"context"
	"time"
)

// CleanOrphanTempDirs deliberately performs no provider operation. A recorded
// path (even an old terminal transfer path) is not proof that the current CID,
// contents or account is the same directory that AutoMedia created. Scheduled
// maintenance must not discover or delete remote directories. Normal in-flight
// delivery cleanup, with its own transfer-scoped authority, is unchanged.
func (o *Orchestrator) CleanOrphanTempDirs(_ context.Context, _ time.Duration) (int, error) {
	return 0, nil
}
