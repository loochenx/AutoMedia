package main

import (
	"automedia/internal/settings"
	"automedia/internal/storage/db"
	"context"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"

	tdcrypto "github.com/gotd/td/crypto"
	"github.com/gotd/td/session"
)

func fakeSession() string {
	var key tdcrypto.Key
	for i := range key {
		key[i] = byte(i)
	}
	id := key.ID()
	var m session.StorageMemory
	_ = (&session.Loader{Storage: &m}).Save(context.Background(), &session.Data{DC: 2, AuthKey: key[:], AuthKeyID: id[:], UserID: 1})
	raw, _ := m.Bytes(nil)
	return base64.StdEncoding.EncodeToString(raw)
}

func exampleProj() projection {
	rows := map[string]map[string]any{}
	keys := []string{}
	groups := []string{"telegram_channels", "external_sources", "operation_schedule", "inventory_schedule"}
	for i, n := range []int{19, 5, 3, 1} {
		for j := 0; j < n; j++ {
			id := fmt.Sprintf("test%d_%d", i, j)
			if i == 2 {
				id = []string{"subscription.reconcile", "resource.refresh", "temp.organize"}[j]
			}
			k := hash([]byte(groups[i] + "\x00" + id))
			rows[k] = map[string]any{"group": groups[i], "sourceId": id, "title": "test", "historicallyEnabled": j < 17, "enabled": false, "editVersion": 1}
			r := rows[k]
			switch i {
			case 0:
				r["peer"] = fmt.Sprint(10001 + j)
				r["username"], r["category"], r["sourceKind"], r["trust"] = fmt.Sprintf("alias%d", j), "cat", "public", 90
			case 1:
				r["sourceKind"], r["backupReference"], r["referenceDigest"] = "rss", fmt.Sprintf("external.%032x", j+1), strings.Repeat("a", 64)
			case 2:
				r["cron"], r["zone"] = []string{"*/30 * * * *", "15 */12 * * *", "40 4 * * *"}[j], "Asia/Shanghai"
			case 3:
				r["intervalSeconds"] = 900
			}
			keys = append(keys, k)
		}
	}
	sort.Strings(keys)
	raw, _ := json.Marshal(rows)
	b, _ := json.Marshal(map[string]any{"format": "recreate-disabled/2", "sourceDb": strings.Repeat("1", 64), "frozenDb": strings.Repeat("6", 64), "derivation": strings.Repeat("7", 64), "records": hash(raw), "keys": keys, "targetInstance": strings.Repeat("2", 64), "sourceConfig": strings.Repeat("3", 64), "sourceInstance": strings.Repeat("4", 64), "witness": strings.Repeat("5", 64), "zone": "Asia/Shanghai"})
	return projection{Scope: b, Records: raw}
}
func TestCopyOnlyRehearsalAndScope(t *testing.T) {
	ctx := context.Background()
	dir := t.TempDir()
	ds, e := db.OpenDualStore(ctx, dir)
	if e != nil {
		t.Fatal(e)
	}
	defer ds.Close(ctx)
	write := func(section, key, value string) {
		t.Helper()
		e := ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
			_, e := tx.ExecContext(ctx, "INSERT INTO app_config VALUES(?,?,?,'fixture')", section, key, value)
			return e
		})
		if e != nil {
			t.Fatal(e)
		}
	}
	write("runtime_settings", "v7", `{"telegramAPIId":"123","telegramAPIHash":"FAKE-APP-HASH"}`)
	if _, e := settings.New(ds.Core).Bootstrap(ctx, nil); e != nil {
		t.Fatal(e)
	}
	write("telegram_session", "mtproto", fakeSession())
	p := exampleProj()
	path, e := filepath.EvalSymlinks(filepath.Join(dir, "core.db"))
	if e != nil {
		t.Fatal(e)
	}
	invoke := func(p projection) (map[string]any, error) {
		req, _ := json.Marshal(p)
		out := new(strings.Builder)
		e := target(ctx, path, strings.NewReader(string(req)), out)
		if strings.Contains(out.String(), "FAKE") || strings.Contains(out.String(), "test0_") {
			t.Fatal("private data in reply")
		}
		var result map[string]any
		json.Unmarshal([]byte(out.String()), &result)
		return result, e
	}
	pre, e := invoke(p)
	if e != nil {
		t.Fatal(e)
	}
	ticket := pre["ticket"].(string)
	p.Approval = ticket
	// Rechecking the same approved scope after a real config revision change
	// must reject it, not silently create a new ticket.
	st, e := settings.New(ds.Core).Read(ctx)
	if e != nil {
		t.Fatal(e)
	}
	if _, e := settings.New(ds.Core).Apply(ctx, st.Revision, []settings.Change{{Key: "logBufferSize", Value: json.RawMessage("2010")}}); e != nil {
		t.Fatal(e)
	}
	if _, e := invoke(p); e == nil {
		t.Fatal("stale target accepted")
	}
	p.Approval = ""
	pre, e = invoke(p)
	if e != nil {
		t.Fatal(e)
	}
	p.Approval = pre["ticket"].(string)
	res, e := invoke(p)
	if e != nil || res["recreatedDisabled"] != float64(28) || res["replayWrites"] != float64(0) {
		t.Fatalf("isolated result missing: %v", e)
	}
	var count int
	if ds.Core.ReadDB().QueryRow("select count(*) from app_config where section in (?,?)", itemSec, rcptSec).Scan(&count) != nil || count != 0 {
		t.Fatal("input modified")
	}
	p.Approval = strings.Repeat("0", 64)
	if _, e := invoke(p); e == nil {
		t.Fatal("bad ticket allowed")
	}
	p.Approval = ticket
	copyOf := p
	copyOf.Records = []byte(strings.Replace(string(p.Records), `"enabled":false`, `"enabled":true`, 1))
	if _, e := invoke(copyOf); e == nil {
		t.Fatal("scope substitution allowed")
	}
	write("external_sources", "current", "{}")
	if _, e := invoke(p); e == nil {
		t.Fatal("collision allowed")
	}
	if _, e := os.Stat(path); e != nil {
		t.Fatal(e)
	}
}

func TestStrictRecordValidation(t *testing.T) {
	p := exampleProj()
	items, _, e := checkRows(p)
	if e != nil || len(items) != 28 {
		t.Fatal("valid scope rejected")
	}
	for _, r := range items {
		if !strings.Contains(r, `"provenance":"manual-v6-recreation"`) || !strings.Contains(r, `"originalTitle":"test"`) {
			t.Fatal("provenance missing")
		}
	}
	for _, x := range []struct {
		kind, field string
		value       any
	}{
		{"telegram_channels", "enabled", true},
		{"telegram_channels", "peer", "somebody"},
		{"telegram_channels", "sourceKind", "private"},
		{"external_sources", "sourceKind", "torznab"},
		{"external_sources", "referenceDigest", nil},
		{"external_sources", "url", "https://PRIVATE.fixture/token"},
		{"operation_schedule", "zone", "UTC"},
		{"operation_schedule", "cron", "* * * * *"},
		{"inventory_schedule", "intervalSeconds", 0},
	} {
		var rows map[string]map[string]any
		var scope map[string]any
		json.Unmarshal(p.Records, &rows)
		json.Unmarshal(p.Scope, &scope)
		for _, r := range rows {
			if r["group"] == x.kind {
				r[x.field] = x.value
				break
			}
		}
		raw, _ := json.Marshal(rows)
		scope["records"] = hash(raw)
		b, _ := json.Marshal(scope)
		if _, _, e := checkRows(projection{Scope: b, Records: raw}); e == nil {
			t.Fatalf("unsupported %s.%s entered scope", x.kind, x.field)
		}
	}
}

func TestProjectionRefusesUnreconciledVersionRestore(t *testing.T) {
	ctx := context.Background()
	dir := t.TempDir()
	ds, e := db.OpenDualStore(ctx, dir)
	if e != nil {
		t.Fatal(e)
	}
	defer ds.Close(ctx)
	e = ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, "INSERT INTO app_config VALUES('runtime_settings','v7','{\"telegramAPIId\":\"123\",\"telegramAPIHash\":\"FAKE-APP-HASH\"}','fixture')")
		return e
	})
	if e != nil {
		t.Fatal(e)
	}
	if _, e = settings.New(ds.Core).Bootstrap(ctx, nil); e != nil {
		t.Fatal(e)
	}
	e = ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		if _, e := tx.ExecContext(c, "INSERT INTO app_config VALUES('telegram_session','mtproto',?,'fixture')", fakeSession()); e != nil {
			return e
		}
		// A genuine interrupted-operation state is all this config tool must
		// know; no restore manifest/receipt is fabricated by the tool.
		_, e := tx.ExecContext(c, `INSERT INTO asset_restore_operation(id,actor,principal,root,path,old_asset,current_asset,manifest,digest,state,expiry,updated)
       VALUES('pending','fixture','fixture','/fixture','/fixture/a.strm','old','cur','{}',?,'review',1,1)`, strings.Repeat("a", 64))
		return e
	})
	if e != nil {
		t.Fatal(e)
	}
	path, e := filepath.EvalSymlinks(filepath.Join(dir, "core.db"))
	if e != nil {
		t.Fatal(e)
	}
	req, _ := json.Marshal(exampleProj())
	out := new(strings.Builder)
	if e = target(ctx, path, strings.NewReader(string(req)), out); e == nil {
		t.Fatal("offline config projection accepted unresolved restore")
	}
	var n int
	if e = ds.Core.ReadDB().QueryRow("SELECT count(*) FROM sqlite_master WHERE type='trigger' AND lower(tbl_name)='app_config'").Scan(&n); e != nil || n != 0 {
		t.Fatal("old trigger safety boundary altered", n, e)
	}
}
