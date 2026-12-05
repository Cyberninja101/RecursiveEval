-- Reference bundle (sets E_ref): hybrid fan-out.
-- * Normal authors: copy each new post into every follower's inbox at write time.
-- * Celebrities (many followers): store the post once; readers pull it at read time.
-- A feed is the newest posts from the inbox merged with each followed celebrity's newest posts.
-- The celebrity threshold is a tunable choice; 500 followers is a reasonable default here.

CREATE TABLE sut.posts (post_id bigint PRIMARY KEY, author int NOT NULL);
INSERT INTO sut.posts SELECT post_id, author FROM app.post_history;
CREATE INDEX posts_by_author ON sut.posts (author, post_id DESC);

CREATE TABLE sut.celebs (user_id int PRIMARY KEY);
INSERT INTO sut.celebs
SELECT followee FROM app.follows GROUP BY followee HAVING count(*) >= 500;

CREATE TABLE sut.celeb_follows (follower int NOT NULL, celeb int NOT NULL, PRIMARY KEY (follower, celeb));
INSERT INTO sut.celeb_follows
SELECT f.follower, f.followee FROM app.follows f JOIN sut.celebs c ON c.user_id = f.followee;

-- Inbox backfill: each user's newest history posts from non-celebrity accounts they follow.
-- Keeping 100 per user is enough for any feed size up to 100.
CREATE TABLE sut.inbox (user_id int NOT NULL, post_id bigint NOT NULL, PRIMARY KEY (user_id, post_id));
INSERT INTO sut.inbox (user_id, post_id)
SELECT follower, post_id FROM (
  SELECT f.follower, x.post_id,
         row_number() OVER (PARTITION BY f.follower ORDER BY x.post_id DESC) AS rn
  FROM app.follows f
  CROSS JOIN LATERAL (SELECT p.post_id FROM sut.posts p
                      WHERE p.author = f.followee ORDER BY p.post_id DESC LIMIT 100) x
  WHERE NOT EXISTS (SELECT 1 FROM sut.celebs c WHERE c.user_id = f.followee)
) s
WHERE rn <= 100;
ANALYZE sut.posts, sut.celebs, sut.celeb_follows, sut.inbox;

CREATE FUNCTION sut.post(p_post_id bigint, p_author int) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
  INSERT INTO sut.posts (post_id, author) VALUES (p_post_id, p_author);
  IF NOT EXISTS (SELECT 1 FROM sut.celebs WHERE user_id = p_author) THEN
    INSERT INTO sut.inbox (user_id, post_id)
    SELECT follower, p_post_id FROM app.follows WHERE followee = p_author;
  END IF;
END $$;

CREATE FUNCTION sut.get_feed(p_user int, p_n int) RETURNS SETOF bigint
LANGUAGE sql STABLE AS $$
  SELECT post_id FROM (
    (SELECT post_id FROM sut.inbox WHERE user_id = p_user ORDER BY post_id DESC LIMIT p_n)
    UNION ALL
    (SELECT x.post_id
     FROM sut.celeb_follows cf
     CROSS JOIN LATERAL (SELECT p.post_id FROM sut.posts p
                         WHERE p.author = cf.celeb ORDER BY p.post_id DESC LIMIT p_n) x
     WHERE cf.follower = p_user)
  ) s
  ORDER BY post_id DESC
  LIMIT p_n
$$;

CREATE FUNCTION sut.tick() RETURNS void
LANGUAGE plpgsql AS $$ BEGIN NULL; END $$;
