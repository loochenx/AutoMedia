//go:build !darwin && !linux

package offline

import "os"

// Frozen-copy proofs are implemented on the supported NAS and Mac platforms.
const guardedReadFlags = os.O_RDONLY

type fileStamp struct{}

func stableStamp(*os.File) (fileStamp, error) { return fileStamp{}, ErrGuard }
