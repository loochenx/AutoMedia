package api

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
)

func TestVersionCandidateRegisterAndRestoreRealHTTP(t *testing.T) {
	f := versionFixtureWithHistory(t, false) // current delivered entry only
	f.grant("cur", 1)
	r := f.req("POST", "upgrade-assets/cur/version-candidates/preview", `{"fileId":"123","grantVersion":2}`, 200)
	var p struct{ ID, Digest, CandidateAssetID string }
	if e := json.Unmarshal(r.Body.Bytes(), &p); e != nil || p.ID == "" || p.CandidateAssetID == "" {
		t.Fatal(r.Body.String(), e)
	}
	if !strings.Contains(r.Body.String(), `"evidenceSource":"operator_selected_file"`) || !strings.Contains(r.Body.String(), f.oldPath) {
		t.Fatal(r.Body.String())
	}
	var n int
	if e := f.q.d.Core.ReadDB().QueryRow("SELECT count(*) FROM version_candidate").Scan(&n); e != nil || n != 0 {
		t.Fatal(n, e)
	}
	f.req("POST", "upgrade-assets/cur/version-candidates/register", fmt.Sprintf(`{"operationId":%q,"digest":%q,"confirm":false}`, p.ID, p.Digest), 409)
	if len(f.snapshot.queried) != 1 {
		t.Fatal(f.snapshot.queried)
	}
	// Exact preview replay cannot produce another metadata query.
	f.req("POST", "upgrade-assets/cur/version-candidates/preview", `{"fileId":"123","grantVersion":2}`, 200)
	body := fmt.Sprintf(`{"operationId":%q,"digest":%q,"confirm":true}`, p.ID, p.Digest)
	f.req("POST", "upgrade-assets/cur/version-candidates/register", body, 200)
	f.req("POST", "upgrade-assets/cur/version-candidates/register", body, 200)
	f.req("GET", "upgrade-assets/cur/version-candidates/operations/"+p.ID, "", 200)
	f.checkAsset("cur", "active")
	f.checkAsset(p.CandidateAssetID, "replaced")
	qBytes(t, f.path, f.curBytes)
	if len(f.snapshot.queried) != 1 {
		t.Fatal("registered alternate queried repeatedly", f.snapshot.queried)
	}
	var delivery, prospective int
	if e := f.q.d.Core.ReadDB().QueryRow("SELECT (SELECT count(*) FROM asset_delivery_receipt),(SELECT count(*) FROM version_candidate)").Scan(&delivery, &prospective); e != nil || delivery != 1 || prospective != 1 {
		t.Fatal("fabricated delivery evidence", delivery, prospective, e)
	}
	r = f.req("GET", "recycle-entries", "", 200)
	if !strings.Contains(r.Body.String(), `"canPreview":true`) {
		t.Fatal(r.Body.String())
	}
	v := f.plan(p.CandidateAssetID, "cur", 1, 2)
	f.req("POST", "recycle-entries/"+p.CandidateAssetID+"/version-restore", confirmBody(v), 200)
	f.checkAsset(p.CandidateAssetID, "active")
	f.checkAsset("cur", "replaced")
	qBytes(t, f.path, f.oldBytes)
	f.q.rescan()
	f.grant(p.CandidateAssetID, 1)
	reverse := f.plan("cur", p.CandidateAssetID, 2, 2)
	f.req("POST", "recycle-entries/cur/version-restore", confirmBody(reverse), 200)
	qBytes(t, f.path, f.curBytes)
	f.checkAsset("cur", "active")
	if e := f.q.d.Core.ReadDB().QueryRow("SELECT (SELECT count(*) FROM asset_delivery_receipt),(SELECT count(*) FROM version_candidate)").Scan(&delivery, &prospective); e != nil || delivery != 1 || prospective != 1 {
		t.Fatal(delivery, prospective, e)
	}
}
func TestVersionCandidateRejectsUnknownHistoryAndDifferentEpisode(t *testing.T) {
	f := versionFixtureWithHistory(t, false)
	f.grant("cur", 1)
	// Historic identity without original provider binding cannot be treated as a newly selected file.
	f.write(`INSERT INTO media_asset(id,work_id,episode_id,provider,remote_id,remote_path,strm_path,status,created_at,updated_at)
 VALUES('unknown','w','e','pan115','123','/unknown','/other.strm','replaced','x','x')`)
	f.req("POST", "upgrade-assets/cur/version-candidates/preview", `{"fileId":"123","grantVersion":2}`, 409)
	if len(f.snapshot.queried) != 0 {
		t.Fatal("old unknown account queried")
	}
	f.write("DELETE FROM media_asset WHERE id='unknown'")
	bad := f.snapshot.files["123"]
	bad.Path = strings.Replace(bad.Path, "S01E01", "S01E02", 1)
	bad.Name = strings.Replace(bad.Name, "S01E01", "S01E02", 1)
	f.snapshot.files["123"] = bad
	f.req("POST", "upgrade-assets/cur/version-candidates/preview", `{"fileId":"123","grantVersion":2}`, 409)
	var count int
	if e := f.q.d.Core.ReadDB().QueryRow("SELECT count(*) FROM version_candidate").Scan(&count); e != nil || count != 0 {
		t.Fatal(count, e)
	}
	qBytes(t, f.path, f.curBytes)
}
