package orchestrator

import (
	"automedia/internal/adapter/operationgate"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strings"
	"time"
	"unicode"

	"automedia/internal/adapter/feedsource"
	"automedia/internal/adapter/pansou"
)

// sourceRead records facts about this lookup, not link validity or media receipt.
type sourceRead struct {
	Provider string `json:"provider"`
	Source   string `json:"source"`
	State    string `json:"state"` // unconfigured, deferred, not_searched, no_results, results, error, protected
	Hits     int    `json:"hits"`
	Reason   string `json:"reason,omitempty"`
}
type lookupResult struct {
	hits                  []pansou.ResourceHit
	reads                 []sourceRead
	successes, pansouHits int
	err                   error
}

var ErrSourceProtection = errors.New("资源来源频控或验证保护，本次停止检索及自动提交")
var ErrSourceBusy = errors.New("来源检索正在进行，本次未执行测试")

// Keep the internal name for existing scheduler callers.
var errSourceProtection = ErrSourceProtection

type telegramCatalog func(context.Context, string) ([]pansou.ResourceHit, bool, error)

func (o *Orchestrator) SetTelegramCatalog(f telegramCatalog) {
	o.mu.Lock()
	defer o.mu.Unlock()
	o.telegramCatalog = f
}
func (o *Orchestrator) localCatalog() telegramCatalog {
	o.mu.Lock()
	defer o.mu.Unlock()
	return o.telegramCatalog
}
func (o *Orchestrator) externalSources(ctx context.Context) ([]feedsource.Source, error) {
	rows, e := o.store.Core.ReadDB().QueryContext(ctx, "SELECT key,value_json FROM app_config WHERE section='external_sources' ORDER BY key")
	if e != nil {
		return nil, e
	}
	defer rows.Close()
	out := []feedsource.Source{}
	for rows.Next() {
		var key, raw string
		var v feedsource.Source
		if e = rows.Scan(&key, &raw); e != nil {
			return nil, e
		}
		if json.Unmarshal([]byte(raw), &v) != nil || v.ID != key {
			return nil, errors.New("外部来源配置无法核对")
		}
		if v.Enabled && (v.Kind == "rss" || v.Kind == "torznab") && v.Address != "" {
			out = append(out, v)
		}
	}
	return out, rows.Err()
}

// SourceAvailable is a local eligibility check, not a remote health probe.
func (o *Orchestrator) SourceAvailable(ctx context.Context) bool {
	if o == nil || o.store == nil {
		return false
	}
	if o.pansou != nil && o.pansou.BaseURL() != "" {
		return true
	}
	if v, e := o.externalSources(ctx); e == nil && len(v) > 0 {
		return true
	}
	if f := o.localCatalog(); f != nil {
		_, ok, e := f(ctx, "")
		return e == nil && ok
	}
	return false
}
func (o *Orchestrator) rateFence(ctx context.Context) error {
	var until int64
	e := o.store.Runtime.ReadDB().QueryRowContext(ctx, "SELECT retry_after FROM source_poll_state WHERE source_key='global'").Scan(&until)
	if e != nil && !errors.Is(e, sql.ErrNoRows) {
		return errors.New("无法读取来源保护状态")
	}
	if until > time.Now().Unix() {
		return errSourceProtection
	}
	return nil
}
func binding(src feedsource.Source) string {
	return fmt.Sprintf("%x", sha256.Sum256([]byte(src.Kind+"\x00"+src.Address+"\x00"+src.Token)))
}
func (o *Orchestrator) protectSource(ctx context.Context, key, version string, wait time.Duration) error {
	// A provider's protective response stops the whole automatic lookup path;
	// do not use another source or the 115 submit path as a fallback.
	until := time.Now().Add(max(wait, time.Hour)).Unix() + 1
	e := o.store.Runtime.Write(context.WithoutCancel(ctx), func(ctx context.Context, tx *sql.Tx) error {
		for _, k := range []string{"global", key} {
			_, e := tx.ExecContext(ctx, `INSERT INTO source_poll_state(source_key,binding,retry_after,reason) VALUES(?,?,?,'provider_protection') ON CONFLICT(source_key) DO UPDATE SET binding=excluded.binding,retry_after=max(source_poll_state.retry_after,excluded.retry_after),reason=excluded.reason,fetched_at=CASE WHEN source_poll_state.binding=excluded.binding THEN source_poll_state.fetched_at ELSE 0 END,hits_json=CASE WHEN source_poll_state.binding=excluded.binding THEN source_poll_state.hits_json ELSE '[]' END`, k, version, until)
			if e != nil {
				return e
			}
		}
		return nil
	})
	if e != nil {
		*o.sourceProtectionFailed = true
		return errors.New("来源保护状态保存失败，已停止检索")
	}
	return errSourceProtection
}

// ResetSourceProtection clears persisted global/provider protection fences under sourceMu.
func (o *Orchestrator) ResetSourceProtection(ctx context.Context) error {
	if o == nil || o.store == nil || o.store.Runtime == nil || o.sourceMu == nil || o.sourceProtectionFailed == nil {
		return errors.New("资源来源服务未就绪")
	}
	for !o.sourceMu.TryLock() {
		select {
		case <-ctx.Done():
			return ErrSourceBusy
		case <-time.After(25 * time.Millisecond):
		}
	}
	defer o.sourceMu.Unlock()
	if err := o.store.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, `UPDATE source_poll_state SET retry_after=0, reason='' WHERE reason='provider_protection' OR source_key='global'`)
		return e
	}); err != nil {
		return err
	}
	*o.sourceProtectionFailed = false
	return nil
}

// ProbeExternalSource is an explicit connectivity test, not a discovery job.
// Its protective response is shared with scheduled searches and survives restarts.
// lockSource admits exactly one source request/lookup at a time, with a
// cancellable wait. No external call is permitted without a live runtime
// store and its durable global protection state.
func (o *Orchestrator) lockSource(ctx context.Context) error {
	if o == nil || o.store == nil || o.store.Runtime == nil || o.sourceMu == nil || o.sourceProtectionFailed == nil {
		return errors.New("资源来源服务未就绪")
	}
	for !o.sourceMu.TryLock() {
		select {
		case <-ctx.Done():
			return ErrSourceBusy
		case <-time.After(25 * time.Millisecond):
		}
	}
	if e := o.sourceFenceLocked(ctx); e != nil {
		o.sourceMu.Unlock()
		return e
	}
	return nil
}
func (o *Orchestrator) sourceFenceLocked(ctx context.Context) error {
	if ctx.Err() != nil {
		return ErrSourceBusy
	}
	if *o.sourceProtectionFailed {
		return ErrSourceProtection
	}
	return o.rateFence(ctx)
}

// ProbeExternalSource is an explicit connectivity test, not a discovery job.
// Its protective response is shared with scheduled searches and survives restarts.
func (o *Orchestrator) ProbeExternalSource(ctx context.Context, src feedsource.Source, admit ...func(context.Context) error) (int, error) {
	if e := o.lockSource(ctx); e != nil {
		return 0, e
	}
	defer o.sourceMu.Unlock()
	// The saved-source caller can revalidate its exact configuration snapshot
	// after waiting for the same source lock as unattended searches.
	if len(admit) > 0 && admit[0] != nil {
		if e := admit[0](ctx); e != nil {
			return 0, e
		}
	}
	status, e := feedsource.Probe(ctx, src)
	var p *feedsource.Protection
	if errors.As(e, &p) {
		v := binding(src)
		key := "feed:" + src.ID
		if src.ID == "" {
			key = "feed:draft:" + v
		}
		return status, o.protectSource(ctx, key, v, p.Wait)
	}
	return status, e
}

// sourceWindow reserves a bounded round-robin slice in a runtime-only row;
// stable IDs survive updates, deactivation, deletion and process restart.
func (o *Orchestrator) sourceWindow(ctx context.Context, sources []feedsource.Source) (selected, deferred []feedsource.Source, e error) {
	const budget = 10
	if len(sources) <= budget {
		return sources, nil, nil
	}
	sort.Slice(sources, func(i, j int) bool { return sources[i].ID < sources[j].ID })
	request := ctx
	e = o.store.Runtime.Write(context.WithoutCancel(ctx), func(ctx context.Context, tx *sql.Tx) error {
		if request.Err() != nil {
			return request.Err()
		}
		var cursor string
		e := tx.QueryRowContext(ctx, "SELECT binding FROM source_poll_state WHERE source_key='external_cursor'").Scan(&cursor)
		if e != nil && !errors.Is(e, sql.ErrNoRows) {
			return e
		}
		start := sort.Search(len(sources), func(i int) bool { return sources[i].ID > cursor })
		if start >= len(sources) {
			start = 0
		}
		for i := 0; i < len(sources); i++ {
			src := sources[(start+i)%len(sources)]
			if i < budget {
				selected = append(selected, src)
			} else {
				deferred = append(deferred, src)
			}
		}
		_, e = tx.ExecContext(ctx, `INSERT INTO source_poll_state(source_key,binding) VALUES('external_cursor',?) ON CONFLICT(source_key) DO UPDATE SET binding=excluded.binding`, selected[len(selected)-1].ID)
		return e
	})
	if e != nil {
		return nil, nil, errors.New("无法保存外部来源公平游标")
	}
	return selected, deferred, nil
}
func (o *Orchestrator) feedHits(ctx context.Context, src feedsource.Source, title string) ([]pansou.ResourceHit, error) {
	key, version := "feed:"+src.ID, binding(src)
	var cached string
	var fetched, until int64
	e := o.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT fetched_at,hits_json,retry_after FROM source_poll_state WHERE source_key=? AND binding=?`, key, version).Scan(&fetched, &cached, &until)
	if e != nil && !errors.Is(e, sql.ErrNoRows) {
		return nil, errors.New("无法读取来源状态")
	}
	if until > time.Now().Unix() {
		return nil, errSourceProtection
	}
	if src.Kind == "rss" && fetched > time.Now().Add(-5*time.Minute).Unix() {
		var hits []pansou.ResourceHit
		if json.Unmarshal([]byte(cached), &hits) != nil {
			return nil, errors.New("无法读取 RSS 本地缓存")
		}
		// Renaming a source must not leave the old label in a fresh cache.
		for i := range hits {
			hits[i].Source = src.Kind + ":" + src.Name
			hits[i].SourceID = src.ID
			hits[i].SourceBinding = version
		}
		return hits, nil
	}
	hits, e := feedsource.Search(ctx, src, title)
	var protection *feedsource.Protection
	if errors.As(e, &protection) {
		return nil, o.protectSource(ctx, key, version, protection.Wait)
	}
	if e != nil {
		return nil, e
	}
	// Re-read the current source; stale results cannot re-authorize a deleted,
	// disabled or rebound endpoint after the network wait.
	current, e := o.externalSources(ctx)
	if e != nil {
		return nil, e
	}
	valid := false
	for _, v := range current {
		if v.ID == src.ID && binding(v) == version {
			valid = true
			for i := range hits {
				hits[i].Source = v.Kind + ":" + v.Name
				hits[i].SourceID = src.ID
				hits[i].SourceBinding = version
			}
			break
		}
	}
	if !valid {
		return nil, errors.New("来源配置已变化，本次结果未采用")
	}
	if src.Kind == "rss" {
		raw, e := json.Marshal(hits)
		if e != nil {
			return nil, e
		}
		e = o.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
			_, e := tx.ExecContext(ctx, `INSERT INTO source_poll_state(source_key,binding,fetched_at,hits_json) VALUES(?,?,?,?) ON CONFLICT(source_key) DO UPDATE SET binding=excluded.binding,fetched_at=excluded.fetched_at,hits_json=excluded.hits_json,retry_after=0,reason=''`, key, version, time.Now().Unix(), string(raw))
			return e
		})
		if e != nil {
			return nil, errors.New("无法保存 RSS 本地缓存")
		}
	}
	return hits, nil
}
func (r *lookupResult) add(provider, source string, hits []pansou.ResourceHit, e error) {
	state := "no_results"
	if e != nil {
		state = "error"
		if errors.Is(e, errSourceProtection) {
			state = "protected"
		}
	} else {
		r.successes++
		if len(hits) > 0 {
			state = "results"
		}
		r.hits = append(r.hits, hits...)
	}
	read := sourceRead{Provider: provider, Source: source, State: state, Hits: len(hits)}
	if e != nil {
		read.Reason = "本来源未完成检索"
		if errors.Is(e, errSourceProtection) {
			read.Reason = errSourceProtection.Error()
		} else if errors.Is(e, feedsource.ErrAuth) || errors.Is(e, pansou.ErrAuthRejected) {
			read.Reason = "来源鉴权失败"
		} else if errors.Is(e, feedsource.ErrNetwork) {
			read.Reason = feedsource.ErrNetwork.Error()
		} else if errors.Is(e, feedsource.ErrResponse) || errors.Is(e, pansou.ErrInvalidResponse) {
			read.Reason = "来源响应无效"
		}
	}
	r.reads = append(r.reads, read)
}
func (o *Orchestrator) lookupSources(ctx context.Context, title string, policy sourcePolicy) lookupResult {
	// One automatic reader at a time, including Express vs unattended, so a
	// protective response is durably recorded before the next source request.
	r := lookupResult{}
	if e := o.lockSource(ctx); e != nil {
		r.err = e
		state := "error"
		if errors.Is(e, ErrSourceProtection) {
			state = "protected"
		}
		r.reads = append(r.reads, sourceRead{State: state})
		return r
	}
	defer o.sourceMu.Unlock()
	if e := operationgate.Check(ctx); e != nil {
		r.err = e
		return r
	}
	if f := o.localCatalog(); f != nil {
		hits, configured, e := f(ctx, title)
		if configured || e != nil {
			r.add("telegram", "Telegram 本地索引", hits, e)
		} else {
			r.reads = append(r.reads, sourceRead{Provider: "telegram", Source: "Telegram 本地索引", State: "unconfigured"})
		}
	} else {
		r.reads = append(r.reads, sourceRead{Provider: "telegram", Source: "Telegram 本地索引", State: "unconfigured"})
	}
	external, e := o.externalSources(ctx)
	if e != nil {
		r.add("external", "外部来源", nil, e)
	}
	if len(external) == 0 && e == nil {
		r.reads = append(r.reads, sourceRead{Provider: "external", Source: "外部来源", State: "unconfigured"})
	}
	external, deferred, e := o.sourceWindow(ctx, external)
	if e != nil {
		r.err = e
		return r
	}
	// Preference changes ordering within the selected window only. It cannot
	// exclude the remaining sources indefinitely.
	sort.SliceStable(external, func(i, j int) bool {
		return external[i].Kind == strings.ToLower(policy.PreferredSource) && external[j].Kind != strings.ToLower(policy.PreferredSource)
	})
	for _, src := range deferred {
		r.reads = append(r.reads, sourceRead{Provider: src.Kind, Source: src.Name, State: "deferred", Reason: "本轮限额，后续轮换"})
	}
	for _, src := range external {
		if e := operationgate.Check(ctx); e != nil {
			r.err = e
			return r
		}
		// Revalidate enabled binding immediately before contacting the endpoint.
		current, e := o.externalSources(ctx)
		valid := false
		if e == nil {
			for _, v := range current {
				if v.ID == src.ID && binding(v) == binding(src) {
					valid = true
					break
				}
			}
		}
		if !valid {
			r.reads = append(r.reads, sourceRead{Provider: src.Kind, Source: src.Name, State: "not_searched"})
			continue
		}
		hits, e := o.feedHits(ctx, src, title)
		r.add(src.Kind, src.Name, onlyTitle(hits, title), e)
		if errors.Is(e, errSourceProtection) || *o.sourceProtectionFailed {
			r.err = errSourceProtection
			return r
		}
		if e := operationgate.Check(ctx); e != nil {
			r.err = e
			return r
		}
		if ctx.Err() != nil {
			r.err = ctx.Err()
			return r
		}
	}
	if e := operationgate.Check(ctx); e != nil {
		r.err = e
		return r
	}
	if o.pansou != nil && o.pansou.BaseURL() != "" {
		hits, e := o.searchPanSouLocked(ctx, o.pansou, title, false)
		if errors.Is(e, ErrSourceProtection) {
			r.err = e
			r.add("pansou", "PanSou", nil, e)
			return r
		}
		for i := range hits {
			hits[i].Provider = "pansou"
		}
		r.pansouHits = len(hits)
		r.add("pansou", "PanSou", hits, e)
	} else {
		r.reads = append(r.reads, sourceRead{Provider: "pansou", Source: "PanSou", State: "unconfigured"})
	}
	if e := operationgate.Check(ctx); e != nil {
		r.err = e
		return r
	}
	if r.successes == 0 {
		r.err = errors.New("资源来源未配置或均未完成检索")
	}
	return r
}

// The feed response may be unrelated to this work. This narrows the local
// search only; the canonical identity resolver still controls eligibility.
func onlyTitle(hits []pansou.ResourceHit, title string) []pansou.ResourceHit {
	norm := func(s string) string {
		return strings.Map(func(r rune) rune {
			if unicode.IsLetter(r) || unicode.IsNumber(r) {
				return unicode.ToLower(r)
			}
			return -1
		}, s)
	}
	wanted := norm(title)
	if wanted == "" {
		return nil
	}
	out := make([]pansou.ResourceHit, 0, len(hits))
	for _, h := range hits {
		if strings.Contains(norm(h.Title), wanted) {
			out = append(out, h)
		}
	}
	return out
}
func (o *Orchestrator) sourceStillAllowed(ctx context.Context, h pansou.ResourceHit, title string) bool {
	if h.SourceID == "" {
		return h.Provider == "pansou" || h.Provider == ""
	}
	switch h.Provider {
	case "rss", "torznab":
		current, e := o.externalSources(ctx)
		if e != nil {
			return false
		}
		for _, v := range current {
			if v.ID == h.SourceID && binding(v) == h.SourceBinding {
				return true
			}
		}
	case "telegram":
		if f := o.localCatalog(); f != nil {
			hits, ok, e := f(ctx, title)
			if e == nil && ok {
				for _, v := range hits {
					if v.SourceID == h.SourceID && v.SourceBinding == h.SourceBinding && v.Link == h.Link && v.Password == h.Password && v.Title == h.Title {
						return true
					}
				}
			}
		}
	}
	return false
}
