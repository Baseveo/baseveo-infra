package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"syscall"
	"time"
)

type functionSettings struct {
	Context string            `json:"context"`
	TCP     []string          `json:"tcp"`
	Env     map[string]string `json:"env"`
	// Removes the first barrier, to test the second one alone.
	EveryPermission bool `json:"testOnlyEveryPermission"`
}

type sandbox struct {
	id        string
	folder    string
	group     cgroup
	client    *http.Client
	listeners []net.Listener
	exited    chan struct{}
	startedIn time.Duration
	idleSince time.Time
}

var sandboxes atomic.Int64

func startSandbox(ctx context.Context, name string, limits settings) (_ *sandbox, err error) {
	begin := time.Now()
	var function functionSettings
	code := filepath.Join("/functions", name)
	if content, err := os.ReadFile(code + "/settings.json"); err == nil {
		if err := json.Unmarshal(content, &function); err != nil {
			return nil, err
		}
	}
	id := name + "-" + strconv.FormatInt(sandboxes.Add(1), 10)
	box := &sandbox{id: id, folder: filepath.Join(socket, id), exited: make(chan struct{})}
	calls, bundle := box.folder+"/call", box.folder+"/bundle"
	for _, folder := range []string{box.folder, calls, bundle} {
		if err := os.Mkdir(folder, 0o700); err != nil {
			return nil, err
		}
	}
	running := false
	defer func() {
		if err != nil && !running {
			close(box.exited)
			_ = box.stop()
		}
	}()
	if box.group, err = newCgroup(id, limits.memory); err != nil {
		return nil, err
	}

	listen := func(file string) (net.Listener, error) {
		listener, err := net.Listen("unix", filepath.Join(calls, file))
		if err == nil {
			box.listeners = append(box.listeners, listener)
		}
		return listener, err
	}
	proxy := newEgress(limits.gateway, 32)
	listener, err := listen("http.sock")
	if err != nil {
		return nil, err
	}
	go func() { _ = (&http.Server{Handler: proxy, ReadHeaderTimeout: 5 * time.Second}).Serve(listener) }()

	hosts, ports := "127.0.0.1 localhost\n", []string{}
	for i, target := range function.TCP {
		host, port, err := net.SplitHostPort(target)
		if err != nil {
			return nil, err
		}
		if listener, err = listen("tcp-" + strconv.Itoa(i) + ".sock"); err != nil {
			return nil, err
		}
		go proxy.forward(listener, target)
		hosts += targetAddress(i) + " " + host + "\n"
		ports = append(ports, port)
	}
	if err := os.WriteFile(box.folder+"/hosts", []byte(hosts), 0o600); err != nil {
		return nil, err
	}
	if err := os.WriteFile(bundle+"/config.json", specification(box.folder, code, function, ports), 0o600); err != nil {
		return nil, err
	}

	group, err := os.Open(box.group.path)
	if err != nil {
		return nil, err
	}
	defer group.Close()
	command := exec.Command("/gvisor/runsc", "--root", box.folder+"/state", "--rootless", "--ignore-cgroups",
		"--platform=systrap", "--network=none", "--host-uds=all", "run", "--bundle", bundle, id)
	// Nothing of the service's own environment goes further.
	command.Env = []string{"PATH=/usr/bin:/bin", "TMPDIR=/tmp"}
	output := &tail{}
	command.Stdout, command.Stderr = output, output
	command.SysProcAttr = &syscall.SysProcAttr{UseCgroupFD: true, CgroupFD: int(group.Fd()), Setsid: true}
	if err := command.Start(); err != nil {
		return nil, fmt.Errorf("start gVisor: %w", err)
	}
	running = true
	go func() {
		_ = command.Wait()
		close(box.exited)
	}()

	box.client = &http.Client{
		Transport: &http.Transport{
			DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
				return (&net.Dialer{}).DialContext(ctx, "unix", calls+"/in.sock")
			},
			MaxIdleConns: 1, DisableCompression: true,
		},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	ctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	for {
		if connection, err := net.Dial("unix", calls+"/in.sock"); err == nil {
			connection.Close()
			box.startedIn = time.Since(begin)
			// The secrets of the function were in it.
			_ = os.Remove(bundle + "/config.json")
			return box, nil
		}
		select {
		case <-box.exited:
			_ = box.stop()
			return nil, fmt.Errorf("the sandbox stopped at start: %s", output)
		case <-ctx.Done():
			_ = box.stop()
			return nil, fmt.Errorf("the sandbox did not start: %w: %s", ctx.Err(), output)
		case <-time.After(time.Millisecond):
		}
	}
}

func specification(folder, code string, function functionSettings, ports []string) []byte {
	environment := map[string]string{
		"PATH": "/bin", "HOME": "/tmp", "DENO_DIR": "/tmp/deno", "DENO_NO_UPDATE_CHECK": "1", "NO_COLOR": "1",
		"DENO_CERT": "/etc/ca-certificates.crt", "HTTP_PROXY": "http://127.0.0.1:3128", "HTTPS_PROXY": "http://127.0.0.1:3128",
		"BASEVEO_URL": "http://" + apiHost,
	}
	names := []string{"BASEVEO_URL"}
	for name, value := range function.Env {
		environment[name] = value
		names = append(names, name)
	}
	variables := []string{}
	for name, value := range environment {
		variables = append(variables, name+"="+value)
	}
	entry := "/platform/call.js"
	if function.Context == "request" {
		entry = "/platform/fresh.js"
	}
	arguments := append([]string{"/platform/supervisor", "inside", strconv.Itoa(len(ports))}, ports...)
	arguments = append(arguments, "/bin/deno", "run", "--no-prompt", "--no-config", "--no-lock", "--no-remote", "--no-npm", "--v8-flags=--max-old-space-size=160")
	if function.EveryPermission {
		arguments = append(arguments, "--allow-all")
	} else {
		arguments = append(arguments, "--allow-net", "--allow-env="+strings.Join(names, ","),
			"--allow-read=/run/call/in.sock,/platform,/function,/tmp", "--allow-write=/run/call/in.sock,/tmp")
	}
	arguments = append(arguments, entry)

	bind := func(destination, source, mode string) map[string]any {
		return map[string]any{"destination": destination, "type": "bind", "source": source, "options": []string{"bind", mode, "nosuid", "nodev"}}
	}
	namespaces := []map[string]string{}
	for _, kind := range []string{"pid", "network", "ipc", "uts", "mount"} {
		namespaces = append(namespaces, map[string]string{"type": kind})
	}
	content, _ := json.Marshal(map[string]any{
		"ociVersion": "1.0.0",
		"hostname":   "function",
		"root":       map[string]any{"path": "/rootfs", "readonly": true},
		"process": map[string]any{
			"user": map[string]int{"uid": 0, "gid": 0}, "cwd": "/", "args": arguments, "env": variables,
			"capabilities": map[string]any{}, "noNewPrivileges": true,
			"rlimits": []map[string]any{{"type": "RLIMIT_NOFILE", "hard": 1024, "soft": 1024}},
		},
		"mounts": []map[string]any{
			{"destination": "/proc", "type": "proc", "source": "proc"},
			{"destination": "/tmp", "type": "tmpfs", "source": "tmpfs", "options": []string{"size=32m", "mode=1777", "nosuid", "nodev"}},
			bind("/function", code, "ro"), bind("/etc/hosts", folder+"/hosts", "ro"), bind("/run/call", folder+"/call", "rw"),
		},
		"linux": map[string]any{"namespaces": namespaces},
	})
	return content
}

func (box *sandbox) alive() bool {
	select {
	case <-box.exited:
		return false
	default:
		return true
	}
}

func (box *sandbox) stop() error {
	for _, listener := range box.listeners {
		_ = listener.Close()
	}
	var err error
	if box.group.path != "" {
		err = box.group.remove()
	}
	<-box.exited
	return errors.Join(err, os.RemoveAll(box.folder))
}

// tail keeps the end of what a sandbox writes: its output is not trusted, nor its size.
type tail struct{ content atomic.Pointer[[]byte] }

var _ io.Writer = (*tail)(nil)

func (output *tail) Write(content []byte) (int, error) {
	kept := content
	if previous := output.content.Load(); previous != nil {
		kept = append(append([]byte{}, *previous...), content...)
	} else {
		kept = append([]byte{}, content...)
	}
	kept = kept[max(0, len(kept)-2000):]
	output.content.Store(&kept)
	return len(content), nil
}

func (output *tail) String() string {
	if content := output.content.Load(); content != nil {
		return strings.TrimSpace(string(*content))
	}
	return ""
}
