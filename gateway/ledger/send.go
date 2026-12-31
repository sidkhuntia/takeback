package ledger

import (
	"context"
	"database/sql"
	"fmt"
	"time"
)

// Outgoing is a mail the sender should hand to the relay.
type Outgoing struct {
	Mail
	Raw []byte
	Key string // the same for every attempt at this mail, and for no other mail
}

// Due wakes the sender when a decision let mail go.
func (l *Ledger) Due() <-chan struct{} { return l.due }

func (l *Ledger) wake() {
	select {
	case l.due <- struct{}{}:
	default:
	}
}

// Recover settles what a crash left in the relay's hands. With idempotency keys nothing is in doubt, since asking
// again is safe. Without them nobody can know, and a second mail is worse than a question, so a person is asked.
func (l *Ledger) Recover(ctx context.Context, idempotent bool) error {
	if idempotent {
		return nil
	}
	_, err := l.db.ExecContext(ctx, "UPDATE mail SET state='unknown', said='the gateway stopped while handing this over', changed=? WHERE state='sending'", now())
	return err
}

// Next is the mail that is due first, if any is. One left in `sending` is due again only for an idempotent relay;
// for any other, Recover and Settle never leave one there.
func (l *Ledger) Next(ctx context.Context) (*Outgoing, error) {
	ms, err := readMail(l.db.QueryContext(ctx, "SELECT "+mailColumns+" FROM mail m WHERE m.state IN ('released','sending') AND m.not_before<=? ORDER BY m.not_before, m.id LIMIT 1", now()))
	if err != nil || len(ms) == 0 {
		return nil, err
	}
	o := &Outgoing{Mail: ms[0], Key: fmt.Sprintf("takeback-%s-%d", l.id, ms[0].ID)}
	o.Raw, err = l.Raw(ctx, o.ID)
	return o, err
}

// Claim is called before the byte that makes a mail the relay's. False means that it was called back meanwhile.
func (l *Ledger) Claim(ctx context.Context, id int64) (bool, error) {
	r, err := l.db.ExecContext(ctx, `UPDATE mail SET attempts=attempts+1, changed=CASE state WHEN 'released' THEN ? ELSE changed END, state='sending'
		WHERE id=? AND state IN ('released','sending')`, now(), id)
	if err != nil {
		return false, err
	}
	n, err := r.RowsAffected()
	return n == 1, err
}

// Settle records how an attempt ended. Later keeps the mail due after a wait: from `released` when the relay
// certainly does not have it, and from `sending` when it may.
func (l *Ledger) Settle(ctx context.Context, id int64, state, said string, wait time.Duration) error {
	return l.tx(ctx, func(tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, "UPDATE mail SET state=?, said=?, not_before=?, changed=CASE WHEN state=? THEN changed ELSE ? END WHERE id=? AND state IN ('released','sending')",
			state, said, now()+wait.Milliseconds(), state, now(), id)
		return err
	})
}

// Resolve is a person's answer about a mail whose fate is unknown: it arrived, or it did not and is sent again.
func (l *Ledger) Resolve(ctx context.Context, id int64, arrived bool) error {
	state, said := "released", "sent again by hand"
	if arrived {
		state, said = "sent", "found at the receiver by hand"
	}
	r, err := l.db.ExecContext(ctx, "UPDATE mail SET state=?, said=?, not_before=0, changed=? WHERE id=? AND state='unknown'", state, said, now(), id)
	if err != nil {
		return err
	}
	if n, _ := r.RowsAffected(); n != 1 {
		return &Conflict{Why: "only a mail whose fate is unknown can be resolved"}
	}
	l.wake()
	return nil
}
