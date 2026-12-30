package telegram

import (
	"bufio"
	"context"
	"crypto/tls"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"math"
	"net"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/gotd/td/telegram/dcs"
	"golang.org/x/net/proxy"
)

// MTProto is not an HTTP request: HTTP_PROXY is not used by gotd's default
// raw TCP resolver. Apply the app's explicit proxy to ALL DCs (including QR
// migrations). A rejected/invalid proxy must never fall back to a direct dial.
func resolverForProxy(raw string) (dcs.Resolver, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return nil, nil // gotd default
	}
	dial, err := proxyDial(raw)
	if err != nil {
		return nil, err
	}
	return dcs.Plain(dcs.PlainOptions{Dial: dial}), nil
}

func proxyDial(raw string) (dcs.DialFunc, error) {
	bad := errors.New("Telegram 代理配置无效：请使用 HTTP、HTTPS 或 SOCKS5 地址")
	u, err := url.Parse(raw)
	if err != nil || u.Hostname() == "" || u.RawQuery != "" || u.Fragment != "" || (u.Path != "" && u.Path != "/") {
		return nil, bad // never expose a URL containing user info
	}
	dialer := &net.Dialer{Timeout: 12 * time.Second}
	switch u.Scheme {
	case "socks5":
		port := u.Port()
		if port == "" {
			port = "1080"
		}
		var auth *proxy.Auth
		if u.User != nil {
			password, _ := u.User.Password()
			auth = &proxy.Auth{User: u.User.Username(), Password: password}
		}
		d, err := proxy.SOCKS5("tcp", net.JoinHostPort(u.Hostname(), port), auth, dialer)
		if err != nil {
			return nil, bad
		}
		cd, ok := d.(proxy.ContextDialer)
		if !ok {
			return nil, bad
		}
		return func(ctx context.Context, network, addr string) (net.Conn, error) {
			ctx, cancel := context.WithTimeout(ctx, 12*time.Second)
			defer cancel()
			conn, err := cd.DialContext(ctx, network, addr)
			if err != nil {
				return nil, errors.New("无法通过 SOCKS5 代理连接 Telegram，请检查代理")
			}
			return conn, nil
		}, nil
	case "http", "https":
		port := u.Port()
		if port == "" {
			if u.Scheme == "https" {
				port = "443"
			} else {
				port = "80"
			}
		}
		endpoint := net.JoinHostPort(u.Hostname(), port)
		return func(ctx context.Context, _, target string) (net.Conn, error) {
			ctx, cancel := context.WithTimeout(ctx, 12*time.Second)
			defer cancel()
			var conn net.Conn
			var err error
			if u.Scheme == "https" {
				d := tls.Dialer{NetDialer: dialer, Config: &tls.Config{ServerName: u.Hostname(), MinVersion: tls.VersionTLS12}}
				conn, err = d.DialContext(ctx, "tcp", endpoint)
			} else {
				conn, err = dialer.DialContext(ctx, "tcp", endpoint)
			}
			if err != nil {
				return nil, errors.New("无法连接 Telegram 代理，请检查代理地址和网络")
			}
			done := make(chan struct{})
			stop := context.AfterFunc(ctx, func() { _ = conn.Close(); close(done) })
			defer func() {
				if !stop() {
					<-done
				}
			}()
			req := &http.Request{Method: http.MethodConnect, URL: &url.URL{Opaque: target}, Host: target, Header: make(http.Header)}
			if u.User != nil {
				password, _ := u.User.Password()
				req.Header.Set("Proxy-Authorization", "Basic "+base64.StdEncoding.EncodeToString([]byte(u.User.Username()+":"+password)))
			}
			if err = req.Write(conn); err != nil {
				_ = conn.Close()
				return nil, errors.New("Telegram 代理连接中断")
			}
			header := &io.LimitedReader{R: conn, N: 64 << 10}
			r := bufio.NewReader(header)
			res, err := http.ReadResponse(r, req)
			if err != nil {
				_ = conn.Close()
				return nil, errors.New("Telegram 代理未返回有效响应")
			}
			if res.StatusCode != http.StatusOK {
				_ = conn.Close()
				return nil, fmt.Errorf("Telegram 代理拒绝连接（HTTP %d）", res.StatusCode)
			}
			header.N = math.MaxInt64 // handshake limit does not apply to the tunnel
			return &tunnelConn{Conn: conn, r: r}, nil
		}, nil
	default:
		return nil, bad
	}
}

// The proxy may have already sent bytes after the CONNECT headers.
type tunnelConn struct {
	net.Conn
	r *bufio.Reader
}

func (c *tunnelConn) Read(b []byte) (int, error) { return c.r.Read(b) }
