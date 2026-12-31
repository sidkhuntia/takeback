# Attempts that did not pass

**gateway_killed, 31 December 2026, commit 063b742.** The 16 runs that crash at a named place were right. In the storm
no run finished, so the test failed. virtax starts a host service that died again after a pause, which doubles up to
30 seconds, and the storm killed the gateway again about 2 seconds after each start, so it was down nearly all the
time. (The storm also counted a kill each time it tried, though the gateway was already dead.) No mail was sent that
should not have been. What changed: the gateway is now kept by a process of its own that holds its ports open and
starts it again at once ([keep.go](../../gateway/cmd/takeback-gateway/keep.go)), and the storm counts only kills that
the gateway did not live to answer.

**engine_killed, the same day and commit.** It ran right after, and found the ten machines that the storm's runs had
given up on. The cluster had no room for its own: 122 of 130 runs ended with "no worker has room for the machine", and
the others timed out. What changed: the live tests refuse to begin when machines of other runs are there, and a run
that can not get its first machine leaves nothing behind.

**mid_send, 31 December 2026, commit a0341ab.** All 15 runs delivered exactly one mail and showed it to the reviewer
once. Two of them missed the mark of 2 seconds for hearing that the connection is gone, with 2.07 and 2.24. The clock
of the test was started when the app sent its last line, which is before the machine is captured, so it counted time
that is not part of the mark. What changed: the test counts from just before the capture, on the machine's own clock.
That is still a little more than the time in the rewound machine.
