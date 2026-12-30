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
func Supervise(root, base, abi, backend, executable string) error {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	trial := false
	for {
		m, err := Open(root, base, abi, backend, trial)
		if err == nil {
			var activated bool
			activated, err = runChild(ctx, m, m.Binary(executable), trial)
			if activated {
				trial = false
			}
		}
		if ctx.Err() != nil {
			return nil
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

func runChild(ctx context.Context, m *Manager, file string, trial bool) (bool, error) {
	mode := "--worker"
	if trial {
		mode = "--candidate"
	}
	child := exec.Command(file, mode)
	child.Stdout, child.Stderr = os.Stdout, os.Stderr
	var ready, send *os.File
	var permit io.WriteCloser
	if trial {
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
		ack := make(chan bool, 1)
		go func() {
			var b [1]byte
			_, err := io.ReadFull(ready, b[:])
			ack <- err == nil && b[0] == 1
		}()
		select {
		case ok := <-ack:
			if ok && ctx.Err() == nil && m.Commit() == nil {
				_ = m.ClearFailure()
				if _, err := permit.Write([]byte{1}); err != nil {
					child.Process.Kill()
					return true, child.Wait()
				}
				permit.Close()
				break
			}
			child.Process.Kill()
			return false, child.Wait()
		case <-ctx.Done():
			child.Process.Kill()
			return false, child.Wait()
		case <-time.After(40 * time.Second):
			child.Process.Kill()
			return false, child.Wait()
		}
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
func AwaitCommit() error {
	ready := os.NewFile(3, "ready")
	if ready == nil {
		return ErrInvalid
	}
	defer ready.Close()
	if _, err := ready.Write([]byte{1}); err != nil {
		return err
	}
	var b [1]byte
	if _, err := io.ReadFull(os.Stdin, b[:]); err != nil || b[0] != 1 {
		return ErrInvalid
	}
	return nil
}
