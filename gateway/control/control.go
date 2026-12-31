// Package control is the API the engine decides through. A machine can reach the port it is on, because a host
// service has one address for everybody, so two things are asked of a caller: that virtax knows no machine at its
// address, and the key.
package control

import (
	"crypto/subtle"
	"encoding/json"
	"errors"
	"log/slog"
	"net"
	"net/http"
	"strconv"

	"github.com/sidkhuntia/takeback/gateway/failpoint"
	"github.com/sidkhuntia/takeback/gateway/ledger"
	"github.com/sidkhuntia/takeback/gateway/whois"
)

type API struct {
	Ledger     *ledger.Ledger
	Worker     *whois.Worker
	Key        string
	Failpoints bool // lets a test crash the gateway
}

func (a *API) Handler() http.Handler {
	m := http.NewServeMux()
	handle := func(pattern string, do func(*http.Request) (any, error)) {
		m.HandleFunc(pattern, func(w http.ResponseWriter, r *http.Request) { answer(w, r, do) })
	}
	l := a.Ledger
	handle("GET /health", func(*http.Request) (any, error) { return map[string]bool{"ok": true}, nil })
	handle("POST /runs", func(r *http.Request) (any, error) { return l.Begin(r.Context()) })
	handle("GET /runs/{id}", func(r *http.Request) (any, error) { return l.Read(r.Context(), r.PathValue("id")) })
	handle("DELETE /runs/{id}", func(r *http.Request) (any, error) { return nil, l.End(r.Context(), r.PathValue("id")) })
	handle("GET /runs/{id}/pending", func(r *http.Request) (any, error) { return l.Pending(r.Context(), r.PathValue("id")) })
	handle("POST /runs/{id}/cuts", func(r *http.Request) (any, error) {
		var note json.RawMessage
		if err := read(r, &note); err != nil {
			return nil, err
		}
		return l.BeginCut(r.Context(), r.PathValue("id"), note)
	})
	handle("POST /cuts/{id}/complete", func(r *http.Request) (any, error) {
		var q struct{ Point string }
		if err := read(r, &q); err != nil {
			return nil, err
		}
		return l.CompleteCut(r.Context(), r.PathValue("id"), q.Point)
	})
	handle("DELETE /cuts/{id}", func(r *http.Request) (any, error) { return nil, l.AbortCut(r.Context(), r.PathValue("id")) })
	handle("PUT /cuts/{id}/note", func(r *http.Request) (any, error) {
		var note json.RawMessage
		if err := read(r, &note); err != nil {
			return nil, err
		}
		return nil, l.Note(r.Context(), r.PathValue("id"), note)
	})
	handle("POST /cuts/{id}/decide", func(r *http.Request) (any, error) {
		var d ledger.Decision
		if err := read(r, &d); err != nil {
			return nil, err
		}
		return l.Decide(r.Context(), r.PathValue("id"), d)
	})
	handle("POST /cuts/{id}/undo", func(r *http.Request) (any, error) { return l.Undo(r.Context(), r.PathValue("id")) })
	handle("POST /mail/{id}/resolve", func(r *http.Request) (any, error) {
		var q struct{ Arrived bool }
		if err := read(r, &q); err != nil {
			return nil, err
		}
		id, err := number(r)
		if err != nil {
			return nil, err
		}
		return nil, l.Resolve(r.Context(), id, q.Arrived)
	})
	m.HandleFunc("GET /mail/{id}/raw", func(w http.ResponseWriter, r *http.Request) {
		id, err := number(r)
		var raw []byte
		if err == nil {
			raw, err = l.Raw(r.Context(), id)
		}
		if err != nil {
			fail(w, err)
			return
		}
		w.Header().Set("Content-Type", "message/rfc822")
		_, _ = w.Write(raw)
	})
	if a.Failpoints {
		handle("POST /failpoint", func(r *http.Request) (any, error) {
			var q struct {
				Name string
				Nth  int
			}
			if err := read(r, &q); err != nil {
				return nil, err
			}
			if q.Name == "now" {
				failpoint.Now()
			}
			failpoint.Arm(q.Name, q.Nth)
			return nil, nil
		})
	}
	return a.guard(m)
}

func (a *API) guard(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		caller, err := net.ResolveTCPAddr("tcp", r.RemoteAddr)
		if err != nil {
			http.Error(w, "who are you", http.StatusForbidden)
			return
		}
		if m, err := a.Worker.Is(r.Context(), caller); !errors.Is(err, whois.ErrNoMachine) {
			slog.Warn("a machine asked for the control API", "machine", m.ID, "error", err)
			http.Error(w, "not for machines", http.StatusForbidden)
			return
		}
		if subtle.ConstantTimeCompare([]byte(r.Header.Get("Authorization")), []byte("Bearer "+a.Key)) != 1 {
			http.Error(w, "the key is missing or wrong", http.StatusUnauthorized)
			return
		}
		next.ServeHTTP(w, r)
	})
}

type badRequest struct{ error }

func read(r *http.Request, into any) error {
	d := json.NewDecoder(http.MaxBytesReader(nil, r.Body, 1<<20))
	d.DisallowUnknownFields()
	if err := d.Decode(into); err != nil {
		return badRequest{err}
	}
	return nil
}

func number(r *http.Request) (int64, error) {
	id, err := strconv.ParseInt(r.PathValue("id"), 10, 64)
	if err != nil {
		return 0, badRequest{err}
	}
	return id, nil
}

func answer(w http.ResponseWriter, r *http.Request, do func(*http.Request) (any, error)) {
	out, err := do(r)
	if err != nil {
		fail(w, err)
		return
	}
	if out == nil {
		out = struct{}{}
	}
	say(w, http.StatusOK, out)
}

func say(w http.ResponseWriter, code int, what any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(what)
}

func fail(w http.ResponseWriter, err error) {
	var conflict *ledger.Conflict
	var bad badRequest
	switch {
	case errors.As(err, &conflict):
		say(w, http.StatusConflict, conflict)
	case errors.Is(err, ledger.ErrUnknown):
		say(w, http.StatusNotFound, map[string]string{"why": err.Error()})
	case errors.As(err, &bad):
		say(w, http.StatusBadRequest, map[string]string{"why": err.Error()})
	default:
		slog.Error("the control API", "error", err)
		say(w, http.StatusInternalServerError, map[string]string{"why": err.Error()})
	}
}
