package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/smtp"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/sidkhuntia/takeback/gateway/ledger"
	"github.com/sidkhuntia/takeback/gateway/whois"
	"github.com/sidkhuntia/takeback/gateway/whois/hostedpb"
)

// These tests run the real program and kill it for real. Only virtax's worker is played: whoever calls from
// 127.0.0.1 is the machine, and whoever calls from ::1 is the engine.

type worker struct {
	hostedpb.UnimplementedHostedServer
	timeline atomic.Value
}

func (w *worker) WhoIs(_ context.Context, q *hostedpb.WhoIsRequest) (*hostedpb.Placed, error) {
	if q.Address != "127.0.0.1" {
		return nil, status.Error(codes.NotFound, whois.ErrNoMachine.Error())
	}
	timeline, _ := w.timeline.Load().(string)
	return &hostedpb.Placed{Id: "mch_" + timeline, Labels: map[string]string{whois.Label: timeline}}, nil
}

type bench struct {
	*testing.T
	dir, bin   string
	mail, api  string // ports
	worker     *worker
	outsideWeb string
	gateway    *exec.Cmd
	died       chan struct{}
}

var built = struct {
	dir string
	err error
}{}

func TestMain(m *testing.M) {
	built.dir, built.err = os.MkdirTemp("", "takeback")
	if built.err == nil {
		out, err := exec.Command("go", "build", "-o", built.dir+"/", "./../...").CombinedOutput()
		if err != nil {
			built.err = fmt.Errorf("%w: %s", err, out)
		}
	}
	code := m.Run()
	os.RemoveAll(built.dir)
	os.Exit(code)
}

var lastPort atomic.Int32

// freePort gives each port once, from below the range that systems take the ports of outgoing connections from.
func freePort(t *testing.T) string {
	for range 1000 {
		port := fmt.Sprint(20000 + (int32(os.Getpid()*50)+lastPort.Add(1))%10000)
		if l, err := net.Listen("tcp", ":"+port); err == nil {
			l.Close()
			return port
		}
	}
	t.Fatal("no free port")
	return ""
}

func setUp(t *testing.T, header string) *bench {
	if built.err != nil {
		t.Fatal(built.err)
	}
	// A socket's path has to be short, and t.TempDir's is not on every system.
	dir, err := os.MkdirTemp("/tmp", "tb")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	b := &bench{T: t, dir: dir, bin: built.dir, mail: freePort(t), api: freePort(t), worker: &worker{}}
	sock, err := net.Listen("unix", dir+"/worker")
	b.must(err)
	s := grpc.NewServer()
	hostedpb.RegisterHostedServer(s, b.worker)
	go s.Serve(sock) //nolint:errcheck
	t.Cleanup(s.Stop)

	smtpPort, web := freePort(t), freePort(t)
	b.outsideWeb = "http://127.0.0.1:" + web
	outside := exec.Command(filepath.Join(b.bin, "outside"), "--mail", "127.0.0.1:"+smtpPort, "--web", "127.0.0.1:"+web, "--key-header", header, "--file", dir+"/outside.jsonl")
	b.must(outside.Start())
	t.Cleanup(func() { _ = outside.Process.Kill(); _ = outside.Wait() })

	c, _ := json.Marshal(map[string]any{"failpoints": true, "relay": map[string]string{"at": "127.0.0.1:" + smtpPort, "idempotency_header": header}})
	b.must(os.WriteFile(dir+"/config.json", c, 0o600))
	b.start()
	t.Cleanup(func() { _ = b.gateway.Process.Kill(); <-b.died })
	return b
}

func (b *bench) must(err error) {
	b.Helper()
	if err != nil {
		b.Fatal(err)
	}
}

// restarts says how often the working process died and was started again.
func (b *bench) restarts() int {
	log, err := os.ReadFile(b.dir + "/log")
	b.must(err)
	return bytes.Count(log, []byte("is started again"))
}

// start runs the gateway, as the worker does when it ends.
func (b *bench) start() {
	b.Helper()
	b.gateway = exec.Command(filepath.Join(b.bin, "takeback-gateway"), "--mail-port", b.mail, "--api-port", b.api, "--listen=", "--config="+b.dir+"/config.json", "--worker="+b.dir+"/worker")
	b.gateway.Env = []string{"TAKEBACK_KEY=0123456789abcdef", "VIRTAX_DATA=" + b.dir}
	log, err := os.OpenFile(b.dir+"/log", os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	b.must(err)
	b.gateway.Stderr = log
	b.must(b.gateway.Start())
	died, g := make(chan struct{}), b.gateway
	b.died = died
	go func() { _ = g.Wait(); close(died) }()
	b.until("the gateway answers", func() bool { return b.try("GET", "/health", nil, nil) == nil })
}

func (b *bench) until(what string, ok func() bool) {
	b.Helper()
	for end := time.Now().Add(15 * time.Second); !ok(); time.Sleep(10 * time.Millisecond) {
		if time.Now().After(end) {
			log, _ := os.ReadFile(b.dir + "/log")
			b.Fatalf("waited in vain until %s\n%s", what, log)
		}
	}
}

func (b *bench) try(method, path string, body, into any) error {
	j, _ := json.Marshal(body)
	r, _ := http.NewRequest(method, "http://[::1]:"+b.api+path, bytes.NewReader(j))
	r.Header.Set("Authorization", "Bearer 0123456789abcdef")
	r.Close = true
	a, err := http.DefaultClient.Do(r)
	if err != nil {
		return err
	}
	defer a.Body.Close()
	said, err := io.ReadAll(a.Body)
	if err != nil {
		return err
	}
	if a.StatusCode != http.StatusOK {
		return &refused{a.StatusCode, string(said)}
	}
	if into != nil {
		return json.Unmarshal(said, into)
	}
	return nil
}

type refused struct {
	code int
	why  string
}

func (r *refused) Error() string { return fmt.Sprint(r.code, " ", r.why) }

// ask is the engine's way: it asks again until it is answered.
func (b *bench) ask(method, path string, body, into any) error {
	b.Helper()
	var err error
	b.until(method+" "+path+" is answered", func() bool {
		err = b.try(method, path, body, into)
		_, ok := err.(*refused)
		return err == nil || ok
	})
	return err
}

func (b *bench) crashAt(name string) {
	b.Helper()
	b.must(b.ask("POST", "/failpoint", map[string]any{"name": name, "nth": 1}, nil))
}

const mail = "Message-Id: <42@shop>\r\nFrom: shop@example.com\r\nTo: joel@example.com\r\nSubject: Your order\r\n\r\nIt has left.\r\n"

// send is the app's way: it hands a mail over until it is told that it was taken.
func (b *bench) send() {
	b.Helper()
	b.until("the app's mail is taken", func() bool {
		return smtp.SendMail("127.0.0.1:"+b.mail, nil, "shop@example.com", []string{"joel@example.com"}, []byte(mail)) == nil
	})
}

func (b *bench) delivered() int {
	b.Helper()
	a, err := http.Get(b.outsideWeb + "/delivered")
	b.must(err)
	defer a.Body.Close()
	var got struct{ Delivered []json.RawMessage }
	b.must(json.NewDecoder(a.Body).Decode(&got))
	return len(got.Delivered)
}

func (b *bench) cut(run string) ledger.Cut {
	b.Helper()
	var c ledger.Cut
	b.until("a capture is whole", func() bool {
		b.must(b.ask("POST", "/runs/"+run+"/cuts", map[string]any{}, &c))
		return b.ask("POST", "/cuts/"+c.ID+"/complete", map[string]string{"point": "pnt"}, &c) == nil
	})
	return c
}

func TestCrashes(t *testing.T) {
	places := []string{
		"mail-before-commit", "mail-after-commit", "cut-after-begin", "cut-after-complete", "decide-before-commit",
		"decide-after-commit", "send-before-claim", "send-after-claim", "send-after-relay", "send-after-record",
	}
	for _, header := range []string{"Resend-Idempotency-Key", ""} {
		for _, verdict := range []string{"accept", "reject"} {
			for _, place := range places {
				if verdict == "reject" && strings.HasPrefix(place, "send-") {
					continue // a rejected mail never gets there
				}
				t.Run(fmt.Sprintf("%s/%s/keys=%t", verdict, place, header != ""), func(t *testing.T) {
					t.Parallel()
					crash(t, header, verdict, place)
				})
			}
		}
	}
}

func crash(t *testing.T, header, verdict, place string) {
	b := setUp(t, header)
	var first ledger.Timeline
	b.must(b.ask("POST", "/runs", nil, &first))
	b.worker.timeline.Store(first.ID)
	b.crashAt(place)
	c := b.cut(first.Run)
	b.send()
	var pending []ledger.Mail
	b.must(b.ask("GET", "/runs/"+first.Run+"/pending", nil, &pending))
	if len(pending) != 1 {
		t.Fatalf("the reviewer is shown %d mails", len(pending))
	}
	id := pending[0].ID
	d := ledger.Decision{Verdict: verdict}
	if verdict == "accept" {
		d.Send = []int64{id}
	}
	b.must(b.ask("POST", "/cuts/"+c.ID+"/decide", d, nil))
	state := func() string {
		var r ledger.Run
		b.must(b.ask("GET", "/runs/"+first.Run, nil, &r))
		i := slices.IndexFunc(r.Mail, func(m ledger.Mail) bool { return m.ID == id })
		return r.Mail[i].State
	}
	want, sent := "sent", 1
	switch {
	case verdict == "reject":
		want, sent = "void", 0
	case header == "" && place == "send-after-claim":
		want, sent = "unknown", 0 // it had not left, but nobody can know that
	case header == "" && place == "send-after-relay":
		want, sent = "unknown", 1 // it had left, and nobody can know that either
	}
	b.until("the mail is "+want, func() bool { return state() == want })
	if verdict == "reject" {
		if err := smtp.SendMail("127.0.0.1:"+b.mail, nil, "a@example.com", []string{"b@example.com"}, []byte(mail)); err == nil {
			t.Error("the rewound machine could go on sending")
		}
	}
	b.until("the gateway has died and is back", func() bool { return b.restarts() == 1 })
	time.Sleep(700 * time.Millisecond) // long enough for a second mail, if there were one
	if n := b.delivered(); n != sent {
		t.Fatalf("%d mails left, not %d", n, sent)
	}
	if got := state(); got != want {
		t.Fatalf("the mail is %s in the end", got)
	}
	// Whatever happened, the decision stands, and the other one is refused.
	b.must(b.ask("POST", "/cuts/"+c.ID+"/decide", d, nil))
	other := ledger.Decision{Verdict: map[string]string{"accept": "reject", "reject": "accept"}[verdict]}
	if err, ok := b.ask("POST", "/cuts/"+c.ID+"/decide", other, nil).(*refused); !ok || err.code != http.StatusConflict {
		t.Fatalf("the opposite decision was not refused: %v", err)
	}
}

// The gateway is killed as often as it comes up. Whoever calls meanwhile waits, and is not refused.
func TestThePortsStayOpen(t *testing.T) {
	b := setUp(t, "")
	stop, stopped := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(stopped)
		for {
			select {
			case <-stop:
				return
			default:
				c, err := net.DialTimeout("tcp", "[::1]:"+b.api, time.Second)
				if err != nil {
					t.Errorf("a caller was refused: %v", err)
					return
				}
				c.Close()
				time.Sleep(5 * time.Millisecond)
			}
		}
	}()
	for n := 1; n <= 5; n++ {
		b.until("it answers", func() bool { return b.try("GET", "/health", nil, nil) == nil })
		_ = b.try("POST", "/failpoint", map[string]any{"name": "now", "nth": 1}, nil)
		b.until("it is started again", func() bool { return b.restarts() == n })
	}
	close(stop)
	<-stopped
}

// Without the first process the second must not go on: the worker starts another gateway, and there can be only one.
func TestTheProcessThatKeepsItDies(t *testing.T) {
	b := setUp(t, "")
	var first ledger.Timeline
	b.must(b.ask("POST", "/runs", nil, &first))
	b.must(b.gateway.Process.Kill())
	<-b.died
	b.until("the working process is gone too", func() bool {
		l, err := net.Listen("tcp", ":"+b.api)
		if err == nil {
			l.Close()
		}
		return err == nil
	})
	b.start()
	b.must(b.ask("GET", "/runs/"+first.Run, nil, nil))
}

func (b *bench) faults(f map[string]any) {
	b.Helper()
	j, _ := json.Marshal(f)
	a, err := http.Post(b.outsideWeb+"/faults", "application/json", bytes.NewReader(j))
	b.must(err)
	a.Body.Close()
}

// The mail server takes the mail and the line goes dead before it says so, or it asks to come back later.
func TestTheRelayFails(t *testing.T) {
	for _, c := range []struct {
		name, header string
		faults       map[string]any
		want         string
	}{
		{"takes it and hangs up, with keys", "Resend-Idempotency-Key", map[string]any{"hang_up": 2}, "sent"},
		{"takes it and hangs up, without keys", "", map[string]any{"hang_up": 2}, "unknown"},
		{"is busy", "", map[string]any{"refuse": 2}, "sent"},
	} {
		t.Run(c.name, func(t *testing.T) {
			t.Parallel()
			b := setUp(t, c.header)
			var first ledger.Timeline
			b.must(b.ask("POST", "/runs", nil, &first))
			b.worker.timeline.Store(first.ID)
			cut := b.cut(first.Run)
			b.send()
			b.until("the outside world listens", func() bool {
				a, err := http.Get(b.outsideWeb + "/delivered")
				if err == nil {
					a.Body.Close()
				}
				return err == nil
			})
			b.faults(c.faults)
			b.must(b.ask("POST", "/cuts/"+cut.ID+"/decide", ledger.Decision{Verdict: "accept", Send: []int64{1}}, nil))
			b.until("the mail is "+c.want, func() bool {
				var r ledger.Run
				b.must(b.ask("GET", "/runs/"+first.Run, nil, &r))
				return r.Mail[0].State == c.want
			})
			if n := b.delivered(); n != 1 {
				t.Fatalf("%d mails were delivered", n)
			}
			if c.want == "unknown" {
				b.must(b.ask("POST", "/mail/1/resolve", map[string]bool{"arrived": true}, nil))
			}
		})
	}
}

func TestAMachineCanNotDecide(t *testing.T) {
	b := setUp(t, "")
	r, _ := http.NewRequest("GET", "http://127.0.0.1:"+b.api+"/health", nil)
	r.Header.Set("Authorization", "Bearer 0123456789abcdef")
	a, err := http.DefaultClient.Do(r)
	b.must(err)
	a.Body.Close()
	if a.StatusCode != http.StatusForbidden {
		t.Fatalf("a machine with the right key was answered %d", a.StatusCode)
	}
}

func TestMailOfAMachineThatIsPartOfNoRun(t *testing.T) {
	b := setUp(t, "") // the worker knows the machine, and it has no timeline
	if err := smtp.SendMail("127.0.0.1:"+b.mail, nil, "a@example.com", []string{"b@example.com"}, []byte(mail)); err == nil || !strings.HasPrefix(err.Error(), "554") {
		t.Fatalf("its mail was not refused: %v", err)
	}
}
