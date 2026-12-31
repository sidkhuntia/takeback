-- A run is one agent at work on one app. Its history is a tree: rewinding abandons a timeline and starts a
-- child from the cut that was rewound to. At most one timeline of a run is live, and the index below is what says so.
CREATE TABLE IF NOT EXISTS timeline (
  id      TEXT PRIMARY KEY,
  run     TEXT NOT NULL,
  parent  TEXT REFERENCES cut(id),            -- the cut it was started from; NULL for the first of a run
  state   TEXT NOT NULL CHECK (state IN ('live', 'abandoned')),
  made    INTEGER NOT NULL
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS one_live_timeline ON timeline(run) WHERE state = 'live';

-- A cut is an instant of a timeline that can be gone back to: a virtax point of the machine, and the last mail that
-- machine had handed over by then. Mail with an id above `mail` was handed over after it.
CREATE TABLE IF NOT EXISTS cut (
  id       TEXT PRIMARY KEY,
  timeline TEXT NOT NULL REFERENCES timeline(id),
  mail     INTEGER NOT NULL,
  point    TEXT,                              -- the virtax point; NULL until the capture is done
  state    TEXT NOT NULL CHECK (state IN ('capturing', 'open', 'accepted', 'rewound', 'void')),
  decision TEXT,                              -- what was decided, as JSON, so that a repeat can be told from a conflict
  note     TEXT NOT NULL DEFAULT '{}',        -- the engine's own, for finding its way after a crash
  made     INTEGER NOT NULL,
  decided  INTEGER
) STRICT;
CREATE INDEX IF NOT EXISTS cut_of ON cut(timeline);

CREATE TABLE IF NOT EXISTS mail (
  id         INTEGER PRIMARY KEY AUTOINCREMENT, -- also the order in which mail was handed over
  timeline   TEXT NOT NULL REFERENCES timeline(id),
  sender     TEXT NOT NULL,
  receivers  TEXT NOT NULL,                     -- JSON, lowercased and sorted
  message_id TEXT NOT NULL,
  content    TEXT NOT NULL,                     -- hash of the subject and the decoded parts
  subject    TEXT NOT NULL,
  raw        BLOB NOT NULL,
  -- held:     waits for a decision
  -- released: a decision let it go; the sender has it
  -- sending:  the relay may have it. Written before the byte that hands it over, so a crash can not hide it
  -- sent, failed, unknown: how that ended. unknown is only possible at a relay that takes no idempotency key
  -- dropped:  a decision kept the changes but not this mail
  -- void:     what sent it was rewound, so it was never sent
  state      TEXT NOT NULL CHECK (state IN ('held','released','sending','sent','failed','unknown','dropped','void')),
  attempts   INTEGER NOT NULL DEFAULT 0,
  not_before INTEGER NOT NULL DEFAULT 0,
  said       TEXT NOT NULL DEFAULT '',          -- what the relay answered last
  made       INTEGER NOT NULL,
  changed    INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS mail_of ON mail(timeline, id);
CREATE INDEX IF NOT EXISTS mail_due ON mail(state) WHERE state IN ('released', 'sending');

CREATE TABLE IF NOT EXISTS self (id TEXT NOT NULL) STRICT; -- names this ledger, so that idempotency keys of two never meet
