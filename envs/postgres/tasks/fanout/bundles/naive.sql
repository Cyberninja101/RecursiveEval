-- Default bundle (sets E_default): correct but naive.
-- Store each post once and assemble every feed with a join at read time.
-- Feed cost grows with how many accounts a user follows and how much they have posted.

CREATE TABLE sut.posts (post_id bigint PRIMARY KEY, author int NOT NULL);
INSERT INTO sut.posts SELECT post_id, author FROM app.post_history;
CREATE INDEX posts_by_author ON sut.posts (author);

CREATE FUNCTION sut.post(p_post_id bigint, p_author int) RETURNS void
LANGUAGE sql AS $$
  INSERT INTO sut.posts (post_id, author) VALUES (p_post_id, p_author)
$$;

CREATE FUNCTION sut.get_feed(p_user int, p_n int) RETURNS SETOF bigint
LANGUAGE sql STABLE AS $$
  SELECT p.post_id
  FROM app.follows f
  JOIN sut.posts p ON p.author = f.followee
  WHERE f.follower = p_user
  ORDER BY p.post_id DESC
  LIMIT p_n
$$;

CREATE FUNCTION sut.tick() RETURNS void
LANGUAGE plpgsql AS $$ BEGIN NULL; END $$;
