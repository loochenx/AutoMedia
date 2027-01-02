package jobcenter

import (
	"context"
	"testing"
	"time"
)

func TestCenterStatsReportsLiveLanes(t *testing.T) {
	c := New(Config{ExpressWorkers: 1, UnattendedWorkers: 2, ExpressQueueSize: 4, BackgroundQueue: 4})
	c.Start(1, 2)
	defer func() { _ = c.Drain(context.Background()) }()

	started := make(chan struct{})
	release := make(chan struct{})
	if err := c.Submit(Job{
		ID:   "e1",
		Lane: LaneExpress,
		Run: func(context.Context) error {
			close(started)
			<-release
			return nil
		},
	}); err != nil {
		t.Fatal(err)
	}
	<-started
	if err := c.Submit(Job{
		ID:   "e2",
		Lane: LaneExpress,
		Run:  func(context.Context) error { return nil },
	}); err != nil {
		t.Fatal(err)
	}
	st := c.Stats()
	if !st.Started || st.Draining || st.Express.Slots != 1 || st.Unattended.Slots != 2 || st.Express.Running != 1 || st.Express.Queued != 1 {
		t.Fatalf("unexpected live stats: %+v", st)
	}
	close(release)
	if err := c.Drain(context.Background()); err != nil {
		t.Fatal(err)
	}
	after := c.Stats()
	if !after.Draining || after.Express.Running != 0 || after.Express.Queued != 0 {
		t.Fatalf("unexpected post-drain stats: %+v", after)
	}
	_ = time.Second
}
