package pan115

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"automedia/internal/adapter/storage"
)

func TestM115EncodeProducesValidBase64(t *testing.T) {
	key, err := GenerateM115Key()
	if err != nil {
		t.Fatalf("GenerateM115Key failed: %v", err)
	}
	encoded, err := EncodeM115([]byte(`{"pickcode":"abc123"}`), key)
	if err != nil {
		t.Fatalf("EncodeM115 failed: %v", err)
	}
	if len(encoded) < 100 {
		t.Fatalf("unexpectedly short encoded payload: %d", len(encoded))
	}
}

func TestClientShareAcquireAndCircuitBreakerOn429(t *testing.T) {
	tripped := false
	coord := NewCoordinator(1*time.Millisecond, func(reason string) {
		tripped = true
	})

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/share/snap":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"state": true,
				"data": map[string]any{
					"list": []map[string]any{{"fid": "998877", "n": "EP01.mkv"}},
				},
			})
		case "/share/receive":
			_ = json.NewEncoder(w).Encode(map[string]any{"state": true})
		case "/files/getid":
			w.WriteHeader(http.StatusTooManyRequests)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	client := NewClient(ClientConfig{
		Cookie:     "UID=1; CID=2; SEID=3",
		WebAPIBase: srv.URL,
		ProAPIBase: srv.URL,
	}, coord)

	res, err := client.Acquire(context.Background(), storage.AcquireRequest{
		Mode:        storage.AcquireShareReceive,
		SourceURL:   "code115://sw3abc123?password=9999",
		TargetDirID: "cid-temp-1",
	})
	if err != nil {
		t.Fatalf("Acquire share failed: %v", err)
	}
	if !res.Completed || res.ProviderTaskID != "sw3abc123" {
		t.Fatalf("unexpected share acquire result: %+v", res)
	}

	// Trigger HTTP 429 on EnsureDir -> must trip global circuit breaker.
	_, err = client.EnsureDir(context.Background(), "/MediaTemp/_am_job_1")
	if !errors.Is(err, ErrRiskControl) {
		t.Fatalf("expected ErrRiskControl on 429, got %v", err)
	}
	if !tripped || !coord.State().Open {
		t.Fatalf("expected global risk circuit breaker to be open")
	}
}

func TestAmbiguousShareReceivePreservesIntent(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/share/snap":
			w.Write([]byte(`{"state":true,"data":{"list":[{"fid":"123"}]}}`))
		case "/share/receive":
			w.Write([]byte(`{"state":`))
		default:
			w.WriteHeader(404)
		}
	}))
	defer srv.Close()
	client := NewClient(ClientConfig{WebAPIBase: srv.URL}, NewCoordinator(0, nil))
	_, err := client.Acquire(context.Background(), storage.AcquireRequest{Mode: storage.AcquireShareReceive, SourceURL: "code115://sample", TargetDirID: "test"})
	if !errors.Is(err, ErrReceiveUnknown) {
		t.Fatalf("unconfirmed receive was retryable: %v", err)
	}
}

func TestSelectedShareReceivePostsOnlySnapshotLeafIDs(t *testing.T) {
	var posted string
	snapshots := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/share/snap":
			snapshots++
			w.Write([]byte(`{"state":true,"share_code":"fixture","cid":0,"data":{"shareCode":"fixture","offset":0,"list":[
     {"fid":9007199254740993,"n":"Exact.S01E01.mkv","cid":"0"},
     {"fid":"22","file_name":"Exact.S01E02.mkv","cid":"0","file_type":1},
     {"cid":"33","id":"33","file_type":0,"n":"Folder"}
   ]}}`))
		case "/share/receive":
			if err := r.ParseForm(); err != nil {
				t.Errorf("form: %v", err)
			}
			posted = r.Form.Get("file_id")
			w.Write([]byte(`{"state":true}`))
		default:
			t.Errorf("unexpected %s", r.URL.Path)
			w.WriteHeader(400)
		}
	}))
	defer srv.Close()
	c := NewClient(ClientConfig{WebAPIBase: srv.URL}, NewCoordinator(0, nil))
	request := storage.AcquireRequest{Mode: storage.AcquireShareReceive, SourceURL: "code115://fixture", TargetDirID: "isolated"}
	res, err := c.AcquireSelectedShare(context.Background(), request, func(_ context.Context, files []storage.RemoteFile) ([]string, error) {
		if len(files) != 2 || files[0].RemoteID != "9007199254740993" || files[1].RemoteID != "22" {
			t.Errorf("unsafe snapshot leaf set: %+v", files)
		}
		return []string{"9007199254740993"}, nil
	})
	if err != nil || !res.Completed || posted != "9007199254740993" || snapshots != 1 {
		t.Fatalf("selected share: %+v %v %q %d", res, err, posted, snapshots)
	}
	for _, ids := range [][]string{{"33"}, {"55"}, {"11", "11"}, {"11,22"}, {"987"}, {}} {
		posted = ""
		_, err = c.AcquireSelectedShare(context.Background(), request, func(context.Context, []storage.RemoteFile) ([]string, error) { return ids, nil })
		if !errors.Is(err, storage.ErrShareSelectionUnproven) || posted != "" {
			t.Fatalf("invalid IDs POSTed %v => %q, %v", ids, posted, err)
		}
	}
}

func TestReadSharePaginatesNonStrictOnly(t *testing.T) {
	var offsets []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/share/snap" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		off := r.URL.Query().Get("offset")
		offsets = append(offsets, off)
		list := make([]map[string]any, 0, 100)
		if off == "0" {
			for i := 0; i < 100; i++ {
				list = append(list, map[string]any{"fid": 1000 + i, "n": "EP.mkv"})
			}
		} else {
			for i := 0; i < 25; i++ {
				list = append(list, map[string]any{"fid": 2000 + i, "n": "EP.mkv"})
			}
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"state":      true,
			"share_code": "paged",
			"cid":        0,
			"data": map[string]any{
				"shareCode": "paged",
				"offset":    0,
				"count":     125,
				"list":      list,
			},
		})
	}))
	defer srv.Close()

	c := NewClient(ClientConfig{WebAPIBase: srv.URL}, NewCoordinator(0, nil))
	snap, err := c.readShare(context.Background(), storage.AcquireRequest{SourceURL: "code115://paged"}, false)
	if err != nil {
		t.Fatalf("non-strict readShare: %v", err)
	}
	ids := extractShareRootIDs(snap)
	if len(ids) != 125 || len(offsets) != 2 || offsets[0] != "0" || offsets[1] != "100" {
		t.Fatalf("expected 125 items across 2 pages, got len=%d offsets=%v", len(ids), offsets)
	}

	offsets = nil
	_, err = c.readShare(context.Background(), storage.AcquireRequest{SourceURL: "code115://paged"}, true)
	if err != nil {
		t.Fatalf("strict readShare: %v", err)
	}
	if len(offsets) != 1 || offsets[0] != "0" {
		t.Fatalf("strict readShare must only fetch first snapshot, got offsets=%v", offsets)
	}
}

func TestListFoldersAndProbeDirExists(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/files":
			if r.URL.Query().Get("cid") == "99" {
				_ = json.NewEncoder(w).Encode(map[string]any{
					"state": true,
					"path": []map[string]any{
						{"cid": "0", "name": "根目录"},
						{"cid": "99", "name": "Media"},
					},
					"data": []map[string]any{
						{"cid": "101", "n": "TV", "file_type": "0"},
						{"fid": "555", "cid": "99", "n": "movie.mkv", "file_type": "1"},
					},
				})
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"state": false, "error": "请先登录"})
		case "/files/getid":
			if r.URL.Query().Get("path") == "/Media" {
				_ = json.NewEncoder(w).Encode(map[string]any{"state": true, "id": "99"})
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"state": false, "error": "not found"})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	c := NewClient(ClientConfig{WebAPIBase: srv.URL}, NewCoordinator(0, nil))
	if _, err := c.ListFolders(context.Background(), "abc"); err == nil {
		t.Fatal("expected error for non-digit cid")
	}
	listing, err := c.ListFolders(context.Background(), "99")
	if err != nil {
		t.Fatalf("ListFolders: %v", err)
	}
	if listing.CurrentCID != "99" || listing.CurrentPath != "/Media" || len(listing.Crumbs) != 2 || len(listing.Folders) != 1 || listing.Folders[0].Name != "TV" {
		t.Fatalf("unexpected listing: %+v", listing)
	}
	if _, err := c.ListFolders(context.Background(), "0"); !errors.Is(err, ErrAuthExpired) {
		t.Fatalf("expected ErrAuthExpired, got %v", err)
	}
	exists, err := c.ProbeDirExists(context.Background(), "/Media")
	if err != nil || !exists {
		t.Fatalf("ProbeDirExists(/Media) = %v %v", exists, err)
	}
	exists, err = c.ProbeDirExists(context.Background(), "/Missing")
	if err != nil || exists {
		t.Fatalf("ProbeDirExists(/Missing) = %v %v", exists, err)
	}
}
