package orchestrator

import (
	"automedia/internal/adapter/operationgate"
	"automedia/internal/runtime/playerguard"
	"context"
)

// Capture authority at queue admission. An explicitly reserved player order
// retains its original declaration rather than inheriting a later restoration.
func (o *Orchestrator) capturePlayerJobScope(ctx context.Context, subID, orderID string) (*playerguard.Scope, error) {
	auth, authErr := playerguard.Capture(ctx, o.store.Core, subID)
	if authErr != nil {
		return nil, authErr
	}
	if orderID != "" && auth == nil {
		var oldPlayer bool
		e := o.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM player_order_authorization WHERE order_id=?)`, orderID).Scan(&oldPlayer)
		if e != nil || oldPlayer {
			return nil, operationgate.ErrRevoked
		}
	}
	if orderID != "" && auth != nil {
		var ok bool
		e := o.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM player_order_authorization WHERE order_id=? AND subscription_id=? AND principal_id=? AND revision=? AND principal_generation=? AND incarnation=? AND protocol_binding=?)`, orderID, auth.Subscription, auth.Principal, auth.Revision, auth.PrincipalGeneration, auth.Incarnation, auth.ProtocolBinding).Scan(&ok)
		if e != nil || !ok {
			return nil, operationgate.ErrRevoked
		}
	}
	return auth, nil
}
