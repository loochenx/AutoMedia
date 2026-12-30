package pan115

import (
	"automedia/internal/adapter/storage"
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestReviewSelectedConflictingDirectoryIDAndTypes(t *testing.T) {
	for _, c := range []struct{ name, rows string }{
		{"duplicate fid key", `[{"fid":"101","fid":"202","cid":"0","n":"Fixture.S01E01.mkv"}]`},
		{"fractional ID", `[{"fid":101.0000000000000001,"cid":"0","n":"Fixture.S01E01.mkv"}]`},
		{"duplicate field hidden in unrelated row", `[{"fid":"101","cid":"0","n":"Fixture.S01E01.mkv"},{"cid":"303","cid":"101","n":"Folder"}]`},
		{"directory explicit cid and contradictory fid", `[{"fid":"101","cid":"0","n":"Fixture.S01E01.mkv"},{"fid":"999","cid":"101","file_type":0,"n":"directory"}]`},
		{"directory generic id contradicts cid", `[{"fid":"101","cid":"0","n":"Fixture.S01E01.mkv"},{"cid":"999","id":"101","n":"directory"}]`},
		{"malformed conflicting alternate id", `[{"fid":"101","cid":"0","file_id":"101,202","n":"Fixture.S01E01.mkv"}]`},
		{"malformed directory marker", `[{"fid":"101","cid":"0","is_dir":"dir","n":"Fixture.S01E01.mkv"}]`},
		{"contradictory alternative provider filename", `[{"fid":"101","cid":"0","n":"Fixture.S01E01.mkv","file_name":"Fixture.S01E02.mkv"}]`},
	} {
		t.Run(c.name, func(t *testing.T) {
			received := ""
			calls := 0
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/share/snap":
					calls++
					w.Write([]byte(`{"state":true,"data":{"list":` + c.rows + `}}`))
				case "/share/receive":
					r.ParseForm()
					received = r.Form.Get("file_id")
					w.Write([]byte(`{"state":true}`))
				default:
					t.Fatalf("unexpected call %s", r.URL.Path)
				}
			}))
			defer srv.Close()
			client := NewClient(ClientConfig{WebAPIBase: srv.URL}, NewCoordinator(0, nil))
			req := storage.AcquireRequest{Mode: storage.AcquireShareReceive, SourceURL: "code115://review", TargetDirID: "isolated"}
			_, err := client.AcquireSelectedShare(context.Background(), req, func(_ context.Context, files []storage.RemoteFile) ([]string, error) {
				for _, f := range files {
					if strings.HasSuffix(f.Name, ".S01E01.mkv") {
						return []string{f.RemoteID}, nil
					}
				}
				return nil, storage.ErrShareSelectionUnproven
			})
			if received != "" || err == nil || calls != 1 {
				t.Errorf("ambiguous provider snapshot led to POST: ID=%q error=%v snapshots=%d", received, err, calls)
			}
		})
	}
}
