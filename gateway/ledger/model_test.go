package ledger

import (
	"errors"
	"fmt"
	"math/rand/v2"
	"testing"
)

// TestAgainstAModel drives the ledger with random histories of captures, mail, decisions, undos, sending and crashes,
// next to a model that is as simple as the promise: a machine is a list of the mail it has handed over, a capture
// copies the list, and a rewind puts the copy back. After every step it asks what the project promises:
//
//   - a mail leaves only if it was accepted, and only once
//   - a rewound mail never leaves, not even when its machine goes on sending
//   - the ledger shows a reviewer exactly the held mail that the machine they look at has handed over
func TestAgainstAModel(t *testing.T) {
	histories := 400
	if testing.Short() {
		histories = 40
	}
	for seed := range histories {
		t.Run(fmt.Sprint(seed), func(t *testing.T) {
			t.Parallel()
			oneHistory(t, rand.New(rand.NewPCG(uint64(seed), 1)))
		})
	}
}

type point struct {
	cut  Cut
	had  []int64
	told string // accept, or empty while open
}

func oneHistory(t *testing.T, r *rand.Rand) {
	b := start(t)
	var (
		had       []int64              // what the live machine has handed over
		points    []point              // cuts in its past, oldest first
		fate      = map[int64]string{} // what a reviewer said of each mail
		left      = map[int64]int{}    // how often each mail left
		abandoned []string
		at        = b.live()
	)
	copied := func(ids []int64) []int64 { return append([]int64(nil), ids...) }
	heldNow := func() (held []int64) {
		for _, id := range had {
			if fate[id] == "" {
				held = append(held, id)
			}
		}
		return held
	}
	back := func(i int, child *Timeline) {
		p := points[i]
		kept := map[int64]bool{}
		for _, id := range p.had {
			kept[id] = true
		}
		for _, id := range had {
			if !kept[id] {
				fate[id] = "void"
			}
		}
		abandoned = append(abandoned, at)
		had, points, at = copied(p.had), points[:i], child.ID
	}
	for step := range 60 {
		open := len(points) > 0 && points[len(points)-1].told == ""
		switch r.IntN(10) {
		case 0, 1: // capture
			c, err := b.l.BeginCut(t.Context(), b.run, nil)
			if open {
				b.refused(err)
				continue
			}
			b.must(err)
			if r.IntN(8) == 0 { // the capture fails
				b.must(b.l.AbortCut(t.Context(), c.ID))
				continue
			}
			_, err = b.l.CompleteCut(t.Context(), c.ID, "pnt")
			b.must(err)
			points = append(points, point{cut: c, had: copied(had)})
		case 2, 3, 4: // the app sends; the Message-ID is what a fork would repeat
			id, again, err := b.l.Take(t.Context(), at, mailOf(fmt.Sprintf("m%d", len(had))))
			b.must(err)
			if again {
				t.Fatalf("step %d: a new mail was taken for an old one", step)
			}
			had = append(had, id)
		case 5: // an abandoned machine goes on, or a mail is handed over again
			if len(abandoned) > 0 && r.IntN(2) == 0 {
				if _, _, err := b.l.Take(t.Context(), abandoned[r.IntN(len(abandoned))], mailOf(fmt.Sprint("ghost", step))); !errors.Is(err, ErrAbandoned) {
					t.Fatalf("step %d: a rewound machine handed over mail: %v", step, err)
				}
			} else if len(had) > 0 {
				i := r.IntN(len(had))
				id, again, err := b.l.Take(t.Context(), at, mailOf(fmt.Sprintf("m%d", i)))
				b.must(err)
				if !again || id != had[i] {
					t.Fatalf("step %d: mail %d was kept twice", step, had[i])
				}
			}
		case 6, 7: // decide
			if !open {
				continue
			}
			p := &points[len(points)-1]
			if r.IntN(2) == 0 {
				out, err := b.l.Decide(t.Context(), p.cut.ID, Decision{Verdict: "reject"})
				b.must(err)
				back(len(points)-1, out.Child)
				continue
			}
			d := Decision{Verdict: "accept"}
			for _, id := range heldNow() {
				switch r.IntN(3) {
				case 0:
					d.Send, fate[id] = append(d.Send, id), "released"
				case 1:
					d.Drop, fate[id] = append(d.Drop, id), "dropped"
				}
			}
			_, err := b.l.Decide(t.Context(), p.cut.ID, d)
			b.must(err)
			p.told = "accept"
			if out, err := b.l.Decide(t.Context(), p.cut.ID, d); err != nil || !out.Repeat {
				t.Fatalf("step %d: a repeated decision: %v", step, err)
			}
			_, err = b.l.Decide(t.Context(), p.cut.ID, Decision{Verdict: "reject"})
			b.refused(err)
		case 8: // send one, or undo
			if r.IntN(3) > 0 {
				m, err := b.l.Next(t.Context())
				b.must(err)
				if m == nil {
					continue
				}
				if fate[m.ID] != "released" {
					t.Fatalf("step %d: mail %d would leave, and it is %q", step, m.ID, fate[m.ID])
				}
				ok, err := b.l.Claim(t.Context(), m.ID)
				b.must(err)
				if ok {
					left[m.ID]++
					b.must(b.l.Settle(t.Context(), m.ID, "sent", "", 0))
				}
				continue
			}
			if open || len(points) == 0 {
				continue
			}
			i := r.IntN(len(points))
			var gone bool
			for _, id := range had[len(points[i].had):] {
				gone = gone || left[id] > 0
			}
			out, err := b.l.Undo(t.Context(), points[i].cut.ID)
			if gone {
				b.refused(err)
				continue
			}
			b.must(err)
			back(i, out.Child)
		case 9:
			b.again()
			b.must(b.l.Recover(t.Context(), false))
		}
		pending, err := b.l.Pending(t.Context(), b.run)
		b.must(err)
		var shown []int64
		for _, m := range pending {
			shown = append(shown, m.ID)
		}
		if fmt.Sprint(shown) != fmt.Sprint(heldNow()) {
			t.Fatalf("step %d: a reviewer is shown %v, and the machine has %v waiting", step, shown, heldNow())
		}
	}
	for { // let everything that is due leave
		m, err := b.l.Next(t.Context())
		b.must(err)
		if m == nil {
			break
		}
		_, err = b.l.Claim(t.Context(), m.ID)
		b.must(err)
		left[m.ID]++
		b.must(b.l.Settle(t.Context(), m.ID, "sent", "", 0))
	}
	for id, said := range fate {
		if want := map[string]int{"released": 1}[said]; left[id] != want {
			t.Fatalf("mail %d is %q and left %d times", id, said, left[id])
		}
	}
}
