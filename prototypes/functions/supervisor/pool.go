package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"regexp"
	"strconv"
	"sync"
	"time"
)

type settings struct {
	memory, body               int64
	processes, total, waiting  int
	wait, call, cpu, idleAfter time.Duration
	gateway                    string
}

func readSettings() (settings, error) {
	var failure error
	number := func(name string, value int64) int64 {
		if text := os.Getenv(name); text != "" {
			parsed, err := strconv.ParseInt(text, 10, 64)
			if err != nil || parsed <= 0 {
				failure = errors.Join(failure, fmt.Errorf("%s is not a positive number", name))
			}
			return parsed
		}
		return value
	}
	limits := settings{
		memory: number("MEMORY_MIB", 256) << 20, body: 10 << 20,
		processes: int(number("PROCESSES", 4)), total: int(number("TOTAL_PROCESSES", 8)), waiting: int(number("WAITING", 100)),
		wait: time.Duration(number("WAIT_MS", 5000)) * time.Millisecond, call: time.Duration(number("CALL_MS", 150_000)) * time.Millisecond,
		cpu: time.Duration(number("CPU_MS", 2000)) * time.Millisecond, idleAfter: time.Duration(number("IDLE_MS", 300_000)) * time.Millisecond,
		gateway: os.Getenv("GATEWAY"),
	}
	return limits, failure
}

type pool struct {
	slots   chan struct{} // one for each process this function may have
	idle    chan *sandbox
	waiting chan struct{}
}

type pools struct {
	limits settings
	total  chan struct{}
	mutex  sync.Mutex
	byName map[string]*pool
	live   map[*sandbox]struct{}
}

func newPools(limits settings) *pools {
	return &pools{limits: limits, total: make(chan struct{}, limits.total), byName: map[string]*pool{}, live: map[*sandbox]struct{}{}}
}

var validName = regexp.MustCompile(`^[a-z][a-z0-9-]{0,62}$`)

func (all *pools) of(name string) *pool {
	if !validName.MatchString(name) {
		return nil
	}
	if _, err := os.Stat("/functions/" + name + "/index.ts"); err != nil {
		return nil
	}
	all.mutex.Lock()
	defer all.mutex.Unlock()
	if all.byName[name] == nil {
		all.byName[name] = &pool{
			slots: make(chan struct{}, all.limits.processes), idle: make(chan *sandbox, all.limits.processes),
			waiting: make(chan struct{}, all.limits.waiting),
		}
	}
	return all.byName[name]
}

var (
	errBusy = errors.New("function_busy")
	errFull = errors.New("functions_unavailable")
)

// take gives a process that no other call uses: an idle one, a new one, or the next to be free.
func (all *pools) take(ctx context.Context, name string, one *pool) (box *sandbox, cold bool, err error) {
	select {
	case one.waiting <- struct{}{}:
		defer func() { <-one.waiting }()
	default:
		return nil, false, errBusy
	}
	timeout := time.NewTimer(all.limits.wait)
	defer timeout.Stop()
	for {
		select {
		case box := <-one.idle:
			if box.alive() {
				return box, false, nil
			}
			all.discard(one, box)
			continue
		default:
		}
		select {
		case box := <-one.idle:
			if box.alive() {
				return box, false, nil
			}
			all.discard(one, box)
		case one.slots <- struct{}{}:
			if err := all.reserve(ctx, timeout.C); err != nil {
				<-one.slots
				return nil, false, err
			}
			// A client that leaves does not cancel the start: the next call uses the process.
			box, err := startSandbox(context.WithoutCancel(ctx), name, all.limits)
			if err != nil {
				<-all.total
				<-one.slots
				log.Printf("%s: %v", name, err)
				return nil, true, errFull
			}
			all.mutex.Lock()
			all.live[box] = struct{}{}
			all.mutex.Unlock()
			return box, true, nil
		case <-timeout.C:
			return nil, false, errBusy
		case <-ctx.Done():
			return nil, false, ctx.Err()
		}
	}
}

// reserve takes one of the places that all functions share, from an idle process if needed.
func (all *pools) reserve(ctx context.Context, timeout <-chan time.Time) error {
	retry := time.NewTicker(20 * time.Millisecond)
	defer retry.Stop()
	for {
		select {
		case all.total <- struct{}{}:
			return nil
		default:
		}
		if all.evict() {
			continue
		}
		select {
		case all.total <- struct{}{}:
			return nil
		case <-retry.C:
		case <-timeout:
			return errFull
		case <-ctx.Done():
			return ctx.Err()
		}
	}
}

// evict stops an idle process of any function, so that one function cannot keep every place.
func (all *pools) evict() bool {
	all.mutex.Lock()
	every := make([]*pool, 0, len(all.byName))
	for _, one := range all.byName {
		every = append(every, one)
	}
	all.mutex.Unlock()
	for _, one := range every {
		select {
		case box := <-one.idle:
			all.discard(one, box)
			return true
		default:
		}
	}
	return false
}

func (all *pools) discard(one *pool, box *sandbox) {
	if err := box.stop(); err != nil {
		log.Printf("%s: %v", box.id, err)
	}
	all.mutex.Lock()
	delete(all.live, box)
	all.mutex.Unlock()
	<-all.total
	<-one.slots
}

func (all *pools) giveBack(one *pool, box *sandbox) {
	box.idleSince = time.Now()
	one.idle <- box
	time.AfterFunc(all.limits.idleAfter, func() {
		for range len(one.idle) {
			select {
			case box := <-one.idle:
				if time.Since(box.idleSince) >= all.limits.idleAfter {
					all.discard(one, box)
				} else {
					one.idle <- box
				}
			default:
				return
			}
		}
	})
}

func (all *pools) call(w http.ResponseWriter, r *http.Request) {
	name := r.PathValue("name")
	one := all.of(name)
	if one == nil {
		fail(w, http.StatusNotFound, "function_not_found")
		return
	}
	asked := time.Now()
	box, cold, err := all.take(r.Context(), name, one)
	switch {
	case errors.Is(err, errBusy):
		fail(w, http.StatusTooManyRequests, "function_busy")
		return
	case errors.Is(err, errFull):
		fail(w, http.StatusServiceUnavailable, "functions_unavailable")
		return
	case err != nil:
		return
	}
	waited := time.Since(asked)

	ctx, cancel := context.WithTimeout(r.Context(), all.limits.call)
	defer cancel()
	finished := make(chan struct{})
	overCPU := make(chan struct{})
	before := box.group.cpu()
	go func() {
		ticker := time.NewTicker(50 * time.Millisecond)
		defer ticker.Stop()
		for {
			select {
			case <-finished:
				return
			case <-ticker.C:
				if box.group.cpu()-before > all.limits.cpu {
					close(overCPU)
					cancel()
					return
				}
			}
		}
	}()
	clean, status, code := all.exchange(ctx, w, r, box, map[string]string{
		"Baseveo-Cold": strconv.FormatBool(cold), "Baseveo-Waited-Us": strconv.FormatInt(waited.Microseconds(), 10),
	})
	close(finished)
	if clean {
		all.giveBack(one, box)
		return
	}
	// What a cut call left in the process is unknown: the process goes with it.
	alive := box.alive()
	all.discard(one, box)
	if status != 0 {
		select {
		case <-overCPU:
			status, code = http.StatusGatewayTimeout, "function_timeout"
		default:
			if errors.Is(ctx.Err(), context.DeadlineExceeded) {
				status, code = http.StatusGatewayTimeout, "function_timeout"
			} else if !alive {
				status, code = http.StatusBadGateway, "function_crashed"
			}
		}
		fail(w, status, code)
		return
	}
	panic(http.ErrAbortHandler)
}

// exchange sends the call once. It returns whether the process can serve again and, when nothing
// was sent to the client yet, the error to answer.
func (all *pools) exchange(ctx context.Context, w http.ResponseWriter, r *http.Request, box *sandbox, extra map[string]string) (bool, int, string) {
	body := http.MaxBytesReader(w, r.Body, all.limits.body)
	request, err := http.NewRequestWithContext(ctx, r.Method, "http://function/"+r.PathValue("path"), body)
	if err != nil {
		return true, http.StatusBadRequest, "bad_request"
	}
	request.ContentLength = r.ContentLength
	request.URL.RawQuery = r.URL.RawQuery
	request.Header = r.Header.Clone()
	request.Header.Del("Connection")
	// Only the gateway may name the user. Here, the tests play the gateway.
	request.Header.Set("Baseveo-User", r.Header.Get("X-Test-User"))
	request.Header.Del("X-Test-User")
	response, err := box.client.Do(request)
	if err != nil {
		var tooLarge *http.MaxBytesError
		if errors.As(err, &tooLarge) {
			return false, http.StatusRequestEntityTooLarge, "payload_too_large"
		}
		return false, http.StatusBadGateway, "function_crashed"
	}
	defer response.Body.Close()
	if response.Header.Get("Baseveo-Error") != "" {
		_, _ = io.Copy(io.Discard, response.Body)
		fail(w, http.StatusInternalServerError, "function_error")
		return true, 0, ""
	}
	if response.ContentLength > all.limits.body {
		return false, http.StatusBadGateway, "function_crashed"
	}
	for name, values := range response.Header {
		w.Header()[name] = values
	}
	for name, value := range extra {
		w.Header().Set(name, value)
	}
	w.WriteHeader(response.StatusCode)
	written, err := io.Copy(w, io.LimitReader(response.Body, all.limits.body+1))
	return err == nil && written <= all.limits.body, 0, ""
}

func fail(w http.ResponseWriter, status int, code string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]string{"error": code})
}

func (all *pools) routes() http.Handler {
	routes := http.NewServeMux()
	routes.HandleFunc("/functions/v1/{name}", all.call)
	routes.HandleFunc("/functions/v1/{name}/{path...}", all.call)
	routes.HandleFunc("GET /stats", func(w http.ResponseWriter, _ *http.Request) {
		type one struct {
			Memory, Peak, Processes int64
			StartedInMs             float64
		}
		result := map[string]one{}
		all.mutex.Lock()
		for box := range all.live {
			result[box.id] = one{box.group.number("memory.current"), box.group.number("memory.peak"), box.group.number("pids.current"), float64(box.startedIn.Microseconds()) / 1000}
		}
		all.mutex.Unlock()
		_ = json.NewEncoder(w).Encode(result)
	})
	return routes
}

// probe runs one sandbox to the end before any call is accepted.
func (all *pools) probe() error {
	box, err := startSandbox(context.Background(), "count", all.limits)
	if err != nil {
		return err
	}
	return box.stop()
}

func (all *pools) close() {
	all.mutex.Lock()
	defer all.mutex.Unlock()
	for box := range all.live {
		if err := box.stop(); err != nil {
			log.Print(err)
		}
	}
}
