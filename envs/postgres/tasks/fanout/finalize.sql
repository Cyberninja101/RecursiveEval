-- Fan-out task: lock down the loaded bundle and check its interface (gate C1).
-- Run as the superuser after the bundle loads. Prints one line per contract problem.
\set ON_ERROR_STOP on

-- Every candidate routine runs as its owner (sut) with a fixed search path, so it never runs
-- with a caller's privileges and can never see the harness schema.
DO $$
DECLARE r record;
BEGIN
  FOR r IN SELECT p.oid::regprocedure AS sig FROM pg_proc p
           WHERE p.pronamespace = 'sut'::regnamespace AND p.prokind IN ('f', 'p') LOOP
    EXECUTE format('ALTER ROUTINE %s SECURITY DEFINER SET search_path = sut, app, pg_catalog, pg_temp', r.sig);
  END LOOP;
END $$;

GRANT USAGE ON SCHEMA sut TO bench;
ANALYZE;

SELECT problem FROM (
  SELECT 'missing sut.post(post_id bigint, author integer) RETURNS void' AS problem
  WHERE NOT EXISTS (SELECT 1 FROM pg_proc WHERE oid = to_regprocedure('sut.post(bigint,integer)')
                    AND prorettype = 'void'::regtype AND NOT proretset AND prokind = 'f')
  UNION ALL
  SELECT 'missing sut.get_feed(user_id integer, n integer) RETURNS SETOF bigint'
  WHERE NOT EXISTS (SELECT 1 FROM pg_proc WHERE oid = to_regprocedure('sut.get_feed(integer,integer)')
                    AND prorettype = 'bigint'::regtype AND proretset AND prokind = 'f')
  UNION ALL
  SELECT 'missing sut.tick() RETURNS void'
  WHERE NOT EXISTS (SELECT 1 FROM pg_proc WHERE oid = to_regprocedure('sut.tick()')
                    AND prorettype = 'void'::regtype AND NOT proretset AND prokind = 'f')
  UNION ALL
  SELECT format('%s sets synchronous_commit', p.oid::regprocedure)
  FROM pg_proc p
  WHERE p.pronamespace = 'sut'::regnamespace
    AND EXISTS (SELECT 1 FROM unnest(p.proconfig) c WHERE c ILIKE 'synchronous_commit=%')
) s;
