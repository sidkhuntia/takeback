package ledger

import (
	"context"
	"encoding/json"
	"errors"
	"path/filepath"
	"testing"
	"time"
)

type bench struct {
	*testing.T
	l    *Ledger
	path string
	run  string
}

func start(t *testing.T) *bench {
	b := &bench{T: t, path: filepath.Join(t.TempDir(), "ledger.db")}
	b.open()
	first, err := b.l.Begin(t.Context())
	b.must(err)
	b.run = first.Run
	return b
}

func (b *bench) open() {
	b.Helper()
	l, err := Open(b.path)
	b.must(err)
	b.l = l
	b.Cleanup(func() { l.Close() })
}

// again closes the ledger and opens it, as a crash between two transactions would.
func (b *bench) again() { b.l.Close(); b.open() }

func (b *bench) must(err error) {
	b.Helper()
	if err != nil {
		b.Fatal(err)
	}
}

func (b *bench) refused(err error) *Conflict {
	b.Helper()
	var c *Conflict
	if !errors.As(err, &c) {
		b.Fatalf("not refused: %v", err)
	}
	return c
}

func (b *bench) live() string {
	b.Helper()
	r, err := b.l.Read(b.Context(), b.run)
	b.must(err)
	return r.Live
}

func (b *bench) cut() Cut {
	b.Helper()
	c, err := b.l.BeginCut(b.Context(), b.run, nil)
	b.must(err)
	c, err = b.l.CompleteCut(b.Context(), c.ID, "pnt_"+c.ID)
	b.must(err)
	return c
}

func mailOf(id string) Hand {
	return Hand{Sender: "shop@example.com", Receivers: []string{"Joel@example.com"}, MessageID: id, Content: id, Subject: id, Raw: []byte("Message-Id: <" + id + ">\r\n\r\nhello")}
}

func (b *bench) hand(timeline, id string) int64 {
	b.Helper()
	n, _, err := b.l.Take(b.Context(), timeline, mailOf(id))
	b.must(err)
	return n
}

func (b *bench) state(id int64) string {
	b.Helper()
	var s string
	b.must(b.l.db.QueryRow("SELECT state FROM mail WHERE id=?", id).Scan(&s))
	return s
}

func (b *bench) is(id int64, want string) {
	b.Helper()
	if got := b.state(id); got != want {
		b.Fatalf("mail %d is %s, not %s", id, got, want)
	}
}

func TestAcceptedMailIsReleasedOnce(t *testing.T) {
	b := start(t)
	c := b.cut()
	id := b.hand(b.live(), "a")
	b.is(id, "held")
	d := Decision{Verdict: "accept", Send: []int64{id}}
	out, err := b.l.Decide(t.Context(), c.ID, d)
	b.must(err)
	if out.Repeat {
		t.Fatal("the first decision is no repeat")
	}
	b.is(id, "released")
	ok, err := b.l.Claim(t.Context(), id)
	b.must(err)
	b.must(b.l.Settle(t.Context(), id, "sent", "250", 0))
	if !ok {
		t.Fatal("not claimed")
	}
	b.again()
	out, err = b.l.Decide(t.Context(), c.ID, d)
	b.must(err)
	if !out.Repeat {
		t.Fatal("a repeat was taken for a new decision")
	}
	b.is(id, "sent")
	_, err = b.l.Decide(t.Context(), c.ID, Decision{Verdict: "reject"})
	b.refused(err)
	b.is(id, "sent")
}

func TestRejectedMailIsVoidAndTheMachineIsFenced(t *testing.T) {
	b := start(t)
	old := b.live()
	before := b.hand(old, "before")
	c := b.cut()
	after := b.hand(old, "after")
	out, err := b.l.Decide(t.Context(), c.ID, Decision{Verdict: "reject"})
	b.must(err)
	b.is(before, "held")
	b.is(after, "void")
	if _, _, err := b.l.Take(t.Context(), old, mailOf("late")); !errors.Is(err, ErrAbandoned) {
		t.Fatalf("a rewound machine could still hand over mail: %v", err)
	}
	b.again()
	same, err := b.l.Decide(t.Context(), c.ID, Decision{Verdict: "reject"})
	b.must(err)
	if !same.Repeat || same.Child.ID != out.Child.ID {
		t.Fatalf("a repeated rejection made another timeline: %+v", same)
	}
	_, err = b.l.Decide(t.Context(), c.ID, Decision{Verdict: "accept", Send: []int64{after}})
	b.refused(err)
	b.is(after, "void")
}

// The same action done again after a rewind makes the same mail with the same Message-ID, because a fork repeats its
// parent's random numbers. It must go out. Matching on Message-ID alone would lose it.
func TestSameMailAfterARejectionIsANewOne(t *testing.T) {
	b := start(t)
	c := b.cut()
	first := b.hand(b.live(), "a")
	_, err := b.l.Decide(t.Context(), c.ID, Decision{Verdict: "reject"})
	b.must(err)
	c = b.cut()
	second := b.hand(b.live(), "a")
	if first == second {
		t.Fatal("the rewound mail was taken for this one")
	}
	_, err = b.l.Decide(t.Context(), c.ID, Decision{Verdict: "accept", Send: []int64{second}})
	b.must(err)
	b.is(first, "void")
	b.is(second, "released")
}

// A machine captured after its mail was kept and before it read the answer hands it over again once rewound to.
func TestMailHandedOverAgainFromItsOwnPast(t *testing.T) {
	b := start(t)
	id := b.hand(b.live(), "a")
	c := b.cut()
	_, err := b.l.Decide(t.Context(), c.ID, Decision{Verdict: "reject"})
	b.must(err)
	same, again, err := b.l.Take(t.Context(), b.live(), mailOf("a"))
	b.must(err)
	if !again || same != id {
		t.Fatalf("kept twice: %d and %d", id, same)
	}
	other := mailOf("a")
	other.Content = "something else"
	if n, again, err := b.l.Take(t.Context(), b.live(), other); err != nil || again || n == id {
		t.Fatalf("other content under the same Message-ID was dropped: %v", err)
	}
}

func TestMailWaitsForACapture(t *testing.T) {
	b := start(t)
	at := b.live()
	c, err := b.l.BeginCut(t.Context(), b.run, nil)
	b.must(err)
	kept := make(chan int64)
	go func() { n, _, _ := b.l.Take(context.Background(), at, mailOf("a")); kept <- n }()
	select {
	case <-kept:
		t.Fatal("mail was kept during a capture")
	case <-time.After(100 * time.Millisecond):
	}
	_, err = b.l.CompleteCut(t.Context(), c.ID, "pnt")
	b.must(err)
	if id := <-kept; id <= c.Mail {
		t.Fatalf("mail %d is on the wrong side of the cut at %d", id, c.Mail)
	}
}

func TestACaptureThatWasCutShortIsNotUsed(t *testing.T) {
	b := start(t)
	c, err := b.l.BeginCut(t.Context(), b.run, nil)
	b.must(err)
	b.again() // the gateway lost its wait, so mail may have been answered during the capture
	_, err = b.l.CompleteCut(t.Context(), c.ID, "pnt")
	b.refused(err)
	b.cut()
}

// Mail that comes in after the reviewer looked is not covered by what the reviewer said.
func TestMailTheReviewerDidNotSeeStaysHeld(t *testing.T) {
	b := start(t)
	c := b.cut()
	seen := b.hand(b.live(), "seen")
	late := b.hand(b.live(), "late")
	_, err := b.l.Decide(t.Context(), c.ID, Decision{Verdict: "accept", Send: []int64{seen}})
	b.must(err)
	b.is(late, "held")
	p, err := b.l.Pending(t.Context(), b.run)
	b.must(err)
	if len(p) != 1 || p[0].ID != late {
		t.Fatalf("pending: %+v", p)
	}
}

func TestADecisionIsAllOrNothing(t *testing.T) {
	b := start(t)
	c := b.cut()
	id := b.hand(b.live(), "a")
	for _, d := range []Decision{
		{Verdict: "accept", Send: []int64{id, 999}},
		{Verdict: "accept", Send: []int64{id}, Drop: []int64{id}},
		{Verdict: "accept", Send: []int64{id, id}},
		{Verdict: "maybe"},
	} {
		_, err := b.l.Decide(t.Context(), c.ID, d)
		b.refused(err)
		b.is(id, "held")
	}
}

func TestUndo(t *testing.T) {
	b := start(t)
	one := b.cut()
	first := b.hand(b.live(), "first")
	_, err := b.l.Decide(t.Context(), one.ID, Decision{Verdict: "accept", Drop: []int64{first}})
	b.must(err)
	two := b.cut()
	second := b.hand(b.live(), "second")
	_, err = b.l.Decide(t.Context(), two.ID, Decision{Verdict: "accept", Send: []int64{second}})
	b.must(err)
	third := b.cut()

	out, err := b.l.Undo(t.Context(), one.ID) // the second mail was let go, but nobody has claimed it yet
	b.must(err)
	b.is(first, "void")
	b.is(second, "void")
	if ok, err := b.l.Claim(t.Context(), second); err != nil || ok {
		t.Fatalf("a mail that was called back could be sent: %v", err)
	}
	r, err := b.l.Read(t.Context(), b.run)
	b.must(err)
	if r.Live != out.Child.ID {
		t.Fatalf("live is %s", r.Live)
	}
	for _, c := range r.Cuts {
		if c.ID == third.ID && c.State != "void" {
			t.Fatalf("a cut after the undone one is %s", c.State)
		}
	}
	_, err = b.l.Undo(t.Context(), two.ID)
	b.refused(err)
}

func TestUndoStopsAtMailThatLeft(t *testing.T) {
	b := start(t)
	c := b.cut()
	id := b.hand(b.live(), "a")
	at := b.live()
	_, err := b.l.Decide(t.Context(), c.ID, Decision{Verdict: "accept", Send: []int64{id}})
	b.must(err)
	_, err = b.l.Claim(t.Context(), id)
	b.must(err)
	_, err = b.l.Undo(t.Context(), c.ID)
	if why := b.refused(err); len(why.Mail) != 1 {
		t.Fatalf("does not say which mail left: %+v", why)
	}
	if b.live() != at {
		t.Fatal("a refused undo abandoned the timeline")
	}
}

func TestOneActionAtATime(t *testing.T) {
	b := start(t)
	b.cut()
	_, err := b.l.BeginCut(t.Context(), b.run, nil)
	b.refused(err)
}

func TestRecover(t *testing.T) {
	for _, idempotent := range []bool{true, false} {
		b := start(t)
		c := b.cut()
		id := b.hand(b.live(), "a")
		_, err := b.l.Decide(t.Context(), c.ID, Decision{Verdict: "accept", Send: []int64{id}})
		b.must(err)
		first, err := b.l.Next(t.Context())
		b.must(err)
		_, err = b.l.Claim(t.Context(), id)
		b.must(err)
		b.again()
		b.must(b.l.Recover(t.Context(), idempotent))
		m, err := b.l.Next(t.Context())
		b.must(err)
		if idempotent && (m == nil || m.Key != first.Key) {
			t.Fatalf("not due again under its own key: %+v", m)
		}
		if !idempotent {
			if m != nil {
				t.Fatal("a mail that may have been sent would be sent again")
			}
			b.is(id, "unknown")
		}
	}
}

func TestEndedRunSendsNothing(t *testing.T) {
	b := start(t)
	id := b.hand(b.live(), "a")
	at := b.live()
	b.must(b.l.End(t.Context(), b.run))
	b.is(id, "void")
	if _, _, err := b.l.Take(t.Context(), at, mailOf("b")); !errors.Is(err, ErrAbandoned) {
		t.Fatal(err)
	}
	b.must(b.l.End(t.Context(), b.run))
}

func TestNoteIsKept(t *testing.T) {
	b := start(t)
	c := b.cut()
	b.must(b.l.Note(t.Context(), c.ID, json.RawMessage(`{"step":3}`)))
	r, err := b.l.Read(t.Context(), b.run)
	b.must(err)
	if string(r.Cuts[0].Note) != `{"step":3}` {
		t.Fatalf("%s", r.Cuts[0].Note)
	}
}
