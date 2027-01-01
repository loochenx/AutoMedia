package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"

	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
	"automedia/internal/storage/schema"
)

func checkLocalSQL(t *testing.T, p *db.SingleWriterPool, q string) {
	t.Helper()
	if e := p.Write(t.Context(), func(c context.Context, tx *sql.Tx) error { _, e := tx.ExecContext(c, q); return e }); e != nil {
		t.Fatal(e)
	}
}
func realHTTP(t *testing.T, s *Server) func(string, string, string, int) map[string]any {
	t.Helper()
	ts := httptest.NewServer(s.Handler())
	t.Cleanup(ts.Close)
	c, csrf := authLoginFixture(t, s, "automedia", "automedia", true)
	return func(method, path, body string, code int) map[string]any {
		t.Helper()
		r, e := http.NewRequest(method, ts.URL+"/api/v1/"+path, strings.NewReader(body))
		if e != nil {
			t.Fatal(e)
		}
		r.AddCookie(c)
		r.Header.Set("X-CSRF-Token", csrf)
		res, e := ts.Client().Do(r)
		if e != nil {
			t.Fatal(e)
		}
		defer res.Body.Close()
		var out map[string]any
		data, _ := io.ReadAll(res.Body)
		if err := json.Unmarshal(data, &out); err != nil || res.StatusCode != code {
			t.Fatalf("%s %s: %d %s", method, path, res.StatusCode, data)
		}
		return out
	}
}
func TestConsoleNoticeUpgradeReadClearAndRestart(t *testing.T) {
	dir := t.TempDir()
	raw, e := sql.Open("sqlite", filepath.Join(dir, "runtime.db"))
	if e != nil {
		t.Fatal(e)
	}
	_, e = raw.Exec(schema.RuntimeV1 + ` INSERT INTO job_run(id,job_kind,status,created_at,updated_at) VALUES('old-job','test','failed','first','previous-proof-time'),('normal','test','succeeded','1','2');`)
	if e != nil {
		t.Fatal(e)
	}
	raw.Close()
	s, d := newAuthFixture(t, dir)
	call := realHTTP(t, s)
	get := func(path string) map[string]any { return call("GET", "notifications"+path, "", 200) }
	first := get("")
	item := first["items"].([]any)[0].(map[string]any)
	if first["unread"] != 1.0 || item["updatedAt"] != "previous-proof-time" || item["jobId"] != "job:old-job" {
		t.Fatal(first)
	}
	firstID := item["id"].(string)
	cut := int(first["through"].(float64))
	checkLocalSQL(t, d.Runtime, `UPDATE job_run SET updated_at='unrelated-poll' WHERE id='old-job';INSERT INTO acquisition_order(id,work_id,canonical_episode_id,trigger_type,stage,status,created_at,updated_at) VALUES('o','tv:1','e','subscription','select','waiting_user','old','newer');`)
	if r := get("?limit=1&offset=1"); r["total"] != 2.0 || r["items"].([]any)[0].(map[string]any)["id"] != firstID {
		t.Fatal(r)
	}
	for i := 0; i < 2; i++ {
		if r := call("POST", fmt.Sprintf("notifications/read?through=%d", cut), "", 200); r["unread"] != 1.0 {
			t.Fatal(r)
		}
	}
	newer := get("")["items"].([]any)[0].(map[string]any)["id"].(string)
	for i := 0; i < 2; i++ {
		if r := call("POST", "notifications/"+newer+"/read", "", 200); r["unread"] != 0.0 {
			t.Fatal(r)
		}
	}
	call("DELETE", "notifications/"+firstID, "", 200)
	call("DELETE", "notifications/"+firstID, "", 200)
	call("DELETE", "notifications/no-such", "", 404)
	checkLocalSQL(t, d.Runtime, `UPDATE acquisition_order SET stage='deliver',status='succeeded',updated_at='done' WHERE id='o';`)
	r := get("")
	if r["total"] != 2.0 || r["unread"] != 1.0 {
		t.Fatal(r)
	}
	call("POST", "notifications/clear", "", 200)
	call("POST", "notifications/clear", "", 200)
	call("GET", "jobs/media:o", "", 200)
	d.Close(t.Context())
	s2, d2 := newAuthFixture(t, dir)
	defer d2.Close(t.Context())
	q := realHTTP(t, s2)
	if r = q("GET", "notifications", "", 200); r["total"] != float64(0) {
		t.Fatal(r)
	}
	checkLocalSQL(t, d2.Runtime, `UPDATE job_run SET status='running',updated_at='4' WHERE id='old-job'; UPDATE job_run SET status='failed',updated_at='previous-proof-time' WHERE id='old-job';`)
	if r = q("GET", "notifications", "", 200); r["unread"] != 1.0 {
		t.Fatal(r)
	}
	checkLocalSQL(t, d2.Runtime, "DROP TABLE console_notice")
	q("GET", "notifications", "", 503)
	q("POST", "notifications/read", "", 503)
}
func TestRealHTTPNumberingIndependentEvidenceAndScopedReceipt(t *testing.T) {
	s, d := newAuthFixture(t, t.TempDir())
	defer d.Close(t.Context())
	s.AttachOrchestrator(orchestrator.New(d, nil, nil, nil, orchestrator.Config{}))
	call := realHTTP(t, s)
	checkLocalSQL(t, d.Core, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:11','tv',11,'示例','t');
 INSERT INTO media_episode(id,work_id,season_number,episode_number) VALUES('ep3','tv:11',1,3),('ep4','tv:11',1,4);
 INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,status,created_at,updated_at) VALUES('a','tv:11','ep3','file','formal','strm','active','1','1'),('unverified','tv:11','ep4','q','示例.S02E04','q','active','1','1');`)
	endpoint := "subscriptions/gaps/numbering-audit"
	if a := call("GET", endpoint, "", 200); a["state"] != "unverified" || a["unverified"] != 2.0 {
		t.Fatal(a)
	}
	checkLocalSQL(t, d.Core, `INSERT INTO asset_delivery_receipt VALUES('a','tv:11','ep3','o','tr','pan115','test-account','file','formal','strm','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','1');`)
	checkLocalSQL(t, d.Runtime, `INSERT INTO acquisition_order(id,work_id,canonical_episode_id,trigger_type,stage,status,created_at,updated_at) VALUES('o','tv:11','ep3','subscription','deliver','succeeded','1','1');
 INSERT INTO transfer_execution(id,transfer_mode,canonical_link_key,source_url,idempotency_key,isolated_dir_path,isolated_dir_cid,permit_json,received_files_json,state,created_at,updated_at) VALUES('tr','share_receive','k','test','key','tmp','cid','{"account":"test-account"}','[{"id":"file","name":"示例.S02E09.mkv","isDir":false,"state":"received"}]','ready','1','1');
 INSERT INTO order_transfer_link VALUES('o','tr');
 INSERT INTO discovered_resource(id,work_id,title,share_url,matched,resolve_reason,coverage_label,created_at,updated_at) VALUES
 ('r','tv:11','示例.S02E09','fixture',1,'manual_binding','S01E03','1','2'),('pack','tv:11','示例.S02E09-E12','fixture',1,'manual_binding','S01E03','1','2'),('guess','tv:11','示例.S02E09','fixture',1,'auto_match','S01E03','1','2');`)
	a := call("GET", endpoint+"?limit=1", "", 200)
	row := a["items"].([]any)[0].(map[string]any)
	if a["state"] != "partial" || a["checked"] != 1.0 || a["unverified"] != 1.0 || row["declaredEpisode"] != 9.0 || row["episode"] != 3.0 {
		t.Fatal(a)
	}
	call("GET", "jobs/media:"+row["taskId"].(string), "", 200)
	if a = call("GET", endpoint+"?offset=1", "", 200); a["total"] != 1.0 || len(a["items"].([]any)) != 0 {
		t.Fatal(a)
	}
	checkLocalSQL(t, d.Runtime, `UPDATE transfer_execution SET received_files_json='[{"id":"file","name":"示例.S01E03.mkv","isDir":false,"state":"received"}]'`)
	if a = call("GET", endpoint, "", 200); a["checked"] != 1.0 || a["total"] != 0.0 {
		t.Fatal(a)
	}
	checkLocalSQL(t, d.Runtime, `UPDATE transfer_execution SET permit_json='{"account":"other"}'`)
	if a = call("GET", endpoint, "", 200); a["checked"] != 0.0 {
		t.Fatal(a)
	}
	prev := "episode-identities/11/source-numbering-review"
	conf := "resources/r/source-numbering-review"
	p := call("GET", prev, "", 200)
	list := p["proposals"].([]any)
	if len(list) != 1 {
		t.Fatal(p)
	}
	token := list[0].(map[string]any)["token"].(string)
	body := fmt.Sprintf(`{"statementId":"r","token":%q}`, token)
	call("PUT", conf, `{"statementId":"r","token":"stale"}`, 409)
	for i := 0; i < 2; i++ {
		res := call("PUT", conf, body, 200)
		if res["transferAuthorized"] != false || res["rematched"] != 0.0 {
			t.Fatal(res)
		}
	}
	if p = call("GET", prev, "", 200); len(p["reviews"].([]any)) != 1 || p["proposals"].([]any)[0].(map[string]any)["pairs"].([]any)[0].(map[string]any)["alreadyConfirmed"] != true {
		t.Fatal(p)
	}
	call("DELETE", prev+"/"+token, "", 200)
	call("DELETE", prev+"/"+token, "", 200)
	call("PUT", conf, body, 409)
	checkLocalSQL(t, d.Runtime, `UPDATE discovered_resource SET updated_at='new' WHERE id='r'`)
	call("PUT", conf, body, 409)
	p = call("GET", prev, "", 200)
	token = p["proposals"].([]any)[0].(map[string]any)["token"].(string)
	checkLocalSQL(t, d.Core, `INSERT INTO migration_episode_evidence(subscription_id,subscription_created,work_id,season_number,episode_number,air_date,hold) VALUES('held','1','tv:11',1,3,'',1);`)
	call("PUT", conf, fmt.Sprintf(`{"statementId":"r","token":%q}`, token), 409)
	p = call("GET", prev, "", 200)
	if len(p["proposals"].([]any)) != 0 {
		t.Fatal(p)
	}
	var n int
	if e := d.Runtime.ReadDB().QueryRow("SELECT COUNT(*) FROM acquisition_order").Scan(&n); e != nil || n != 1 {
		t.Fatal(n, e)
	}
	checkLocalSQL(t, d.Core, "DROP TABLE asset_delivery_receipt")
	call("GET", endpoint, "", 503)
	checkLocalSQL(t, d.Runtime, "DROP TABLE resource_numbering_receipt")
	call("GET", prev, "", 503)
}
