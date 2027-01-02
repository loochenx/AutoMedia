package logbuf

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"syscall"
)

const (
	defaultMaxLogBytes = 10 << 20 // 10 MiB
	defaultKeepFiles   = 5
)

// RotatingFileSink writes redacted JSON-line log entries to an owner-only rotating file.
type RotatingFileSink struct {
	mu        sync.Mutex
	path      string
	maxBytes  int64
	keepFiles int
	file      *os.File
	size      int64
	closed    bool
}

func NewRotatingFileSink(path string, maxBytes int64, keepFiles int) (*RotatingFileSink, error) {
	if maxBytes <= 0 {
		maxBytes = defaultMaxLogBytes
	}
	if keepFiles <= 0 {
		keepFiles = defaultKeepFiles
	}
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, err
	}
	f, err := openPrivateLog(path)
	if err != nil {
		return nil, err
	}
	var size int64
	if info, statErr := f.Stat(); statErr == nil {
		size = info.Size()
	}
	return &RotatingFileSink{
		path:      path,
		maxBytes:  maxBytes,
		keepFiles: keepFiles,
		file:      f,
		size:      size,
	}, nil
}

func openPrivateLog(path string) (*os.File, error) {
	f, e := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0600)
	if e != nil {
		return nil, e
	}
	info, e := f.Stat()
	if e != nil || !info.Mode().IsRegular() {
		f.Close()
		return nil, fmt.Errorf("unsafe log file")
	}
	if e = f.Chmod(0600); e != nil {
		f.Close()
		return nil, e
	}
	return f, nil
}

func (s *RotatingFileSink) Write(e Entry) error {
	e.Message = Redact(e.Message)
	e.Category = Redact(e.Category)
	line, err := json.Marshal(e)
	if err != nil {
		return err
	}
	line = append(line, '\n')

	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed || s.file == nil {
		return nil
	}
	if s.size > 0 && s.size+int64(len(line)) > s.maxBytes {
		if err := s.rotateLocked(); err != nil {
			return err
		}
	}
	n, err := s.file.Write(line)
	s.size += int64(n)
	return err
}

func (s *RotatingFileSink) rotateLocked() error {
	if s.file != nil {
		_ = s.file.Close()
		s.file = nil
	}
	oldest := fmt.Sprintf("%s.%d", s.path, s.keepFiles)
	_ = os.Remove(oldest)
	for i := s.keepFiles - 1; i >= 1; i-- {
		src := fmt.Sprintf("%s.%d", s.path, i)
		dst := fmt.Sprintf("%s.%d", s.path, i+1)
		_ = os.Rename(src, dst)
	}
	_ = os.Rename(s.path, fmt.Sprintf("%s.1", s.path))

	f, err := openPrivateLog(s.path)
	if err != nil {
		return err
	}
	s.file = f
	s.size = 0
	return nil
}

func (s *RotatingFileSink) Close(_ context.Context) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed {
		return nil
	}
	s.closed = true
	if s.file != nil {
		err := s.file.Close()
		s.file = nil
		return err
	}
	return nil
}
