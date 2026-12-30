//go:build darwin || linux

package offline

import (
	"os"

	"golang.org/x/sys/unix"
)

const guardedReadFlags = os.O_RDONLY | unix.O_NOFOLLOW | unix.O_NONBLOCK

type fileStamp struct{ sec, nsec int64 }

func stableStamp(f *os.File) (fileStamp, error) {
	var st unix.Stat_t
	if unix.Fstat(int(f.Fd()), &st) != nil || st.Mode&unix.S_IFMT != unix.S_IFREG || st.Nlink != 1 {
		return fileStamp{}, ErrGuard
	}
	return fileStamp{int64(st.Ctim.Sec), int64(st.Ctim.Nsec)}, nil
}
