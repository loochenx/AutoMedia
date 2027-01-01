package db

import (
	"crypto/sha256"
	"database/sql"
	"fmt"
	"path/filepath"
	"strings"
	"testing"

	"automedia/internal/storage/schema"
)

func TestConsoleOperationOwnerMigration(t *testing.T) {
	dir := t.TempDir()
	core, e := sql.Open("sqlite", filepath.Join(dir, "core.db"))
	if e != nil {
		t.Fatal(e)
	}
	// Exact candidate-era base tables without owner_id, not a newly empty DB.
	for _, ddl := range []string{strings.SplitN(schema.STRMQuarantine, "CREATE UNIQUE INDEX", 2)[0], strings.SplitN(schema.AssetRestore, "CREATE INDEX", 2)[0]} {
		if _, e = core.Exec(ddl); e != nil {
			t.Fatal(e)
		}
	}
	validManifest := `{"path":"/fixture-only.strm"}`
	digest := fmt.Sprintf("%x", sha256.Sum256([]byte(validManifest)))
	principal := strings.Repeat("a", 64)
	for i, item := range []struct{ actor, p, digest, owner string }{
		{"original-admin", principal, digest, singletonConsoleOwner},
		{"renamed-previous-admin", principal, digest, singletonConsoleOwner},
		{"", principal, digest, ""},
		{"unknown", "not-a-session-binding", digest, ""},
		{"unknown", principal, strings.Repeat("b", 64), ""},
	} {
		for _, table := range []string{"strm_quarantine", "asset_restore_operation"} {
			insert := "INSERT INTO " + table + "(id,actor,principal,root,path,manifest,digest,state,expiry,updated"
			extra := ""
			st := "held"
			if table == "asset_restore_operation" {
				insert += ",old_asset,current_asset"
				extra = ",'old','current'"
				st = "review"
			}
			insert += ") VALUES(?,?,?,'/fixture-root',?,?,?, ?,0,1" + extra + ")"
			if table == "asset_restore_operation" && i > 0 {
				st = "not_executed"
			}
			id := fmt.Sprintf("%032x", i+1)
			if _, e = core.Exec(insert, id, item.actor, item.p, fmt.Sprintf("/fixture-root/test-%d.strm", i), validManifest, item.digest, st); e != nil {
				t.Fatal(e)
			}
		}
	}
	core.Close()
	for reopen := 0; reopen < 2; reopen++ {
		d, e := OpenDualStore(t.Context(), dir)
		if e != nil {
			t.Fatal(e)
		}
		for _, table := range []string{"strm_quarantine", "asset_restore_operation"} {
			for i := 0; i < 5; i++ {
				var actor, owner, manifest, state string
				id := fmt.Sprintf("%032x", i+1)
				if e = d.Core.ReadDB().QueryRow("SELECT actor,owner_id,manifest,state FROM "+table+" WHERE id=?", id).Scan(&actor, &owner, &manifest, &state); e != nil {
					t.Fatal(e)
				}
				want := ""
				if i < 2 {
					want = singletonConsoleOwner
				}
				if owner != want || manifest != validManifest || i == 0 && actor != "original-admin" {
					t.Fatal(table, id, owner, manifest, actor)
				}
			}
			if _, e = d.Core.ReadDB().Exec("UPDATE "+table+" SET owner_id='' WHERE id=?", fmt.Sprintf("%032x", 1)); e == nil {
				t.Fatal("stable owner changed", table)
			}
		}
		if e = d.Close(t.Context()); e != nil {
			t.Fatal(e)
		}
	}
}
