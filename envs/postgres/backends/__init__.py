"""Bench backends run one bench spec in an isolated container and return the runner's JSON.

Contract: run(spec) -> dict with at least {ok, machine_seconds, scenarios, errors, invariant}.
machine_seconds must be present even on failure (the harness charges it).
"""


def get_bench_backend(name: str, **kw):
    if name == "fake":
        from envs.postgres.backends.fake import FakeBench
        return FakeBench(**kw)
    if name == "fake-integrator":
        from envs.postgres.backends.fake_integrator import FakeIntegrator
        from harness.trial import IntegratorBench
        return IntegratorBench(FakeIntegrator(**kw))
    if name == "local-docker":  # zenny-ron LocalDockerBench: separate Postgres + verifier containers
        from envs.postgres.local_runner import LocalDockerBench
        return LocalDockerBench(**kw)
    if name == "fake-fanout":
        from envs.postgres.backends.fake_fanout import FakeFanoutBench
        return FakeFanoutBench(**kw)
    if name == "docker":
        from envs.postgres.backends.docker_backend import DockerBench
        return DockerBench(**kw)
    if name == "modal-docker":  # [jeff] LocalDockerBench inside per-trial Modal VM Sandboxes (dockerd)
        from envs.postgres.backends.modal_docker import ModalDockerBench
        return ModalDockerBench(**kw)
    if name == "modal":
        from envs.postgres.backends.modal_backend import ModalBench
        return ModalBench(**kw)
    raise ValueError(f"unknown bench backend {name!r}")
