package orchestrator

import (
	"context"
	"errors"

	"automedia/internal/adapter/pansou"
)

// All production PanSou networking enters here. Federation already owns the
// source mutex across its whole search window; explicit API calls take that
// same mutex via guardedPanSou. On a protective response never return partial
// data, and never release admission before the durable fence is recorded.
func guardedPanSouLocked[T any](o *Orchestrator, ctx context.Context, client *pansou.Client, call func(*pansou.Client) (T, error)) (T, error) {
	var zero T
	if client == nil || client.BaseURL() == "" {
		return zero, pansou.ErrUnavailable
	}
	if e := o.sourceFenceLocked(ctx); e != nil {
		return zero, errors.Join(ErrSourceProtection, e)
	}
	v, e := call(client)
	if errors.Is(e, pansou.ErrRateLimited) || errors.Is(e, pansou.ErrSourceProtected) {
		saved := o.protectSource(ctx, "pansou", client.BindingDigest(), pansou.ProtectionWait(e))
		return zero, errors.Join(ErrSourceProtection, saved, e)
	}
	return v, e
}
func guardedPanSou[T any](o *Orchestrator, ctx context.Context, client *pansou.Client, call func(*pansou.Client) (T, error)) (T, error) {
	var zero T
	if client == nil || client.BaseURL() == "" {
		return zero, pansou.ErrUnavailable
	}
	if e := o.lockSource(ctx); e != nil {
		return zero, e
	}
	defer o.sourceMu.Unlock()
	return guardedPanSouLocked(o, ctx, client, call)
}
func (o *Orchestrator) searchPanSouLocked(ctx context.Context, client *pansou.Client, title string, refresh bool) ([]pansou.ResourceHit, error) {
	return guardedPanSouLocked(o, ctx, client, func(c *pansou.Client) ([]pansou.ResourceHit, error) { return c.Search(ctx, title, refresh) })
}
func (o *Orchestrator) SearchPanSou(ctx context.Context, client *pansou.Client, title string, refresh bool) ([]pansou.ResourceHit, error) {
	if client == nil || client.BaseURL() == "" {
		return nil, pansou.ErrUnavailable
	}
	if e := o.lockSource(ctx); e != nil {
		return nil, e
	}
	defer o.sourceMu.Unlock()
	return o.searchPanSouLocked(ctx, client, title, refresh)
}
func (o *Orchestrator) CheckPanSouLinks(ctx context.Context, client *pansou.Client, items []map[string]string) ([]pansou.LinkCheck, error) {
	return guardedPanSou(o, ctx, client, func(c *pansou.Client) ([]pansou.LinkCheck, error) { return c.CheckLinks(ctx, items) })
}
func (o *Orchestrator) ProbePanSou(ctx context.Context, client *pansou.Client) (pansou.HealthInfo, error) {
	return guardedPanSou(o, ctx, client, func(c *pansou.Client) (pansou.HealthInfo, error) { return c.HealthDetails(ctx) })
}
