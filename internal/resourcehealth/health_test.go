package resourcehealth

import (
	"automedia/internal/storage/db"
	"context"
	"database/sql"
	"testing"
)

func TestExactKeysExpiryAndFailClosed(t *testing.T) {
	ctx := context.Background()
	d, e := db.OpenDualStore(ctx, t.TempDir())
	if e != nil {
		t.Fatal(e)
	}
	defer d.Close(ctx)
	const link = "code115://fixture?password=a"
	if e = d.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.Exec(`INSERT INTO discovered_resource(id,work_id,title,share_url,link_state,created_at,updated_at) VALUES('id','w','test',?,'permanent_invalid','1','1')`, link)
		return e
	}); e != nil {
		t.Fatal(e)
	}
	for _, tc := range []struct {
		exp  any
		dead bool
	}{{nil, true}, {"2001-01-01T00:00:00Z", false}, {"2099-01-01T00:00:00+08:00", true}, {"?", true}} {
		if e = d.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
			_, e := tx.Exec("INSERT OR REPLACE INTO link_negative_cache VALUES(?,'pansou_dead',?,'1')", link, tc.exp)
			return e
		}); e != nil {
			t.Fatal(e)
		}
		var projected string
		if e = d.Runtime.ReadDB().QueryRow("SELECT " + StateExpr + " FROM discovered_resource WHERE id='id'").Scan(&projected); e != nil {
			t.Fatal(e)
		}
		if b, e := IsDead(ctx, d.Runtime.ReadDB(), link, "w"); e != nil || b != tc.dead || (projected == Dead) != tc.dead {
			t.Fatalf("expiry=%v: %t %q %v", tc.exp, b, projected, e)
		}
		if b, e := IsDead(ctx, d.Runtime.ReadDB(), "code115://fixture?password=b", "w"); e != nil || b {
			t.Fatal("different link blocked", b, e)
		}
	}
	cancelled, cancel := context.WithCancel(ctx)
	cancel()
	if _, e := IsDead(cancelled, d.Runtime.ReadDB(), link, "w"); e == nil {
		t.Fatal("read error became eligibility")
	}
}
