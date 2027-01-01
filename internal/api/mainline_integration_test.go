package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestIntegratedScanAndHistoryKeepEvidenceIndependent(t *testing.T) {
	root := filepath.Join(t.TempDir(), "library")
	if err := os.Mkdir(root, 0700); err != nil {
		t.Fatal(err)
	}
	actual := filepath.Join(root, "existing.strm")
	if err := os.WriteFile(actual, []byte("synthetic local fixture"), 0600); err != nil {
		t.Fatal(err)
	}
	srv, ds, c, csrf := settingsHTTPWithLegacy(t, `{"localMediaRoot":`+mustJSONString(root)+`}`)
	if err := ds.Core.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
		if _, err := tx.Exec(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at)VALUES('w','tv',1,'Fixture','x'); INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date)VALUES('ep','w',1,1,'2020-01-01'); INSERT INTO subscription(id,work_id,status,created_at,updated_at)VALUES('sub','w','active','x','x')`); err != nil {
			return err
		}
		_, err := tx.Exec(`INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,status,provider_meta_json,created_at,updated_at) VALUES('asset','w','ep','remote','/existing',?,'active','{"ownership":"system"}','x','x')`, actual)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	call := func(m, p, b string, status int, has ...string) string {
		t.Helper()
		rec := configReq(srv, m, "/api/v1/"+p, b, c, csrf)
		if rec.Code != status {
			t.Fatalf("%s %s -> %d %s", m, p, rec.Code, rec.Body.String())
		}
		for _, part := range has {
			if !strings.Contains(rec.Body.String(), part) {
				t.Fatalf("%s missing %q: %s", p, part, rec.Body.String())
			}
		}
		return rec.Body.String()
	}
	call("GET", "subscriptions/sub", "", 200, `"inventoryState":"unavailable"`)
	scanRaw := call("POST", "assets/roots/root_default/scan", "", 202, `"status":"succeeded"`)
	var scan struct{ JobID, ScanID string }
	if err := json.Unmarshal([]byte(scanRaw), &scan); err != nil || scan.JobID == "" || scan.ScanID == "" {
		t.Fatal(scan, err)
	}
	call("GET", "assets/roots/root_default", "", 200, `"present":1`, `"isFresh":true`)
	call("GET", "subscriptions/sub", "", 200, `"inventoryState":"current"`, `"presentCount":1`)
	// Real disk presence is not a delivery authorization or wash binding.
	call("GET", "upgrade-assets", "", 200, `"hasReceipt":false`, `"ownership":"unknown"`, `"canBind":false`)
	call("GET", "upgrade-capabilities", "", 200, `"automaticAcquisition":false`, `"automaticReplacement":false`)
	original := call("GET", "jobs/"+scan.JobID, "", 200, scan.ScanID)
	call("POST", "jobs/clear-completed", "", 200, `"hiddenJobs":1`, `"deletedJobs":0`)
	if got := call("GET", "jobs/"+scan.JobID, "", 200, scan.ScanID); got != original {
		t.Fatal("read-only scan receipt changed")
	}
	call("GET", "jobs/track?ids=job:"+scan.JobID, "", 200, `"missingIds":[]`)
	call("GET", "assets/roots/root_default", "", 200, `"present":1`, `"isFresh":true`)
	if err := os.Rename(root, root+".detached"); err != nil {
		t.Fatal(err)
	}
	call("GET", "subscriptions/sub", "", 200, `"presentCount":0`)
	call("POST", "assets/roots/root_default/scan", "", 409, `"status":"failed"`)
	call("GET", "assets/roots/root_default", "", 200, `"isFresh":false`)
	call("GET", "upgrade-assets", "", 200, `"hasReceipt":false`, `"ownership":"unknown"`)
	var assets, receipts int
	if err := ds.Core.ReadDB().QueryRow(`SELECT (SELECT count(*) FROM media_asset WHERE status='active'),(SELECT count(*) FROM asset_delivery_receipt)`).Scan(&assets, &receipts); err != nil || assets != 1 || receipts != 0 {
		t.Fatal("inventory invented or deleted media authority", assets, receipts, err)
	}
}
