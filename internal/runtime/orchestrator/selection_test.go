package orchestrator

import (
	"automedia/internal/identity"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/storage"
	"automedia/internal/pipeline"
	"automedia/internal/resourcehealth"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/storage/pathmap"
)

func TestRankedSearchUsesDurableFactsAfterReconstruction(t *testing.T) {
	const hi = "code115://b-hq"
	const lo = "code115://a-lq"
	for _, tc := range []struct {
		name           string
		reversed, dead bool
		want           string
	}{{"low-first", false, false, hi}, {"high-first", true, false, hi}, {"preferred-dead-before-restart", true, true, lo}} {
		t.Run(tc.name, func(t *testing.T) {
			old, f := setupDelivery(t)
			ctx := context.Background()
			if e := old.store.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
				_, e := tx.Exec(`UPDATE subscription SET source_pref_json='{"preferredSource":"telegram"}',quality_policy_json='{"resolution":"4K","quality":"HEVC"}'`)
				return e
			}); e != nil {
				t.Fatal(e)
			}
			if tc.dead {
				if e := old.store.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error { return resourcehealth.MarkDead(c, tx, hi, "pansou_dead") }); e != nil {
					t.Fatal(e)
				}
			}
			a := []map[string]string{{"url": lo, "note": "测试剧 S01E01 720p AVC", "source": "rss_demo"}, {"url": hi, "note": "测试剧 S01E01 2160p HEVC", "source": "tg_demo"}}
			if tc.reversed {
				slices.Reverse(a)
			}
			ps := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				json.NewEncoder(w).Encode(map[string]any{"code": 0, "data": map[string]any{"merged_by_type": map[string]any{"115": a}}})
			}))
			defer ps.Close()
			o := New(old.store, old.jc, pansou.NewClient(pansou.Config{BaseURL: ps.URL}), old.events, old.cfg)
			o.SetDelivery(old.getDelivery())
			job, e := o.EnqueueReconcile(ctx, "sub", jobcenter.LaneExpress, "manual")
			if e != nil {
				t.Fatal(e)
			}
			var result ReconcileSummary
			var status, payload string
			for deadline := time.Now().Add(4 * time.Second); time.Now().Before(deadline); time.Sleep(time.Millisecond * 10) {
				if e = o.store.Runtime.ReadDB().QueryRow("SELECT status,payload_json FROM job_run WHERE id=?", job).Scan(&status, &payload); e != nil {
					t.Fatal(e)
				}
				if status == "succeeded" || status == "failed" {
					break
				}
			}
			if e = json.Unmarshal([]byte(payload), &result); e != nil {
				t.Fatal(e)
			}
			f.mu.Lock()
			defer f.mu.Unlock()
			if status != "succeeded" || !slices.Equal(f.acquiredURLs, []string{tc.want}) || result.DeliveredCount != 1 || len(result.SampleHits) == 0 || len(result.CandidateAttempts) != 1 || result.CandidateAttempts[0].ResourceID != resourceIDFor("tv:1", tc.want) || result.CandidateAttempts[0].Basis == "" || (result.DeadHits == 1) != tc.dead {
				t.Fatalf("status %s, acquisitions %v; summary %+v", status, f.acquiredURLs, result)
			}
		})
	}
}
func TestRankTiesAndEvidenceAreDeterministic(t *testing.T) {
	a := []pansou.ResourceHit{{Link: "3", Title: "弱 720p h264", Source: "rss:x"}, {Link: "2", Title: "片 4K DOVI H.265", Source: "tg_2"}, {Link: "1", Title: "片 2160p Dolby Vision x265", Source: "telegram:x"}}
	for _, p := range []sourcePolicy{{"telegram", "4K", "HEVC,Dolby Vision"}, {}} {
		x := slices.Clone(a)
		y := slices.Clone(a)
		slices.Reverse(y)
		p.rank(x)
		p.rank(y)
		if !slices.Equal(x, y) || x[0].Link != "1" {
			t.Fatalf("rank: %+v vs %+v", x, y)
		}
	}
	if hasSpec("4K", "S04K") || hasSpec("HEVC", "x2650") || !hasSpec("HDR", "[HDR10+]") {
		t.Fatal("spec token boundaries")
	}
}

type lateMark struct {
	*fakeStorageAcquirer
	mark    func()
	permits int
}

func (h *lateMark) Acquire(ctx context.Context, r storage.AcquireRequest) (storage.AcquireResult, error) {
	h.mark()
	h.permits++
	if e := r.BeforeReceive(ctx); e != nil {
		return storage.AcquireResult{}, errors.Join(pan115.ErrSharePreflight, e)
	}
	return h.fakeStorageAcquirer.Acquire(ctx, r)
}
func TestNegativeAtFinalReceiveBoundary(t *testing.T) {
	o, f := setupDelivery(t)
	ctx := context.Background()
	h := &lateMark{fakeStorageAcquirer: f, mark: func() {
		if e := o.store.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
			return resourcehealth.MarkDead(c, tx, reviewShare, "pansou_dead")
		}); e != nil {
			t.Fatal(e)
		}
	}}
	p, e := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", CloudRecycleRoot: "/Recycle", LocalSTRMRoot: t.TempDir()})
	if e != nil {
		t.Fatal(e)
	}
	o.SetDelivery(DeliveryDeps{Executor: pipeline.NewExecutor(h, h, pan115.NewCoordinator(0, nil), p, NewSQLiteIntentStore(o.store), nil, nil, nil)})
	if runReview(t, o, reviewShare) == nil || h.permits != 1 || len(f.acquiredURLs) != 0 || len(f.movedFiles) != 0 {
		t.Fatalf("permits=%d acquired=%v moved=%v", h.permits, f.acquiredURLs, f.movedFiles)
	}
}
func TestCredentialsTransientAndRiskDoNotPoisonLink(t *testing.T) {
	for _, e := range []error{pan115.ErrAccessCodeInvalid, pan115.ErrAuthExpired, pan115.ErrRiskControl, pan115.ErrSharePreflight, pipeline.ErrUnknownRemotePending} {
		o, f := setupDelivery(t)
		f.failURLs[reviewShare] = e
		_ = runReview(t, o, reviewShare)
		dead, readErr := resourcehealth.IsDead(context.Background(), o.store.Runtime.ReadDB(), reviewShare, "")
		if readErr != nil || dead {
			t.Fatalf("%v -> dead=%t err=%v", e, dead, readErr)
		}
	}
}
func TestDeadHitReadErrorNeverAcquires(t *testing.T) {
	o, f := setupDelivery(t)
	ctx := context.Background()
	if err := o.store.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.Exec("ALTER TABLE link_negative_cache RENAME TO unavailable_for_fixture")
		return e
	}); err != nil {
		t.Fatal(err)
	}
	if err := runReview(t, o, reviewShare); err == nil || len(f.acquiredURLs) != 0 || len(f.ensuredDirs) != 0 {
		t.Fatalf("eligibility error acquired: %v,%v", err, f.acquiredURLs)
	}
}
func TestSelectionAttemptLimitAndAccountStops(t *testing.T) {
	for _, tc := range []struct {
		name    string
		failure error
		calls   int
	}{{"five_distinct", pan115.ErrShareExpired, 5}, {"rate_limit", pan115.ErrRiskControl, 1}, {"auth", pan115.ErrAuthExpired, 1}, {"ambiguous", pan115.ErrReceiveUnknown, 1}} {
		t.Run(tc.name, func(t *testing.T) {
			ctx := context.Background()
			o, f := setupDelivery(t)
			var hits []pansou.ResourceHit
			for i := 0; i < 7; i++ {
				k := fmt.Sprintf("code115://choice-%d", i)
				f.failURLs[k] = tc.failure
				hits = append(hits, pansou.ResourceHit{Link: k, LinkType: "pan115_share"})
			}
			n, _ := o.executeAutoChase(ctx, identity.WorkContext{WorkID: "tv:1", PrimaryTMDBID: 1, Title: "测试剧", MediaType: "tv"}, "tv", "", 2022, "sub", []pipeline.PlannedOrder{{CanonicalEpisodeID: "tv:1:S01E01"}}, hits, jobcenter.LaneExpress, "")
			if len(f.acquiredURLs) != tc.calls || n != 0 {
				t.Fatalf("%s: calls=%v n=%d", tc.name, f.acquiredURLs, n)
			}
		})
	}
}

func TestUnprovenPackRemainsVisibleWithoutAutoTransfer(t *testing.T) {
	for _, includeProven := range []bool{false, true} {
		t.Run(fmt.Sprint(includeProven), func(t *testing.T) {
			old, f := setupDelivery(t)
			addEpisode(t, old)
			const pack = "code115://unproven-pack"
			const single = "code115://verified-coordinate"
			hits := []map[string]string{{"url": pack, "note": "测试剧 2160p HEVC 全集", "source": "tg_demo"}}
			if includeProven {
				hits = append(hits, map[string]string{"url": single, "note": "测试剧 S01E01 720p AVC", "source": "rss_demo"})
			}
			ps := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				json.NewEncoder(w).Encode(map[string]any{"code": 0, "data": map[string]any{"merged_by_type": map[string]any{"115": hits}}})
			}))
			defer ps.Close()
			o := New(old.store, old.jc, pansou.NewClient(pansou.Config{BaseURL: ps.URL}), old.events, old.cfg)
			o.SetDelivery(old.getDelivery())
			if err := o.runReconcile(context.Background(), "audit", "sub", jobcenter.LaneUnattended, "scheduled", orderScope{}); err != nil {
				t.Fatal(err)
			}
			var n int
			if err := o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM discovered_resource WHERE share_url=? AND matched=0", pack).Scan(&n); err != nil || n != 1 {
				t.Fatalf("unproven pack catalog persistence: %d %v", n, err)
			}
			f.mu.Lock()
			defer f.mu.Unlock()
			if includeProven {
				if !slices.Equal(f.acquiredURLs, []string{single}) {
					t.Fatalf("wrong candidate priority: %v", f.acquiredURLs)
				}
			} else if len(f.acquiredURLs) != 0 || len(f.ensuredDirs) != 0 {
				t.Fatalf("unproven pack was submitted: %v", f.acquiredURLs)
			}
		})
	}
}
