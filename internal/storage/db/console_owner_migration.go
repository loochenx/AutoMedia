package db

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"strings"
)

const singletonConsoleOwner = "console/singleton/1"

// Both legacy operations were exclusively created by the real, singleton
// console-session endpoint. A mutable name was incorrectly used as permanent
// ownership. Migrate only structurally intact records from those two tables;
// never claim an empty/malformed historical binding or any player identity.
// Keeping the default empty is also safe for old binaries during rollback.
func migrateConsoleOperationOwners(ctx context.Context, db *sql.DB) error {
	c, err := db.Conn(ctx)
	if err != nil {
		return err
	}
	defer c.Close()
	if _, err = c.ExecContext(ctx, "BEGIN IMMEDIATE"); err != nil {
		return err
	}
	defer c.ExecContext(context.WithoutCancel(ctx), "ROLLBACK")
	for _, table := range []string{"strm_quarantine", "asset_restore_operation"} {
		var has int
		if err = c.QueryRowContext(ctx, `SELECT count(*) FROM pragma_table_info(?) WHERE name='owner_id'`, table).Scan(&has); err != nil {
			return err
		}
		if has == 0 {
			if _, err = c.ExecContext(ctx, `ALTER TABLE `+table+` ADD COLUMN owner_id TEXT NOT NULL DEFAULT '' CHECK(owner_id IN('','console/singleton/1'))`); err != nil {
				return err
			}
		}
		rows, err := c.QueryContext(ctx, `SELECT id,actor,principal,manifest,digest FROM `+table+` WHERE owner_id=''`)
		if err != nil {
			return err
		}
		var ids []string
		for rows.Next() {
			var id, actor, principal, manifest, digest string
			if err = rows.Scan(&id, &actor, &principal, &manifest, &digest); err != nil {
				rows.Close()
				return err
			}
			binding, e := hex.DecodeString(principal)
			op, opErr := hex.DecodeString(id)
			hash := sha256.Sum256([]byte(manifest))
			if opErr == nil && len(op) == 16 && hex.EncodeToString(op) == id && strings.TrimSpace(actor) != "" && e == nil && len(binding) == 32 && hex.EncodeToString(binding) == principal && json.Valid([]byte(manifest)) && digest == hex.EncodeToString(hash[:]) {
				ids = append(ids, id)
			}
		}
		err = rows.Err()
		rows.Close()
		if err != nil {
			return err
		}
		for _, id := range ids {
			if _, err = c.ExecContext(ctx, `UPDATE `+table+` SET owner_id=? WHERE id=? AND owner_id=''`, singletonConsoleOwner, id); err != nil {
				return err
			}
		}
		if _, err = c.ExecContext(ctx, fmt.Sprintf(`CREATE TRIGGER IF NOT EXISTS %s_console_owner_immutable BEFORE UPDATE OF owner_id ON %s WHEN OLD.owner_id!='' AND NEW.owner_id!=OLD.owner_id BEGIN SELECT RAISE(ABORT,'immutable console owner'); END`, table, table)); err != nil {
			return err
		}
	}
	_, err = c.ExecContext(ctx, "COMMIT")
	return err
}
