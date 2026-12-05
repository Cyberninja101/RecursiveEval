ARG POSTGRES_IMAGE
FROM ${POSTGRES_IMAGE}
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/*
COPY local_bench/worker.py bench/pglog.py /opt/recursiveeval/
COPY tasks/ /opt/recursiveeval/tasks/
USER postgres
ENTRYPOINT ["python3", "/opt/recursiveeval/worker.py"]
