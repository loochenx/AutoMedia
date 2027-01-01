// Package playerguard freezes player-subscription authority at job admission.
// The guard never upgrades a stale player's authority to admin after adoption.
package playerguard

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"errors"
	"log/slog"
	"os"
	"strings"
	"time"

	"automedia/internal/adapter/operationgate"
	"automedia/internal/storage/db"
)

type Scope struct {
	Subscription        string `json:"subscription"`
	Principal           string `json:"principal"`
	Revision            int64  `json:"revision"`
	PrincipalGeneration int64  `json:"principalGeneration"`
	Incarnation         string `json:"incarnation"`
	ProtocolBinding     string `json:"protocolBinding"`
}
type scopeKey struct{}

func ScopeFrom(ctx context.Context) *Scope {
	v, ok := ctx.Value(scopeKey{}).(Scope)
	if !ok {
		return nil
	}
	return &v
}

type Guard struct {
	core  *db.SingleWriterPool
	scope Scope
}

type queryer interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}

func Capture(ctx context.Context, core *db.SingleWriterPool, id string) (*Scope, error) {
	if core == nil {
		return nil, operationgate.ErrRevoked
	}
	return capture(ctx, core.ReadDB(), id)
}
func capture(ctx context.Context, q queryer, id string) (*Scope, error) {
	var a Scope
	a.Subscription = id
	var revision, generation sql.NullInt64
	var nonce, rawConfig, configTime sql.NullString
	var allowed sql.NullBool
	err := q.QueryRowContext(ctx, `SELECT p.principal_id,r.generation,d.generation,r.incarnation,(SELECT value_json FROM app_config WHERE section='player_subscriptions' AND key='protocol_v1'),(SELECT updated_at FROM app_config WHERE section='player_subscriptions' AND key='protocol_v1'),s.status='active' AND d.enabled=1 AND
  EXISTS(SELECT 1 FROM app_config c WHERE c.section='player_subscriptions' AND c.key='protocol_v1' AND CASE WHEN json_valid(c.value_json) THEN json_extract(c.value_json,'$.enabled')=1 AND json_extract(c.value_json,'$.autoFollow')=1 ELSE 0 END)
  FROM subscription s JOIN player_subscription_origin p ON p.subscription_id=s.id AND p.managed=0
  LEFT JOIN player_principal d ON d.id=p.principal_id LEFT JOIN player_authorization_revision r ON r.subscription_id=s.id WHERE s.id=?`, id).Scan(&a.Principal, &revision, &generation, &nonce, &rawConfig, &configTime, &allowed)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if strings.EqualFold(os.Getenv("AUTOMEDIA_AUTH_DISABLED"), "true") || os.Getenv("AUTOMEDIA_AUTH_DISABLED") == "1" {
		return nil, operationgate.ErrRevoked
	}
	if err != nil || !allowed.Valid || !allowed.Bool || !revision.Valid || revision.Int64 <= 0 || !generation.Valid || generation.Int64 <= 0 || !nonce.Valid || len(nonce.String) != 32 || !rawConfig.Valid || !configTime.Valid {
		return nil, operationgate.ErrRevoked
	}
	a.Revision = revision.Int64
	a.PrincipalGeneration = generation.Int64
	a.Incarnation = nonce.String
	h := sha256.Sum256([]byte(rawConfig.String + "\x00" + configTime.String))
	a.ProtocolBinding = hex.EncodeToString(h[:])
	return &a, nil
}

func Bind(ctx context.Context, core *db.SingleWriterPool, id string, scope *Scope) (context.Context, error) {
	current, e := Capture(ctx, core, id)
	if e != nil {
		return ctx, e
	}
	if current == nil && scope == nil {
		return ctx, nil
	}
	if current == nil || scope == nil || *current != *scope {
		return ctx, operationgate.ErrRevoked
	}
	return operationgate.With(context.WithValue(ctx, scopeKey{}, *scope), &Guard{core: core, scope: *scope}), nil
}
func (g *Guard) Check(ctx context.Context) error {
	current, e := Capture(ctx, g.core, g.scope.Subscription)
	if e != nil || current == nil || *current != g.scope {
		return operationgate.ErrRevoked
	}
	return nil
}
func (g *Guard) Admit(ctx context.Context, write bool) (func(), error) {
	// Linearize the exact authorization check with all cancellation/configuration
	// writes. Only this brief core transaction runs under the writer queue. A
	// write ticket is a durable already-admitted operation, not remote success.
	// Later revocation records it as in-flight; it cannot admit another request.
	var raw [16]byte
	if write {
		if _, e := rand.Read(raw[:]); e != nil {
			return nil, e
		}
	}
	id := hex.EncodeToString(raw[:])
	ref := operationgate.ReferenceFrom(ctx)
	if ref.Operation == "" {
		ref.Operation = "provider_write"
	}
	now := time.Now().UTC()
	err := g.core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		current, e := capture(ctx, tx, g.scope.Subscription)
		if e != nil || current == nil || *current != g.scope {
			return operationgate.ErrRevoked
		}
		if !write {
			return nil
		}
		if _, e = tx.ExecContext(ctx, `INSERT INTO player_operation_admission(id,subscription_id,principal_id,revision,incarnation,principal_generation,protocol_binding,operation_kind,job_id,transfer_id,admitted_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)`, id, g.scope.Subscription, g.scope.Principal, g.scope.Revision, g.scope.Incarnation, g.scope.PrincipalGeneration, g.scope.ProtocolBinding, ref.Operation, ref.JobID, ref.TransferID, now.Format(time.RFC3339Nano)); e != nil {
			return e
		}
		var found string
		if e = tx.QueryRowContext(ctx, `SELECT id FROM player_operation_admission WHERE id=? AND returned_at IS NULL AND revoked=0`, id).Scan(&found); e != nil {
			return e
		}
		// Bound audit growth; never discard an admission whose return is unknown.
		_, e = tx.ExecContext(ctx, `DELETE FROM player_operation_admission WHERE id IN(SELECT id FROM player_operation_admission WHERE returned_at IS NOT NULL AND returned_at<? ORDER BY returned_at LIMIT 100)`, now.Add(-30*24*time.Hour).Format(time.RFC3339Nano))
		return e
	})
	if err != nil {
		return nil, operationgate.ErrRevoked
	}
	if !write {
		return func() {}, nil
	}
	return func() {
		// Transport returning is not proof of actual remote success. Keep revoked
		// and unresolved receipts for the existing transfer ledger to decide.
		done, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
		defer cancel()
		if e := g.core.Write(done, func(c context.Context, tx *sql.Tx) error {
			_, e := tx.ExecContext(c, `UPDATE player_operation_admission SET returned_at=? WHERE id=? AND returned_at IS NULL`, time.Now().UTC().Format(time.RFC3339Nano), id)
			return e
		}); e != nil {
			slog.Warn("player operation transport return not recorded")
		}
	}, nil
}
