// Package failpoint kills the process at a named line, as a crash would: no deferred call runs and nothing is
// flushed. The crash tests arm one through the control API, which refuses unless the configuration allows it.
package failpoint

import (
	"sync"
	"syscall"
)

var (
	mu    sync.Mutex
	armed = map[string]int{}
)

// Names are the places a test can crash the gateway at.
var Names = []string{
	"mail-before-commit", "mail-after-commit",
	"cut-after-begin", "cut-after-complete",
	"decide-before-commit", "decide-after-commit",
	"send-before-claim", "send-after-claim", "send-after-relay", "send-after-record",
}

// Arm makes the process die the nth time it reaches the named place.
func Arm(name string, nth int) {
	mu.Lock()
	defer mu.Unlock()
	armed[name] = max(nth, 1)
}

// Now kills the process where it stands.
func Now() {
	_ = syscall.Kill(syscall.Getpid(), syscall.SIGKILL)
	select {} // SIGKILL is on its way
}

// Here is one such place.
func Here(name string) {
	mu.Lock()
	defer mu.Unlock()
	n, ok := armed[name]
	if !ok {
		return
	}
	if n--; n > 0 {
		armed[name] = n
		return
	}
	Now()
}
