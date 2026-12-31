package ledger

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"slices"
	"time"

	"github.com/sidkhuntia/takeback/gateway/failpoint"
)

// BeginCut opens a capture of the live timeline's machine. From here until CompleteCut or AbortCut the gateway tells
// that machine of no mail it has taken, so the point holds a machine that has been told of exactly the mail the cut
// counts. (A machine can still be captured before it has read an answer it was sent; Take knows such a mail again.)
func (l *Ledger) BeginCut(ctx context.Context, run string, note json.RawMessage) (Cut, error) {
	if len(note) == 0 {
		note = json.RawMessage("{}")
	}
	t, err := live(ctx, l.db, run)
	if err != nil {
		return Cut{}, err
	}
	c := Cut{ID: name("cut"), Timeline: t.ID, State: "capturing", Note: note, Made: now()}
	over := make(chan struct{})
	l.mu.Lock()
	if other := l.captures[t.ID]; other != nil {
		l.mu.Unlock()
		return Cut{}, &Conflict{Why: "a capture of this timeline is already under way"}
	}
	l.captures[t.ID] = &capture{cut: c.ID, over: over}
	l.mu.Unlock()
	time.AfterFunc(CaptureLimit, func() { l.endCapture(t.ID, c.ID) })

	err = l.tx(ctx, func(tx *sql.Tx) error {
		still, err := live(ctx, tx, run)
		if err != nil {
			return err
		}
		if still.ID != t.ID {
			return &Conflict{Why: "the run was rewound meanwhile"}
		}
		var open bool
		if err := tx.QueryRowContext(ctx, "SELECT EXISTS (SELECT 1 FROM cut WHERE timeline=? AND state='open')", t.ID).Scan(&open); err != nil {
			return err
		}
		if open {
			return &Conflict{Why: "the last action has not been decided on"}
		}
		if err := tx.QueryRowContext(ctx, "SELECT coalesce(max(id),0) FROM mail").Scan(&c.Mail); err != nil {
			return err
		}
		_, err = tx.ExecContext(ctx, "INSERT INTO cut (id,timeline,mail,state,note,made) VALUES (?,?,?,'capturing',?,?)", c.ID, c.Timeline, c.Mail, string(c.Note), c.Made)
		return err
	})
	if err != nil {
		l.endCapture(t.ID, c.ID)
		return Cut{}, err
	}
	failpoint.Here("cut-after-begin")
	return c, nil
}

// CompleteCut names the point the capture made. It is refused when the wait was over before the capture was, or the
// gateway started again meanwhile: mail may then have been answered inside the capture, and nobody can say which side
// of the cut it is on.
func (l *Ledger) CompleteCut(ctx context.Context, id, point string) (Cut, error) {
	c, err := readCut(ctx, l.db, id)
	if err != nil {
		return c, err
	}
	if c.State == "open" && c.Point == point {
		return c, nil
	}
	l.mu.Lock()
	held := l.captures[c.Timeline]
	ours := held != nil && held.cut == id
	l.mu.Unlock()
	if !ours || c.State != "capturing" {
		return c, &Conflict{Why: "the capture took too long or was cut short, take another"}
	}
	c.Point, c.State = point, "open"
	r, err := l.db.ExecContext(ctx, "UPDATE cut SET point=?, state='open' WHERE id=? AND state='capturing'", point, id)
	if err != nil {
		return c, err
	}
	if n, _ := r.RowsAffected(); n != 1 {
		return c, &Conflict{Why: "the capture was cut short, take another"}
	}
	failpoint.Here("cut-after-complete")
	l.endCapture(c.Timeline, id)
	return c, nil
}

// AbortCut gives up a capture.
func (l *Ledger) AbortCut(ctx context.Context, id string) error {
	c, err := readCut(ctx, l.db, id)
	if err != nil {
		return err
	}
	_, err = l.db.ExecContext(ctx, "UPDATE cut SET state='void' WHERE id=? AND state='capturing'", id)
	l.endCapture(c.Timeline, id)
	return err
}

func (l *Ledger) endCapture(timeline, cut string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if c := l.captures[timeline]; c != nil && c.cut == cut {
		delete(l.captures, timeline)
		close(c.over)
	}
}

// waitForCapture returns once no capture of the timeline is under way. The single connection to the database orders
// what follows against the next BeginCut: a mail is either committed before that cut counts, or finds it here.
func (l *Ledger) waitForCapture(ctx context.Context, timeline string) (func(), error) {
	for {
		l.mu.Lock()
		c := l.captures[timeline]
		if c == nil {
			// BeginCut can not start while a mail is between here and its commit.
			return l.mu.Unlock, nil
		}
		l.mu.Unlock()
		select {
		case <-c.over:
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
}

// Decision is what a reviewer says of an open cut: keep what was done since, or go back.
type Decision struct {
	Verdict string  `json:"verdict"`        // accept or reject
	Send    []int64 `json:"send,omitempty"` // mail to let go, with accept
	Drop    []int64 `json:"drop,omitempty"` // mail to never send, with accept
}

// Decided is what came of it.
type Decided struct {
	Cut    Cut       `json:"cut"`
	Child  *Timeline `json:"child,omitempty"` // with a rewind: the timeline to start from the cut's point
	Repeat bool      `json:"repeat"`          // the same was decided before, and nothing was done now
}

// Decide settles an open cut, once. Saying the same again answers the same; saying something else is a Conflict.
//
// The mail to let go is named one by one: mail that arrived after the reviewer looked is nobody's decision yet, and
// stays held.
func (l *Ledger) Decide(ctx context.Context, cut string, d Decision) (Decided, error) {
	slices.Sort(d.Send)
	slices.Sort(d.Drop)
	said, _ := json.Marshal(d)
	var out Decided
	err := l.tx(ctx, func(tx *sql.Tx) error {
		c, err := readCut(ctx, tx, cut)
		if err != nil {
			return err
		}
		out.Cut = c
		if c.State != "open" {
			if c.Decision == nil {
				return &Conflict{Why: "this cut is " + c.State}
			}
			if !bytes.Equal(c.Decision, said) {
				return &Conflict{Why: fmt.Sprintf("already decided: %s", c.Decision)}
			}
			out.Repeat = true
			if c.State == "rewound" {
				child, err := childOf(ctx, tx, cut)
				out.Child = &child
				return err
			}
			return nil
		}
		switch d.Verdict {
		case "reject":
			if len(d.Send)+len(d.Drop) > 0 {
				return &Conflict{Why: "a rejected action has no mail to decide on: all of it is void"}
			}
			child, err := rewind(ctx, tx, c, said)
			out.Child = &child
			if err != nil {
				return err
			}
		case "accept":
			if err := accept(ctx, tx, c, d, said); err != nil {
				return err
			}
		default:
			return &Conflict{Why: fmt.Sprintf("%q is neither accept nor reject", d.Verdict)}
		}
		out.Cut, err = readCut(ctx, tx, cut)
		failpoint.Here("decide-before-commit")
		return err
	})
	if err == nil {
		failpoint.Here("decide-after-commit")
		l.wake()
	}
	return out, err
}

func accept(ctx context.Context, tx *sql.Tx, c Cut, d Decision, said []byte) error {
	var state string
	if err := tx.QueryRowContext(ctx, "SELECT state FROM timeline WHERE id=?", c.Timeline).Scan(&state); err != nil {
		return err
	}
	if state != "live" {
		return &Conflict{Why: ErrAbandoned.Error()}
	}
	seen, err := visible(ctx, tx, c.Timeline)
	if err != nil {
		return err
	}
	for state, ids := range map[string][]int64{"released": d.Send, "dropped": d.Drop} {
		for _, id := range ids {
			i := slices.IndexFunc(seen, func(m Mail) bool { return m.ID == id })
			if i < 0 {
				return &Conflict{Why: fmt.Sprintf("mail %d is not part of this timeline", id)}
			}
			if seen[i].State != "held" {
				return &Conflict{Why: fmt.Sprintf("mail %d is %s", id, seen[i].State), Mail: seen[i : i+1]}
			}
			seen[i].State = state // named twice is refused
			if err := move(ctx, tx, id, state); err != nil {
				return err
			}
		}
	}
	_, err = tx.ExecContext(ctx, "UPDATE cut SET state='accepted', decision=?, decided=? WHERE id=?", string(said), now(), c.ID)
	return err
}

// Undo goes back to a cut that was accepted, and so also undoes every action after it. It is refused once a mail
// from after the cut may have left, because no rewind can take that back.
func (l *Ledger) Undo(ctx context.Context, cut string) (Decided, error) {
	said := []byte(`{"verdict":"undo"}`)
	var out Decided
	err := l.tx(ctx, func(tx *sql.Tx) error {
		c, err := readCut(ctx, tx, cut)
		if err != nil {
			return err
		}
		out.Cut = c
		if c.State == "rewound" && bytes.Equal(c.Decision, said) {
			child, err := childOf(ctx, tx, cut)
			out.Child, out.Repeat = &child, true
			return err
		}
		if c.State != "accepted" {
			return &Conflict{Why: "only an accepted cut can be undone, and this one is " + c.State}
		}
		child, err := rewind(ctx, tx, c, said)
		if err != nil {
			return err
		}
		out.Child = &child
		out.Cut, err = readCut(ctx, tx, cut)
		return err
	})
	return out, err
}

// rewind abandons the live timeline, voids the mail it handed over since the cut, and starts a child at the cut. It
// is one transaction, so from its commit on a machine of the abandoned timeline can hand over nothing, whether or not
// anyone has got round to stopping it.
func rewind(ctx context.Context, tx *sql.Tx, c Cut, said []byte) (Timeline, error) {
	var run string
	if err := tx.QueryRowContext(ctx, "SELECT run FROM timeline WHERE id=?", c.Timeline).Scan(&run); err != nil {
		return Timeline{}, err
	}
	t, err := live(ctx, tx, run)
	if err != nil {
		return Timeline{}, err
	}
	var reached bool // whether the cut is in the live timeline's own past
	err = tx.QueryRowContext(ctx, past+"SELECT EXISTS (SELECT 1 FROM past p JOIN cut c ON c.timeline=p.timeline WHERE c.id=? AND c.mail<=p.until)", t.ID, c.ID).Scan(&reached)
	if err != nil {
		return Timeline{}, err
	}
	if !reached {
		return Timeline{}, &Conflict{Why: "this cut is on a timeline that was abandoned"}
	}
	child := Timeline{ID: name("t"), Run: run, Parent: c.ID, State: "live", Made: now()}
	if _, err := tx.ExecContext(ctx, "UPDATE timeline SET state='abandoned' WHERE id=?", t.ID); err != nil {
		return child, err
	}
	if _, err := tx.ExecContext(ctx, "INSERT INTO timeline VALUES (?,?,?,'live',?)", child.ID, child.Run, child.Parent, child.Made); err != nil {
		return child, err
	}
	before, err := visible(ctx, tx, t.ID)
	if err != nil {
		return child, err
	}
	kept, err := visible(ctx, tx, child.ID)
	if err != nil {
		return child, err
	}
	var left []Mail
	for _, m := range before {
		if slices.ContainsFunc(kept, func(k Mail) bool { return k.ID == m.ID }) {
			continue
		}
		switch m.State {
		case "held", "released", "dropped": // released, but the sender has not claimed it: it can still be called back
			if err := move(ctx, tx, m.ID, "void"); err != nil {
				return child, err
			}
		case "sending", "sent", "unknown":
			left = append(left, m)
		}
	}
	if len(left) > 0 {
		return child, &Conflict{Why: "mail sent since then can not be taken back", Mail: left}
	}
	_, err = tx.ExecContext(ctx, `UPDATE cut SET state=CASE id WHEN ? THEN 'rewound' ELSE 'void' END, decision=CASE id WHEN ? THEN ? ELSE decision END, decided=?
		WHERE state IN ('capturing','open','accepted') AND rowid>=(SELECT rowid FROM cut WHERE id=?)
		AND timeline IN (SELECT id FROM timeline WHERE run=?)`, c.ID, c.ID, string(said), now(), c.ID, run)
	return child, err
}

func childOf(ctx context.Context, q querier, cut string) (Timeline, error) {
	t := Timeline{Parent: cut}
	err := q.QueryRowContext(ctx, "SELECT id,run,state,made FROM timeline WHERE parent=?", cut).Scan(&t.ID, &t.Run, &t.State, &t.Made)
	return t, unknown(err)
}

// Note replaces what the engine keeps with a cut.
func (l *Ledger) Note(ctx context.Context, cut string, note json.RawMessage) error {
	r, err := l.db.ExecContext(ctx, "UPDATE cut SET note=? WHERE id=?", string(note), cut)
	if err != nil {
		return err
	}
	if n, _ := r.RowsAffected(); n == 0 {
		return ErrUnknown
	}
	return nil
}
