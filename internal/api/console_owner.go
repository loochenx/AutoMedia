package api

import (
	"context"
	"database/sql"
	"errors"
	"net/http"
)

// The existing console has exactly one durable account slot, including its
// bootstrap state. Renaming that account or rotating credentials does not
// change its identity. Player principals and the auth-disabled dev fixture
// deliberately have no console owner; this must never be a username fallback.
const consoleOwnerID = "console/singleton/1"

func consoleOwner(r *http.Request) string { return consoleOwnerContext(r.Context()) }
func consoleOwnerContext(ctx context.Context) string {
	a, _ := ctx.Value(consoleContextKey{}).(v6Session)
	if a.ownerID != consoleOwnerID || a.Username == "" || len(a.Token) != 64 {
		return ""
	}
	return a.ownerID
}

// Check under the same core write transaction that admits a new action. A
// request that passed HTTP authentication before a concurrent account change
// must not turn an old approval into a new action after that change. Completion
// of an already-admitted operation is a durable fact, not a new approval.
func consoleOwnerCurrent(ctx context.Context, q interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}) bool {
	if consoleOwnerContext(ctx) == "" {
		return false
	}
	a, _ := ctx.Value(consoleContextKey{}).(v6Session)
	var name, generation string
	err := q.QueryRowContext(ctx, `SELECT username,generation FROM console_account WHERE singleton=1`).Scan(&name, &generation)
	if errors.Is(err, sql.ErrNoRows) {
		return a.accountGeneration == ""
	}
	return err == nil && generation != "" && generation == a.accountGeneration && name == a.Username
}
