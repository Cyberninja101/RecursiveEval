# Database benchmark candidates

## Flash-sale inventory
- **What it tests:** correctness under extreme contention on one hot key.
- **Why it's interesting:** writes to the hot key get throttled, failed writes still cost money, and overselling can be checked objectively.
- **Concern:** the basic version may be too easy for frontier agents.
- **For RSI:** weak as a training signal (a few known tricks, so it plateaus fast; the race-condition gate is noisy). Better as a held-out check that improvements transfer.
- **Verdict:** TBD

## Fan-out: precompute on write vs. compute on read (e.g. social feed)
- **What it tests:** choosing between copying data out at write time, assembling it at read time, or a hybrid, depending on the workload.
- **Not follow-specific:** a feed is one example. The same trade-off appears in group notifications, chat group messages, subscriber updates, items in many categories, and per-team dashboards. Give each task a different scenario but the same underlying trade-off. That also makes a natural transfer test: train on feeds, test on notifications.
- **Why it's interesting:** the best design depends on the follower distribution and the read/write ratio. If those are hidden, the agent has to measure the workload instead of recalling the answer.
- **For RSI:** strong. Many tunable choices (celebrity threshold, caching, pagination), and the score is continuous: cost, latency, and feed completeness/freshness.
- **Concern:** it's the "design Twitter" interview question, so agents know the hybrid answer. It's also a bigger build, so runs cost more. Several objectives means the score weights matter, and the loop may exploit them.
- **Verdict:** TBD
