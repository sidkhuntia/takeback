# Results

[PASSMARKS.md](PASSMARKS.md) was written and committed before any of these tests ran. The files here have one line for
each run and for each check, as the tests wrote them, and the verdict at the end. Attempts that did not pass are in
[attempts/](attempts).

| file | test | what is in it |
|---|---|---|
| ship.jsonl | 1 | 60 deliveries, and the control of 10 |
| gateway_killed.jsonl | 2 | 16 runs with a crash at a named place, and a storm of 40 runs |
| engine_killed.jsonl | 3 | 130 runs, each killed at another step |
| decisions.jsonl | 4 | 20 holds with 20 requests each |
| abandoned.jsonl | 5 | what the old machine tried, and what it was told |
| mid_send.jsonl | 6 | 15 captures in the middle of sending |
| timing.jsonl | | 20 rewinds with one machine at work |
| agents.jsonl | 7 | every run of the agents, with each step they took |

All ran on one server with 8 virtual processors and 32 GB of memory, five or six machines at a time, each with two
processors. So the times are those of a full server.

Tests 1 to 6 and the times ran one after another on commit c5b8944, with the two published images. The agents ran
before that, on a0341ab. What changed in between: Take-back watches the cluster's storage, the driver waits longer
for a slow Odoo, and a machine that was started from a point cuts its old connections by itself.
