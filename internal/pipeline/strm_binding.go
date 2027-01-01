package pipeline

import (
	"automedia/internal/adapter/strm"
	"automedia/internal/storage/pathmap"
	"path"
	"sync/atomic"
)

// deliveryStorage holds the actual root descriptor open across the whole
// transfer. The optional binding callback fences an effective executor/config
// replacement; merely saving next-boot settings doesn't change this binding.
type deliveryStorage struct {
	root    *strm.PinnedRoot
	valid   func() bool
	invalid atomic.Bool
	owned   bool
}

// PinStorageRoot begins the local portion of a delivery plan. Callers that
// have work before ExecuteBatch/DeliverVerified (e.g. read-only original
// directory inspection or multiple candidate attempts) keep this witness
// through that work instead of adopting a new mount when delivery begins.
func (e *Executor) PinStorageRoot() (*strm.PinnedRoot, error) {
	return strm.OpenPinnedRoot(e.paths.STRMRoot())
}

func (e *Executor) DeliveryPaths() pathmap.Config { return e.paths.DeliveryConfig() }
func (e *Executor) DeliveryTargetPath(t EpisodeOrderTarget, fileExt string) (string, error) {
	return e.paths.DeliverySTRM(path.Join(t.FormalDirPath, t.FormalFilenameBase+fileExt), t.LocalFolderTMDB)
}
func (d *deliveryStorage) close() {
	if d.owned {
		_ = d.root.Close()
	}
}

func (e *Executor) pinStorage(req BatchExecutionRequest) (*deliveryStorage, error) {
	p := req.StorageRoot
	owned := p == nil
	if owned {
		var err error
		p, err = e.PinStorageRoot()
		if err != nil {
			return nil, err
		}
	} else if !p.MatchesPath(e.paths.STRMRoot()) {
		return nil, strm.ErrRootChanged
	}
	d := &deliveryStorage{root: p, valid: req.StorageBindingValid, owned: owned}
	if err := d.check(); err != nil {
		d.close()
		return nil, err
	}
	return d, nil
}

func (d *deliveryStorage) check() error {
	if d.invalid.Load() || d.valid != nil && !d.valid() {
		d.invalid.Store(true)
		return strm.ErrRootChanged
	}
	if err := d.root.CheckIdentity(); err != nil {
		d.invalid.Store(true)
		return err
	}
	return nil
}

func (d *deliveryStorage) destination(local string) error {
	if err := d.check(); err != nil {
		return err
	}
	if err := d.root.CheckDestination(local); err != nil {
		return err
	}
	return d.check()
}
