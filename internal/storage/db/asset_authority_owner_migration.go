package db

import (
	"context"
	"database/sql"
)

// Unpublished legacy/dev rows do not prove the stable console identity.
// Add only empty owner fields to existing records; never infer ownership
// from mutable actor strings. New real-session writes set the stable ID.
func migrateAssetAuthorityOwners(ctx context.Context, d *sql.DB) error {
	tx, e := d.BeginTx(ctx, nil)
	if e != nil {
		return e
	}
	defer tx.Rollback()
	for _, table := range []string{"asset_authority_event", "asset_authority_preview"} {
		var n int
		if e = tx.QueryRowContext(ctx, "SELECT count(*) FROM pragma_table_info(?) WHERE name='owner_id'", table).Scan(&n); e != nil {
			return e
		}
		if n == 0 {
			if _, e = tx.ExecContext(ctx, "ALTER TABLE "+table+" ADD COLUMN owner_id TEXT NOT NULL DEFAULT '' CHECK(owner_id IN('','console/singleton/1'))"); e != nil {
				return e
			}
		}
	}
	if _, e = tx.ExecContext(ctx, `CREATE UNIQUE INDEX IF NOT EXISTS asset_authority_event_owner_op ON asset_authority_event(owner_id,operation_id) WHERE owner_id<>'';
 CREATE TRIGGER IF NOT EXISTS asset_authority_event_stable_no_replace BEFORE INSERT ON asset_authority_event
 WHEN NEW.owner_id<>'' AND EXISTS(SELECT 1 FROM asset_authority_event WHERE owner_id=NEW.owner_id AND operation_id=NEW.operation_id)
 BEGIN SELECT RAISE(ABORT,'asset authority operation already recorded'); END;`); e != nil {
		return e
	}
	return tx.Commit()
}
