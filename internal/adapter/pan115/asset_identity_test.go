package pan115

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
)

func TestVerifySingleFileNoFallbackOrRiskRetry(t *testing.T) {
	var n atomic.Int32
	var response atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n.Add(1)
		if r.Method != "GET" || r.URL.Path != "/files/file" || r.URL.Query().Get("file_id") != "123" {
			t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
		}
		switch response.Load() {
		case 0:
			fmt.Fprint(w, `{"state":true,"data":[{"file_id":"123","parent_id":"34","file_name":"a.mkv","file_path":"/media/a.mkv","file_type":"1","file_size":100,"pick_code":"pc"}]}`)
		case 1:
			fmt.Fprint(w, `{"state":true,"data":[{"file_id":"wrong","parent_id":"34","file_name":"a.mkv","file_path":"/media/a.mkv","file_type":"1","file_size":100,"pick_code":"pc"}]}`)
		default:
			w.WriteHeader(429)
		}
	}))
	defer srv.Close()
	c := NewClient(ClientConfig{WebAPIBase: srv.URL, HTTPClient: srv.Client()}, NewCoordinator(0, nil))
	f, e := c.VerifySingleFile(context.Background(), "123")
	if e != nil || f.RemoteID != "123" || f.SizeBytes != 100 || f.Path != "/media/a.mkv" || n.Load() != 1 {
		t.Fatal(f, e, n.Load())
	}
	response.Store(1)
	if _, e = c.VerifySingleFile(context.Background(), "123"); e == nil || n.Load() != 2 {
		t.Fatal("accepted mismatched ID", e, n.Load())
	}
	response.Store(2)
	if _, e = c.VerifySingleFile(context.Background(), "123"); e == nil || n.Load() != 3 {
		t.Fatal("risk response not stopped", e, n.Load())
	}
	if _, e = c.VerifySingleFile(context.Background(), "123"); e == nil || n.Load() != 3 {
		t.Fatal("called after risk", e, n.Load())
	}
}
