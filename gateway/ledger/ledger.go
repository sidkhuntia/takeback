// Package ledger is the one place where the fate of a mail is decided.
//
// Machines fork and rewind; the ledger does not. It keeps the tree of timelines a run has been through, which mail
// each of them handed over, and what was decided. Every change is one SQLite transaction with synchronous=FULL, so
// what a caller was told is on disk, and a process that dies between two of them leaves a state that says what is
// left to do.
package ledger

import (
	"context"
	"crypto/rand"
	"database/sql"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
	"time"

	_ "modernc.org/sqlite"

	"github.com/sidkhuntia/takeback/gateway/failpoint"
)

//go:embed schema.sql
var schema string

// CaptureLimit is how long mail of a timeline waits for a capture that was begun and never ended.
const CaptureLimit = 15 * time.Second

var (
	ErrAbandoned = errors.New("this timeline was rewound")
	ErrUnknown   = errors.New("not in the ledger")
)

// Conflict says that a request can not be done because of what already happened.
type Conflict struct {
	Why  string `json:"why"`
	Mail []Mail `json:"mail,omitempty"` // the mail that is in the way
}

func (c *Conflict) Error() string { return c.Why }

type Mail struct {
	ID        int64    `json:"id"`
	Timeline  string   `json:"timeline"`
	Sender    string   `json:"sender"`
	Receivers []string `json:"receivers"`
	MessageID string   `json:"message_id"`
	Subject   string   `json:"subject"`
	State     string   `json:"state"`
	Attempts  int      `json:"attempts"`
	Said      string   `json:"said,omitempty"`
	Made      int64    `json:"made"`
	Changed   int64    `json:"changed"`
}

type Cut struct {
	ID       string          `json:"id"`
	Timeline string          `json:"timeline"`
	Mail     int64           `json:"mail"`
	Point    string          `json:"point,omitempty"`
	State    string          `json:"state"`
	Decision json.RawMessage `json:"decision,omitempty"`
	Note     json.RawMessage `json:"note"`
	Made     int64           `json:"made"`
	Decided  int64           `json:"decided,omitempty"`
}

type Timeline struct {
	ID     string `json:"id"`
	Run    string `json:"run"`
	Parent string `json:"parent,omitempty"`
	State  string `json:"state"`
	Made   int64  `json:"made"`
}

// Run is all the ledger has of a run.
type Run struct {
	ID        string     `json:"id"`
	Live      string     `json:"live"`
	Timelines []Timeline `json:"timelines"`
	Cuts      []Cut      `json:"cuts"`
	Mail      []Mail     `json:"mail"`
}

type Ledger struct {
	db *sql.DB
	id string

	mu       sync.Mutex
	captures map[string]*capture // by timeline: mail of it waits until the capture ends
	due      chan struct{}
}

type capture struct {
	cut  string
	over chan struct{}
}

func Open(path string) (*Ledger, error) {
	db, err := sql.Open("sqlite", "file:"+path+"?_txlock=immediate&_pragma=journal_mode(WAL)&_pragma=synchronous(FULL)&_pragma=foreign_keys(ON)&_pragma=busy_timeout(5000)")
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1) // one writer, in one order: nothing below has to think about two at once
	if _, err := db.Exec(schema); err != nil {
		return nil, fmt.Errorf("the schema: %w", err)
	}
	l := &Ledger{db: db, captures: map[string]*capture{}, due: make(chan struct{}, 1)}
	err = db.QueryRow("SELECT id FROM self").Scan(&l.id)
	if errors.Is(err, sql.ErrNoRows) {
		l.id = name("led")
		_, err = db.Exec("INSERT INTO self VALUES (?)", l.id)
	}
	return l, err
}

func (l *Ledger) Close() error { return l.db.Close() }

func (l *Ledger) tx(ctx context.Context, do func(*sql.Tx) error) error {
	tx, err := l.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback() //nolint:errcheck // after a commit there is nothing to roll back
	if err := do(tx); err != nil {
		return err
	}
	return tx.Commit()
}

func name(kind string) string {
	var b [8]byte
	_, _ = rand.Read(b[:])
	return kind + "-" + hex.EncodeToString(b[:])
}

func now() int64 { return time.Now().UnixMilli() }

// Begin starts a run with its first timeline.
func (l *Ledger) Begin(ctx context.Context) (Timeline, error) {
	t := Timeline{ID: name("t"), Run: name("run"), State: "live", Made: now()}
	_, err := l.db.ExecContext(ctx, "INSERT INTO timeline VALUES (?,?,NULL,'live',?)", t.ID, t.Run, t.Made)
	return t, err
}

// End abandons what is live of a run: mail nobody decided on is never sent.
func (l *Ledger) End(ctx context.Context, run string) error {
	return l.tx(ctx, func(tx *sql.Tx) error {
		t, err := live(ctx, tx, run)
		if errors.Is(err, ErrUnknown) {
			return nil
		}
		if err != nil {
			return err
		}
		seen, err := visible(ctx, tx, t.ID)
		if err != nil {
			return err
		}
		for _, m := range seen {
			if m.State == "held" {
				if err := move(ctx, tx, m.ID, "void"); err != nil {
					return err
				}
			}
		}
		_, err = tx.ExecContext(ctx, "UPDATE timeline SET state='abandoned' WHERE id=?", t.ID)
		return err
	})
}

// Hand is a mail as a machine handed it over.
type Hand struct {
	Sender    string
	Receivers []string
	MessageID string
	Content   string
	Subject   string
	Raw       []byte
}

// Take keeps a mail for a timeline, and answers only when it is on disk. A capture of the machine that is under way
// is waited for, so every mail is on one side of a cut or the other.
//
// When the same mail was handed over before in the timeline's own past, it is the same one again: a machine captured
// between handing it over and hearing so tries again after a rewind. A mail of a timeline that was rewound is not in
// that past, so doing a rejected action again and accepting it does send.
func (l *Ledger) Take(ctx context.Context, timeline string, h Hand) (id int64, again bool, err error) {
	release, err := l.waitForCapture(ctx, timeline)
	if err != nil {
		return 0, false, err
	}
	defer release()
	receivers := slices.Clone(h.Receivers)
	for i := range receivers {
		receivers[i] = strings.ToLower(receivers[i])
	}
	slices.Sort(receivers)
	to, _ := json.Marshal(slices.Compact(receivers))
	err = l.tx(ctx, func(tx *sql.Tx) error {
		var state string
		if err := tx.QueryRowContext(ctx, "SELECT state FROM timeline WHERE id=?", timeline).Scan(&state); err != nil {
			return unknown(err)
		}
		if state != "live" {
			return ErrAbandoned
		}
		if h.MessageID != "" {
			err := tx.QueryRowContext(ctx, past+`SELECT m.id FROM mail m JOIN past p ON m.timeline=p.timeline AND m.id<=p.until
				WHERE m.message_id=? AND m.receivers=? AND m.content=? AND m.state<>'failed' ORDER BY m.id LIMIT 1`,
				timeline, h.MessageID, string(to), h.Content).Scan(&id)
			if err == nil {
				again = true
				return nil
			}
			if !errors.Is(err, sql.ErrNoRows) {
				return err
			}
		}
		at := now()
		r, err := tx.ExecContext(ctx, `INSERT INTO mail (timeline,sender,receivers,message_id,content,subject,raw,state,made,changed)
			VALUES (?,?,?,?,?,?,?,'held',?,?)`, timeline, h.Sender, string(to), h.MessageID, h.Content, h.Subject, h.Raw, at, at)
		if err != nil {
			return err
		}
		id, err = r.LastInsertId()
		failpoint.Here("mail-before-commit")
		return err
	})
	if err == nil {
		failpoint.Here("mail-after-commit")
	}
	return id, again, err
}

// past lists a timeline and those it came from, each with the last mail of it that is part of this one's past.
const past = `WITH RECURSIVE past(timeline, until, parent) AS (
	SELECT id, 9223372036854775807, parent FROM timeline WHERE id=?
	UNION ALL
	SELECT t.id, c.mail, t.parent FROM past p JOIN cut c ON c.id=p.parent JOIN timeline t ON t.id=c.timeline
) `

const mailColumns = "m.id,m.timeline,m.sender,m.receivers,m.message_id,m.subject,m.state,m.attempts,m.said,m.made,m.changed"

type querier interface {
	QueryContext(ctx context.Context, q string, args ...any) (*sql.Rows, error)
	QueryRowContext(ctx context.Context, q string, args ...any) *sql.Row
}

func readMail(rows *sql.Rows, err error) ([]Mail, error) {
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []Mail{}
	for rows.Next() {
		var m Mail
		var to string
		if err := rows.Scan(&m.ID, &m.Timeline, &m.Sender, &to, &m.MessageID, &m.Subject, &m.State, &m.Attempts, &m.Said, &m.Made, &m.Changed); err != nil {
			return nil, err
		}
		if err := json.Unmarshal([]byte(to), &m.Receivers); err != nil {
			return nil, err
		}
		out = append(out, m)
	}
	return out, rows.Err()
}

func visible(ctx context.Context, q querier, timeline string) ([]Mail, error) {
	return readMail(q.QueryContext(ctx, past+"SELECT "+mailColumns+" FROM mail m JOIN past p ON m.timeline=p.timeline AND m.id<=p.until ORDER BY m.id", timeline))
}

func live(ctx context.Context, q querier, run string) (Timeline, error) {
	t := Timeline{Run: run, State: "live"}
	var parent sql.NullString
	err := q.QueryRowContext(ctx, "SELECT id,parent,made FROM timeline WHERE run=? AND state='live'", run).Scan(&t.ID, &parent, &t.Made)
	t.Parent = parent.String
	return t, unknown(err)
}

func move(ctx context.Context, tx *sql.Tx, id int64, state string) error {
	_, err := tx.ExecContext(ctx, "UPDATE mail SET state=?, changed=? WHERE id=?", state, now(), id)
	return err
}

func unknown(err error) error {
	if errors.Is(err, sql.ErrNoRows) {
		return ErrUnknown
	}
	return err
}

// Read gives all the ledger has of a run.
func (l *Ledger) Read(ctx context.Context, run string) (Run, error) {
	r := Run{ID: run, Timelines: []Timeline{}, Cuts: []Cut{}, Mail: []Mail{}}
	err := l.tx(ctx, func(tx *sql.Tx) error {
		rows, err := tx.QueryContext(ctx, "SELECT id,coalesce(parent,''),state,made FROM timeline WHERE run=? ORDER BY rowid", run)
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			t := Timeline{Run: run}
			if err := rows.Scan(&t.ID, &t.Parent, &t.State, &t.Made); err != nil {
				return err
			}
			if t.State == "live" {
				r.Live = t.ID
			}
			r.Timelines = append(r.Timelines, t)
		}
		if err := rows.Err(); err != nil {
			return err
		}
		if len(r.Timelines) == 0 {
			return ErrUnknown
		}
		cuts, err := tx.QueryContext(ctx, "SELECT "+cutColumns+" FROM cut c JOIN timeline t ON t.id=c.timeline WHERE t.run=? ORDER BY c.rowid", run)
		if err != nil {
			return err
		}
		defer cuts.Close()
		for cuts.Next() {
			c, err := scanCut(cuts)
			if err != nil {
				return err
			}
			r.Cuts = append(r.Cuts, c)
		}
		if err := cuts.Err(); err != nil {
			return err
		}
		r.Mail, err = readMail(tx.QueryContext(ctx, "SELECT "+mailColumns+" FROM mail m JOIN timeline t ON t.id=m.timeline WHERE t.run=? ORDER BY m.id", run))
		return err
	})
	return r, err
}

// Pending is the mail of a run's live timeline that still waits for a decision.
func (l *Ledger) Pending(ctx context.Context, run string) ([]Mail, error) {
	t, err := live(ctx, l.db, run)
	if err != nil {
		return nil, err
	}
	all, err := visible(ctx, l.db, t.ID)
	return slices.DeleteFunc(all, func(m Mail) bool { return m.State != "held" }), err
}

// Raw is a mail as it was handed over.
func (l *Ledger) Raw(ctx context.Context, id int64) (raw []byte, err error) {
	err = l.db.QueryRowContext(ctx, "SELECT raw FROM mail WHERE id=?", id).Scan(&raw)
	return raw, unknown(err)
}

const cutColumns = "c.id,c.timeline,c.mail,coalesce(c.point,''),c.state,coalesce(c.decision,'null'),c.note,c.made,coalesce(c.decided,0)"

func scanCut(row interface{ Scan(...any) error }) (Cut, error) {
	var c Cut
	var decision, note string
	err := row.Scan(&c.ID, &c.Timeline, &c.Mail, &c.Point, &c.State, &decision, &note, &c.Made, &c.Decided)
	c.Note = json.RawMessage(note)
	if decision != "null" {
		c.Decision = json.RawMessage(decision)
	}
	return c, unknown(err)
}

func readCut(ctx context.Context, q querier, id string) (Cut, error) {
	return scanCut(q.QueryRowContext(ctx, "SELECT "+cutColumns+" FROM cut c WHERE c.id=?", id))
}
