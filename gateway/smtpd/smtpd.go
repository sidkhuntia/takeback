// Package smtpd is the mail server the machines see. It takes mail only from a machine whose timeline is live, and
// says it has a mail only when the ledger does.
package smtpd

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"time"

	"github.com/emersion/go-smtp"

	"github.com/sidkhuntia/takeback/gateway/ledger"
	"github.com/sidkhuntia/takeback/gateway/message"
	"github.com/sidkhuntia/takeback/gateway/whois"
)

type Backend struct {
	Worker *whois.Worker
	Ledger *ledger.Ledger
}

func New(at string, b *Backend) *smtp.Server {
	s := smtp.NewServer(b)
	s.Addr = at
	s.Domain = "takeback"
	s.MaxMessageBytes = 25 << 20
	s.MaxRecipients = 500
	s.ReadTimeout = 2 * time.Minute
	s.WriteTimeout = time.Minute
	s.EnableSMTPUTF8 = true
	s.AllowInsecureAuth = true
	return s
}

func no(code int, enhanced smtp.EnhancedCode, why string) error {
	return &smtp.SMTPError{Code: code, EnhancedCode: enhanced, Message: why}
}

var (
	errStranger = no(554, smtp.EnhancedCode{5, 7, 1}, "this machine is not part of a run, so nobody could release its mail")
	errRewound  = no(554, smtp.EnhancedCode{5, 7, 1}, "what this machine did was rewound, so its mail is refused")
	errLater    = no(451, smtp.EnhancedCode{4, 3, 0}, "the gateway could not keep this mail, try again")
)

func (b *Backend) NewSession(c *smtp.Conn) (smtp.Session, error) {
	m, err := b.Worker.Is(context.Background(), c.Conn().RemoteAddr())
	if errors.Is(err, whois.ErrNoMachine) || (err == nil && m.Timeline == "") {
		return nil, errStranger
	}
	if err != nil {
		slog.Error("asking who calls", "caller", c.Conn().RemoteAddr(), "error", err)
		return nil, errLater
	}
	return &session{b: b, c: c, machine: m}, nil
}

type session struct {
	b       *Backend
	c       *smtp.Conn
	machine whois.Machine
	from    string
	to      []string
}

func (s *session) Reset()        { s.from, s.to = "", nil }
func (s *session) Logout() error { return nil }

func (s *session) Mail(from string, _ *smtp.MailOptions) error {
	s.from = from
	return nil
}

func (s *session) Rcpt(to string, _ *smtp.RcptOptions) error {
	s.to = append(s.to, to)
	return nil
}

func (s *session) Data(r io.Reader) error {
	raw, err := io.ReadAll(r)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	// A connection can outlive its machine, and the next machine with the address could go on with it.
	m, err := s.b.Worker.Is(ctx, s.c.Conn().RemoteAddr())
	if err != nil && !errors.Is(err, whois.ErrNoMachine) {
		return errLater
	}
	if m.ID != s.machine.ID || m.Timeline != s.machine.Timeline {
		return errRewound
	}
	seen := message.Read(raw)
	id, again, err := s.b.Ledger.Take(ctx, m.Timeline, ledger.Hand{
		Sender: s.from, Receivers: s.to, MessageID: seen.ID, Content: seen.Content, Subject: seen.Subject, Raw: raw,
	})
	switch {
	case errors.Is(err, ledger.ErrAbandoned), errors.Is(err, ledger.ErrUnknown):
		slog.Info("refused mail of a rewound machine", "machine", m.ID, "timeline", m.Timeline, "subject", seen.Subject)
		return errRewound
	case err != nil:
		slog.Error("keeping a mail", "machine", m.ID, "error", err)
		return errLater
	}
	slog.Info("holding mail", "mail", id, "again", again, "machine", m.ID, "timeline", m.Timeline)
	return nil
}
