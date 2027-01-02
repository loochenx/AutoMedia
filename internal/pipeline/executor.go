package pipeline

import (
	"automedia/internal/adapter/operationgate"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"path"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/storage"
	"automedia/internal/adapter/strm"
	"automedia/internal/identity"
	"automedia/internal/storage/pathmap"
)

var (
	ErrTargetScopeChanged         = errors.New("subscription target changed before delivery")
	ErrSpecNotMet                 = errors.New("wash file failed media spec verification")
	ErrTransferIdempotentConflict = errors.New("transfer idempotency key already active or completed")
	ErrOfflineAcquisitionUnproven = errors.New("offline acquisition lacks durable original account and task evidence")
	ErrUnknownRemotePending       = errors.New("transfer is in unknown_remote state and requires manual verification")
)

// MediaSpec describes verified technical properties used for wash/upgrade gating.
type MediaSpec struct {
	Resolution string
	HDRFormat  string
	BitDepth   int
}

type SpecVerifier interface {
	Verify(ctx context.Context, file storage.RemoteFile, target MediaSpec) (bool, MediaSpec, error)
}

type EmbyRefresher interface {
	RefreshPath(ctx context.Context, embyPath string) error
}

type EventPublisher interface {
	Publish(eventType string, payload any)
}

// IntentStore persists Write-Ahead Intents before external side effects.
type IntentStore interface {
	RecordSubmitting(ctx context.Context, transferID, idempotencyKey, isolatedDir string) error
	MarkTransferState(ctx context.Context, transferID string, state TransferState, errMsg string) error
}

// TransferLedgerStore is an optional extension of IntentStore for persisting source URLs,
// order-to-transfer links, and received file manifests.
type TransferLedgerStore interface {
	RecordDirectory(ctx context.Context, transferID, dirID string) error
	RecordTransferMeta(ctx context.Context, transferID, sourceURL, accessCode string, orderIDs []string) error
	RecordReceivedFiles(ctx context.Context, transferID string, files []storage.RemoteFile) error
}

// EpisodeOrderTarget describes one episode inside a coalesced transfer batch.
type EpisodeOrderTarget struct {
	OrderID            string
	CanonicalEpisodeID string
	FormalDirPath      string
	LocalFolderTMDB    int    // non-zero only for verified v6 NAS / v7 cloud directory pairs
	FormalFilenameBase string // without extension
	ReplaceRemoteID    string // non-empty for wash/upgrade replacement
	TargetSpec         *MediaSpec
}

type BatchExecutionRequest struct {
	TransferID     string
	IdempotencyKey string
	Lane           Lane
	SourceOrigin   string
	Mode           storage.AcquireMode
	SourceURL      string
	AccessCode     string
	WorkCtx        identity.WorkContext
	Targets        map[string]EpisodeOrderTarget // keyed by CanonicalEpisodeID
	RecycleDirPath string
	PlayBaseURL    string // fallback proxy play endpoint base when STRMURLBuilder is nil
	// STRMURLBuilder optionally builds a signed v6.8-compatible /redirect URL for each delivered file.
	STRMURLBuilder func(formalCloudPath string, file storage.RemoteFile) (string, error)
	BeforeReceive  func(context.Context) error
	BeforeMove     func(context.Context) error
	SelectedFiles  map[string]storage.RemoteFile
	ManualDecision *ManualDecision
	// OnEpisodeDelivered is invoked immediately after each episode's STRM is written so DB state stays consistent on partial failure.
	OnEpisodeDelivered func(ctx context.Context, del DeliveredEpisode) error
	// Optional subscription-only gate: local evidence, no provider calls.
	ValidateTarget func(ctx context.Context, target EpisodeOrderTarget) error
	// Query local history at the actual submission boundary. Whole-share
	// receive is forbidden when any protected coordinate of this work may
	// be present; only an exact subset from the existing snapshot is safe.
	RequireExactShareFiles func(context.Context) (bool, error)
	// StorageBindingValid checks the live effective delivery dependency, not
	// desired next-boot settings. It cannot grant overwrite/transfer authority.
	StorageBindingValid func() bool
	// Optional already-open plan root. The caller owns its lifetime.
	StorageRoot *strm.PinnedRoot
}

type DeliveredEpisode struct {
	OrderID             string
	CanonicalEpisodeID  string
	RemoteID            string
	Pickcode            string
	SizeBytes           int64
	FormalCloudPath     string
	LocalSTRMPath       string
	STRMDigest          string
	ReplacedOldID       string
	checkStorageBinding func() error
}

// CheckStorageBinding is valid only synchronously while the delivery owns its
// opened root. The receipt writer calls it before and inside the transaction.
// A detached historical value has no ability to open or retarget a root.
func (d DeliveredEpisode) CheckStorageBinding() error {
	if d.checkStorageBinding != nil {
		return d.checkStorageBinding()
	}
	return nil
}

type BatchExecutionResult struct {
	TransferState TransferState
	Delivered     []DeliveredEpisode
	SkippedFiles  []string
	FailedSpecs   []string
}

// Executor runs the unified Transfer -> Organize -> Deliver pipeline with:
// - Write-Ahead Intent safety (never overwrites active/unknown_remote/completed idempotency keys)
// - Isolated /MediaTemp/_am_job_<id>/ staging
// - Core 1 deterministic identity resolution on real filenames (never fabricates title prefixes)
// - Selective extraction & single-version deduplication per episode
// - Wash spec verification BEFORE touching existing formal files
// - Per-episode immediate persistence callback on partial batch failures
// - Atomic STRM write + targeted Emby refresh + /MediaRecycle rollback protection
type Executor struct {
	storage  storage.StorageProvider
	acquirer storage.Acquirer
	coord    *pan115.Coordinator
	paths    *pathmap.Resolver
	intents  IntentStore
	verifier SpecVerifier
	emby     EmbyRefresher
	events   EventPublisher
}

func NewExecutor(
	sp storage.StorageProvider,
	acq storage.Acquirer,
	coord *pan115.Coordinator,
	paths *pathmap.Resolver,
	intents IntentStore,
	verifier SpecVerifier,
	emby EmbyRefresher,
	events EventPublisher,
) *Executor {
	return &Executor{
		storage:  sp,
		acquirer: acq,
		coord:    coord,
		paths:    paths,
		intents:  intents,
		verifier: verifier,
		emby:     emby,
		events:   events,
	}
}

func (e *Executor) LocalBinding(remote, local string, tmdb int) (int, error) {
	return e.paths.LocalBinding(remote, local, tmdb)
}

func (e *Executor) ExecuteBatch(ctx context.Context, req BatchExecutionRequest) (res BatchExecutionResult, resultErr error) {
	ref := operationgate.ReferenceFrom(ctx)
	ref.TransferID = req.TransferID
	ctx = operationgate.WithReference(ctx, ref)
	res = BatchExecutionResult{
		TransferState: TransferPreparing,
		Delivered:     make([]DeliveredEpisode, 0),
		SkippedFiles:  make([]string, 0),
		FailedSpecs:   make([]string, 0),
	}

	if err := operationgate.Check(ctx); err != nil {
		return res, err
	}
	// Offline submissions lack a proven receive boundary, selected-file scope
	// and a durable provider task receipt. Stop before any provider/ledger I/O.
	if req.Mode == storage.AcquireOfflineDownload {
		return res, ErrOfflineAcquisitionUnproven
	}

	mount, err := e.pinStorage(req)
	if err != nil {
		return res, err
	}
	defer mount.close()
	// If a root change races a successful or failed provider operation, never
	// let an ordinary error/ready return hide the lost binding.
	mayHaveSubmitted := false
	defer func() {
		if rootErr := mount.check(); rootErr != nil {
			resultErr = errors.Join(resultErr, rootErr)
			// Real prior receipt facts remain in storage, but the lost mount
			// must not be returned as currently successful delivery.
			res.Delivered = res.Delivered[:0]
			if mayHaveSubmitted || res.TransferState == TransferUnknownRemote {
				e.markState(ctx, req.TransferID, TransferUnknownRemote, resultErr.Error())
				res.TransferState = TransferUnknownRemote
			}
		}
	}()
	// Manual decisions are local-adopt-only, exact leaf assignments.
	if req.ManualDecision != nil && (req.Mode != storage.AcquireLocalAdopt || len(req.Targets) != 1 || len(req.SelectedFiles) != 1 || req.ManualDecision.Validate == nil) {
		return res, ErrTargetScopeChanged
	}
	// Validate the entire plan before recording intent or contacting 115.
	for _, target := range req.Targets {
		name := target.FormalFilenameBase
		if name == "" || path.Base(name) != name || name == "." || name == ".." || path.Clean(target.FormalDirPath) != target.FormalDirPath {
			return res, pathmap.ErrOutsideRoot
		}
		if err := e.checkLocalDestination(mount, target); err != nil {
			return res, err
		}
	}
	needsSelection := func(ctx context.Context) (bool, error) {
		if req.RequireExactShareFiles == nil {
			return false, nil
		}
		needed, err := req.RequireExactShareFiles(ctx)
		if err != nil {
			return false, fmt.Errorf("%w: local historical evidence unavailable", storage.ErrShareSelectionUnproven)
		}
		if needed {
			// The history fence requires exact share selection because a share
			// might receive held episodes elsewhere in the same work. A confirmed
			// single existing inbox leaf never receives a share. This exception
			// still proves the canonical target, file and current order scope.
			if req.Mode == storage.AcquireLocalAdopt && req.ManualDecision != nil {
				for ep, file := range req.SelectedFiles {
					decided, ok := req.decidedCoordinate(ctx, file)
					target, found := req.Targets[ep]
					if !ok || decided != ep || !found || req.ValidateTarget == nil || req.ValidateTarget(ctx, target) != nil {
						return false, storage.ErrShareSelectionUnproven
					}
				}
				return false, nil
			}
			if _, ok := e.acquirer.(storage.SelectedShareAcquirer); !ok || req.Mode != storage.AcquireShareReceive {
				return false, storage.ErrShareSelectionUnproven
			}
		}
		return needed, nil
	}
	if _, err := needsSelection(ctx); err != nil {
		return res, err
	}
	if err := mount.check(); err != nil {
		return res, err
	}
	pri := pan115.PriorityP1Background
	if req.Lane == LaneExpress {
		pri = pan115.PriorityP05Express
	}

	isolatedDirPath := e.paths.IsolatedTempDir(req.TransferID)
	if req.Mode == storage.AcquireLocalAdopt {
		isolatedDirPath = e.InboxPath()
	}
	e.publish("order.stage", map[string]any{
		"transfer_id": req.TransferID,
		"lane":        req.Lane,
		"stage":       "transfer",
		"message":     "创建 115 任务隔离目录并提交转存",
	})

	// Step 1: Write-Ahead Intent persisted BEFORE calling external 115.
	if err := mount.check(); err != nil {
		return res, err
	}
	if e.intents != nil {
		if err := e.intents.RecordSubmitting(ctx, req.TransferID, req.IdempotencyKey, isolatedDirPath); err != nil {
			if errors.Is(err, ErrUnknownRemotePending) {
				res.TransferState = TransferUnknownRemote
			}
			return res, fmt.Errorf("record write-ahead intent: %w", err)
		}
		if ledger, ok := e.intents.(TransferLedgerStore); ok {
			orderIDs := make([]string, 0, len(req.Targets))
			for _, t := range req.Targets {
				if t.OrderID != "" {
					orderIDs = append(orderIDs, t.OrderID)
				}
			}
			if err := ledger.RecordTransferMeta(ctx, req.TransferID, req.SourceURL, req.AccessCode, orderIDs); err != nil {
				e.markState(ctx, req.TransferID, TransferFailed, err.Error())
				return res, err
			}
		}
	}

	if err := mount.check(); err != nil {
		e.markState(ctx, req.TransferID, TransferCancelled, err.Error())
		res.TransferState = TransferCancelled
		return res, err
	}
	if req.Mode == storage.AcquireLocalAdopt {
		// An adopted file may already exist remotely; do not blind retry
		// if the local mount changes during the claimed import.
		mayHaveSubmitted = true
		return e.adoptInbox(ctx, req, res, mount)
	}
	// Step 2: Create isolated temp dir under /MediaTemp/_am_job_<id>/
	var isolatedDirID string
	err = e.coord.Do(ctx, pri, func(c context.Context) error {
		if err := mount.check(); err != nil {
			return err
		}
		var dirErr error
		if err := operationgate.Check(c); err != nil {
			return err
		}
		isolatedDirID, dirErr = e.storage.EnsureDir(c, isolatedDirPath)
		return dirErr
	})
	if err != nil {
		e.markState(ctx, req.TransferID, TransferFailed, err.Error())
		res.TransferState = TransferFailed
		return res, err
	}

	// Always clean up isolated temp directory once transfer is settled.
	cleanupTemp := func() error {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
		defer cancel()
		if err := mount.check(); err != nil {
			return err
		}
		return e.coord.Do(cleanup, pan115.PriorityP2Maintenance, func(c context.Context) error {
			if err := mount.check(); err != nil {
				return err
			}
			if err := operationgate.Check(c); err != nil {
				return err
			}
			err := e.storage.DeleteDir(c, isolatedDirID)
			return errors.Join(err, mount.check())
		})
	}

	if ledger, ok := e.intents.(TransferLedgerStore); ok {
		if err := ledger.RecordDirectory(ctx, req.TransferID, isolatedDirID); err != nil {
			e.markState(ctx, req.TransferID, TransferFailed, err.Error())
			res.TransferState = TransferFailed
			cleanupTemp()
			return res, err
		}
	}

	validate := func(ctx context.Context, target EpisodeOrderTarget) error {
		if err := operationgate.Check(ctx); err != nil {
			return err
		}
		if req.ValidateTarget != nil {
			if err := req.ValidateTarget(ctx, target); err != nil {
				return fmt.Errorf("%w: %v", ErrTargetScopeChanged, err)
			}
		}
		return nil
	}
	// Step 3: Acquire content into isolated temp dir.
	var acqRes storage.AcquireResult
	enteredAcquire := false
	receiveBoundaryCrossed := false
	err = e.coord.Do(ctx, pri, func(c context.Context) error {
		// Check the complete, unchanged target set inside the paced remote
		// operation, immediately before submission. Never shrink this set under
		// an idempotency key computed for different targets.
		for _, target := range req.Targets {
			if err := validate(c, target); err != nil {
				return err
			}
			if err := e.checkLocalDestination(mount, target); err != nil {
				return err
			}
		}
		var aErr error
		acquireReq := storage.AcquireRequest{
			BeforeReceive: func(c context.Context) error {
				if err := operationgate.Check(c); err != nil {
					return err
				}
				for _, target := range req.Targets {
					if err := e.checkLocalDestination(mount, target); err != nil {
						return err
					}
				}
				if req.BeforeReceive != nil {
					if err := req.BeforeReceive(c); err != nil {
						return err
					}
				}
				if err := mount.check(); err != nil {
					return err
				}
				receiveBoundaryCrossed = true
				return nil
			}, Mode: req.Mode, SourceURL: req.SourceURL, AccessCode: req.AccessCode, TargetDirID: isolatedDirID, IdempotencyID: req.IdempotencyKey,
		}
		exact, err := needsSelection(c)
		if err != nil {
			return err
		}
		if err := mount.check(); err != nil {
			return err
		}
		if err := operationgate.Check(c); err != nil {
			return err
		}
		if exact || len(req.SelectedFiles) > 0 {
			selected, ok := e.acquirer.(storage.SelectedShareAcquirer)
			if !ok {
				return storage.ErrShareSelectionUnproven
			}
			enteredAcquire = true
			mayHaveSubmitted = true
			acqRes, aErr = selected.AcquireSelectedShare(c, acquireReq, func(snapshotCtx context.Context, files []storage.RemoteFile) ([]string, error) {
				// The provider account/share snapshot is in hand. Recheck the exact
				// target set against the current subscription, task ownership and hold.
				for _, target := range req.Targets {
					if err := validate(snapshotCtx, target); err != nil {
						return nil, err
					}
				}
				if err := mount.check(); err != nil {
					return nil, err
				}
				return selectProtectedFiles(snapshotCtx, req, files, validate)
			})
		} else {
			enteredAcquire = true
			mayHaveSubmitted = true
			acqRes, aErr = e.acquirer.Acquire(c, acquireReq)
		}
		return aErr
	})
	if rootErr := mount.check(); rootErr != nil {
		err = errors.Join(err, rootErr)
	}
	if err != nil {
		// If provider execution was entered and the root vanished, only
		// explicit evidence that receive was never sent may classify this
		// as preflight. In particular a mixed error must not mask ambiguity.
		if errors.Is(err, strm.ErrRootChanged) && enteredAcquire && (!errors.Is(err, pan115.ErrSharePreflight) || acqRes.Completed || acqRes.ProviderTaskID != "") {
			e.markState(ctx, req.TransferID, TransferUnknownRemote, err.Error())
			res.TransferState = TransferUnknownRemote
			return res, err
		}
		// Once the durable receive boundary has admitted a provider submission,
		// an untyped/mixed error is not evidence that it failed safely.
		if receiveBoundaryCrossed && !(errors.Is(err, pan115.ErrShareExpired) || errors.Is(err, pan115.ErrAccessCodeInvalid)) {
			e.markState(ctx, req.TransferID, TransferUnknownRemote, err.Error())
			res.TransferState = TransferUnknownRemote
			return res, err
		}
		if !enteredAcquire && (errors.Is(err, context.DeadlineExceeded) || errors.Is(err, context.Canceled)) {
			err = fmt.Errorf("%w: %w", pan115.ErrSharePreflight, err)
		}
		if errors.Is(err, pan115.ErrSharePreflight) || errors.Is(err, ErrTargetScopeChanged) || errors.Is(err, storage.ErrShareSelectionUnproven) || (!enteredAcquire && errors.Is(err, strm.ErrDestinationConflict)) {
			// No receive was sent. Never clean a directory after observed root loss.
			mayHaveSubmitted = false
			e.markState(ctx, req.TransferID, TransferCancelled, err.Error())
			res.TransferState = TransferCancelled
			cleanupTemp()
			return res, err
		}
		if errors.Is(err, pan115.ErrReceiveUnknown) || errors.Is(err, context.DeadlineExceeded) || errors.Is(err, context.Canceled) || (enteredAcquire && errors.Is(err, strm.ErrDestinationConflict)) {
			// Ambiguous timeout -> enter UNKNOWN_REMOTE manual reconciliation instead of blind retry.
			e.markState(ctx, req.TransferID, TransferUnknownRemote, err.Error())
			res.TransferState = TransferUnknownRemote
			return res, err
		}
		mayHaveSubmitted = false
		e.markState(ctx, req.TransferID, TransferFailed, err.Error())
		res.TransferState = TransferFailed
		cleanupTemp()
		return res, err
	}
	if !acqRes.Completed {
		// Never poll an account-wide offline queue automatically. A reply
		// which cannot yet prove the submitted content remains protected.
		e.markState(ctx, req.TransferID, TransferUnknownRemote, "provider completion not established")
		res.TransferState = TransferUnknownRemote
		return res, ErrUnknownRemotePending
	}

	// Once accepted, any interruption requires reconciliation against the original directory.
	defer func() {
		if resultErr != nil {
			e.markState(ctx, req.TransferID, TransferUnknownRemote, resultErr.Error())
			res.TransferState = TransferUnknownRemote
		}
	}()
	// Step 4: List files in isolated temp dir (100% owned by this transfer).
	var files []storage.RemoteFile
	for attempt := 0; attempt < 3; attempt++ {
		if attempt > 0 {
			select {
			case <-ctx.Done():
				return res, ctx.Err()
			case <-time.After(time.Duration(attempt) * 350 * time.Millisecond):
			}
		}
		err = e.coord.Do(ctx, pri, func(c context.Context) error {
			if err := mount.check(); err != nil {
				return err
			}
			var listErr error
			if err := operationgate.Check(c); err != nil {
				return err
			}
			files, listErr = e.storage.ListRecursive(c, isolatedDirID)
			return listErr
		})
		if err != nil {
			return res, err
		}
		if len(files) > 0 {
			break
		}
	}
	if len(files) == 0 {
		return res, fmt.Errorf("%w: 原目录暂未出现文件，已保留", ErrUnknownRemotePending)
	}
	if ledger, ok := e.intents.(TransferLedgerStore); ok && len(files) > 0 {
		if err := ledger.RecordReceivedFiles(ctx, req.TransferID, files); err != nil {
			return res, err
		}
	}

	e.publish("order.stage", map[string]any{
		"transfer_id": req.TransferID,
		"lane":        req.Lane,
		"stage":       "organize",
		"message":     "正在二次校验集数并移动入正式目录",
	})

	res, err = e.deliverFiles(ctx, req, res, files, pri, validate, mount)
	if err != nil {
		return res, err
	}
	if len(req.SelectedFiles) > len(res.Delivered) {
		return res, fmt.Errorf("%w: 所选文件尚未全部出现", ErrUnknownRemotePending)
	}
	return e.completeBatch(ctx, req, res, cleanupTemp, mount)
}

// STRM basename does not depend on which video extension a selected file uses.
// ReplaceRemoteID is not proof of ownership of an existing local STRM. The
// current write gate cannot authenticate an existing local replacement, so
// fail closed rather than treating a wash flag as local overwrite permission.
func (e *Executor) checkLocalDestination(mount *deliveryStorage, target EpisodeOrderTarget) error {
	local, err := e.paths.DeliverySTRM(path.Join(target.FormalDirPath, target.FormalFilenameBase+".mkv"), target.LocalFolderTMDB)
	if err != nil {
		return err
	}
	return mount.destination(local)
}

func (e *Executor) deliverFiles(ctx context.Context, req BatchExecutionRequest, res BatchExecutionResult, files []storage.RemoteFile, pri pan115.Priority, validate func(context.Context, EpisodeOrderTarget) error, mount *deliveryStorage) (BatchExecutionResult, error) {
	// Prefer largest video file when a single pack contains multiple versions of the same episode.
	sortedFiles := make([]storage.RemoteFile, len(files))
	copy(sortedFiles, files)
	sort.SliceStable(sortedFiles, func(i, j int) bool {
		return sortedFiles[i].SizeBytes > sortedFiles[j].SizeBytes
	})

	handledEpisodes := make(map[string]bool)

	// Step 5: Organize (Core 1 deterministic resolution + selective extraction + per-ep dedupe + wash spec check).
	for _, f := range sortedFiles {
		if err := mount.check(); err != nil {
			return res, err
		}
		if f.IsDir || !isVideoFileName(f.Name) {
			continue
		}
		resolved := identity.ResolveDeterministically(req.WorkCtx, identity.ResolveInput{
			SourceOrigin: req.SourceOrigin,
			RawText:      f.Name,
		})
		if !resolved.Matched && resolved.Reason == "title_mismatch" && f.Path != "" && f.Path != f.Name {
			// Exact parent identity only; never parse the whole path as a title.
			if dir := path.Dir(f.Path); dir != "." && dir != "/" {
				if identity.NumberOnlyFilename(f.Name) {
					resolved = identity.ResolveParentWithNumberedEpisode(req.WorkCtx, req.SourceOrigin, dir, f.Name)
				} else {
					resolved = identity.ResolveParentWithBareEpisode(req.WorkCtx, req.SourceOrigin, dir, f.Name)
				}
			}
		}

		if req.ManualDecision != nil {
			ep, ok := req.decidedCoordinate(ctx, f)
			if !ok {
				return res, ErrTargetScopeChanged
			}
			resolved = identity.ResolveResult{Matched: true, CanonicalEpisodeID: ep}
		}
		if !resolved.Matched {
			res.SkippedFiles = append(res.SkippedFiles, f.Name)
			continue
		}
		target, wanted := req.Targets[resolved.CanonicalEpisodeID]
		if !wanted {
			// Selective extraction: never touch or overwrite already-owned episodes.
			res.SkippedFiles = append(res.SkippedFiles, f.Name)
			continue
		}
		if len(req.SelectedFiles) > 0 {
			expected, ok := req.SelectedFiles[resolved.CanonicalEpisodeID]
			if !ok || expected.Name != f.Name || expected.SizeBytes != f.SizeBytes {
				continue
			}
		}
		if handledEpisodes[resolved.CanonicalEpisodeID] {
			// Deduplicate multiple versions of the same episode inside a single batch.
			res.SkippedFiles = append(res.SkippedFiles, f.Name)
			continue
		}

		// Wash safety gate: verify media specs INSIDE temp dir BEFORE touching existing formal file.
		if target.TargetSpec != nil && e.verifier != nil {
			ok, _, vErr := e.verifier.Verify(ctx, f, *target.TargetSpec)
			if vErr != nil || !ok {
				res.FailedSpecs = append(res.FailedSpecs, resolved.CanonicalEpisodeID)
				continue
			}
		}

		// Ensure formal target directory and move+rename into formal library.
		if err := validate(ctx, target); err != nil {
			return res, err
		}
		ext := filepath.Ext(f.Name)
		newName := target.FormalFilenameBase + ext
		formalCloudPath := path.Join(target.FormalDirPath, newName)
		localSTRM, err := e.paths.DeliverySTRM(formalCloudPath, target.LocalFolderTMDB)
		if err != nil {
			return res, err
		}
		if err := mount.destination(localSTRM); err != nil {
			return res, err
		}
		var playURL string
		if req.STRMURLBuilder != nil {
			playURL, err = req.STRMURLBuilder(formalCloudPath, f)
			if err != nil {
				return res, err
			}
		} else {
			id := strings.TrimSpace(f.ProviderMeta["pickcode"])
			if id == "" && f.Provider != "pan115" {
				id = f.RemoteID
			}
			if id == "" || req.PlayBaseURL == "" {
				return res, fmt.Errorf("缺少播放地址或文件提取码，未移动文件")
			}
			playURL = strings.TrimRight(req.PlayBaseURL, "/") + "/" + id
		}
		var formalDirID string
		err = e.coord.Do(ctx, pri, func(c context.Context) error {
			if err := mount.destination(localSTRM); err != nil {
				return err
			}
			var dErr error
			if err := operationgate.Check(c); err != nil {
				return err
			}
			formalDirID, dErr = e.storage.EnsureDir(c, target.FormalDirPath)
			return dErr
		})
		if err != nil {
			return res, err
		}

		err = e.coord.Do(ctx, pri, func(c context.Context) error {
			if err := validate(c, target); err != nil {
				return err
			}
			if err := mount.destination(localSTRM); err != nil {
				return err
			}
			if req.ManualDecision != nil {
				if ep, ok := req.decidedCoordinate(c, f); !ok || ep != target.CanonicalEpisodeID {
					return ErrTargetScopeChanged
				}
			}
			if req.BeforeMove != nil {
				if err := req.BeforeMove(c); err != nil {
					return err
				}
			}
			if err := mount.destination(localSTRM); err != nil {
				return err
			}
			if err := operationgate.Check(c); err != nil {
				return err
			}
			return e.storage.MoveAndRename(c, f.RemoteID, formalDirID, newName)
		})
		if err != nil {
			return res, err
		}

		// Step 6: Deliver — atomic .strm write + targeted Emby refresh.
		if err := validate(ctx, target); err != nil {
			return res, err
		}
		if err := mount.check(); err != nil {
			return res, err
		}
		publishRef := operationgate.ReferenceFrom(ctx)
		publishRef.Operation = "strm_publish"
		releasePublish, permitErr := operationgate.Admit(operationgate.WithReference(ctx, publishRef), true)
		if permitErr != nil {
			return res, permitErr
		}
		digest, err := mount.root.WriteNewWithDigest(localSTRM, playURL)
		releasePublish()
		if err != nil {
			return res, err
		}

		if err := mount.check(); err != nil {
			return res, err
		}
		if e.emby != nil && operationgate.Check(ctx) == nil {
			if embyPath, mErr := e.paths.LocalSTRMToEmby(localSTRM); mErr == nil {
				if rErr := e.emby.RefreshPath(ctx, embyPath); rErr != nil {
					slog.Warn("emby refresh failed", "path", embyPath, "error", rErr)
					e.publish("emby.refresh_failed", map[string]any{"path": embyPath, "error": rErr.Error()})
				}
			}
		}

		if err := mount.check(); err != nil {
			return res, err
		}
		// Step 7: Wash atomic replacement — ONLY after new STRM is live, move old file to /MediaRecycle.
		replacedOld := ""
		if target.ReplaceRemoteID != "" && req.RecycleDirPath != "" {
			var recycleDirID string
			if rErr := e.coord.Do(ctx, pri, func(c context.Context) error {
				if err := mount.check(); err != nil {
					return err
				}
				var dErr error
				if err := operationgate.Check(c); err != nil {
					return err
				}
				recycleDirID, dErr = e.storage.EnsureDir(c, req.RecycleDirPath)
				return dErr
			}); rErr == nil {
				if mErr := e.coord.Do(ctx, pri, func(c context.Context) error {
					if err := mount.check(); err != nil {
						return err
					}
					if err := operationgate.Check(c); err != nil {
						return err
					}
					return e.storage.MoveAndRename(c, target.ReplaceRemoteID, recycleDirID, "replaced_"+target.ReplaceRemoteID+ext)
				}); mErr == nil {
					replacedOld = target.ReplaceRemoteID
				}
			}
		}

		if err := mount.check(); err != nil {
			return res, err
		}
		pc := ""
		if f.ProviderMeta != nil {
			pc = f.ProviderMeta["pickcode"]
		}
		del := DeliveredEpisode{
			OrderID:             target.OrderID,
			CanonicalEpisodeID:  resolved.CanonicalEpisodeID,
			RemoteID:            f.RemoteID,
			Pickcode:            pc,
			SizeBytes:           f.SizeBytes,
			FormalCloudPath:     formalCloudPath,
			LocalSTRMPath:       localSTRM,
			STRMDigest:          digest,
			ReplacedOldID:       replacedOld,
			checkStorageBinding: mount.check,
		}
		handledEpisodes[resolved.CanonicalEpisodeID] = true
		if req.OnEpisodeDelivered != nil {
			if cbErr := req.OnEpisodeDelivered(ctx, del); cbErr != nil {
				res.Delivered = append(res.Delivered, del)
				return res, cbErr
			}
		}
		res.Delivered = append(res.Delivered, del)
		if err := mount.check(); err != nil {
			return res, err
		}
	}

	return res, mount.check()
}

// DeliverVerified uses an already received file. It cannot submit a share or
// clean a directory, including on failure.
func (e *Executor) DeliverVerified(c context.Context, req BatchExecutionRequest, f storage.RemoteFile) (resultErr error) {
	if req.ValidateTarget == nil || len(req.Targets) != 1 || f.RemoteID == "" || f.ProviderMeta["pickcode"] == "" {
		return ErrTargetScopeChanged
	}
	mount, err := e.pinStorage(req)
	if err != nil {
		return err
	}
	defer mount.close()
	defer func() {
		if err := mount.check(); err != nil {
			resultErr = errors.Join(resultErr, err)
		}
	}()
	for _, target := range req.Targets {
		if err := e.checkLocalDestination(mount, target); err != nil {
			return err
		}
	}
	result, err := e.deliverFiles(c, req, BatchExecutionResult{}, []storage.RemoteFile{f}, pan115.PriorityP05Express, req.ValidateTarget, mount)
	if err != nil {
		return err
	}
	if len(result.Delivered) != 1 {
		return ErrTargetScopeChanged
	}
	return mount.check()
}

func (e *Executor) completeBatch(ctx context.Context, req BatchExecutionRequest, res BatchExecutionResult, cleanupTemp func() error, mount *deliveryStorage) (BatchExecutionResult, error) {
	// Step 8: Clean isolated temp directory (also removes unwanted extra files from multi-ep pack).
	if err := mount.check(); err != nil {
		return res, err
	}
	if err := cleanupTemp(); err != nil {
		if errors.Is(err, strm.ErrRootChanged) || errors.Is(err, operationgate.ErrRevoked) {
			return res, err
		}
		e.markState(ctx, req.TransferID, TransferReady, "文件核对完成，临时目录清理失败")
		res.TransferState = TransferReady
		return res, nil
	}
	if err := mount.check(); err != nil {
		return res, err
	}
	reason := ""
	if len(res.Delivered) == 0 {
		reason = "转存文件未匹配目标分集"
	}
	e.markState(ctx, req.TransferID, TransferCleaned, reason)
	res.TransferState = TransferCleaned
	if err := mount.check(); err != nil {
		return res, err
	}

	if len(res.Delivered) > 0 {
		e.publish("express.ready", map[string]any{
			"transfer_id":     req.TransferID,
			"lane":            req.Lane,
			"count":           len(res.Delivered),
			"delivered_count": len(res.Delivered),
			"work_title":      req.WorkCtx.Title,
			"message":         fmt.Sprintf("%s 已入库 %d 集", req.WorkCtx.Title, len(res.Delivered)),
		})
	}
	return res, nil
}

func (e *Executor) markState(ctx context.Context, transferID string, state TransferState, errMsg string) {
	if e.intents != nil {
		_ = e.intents.MarkTransferState(context.WithoutCancel(ctx), transferID, state, errMsg)
	}
}

func (e *Executor) publish(eventType string, payload any) {
	if e.events != nil {
		e.events.Publish(eventType, payload)
	}
}

func isVideoFileName(name string) bool {
	switch strings.ToLower(filepath.Ext(strings.TrimSpace(name))) {
	case ".mkv", ".mp4", ".avi", ".mov", ".ts", ".m2ts", ".flv", ".wmv", ".webm", ".iso", ".rmvb":
		return true
	default:
		return false
	}
}

// InspectOriginal lists only a previously bound transfer directory. It cannot create a
// directory, submit a transfer, move files or infer a failed transfer from an empty list.
func (e *Executor) InboxPath() string {
	return path.Join(path.Dir(e.paths.IsolatedTempDir("scope")), "人工入库")
}
func (e *Executor) InspectInbox(ctx context.Context) ([]storage.RemoteFile, error) {
	reader, ok := e.storage.(interface {
		InspectInbox(context.Context, string) ([]storage.RemoteFile, error)
	})
	if !ok {
		return nil, errors.New("无法读取人工入库目录")
	}
	var files []storage.RemoteFile
	err := e.coord.Do(ctx, pan115.PriorityP05Express, func(c context.Context) error {
		var err error
		files, err = reader.InspectInbox(c, e.InboxPath())
		return err
	})
	return files, err
}

// The shared inbox is never a disposable staging directory. Re-read and
// compare the confirmed leaf immediately before the first remote move.
func (e *Executor) adoptInbox(ctx context.Context, req BatchExecutionRequest, res BatchExecutionResult, mount *deliveryStorage) (BatchExecutionResult, error) {
	fail := func(err error) (BatchExecutionResult, error) {
		res.TransferState = TransferFailed
		e.markState(ctx, req.TransferID, TransferFailed, err.Error())
		return res, err
	}
	if len(req.SelectedFiles) != 1 || len(req.Targets) != 1 || req.ValidateTarget == nil {
		return fail(ErrTargetScopeChanged)
	}
	files, err := e.InspectInbox(ctx)
	if err != nil {
		return fail(err)
	}
	seenIDs := map[string]bool{}
	for _, f := range files {
		if f.RemoteID != "" && seenIDs[f.RemoteID] {
			return fail(ErrTargetScopeChanged)
		}
		seenIDs[f.RemoteID] = true
	}
	for _, f := range files {
		ep, ok := ManualCoordinate(req.WorkCtx, f)
		if req.ManualDecision != nil {
			ep, ok = req.decidedCoordinate(ctx, f)
		}
		expected, selected := req.SelectedFiles[ep]
		if !ok || !selected || expected.RemoteID != f.RemoteID || expected.ParentID != f.ParentID || expected.Name != f.Name || expected.SizeBytes != f.SizeBytes || f.ProviderMeta["pickcode"] == "" || expected.ProviderMeta["pickcode"] != f.ProviderMeta["pickcode"] {
			continue
		}
		ledger, ok := e.intents.(TransferLedgerStore)
		if !ok || ledger.RecordDirectory(ctx, req.TransferID, f.ParentID) != nil || ledger.RecordReceivedFiles(ctx, req.TransferID, []storage.RemoteFile{f}) != nil {
			return fail(errors.New("人工入库记录写入失败"))
		}
		res, err = e.deliverFiles(ctx, req, res, []storage.RemoteFile{f}, pan115.PriorityP05Express, req.ValidateTarget, mount)
		if err != nil {
			res.TransferState = TransferUnknownRemote
			e.markState(ctx, req.TransferID, TransferUnknownRemote, err.Error())
			return res, err
		}
		if len(res.Delivered) != 1 {
			return fail(ErrTargetScopeChanged)
		}
		if err := mount.check(); err != nil {
			return res, err
		}
		e.markState(ctx, req.TransferID, TransferReady, "")
		res.TransferState = TransferReady
		return res, nil
	}
	return fail(ErrTargetScopeChanged)
}

func (e *Executor) InspectOriginal(ctx context.Context, transferID, directory, cid string) ([]storage.RemoteFile, error) {
	if cid == "" || cid == "0" || directory != e.paths.IsolatedTempDir(transferID) {
		return nil, fmt.Errorf("原目录绑定不完整")
	}
	var files []storage.RemoteFile
	err := e.coord.Do(ctx, pan115.PriorityP1Background, func(c context.Context) error {
		var err error
		files, err = e.storage.ListRecursive(c, cid)
		return err
	})
	return files, err
}
