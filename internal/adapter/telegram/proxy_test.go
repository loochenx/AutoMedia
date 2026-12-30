package telegram

import (
	"bufio"
	"context"
	"encoding/base64"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestAccountProxyRejectsInvalidAndNeverReportsSecret(t *testing.T) {
	if r, err := resolverForProxy(""); r != nil || err != nil {
		t.Fatalf("direct: %v", err)
	}
	for _, s := range []string{"ftp://user:PRIVATE@host:21", "http://proxy/%yyPRIVATE", "http://proxy?pass=PRIVATE"} {
		if _, err := resolverForProxy(s); err == nil || strings.Contains(err.Error(), "PRIVATE") {
			t.Fatal("invalid proxy error")
		}
	}
}

func TestAccountProxyConnectAndBufferedData(t *testing.T) {
	target := "dc.example.invalid:443"
	meta := make(chan bool, 1)
	proxyServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		meta <- r.Method == "CONNECT" && r.Host == target && r.Header.Get("Proxy-Authorization") == "Basic "+base64.StdEncoding.EncodeToString([]byte("fixture:secret"))
		c, rw, err := w.(http.Hijacker).Hijack()
		if err != nil {
			return
		}
		defer c.Close()
		_, _ = rw.WriteString("HTTP/1.1 200 Connection Established\r\n\r\nREADY")
		_ = rw.Flush()
	}))
	defer proxyServer.Close()
	dial, err := proxyDial(strings.Replace(proxyServer.URL, "http://", "http://fixture:secret@", 1))
	if err != nil {
		t.Fatal(err)
	}
	c, err := dial(context.Background(), "tcp", target)
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	b := make([]byte, 5)
	if _, err = io.ReadFull(c, b); err != nil || string(b) != "READY" || !<-meta {
		t.Fatal("bad tunnel", err)
	}
}

func TestAccountProxyRejectDoesNotFallBackToDirect(t *testing.T) {
	p := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(407)
		_, _ = w.Write([]byte("private response"))
	}))
	defer p.Close()
	d, err := proxyDial(p.URL)
	if err != nil {
		t.Fatal(err)
	}
	_, err = d(context.Background(), "tcp", "dc.example.invalid:443")
	if err == nil || !strings.Contains(err.Error(), "407") || strings.Contains(err.Error(), "private") {
		t.Fatal("unsanitized or missing proxy rejection")
	}
}

func TestAccountProxyHTTPSVerifiesCertificate(t *testing.T) {
	p := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Error("untrusted TLS must not carry CONNECT credentials")
	}))
	defer p.Close()
	d, err := proxyDial(p.URL)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = d(context.Background(), "tcp", "dc.example.invalid:443"); err == nil {
		t.Fatal("accepted untrusted TLS proxy")
	}
}

func TestAccountProxyCancelDuringHandshake(t *testing.T) {
	seen := make(chan struct{})
	released := make(chan struct{})
	p := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { close(seen); <-released }))
	defer p.Close()
	defer close(released)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	d, err := proxyDial(p.URL)
	if err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() { _, err := d(ctx, "tcp", "dc.example.invalid:443"); done <- err }()
	select {
	case <-seen:
	case <-time.After(time.Second):
		t.Fatal("proxy not contacted")
	}
	cancel()
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("canceled handshake succeeded")
		}
	case <-time.After(time.Second):
		t.Fatal("cancel did not interrupt CONNECT")
	}
}

func TestAccountProxySOCKSUsesConfiguredEndpoint(t *testing.T) {
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	seen := make(chan bool, 1)
	go func() {
		c, e := l.Accept()
		if e != nil {
			return
		}
		defer c.Close()
		_ = c.SetDeadline(time.Now().Add(time.Second))
		r := bufio.NewReader(c)
		v, e := r.ReadByte()
		if e != nil {
			return
		}
		n, e := r.ReadByte()
		if e != nil {
			return
		}
		io.CopyN(io.Discard, r, int64(n))
		_, _ = c.Write([]byte{5, 0})
		b := make([]byte, 5)
		if _, e := io.ReadFull(r, b); e != nil {
			return
		}
		host := make([]byte, int(b[4]))
		if _, e := io.ReadFull(r, host); e != nil {
			return
		}
		var port [2]byte
		if _, e := io.ReadFull(r, port[:]); e != nil {
			return
		}
		seen <- v == 5 && b[1] == 1 && b[3] == 3 && string(host) == "dc.example.invalid" && port == [2]byte{1, 187}
		_, _ = c.Write([]byte{5, 0, 0, 1, 127, 0, 0, 1, 0, 1})
	}()
	d, err := proxyDial("socks5://" + l.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	c, err := d(context.Background(), "tcp", "dc.example.invalid:443")
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	if !<-seen {
		t.Fatal("unexpected local SOCKS request")
	}
}

func TestTelegram2FAPreservesWhitespaceAndSeparatesResponses(t *testing.T) {
	c := NewUserClient(nil)
	c.state = AccountState{Status: "password_required"}
	c.twoFACh = make(chan passwordAttempt)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	out := make(chan error, 1)
	go func() { _, err := c.Submit2FA(ctx, "abandoned"); out <- err }()
	old := <-c.twoFACh
	cancel()
	if <-out == nil {
		t.Fatal("canceled request succeeded")
	}
	old.result <- ErrInvalidPassword // late response remains with the abandoned attempt
	go func() { _, err := c.Submit2FA(context.Background(), " token with spaces "); out <- err }()
	next := <-c.twoFACh
	if next.password != " token with spaces " {
		t.Fatal("changed password bytes")
	}
	next.result <- nil
	if err := <-out; err != nil {
		t.Fatalf("previous response leaked: %v", err)
	}
}
