package pan115

import (
	"automedia/internal/adapter/storage"
	"context"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestReviewSourceSnapshotDeclaresDifferentShare(t *testing.T) {
	for _, raw := range []string{
		`{"state":true,"cid":"99","data":{"list":[{"fid":"101","cid":"0","n":"Fixture.S01E01.mkv"}]}}`,
		`{"state":true,"data":{"offset":100,"list":[{"fid":"101","cid":"0","n":"Fixture.S01E01.mkv"}]}}`,
		`{"state":true,"data":{"list":[{"fid":"101","cid":"0","parent_id":"99","n":"Fixture.S01E01.mkv"}]}}`,
		`{"state":true,"data":{"list":[{"fid":"101","cid":"0","shareCode":"other","n":"Fixture.S01E01.mkv"}]}}`,

		`{"state":true,"share_code":"other","data":{"list":[{"fid":"101","cid":"0","n":"Fixture.S01E01.mkv"}]}}`,
		`{"state":true,"share_code":"fixture","data":{"shareCode":"other","list":[{"fid":"101","cid":"0","n":"Fixture.S01E01.mkv"}]}}`,
	} {
		got := ""
		n := 0
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			switch r.URL.Path {
			case "/share/snap":
				n++
				if r.URL.Query().Get("share_code") != "fixture" {
					t.Errorf("incorrect request: %s", r.URL.RawQuery)
				}
				w.Write([]byte(raw))
			case "/share/receive":
				r.ParseForm()
				got = r.Form.Get("file_id")
				w.Write([]byte(`{"state":true}`))
			default:
				t.Error(r.URL.Path)
			}
		}))
		c := NewClient(ClientConfig{WebAPIBase: srv.URL}, NewCoordinator(0, nil))
		_, err := c.AcquireSelectedShare(context.Background(), storage.AcquireRequest{Mode: storage.AcquireShareReceive, SourceURL: "code115://fixture", TargetDirID: "isolated"}, func(context.Context, []storage.RemoteFile) ([]string, error) { return []string{"101"}, nil })
		srv.Close()
		if got != "" || err == nil || n != 1 {
			t.Errorf("snapshot from explicitly different share accepted: posted=%q err=%v calls=%d", got, err, n)
		}
	}
}
func TestReviewProtectedFileWithoutRootParentEvidence(t *testing.T) {
	var got string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/share/snap":
			w.Write([]byte(`{"state":true,"count":1,"data":[{"fid":"101","n":"Fixture.S01E01.mkv","s":"22"}]}`))
		case "/share/receive":
			r.ParseForm()
			got = r.Form.Get("file_id")
			w.Write([]byte(`{"state":true}`))
		default:
			t.Error(r.URL.Path)
		}
	}))
	defer srv.Close()
	c := NewClient(ClientConfig{WebAPIBase: srv.URL}, NewCoordinator(0, nil))
	_, err := c.AcquireSelectedShare(context.Background(), storage.AcquireRequest{Mode: storage.AcquireShareReceive, SourceURL: "code115://fixture", TargetDirID: "isolated"}, func(_ context.Context, f []storage.RemoteFile) ([]string, error) {
		if len(f) == 0 {
			return nil, storage.ErrShareSelectionUnproven
		}
		return []string{f[0].RemoteID}, nil
	})
	if got != "" || err == nil {
		t.Errorf("protected leaf missing root parent evidence: posted=%q err=%v", got, err)
	}
}
