package telegram

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/gotd/td/session"
)

type lifecycleStore struct {
	data         []byte
	readErr      error
	clearErr     error
	inWrite      chan struct{}
	releaseWrite chan struct{}
}

func (s *lifecycleStore) LoadSession(context.Context) ([]byte, error) { return s.data, s.readErr }
func (s *lifecycleStore) SaveSession(_ context.Context, b []byte) error {
	if s.inWrite != nil {
		close(s.inWrite)
		<-s.releaseWrite
	}
	s.data = b
	return nil
}
func (s *lifecycleStore) ClearSession(context.Context) error {
	if s.clearErr != nil {
		return s.clearErr
	}
	s.data = nil
	return nil
}

func TestTelegramLifecycleReadFailureNotMissing(t *testing.T) {
	s := &lifecycleStore{data: []byte("synthetic"), readErr: errors.New("fixture private detail")}
	a := &sessionStorageAdapter{store: s}
	if _, err := a.LoadSession(context.Background()); !errors.Is(err, ErrSessionRead) {
		t.Fatal("unreadable session treated as missing", err)
	}
	c := NewUserClient(s)
	c.RestoreIfSessionExists(context.Background(), 123, "synthetic", "ftp://invalid.invalid")
	if st := c.State(); st.Status != "failed" || st.LoggedIn || st.Error != ErrSessionRead.Error() {
		t.Fatal("restore suppressed error or proceeded")
	}
	s.readErr = nil
	s.data = nil
	if _, err := a.LoadSession(context.Background()); !errors.Is(err, session.ErrNotFound) {
		t.Fatal(err)
	}
}

func TestTelegramLifecycleLogoutFailureAndRetry(t *testing.T) {
	s := &lifecycleStore{data: []byte("fixture"), clearErr: errors.New("private store error")}
	c := NewUserClient(s)
	if err := c.Logout(context.Background()); !errors.Is(err, ErrSessionClear) {
		t.Fatal(err)
	}
	if st := c.State(); st.Status != "logout_failed" || st.LoggedIn || st.Error != ErrSessionClear.Error() {
		t.Fatal("incorrect state")
	}
	if _, err := c.StartQR(context.Background(), 123, "synthetic", ""); !errors.Is(err, ErrLogoutPending) {
		t.Fatal("login was not fenced")
	}
	s.clearErr = nil
	if err := c.Logout(context.Background()); err != nil {
		t.Fatal(err)
	}
	if len(s.data) != 0 || c.State().Status != "logged_out" {
		t.Fatal("retry did not revoke local session")
	}
}

func TestTelegramLifecycleClearFencesInFlightWrite(t *testing.T) {
	s := &lifecycleStore{data: []byte("fixture"), inWrite: make(chan struct{}), releaseWrite: make(chan struct{})}
	c := NewUserClient(s)
	run, cancel := context.WithCancel(context.Background())
	c.cancel = cancel
	c.runDone = run.Done()
	a := &sessionStorageAdapter{store: s, gate: &c.sessionMu, runCtx: run}
	written := make(chan error, 1)
	cleared := make(chan error, 1)
	go func() { written <- a.StoreSession(context.Background(), []byte("old")) }()
	<-s.inWrite
	go func() { cleared <- c.Logout(context.Background()) }()
	select {
	case <-run.Done():
	case <-time.After(time.Second):
		t.Fatal("logout did not cancel old run")
	}
	select {
	case <-cleared:
		t.Fatal("logout returned before old store write")
	default:
	}
	close(s.releaseWrite)
	if err := <-written; err != nil {
		t.Fatal(err)
	}
	if err := <-cleared; err != nil {
		t.Fatal(err)
	}
	if len(s.data) != 0 {
		t.Fatal("old write recreated session")
	}
	if err := a.StoreSession(context.Background(), []byte("old")); !errors.Is(err, context.Canceled) {
		t.Fatal("canceled generation wrote after clear")
	}
}

func TestTelegramLifecycleCancelledInitialQR(t *testing.T) {
	entered := make(chan struct{}, 10)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case entered <- struct{}{}:
		default:
		}
		<-r.Context().Done()
	}))
	defer srv.Close()
	c := NewUserClient(nil)
	defer c.stopLocked()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() { _, err := c.StartQR(ctx, 123, "synthetic", srv.URL); done <- err }()
	select {
	case <-entered:
	case <-time.After(time.Second):
		t.Fatal("fixture proxy not connected")
	}
	c.mu.RLock()
	rd := c.runDone
	c.mu.RUnlock()
	cancel()
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("cancel accepted")
		}
	case <-time.After(time.Second):
		t.Fatal("initial wait stuck")
	}
	select {
	case <-rd:
	case <-time.After(time.Second):
		t.Fatal("background attempt not canceled")
	}
}

func TestTelegramLifecycleDeliveredQRSurvivesRequestAndReplacement(t *testing.T) {
	c := NewUserClient(nil)
	run, stop := context.WithCancel(context.Background())
	defer stop()
	c.cancel = stop
	c.runDone = run.Done()
	c.state = AccountState{Status: "pending"}
	ready := make(chan error, 1)
	ready <- nil
	req, cancel := context.WithCancel(context.Background())
	if st, err := c.waitFirstQR(req, run, ready); err != nil || st.Status != "pending" {
		t.Fatal("mock first QR not delivered")
	}
	cancel()
	if run.Err() != nil {
		t.Fatal("successful request canceled QR flow")
	}
	// Replacement occurs before any old request-abort finalizer can execute.
	stop()
	replacement, stop2 := context.WithCancel(context.Background())
	defer stop2()
	c.mu.Lock()
	c.cancel = stop2
	c.runDone = replacement.Done()
	c.state = AccountState{Status: "pending"}
	c.mu.Unlock()
	c.finishUndeliveredQR(run, "fixture")
	if replacement.Err() != nil || c.State().Status != "pending" {
		t.Fatal("older request affected replacement")
	}
}
