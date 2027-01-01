// Package operationgate carries an optional, immutable authorization from a
// player-scoped job into an actual provider adapter. Ordinary jobs have no gate.
package operationgate

import (
	"context"
	"errors"
)

var ErrRevoked = errors.New("播放器订阅授权已变化，本次操作停止")

type Gate interface {
	// Check is a cheap local state checkpoint; only Admit grants a new request.
	Check(context.Context) error
	// Admit linearizes authorization for one actual external operation. A write
	// admission is durably recorded before dispatch, never reissued. Release
	// records transport return (not remote success/rollback).
	Admit(context.Context, bool) (func(), error)
}
type key struct{}

func With(ctx context.Context, g Gate) context.Context {
	if g == nil {
		return ctx
	}
	return context.WithValue(ctx, key{}, g)
}
func Admit(ctx context.Context, write bool) (func(), error) {
	g, ok := ctx.Value(key{}).(Gate)
	if !ok || g == nil {
		return func() {}, nil
	}
	return g.Admit(ctx, write)
}
func Check(ctx context.Context) error {
	g, ok := ctx.Value(key{}).(Gate)
	if !ok || g == nil {
		return nil
	}
	return g.Check(ctx)
}

// Reference carries only local job/transfer identifiers, never URLs or credentials.
type Reference struct{ JobID, TransferID, Operation string }
type refKey struct{}

func ReferenceFrom(ctx context.Context) Reference { r, _ := ctx.Value(refKey{}).(Reference); return r }
func WithReference(ctx context.Context, r Reference) context.Context {
	return context.WithValue(ctx, refKey{}, r)
}
