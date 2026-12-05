-- Harness-owned pgbench script: one feed read by a uniformly random user.
-- The probe issues this exact statement as the same role, so the candidate cannot tell
-- graded reads from load.
\set uid random(1, :n_users)
SELECT x FROM sut.get_feed(:uid, :feed_n) AS x;
