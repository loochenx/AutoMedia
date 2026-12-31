package pan115

import "net/http"

// firstResponseTransport makes the authenticated JSON API's very first HTTP
// response observable. net/http.Client parses Location before CheckRedirect;
// invalid values can otherwise discard the response and hide a challenge.
// Keep status, challenge headers and body, but never give its redirect parser
// a Location to parse. No original response/header or configured transport
// is mutated. The caller remains responsible for closing the original body.
type firstResponseTransport struct{ base http.RoundTripper }

func (t firstResponseTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	resp, err := t.base.RoundTrip(r)
	if resp == nil || err != nil || resp.StatusCode < 300 || resp.StatusCode >= 400 {
		return resp, err
	}
	out := *resp
	out.Header = resp.Header.Clone()
	out.Header.Del("Location")
	return &out, nil
}

// Preserve legacy cancellation and idle-connection hooks of the configured
// transport. Modern transports use the same request's context and deadline.
func (t firstResponseTransport) CancelRequest(r *http.Request) {
	if c, ok := t.base.(interface{ CancelRequest(*http.Request) }); ok {
		c.CancelRequest(r)
	}
}

func (t firstResponseTransport) CloseIdleConnections() {
	if c, ok := t.base.(interface{ CloseIdleConnections() }); ok {
		c.CloseIdleConnections()
	}
}

func firstResponseClient(original *http.Client) *http.Client {
	hc := *original
	base := hc.Transport
	if base == nil {
		base = http.DefaultTransport
	}
	hc.Transport = firstResponseTransport{base: base}
	hc.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	return &hc
}
