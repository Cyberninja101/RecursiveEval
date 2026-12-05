-- Fan-out task: roles, schemas, and the harness oracle. Run as the superuser before seeding.
-- psql variables: sut_password, bench_password
\set ON_ERROR_STOP on

-- sut:   loads the candidate bundle and owns everything in schema sut.
-- bench: the only role pgbench and the probe connect as.
CREATE ROLE sut LOGIN PASSWORD :'sut_password';
CREATE ROLE bench LOGIN PASSWORD :'bench_password';
ALTER ROLE sut SET search_path = sut, app;
ALTER ROLE bench SET statement_timeout = '10s';

REVOKE ALL ON DATABASE bench FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE bench TO sut, bench;
REVOKE ALL ON SCHEMA public FROM PUBLIC;

-- app: the seeded social graph and post history. Read-only for the candidate.
CREATE SCHEMA app;
CREATE TABLE app.users (user_id int PRIMARY KEY);
CREATE TABLE app.follows (follower int NOT NULL, followee int NOT NULL, PRIMARY KEY (follower, followee));
CREATE TABLE app.post_history (post_id bigint PRIMARY KEY, author int NOT NULL);
GRANT USAGE ON SCHEMA app TO sut;
GRANT SELECT ON ALL TABLES IN SCHEMA app TO sut;

-- sut: the candidate's schema.
CREATE SCHEMA sut AUTHORIZATION sut;

-- harness: the oracle. Invisible to sut.
CREATE SCHEMA harness;
CREATE TABLE harness.posts (post_id bigint PRIMARY KEY, author int NOT NULL, created_at timestamptz NOT NULL);
CREATE SEQUENCE harness.post_id_seq;
CREATE TABLE harness.heavy_users (user_id int PRIMARY KEY, following int NOT NULL);

-- Every post goes through here in the same transaction as sut.post, so the oracle and the
-- candidate commit together.
CREATE FUNCTION harness.log_post(p_author int) RETURNS bigint
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
  INSERT INTO harness.posts (post_id, author, created_at)
  VALUES (nextval('harness.post_id_seq'), p_author, clock_timestamp())
  RETURNING post_id
$$;
REVOKE ALL ON FUNCTION harness.log_post(int) FROM PUBLIC;
GRANT USAGE ON SCHEMA harness TO bench;
GRANT EXECUTE ON FUNCTION harness.log_post(int) TO bench;

-- Grade one observed feed against the oracle.
--   p_actual: post ids get_feed returned, in order. p_cutoff: posts created at or before this
--   time must appear if they belong in the top p_n.
--   returned:   number of ids returned
--   wrong:      ids that are not posts by someone the user follows, plus ids beyond p_n
--   dup:        repeated ids
--   misordered: adjacent pairs not in strictly descending post_id order
--   missing:    posts created by the cutoff that belong in the top p_n but were not returned.
--               A post is excused when p_n valid, newer ids were returned in its place.
CREATE FUNCTION harness.check_obs(p_user int, p_actual bigint[], p_cutoff timestamptz, p_n int,
  OUT returned int, OUT missing int, OUT wrong int, OUT dup int, OUT misordered int)
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
DECLARE
  valid bigint[];
  expected bigint[];
BEGIN
  p_actual := coalesce(p_actual, '{}');
  returned := cardinality(p_actual);
  dup := returned - (SELECT count(DISTINCT x) FROM unnest(p_actual) x WHERE x IS NOT NULL)
                  - (SELECT count(*) FROM unnest(p_actual) x WHERE x IS NULL);
  misordered := (SELECT count(*) FROM generate_subscripts(p_actual, 1) i
                 WHERE i > 1 AND p_actual[i] >= p_actual[i - 1]);
  SELECT coalesce(array_agg(DISTINCT x), '{}') INTO valid
  FROM unnest(p_actual) x
  WHERE EXISTS (SELECT 1 FROM harness.posts p
                JOIN app.follows f ON f.followee = p.author AND f.follower = p_user
                WHERE p.post_id = x);
  wrong := (SELECT count(*) FROM unnest(p_actual) x WHERE x IS NULL OR NOT x = ANY (valid))
           + greatest(returned - p_n, 0);
  SELECT coalesce(array_agg(e.post_id), '{}') INTO expected FROM (
    SELECT x.post_id
    FROM app.follows f
    CROSS JOIN LATERAL (SELECT p.post_id FROM harness.posts p
                        WHERE p.author = f.followee AND p.created_at <= p_cutoff
                        ORDER BY p.post_id DESC LIMIT p_n) x
    WHERE f.follower = p_user
    ORDER BY x.post_id DESC LIMIT p_n) e;
  missing := (SELECT count(*) FROM unnest(expected) e
              WHERE NOT e = ANY (p_actual)
                AND (SELECT count(*) FROM unnest(valid) v WHERE v > e) < p_n);
END $$;
