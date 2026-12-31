// outside plays the rest of the world for tests and the demo: a mail server that takes whatever reaches it and
// remembers it. It shares nothing with the gateway, so what it holds is what really left.
//
// With --key-header it also behaves as a provider with idempotency keys does: a mail with a key it has seen is
// answered like the first one and is not delivered again.
package main

import (
	"encoding/json"
	"flag"
	"io"
	"log/slog"
	"net/http"
	"net/textproto"
	"os"
	"slices"
	"sync"
	"time"

	"bufio"
	"bytes"

	"github.com/emersion/go-smtp"

	"github.com/sidkhuntia/takeback/gateway/message"
)

type delivery struct {
	N         int      `json:"n"`
	Sender    string   `json:"sender"`
	Receivers []string `json:"receivers"`
	Subject   string   `json:"subject"`
	MessageID string   `json:"message_id"`
	Content   string   `json:"content"`
	Key       string   `json:"key,omitempty"`
	At        int64    `json:"at"`
}

type world struct {
	mu        sync.Mutex
	header    string
	file      *os.File
	delivered []delivery
	attempts  int
	hangUp    int // take this many more mails and break the connection in place of answering
	refuse    int // turn this many more away for now
}

func (w *world) NewSession(c *smtp.Conn) (smtp.Session, error) { return &session{w: w, c: c}, nil }

type session struct {
	w    *world
	c    *smtp.Conn
	from string
	to   []string
}

func (s *session) Reset()                                      { s.from, s.to = "", nil }
func (s *session) Logout() error                               { return nil }
func (s *session) Mail(from string, _ *smtp.MailOptions) error { s.from = from; return nil }
func (s *session) Rcpt(to string, _ *smtp.RcptOptions) error   { s.to = append(s.to, to); return nil }

func (s *session) Data(r io.Reader) error {
	raw, err := io.ReadAll(r)
	if err != nil {
		return err // the line that ends the mail never came, so there is no mail
	}
	head, _ := textproto.NewReader(bufio.NewReader(bytes.NewReader(raw))).ReadMIMEHeader()
	seen := message.Read(raw)
	w := s.w
	w.mu.Lock()
	defer w.mu.Unlock()
	w.attempts++
	if w.refuse > 0 {
		w.refuse--
		return &smtp.SMTPError{Code: 451, EnhancedCode: smtp.EnhancedCode{4, 3, 2}, Message: "not now"}
	}
	d := delivery{N: len(w.delivered) + 1, Sender: s.from, Receivers: s.to, Subject: seen.Subject, MessageID: seen.ID, Content: seen.Content, At: time.Now().UnixMilli()}
	if w.header != "" {
		d.Key = head.Get(w.header)
	}
	if d.Key == "" || !slices.ContainsFunc(w.delivered, func(o delivery) bool { return o.Key == d.Key }) {
		w.delivered = append(w.delivered, d)
		b, _ := json.Marshal(d)
		if _, err := w.file.Write(append(b, '\n')); err != nil {
			return err
		}
	}
	if w.hangUp > 0 {
		w.hangUp--
		_ = s.c.Conn().Close()
	}
	return nil
}

func main() {
	mail := flag.String("mail", "127.0.0.1:2525", "where to take mail")
	web := flag.String("web", "127.0.0.1:2580", "where to say what came")
	header := flag.String("key-header", "", "the header that carries an idempotency key")
	path := flag.String("file", "outside.jsonl", "what came, one line each")
	flag.Parse()
	f, err := os.OpenFile(*path, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o644)
	if err != nil {
		slog.Error("the file", "error", err)
		os.Exit(1)
	}
	w := &world{header: *header, file: f, delivered: []delivery{}}
	m := http.NewServeMux()
	m.HandleFunc("GET /delivered", func(rw http.ResponseWriter, r *http.Request) {
		w.mu.Lock()
		defer w.mu.Unlock()
		rw.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(rw).Encode(map[string]any{"delivered": w.delivered, "attempts": w.attempts})
	})
	m.HandleFunc("POST /faults", func(rw http.ResponseWriter, r *http.Request) {
		w.mu.Lock()
		defer w.mu.Unlock()
		var q struct {
			HangUp int     `json:"hang_up"`
			Refuse int     `json:"refuse"`
			Header *string `json:"key_header"`
		}
		if err := json.NewDecoder(r.Body).Decode(&q); err != nil {
			http.Error(rw, err.Error(), http.StatusBadRequest)
			return
		}
		w.hangUp, w.refuse = q.HangUp, q.Refuse
		if q.Header != nil {
			w.header = *q.Header
		}
	})
	s := smtp.NewServer(w)
	s.Addr, s.Domain, s.MaxMessageBytes = *mail, "outside", 25<<20
	go func() { slog.Error("web", "error", http.ListenAndServe(*web, m)); os.Exit(1) }()
	slog.Info("the outside world listens", "mail", *mail, "web", *web)
	slog.Error("mail", "error", s.ListenAndServe())
	os.Exit(1)
}
