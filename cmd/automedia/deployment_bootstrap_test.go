package main

import (
	"testing"
)

// A visible built-in root is a virtual default, not a recorded choice. Pair
// with the OCI smoke check: Dockerfile/Compose must not inject these defaults.
func TestFreshDeployDefaultsRemainUnsetAndBootstrapOnlyRunsOnce(t *testing.T) {
	data := t.TempDir()
	check := func(key, want string, state map[string]any) {
		t.Helper()
		fields := state["fields"].(map[string]any)
		f := fields[key].(map[string]any)
		if state[key] != want || f["source"] != "default" || f["state"] != "unset" || f["configured"] != false {
			t.Fatalf("%s: incorrect fresh deployment state", key)
		}
	}
	for _, extra := range [][]string{nil, {"AUTOMEDIA_CLOUD_MEDIA_ROOT=/unreviewed", "AUTOMEDIA_PAN115_UA=later-value"}} {
		base, stop := startSettingsWorker(t, data, extra...)
		state := fixtureRequest(t, "GET", base+"/api/v1/settings", "", 200)
		check("targetDir", "/Media", state)
		check("tempDir", "/MediaTemp", state)
		check("recycleDir", "/MediaRecycle", state)
		check("localMediaRoot", "/media", state)
		ua := state["fields"].(map[string]any)["pan115UserAgent"].(map[string]any)
		if ua["source"] != "default" || ua["configured"] != false {
			t.Fatal("a synthetic or late 115 identity input was imported")
		}
		stop()
	}
}
