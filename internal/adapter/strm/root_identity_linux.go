package strm

import (
	"fmt"
	"os"

	"golang.org/x/sys/unix"
)

func rootBirth(f *os.File) (string, error) {
	var st unix.Statx_t
	if e := unix.Statx(int(f.Fd()), "", unix.AT_EMPTY_PATH|unix.AT_STATX_SYNC_AS_STAT, unix.STATX_BTIME, &st); e != nil {
		return "", e
	}
	if st.Mask&unix.STATX_BTIME == 0 || st.Btime.Sec <= 0 {
		return "", ErrRootChanged
	}
	return fmt.Sprintf("%d:%d", st.Btime.Sec, st.Btime.Nsec), nil
}
