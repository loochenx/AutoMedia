package api

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"automedia/internal/runtime/orchestrator"
)

func TestDeploymentManagedDriveReportsUnknownWithoutProbe(t *testing.T) {
	s := &Server{orch: orchestrator.New(nil, nil, nil, nil, orchestrator.Config{ShadowMode: false})}
	cases := []struct {
		method  string
		handler http.HandlerFunc
	}{
		{"GET", s.handleV6Drive115Folders}, {"POST", s.handleV6DriveTest}, {"POST", s.handleV6DriveCapabilitiesCheck},
	}
	for _, c := range cases {
		rr := httptest.NewRecorder()
		c.handler(rr, httptest.NewRequest(c.method, "/", nil))
		if rr.Code != http.StatusNotImplemented || strings.Contains(rr.Body.String(), `"ok":true`) {
			t.Fatalf("expected unsupported without a probe, got %d %s", rr.Code, rr.Body.String())
		}
	}
	rr := httptest.NewRecorder()
	s.handleV6SystemConnections(rr, httptest.NewRequest("GET", "/", nil))
	if !strings.Contains(rr.Body.String(), `"driveManagementMode":"deployment"`) {
		t.Fatal(rr.Body.String())
	}
}
