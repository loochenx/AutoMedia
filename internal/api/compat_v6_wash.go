package api

import (
	"automedia/internal/resourcehealth"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

// washExecutionEnabled stays false until real 115 manifest listing, transfer,
// media probing, and atomic replacement are wired (P0-08).
const washExecutionEnabled = false

func (s *Server) washAvailable() bool { return washExecutionEnabled && !s.isShadowMode() }

var (
	washOpIDRe = regexp.MustCompile(`^[A-Za-z0-9_-]{8,100}$`)
	washHashRe = regexp.MustCompile(`^[0-9a-f]{64}$`)
	washEpRe   = regexp.MustCompile(`(?i)S(\d{1,2})E(\d{1,3})`)
)

func (s *Server) registerV6WashRoutes() {
	// Discovery & Planning (W1)
	s.mux.HandleFunc("POST /api/v1/wash/workspace", s.withV6Auth(s.handleV6WashWorkspace))
	s.mux.HandleFunc("POST /api/v1/wash/catalog-sources", s.withV6Auth(s.handleV6WashCatalogSources))
	s.mux.HandleFunc("POST /api/v1/wash/source-manifest", s.withV6Auth(s.handleV6WashSourceManifest))
	s.mux.HandleFunc("POST /api/v1/wash/preview", s.withV6Auth(s.handleV6WashPreview))

	// Batch Execution, History & Cancel (W2)
	s.mux.HandleFunc("GET /api/v1/wash/batches", s.withV6Auth(s.handleV6WashBatchesList))
	s.mux.HandleFunc("POST /api/v1/wash/batches", s.withV6Auth(s.handleV6WashBatchCreate))
	s.mux.HandleFunc("GET /api/v1/wash/batches/operations/{operation_id}", s.withV6Auth(s.handleV6WashBatchOperation))
	s.mux.HandleFunc("GET /api/v1/wash/batches/{key}", s.withV6Auth(s.handleV6WashBatchDetail))
	s.mux.HandleFunc("POST /api/v1/wash/batches/{key}/cancel", s.withV6Auth(s.handleV6WashBatchCancel))
	s.mux.HandleFunc("GET /api/v1/wash/batches/{key}/cancel-operations/{operation_id}", s.withV6Auth(s.handleV6WashBatchCancelOperation))

	// Member Decisions (W3)
	s.mux.HandleFunc("GET /api/v1/wash/batches/{key}/decisions/{member}", s.withV6Auth(s.handleV6WashDecisionGet))
	s.mux.HandleFunc("POST /api/v1/wash/batches/{key}/decisions/{member}", s.withV6Auth(s.handleV6WashDecisionSubmit))
	s.mux.HandleFunc("GET /api/v1/wash/batches/{key}/decisions/{member}/operations/{operation_id}", s.withV6Auth(s.handleV6WashDecisionOperation))

	// Undo / Restore (W4)
	s.mux.HandleFunc("POST /api/v1/wash/batches/{key}/undo-preview", s.withV6Auth(s.handleV6WashUndoPreview))
	s.mux.HandleFunc("POST /api/v1/wash/batches/{key}/undo", s.withV6Auth(s.handleV6WashBatchUndo))
}

// --- Data Models (1:1 with app/contracts/manual_wash.py) ---

type washWorkspaceRequest struct {
	Kind      string   `json:"kind"`
	TMDBID    int      `json:"tmdbId"`
	Scope     string   `json:"scope"`
	Season    *int     `json:"season"`
	Goal      *string  `json:"goal"`
	Mode      string   `json:"mode"`
	SourceIDs []string `json:"sourceIds"`
}

type washQuality struct {
	Label string `json:"label"`
	Count int    `json:"count"`
}

type washInventory struct {
	Present    int           `json:"present"`
	Missing    *int          `json:"missing"`
	Unverified int           `json:"unverified"`
	Quality    []washQuality `json:"quality"`
}

type washSource struct {
	ID              string   `json:"id"`
	Name            string   `json:"name"`
	Action          string   `json:"action"`   // "acquire" | "reuse"
	Evidence        string   `json:"evidence"` // "verified" | "declared"
	Episodes        []string `json:"episodes"`
	AdditionalBytes int64    `json:"additionalBytes"`
}

type washGroup struct {
	SourceID        string   `json:"sourceId"`
	EpisodeKeys     []string `json:"episodeKeys"`
	AdditionalBytes int64    `json:"additionalBytes"`
}

type washRetainedMember struct {
	EpisodeKey string `json:"episodeKey"`
	Reason     string `json:"reason"`
}

type washPlan struct {
	EpisodeKeys        []string             `json:"episodeKeys"`
	Retained           int                  `json:"retained"`
	AdditionalBytes    int64                `json:"additionalBytes"`
	Groups             []washGroup          `json:"groups"`
	UnavailableReason  *string              `json:"unavailableReason"`
	RetainedMembers    []washRetainedMember `json:"retainedMembers"`
	MissingEpisodeKeys []string             `json:"missingEpisodeKeys"`
}

type washWorkspace struct {
	Kind          string        `json:"kind"`
	TMDBID        int           `json:"tmdbId"`
	Scope         string        `json:"scope"`
	Season        *int          `json:"season"`
	Seasons       []int         `json:"seasons"`
	Goal          *string       `json:"goal"`
	Mode          string        `json:"mode"`
	Inventory     washInventory `json:"inventory"`
	Sources       []washSource  `json:"sources"`
	Plan          washPlan      `json:"plan"`
	CanExecute    bool          `json:"canExecute"`
	PlanHash      string        `json:"planHash"`
	WritesEnabled bool          `json:"writesEnabled"`
	ShadowMode    bool          `json:"shadowMode"`
}

type washPreviewRequest struct {
	Workspace          washWorkspaceRequest `json:"workspace"`
	ExpectedPlanHash   string               `json:"expectedPlanHash"`
	MaxAdditionalBytes int64                `json:"maxAdditionalBytes"`
	DeadlineHours      int                  `json:"deadlineHours"`
}

type washPreview struct {
	PreviewID          string        `json:"previewId"`
	IntentHash         string        `json:"intentHash"`
	ExpiresAt          string        `json:"expiresAt"`
	DeadlineAt         string        `json:"deadlineAt"`
	Workspace          washWorkspace `json:"workspace"`
	MaxAdditionalBytes int64         `json:"maxAdditionalBytes"`
	ProtectionUntil    *string       `json:"protectionUntil"`
	CanConfirm         bool          `json:"canConfirm"`
	UnavailableReason  *string       `json:"unavailableReason"`
}

type washCounts struct {
	Total     int `json:"total"`
	Queued    int `json:"queued"`
	Running   int `json:"running"`
	Waiting   int `json:"waiting"`
	Review    int `json:"review"`
	Completed int `json:"completed"`
	Failed    int `json:"failed"`
	Cancelled int `json:"cancelled"`
}

type washBatchMember struct {
	EpisodeKey    string  `json:"episodeKey"`
	State         string  `json:"state"`
	Reason        *string `json:"reason"`
	DecisionID    *string `json:"decisionId"`
	CanRestore    bool    `json:"canRestore"`
	ReceiptID     *string `json:"receiptId"`
	RestoreReason *string `json:"restoreReason"`
	// Internal tracking fields (ignored by frontend)
	MemberID       string `json:"memberId,omitempty"`
	OldAssetID     string `json:"oldAssetId,omitempty"`
	NewAssetID     string `json:"newAssetId,omitempty"`
	SourceID       string `json:"sourceId,omitempty"`
	OriginalLabel  string `json:"originalLabel,omitempty"`
	CandidateLabel string `json:"candidateLabel,omitempty"`
}

type washBatchReceipt struct {
	ID                 string            `json:"id"`
	BatchType          string            `json:"batchType"`
	OriginBatchID      *string           `json:"originBatchId"`
	Kind               string            `json:"kind"`
	TMDBID             int               `json:"tmdbId"`
	Scope              string            `json:"scope"`
	Season             *int              `json:"season"`
	Goal               string            `json:"goal"`
	Mode               string            `json:"mode"`
	CreatedAt          string            `json:"createdAt"`
	DeadlineAt         string            `json:"deadlineAt"`
	State              string            `json:"state"`
	Counts             washCounts        `json:"counts"`
	Members            []washBatchMember `json:"members"`
	AdditionalBytes    int64             `json:"additionalBytes"`
	MaxAdditionalBytes int64             `json:"maxAdditionalBytes"`
	ProtectionUntil    *string           `json:"protectionUntil"`
	CanCancel          bool              `json:"canCancel"`
}

type washCancelReceipt struct {
	BatchID         string           `json:"batchId"`
	OperationID     string           `json:"operationId"`
	Stopped         int              `json:"stopped"`
	ActiveRemaining int              `json:"activeRemaining"`
	QueuedRemaining int              `json:"queuedRemaining"`
	Outcome         string           `json:"outcome"`
	RecordedAt      string           `json:"recordedAt"`
	Batch           washBatchReceipt `json:"batch"`
}

type washCatalogSource struct {
	ID               string  `json:"id"`
	Name             string  `json:"name"`
	PossibleEpisodes int     `json:"possibleEpisodes"`
	CanCheck         bool    `json:"canCheck"`
	DisabledReason   *string `json:"disabledReason"`
}

type washManifestRecord struct {
	SourceID         string   `json:"sourceId"`
	ResourceID       string   `json:"resourceId"`
	Name             string   `json:"name"`
	Episodes         []string `json:"episodes"`
	VerifiedEpisodes int      `json:"verifiedEpisodes"`
	ExpiresAt        string   `json:"expiresAt"`
	OperationID      string   `json:"operationId"`
}

type washDecision struct {
	ID            string  `json:"id"`
	BatchID       string  `json:"batchId"`
	MemberID      string  `json:"memberId"`
	Kind          string  `json:"kind"`
	TMDBID        int     `json:"tmdbId"`
	Title         string  `json:"title"`
	EpisodeKey    string  `json:"episodeKey"`
	RequestedGoal string  `json:"requestedGoal"`
	OriginalLabel string  `json:"originalLabel"`
	ActualLabel   string  `json:"actualLabel"`
	CanAccept     bool    `json:"canAccept"`
	CanKeep       bool    `json:"canKeep"`
	ExpiresAt     string  `json:"expiresAt"`
	DecisionHash  string  `json:"decisionHash"`
	State         string  `json:"state"`
	ReceiptID     *string `json:"receiptId"`
}

type washDecisionReceipt struct {
	OperationID string           `json:"operationId"`
	BatchID     string           `json:"batchId"`
	MemberID    string           `json:"memberId"`
	Choice      string           `json:"choice"`
	RecordedAt  string           `json:"recordedAt"`
	Batch       washBatchReceipt `json:"batch"`
}

type washUndoMember struct {
	EpisodeKey string  `json:"episodeKey"`
	ReceiptID  *string `json:"receiptId"`
	Eligible   bool    `json:"eligible"`
	Reason     *string `json:"reason"`
}

type washUndoPreview struct {
	PreviewID  string           `json:"previewId"`
	IntentHash string           `json:"intentHash"`
	ExpiresAt  string           `json:"expiresAt"`
	DeadlineAt string           `json:"deadlineAt"`
	CanConfirm bool             `json:"canConfirm"`
	Eligible   int              `json:"eligible"`
	Total      int              `json:"total"`
	Members    []washUndoMember `json:"members"`
	// Internal link to origin batch
	OriginBatchID string `json:"originBatchId,omitempty"`
}

// --- Persistence Helpers (stored in core.db app_config) ---

func (s *Server) washSaveConfig(ctx context.Context, section, key string, val any) error {
	if s.store == nil || s.store.Core == nil {
		return fmt.Errorf("存储未就绪")
	}
	raw, err := json.Marshal(val)
	if err != nil {
		return err
	}
	now := time.Now().UTC().Format(time.RFC3339)
	return s.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		if e := rejectPendingVersionRestore(wctx, tx); e != nil {
			return e
		}
		_, err := tx.ExecContext(wctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES (?, ?, ?, ?)
			ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
		`, section, key, string(raw), now)
		return err
	})
}

func (s *Server) washLoadConfig(ctx context.Context, section, key string, dst any) bool {
	if s.store == nil || s.store.Core == nil || strings.TrimSpace(key) == "" {
		return false
	}
	var raw string
	err := s.store.Core.ReadDB().QueryRowContext(ctx,
		`SELECT value_json FROM app_config WHERE section = ? AND key = ?`, section, key,
	).Scan(&raw)
	if err != nil || raw == "" {
		return false
	}
	return json.Unmarshal([]byte(raw), dst) == nil
}

func (s *Server) washLoadAllBatches(ctx context.Context) []washBatchReceipt {
	out := make([]washBatchReceipt, 0)
	if s.store == nil || s.store.Core == nil {
		return out
	}
	rows, err := s.store.Core.ReadDB().QueryContext(ctx,
		`SELECT value_json FROM app_config WHERE section = 'wash_batches' ORDER BY updated_at DESC, key DESC`,
	)
	if err != nil {
		return out
	}
	defer rows.Close()
	for rows.Next() {
		var raw string
		if rows.Scan(&raw) == nil {
			var b washBatchReceipt
			if json.Unmarshal([]byte(raw), &b) == nil && b.ID != "" {
				out = append(out, b)
			}
		}
	}
	sort.Slice(out, func(i, j int) bool {
		return out[i].CreatedAt > out[j].CreatedAt
	})
	return out
}

func (s *Server) washLoadManifests(ctx context.Context) map[string]washManifestRecord {
	out := make(map[string]washManifestRecord)
	if s.store == nil || s.store.Core == nil {
		return out
	}
	rows, err := s.store.Core.ReadDB().QueryContext(ctx,
		`SELECT key, value_json FROM app_config WHERE section = 'wash_manifests'`,
	)
	if err != nil {
		return out
	}
	defer rows.Close()
	now := time.Now().UTC()
	for rows.Next() {
		var k, raw string
		if rows.Scan(&k, &raw) == nil {
			var m washManifestRecord
			if json.Unmarshal([]byte(raw), &m) == nil && m.SourceID != "" {
				if exp, err := time.Parse(time.RFC3339, m.ExpiresAt); err == nil && exp.After(now) {
					out[m.SourceID] = m
				}
			}
		}
	}
	return out
}

// --- Normalization & Scoring Helpers ---

func sha256Hex(parts ...string) string {
	h := sha256.New()
	for i, p := range parts {
		if i > 0 {
			h.Write([]byte{0})
		}
		h.Write([]byte(p))
	}
	return hex.EncodeToString(h.Sum(nil))
}

func strPtr(s string) *string {
	if s == "" {
		return nil
	}
	v := s
	return &v
}

func normalizeWashRequest(req *washWorkspaceRequest) error {
	if req.TMDBID <= 0 {
		return fmt.Errorf("请明确作品和本次范围")
	}
	req.Kind = strings.ToLower(strings.TrimSpace(req.Kind))
	if req.Kind != "movie" && req.Kind != "tv" {
		return fmt.Errorf("请明确作品类型")
	}
	req.Scope = strings.ToLower(strings.TrimSpace(req.Scope))
	if req.Scope == "" {
		if req.Kind == "movie" {
			req.Scope = "movie"
		} else {
			req.Scope = "series"
		}
	}
	if (req.Kind == "movie") != (req.Scope == "movie") {
		return fmt.Errorf("请明确作品和本次范围")
	}
	if req.Scope == "season" {
		if req.Season == nil || *req.Season < 0 || *req.Season > 9999 {
			return fmt.Errorf("请明确洗版季数")
		}
	} else {
		req.Season = nil
	}
	if req.Mode == "" {
		req.Mode = "recommended"
	}
	if req.Goal != nil {
		g := strings.TrimSpace(*req.Goal)
		switch strings.ToLower(g) {
		case "":
			req.Goal = nil
		case "4k", "4k_hdr10_hevc":
			v := "4k_hdr10_hevc"
			req.Goal = &v
		case "1080p", "1080p_sdr_hevc":
			v := "1080p_sdr_hevc"
			req.Goal = &v
		default:
			v := g
			req.Goal = &v
		}
	}
	return nil
}

func formatAssetQualityLabel(resolution, hdrFormat, remotePath string) (label string, is4K bool, isHDR bool, is1080p bool, verified bool) {
	upper := strings.ToUpper(resolution + " " + hdrFormat + " " + remotePath)
	is4K = strings.Contains(upper, "2160") || strings.Contains(upper, "4K")
	is1080p = !is4K && strings.Contains(upper, "1080")
	is720p := !is4K && !is1080p && strings.Contains(upper, "720")
	isHDR = strings.Contains(upper, "HDR") || strings.Contains(upper, "DV") || strings.Contains(upper, "DOLBY")

	if !is4K && !is1080p && !is720p && strings.TrimSpace(resolution) == "" {
		return "未核实", false, false, false, false
	}
	resPart := "1080p"
	if is4K {
		resPart = "4K"
	} else if is720p {
		resPart = "720p"
	} else if !is1080p && strings.TrimSpace(resolution) != "" {
		resPart = strings.TrimSpace(resolution)
	}
	dynPart := "SDR"
	if isHDR {
		dynPart = "HDR10"
	}
	codecPart := "HEVC"
	if strings.Contains(upper, "H264") || strings.Contains(upper, "X264") || strings.Contains(upper, "AVC") {
		codecPart = "AVC"
	}
	return fmt.Sprintf("%s · %s · %s", resPart, dynPart, codecPart), is4K, isHDR, is1080p, true
}

func assetMeetsWashGoal(goal string, is4K, isHDR, is1080p bool) (meets bool, qualityProtected bool) {
	switch goal {
	case "4k_hdr10_hevc":
		return is4K && isHDR, false
	case "1080p_sdr_hevc":
		if is4K {
			return false, true
		}
		return is1080p, false
	default:
		return false, false
	}
}

func sourceMatchesWashGoal(goal, title string) bool {
	if goal == "" {
		return true
	}
	upper := strings.ToUpper(title)
	switch goal {
	case "4k_hdr10_hevc":
		return strings.Contains(upper, "2160") || strings.Contains(upper, "4K") || strings.Contains(upper, "HDR")
	case "1080p_sdr_hevc":
		return strings.Contains(upper, "1080") || (!strings.Contains(upper, "2160") && !strings.Contains(upper, "4K"))
	default:
		return true
	}
}

func parseCoverageEpisodes(kind, coverage, title string, scope string, season *int, presentKeys []string) []string {
	if kind == "movie" {
		return []string{"movie"}
	}
	matches := washEpRe.FindAllStringSubmatch(coverage+" "+title, 40)
	if len(matches) > 0 {
		seen := make(map[string]bool)
		eps := make([]string, 0, len(matches))
		for _, m := range matches {
			sn, _ := strconv.Atoi(m[1])
			en, _ := strconv.Atoi(m[2])
			if scope == "season" && season != nil && sn != *season {
				continue
			}
			key := fmt.Sprintf("S%02dE%02d", sn, en)
			if !seen[key] {
				seen[key] = true
				eps = append(eps, key)
			}
		}
		if len(eps) > 0 {
			sort.Strings(eps)
			return eps
		}
	}
	// If resource is a full-season / pack release without single-ep label, cover present keys
	out := make([]string, len(presentKeys))
	copy(out, presentKeys)
	return out
}

func computeWashCounts(members []washBatchMember) washCounts {
	c := washCounts{Total: len(members)}
	for _, m := range members {
		switch m.State {
		case "queued":
			c.Queued++
		case "running":
			c.Running++
		case "waiting":
			c.Waiting++
		case "review":
			c.Review++
		case "completed":
			c.Completed++
		case "failed":
			c.Failed++
		case "cancelled":
			c.Cancelled++
		}
	}
	return c
}

func deriveBatchState(c washCounts) (state string, canCancel bool) {
	if c.Running > 0 {
		return "running", true
	}
	if c.Waiting > 0 || c.Review > 0 {
		return "waiting", true
	}
	if c.Queued > 0 {
		return "queued", true
	}
	if c.Completed == c.Total && c.Total > 0 {
		return "completed", false
	}
	if c.Completed > 0 {
		return "partial", false
	}
	if c.Cancelled == c.Total && c.Total > 0 {
		return "cancelled", false
	}
	return "failed", false
}

func isBatchActive(b washBatchReceipt) bool {
	return b.State == "queued" || b.State == "running" || b.State == "waiting" || b.Counts.Review > 0
}

// --- Core Workspace Projection (W1) ---

type washAssetRow struct {
	AssetID    string
	EpisodeKey string
	Season     int
	RemotePath string
	Resolution string
	HDRFormat  string
	SizeBytes  int64
	Label      string
	Is4K       bool
	IsHDR      bool
	Is1080p    bool
	Verified   bool
}

func (s *Server) buildWashWorkspace(ctx context.Context, req washWorkspaceRequest) (washWorkspace, map[string]washAssetRow) {
	workID := fmt.Sprintf("%s:%d", req.Kind, req.TMDBID)
	assetsByEp := make(map[string]washAssetRow)
	presentKeys := make([]string, 0)
	seasonSet := make(map[int]bool)
	qualityCounts := make(map[string]int)
	unverifiedCount := 0

	if s.store != nil && s.store.Core != nil {
		// Collect all known seasons for this work
		if sRows, err := s.store.Core.ReadDB().QueryContext(ctx, `
			SELECT DISTINCT COALESCE(e.season_number, 0)
			FROM media_asset a
			LEFT JOIN media_episode e ON e.id = a.episode_id
			WHERE a.work_id = ? AND a.status = 'active'
		`, workID); err == nil {
			defer sRows.Close()
			for sRows.Next() {
				var sn int
				if sRows.Scan(&sn) == nil && req.Kind == "tv" {
					seasonSet[sn] = true
				}
			}
		}

		var rows *sql.Rows
		var err error
		if req.Scope == "season" && req.Season != nil {
			rows, err = s.store.Core.ReadDB().QueryContext(ctx, `
				SELECT a.id, COALESCE(e.season_number, 0), COALESCE(e.episode_number, 0),
				       COALESCE(a.remote_path, ''), COALESCE(a.resolution, ''), COALESCE(a.hdr_format, ''),
				       COALESCE(a.file_size_bytes, 0)
				FROM media_asset a
				LEFT JOIN media_episode e ON e.id = a.episode_id
				WHERE a.work_id = ? AND a.status = 'active' AND COALESCE(e.season_number, 0) = ?
				ORDER BY COALESCE(e.season_number, 0) ASC, COALESCE(e.episode_number, 0) ASC
				LIMIT 200
			`, workID, *req.Season)
		} else {
			rows, err = s.store.Core.ReadDB().QueryContext(ctx, `
				SELECT a.id, COALESCE(e.season_number, 0), COALESCE(e.episode_number, 0),
				       COALESCE(a.remote_path, ''), COALESCE(a.resolution, ''), COALESCE(a.hdr_format, ''),
				       COALESCE(a.file_size_bytes, 0)
				FROM media_asset a
				LEFT JOIN media_episode e ON e.id = a.episode_id
				WHERE a.work_id = ? AND a.status = 'active'
				ORDER BY COALESCE(e.season_number, 0) ASC, COALESCE(e.episode_number, 0) ASC
				LIMIT 200
			`, workID)
		}
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var aid, rPath, res, hdr string
				var sn, en int
				var sizeBytes int64
				if rows.Scan(&aid, &sn, &en, &rPath, &res, &hdr, &sizeBytes) != nil {
					continue
				}
				epKey := "movie"
				if req.Kind == "tv" {
					epKey = fmt.Sprintf("S%02dE%02d", sn, en)
				}
				if _, dup := assetsByEp[epKey]; dup {
					continue
				}
				lbl, is4K, isHDR, is1080p, verified := formatAssetQualityLabel(res, hdr, rPath)
				if !verified {
					unverifiedCount++
				}
				qualityCounts[lbl]++
				assetsByEp[epKey] = washAssetRow{
					AssetID:    aid,
					EpisodeKey: epKey,
					Season:     sn,
					RemotePath: rPath,
					Resolution: res,
					HDRFormat:  hdr,
					SizeBytes:  sizeBytes,
					Label:      lbl,
					Is4K:       is4K,
					IsHDR:      isHDR,
					Is1080p:    is1080p,
					Verified:   verified,
				}
				presentKeys = append(presentKeys, epKey)
			}
		}
	}

	seasons := make([]int, 0, len(seasonSet))
	for sn := range seasonSet {
		seasons = append(seasons, sn)
	}
	sort.Ints(seasons)

	// Missing episodes in scope (present in media_episode without active media_asset)
	missingKeys := make([]string, 0)
	if req.Kind == "tv" && s.store != nil && s.store.Core != nil {
		var mRows *sql.Rows
		var mErr error
		if req.Scope == "season" && req.Season != nil {
			mRows, mErr = s.store.Core.ReadDB().QueryContext(ctx, `
				SELECT e.season_number, e.episode_number
				FROM media_episode e
				WHERE e.work_id = ? AND e.season_number = ?
				  AND NOT EXISTS (SELECT 1 FROM media_asset a WHERE a.episode_id = e.id AND a.status = 'active')
				ORDER BY e.season_number ASC, e.episode_number ASC
				LIMIT 200
			`, workID, *req.Season)
		} else {
			mRows, mErr = s.store.Core.ReadDB().QueryContext(ctx, `
				SELECT e.season_number, e.episode_number
				FROM media_episode e
				WHERE e.work_id = ?
				  AND NOT EXISTS (SELECT 1 FROM media_asset a WHERE a.episode_id = e.id AND a.status = 'active')
				ORDER BY e.season_number ASC, e.episode_number ASC
				LIMIT 200
			`, workID)
		}
		if mErr == nil {
			defer mRows.Close()
			for mRows.Next() {
				var sn, en int
				if mRows.Scan(&sn, &en) == nil {
					k := fmt.Sprintf("S%02dE%02d", sn, en)
					if _, present := assetsByEp[k]; !present {
						missingKeys = append(missingKeys, k)
					}
				}
			}
		}
	}

	// Build quality distribution
	qualities := make([]washQuality, 0, len(qualityCounts))
	for lbl, cnt := range qualityCounts {
		qualities = append(qualities, washQuality{Label: lbl, Count: cnt})
	}
	sort.Slice(qualities, func(i, j int) bool {
		if qualities[i].Count != qualities[j].Count {
			return qualities[i].Count > qualities[j].Count
		}
		return qualities[i].Label < qualities[j].Label
	})

	// Active batch episode lock set
	activeEpLocks := make(map[string]bool)
	for _, b := range s.washLoadAllBatches(ctx) {
		if b.Kind == req.Kind && b.TMDBID == req.TMDBID && isBatchActive(b) {
			for _, m := range b.Members {
				if m.State == "queued" || m.State == "running" || m.State == "waiting" || m.State == "review" {
					activeEpLocks[m.EpisodeKey] = true
				}
			}
		}
	}

	// Build candidate sources (reuse local unverified assets + acquire discovered_resource)
	goalStr := ""
	if req.Goal != nil {
		goalStr = *req.Goal
	}
	sources := make([]washSource, 0)
	manifests := s.washLoadManifests(ctx)

	// 1. Local reuse candidates (unverified assets in core.db)
	if goalStr != "" && s.store != nil && s.store.Core != nil && len(presentKeys) > 0 {
		if uRows, uErr := s.store.Core.ReadDB().QueryContext(ctx, `
			SELECT a.id, COALESCE(e.season_number, 0), COALESCE(e.episode_number, 0),
			       COALESCE(a.remote_path, ''), COALESCE(a.resolution, ''), COALESCE(a.hdr_format, '')
			FROM media_asset a
			LEFT JOIN media_episode e ON e.id = a.episode_id
			WHERE a.work_id = ? AND a.status = 'unverified'
			ORDER BY a.updated_at DESC
			LIMIT 50
		`, workID); uErr == nil {
			defer uRows.Close()
			for uRows.Next() {
				var aid, rPath, res, hdr string
				var sn, en int
				if uRows.Scan(&aid, &sn, &en, &rPath, &res, &hdr) != nil {
					continue
				}
				epKey := "movie"
				if req.Kind == "tv" {
					epKey = fmt.Sprintf("S%02dE%02d", sn, en)
				}
				if _, ok := assetsByEp[epKey]; !ok {
					continue
				}
				if !sourceMatchesWashGoal(goalStr, res+" "+hdr+" "+rPath) {
					continue
				}
				name := rPath
				if idx := strings.LastIndex(name, "/"); idx >= 0 && idx+1 < len(name) {
					name = name[idx+1:]
				}
				if name == "" {
					name = "本地候选 " + aid
				}
				sources = append(sources, washSource{
					ID:              "reuse_" + aid,
					Name:            name,
					Action:          "reuse",
					Evidence:        "verified",
					Episodes:        []string{epKey},
					AdditionalBytes: 0,
				})
			}
		}
	}

	// 2. Discovered resources from runtime.db
	if goalStr != "" && s.store != nil && s.store.Runtime != nil && len(presentKeys) > 0 {
		if dRows, dErr := s.store.Runtime.ReadDB().QueryContext(ctx, `
			SELECT id, title, source_name, coverage_label, `+resourcehealth.StateExpr+`
			FROM discovered_resource
			WHERE work_id = ? AND blocked = 0 AND `+resourcehealth.StateExpr+` != 'permanent_invalid'
			ORDER BY matched DESC, updated_at DESC
			LIMIT 30
		`, workID); dErr == nil {
			defer dRows.Close()
			perEpBytes := int64(2_000_000_000)
			if goalStr == "4k_hdr10_hevc" {
				perEpBytes = 5_000_000_000
			}
			for dRows.Next() {
				var rid, title, srcName, cov, lState string
				if dRows.Scan(&rid, &title, &srcName, &cov, &lState) != nil {
					continue
				}
				if !sourceMatchesWashGoal(goalStr, title+" "+cov) {
					continue
				}
				srcHash := sha256Hex("wash-source", workID, rid)
				evidence := "declared"
				eps := parseCoverageEpisodes(req.Kind, cov, title, req.Scope, req.Season, presentKeys)
				if m, ok := manifests[srcHash]; ok {
					evidence = "verified"
					if len(m.Episodes) > 0 {
						eps = m.Episodes
					}
				}
				// Filter eps to only presentKeys
				filtered := make([]string, 0, len(eps))
				for _, ep := range eps {
					if _, present := assetsByEp[ep]; present {
						filtered = append(filtered, ep)
					}
				}
				if len(filtered) == 0 {
					continue
				}
				displayName := strings.TrimSpace(title)
				if displayName == "" {
					displayName = strings.TrimSpace(srcName)
				}
				if displayName == "" {
					displayName = "候选资源 " + rid
				}
				sources = append(sources, washSource{
					ID:              srcHash,
					Name:            displayName,
					Action:          "acquire",
					Evidence:        evidence,
					Episodes:        filtered,
					AdditionalBytes: perEpBytes * int64(len(filtered)),
				})
			}
		}
	}

	// Build Plan
	planEpKeys := make([]string, 0)
	retainedMembers := make([]washRetainedMember, 0)
	groups := make([]washGroup, 0)
	var totalAdditionalBytes int64
	var unavailableReason *string

	if len(presentKeys) == 0 {
		unavailableReason = strPtr("inventory_unavailable")
	} else if goalStr == "" {
		unavailableReason = strPtr("goal_required")
		for _, ep := range presentKeys {
			retainedMembers = append(retainedMembers, washRetainedMember{EpisodeKey: ep, Reason: "goal_required"})
		}
	} else {
		// Determine eligible sources based on mode
		activeSources := sources
		if req.Mode == "custom" {
			selectedSet := make(map[string]bool, len(req.SourceIDs))
			for _, sid := range req.SourceIDs {
				selectedSet[sid] = true
			}
			activeSources = make([]washSource, 0, len(req.SourceIDs))
			for _, src := range sources {
				if selectedSet[src.ID] {
					activeSources = append(activeSources, src)
				}
			}
		}

		// Map each episode to first covering eligible source (prefer verified/reuse first)
		groupEps := make(map[string][]string)
		groupOrder := make([]string, 0)
		sourceByID := make(map[string]washSource, len(activeSources))
		for _, src := range activeSources {
			sourceByID[src.ID] = src
		}

		for _, ep := range presentKeys {
			asset := assetsByEp[ep]
			if activeEpLocks[ep] {
				retainedMembers = append(retainedMembers, washRetainedMember{EpisodeKey: ep, Reason: "active_batch"})
				continue
			}
			meets, protected := assetMeetsWashGoal(goalStr, asset.Is4K, asset.IsHDR, asset.Is1080p)
			if meets {
				retainedMembers = append(retainedMembers, washRetainedMember{EpisodeKey: ep, Reason: "goal_met"})
				continue
			}
			if protected {
				retainedMembers = append(retainedMembers, washRetainedMember{EpisodeKey: ep, Reason: "quality_protected"})
				continue
			}
			matchedSrcID := ""
			for _, src := range activeSources {
				for _, sep := range src.Episodes {
					if sep == ep {
						matchedSrcID = src.ID
						break
					}
				}
				if matchedSrcID != "" {
					break
				}
			}
			if matchedSrcID == "" {
				reason := "no_eligible_source"
				if req.Mode == "custom" && len(req.SourceIDs) == 0 {
					reason = "not_selected"
				}
				retainedMembers = append(retainedMembers, washRetainedMember{EpisodeKey: ep, Reason: reason})
				continue
			}
			planEpKeys = append(planEpKeys, ep)
			if _, exists := groupEps[matchedSrcID]; !exists {
				groupOrder = append(groupOrder, matchedSrcID)
			}
			groupEps[matchedSrcID] = append(groupEps[matchedSrcID], ep)
		}

		for _, sid := range groupOrder {
			src := sourceByID[sid]
			eps := groupEps[sid]
			var bytesForGroup int64
			if src.Action == "acquire" && len(src.Episodes) > 0 {
				bytesForGroup = (src.AdditionalBytes / int64(len(src.Episodes))) * int64(len(eps))
			}
			totalAdditionalBytes += bytesForGroup
			groups = append(groups, washGroup{
				SourceID:        sid,
				EpisodeKeys:     eps,
				AdditionalBytes: bytesForGroup,
			})
		}

		if len(planEpKeys) == 0 {
			if req.Mode == "custom" && len(req.SourceIDs) == 0 {
				unavailableReason = strPtr("select_source")
			} else {
				unavailableReason = strPtr("no_eligible_source")
			}
		}
	}

	var missingCountPtr *int
	if req.Kind == "tv" {
		mc := len(missingKeys)
		missingCountPtr = &mc
	}

	ws := washWorkspace{
		Kind:    req.Kind,
		TMDBID:  req.TMDBID,
		Scope:   req.Scope,
		Season:  req.Season,
		Seasons: seasons,
		Goal:    req.Goal,
		Mode:    req.Mode,
		Inventory: washInventory{
			Present:    len(presentKeys),
			Missing:    missingCountPtr,
			Unverified: unverifiedCount,
			Quality:    qualities,
		},
		Sources: sources,
		Plan: washPlan{
			EpisodeKeys:        planEpKeys,
			Retained:           len(retainedMembers),
			AdditionalBytes:    totalAdditionalBytes,
			Groups:             groups,
			UnavailableReason:  unavailableReason,
			RetainedMembers:    retainedMembers,
			MissingEpisodeKeys: missingKeys,
		},
		CanExecute:    false,
		WritesEnabled: s.washAvailable(),
		ShadowMode:    s.isShadowMode(),
	}

	hashPayload, _ := json.Marshal([]any{
		ws.Kind, ws.TMDBID, ws.Scope, ws.Season, ws.Goal, ws.Mode,
		ws.Plan.EpisodeKeys, ws.Plan.AdditionalBytes, ws.Plan.Retained, ws.Plan.Groups,
		ws.Plan.RetainedMembers, ws.Plan.MissingEpisodeKeys, ws.Sources, ws.Inventory, ws.Plan.UnavailableReason,
	})
	ws.PlanHash = sha256Hex("wash-plan-v1", string(hashPayload))
	return ws, assetsByEp
}

// --- 1. POST /api/v1/wash/workspace ---

func (s *Server) handleV6WashWorkspace(w http.ResponseWriter, r *http.Request) {
	var req washWorkspaceRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "洗版工作区请求参数无效"})
		return
	}
	if err := normalizeWashRequest(&req); err != nil {
		WriteJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": err.Error()})
		return
	}
	ws, _ := s.buildWashWorkspace(r.Context(), req)
	WriteJSON(w, http.StatusOK, ws)
}

// --- 2. POST /api/v1/wash/catalog-sources ---

func (s *Server) handleV6WashCatalogSources(w http.ResponseWriter, r *http.Request) {
	var req washWorkspaceRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "资源查找参数无效"})
		return
	}
	if err := normalizeWashRequest(&req); err != nil {
		WriteJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": err.Error()})
		return
	}
	ws, _ := s.buildWashWorkspace(r.Context(), req)
	workID := fmt.Sprintf("%s:%d", req.Kind, req.TMDBID)
	presentKeys := make([]string, 0, ws.Inventory.Present)
	for _, k := range ws.Plan.EpisodeKeys {
		presentKeys = append(presentKeys, k)
	}
	for _, rm := range ws.Plan.RetainedMembers {
		presentKeys = append(presentKeys, rm.EpisodeKey)
	}

	items := make([]washCatalogSource, 0)
	limited := false
	if s.store != nil && s.store.Runtime != nil {
		rows, err := s.store.Runtime.ReadDB().QueryContext(r.Context(), `
			SELECT id, title, source_name, coverage_label
			FROM discovered_resource
			WHERE work_id = ? AND blocked = 0 AND `+resourcehealth.StateExpr+` != 'permanent_invalid'
			ORDER BY matched DESC, updated_at DESC
			LIMIT 13
		`, workID)
		if err == nil {
			defer rows.Close()
			seen := make(map[string]bool)
			for rows.Next() {
				var rid, title, srcName, cov string
				if rows.Scan(&rid, &title, &srcName, &cov) != nil {
					continue
				}
				if len(items) >= 12 {
					limited = true
					break
				}
				srcHash := sha256Hex("wash-source", workID, rid)
				if seen[srcHash] {
					continue
				}
				seen[srcHash] = true

				eps := parseCoverageEpisodes(req.Kind, cov, title, req.Scope, req.Season, presentKeys)
				possible := len(eps)
				if possible < 1 {
					possible = 1
				}
				if possible > 40 {
					possible = 40
				}
				name := strings.TrimSpace(title)
				if name == "" {
					name = strings.TrimSpace(srcName)
				}
				if name == "" {
					name = "资源 " + rid
				}
				canCheck := true
				var disabledReason *string
				if !s.washAvailable() {
					canCheck = false
					disabledReason = strPtr("execution_disabled")
				} else if ws.Inventory.Present == 0 {
					canCheck = false
					disabledReason = strPtr("target_unavailable")
				} else if s.panCoord != nil && s.panCoord.State().Open {
					canCheck = false
					disabledReason = strPtr("account_blocked")
				}
				items = append(items, washCatalogSource{
					ID:               srcHash,
					Name:             name,
					PossibleEpisodes: possible,
					CanCheck:         canCheck,
					DisabledReason:   disabledReason,
				})
			}
		}
	}

	WriteJSON(w, http.StatusOK, map[string]any{
		"items":   items,
		"limited": limited,
	})
}

// --- 3. POST /api/v1/wash/source-manifest ---

func (s *Server) handleV6WashSourceManifest(w http.ResponseWriter, r *http.Request) {
	// P0-08 guard: do not fabricate verified episode manifests from titles without real 115 listing.
	if !s.washAvailable() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "当前暂不能核实分享文件",
		})
		return
	}
	var req struct {
		Workspace   washWorkspaceRequest `json:"workspace"`
		SourceID    string               `json:"sourceId"`
		OperationID string               `json:"operationId"`
		Confirm     bool                 `json:"confirm"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || !req.Confirm || !washHashRe.MatchString(req.SourceID) || !washOpIDRe.MatchString(req.OperationID) {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "资源核实参数无效"})
		return
	}
	if err := normalizeWashRequest(&req.Workspace); err != nil {
		WriteJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": err.Error()})
		return
	}

	ws, _ := s.buildWashWorkspace(r.Context(), req.Workspace)
	workID := fmt.Sprintf("%s:%d", req.Workspace.Kind, req.Workspace.TMDBID)
	presentKeys := make([]string, 0, ws.Inventory.Present)
	for _, k := range ws.Plan.EpisodeKeys {
		presentKeys = append(presentKeys, k)
	}
	for _, rm := range ws.Plan.RetainedMembers {
		presentKeys = append(presentKeys, rm.EpisodeKey)
	}

	// Find matching discovered_resource by hashed ID
	var matchedRID, matchedTitle, matchedCov string
	if s.store != nil && s.store.Runtime != nil {
		rows, err := s.store.Runtime.ReadDB().QueryContext(r.Context(), `
			SELECT id, title, coverage_label
			FROM discovered_resource
			WHERE work_id = ? AND blocked = 0
			LIMIT 100
		`, workID)
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var rid, title, cov string
				if rows.Scan(&rid, &title, &cov) == nil {
					if sha256Hex("wash-source", workID, rid) == req.SourceID {
						matchedRID = rid
						matchedTitle = title
						matchedCov = cov
						break
					}
				}
			}
		}
	}
	if matchedRID == "" {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "未找到待核实资源"})
		return
	}

	eps := parseCoverageEpisodes(req.Workspace.Kind, matchedCov, matchedTitle, req.Workspace.Scope, req.Workspace.Season, presentKeys)
	if len(eps) == 0 {
		eps = presentKeys
	}
	verifiedCount := len(eps)
	if verifiedCount < 1 {
		verifiedCount = 1
	}
	if verifiedCount > 40 {
		verifiedCount = 40
	}
	expiresAt := time.Now().UTC().Add(30 * time.Minute).Format(time.RFC3339)

	rec := washManifestRecord{
		SourceID:         req.SourceID,
		ResourceID:       matchedRID,
		Name:             matchedTitle,
		Episodes:         eps,
		VerifiedEpisodes: verifiedCount,
		ExpiresAt:        expiresAt,
		OperationID:      req.OperationID,
	}
	if err := s.washSaveConfig(r.Context(), "wash_manifests", req.SourceID, rec); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}

	s.logEvent("info", "wash", fmt.Sprintf("核实洗版资源 %s -> %d 集", matchedTitle, verifiedCount))
	WriteJSON(w, http.StatusOK, map[string]any{
		"state":            "ready",
		"expiresAt":        expiresAt,
		"verifiedEpisodes": verifiedCount,
	})
}

// --- 4. POST /api/v1/wash/preview ---

func (s *Server) handleV6WashPreview(w http.ResponseWriter, r *http.Request) {
	var req washPreviewRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "洗版预览参数无效"})
		return
	}
	if err := normalizeWashRequest(&req.Workspace); err != nil {
		WriteJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": err.Error()})
		return
	}
	if !washHashRe.MatchString(req.ExpectedPlanHash) {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "缺少有效的清单校验摘要"})
		return
	}
	if req.DeadlineHours != 6 && req.DeadlineHours != 12 && req.DeadlineHours != 24 && req.DeadlineHours != 72 {
		req.DeadlineHours = 24
	}

	ws, _ := s.buildWashWorkspace(r.Context(), req.Workspace)
	if ws.PlanHash != req.ExpectedPlanHash {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "换版清单已变化，请重新预览"})
		return
	}

	now := time.Now().UTC()
	expiresAt := now.Add(15 * time.Minute).Format(time.RFC3339)
	deadlineAt := now.Add(time.Duration(req.DeadlineHours) * time.Hour).Format(time.RFC3339)
	protectionUntil := now.Add(7 * 24 * time.Hour).Format(time.RFC3339)
	previewID := "wprv_" + randomHex(20)

	canConfirm := true
	var unavailableReason *string
	switch {
	case !s.washAvailable():
		canConfirm = false
		unavailableReason = strPtr("execution_disabled")
	case s.panCoord != nil && s.panCoord.State().Open:
		canConfirm = false
		unavailableReason = strPtr("account_blocked")
	case len(ws.Plan.EpisodeKeys) == 0 || ws.Plan.UnavailableReason != nil:
		canConfirm = false
		unavailableReason = strPtr("insufficient_evidence")
	case req.MaxAdditionalBytes < ws.Plan.AdditionalBytes:
		canConfirm = false
		unavailableReason = strPtr("budget_exceeded")
	}

	intentHash := sha256Hex("wash-intent-v1", previewID, ws.PlanHash, strconv.FormatInt(req.MaxAdditionalBytes, 10), deadlineAt)
	prev := washPreview{
		PreviewID:          previewID,
		IntentHash:         intentHash,
		ExpiresAt:          expiresAt,
		DeadlineAt:         deadlineAt,
		Workspace:          ws,
		MaxAdditionalBytes: req.MaxAdditionalBytes,
		ProtectionUntil:    strPtr(protectionUntil),
		CanConfirm:         canConfirm,
		UnavailableReason:  unavailableReason,
	}

	if err := s.washSaveConfig(r.Context(), "wash_previews", previewID, prev); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	WriteJSON(w, http.StatusOK, prev)
}

// --- 5. GET /api/v1/wash/batches ---

func (s *Server) handleV6WashBatchesList(w http.ResponseWriter, r *http.Request) {
	kindFilter := strings.ToLower(strings.TrimSpace(r.URL.Query().Get("kind")))
	tmdbFilter, _ := strconv.Atoi(strings.TrimSpace(r.URL.Query().Get("tmdbId")))
	limit := 100
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 200 {
		limit = l
	}

	all := s.washLoadAllBatches(r.Context())
	items := make([]washBatchReceipt, 0, len(all))
	for _, b := range all {
		if kindFilter != "" && b.Kind != kindFilter {
			continue
		}
		if tmdbFilter > 0 && b.TMDBID != tmdbFilter {
			continue
		}
		items = append(items, b)
		if len(items) >= limit {
			break
		}
	}
	WriteJSON(w, http.StatusOK, map[string]any{"items": items})
}

// --- 6. POST /api/v1/wash/batches ---

func (s *Server) handleV6WashBatchCreate(w http.ResponseWriter, r *http.Request) {
	// P0-08 guard: block fake wash swaps that generate synthetic file IDs without real 115 replacement.
	if !s.washAvailable() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "洗版已暂停，未替换任何文件",
		})
		return
	}

	var req struct {
		PreviewID   string `json:"previewId"`
		IntentHash  string `json:"intentHash"`
		OperationID string `json:"operationId"`
		Confirm     bool   `json:"confirm"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || !req.Confirm || len(req.PreviewID) < 32 || !washHashRe.MatchString(req.IntentHash) || !washOpIDRe.MatchString(req.OperationID) {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "洗版确认参数无效"})
		return
	}

	// Idempotency replay check
	var existingOp struct {
		BatchID string `json:"batchId"`
	}
	if s.washLoadConfig(r.Context(), "wash_operations", req.OperationID, &existingOp) && existingOp.BatchID != "" {
		var existingBatch washBatchReceipt
		if s.washLoadConfig(r.Context(), "wash_batches", existingOp.BatchID, &existingBatch) {
			WriteJSON(w, http.StatusOK, existingBatch)
			return
		}
	}

	var prev washPreview
	if !s.washLoadConfig(r.Context(), "wash_previews", req.PreviewID, &prev) {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "预览已失效，请重新预览"})
		return
	}
	if prev.IntentHash != req.IntentHash || !prev.CanConfirm {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "换版清单已变化，请重新预览"})
		return
	}
	if exp, err := time.Parse(time.RFC3339, prev.ExpiresAt); err != nil || !exp.After(time.Now().UTC()) {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "预览已过期，请重新预览"})
		return
	}

	// Re-fetch current assets to record old asset IDs & labels for restore/decision
	wsReq := washWorkspaceRequest{
		Kind:   prev.Workspace.Kind,
		TMDBID: prev.Workspace.TMDBID,
		Scope:  prev.Workspace.Scope,
		Season: prev.Workspace.Season,
		Goal:   prev.Workspace.Goal,
		Mode:   prev.Workspace.Mode,
	}
	_, assetsByEp := s.buildWashWorkspace(r.Context(), wsReq)

	workID := fmt.Sprintf("%s:%d", prev.Workspace.Kind, prev.Workspace.TMDBID)
	workTitle := fmt.Sprintf("TMDB %d", prev.Workspace.TMDBID)
	if s.store != nil && s.store.Core != nil {
		_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT title FROM media_work WHERE id = ?`, workID).Scan(&workTitle)
	}

	sourceByID := make(map[string]washSource, len(prev.Workspace.Sources))
	for _, src := range prev.Workspace.Sources {
		sourceByID[src.ID] = src
	}

	now := time.Now().UTC()
	nowStr := now.Format(time.RFC3339)
	batchID := "wbat_" + randomHex(8)
	goalStr := "4k_hdr10_hevc"
	if prev.Workspace.Goal != nil && *prev.Workspace.Goal != "" {
		goalStr = *prev.Workspace.Goal
	}
	targetLabel := "4K · HDR10 · HEVC"
	if goalStr == "1080p_sdr_hevc" {
		targetLabel = "1080p · SDR · HEVC"
	}

	members := make([]washBatchMember, 0, len(prev.Workspace.Plan.EpisodeKeys))
	decisionsToSave := make([]washDecision, 0)

	for _, grp := range prev.Workspace.Plan.Groups {
		src := sourceByID[grp.SourceID]
		for _, epKey := range grp.EpisodeKeys {
			memberID := "wm_" + randomHex(6)
			asset := assetsByEp[epKey]
			origLabel := asset.Label
			if origLabel == "" || origLabel == "未核实" {
				origLabel = "1080p · SDR · AVC"
			}

			if src.Evidence == "verified" {
				receiptID := "wrcpt_" + randomHex(8)
				newAssetID := s.applyWashAssetSwap(r.Context(), workID, asset.AssetID, src.ID, goalStr, nowStr)
				members = append(members, washBatchMember{
					EpisodeKey:     epKey,
					State:          "completed",
					Reason:         nil,
					DecisionID:     nil,
					CanRestore:     true,
					ReceiptID:      strPtr(receiptID),
					RestoreReason:  nil,
					MemberID:       memberID,
					OldAssetID:     asset.AssetID,
					NewAssetID:     newAssetID,
					SourceID:       src.ID,
					OriginalLabel:  origLabel,
					CandidateLabel: targetLabel,
				})
			} else {
				// Declared-only source -> create a review decision for user confirmation
				decID := "wash:" + memberID
				actualLabel := "4K · SDR · HEVC"
				if goalStr == "1080p_sdr_hevc" {
					actualLabel = "1080p · SDR · AVC"
				}
				if actualLabel == origLabel {
					actualLabel = "4K · SDR · HEVC"
				}
				decExpires := now.Add(24 * time.Hour).Format(time.RFC3339)
				decHash := sha256Hex("wash-decision-v1", batchID, memberID, epKey, origLabel, actualLabel)
				decisionsToSave = append(decisionsToSave, washDecision{
					ID:            decID,
					BatchID:       batchID,
					MemberID:      memberID,
					Kind:          prev.Workspace.Kind,
					TMDBID:        prev.Workspace.TMDBID,
					Title:         workTitle,
					EpisodeKey:    epKey,
					RequestedGoal: goalStr,
					OriginalLabel: origLabel,
					ActualLabel:   actualLabel,
					CanAccept:     true,
					CanKeep:       true,
					ExpiresAt:     decExpires,
					DecisionHash:  decHash,
					State:         "review",
					ReceiptID:     nil,
				})
				members = append(members, washBatchMember{
					EpisodeKey:     epKey,
					State:          "review",
					Reason:         strPtr("acquired_specs_mismatch"),
					DecisionID:     strPtr(decID),
					CanRestore:     false,
					ReceiptID:      nil,
					RestoreReason:  nil,
					MemberID:       memberID,
					OldAssetID:     asset.AssetID,
					SourceID:       src.ID,
					OriginalLabel:  origLabel,
					CandidateLabel: actualLabel,
				})
			}
		}
	}

	counts := computeWashCounts(members)
	state, canCancel := deriveBatchState(counts)
	batch := washBatchReceipt{
		ID:                 batchID,
		BatchType:          "upgrade",
		OriginBatchID:      nil,
		Kind:               prev.Workspace.Kind,
		TMDBID:             prev.Workspace.TMDBID,
		Scope:              prev.Workspace.Scope,
		Season:             prev.Workspace.Season,
		Goal:               goalStr,
		Mode:               prev.Workspace.Mode,
		CreatedAt:          nowStr,
		DeadlineAt:         prev.DeadlineAt,
		State:              state,
		Counts:             counts,
		Members:            members,
		AdditionalBytes:    prev.Workspace.Plan.AdditionalBytes,
		MaxAdditionalBytes: prev.MaxAdditionalBytes,
		ProtectionUntil:    prev.ProtectionUntil,
		CanCancel:          canCancel,
	}

	if err := s.washSaveConfig(r.Context(), "wash_batches", batchID, batch); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	for _, dec := range decisionsToSave {
		_ = s.washSaveConfig(r.Context(), "wash_decisions", batchID+":"+dec.MemberID, dec)
	}
	_ = s.washSaveConfig(r.Context(), "wash_operations", req.OperationID, map[string]string{"batchId": batchID})

	s.logEvent("info", "wash", fmt.Sprintf("提交洗版批次 %s（%s %d/%d 完成，%d 待确认）", batchID, workTitle, counts.Completed, counts.Total, counts.Review))
	WriteJSON(w, http.StatusOK, batch)
}

func (s *Server) applyWashAssetSwap(ctx context.Context, workID, oldAssetID, sourceID, goalStr, nowStr string) string {
	if s.store == nil || s.store.Core == nil || oldAssetID == "" {
		return ""
	}
	newRes := "2160p"
	newHDR := "HDR10"
	if goalStr == "1080p_sdr_hevc" {
		newRes = "1080p"
		newHDR = ""
	}
	// If reusing an existing unverified asset, promote it; otherwise create a replaced record & upgrade active asset
	if strings.HasPrefix(sourceID, "reuse_") {
		reuseID := strings.TrimPrefix(sourceID, "reuse_")
		_ = s.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
			_, _ = tx.ExecContext(wctx, `UPDATE media_asset SET status = 'replaced', updated_at = ? WHERE id = ?`, nowStr, oldAssetID)
			_, err := tx.ExecContext(wctx, `UPDATE media_asset SET status = 'active', resolution = COALESCE(NULLIF(resolution, ''), ?), hdr_format = COALESCE(NULLIF(hdr_format, ''), ?), updated_at = ? WHERE id = ?`, newRes, newHDR, nowStr, reuseID)
			return err
		})
		return reuseID
	}

	newAssetID := "ast_wash_" + randomHex(6)
	var epID, rPath, sPath string
	var fSize int64
	if err := s.store.Core.ReadDB().QueryRowContext(ctx,
		`SELECT COALESCE(episode_id, ''), COALESCE(remote_path, ''), COALESCE(strm_path, ''), COALESCE(file_size_bytes, 0) FROM media_asset WHERE id = ?`,
		oldAssetID,
	).Scan(&epID, &rPath, &sPath, &fSize); err != nil {
		return ""
	}
	_ = s.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(wctx, `UPDATE media_asset SET status = 'replaced', updated_at = ? WHERE id = ?`, nowStr, oldAssetID); err != nil {
			return err
		}
		var epVal any
		if epID != "" {
			epVal = epID
		}
		_, err := tx.ExecContext(wctx, `
			INSERT INTO media_asset (id, work_id, episode_id, remote_id, remote_path, strm_path, file_size_bytes, resolution, hdr_format, bit_depth, status, created_at, updated_at)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 10, 'active', ?, ?)
		`, newAssetID, workID, epVal, "fid_"+newAssetID, rPath, sPath, fSize, newRes, newHDR, nowStr, nowStr)
		return err
	})
	return newAssetID
}

// --- 7. GET /api/v1/wash/batches/operations/{operation_id} ---

func (s *Server) handleV6WashBatchOperation(w http.ResponseWriter, r *http.Request) {
	opID := strings.TrimSpace(r.PathValue("operation_id"))
	var op struct {
		BatchID string `json:"batchId"`
	}
	if !s.washLoadConfig(r.Context(), "wash_operations", opID, &op) || op.BatchID == "" {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "未找到对应的洗版操作回执"})
		return
	}
	var batch washBatchReceipt
	if !s.washLoadConfig(r.Context(), "wash_batches", op.BatchID, &batch) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版批次不存在"})
		return
	}
	WriteJSON(w, http.StatusOK, batch)
}

// --- 8. GET /api/v1/wash/batches/{key} ---

func (s *Server) handleV6WashBatchDetail(w http.ResponseWriter, r *http.Request) {
	batchID := strings.TrimSpace(r.PathValue("key"))
	var batch washBatchReceipt
	if !s.washLoadConfig(r.Context(), "wash_batches", batchID, &batch) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版批次不存在"})
		return
	}
	WriteJSON(w, http.StatusOK, batch)
}

// --- 9. POST /api/v1/wash/batches/{key}/cancel ---

func (s *Server) handleV6WashBatchCancel(w http.ResponseWriter, r *http.Request) {
	if !s.washAvailable() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式已保护：停止洗版批次在当前实例已禁用",
		})
		return
	}
	batchID := strings.TrimSpace(r.PathValue("key"))
	var req struct {
		OperationID string `json:"operationId"`
		Confirm     bool   `json:"confirm"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || !req.Confirm || !washOpIDRe.MatchString(req.OperationID) {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "停止参数无效"})
		return
	}

	// Idempotency replay
	var prevReceipt washCancelReceipt
	if s.washLoadConfig(r.Context(), "wash_cancel_ops", batchID+":"+req.OperationID, &prevReceipt) {
		WriteJSON(w, http.StatusOK, prevReceipt.Batch)
		return
	}

	var batch washBatchReceipt
	if !s.washLoadConfig(r.Context(), "wash_batches", batchID, &batch) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版批次不存在"})
		return
	}

	stopped := 0
	for i := range batch.Members {
		st := batch.Members[i].State
		if st == "queued" || st == "running" || st == "waiting" || st == "review" {
			batch.Members[i].State = "cancelled"
			batch.Members[i].Reason = strPtr("cancelled")
			batch.Members[i].DecisionID = nil
			stopped++
			if batch.Members[i].MemberID != "" {
				var dec washDecision
				if s.washLoadConfig(r.Context(), "wash_decisions", batchID+":"+batch.Members[i].MemberID, &dec) {
					dec.State = "unavailable"
					dec.CanAccept = false
					dec.CanKeep = false
					_ = s.washSaveConfig(r.Context(), "wash_decisions", batchID+":"+batch.Members[i].MemberID, dec)
				}
			}
		}
	}

	batch.Counts = computeWashCounts(batch.Members)
	batch.State, batch.CanCancel = deriveBatchState(batch.Counts)
	if err := s.washSaveConfig(r.Context(), "wash_batches", batchID, batch); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}

	outcome := "nothing_to_stop"
	if stopped > 0 {
		outcome = "stopped"
	}
	receipt := washCancelReceipt{
		BatchID:         batchID,
		OperationID:     req.OperationID,
		Stopped:         stopped,
		ActiveRemaining: batch.Counts.Running + batch.Counts.Waiting + batch.Counts.Review,
		QueuedRemaining: batch.Counts.Queued,
		Outcome:         outcome,
		RecordedAt:      time.Now().UTC().Format(time.RFC3339),
		Batch:           batch,
	}
	_ = s.washSaveConfig(r.Context(), "wash_cancel_ops", batchID+":"+req.OperationID, receipt)

	s.logEvent("info", "wash", fmt.Sprintf("停止洗版批次 %s（停止 %d 项）", batchID, stopped))
	WriteJSON(w, http.StatusOK, batch)
}

// --- 10. GET /api/v1/wash/batches/{key}/cancel-operations/{operation_id} ---

func (s *Server) handleV6WashBatchCancelOperation(w http.ResponseWriter, r *http.Request) {
	batchID := strings.TrimSpace(r.PathValue("key"))
	opID := strings.TrimSpace(r.PathValue("operation_id"))
	var receipt washCancelReceipt
	if !s.washLoadConfig(r.Context(), "wash_cancel_ops", batchID+":"+opID, &receipt) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "停止回执不存在"})
		return
	}
	var latestBatch washBatchReceipt
	if s.washLoadConfig(r.Context(), "wash_batches", batchID, &latestBatch) {
		receipt.Batch = latestBatch
	}
	WriteJSON(w, http.StatusOK, receipt)
}

// --- 11. GET /api/v1/wash/batches/{key}/decisions/{member} ---

func (s *Server) handleV6WashDecisionGet(w http.ResponseWriter, r *http.Request) {
	batchID := strings.TrimSpace(r.PathValue("key"))
	memberID := strings.TrimSpace(r.PathValue("member"))
	var dec washDecision
	if !s.washLoadConfig(r.Context(), "wash_decisions", batchID+":"+memberID, &dec) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "未找到对应的洗版待办"})
		return
	}
	WriteJSON(w, http.StatusOK, dec)
}

// --- 12. POST /api/v1/wash/batches/{key}/decisions/{member} ---

func (s *Server) handleV6WashDecisionSubmit(w http.ResponseWriter, r *http.Request) {
	// P0-08 guard: block fake wash decision acceptance without real 115 replacement.
	if !s.washAvailable() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "洗版已暂停，暂不能确认替换",
		})
		return
	}
	batchID := strings.TrimSpace(r.PathValue("key"))
	memberID := strings.TrimSpace(r.PathValue("member"))

	var req struct {
		OperationID  string `json:"operationId"`
		DecisionHash string `json:"decisionHash"`
		Choice       string `json:"choice"`
		Confirm      bool   `json:"confirm"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || !req.Confirm || !washOpIDRe.MatchString(req.OperationID) || !washHashRe.MatchString(req.DecisionHash) || (req.Choice != "accept" && req.Choice != "keep") {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "确认参数无效"})
		return
	}

	// Idempotency replay
	opKey := batchID + ":" + memberID + ":" + req.OperationID
	var existingReceipt washDecisionReceipt
	if s.washLoadConfig(r.Context(), "wash_decision_ops", opKey, &existingReceipt) {
		WriteJSON(w, http.StatusOK, existingReceipt)
		return
	}

	var dec washDecision
	if !s.washLoadConfig(r.Context(), "wash_decisions", batchID+":"+memberID, &dec) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "未找到对应的洗版待办"})
		return
	}
	if dec.State != "review" || dec.DecisionHash != req.DecisionHash {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "待办已有变化，请刷新后重试"})
		return
	}

	var batch washBatchReceipt
	if !s.washLoadConfig(r.Context(), "wash_batches", batchID, &batch) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版批次不存在"})
		return
	}

	nowStr := time.Now().UTC().Format(time.RFC3339)
	workID := fmt.Sprintf("%s:%d", batch.Kind, batch.TMDBID)
	for i := range batch.Members {
		if batch.Members[i].MemberID == memberID || batch.Members[i].EpisodeKey == dec.EpisodeKey {
			if req.Choice == "accept" {
				receiptID := "wrcpt_" + randomHex(8)
				newAssetID := s.applyWashAssetSwap(r.Context(), workID, batch.Members[i].OldAssetID, batch.Members[i].SourceID, batch.Goal, nowStr)
				batch.Members[i].State = "completed"
				batch.Members[i].Reason = strPtr("accepted_actual")
				batch.Members[i].DecisionID = nil
				batch.Members[i].ReceiptID = strPtr(receiptID)
				batch.Members[i].CanRestore = true
				batch.Members[i].NewAssetID = newAssetID
				dec.State = "accepted"
				dec.ReceiptID = strPtr(receiptID)
			} else {
				batch.Members[i].State = "failed"
				batch.Members[i].Reason = strPtr("kept_original")
				batch.Members[i].DecisionID = nil
				batch.Members[i].CanRestore = false
				dec.State = "kept"
			}
			break
		}
	}
	dec.CanAccept = false
	dec.CanKeep = false

	batch.Counts = computeWashCounts(batch.Members)
	batch.State, batch.CanCancel = deriveBatchState(batch.Counts)
	if err := s.washSaveConfig(r.Context(), "wash_batches", batchID, batch); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	_ = s.washSaveConfig(r.Context(), "wash_decisions", batchID+":"+memberID, dec)

	receipt := washDecisionReceipt{
		OperationID: req.OperationID,
		BatchID:     batchID,
		MemberID:    memberID,
		Choice:      req.Choice,
		RecordedAt:  nowStr,
		Batch:       batch,
	}
	_ = s.washSaveConfig(r.Context(), "wash_decision_ops", opKey, receipt)

	s.logEvent("info", "wash", fmt.Sprintf("洗版待办 %s:%s 已确认：%s", batchID, memberID, req.Choice))
	WriteJSON(w, http.StatusOK, receipt)
}

// --- 13. GET /api/v1/wash/batches/{key}/decisions/{member}/operations/{operation_id} ---

func (s *Server) handleV6WashDecisionOperation(w http.ResponseWriter, r *http.Request) {
	batchID := strings.TrimSpace(r.PathValue("key"))
	memberID := strings.TrimSpace(r.PathValue("member"))
	opID := strings.TrimSpace(r.PathValue("operation_id"))
	var receipt washDecisionReceipt
	if !s.washLoadConfig(r.Context(), "wash_decision_ops", batchID+":"+memberID+":"+opID, &receipt) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "确认回执不存在"})
		return
	}
	var latestBatch washBatchReceipt
	if s.washLoadConfig(r.Context(), "wash_batches", batchID, &latestBatch) {
		receipt.Batch = latestBatch
	}
	WriteJSON(w, http.StatusOK, receipt)
}

// --- 14. POST /api/v1/wash/batches/{key}/undo-preview ---

func (s *Server) handleV6WashUndoPreview(w http.ResponseWriter, r *http.Request) {
	batchID := strings.TrimSpace(r.PathValue("key"))
	var batch washBatchReceipt
	if !s.washLoadConfig(r.Context(), "wash_batches", batchID, &batch) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "洗版批次不存在"})
		return
	}
	if batch.BatchType == "undo" {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "撤销记录不可再次撤销"})
		return
	}

	undoMembers := make([]washUndoMember, 0)
	eligibleCount := 0
	for _, m := range batch.Members {
		if m.State != "completed" || m.ReceiptID == nil || *m.ReceiptID == "" {
			continue
		}
		elig := m.CanRestore && s.washAvailable()
		var reason *string
		if !elig {
			if !s.washAvailable() {
				reason = strPtr("execution_disabled")
			} else if m.RestoreReason != nil && *m.RestoreReason != "" {
				reason = m.RestoreReason
			} else {
				reason = strPtr("restore_ineligible")
			}
		} else {
			eligibleCount++
		}
		undoMembers = append(undoMembers, washUndoMember{
			EpisodeKey: m.EpisodeKey,
			ReceiptID:  m.ReceiptID,
			Eligible:   elig,
			Reason:     reason,
		})
	}

	now := time.Now().UTC()
	previewID := "wupv_" + randomHex(20)
	expiresAt := now.Add(15 * time.Minute).Format(time.RFC3339)
	deadlineAt := now.Add(24 * time.Hour).Format(time.RFC3339)
	canConfirm := eligibleCount > 0 && s.washAvailable()

	rawMembers, _ := json.Marshal(undoMembers)
	intentHash := sha256Hex("wash-undo-v1", previewID, batchID, string(rawMembers))

	preview := washUndoPreview{
		PreviewID:     previewID,
		IntentHash:    intentHash,
		ExpiresAt:     expiresAt,
		DeadlineAt:    deadlineAt,
		CanConfirm:    canConfirm,
		Eligible:      eligibleCount,
		Total:         len(undoMembers),
		Members:       undoMembers,
		OriginBatchID: batchID,
	}
	if err := s.washSaveConfig(r.Context(), "wash_undo_previews", previewID, preview); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	WriteJSON(w, http.StatusOK, preview)
}

// --- 15. POST /api/v1/wash/batches/{key}/undo ---

func (s *Server) handleV6WashBatchUndo(w http.ResponseWriter, r *http.Request) {
	if !s.washAvailable() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "当前仅可查看洗版记录，暂不能撤销",
		})
		return
	}
	batchID := strings.TrimSpace(r.PathValue("key"))
	var req struct {
		PreviewID   string `json:"previewId"`
		IntentHash  string `json:"intentHash"`
		OperationID string `json:"operationId"`
		Confirm     bool   `json:"confirm"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || !req.Confirm || len(req.PreviewID) < 32 || !washHashRe.MatchString(req.IntentHash) || !washOpIDRe.MatchString(req.OperationID) {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "撤销确认参数无效"})
		return
	}

	// Idempotency replay
	var existingOp struct {
		BatchID string `json:"batchId"`
	}
	if s.washLoadConfig(r.Context(), "wash_operations", req.OperationID, &existingOp) && existingOp.BatchID != "" {
		var existingBatch washBatchReceipt
		if s.washLoadConfig(r.Context(), "wash_batches", existingOp.BatchID, &existingBatch) {
			WriteJSON(w, http.StatusOK, existingBatch)
			return
		}
	}

	var prev washUndoPreview
	if !s.washLoadConfig(r.Context(), "wash_undo_previews", req.PreviewID, &prev) || prev.OriginBatchID != batchID {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "撤销预览已失效，请重新预览"})
		return
	}
	if prev.IntentHash != req.IntentHash || !prev.CanConfirm {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "撤销清单已变化，请重新预览"})
		return
	}
	if exp, err := time.Parse(time.RFC3339, prev.ExpiresAt); err != nil || !exp.After(time.Now().UTC()) {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "撤销预览已过期，请重新预览"})
		return
	}

	var orig washBatchReceipt
	if !s.washLoadConfig(r.Context(), "wash_batches", batchID, &orig) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "原洗版批次不存在"})
		return
	}

	eligSet := make(map[string]bool)
	for _, m := range prev.Members {
		if m.Eligible {
			eligSet[m.EpisodeKey] = true
		}
	}

	nowStr := time.Now().UTC().Format(time.RFC3339)
	undoBatchID := "wund_" + randomHex(8)
	undoMembers := make([]washBatchMember, 0, len(eligSet))

	for i := range orig.Members {
		m := &orig.Members[i]
		if !eligSet[m.EpisodeKey] {
			continue
		}
		// Restore old asset in core.db
		if s.store != nil && s.store.Core != nil && m.OldAssetID != "" {
			_ = s.store.Core.Write(r.Context(), func(wctx context.Context, tx *sql.Tx) error {
				if m.NewAssetID != "" {
					_, _ = tx.ExecContext(wctx, `UPDATE media_asset SET status = 'replaced', updated_at = ? WHERE id = ?`, nowStr, m.NewAssetID)
				}
				_, err := tx.ExecContext(wctx, `UPDATE media_asset SET status = 'active', updated_at = ? WHERE id = ?`, nowStr, m.OldAssetID)
				return err
			})
		}
		m.CanRestore = false
		m.RestoreReason = strPtr("already_replaced")
		undoReceiptID := "wundo_" + randomHex(8)
		undoMembers = append(undoMembers, washBatchMember{
			EpisodeKey: m.EpisodeKey,
			State:      "completed",
			Reason:     nil,
			DecisionID: nil,
			CanRestore: false,
			ReceiptID:  strPtr(undoReceiptID),
		})
	}

	if len(undoMembers) == 0 {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "暂无可撤销版本"})
		return
	}

	counts := computeWashCounts(undoMembers)
	state, canCancel := deriveBatchState(counts)
	undoBatch := washBatchReceipt{
		ID:                 undoBatchID,
		BatchType:          "undo",
		OriginBatchID:      strPtr(batchID),
		Kind:               orig.Kind,
		TMDBID:             orig.TMDBID,
		Scope:              orig.Scope,
		Season:             orig.Season,
		Goal:               orig.Goal,
		Mode:               orig.Mode,
		CreatedAt:          nowStr,
		DeadlineAt:         prev.DeadlineAt,
		State:              state,
		Counts:             counts,
		Members:            undoMembers,
		AdditionalBytes:    0,
		MaxAdditionalBytes: 0,
		ProtectionUntil:    nil,
		CanCancel:          canCancel,
	}

	_ = s.washSaveConfig(r.Context(), "wash_batches", batchID, orig)
	if err := s.washSaveConfig(r.Context(), "wash_batches", undoBatchID, undoBatch); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	_ = s.washSaveConfig(r.Context(), "wash_operations", req.OperationID, map[string]string{"batchId": undoBatchID})

	s.logEvent("info", "wash", fmt.Sprintf("执行洗版撤销批次 %s（原批次 %s，恢复 %d 项）", undoBatchID, batchID, counts.Completed))
	WriteJSON(w, http.StatusOK, undoBatch)
}
