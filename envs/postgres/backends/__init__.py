"""Bench backends run one bench spec in an isolated container and return the runner's JSON.

Contract: run(spec) -> dict with at least {ok, machine_seconds, scenarios, errors, invariant}.
machine_seconds must be present even on failure (the harness charges it).
"""


def get_bench_backend(name: str, **kw):
    if name == "fake":
        from envs.postgres.backends.fake import FakeBench
        return FakeBench(**kw)
    if name == "docker":
        from envs.postgres.backends.docker_backend import DockerBench
        return DockerBench(**kw)
    if name == "modal":
        from envs.postgres.backends.modal_backend import ModalBench
        return ModalBench(**kw)
    raise ValueError(f"unknown bench backend {name!r}")
