// Package relay hands released mail to the SMTP server that delivers it.
//
// SMTP has one moment nobody can see into: the server has the whole mail, and its answer is not here yet. A crash in
// that moment leaves no way to know whether the mail is on its way. Some providers close the gap with an idempotency
// key in a header (Resend's is Resend-Idempotency-Key): the same mail can be handed over again and is sent once. With
// such a provider an accepted mail is sent exactly once. With any other it is sent at most once, and a crash in that
// moment leaves it `unknown` for a person to look at.
package relay

import (
	"bytes"
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/smtp"
	"net/textproto"
	"time"

	"github.com/sidkhuntia/takeback/gateway/failpoint"
	"github.com/sidkhuntia/takeback/gateway/ledger"
)

type Config struct {
	At        string `json:"at"`                 // host:port
	StartTLS  bool   `json:"starttls"`           // refuse to send without it
	User      string `json:"user"`               // the password comes from the environment, RELAY_PASSWORD
	KeyHeader string `json:"idempotency_header"` // empty when the provider has none
	Password  string `json:"-"`
}

// keyLife is how long a key is trusted to be remembered: Resend says 24 hours.
const keyLife = 23 * time.Hour

const attemptLimit = 60 * time.Second

type Sender struct {
	Config Config
	Ledger *ledger.Ledger
}

// Run sends what is due until ctx ends, one mail at a time.
func (s *Sender) Run(ctx context.Context) error {
	if err := s.Ledger.Recover(ctx, s.Config.KeyHeader != ""); err != nil {
		return err
	}
	tick := time.NewTicker(500 * time.Millisecond) // for mail whose wait is over
	defer tick.Stop()
	for {
		for {
			m, err := s.Ledger.Next(ctx)
			if err != nil {
				slog.Error("reading what is due", "error", err)
				break
			}
			if m == nil {
				break
			}
			if err := s.one(ctx, m); err != nil {
				slog.Error("recording an attempt", "mail", m.ID, "error", err)
				break
			}
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-s.Ledger.Due():
		case <-tick.C:
		}
	}
}

func (s *Sender) one(ctx context.Context, m *ledger.Outgoing) error {
	if m.State == "sending" && time.Since(time.UnixMilli(m.Changed)) > keyLife {
		return s.Ledger.Settle(ctx, m.ID, "unknown", "the provider may have forgotten the idempotency key", 0)
	}
	attempt, cancel := context.WithTimeout(ctx, attemptLimit)
	defer cancel()
	claimed := m.State == "sending"
	said, err := s.hand(attempt, m, &claimed)
	failpoint.Here("send-after-relay")
	wait := min(time.Second<<min(m.Attempts, 9), 5*time.Minute)
	var refused *textproto.Error
	switch {
	case err == nil:
		err = s.Ledger.Settle(ctx, m.ID, "sent", said, 0)
		failpoint.Here("send-after-record")
	case errors.Is(err, errCalledBack):
		return nil
	case errors.As(err, &refused) && refused.Code >= 500:
		err = s.Ledger.Settle(ctx, m.ID, "failed", refused.Error(), 0)
	case errors.As(err, &refused) || !claimed: // an answer that says no, or it was never handed over
		err = s.Ledger.Settle(ctx, m.ID, "released", err.Error(), wait)
	case s.Config.KeyHeader != "":
		err = s.Ledger.Settle(ctx, m.ID, "sending", err.Error(), wait)
	default:
		err = s.Ledger.Settle(ctx, m.ID, "unknown", err.Error(), 0)
	}
	return err
}

var errCalledBack = errors.New("called back before it left")

// hand gives one mail to the server. It claims the mail in the ledger before the line that ends it, which is the one
// that makes it the server's: until then a rewind can still call it back, and from then on it can not.
func (s *Sender) hand(ctx context.Context, m *ledger.Outgoing, claimed *bool) (string, error) {
	conn, err := (&net.Dialer{Timeout: 10 * time.Second}).DialContext(ctx, "tcp", s.Config.At)
	if err != nil {
		return "", err
	}
	if end, ok := ctx.Deadline(); ok {
		_ = conn.SetDeadline(end)
	}
	host, _, _ := net.SplitHostPort(s.Config.At)
	c, err := smtp.NewClient(conn, host)
	if err != nil {
		conn.Close()
		return "", err
	}
	defer c.Close()
	if s.Config.StartTLS {
		if err := c.StartTLS(&tls.Config{ServerName: host, MinVersion: tls.VersionTLS12}); err != nil {
			return "", err
		}
	}
	if s.Config.User != "" {
		if err := c.Auth(smtp.PlainAuth("", s.Config.User, s.Config.Password, host)); err != nil {
			return "", err
		}
	}
	if err := c.Mail(m.Sender); err != nil {
		return "", err
	}
	for _, to := range m.Receivers {
		if err := c.Rcpt(to); err != nil {
			return "", err // all or none: a mail sent to some of its receivers could not be sent again to the rest
		}
	}
	w, err := c.Text.Cmd("DATA")
	if err != nil {
		return "", err
	}
	c.Text.StartResponse(w)
	_, _, err = c.Text.ReadResponse(354)
	c.Text.EndResponse(w)
	if err != nil {
		return "", err
	}
	body := c.Text.DotWriter()
	raw := m.Raw
	if s.Config.KeyHeader != "" {
		raw = append([]byte(fmt.Sprintf("%s: %s\r\n", s.Config.KeyHeader, m.Key)), raw...)
	}
	if _, err := bytes.NewReader(raw).WriteTo(body); err != nil {
		return "", err
	}
	failpoint.Here("send-before-claim")
	ok, err := s.Ledger.Claim(ctx, m.ID)
	if err != nil {
		return "", err
	}
	if !ok {
		return "", errCalledBack // closing the connection without the last line leaves the server with nothing
	}
	*claimed = true
	failpoint.Here("send-after-claim")
	if err := body.Close(); err != nil {
		return "", err
	}
	code, said, err := c.Text.ReadResponse(250)
	if err != nil {
		return "", err
	}
	_ = c.Quit()
	return fmt.Sprintf("%d %s", code, said), nil
}
