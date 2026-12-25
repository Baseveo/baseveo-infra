package main

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httputil"
	"net/netip"
	"slices"
	"time"
)

// Ranges that net/netip does not already name as private, loopback, link-local or multicast.
var reserved = []netip.Prefix{
	netip.MustParsePrefix("0.0.0.0/8"),
	netip.MustParsePrefix("100.64.0.0/10"),
	netip.MustParsePrefix("192.0.0.0/24"),
	netip.MustParsePrefix("192.0.2.0/24"),
	netip.MustParsePrefix("192.88.99.0/24"),
	netip.MustParsePrefix("198.18.0.0/15"),
	netip.MustParsePrefix("198.51.100.0/24"),
	netip.MustParsePrefix("203.0.113.0/24"),
	netip.MustParsePrefix("240.0.0.0/4"),
}

// The part of IPv6 given to the public internet. What it holds for tunnels leads back to IPv4.
var (
	publicV6 = netip.MustParsePrefix("2000::/3")
	tunnels  = []netip.Prefix{
		netip.MustParsePrefix("2001::/23"),
		netip.MustParsePrefix("2001:db8::/32"),
		netip.MustParsePrefix("2002::/16"),
		netip.MustParsePrefix("3fff::/20"),
	}
)

func public(address netip.Addr) bool {
	address = address.Unmap()
	in := func(prefix netip.Prefix) bool { return prefix.Contains(address) }
	if address.Is4() {
		return address.IsGlobalUnicast() && !address.IsPrivate() && !slices.ContainsFunc(reserved, in)
	}
	return address.Zone() == "" && publicV6.Contains(address) && !slices.ContainsFunc(tunnels, in)
}

var errRefused = errors.New("destination refused")

// dialPublic connects to an address it checked itself: the name is not resolved a second time.
func dialPublic(ctx context.Context, network, target string) (net.Conn, error) {
	host, port, err := net.SplitHostPort(target)
	if err != nil {
		return nil, err
	}
	addresses, err := net.DefaultResolver.LookupNetIP(ctx, "ip", host)
	if err != nil {
		return nil, err
	}
	for _, address := range addresses {
		if !public(address) {
			return nil, fmt.Errorf("%w: %s", errRefused, host)
		}
	}
	dialer := net.Dialer{Timeout: 5 * time.Second}
	for _, address := range addresses {
		var connection net.Conn
		if connection, err = dialer.DialContext(ctx, network, net.JoinHostPort(address.Unmap().String(), port)); err == nil {
			return connection, nil
		}
	}
	if err == nil {
		err = errors.New("no address")
	}
	return nil, err
}

const apiHost = "api.baseveo.internal"

// egress is the only way out of one sandbox.
type egress struct {
	gateway   string
	slots     chan struct{}
	transport *http.Transport
}

func newEgress(gateway string, connections int) *egress {
	proxy := &egress{gateway: gateway, slots: make(chan struct{}, connections)}
	proxy.transport = &http.Transport{DialContext: proxy.dial, DisableKeepAlives: true}
	return proxy
}

func (proxy *egress) dial(ctx context.Context, network, target string) (net.Conn, error) {
	host, _, _ := net.SplitHostPort(target)
	if host == apiHost && proxy.gateway != "" {
		return (&net.Dialer{Timeout: 5 * time.Second}).DialContext(ctx, "tcp", proxy.gateway)
	}
	return dialPublic(ctx, network, target)
}

func (proxy *egress) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	select {
	case proxy.slots <- struct{}{}:
		defer func() { <-proxy.slots }()
	default:
		http.Error(w, "too many connections", http.StatusTooManyRequests)
		return
	}
	if r.Method == http.MethodConnect {
		outside, err := proxy.dial(r.Context(), "tcp", r.Host)
		if err != nil {
			http.Error(w, "refused", http.StatusForbidden)
			return
		}
		defer outside.Close()
		inside, buffered, err := w.(http.Hijacker).Hijack()
		if err != nil {
			return
		}
		defer inside.Close()
		fmt.Fprint(inside, "HTTP/1.1 200 OK\r\n\r\n")
		join(inside, buffered.Reader, outside)
		return
	}
	if r.URL.Scheme != "http" || r.URL.Host == "" {
		http.Error(w, "not a proxy request", http.StatusBadRequest)
		return
	}
	(&httputil.ReverseProxy{
		Rewrite:   func(*httputil.ProxyRequest) {},
		Transport: proxy.transport,
		ErrorHandler: func(w http.ResponseWriter, _ *http.Request, _ error) {
			http.Error(w, "refused", http.StatusForbidden)
		},
	}).ServeHTTP(w, r)
}

// forward joins a declared TCP destination to its socket in the sandbox.
func (proxy *egress) forward(listener net.Listener, target string) {
	for {
		inside, err := listener.Accept()
		if err != nil {
			return
		}
		go func() {
			defer inside.Close()
			select {
			case proxy.slots <- struct{}{}:
				defer func() { <-proxy.slots }()
			default:
				return
			}
			outside, err := dialPublic(context.Background(), "tcp", target)
			if err != nil {
				return
			}
			defer outside.Close()
			join(inside, bufio.NewReader(inside), outside)
		}()
	}
}

// join copies both ways until both are done, or one breaks.
func join(inside net.Conn, fromInside io.Reader, outside net.Conn) {
	done := make(chan struct{})
	go func() {
		defer close(done)
		_, _ = io.Copy(outside, fromInside)
		closeWrite(outside)
	}()
	_, _ = io.Copy(inside, outside)
	closeWrite(inside)
	<-done
}

func closeWrite(connection net.Conn) {
	if half, ok := connection.(interface{ CloseWrite() error }); ok {
		_ = half.CloseWrite()
	}
}
