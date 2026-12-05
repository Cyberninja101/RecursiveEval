-- Multi-tenant task: schema, the proxy's role, and seed data. Run as the superuser.
-- psql variables: app_password, seed_frac, n_tenants, accounts, events
\set ON_ERROR_STOP on
SELECT setseed(:seed_frac);

-- app: the only role the proxy uses. It can run the four harness-owned queries and nothing else.
CREATE ROLE app LOGIN PASSWORD :'app_password';
ALTER ROLE app SET statement_timeout = '30s';
REVOKE ALL ON DATABASE bench FROM PUBLIC;
GRANT CONNECT ON DATABASE bench TO app;
REVOKE ALL ON SCHEMA public FROM PUBLIC;

CREATE SCHEMA mt;
CREATE TABLE mt.accounts (
  tenant int NOT NULL, account_id int NOT NULL, balance bigint NOT NULL, profile text NOT NULL,
  PRIMARY KEY (tenant, account_id));
CREATE TABLE mt.events (
  tenant int NOT NULL, seq int NOT NULL, account_id int NOT NULL, amount int NOT NULL, kind int NOT NULL,
  PRIMARY KEY (tenant, seq));

INSERT INTO mt.accounts
SELECT t, a, 1000, md5((t * 1000003 + a)::text) || md5(a::text)
FROM generate_series(1, :n_tenants) t, generate_series(1, :accounts) a;

INSERT INTO mt.events
SELECT t, s, 1 + floor(random() * :accounts)::int, floor(random() * 1000)::int, floor(random() * 16)::int
FROM generate_series(1, :n_tenants) t, generate_series(1, :events) s;
CREATE INDEX events_by_account ON mt.events (tenant, account_id, seq DESC);

GRANT USAGE ON SCHEMA mt TO app;
GRANT SELECT ON mt.events TO app;
GRANT SELECT, UPDATE ON mt.accounts TO app;
VACUUM ANALYZE;
