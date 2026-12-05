# Bench image: Postgres 17 + pgbench + pre-initialized pgbench data (scale baked in at build time),
# so every verification starts from identical data without paying for `pgbench -i`.
# TODO(pin): README requires the official image pinned by digest; replace the tag once chosen.
FROM postgres:17
RUN apt-get update && apt-get install -y --no-install-recommends python3 && rm -rf /var/lib/apt/lists/*
ARG SCALE=50
ENV PGDATA_BENCH=/pgdata
# /pgdata (not /var/lib/postgresql/data, which the base image declares as a VOLUME and would discard).
RUN mkdir -p /pgdata && chown postgres:postgres /pgdata \
 && gosu postgres initdb -D /pgdata --auth=trust >/dev/null \
 && gosu postgres pg_ctl -D /pgdata -w -l /tmp/init.log start \
 && gosu postgres createdb bench \
 && gosu postgres pgbench -i -q -s ${SCALE} bench \
 && gosu postgres pg_ctl -D /pgdata -w stop
COPY bench_runner.py pglog.py w2_read.sql /bench/
ENTRYPOINT []
CMD ["sleep", "infinity"]
