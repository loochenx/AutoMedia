package hotupdate

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"os"
	"os/exec"
	"os/signal"
	"syscall"
	"time"
)

// The immutable parent owns no database or HTTP listener. An ordinary exit
// cannot activate a staged release. Only a completed drain requests handoff.
var errActivationRollback = errors.New("candidate activation pointer could not be restored")

func Supervise(root, base, abi, backend, executable string) error {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	trial := false
	for {
		m, err := Open(root, base, abi, backend, trial)
		if err == nil {
			var activated bool
			var previous Release
			if trial {
				p, e := Open(root, base, abi, backend, false)
				if e != nil {
					return e
				}
				previous = p.Current()
			}
			activated, err = runChild(ctx, m, m.Binary(executable), trial, previous)
			if activated {
				trial = false
			}
		}
		if ctx.Err() != nil {
			return nil
		}
		if errors.Is(err, errActivationRollback) {
			return err
		}
		if trial {
			slog.Error("candidate unavailable, restarting previous release")
			if prev, e := Open(root, base, abi, backend, false); e == nil {
				prev.RecordFailure()
			}
			trial = false
			continue
		}
		var exit *exec.ExitError
		if errors.As(err, &exit) && exit.ExitCode() == SwitchExit {
			trial = true
			continue
		}
		return err
	}
}

func runChild(ctx context.Context, m *Manager, file string, trial bool, previous Release) (bool, error) {
	mode := "--worker"
	if trial {
		mode = "--candidate"
	}
	child := exec.Command(file, mode)
	child.Stdout, child.Stderr = os.Stdout, os.Stderr
	var ready, send *os.File
	var permit io.WriteCloser
	if trial {
		child.Env = append(os.Environ(), "AUTOMEDIA_HOTUPDATE_ACTIVATION_ACK=1")
		var err error
		ready, send, err = os.Pipe()
		if err != nil {
			return false, err
		}
		defer ready.Close()
		defer send.Close()
		child.ExtraFiles = []*os.File{send}
		permit, err = child.StdinPipe()
		if err != nil {
			return false, err
		}
		defer permit.Close()
	}
	if err := child.Start(); err != nil {
		return false, err
	}
	if trial {
		send.Close()
		readAck := func() <-chan bool {
			ack := make(chan bool, 1)
			go func() {
				var b [1]byte
				_, err := io.ReadFull(ready, b[:])
				ack <- err == nil && b[0] == 1
			}()
			return ack
		}
		awaitAck := func() bool {
			select {
			case ok := <-readAck():
				return ok && ctx.Err() == nil
			case <-ctx.Done():
				return false
			case <-time.After(40 * time.Second):
				return false
			}
		}
		// The old worker has drained. Commit the candidate pointer but keep
		// the previous release until recovery has completed and the child has
		// acknowledged it. No jobs or HTTP traffic are admitted meanwhile.
		if !awaitAck() || m.Commit() != nil {
			child.Process.Kill()
			return false, child.Wait()
		}
		rollback := func() (bool, error) {
			child.Process.Kill()
			waitErr := child.Wait()
			if err := m.RollbackActivation(previous); err != nil {
				return false, errors.Join(errActivationRollback, err)
			}
			if waitErr == nil {
				waitErr = ErrInvalid
			}
			return false, waitErr
		}
		if _, err := permit.Write([]byte{1}); err != nil {
			return rollback()
		}
		if !awaitAck() {
			return rollback()
		}
		if _, err := permit.Write([]byte{1}); err != nil {
			return rollback()
		}
		permit.Close()
		m.FinalizeActivation()
		_ = m.ClearFailure()
	}
	done := make(chan error, 1)
	go func() { done <- child.Wait() }()
	select {
	case err := <-done:
		return trial, err
	case <-ctx.Done():
		_ = child.Process.Signal(syscall.SIGTERM)
		return trial, <-done
	}
}

// The candidate cannot schedule work or accept requests until the parent
// acknowledges its validated boot and commits the pointer.
// AwaitCommitAndRecover runs recovery only after pointer commit permission.
// A new parent can roll back a failed recovery before admitting traffic. If
// the immutable parent predates the second acknowledgement, retain the original
// handshake (container replacement installs the new rollback-capable parent).
func AwaitCommitAndRecover(recover func() error) error {
	ready := os.NewFile(3, "ready")
	if ready == nil {
		return ErrInvalid
	}
	defer ready.Close()
	ack := func() error {
		_, err := ready.Write([]byte{1})
		return err
	}
	permit := func() error {
		var b [1]byte
		if _, err := io.ReadFull(os.Stdin, b[:]); err != nil || b[0] != 1 {
			return ErrInvalid
		}
		return nil
	}
	if err := ack(); err != nil {
		return err
	}
	if err := permit(); err != nil {
		return err
	}
	if err := recover(); err != nil {
		return err
	}
	if os.Getenv("AUTOMEDIA_HOTUPDATE_ACTIVATION_ACK") == "1" {
		if err := ack(); err != nil {
			return err
		}
		return permit()
	}
	return nil
}
