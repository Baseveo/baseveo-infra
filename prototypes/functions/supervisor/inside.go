package main

import (
	"bufio"
	"errors"
	"net"
	"os"
	"os/exec"
	"strconv"
)

// inside is the first process of a sandbox. The sandbox has a loopback and nothing else: this
// joins the ports that a library expects to the sockets of the supervisor, then starts Deno.
//
// Arguments: the number of declared TCP targets, their ports, then the command.
func inside(arguments []string) error {
	count, err := strconv.Atoi(arguments[0])
	if err != nil || len(arguments) < count+2 {
		return errors.New("bad arguments")
	}
	if err := relay("127.0.0.1:3128", "/run/call/http.sock"); err != nil {
		return err
	}
	for i, port := range arguments[1 : count+1] {
		if err := relay(net.JoinHostPort(targetAddress(i), port), "/run/call/tcp-"+strconv.Itoa(i)+".sock"); err != nil {
			return err
		}
	}
	command := exec.Command(arguments[count+1], arguments[count+2:]...)
	command.Stdout, command.Stderr = os.Stdout, os.Stderr
	return command.Run()
}

// targetAddress is the address that /etc/hosts of the sandbox gives to a declared target, so that
// the function keeps using its name, and TLS its certificate.
func targetAddress(i int) string { return "127.0.1." + strconv.Itoa(i+1) }

func relay(address, socket string) error {
	listener, err := net.Listen("tcp", address)
	if err != nil {
		return err
	}
	go func() {
		for {
			local, err := listener.Accept()
			if err != nil {
				return
			}
			go func() {
				defer local.Close()
				outside, err := net.Dial("unix", socket)
				if err != nil {
					return
				}
				defer outside.Close()
				join(local, bufio.NewReader(local), outside)
			}()
		}
	}()
	return nil
}
