package pipeline

import "testing"

func TestOrthogonalStateTransitions(t *testing.T) {
	cases := []struct {
		name string
		from State
		to   State
		want bool
	}{
		{"search queued->running", State{StageSearch, StatusQueued}, State{StageSearch, StatusRunning}, true},
		{"search running->select queued", State{StageSearch, StatusRunning}, State{StageSelect, StatusQueued}, true},
		{"transfer failover->search queued", State{StageTransfer, StatusRunning}, State{StageSearch, StatusQueued}, true},
		{"deliver running->succeeded", State{StageDeliver, StatusRunning}, State{StageDeliver, StatusSucceeded}, true},
		{"illegal skip search->transfer", State{StageSearch, StatusRunning}, State{StageTransfer, StatusQueued}, false},
		{"terminal immutable", State{StageDeliver, StatusSucceeded}, State{StageSearch, StatusQueued}, false},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := CanTransition(tc.from, tc.to); got != tc.want {
				t.Fatalf("CanTransition(%+v -> %+v) = %v, want %v", tc.from, tc.to, got, tc.want)
			}
		})
	}
}

func TestWriteAheadIntentCrashRecovery(t *testing.T) {
	if got := RecoverAfterCrash(TransferSubmitting); got != TransferUnknownRemote {
		t.Fatalf("submitting must recover to unknown_remote, got %s", got)
	}
	if got := RecoverAfterCrash(TransferPolling); got != TransferPolling {
		t.Fatalf("polling should stay polling, got %s", got)
	}
}
