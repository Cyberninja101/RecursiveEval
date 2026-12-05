-- Fan-out task: deterministic seed data. Run as the superuser after setup.sql.
-- psql variables (validated numbers): seed_frac, perm_mult, n_users, follow_min, follow_shape,
-- follow_max, followee_alpha, n_celebs, celeb_post_permille, history_per_user, n_heavy
\set ON_ERROR_STOP on
SELECT setseed(:seed_frac);

INSERT INTO app.users SELECT g FROM generate_series(1, :n_users) g;

-- Follow graph.
-- * How many accounts each user follows: Pareto(follow_min, follow_shape), capped at follow_max.
--   Most users follow a few dozen accounts; a few follow thousands.
-- * Whom they follow: a power law over a hidden popularity rank, so a few accounts get most follows.
-- * The rank is scrambled into user ids with a hidden multiplier, so ids carry no information.
INSERT INTO app.follows (follower, followee)
SELECT DISTINCT s.follower, ((s.raw - 1)::bigint * :perm_mult % :n_users + 1)::int
FROM (
  SELECT u.user_id AS follower, 1 + floor(:n_users * power(random(), :followee_alpha))::int AS raw
  FROM (SELECT user_id,
               least(:follow_max, floor(:follow_min * power(1 - random(), -1.0 / :follow_shape)))::int AS k
        FROM app.users) u
  CROSS JOIN LATERAL generate_series(1, u.k)
) s
WHERE ((s.raw - 1)::bigint * :perm_mult % :n_users + 1) <> s.follower;

CREATE INDEX follows_by_followee ON app.follows (followee, follower);

-- Post history. The top n_celebs accounts by rank write celeb_post_permille / 1000 of all posts.
-- post.sql draws live authors the same way.
INSERT INTO app.post_history (post_id, author)
SELECT g, ((raw - 1)::bigint * :perm_mult % :n_users + 1)::int
FROM (SELECT g,
             CASE WHEN random() * 1000 < :celeb_post_permille
                  THEN 1 + floor(random() * :n_celebs)::int
                  ELSE 1 + floor(random() * :n_users)::int END AS raw
      FROM generate_series(1, :n_users * :history_per_user) g) s;

INSERT INTO harness.posts (post_id, author, created_at)
SELECT post_id, author, timestamptz '2000-01-01 00:00:00+00' FROM app.post_history;
SELECT setval('harness.post_id_seq', (SELECT coalesce(max(post_id), 0) + 1 FROM app.post_history), false);
CREATE INDEX posts_by_author ON harness.posts (author, post_id DESC);

-- Users who follow the most accounts: their feeds are the most expensive to assemble,
-- so the settle check always includes them.
INSERT INTO harness.heavy_users (user_id, following)
SELECT follower, count(*) FROM app.follows GROUP BY follower ORDER BY count(*) DESC, follower LIMIT :n_heavy;

GRANT SELECT ON ALL TABLES IN SCHEMA app TO sut;
ANALYZE;
