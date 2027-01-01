package api

import (
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestWave6OrphanDoesNotDisownReceiptedPath(t *testing.T) {
	root := t.TempDir()
	s, d, cookie, csrf := settingsHTTPWithLegacy(t, `{"localMediaRoot":`+mustJSONString(root)+`}`)
	p := filepath.Join(root, "old.strm")
	if e := os.WriteFile(p, []byte("preserved\n"), 0600); e != nil {
		t.Fatal(e)
	}
	checkLocalSQL(t, d.Core, fmt.Sprintf(`insert into asset_delivery_receipt(asset_id,work_id,episode_id,order_id,transfer_id,provider,account_binding,remote_id,remote_path,strm_path,strm_digest,created_at) values('removed','w','e','o','tr','pan115','account','remote','/source','%s','%s','now')`, p, strings.Repeat("a", 64)))
	r := persistedAssetRoot{ID: "root_default", Path: root, BindingVersion: 1}
	if _, _, e := s.runAssetRootScan(t.Context(), r); e != nil {
		t.Fatal(e)
	}
	x, e := s.orphanPreview(t.Context())
	if e != nil {
		t.Fatal(e)
	}
	if x.Total != 0 || x.ProtectedTotal != 1 || x.DeleteSupported {
		t.Fatalf("retained delivery receipt path reported as %v, deleteSupported=%v", x.Items, x.DeleteSupported)
	}
	// Both user-visible entry points must preserve the historical protection:
	// an unrelated candidate is listed, the receipted path isn't, and neither
	// can be deleted through the currently read-only endpoint.
	unowned := filepath.Join(root, "candidate.strm")
	if err := os.WriteFile(unowned, []byte("unowned"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, _, err := s.runAssetRootScan(t.Context(), r); err != nil {
		t.Fatal(err)
	}
	resp := configReq(s, http.MethodGet, "/api/v1/system/strm/orphans", "", cookie, csrf)
	if e := json.Unmarshal(resp.Body.Bytes(), &x); e != nil || resp.Code != 200 || x.Total != 1 || x.ProtectedTotal != 1 || x.DeleteSupported || strings.Contains(resp.Body.String(), "old.strm") || !strings.Contains(resp.Body.String(), "candidate.strm") {
		t.Fatalf("orphan HTTP response %d %s %v", resp.Code, resp.Body.String(), e)
	}
	body, _ := json.Marshal(map[string][]string{"paths": {p, unowned}})
	if resp := configReq(s, http.MethodPost, "/api/v1/system/strm/orphans/delete", string(body), cookie, csrf); resp.Code != 409 {
		t.Fatal("unexpected delete response", resp.Code, resp.Body.String())
	}
	if b, e := os.ReadFile(p); e != nil || string(b) != "preserved\n" {
		t.Fatal("historical file changed", string(b), e)
	}
	if b, e := os.ReadFile(unowned); e != nil || string(b) != "unowned" {
		t.Fatal("candidate file changed", string(b), e)
	}
}

func TestWave7LocalConflictInboxDoesNotOfferSourceChoice(t *testing.T) {
	s, d, cookie, csrf := settingsHTTP(t)
	checkLocalSQL(t, d.Core, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('w','tv',999,'fixture','1');
 INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES('sub','w','active','1','1');
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('e','w',1,1,'2020-01-01');`)
	checkLocalSQL(t, d.Runtime, `INSERT INTO acquisition_order(id,work_id,canonical_episode_id,trigger_type,trigger_ref_id,stage,status,active_lock_key,failure_code,failure_reason,created_at,updated_at)
 VALUES('conflict','w','e','subscription','sub','transfer','waiting_user','e','local_strm_conflict','STRM 目标已有文件或目录未核实，未提交转存，请检查媒体目录','1','1');`)
	for _, id := range []string{"job:conflict", "media:conflict"} {
		resp := configReq(s, http.MethodGet, "/api/v1/reviews/inbox?decisionId="+id, "", cookie, csrf)
		body := resp.Body.String()
		if resp.Code != 200 || !strings.Contains(body, `"kind":"media"`) || !strings.Contains(body, `"reason":"local_strm_conflict"`) || strings.Contains(body, `"source_choice"`) || strings.Contains(body, `"transferReview":"files"`) {
			t.Fatal(resp.Code, body)
		}
	}
}
