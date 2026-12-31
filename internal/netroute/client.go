// Package netroute creates provider clients from an explicit settings snapshot.
package netroute

import (
	"golang.org/x/net/http/httpproxy"
	"net/http"
	"net/url"
	"os"
	"time"
)

// DeploymentBypass reads only the deployment's proxy exclusions, never a proxy URL.
func DeploymentBypass() string {
	if v := os.Getenv("NO_PROXY"); v != "" {
		return v
	}
	return os.Getenv("no_proxy")
}

// NewHTTP builds an application client. Application clients never consult http.ProxyFromEnvironment. NO_PROXY remains
// an independent deployment-level route exclusion, not the source of a proxy.
func NewHTTP(proxyURL, bypass string, timeout time.Duration) *http.Client {
	t := &http.Transport{}
	if base, ok := http.DefaultTransport.(*http.Transport); ok {
		t = base.Clone()
	}
	t.Proxy = nil
	if proxyURL != "" {
		route := (&httpproxy.Config{HTTPProxy: proxyURL, HTTPSProxy: proxyURL, NoProxy: bypass}).ProxyFunc()
		t.Proxy = func(r *http.Request) (*url.URL, error) { return route(r.URL) }
	}
	return &http.Client{Transport: t, Timeout: timeout}
}
