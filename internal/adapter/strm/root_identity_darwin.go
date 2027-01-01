package strm

import (
	"fmt"
	"os"
	"syscall"
)

func rootBirth(f *os.File) (string, error) {
	info, e := f.Stat()
	if e != nil {
		return "", e
	}
	st, ok := info.Sys().(*syscall.Stat_t)
	if !ok || st.Birthtimespec.Sec <= 0 {
		return "", ErrRootChanged
	}
	return fmt.Sprintf("%d:%d", st.Birthtimespec.Sec, st.Birthtimespec.Nsec), nil
}
