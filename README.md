# Take-back

**Undo for AI agents.** An agent works in a web app. Before each thing it does, the whole machine under it is saved:
the app, its database, the browser, the half-filled form. When an action stores something, or sends an email, it is
held until somebody says that it may stand. If they say no, the machine goes back to the moment before, and the email
never leaves.

<!-- screenshot -->

Built on [virtax](https://github.com/virtax/virtax) for the virtax hackathon, from 31 December 2026 to 2 January 2027.

## Why

Give an agent the job "mark this delivery as done, and the customer must not get an email", and it will press
*Validate*. Odoo marks the delivery as done, and emails the customer. The agent did what it was told to and could not
know. In our trials a plain agent made mistakes of this kind again and again, each time through something the app does
on its own.

Asking before each click does not help much, because nobody knows yet what the click will do. Restoring a database
backup does not help either: the app's memory and the open page are not in it, and the email is gone.

Take-back lets the click happen, shows what came of it, and can make it not have happened.

## How it works

```
        save the machine ──▶ do the action, once ──▶ what was stored? what was mailed?
               │                                          │
               │                                nothing ──┴── something: hold
               │                                   │              │
               │                                carry on     keep it ──▶ let the email go, once
               ╰──────────────── take it back ◀───────────────────╯
```

- **The machine goes back, not only the data.** Odoo, Postgres and the browser run in one virtax machine. virtax saves
  it with its memory while it runs, and starts it again from there. The agent finds the page as it was, down to the
  text in a form.
- **Email waits in a gateway.** The machine can reach nothing on the network except the gateway, a virtax host
  service written in Go. It keeps mail until it is let go, and voids it when the action is taken back.
- **The old machine can not cheat.** A rewind closes the old timeline in the ledger before the new machine starts, so
  a machine that is still running after it was given up can send as much as it likes. The gateway asks virtax who is
  calling, so it does not depend on anything the machine says.
- **It survives a crash of either half.** Decisions are written down before anything is done about them. With a mail
  provider that takes idempotency keys, a kept email is sent exactly once, whatever dies on the way.

[docs/DESIGN.md](docs/DESIGN.md) has the rest: how a capture and a mail in flight are kept in step, the timeline tree,
and what happens when each part dies.

## What we measured

RESULTS

## Limits

LIMITS

## Run it

You need a [virtax cluster](https://docs.virtax.dev/setup/install); one server is enough, with 8 GiB of memory free
and 25 GiB of disk. Run this on the server that is its worker. You also need Docker, [uv](https://docs.astral.sh/uv/),
Go, [just](https://just.systems), and either the `claude` command line, signed in, or `ANTHROPIC_API_KEY`.

RUN

## What is in here

| | |
|---|---|
| [gateway/](gateway) | the mail gateway: ledger, SMTP server, relay, control API, and `outside`, a mail server for tests |
| [takeback/](takeback) | the engine, the agent, the command line and the screen |
| [apps/odoo/](apps/odoo) | the Odoo machine: its image, the browser driver in it, and what its changes are called |
| [tests/](tests) | unit tests, the [live tests](tests/live) and the [agent trials](tests/agents) |
| [results/](results) | the pass marks, written before the tests, and every run of each test |

`just test` runs everything that needs no cluster.

To put another app in, write a folder like `apps/odoo`: an image with the app, its database and a browser, and an
`app.py` that says which of its tables are housekeeping. The gateway and the engine know nothing about Odoo.

## What is new here

All of it was written for the hackathon; there is no earlier project under it. What we have not seen elsewhere:

- undo for a whole app under an agent, by capturing the running machine and not by replaying or compensating
- a mail server that belongs to a branch of time: it knows which fork is calling, before that fork has run an
  instruction, and refuses the ones that were given up
- a consistent cut through a running mail client, so that a rewound machine neither loses a mail nor sends it twice

## License

Apache-2.0. The screen uses the font [Barlow](https://github.com/jpt/barlow), under the SIL Open Font License.
Odoo 18 Community, LGPL-3.0, is installed into the image from Odoo's own packages and not changed.
