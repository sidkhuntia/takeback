// takeback-gateway is a virtax host service: the only thing outside itself that a machine of Take-back can reach. It
// takes the machine's mail, holds it, and sends it on when, and only when, what caused it was accepted.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"

	"github.com/sidkhuntia/takeback/gateway/control"
	"github.com/sidkhuntia/takeback/gateway/ledger"
	"github.com/sidkhuntia/takeback/gateway/relay"
	"github.com/sidkhuntia/takeback/gateway/smtpd"
	"github.com/sidkhuntia/takeback/gateway/whois"
)

type config struct {
	Relay      relay.Config `json:"relay"`
	Failpoints bool         `json:"failpoints"`
}

func main() {
	if err := run(); err != nil && !errors.Is(err, context.Canceled) {
		slog.Error("the gateway ends", "error", err)
		os.Exit(1)
	}
}

func run() error {
	// The worker gives a host service these three.
	listen := flag.String("listen", "", "the address machines reach this service at")
	file := flag.String("config", "", "the service's config, as JSON")
	worker := flag.String("worker", "", "the socket the worker answers on")
	mailPort := flag.String("mail-port", "25", "where to take mail")
	apiPort := flag.String("api-port", "8025", "where to be decided through")
	flag.Parse()

	var c config
	b, err := os.ReadFile(*file)
	if err != nil {
		return err
	}
	if err := json.Unmarshal(b, &c); err != nil {
		return fmt.Errorf("the config: %w", err)
	}
	c.Relay.Password = os.Getenv("RELAY_PASSWORD")
	key := os.Getenv("TAKEBACK_KEY")
	if len(key) < 16 {
		return errors.New("TAKEBACK_KEY must be 16 characters or more")
	}
	if os.Getenv(child) == "" {
		return keep(net.JoinHostPort(*listen, *mailPort), net.JoinHostPort(*listen, *apiPort))
	}
	mailAt, apiAt, err := inherited()
	if err != nil {
		return err
	}
	go func() { slog.Error("the gateway ends", "error", parentGone()); os.Exit(1) }()

	l, err := ledger.Open(filepath.Join(os.Getenv("VIRTAX_DATA"), "ledger.db"))
	if err != nil {
		return err
	}
	defer l.Close()
	w, err := whois.Dial(*worker)
	if err != nil {
		return err
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()

	mail := smtpd.New(&smtpd.Backend{Worker: w, Ledger: l})
	api := &http.Server{Handler: (&control.API{Ledger: l, Worker: w, Key: key, Failpoints: c.Failpoints}).Handler()}
	ended := make(chan error, 3) // whichever part ends first ends the process, and it is started again
	go func() { ended <- fmt.Errorf("mail: %w", mail.Serve(mailAt)) }()
	go func() { ended <- fmt.Errorf("control: %w", api.Serve(apiAt)) }()
	go func() { ended <- (&relay.Sender{Config: c.Relay, Ledger: l}).Run(ctx) }()
	slog.Info("the gateway listens", "at", *listen, "relay", c.Relay.At, "idempotency_header", c.Relay.KeyHeader, "failpoints", c.Failpoints)
	select {
	case <-ctx.Done():
		return nil
	case err := <-ended:
		return err
	}
}
