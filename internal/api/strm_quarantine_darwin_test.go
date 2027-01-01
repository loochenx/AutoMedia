package api

import (
	"os/exec"
	"os/user"
	"testing"
)

func TestQuarantineRejectsExtendedACL(t *testing.T) {
	q := qFixtureNew(t)
	x := q.plan()
	u, e := user.Current()
	if e != nil {
		t.Fatal(e)
	}
	if out, e := exec.Command("/bin/chmod", "+a", u.Username+" allow read", q.path).CombinedOutput(); e != nil {
		t.Fatalf("fixture ACL: %v %s", e, out)
	}
	if r := q.confirm(x); r.Code != 409 {
		t.Fatal("ACL not rejected", r.Code, r.Body.String())
	}
	qBytes(t, q.path, strmPayload)
}
