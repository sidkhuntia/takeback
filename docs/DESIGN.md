# How Take-back is built

The promise is short: **what is taken back never happened, for the app and for the world outside, and what is kept
happened once.** The app's half of it is one machine that virtax can capture and start again. The outside half is
email, which can not be called back once it is delivered, so it has to wait. This page is about how the two halves are
kept in step, and what happens when something dies between them.

## The parts

```mermaid
flowchart LR
  subgraph host[virtax host]
    subgraph cell["cell: one machine, no way out to the network"]
      B[browser] --> O[Odoo] --> P[(Postgres)]
    end
    O -- SMTP --> G
    subgraph svc["host service at 10.64.255.25"]
      G["mail gateway<br/>ledger in SQLite"]
    end
    W[virtax worker] -- "who is 10.64.0.7?" --> G
  end
  E[engine] -- "capture, start, tunnel" --> cell
  E -- "cuts, decisions" --> G
  A[agent] --> E
  H[person] --> E
  G -- "released mail only" --> R[your mail server]
```

| part | what it does | where |
|---|---|---|
| **cell** | One virtax machine with the whole world the agent can change: Odoo, its Postgres and the browser. It has no route to anywhere but the gateway. | [apps/odoo](../apps/odoo) |
| **gateway** | The mail server the cell sees, and the ledger that says what is true. A virtax *host service* in Go. | [gateway](../gateway) |
| **engine** | Drives the cell and virtax. It keeps nothing that matters: a new one takes over from the ledger. | [takeback](../takeback) |

Odoo is not modified. Its outgoing mail server is set to the gateway, and Postgres is told to log old values with each
change (`replica identity full`), so that a change can be shown as "from this to that".

## One action

1. `begin cut` in the ledger. From here until step 3 the gateway takes the timeline's mail but does not say so yet.
2. virtax captures the machine: memory, disk, open pages, half-filled forms. It runs on.
3. `complete cut` ties the point to the last mail that was taken before it. Answers go out again.
4. The action is done, once, in the real machine. Nothing is simulated.
5. Postgres's own log says which rows were committed since the cut, and the ledger which mail came in. The app's own
   mail queue is asked as well, so a mail that is still on its way is named and not overlooked.
6. Nothing? The agent carries on, and the point is thrown away. Something? It is a **hold**, and nothing else happens
   until somebody decides.

Accepting names the mail to let go, by number. Mail that arrives while somebody is still reading stays held, because
nobody was shown it.

### Why step 1 is needed

A capture is not a moment on the network. If the gateway answered "250 OK" while the capture was being taken, the
machine in the point might or might not have heard it. Rewound, an app that had not heard would send the mail again,
and one that had would never send it, though the ledger voided it. So a cut is drawn where both sides agree: whatever
the gateway had taken before the cut, it may have answered; what it takes during the capture, it answers only after. A
rewound machine wakes up with connections that lead to the gateway's talk with its parent. The driver in it sees that
within milliseconds from a count that virtax's kernel module keeps, and cuts them. Finding them takes it up to a
second. An app that was waiting for an answer finds its connection dead, and does what every mail client does: it
sends again. The gateway knows the mail (same Message-ID, receivers and content, in this timeline's own past) and does
not take it twice.

A capture that lasts more than 15 seconds loses the barrier. Its cut can not be completed, and another is taken.

## Timelines

A run is a tree. Exactly one timeline in it is live, which a unique index in the database enforces.

```
t1 ──●──●──✗          the shipment was taken back: its mail is void
         ╰── t2 ──●──●──   live
```

Rejecting is **one transaction**: the live timeline is abandoned, mail it handed over since the cut is void, and a
child timeline is live. Only then does the engine start a machine from the point. That order is what makes the old
machine harmless. It may well still be running, with a mail in the middle of a connection, but from that commit on
everything it hands over is refused.

How does the gateway know who is calling? Not by anything the machine says. It asks virtax's worker which machine has
the address (`Hosted/WhoIs`), and reads the timeline from the machine's label. Labels are set by the one who creates
the machine and can not be changed from inside, and the label is there before the machine runs its first instruction.
So there is no moment at which a fork is mistaken for its parent. Addresses are used again by later machines, so the
question is asked again when a mail ends: a connection that outlived its machine is refused.

An undo of an older, accepted action works the same way. The ledger refuses it when a mail from after that point may
have left, and says which, because no rewind can take that back.

## Letting mail go

```
held ──accept──▶ released ──claim──▶ sending ──250──▶ sent
  │                 │                   │
  ├─drop─▶ dropped  └─rewind─▶ void     ├─ 4xx ─▶ released, and again later
  └─rewind─▶ void                       ├─ 5xx ─▶ failed
                                        └─ no answer ─▶ again with the same key, or unknown
```

The claim is written to disk just before the line that ends the mail, which is the line that makes it the other
server's. Before it, a rewind can still call the mail back. After it, no.

SMTP has one gap that nobody can close alone: the server has the whole mail, and its answer has not arrived. After a
crash there, the mail may or may not be on its way.

- **With an idempotency key** (Resend takes one over SMTP, in a header) the same mail is handed over again with the
  same key, and the provider sends it once. This is what makes "exactly one" possible.
- **Without one** Take-back never sends again. The mail is `unknown`, and a person says what happened. That is at most
  once, and it is all that SMTP allows.

## When something dies

| what dies | what is left | what happens |
|---|---|---|
| gateway, before a mail is on disk | the app got no "250" | the app keeps the mail and says so, and the hold warns |
| gateway, after it is on disk | the app got no "250" | the app may send again; it is recognised |
| gateway, during a capture | the barrier is gone | the cut can not be completed; another is taken |
| gateway, around a decision | it was written, or not | the engine asks again; the same decision gets the same answer |
| gateway, around the last line of a sent mail | state `sending` | sent again with the same key, or `unknown` |
| engine, anywhere | the ledger and the machine labels | `--resume RUN`: an open cut is looked at again; a rejection whose fork was never made gets one |
| the old machine does *not* die | it still runs and sends | refused with 554; not shown, not sent |

Each row is a test that kills the process at that place. The gateway has ten named places
([failpoint](../gateway/failpoint/failpoint.go)); the engine is killed before and after each call it makes.

The gateway is two processes. The first opens the two ports and does nothing but keep the second one running
([keep.go](../gateway/cmd/takeback-gateway/keep.go)). virtax starts a host service that died again too, but after a
pause that doubles up to 30 seconds. We found that out when our own test killed the gateway faster than that, and no
run could finish. Now a crash costs milliseconds, and because the ports stay open, whoever calls meanwhile waits in
line and is not refused.

Decisions are safe to repeat. The first one stands, the same one again gets the same answer, and a different one is
refused with 409.

## Who can reach what

- The cell has no egress. From inside it, only the gateway answers. The virtax API, the host and the internet do not.
- The gateway's control API refuses every caller that is a machine, by the same `WhoIs`, and asks everybody else for a
  key. An agent that takes over its own machine still can not release its mail.
- The screen listens on 127.0.0.1 and refuses requests that come from other pages in the same browser.

## What it does not do

- **It holds email, and nothing else that leaves.** The cell can reach nothing else, so other effects fail; they are
  not queued. A webhook or a payment would need a gateway of its own with the same rules.
- **One agent per machine.** A rewind takes back everything since the cut, other people's work too. So this is a place
  for an agent to work in, not a layer under a system that people are using at the same time.
- **The app has to be in the machine**, with its database. Software that somebody else hosts can not be rewound.
- **Effects that come later** are caught before the next action, not before they happen: something that a timer saves
  after the hold is held when the agent does its next thing. Odoo's own scheduled jobs are off in the image. The one
  that matters here, which sends queued mail, is done by Take-back right after each action. Mail that shows up after
  the last action, when nobody is left to ask, is never sent.
- **The app may believe that it sent a deleted email.** Take-back told it "250". If a hold is kept and its mail
  deleted, Odoo's history still says that the mail went out. Taking the action back removes that too.
- **One gateway per worker, with its ledger on that worker's disk.** If the disk is lost, so are the decisions.
