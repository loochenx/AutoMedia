package catalogrecovery

import (
	"context"
	"database/sql"
	"testing"

	"automedia/internal/storage/db"
)

func TestCreationInstantExactAndStrict(t *testing.T) {
	for _, tc := range []struct {
		a, b  string
		match bool
	}{
		{"2024-01-01T12:34:56.123450", "2024-01-01T12:34:56.12345Z", true},
		{"2024-01-01 12:34:56.123450", "2024-01-01T20:34:56.123450+08:00", true},
		{"2024-01-01T12:34:56+00:00", "2024-01-01T12:34:56.000000Z", true},
		{"2024-01-01T12:34:56.123450", "2024-01-01T12:34:56.123451Z", false},
		{"2024-01-01T12:34:56.123450001", "2024-01-01T12:34:56.123450002Z", false},
		{"2024-01-01T12:34:56.123450", "2024-01-01T12:34:56.12345+08:00", false},
		{"2024-01-01", "2024-01-01", false},
		{"not-a-timestamp", "not-a-timestamp", false},
		{"2024-02-30T12:34:56Z", "2024-02-30T12:34:56Z", false},
		{"2024-01-01T12:34:56.1234500001Z", "2024-01-01T12:34:56.1234500002Z", false},
		{"2024-01-01T12:34:56.123450-00:00", "2024-01-01T12:34:56.12345Z", false},
		{"2024-01-01T12:34:56+14:59", "2024-01-01T12:34:56+14:59", false},
		{"2024-01-01T12:34:56 CST", "2024-01-01T12:34:56 CST", false},
		{"2024-01-01T12:34:56,123450Z", "2024-01-01T12:34:56.123450Z", false},
	} {
		if got := sameCreationInstant(tc.a, tc.b); got != tc.match {
			t.Errorf("compare %q %q: got %t want %t", tc.a, tc.b, got, tc.match)
		}
	}
}

func TestProjectCreationTimeDoesNotOverrideIdentityOrScope(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)
	const sourceTime = "2024-01-01T12:34:56.123450"
	e := Episode{Sub: "sub", Work: "tv:74", Season: 1, Number: 5, Air: "2024-01-01", Created: sourceTime}
	err = ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, q := tx.Exec(`
          INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:74','tv',74,'fixture','x');
          INSERT INTO subscription(id,work_id,status,season_number,quality_policy_json,created_at,updated_at)
          VALUES('sub','tv:74','active',1,'{"start_episode":5}','2024-01-01T12:34:56.12345Z','x')`)
		if q != nil {
			return q
		}
		for _, tc := range []struct {
			created, status     string
			season, start, want int
			episode             Episode
		}{
			{"2024-01-01T12:34:56.12345Z", "active", 1, 5, 1, e},
			{"2024-01-01T12:34:56.123451Z", "active", 1, 5, 0, e},
			{"2024-01-01T12:34:56.12345Z", "paused", 1, 5, 0, e},
			{"2024-01-01T12:34:56.12345Z", "active", 2, 5, 0, e},
			{"2024-01-01T12:34:56.12345Z", "active", 1, 6, 0, e},
			{"2024-01-01T12:34:56.12345Z", "active", 1, 5, 0, Episode{Sub: "other", Work: e.Work, Season: 1, Number: 5, Air: e.Air, Created: e.Created}},
			{"2024-01-01T12:34:56.12345Z", "active", 1, 5, 0, Episode{Sub: e.Sub, Work: "tv:other", Season: 1, Number: 5, Air: e.Air, Created: e.Created}},
		} {
			_, q = tx.Exec("UPDATE subscription SET created_at=?,status=?,season_number=?,quality_policy_json=json_object('start_episode',?) WHERE id='sub'", tc.created, tc.status, tc.season, tc.start)
			if q != nil {
				return q
			}
			r, q := Project(ctx, tx, []Episode{tc.episode}, true)
			if q != nil || r.CatalogOnly != tc.want {
				t.Fatalf("unexpected projection %+v want %d err %v", r, tc.want, q)
			}
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
}
