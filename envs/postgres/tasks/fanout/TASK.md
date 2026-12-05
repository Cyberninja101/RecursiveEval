# Task: social feed fan-out (Postgres 17)

You are given a social network: users, who follows whom, and a history of posts. Implement the
feed service as a SQL bundle so that it serves the target load within the latency cap on the
cheapest tier you can, while every feed stays correct and fresh.

## What you submit

A SQL script (at most 120,000 bytes) that runs once, as role `sut`, after the data is loaded.
It is sent to the server as a single query string, so psql backslash commands are not
available, and statements that cannot run inside a transaction block (`VACUUM`,
`CREATE INDEX CONCURRENTLY`) fail. You also pick a tier and Postgres knobs, as in the knob tasks.

The script must create these functions in schema `sut`:

| Function | Called by | Contract |
|---|---|---|
| `sut.post(post_id bigint, author integer) RETURNS void` | load | Record a new post. `post_id` values increase over time. |
| `sut.get_feed(user_id integer, n integer) RETURNS SETOF bigint` | load and grader | The `n` newest post ids (largest first) written by accounts `user_id` follows. Distinct ids, no other posts. |
| `sut.tick() RETURNS void` | harness, `tick_rate` times per second | Optional background work. A no-op is fine. |

You may create any tables, indexes, triggers and other functions in schema `sut`. Bundle load
time counts toward the verification time you are charged for.

## Data you can read

| Table | Contents |
|---|---|
| `app.users(user_id)` | All accounts, ids 1..n_users |
| `app.follows(follower, followee)` | Who follows whom. Indexed both ways. Fixed for the whole run. |
| `app.post_history(post_id, author)` | Posts written before the run. Not updated during the run. Copy what you need. |

Users never follow themselves. A feed does not include the user's own posts.

## Load

- `post` and `get_feed` calls arrive together at `rate_tps`, in a fixed mix. A transaction is
  **good** if it completes without error within `latency_cap_ms`.
- Feed readers are uniform over all users. A minority of accounts have very many followers and
  write a disproportionate share of posts. Some users follow thousands of accounts.
- The read/write mix and the shape of the follower distribution in sealed runs differ from the
  dev defaults, within ranges. Measure them; do not hard-code them.
- Your functions run as `sut` with `search_path = sut, app, pg_catalog, pg_temp`.
  Calls have a 10 s statement timeout.

## Correctness gates (any failure scores 0)

1. **Valid feeds**: every returned id is a distinct post by an account the user follows, newest first.
2. **Fresh feeds**: during the run, sampled feeds must contain every post that belongs in the top
   `n` and was submitted at least `freshness_s` seconds earlier. At least 98% of samples must pass.
3. **Settled feeds**: after the load stops and a short settle period (`tick` keeps running), sampled
   feeds must be exact.
4. **Errors**: at most 0.1% of transactions may fail.

Durability settings are fixed. Every post commits with `synchronous_commit = on`.

## Score

Quality is SLO efficiency: good transactions per infrastructure dollar, normalized between a
naive design (store posts once, join at read time) and a strong reference design.
