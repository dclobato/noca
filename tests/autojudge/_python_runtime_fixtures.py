#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Real Docker fixtures shared by Python and PyPy judge integration tests."""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator, Generator
from dataclasses import replace

import docker
import docker.errors
import pytest
import pytest_asyncio

from autojudge.config import settings
from autojudge.pool import PoolManager
from shared.language_registry import LanguageConfig, default_language_registry


@pytest.fixture
def runtime_docker_client() -> Generator[docker.DockerClient]:
    """Return a Docker client connected to the configured daemon."""
    if os.environ.get("NOCA_RUN_REAL_DOCKER_TESTS") != "1":
        pytest.skip("Set NOCA_RUN_REAL_DOCKER_TESTS=1 to run real Docker integration tests")

    client = docker.DockerClient(base_url=settings.DOCKER_BASE_URL, timeout=30)
    try:
        client.ping()
    except docker.errors.DockerException as exc:
        client.close()
        pytest.skip(f"Docker daemon is not available: {exc}")
    try:
        yield client
    finally:
        client.close()


def _resolve_runtime(name: str, client: docker.DockerClient) -> LanguageConfig:
    """Return the named Python runtime, pointed at whichever judge images exist locally.

    The shipped registry defaults are only defaults — a deployment stores its own
    image refs in the `languages` table — so resolve them against the local image
    store instead of hard-coding one publisher's prefix.
    """
    language = default_language_registry()[name]

    def _resolve(default_ref: str) -> str:
        repository, _, tag = default_ref.rpartition(":")
        suffix = repository.rpartition("/")[2]
        for candidate in (default_ref, *(f"{image.tags[0]}" for image in client.images.list() if image.tags)):
            repo, _, candidate_tag = candidate.rpartition(":")
            if candidate_tag == tag and repo.rpartition("/")[2].endswith(suffix):
                try:
                    client.images.get(candidate)
                except docker.errors.ImageNotFound:
                    continue
                return candidate
        pytest.skip(f"No local judge image matching '{default_ref}'; build the judge images first")

    return replace(
        language,
        compile_image=_resolve(language.compile_image),
        run_image=_resolve(language.run_image),
    )


@pytest.fixture(params=["python3", "pypy3"])
def python_runtime(request: pytest.FixtureRequest, runtime_docker_client: docker.DockerClient) -> LanguageConfig:
    """A Python runtime (CPython and PyPy), pointed at the judge images present locally."""
    return _resolve_runtime(request.param, runtime_docker_client)


@pytest.fixture
def docker_client(runtime_docker_client: docker.DockerClient) -> docker.DockerClient:
    """The real Docker client, for tests that are not parametrized over runtimes."""
    return runtime_docker_client


@pytest.fixture
def python3(runtime_docker_client: docker.DockerClient) -> LanguageConfig:
    """The CPython runtime alone, for tests that are not parametrized over runtimes."""
    return _resolve_runtime("python3", runtime_docker_client)


@pytest_asyncio.fixture
async def runtime_pool(python_runtime: LanguageConfig) -> AsyncGenerator[PoolManager]:
    """A live pool serving the selected Python runtime."""
    manager = PoolManager({python_runtime.id: python_runtime}, language_ids=[python_runtime.id])
    try:
        yield manager
    finally:
        await manager.shutdown()
