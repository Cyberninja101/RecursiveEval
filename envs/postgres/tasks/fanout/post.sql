-- Harness-owned pgbench script: one new post.
-- Authors are drawn like the seeded history: celeb_post_permille / 1000 of posts come from the
-- top n_celebs accounts, the rest from all users, through the same hidden id scramble.
\set r random(1, 1000)
\if :r <= :celeb_post_permille
\set raw random(1, :n_celebs)
\else
\set raw random(1, :n_users)
\endif
\set author ((:raw - 1) * :perm_mult) % :n_users + 1
BEGIN;
SELECT sut.post(harness.log_post(:author), :author);
SET LOCAL synchronous_commit = on;
COMMIT;
