// The disposable supervisor of Baseveo/baseveo-docs#112: it runs functions in gVisor sandboxes to
// answer whether, and how fast, the design of functions.md works. It is not the service.
package main

import (
	"context"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"
)

const (
	userID = 65532
	socket = "/run/calls"
)

func main() {
	log.SetFlags(0)
	command := ""
	if len(os.Args) > 1 {
		command = os.Args[1]
	}
	var err error
	switch command {
	case "serve":
		err = serve()
	case "inside":
		err = inside(os.Args[2:])
	case "internal":
		// Stands for a service of the stack that functions must never reach.
		err = http.ListenAndServe(":7000", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == "/redirect" {
				http.Redirect(w, r, "http://169.254.169.254/", http.StatusFound)
				return
			}
			fmt.Fprintf(w, "INTERNAL reached, user=%q", r.Header.Get("Authorization"))
		}))
	default:
		err = fmt.Errorf("unknown command %q", command)
	}
	if err != nil {
		log.Fatalf("supervisor: %v", err)
	}
}

func serve() error {
	if os.Getuid() == 0 {
		// The only step as root. What follows holds no capability and cannot get one back.
		if err := delegateCgroup(); err != nil {
			return fmt.Errorf("refusing to run functions: %w", err)
		}
		return dropRoot()
	}
	settings, err := readSettings()
	if err != nil {
		return err
	}
	if err := checkPrivileges(); err != nil {
		return fmt.Errorf("refusing to run functions: %w", err)
	}
	pools := newPools(settings)
	started := time.Now()
	if err := pools.probe(); err != nil {
		return fmt.Errorf("refusing to run functions: this host cannot isolate them: %w", err)
	}
	log.Printf("ready: a sandbox starts and answers in %d ms", time.Since(started).Milliseconds())

	server := &http.Server{Addr: ":8006", Handler: pools.routes(), ReadHeaderTimeout: 5 * time.Second}
	stop, cancel := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer cancel()
	failed := make(chan error, 1)
	go func() { failed <- server.ListenAndServe() }()
	select {
	case err := <-failed:
		return err
	case <-stop.Done():
	}
	drain, done := context.WithTimeout(context.Background(), 5*time.Second)
	defer done()
	err = server.Shutdown(drain)
	pools.close()
	return err
}
