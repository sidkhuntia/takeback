# The live tests

They test the promise on a real cluster, against the marks in [results/PASSMARKS.md](../../results/PASSMARKS.md), and
write what they saw to `results/`. They run on the host where the engine runs.

They need, besides what the [README](../../README.md) sets up:

- a gateway that was set up with `--failpoints`, which lets the tests kill it
- `outside` as its relay: a mail server that only counts what arrives, and knows idempotency keys

```sh
(cd gateway && go build -o ../outside ./cmd/outside)
./outside -mail 10.0.0.5:2525 -web 127.0.0.1:2580 -key-header Resend-Idempotency-Key   # an address the worker reaches

uv run python -m tests.live.decisions
uv run python -m tests.live.abandoned
uv run python -m tests.live.mid_send
uv run python -m tests.live.ship
uv run python -m tests.live.gateway_killed
uv run python -m tests.live.engine_killed
uv run python -m tests.live.queued
uv run python -m tests.live.timing

uv run python -m tests.agents.trials results/agents.jsonl   # about 140 runs of a real model
uv run python -m tests.agents.stats results/agents.jsonl
```

One at a time: each also checks the total that arrived, so that a mail which belongs to no run fails it.
