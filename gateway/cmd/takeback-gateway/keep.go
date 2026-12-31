package main

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net"
	"os"
	"os/exec"
	"os/signal"
	"syscall"
	"time"
)

// The gateway is two processes of this one program. The first opens the two ports and does nothing else but keep the
// second, which does all the work, running. The worker would start a service that died again too, but it waits up to
// 30 seconds when that happens often. Here it takes milliseconds, and because the ports stay open meanwhile, whoever
// calls waits in line and is not turned away.

const child = "TAKEBACK_CHILD"

// What the second process is given, from file 3 on.
const (
	fdMail = 3 + iota
	fdAPI
	fdParent // ends when the first process does, however it does
)

// keep runs the working process until it is told to stop.
func keep(addresses ...string) error {
	var files []*os.File
	for _, at := range addresses {
		l, err := net.Listen("tcp", at)
		if err != nil {
			return err
		}
		f, err := l.(*net.TCPListener).File()
		if err != nil {
			return err
		}
		files = append(files, f)
	}
	parent, held, err := os.Pipe()
	if err != nil {
		return err
	}
	defer held.Close()
	files = append(files, parent)
	self, err := os.Executable()
	if err != nil {
		return err
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()

	pause := time.Duration(0)
	for {
		c := exec.CommandContext(ctx, self, os.Args[1:]...)
		c.Env = append(os.Environ(), child+"=yes")
		c.Stdout, c.Stderr, c.ExtraFiles = os.Stdout, os.Stderr, files
		c.Cancel = func() error { return c.Process.Signal(syscall.SIGTERM) }
		c.WaitDelay = 5 * time.Second
		began := time.Now()
		err := c.Run()
		if ctx.Err() != nil {
			return nil
		}
		// One that died at work is started again at once. One that can not even start is not tried in a tight loop.
		if time.Since(began) > time.Second {
			pause = 0
		} else {
			pause = min(max(2*pause, 50*time.Millisecond), 5*time.Second)
		}
		slog.Warn("the gateway died and is started again", "why", err, "after", time.Since(began), "pause", pause)
		select {
		case <-ctx.Done():
			return nil
		case <-time.After(pause):
		}
	}
}

// inherited gives the two listeners that the first process opened.
func inherited() (mail, api net.Listener, err error) {
	if mail, err = net.FileListener(os.NewFile(fdMail, "mail")); err != nil {
		return nil, nil, err
	}
	api, err = net.FileListener(os.NewFile(fdAPI, "api"))
	return mail, api, err
}

// parentGone returns when the first process is gone. Another copy may be on its way then, and there must not be two.
func parentGone() error {
	_, _ = io.Copy(io.Discard, os.NewFile(fdParent, "parent"))
	return errors.New("the process that keeps this one is gone")
}
