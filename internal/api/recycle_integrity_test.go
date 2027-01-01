package api

import (
	"context"
	"database/sql"
	"fmt"
	"strings"
	"sync"
	"testing"

	"automedia/internal/runtime/orchestrator"
)

func TestRecycleAndOwnershipDoNotManufactureResults(t *testing.T) {
	s, ds, c, csrf := settingsHTTP(t)
	s.AttachOrchestrator(orchestrator.New(ds, nil, nil, nil, orchestrator.Config{ShadowMode: false}))
	ctx := context.Background()
	write := func(q string) {
		t.Helper()
		if err := ds.Core.Write(ctx, func(_ context.Context, tx *sql.Tx) error { _, e := tx.Exec(q); return e }); err != nil {
			t.Fatal(err)
		}
	}
	req := func(method, path, body string, code int, asserts ...string) string {
		t.Helper()
		w := configReq(s, method, "/api/v1/"+path, body, c, csrf)
		if w.Code != code {
			t.Fatalf("%s: %d %s", path, w.Code, w.Body.String())
		}
		for _, a := range asserts {
			if !strings.Contains(w.Body.String(), a) {
				t.Fatalf("%s missing %s: %s", path, a, w.Body.String())
			}
		}
		return w.Body.String()
	}
	write(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('w','tv',42,'fixture','x');
 INSERT INTO media_episode(id,work_id,season_number,episode_number) VALUES('e','w',1,1);
 INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,provider_meta_json,status,created_at,updated_at) VALUES
 ('old','w','e','f1','/old','/a','{}','replaced','x','x'),('new','w','e','f2','/new','/a','{"ownership":"system","transfer_id":"t","order_id":"o","delivery_account_binding":"a"}','active','x','x');
 INSERT INTO app_config VALUES('upgrade_rules','r','{"enabled":1}','x');`)
	const root = "recycle-entries/old/"
	const cmd = `{"operationId":"op1","version":1}`
	req("GET", "recycle-entries", "", 200, `"canRestore":false`, `"canKeep":true`)
	req("POST", root+"restore", cmd, 409)
	req("POST", root+"confirm", cmd, 409)
	req("GET", root+"operations/op1", "", 404)
	req("GET", "upgrade-assets", "", 200, `"hasReceipt":false`, `"ownership":"unknown"`, `"bindingVersion":null`, `"canBind":false`)
	req("POST", "upgrade-assets/new/bind", `{"ownership":"system","versionId":"new","confirm":true,"version":1}`, 409)
	req("GET", "upgrade-capabilities", "", 200, `"automaticReplacement":false`)
	// An old declaration must never become permission. Even a genuine receipt
	// does not grant ownership, and a changed file/account does not match it.
	write(`UPDATE media_asset SET provider_meta_json=json_set(provider_meta_json,'$.ownership','user') WHERE id='new'`)
	req("GET", "upgrade-assets", "", 200, `"declaredOwnership":"user"`, `"ownership":"unknown"`, `"hasReceipt":false`)
	write(`INSERT INTO asset_delivery_receipt VALUES('new','w','e','o','t','pan115','a','f2','/new','/a',printf('%064x',1),'x')`)
	req("GET", "upgrade-assets", "", 200, `"hasReceipt":true`, `"canBind":false`)
	if s.deliveryReceipt(ctx, "e", "o", "t") != "new" || s.deliveryReceipt(ctx, "e", "o", "other") != "" {
		t.Fatal("incorrect linked evidence")
	}
	write(`UPDATE media_asset SET provider_meta_json=json_set(provider_meta_json,'$.delivery_account_binding','changed') WHERE id='new'`)
	req("GET", "upgrade-assets", "", 200, `"hasReceipt":false`)
	write(`UPDATE media_asset SET remote_id='different',provider_meta_json=json_set(provider_meta_json,'$.delivery_account_binding','a') WHERE id='new'`)
	req("GET", "upgrade-assets", "", 200, `"hasReceipt":false`)

	// Replays share the same immutable envelope, including after navigating
	// back from a completed action; a different request cannot re-use its ID.
	out := req("POST", root+"keep", cmd, 200, `"state":"kept"`, `"result":{"id":"op1","version":2}`)
	if got := req("POST", root+"keep", cmd, 200); got != out {
		t.Fatal("non-idempotent replay", got, out)
	}
	if got := req("GET", root+"operations/op1?decision=keep&version=1", "", 200); got != out {
		t.Fatal("query does not return original receipt")
	}
	req("GET", root+"operations/op1?decision=restore&version=1", "", 409)
	req("POST", root+"keep", `{"operationId":"op1","version":2}`, 409)
	req("POST", root+"keep", `{"operationId":"next","version":2}`, 409)
	req("GET", "recycle-entries", "", 200, `"canKeep":false`)
	// Legacy metadata-only "success" must not change current file facts, rules or
	// play targets. Keep the original log intact, project it as unconfirmed.
	write(`UPDATE app_config SET value_json='{"state":"restored","version":2}' WHERE section='recycle_state' AND key='old';
 INSERT INTO app_config VALUES('recycle_ops','old:fake','{"id":"fake","entryId":"old","verb":"restore","state":"restored","version":2,"updatedAt":"x"}','x')`)
	req("GET", "storage/resources?view=recycle&entry=old", "", 200, `"state":"legacy_unverified"`, `"canKeep":false`, `"canRestore":false`)
	legacy := req("GET", root+"operations/fake?decision=restore&version=1", "", 200, `"state":"legacy_unverified"`, `"result":null`)
	if got := req("POST", root+"restore", `{"operationId":"fake","version":1}`, 200); got != legacy {
		t.Fatal("legacy replay changed the result")
	}
	var valid bool
	if err := ds.Core.ReadDB().QueryRow(`SELECT (SELECT status FROM media_asset WHERE id='old')='replaced' AND (SELECT status FROM media_asset WHERE id='new')='active' AND (SELECT value_json FROM app_config WHERE section='upgrade_rules')='{"enabled":1}'`).Scan(&valid); err != nil || !valid {
		t.Fatal("protected assets/rule changed", err)
	}
	// Different requests on one version: exactly one local acceptance.
	write(`INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,status,created_at,updated_at)
 VALUES('race','w','e','f3','/f3','/r','replaced','x','x')`)
	var wg sync.WaitGroup
	codes := make(chan int, 2)
	for i := 0; i < 2; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			codes <- configReq(s, "POST", "/api/v1/recycle-entries/race/keep", fmt.Sprintf(`{"operationId":"r%d","version":1}`, i), c, csrf).Code
		}(i)
	}
	wg.Wait()
	close(codes)
	seen := map[int]int{}
	for v := range codes {
		seen[v]++
	}
	if seen[200] != 1 || seen[409] != 1 {
		t.Fatal(seen)
	}
}
