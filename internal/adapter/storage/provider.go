package storage

import "context"

// RemoteFile represents a provider-agnostic file entry in cloud or local storage.
type RemoteFile struct {
	Provider     string            `json:"provider"`
	RemoteID     string            `json:"remote_id"`
	ParentID     string            `json:"parent_id"`
	Name         string            `json:"name"`
	Path         string            `json:"path"`
	SizeBytes    int64             `json:"size_bytes"`
	IsDir        bool              `json:"is_dir"`
	ProviderMeta map[string]string `json:"provider_meta,omitempty"`
}

// StorageProvider abstracts formal library and temp-directory operations so business
// logic is never hardwired to 115-specific IDs (enabling Quark, WebDAV, or local disk later).
type StorageProvider interface {
	Name() string
	EnsureDir(ctx context.Context, remotePath string) (dirID string, err error)
	ListRecursive(ctx context.Context, dirID string) ([]RemoteFile, error)
	MoveAndRename(ctx context.Context, fileID, targetDirID, newName string) error
	DeleteDir(ctx context.Context, dirID string) error
	DirectLink(ctx context.Context, fileID string) (string, error)
}

// AcquireMode identifies how an Acquirer brings content into an isolated temp directory.
type AcquireMode string

const (
	AcquireShareReceive    AcquireMode = "share_receive"
	AcquireOfflineDownload AcquireMode = "offline_download"
	AcquireLocalAdopt      AcquireMode = "local_adopt"
)

type AcquireRequest struct {
	Mode          AcquireMode
	SourceURL     string
	AccessCode    string
	TargetDirID   string
	IdempotencyID string
}

type AcquireResult struct {
	ProviderTaskID string
	Completed      bool
}

// Acquirer abstracts bringing external links/torrents into an isolated directory.
type Acquirer interface {
	Acquire(ctx context.Context, req AcquireRequest) (AcquireResult, error)
	PollOffline(ctx context.Context, providerTaskID string) (progress float64, done bool, err error)
}
