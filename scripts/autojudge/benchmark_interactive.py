#!/usr/bin/env python3
#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Benchmark local interactive fixtures through real Docker, without queue/DB writes.

Run once per bridge revision and concurrency. See AUTOJUDGE_INFRA.md for the
manifest contract, timing boundaries, and comparison procedure.
"""

# Worker settings require the inert standalone environment before imports.
# ruff: noqa: E402

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import platform
import subprocess
import sys
import time
import types
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import docker

sys.path.insert(0, str(Path(__file__).parents[2]))

# The benchmark never opens a DB or the application test-case directory. Supply
# inert values only when absent so loading worker settings needs no credentials.
for field in ("USER", "PASSWORD", "SERVER", "NAME"):
    os.environ.setdefault(f"NOCA_DB_{field}", "unused-benchmark")
os.environ.setdefault("NOCA_PROBLEM_TESTCASE_DIR", "/tmp")

from autojudge import interactive_runner
from autojudge.compiler import compile_submission
from autojudge.config import settings
from autojudge.custom_validator_submission import PreparedCustomValidator, run_custom_validator_submission
from autojudge.db import DatabaseAccess
from autojudge.types import ProblemLimits, SubmissionSource
from scripts.autojudge.interactive_benchmark_metrics import MemorySink, TimedPool, evaluation, instrument
from shared.enumerations import Verdict
from shared.language_registry import default_language_registry

ROOT = Path(__file__).parents[2]


def git(*args: str) -> str:
    """Read versioned source or metadata from the local repository."""
    return subprocess.check_output(["git", "-C", str(ROOT), *args], text=True).strip()


def digest(path: Path) -> str:
    """Identify fixture bytes without embedding source or secret inputs in results."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def benchmark(args: argparse.Namespace, report: dict[str, Any]) -> None:
    """Compile and replay each fixture, with task-local phase measurements."""
    manifest_path = args.manifest.resolve()
    manifest = json.loads(manifest_path.read_text())
    base = manifest_path.parent
    inputs = sorted((base / manifest["input_dir"]).glob("*.in"))
    if args.cases is not None:
        inputs = inputs[: args.cases]
    if not inputs:
        raise ValueError("No input cases selected")
    cases = [(int(path.stem), path.read_bytes()) for path in inputs]
    limits = ProblemLimits(**manifest["limits"])
    validator = manifest["validator"]
    fixtures = [validator, *manifest["solutions"]]
    if not manifest["solutions"]:
        raise ValueError("At least one solution is required")
    registry = default_language_registry()
    client = docker.DockerClient(base_url=settings.DOCKER_BASE_URL, timeout=60)
    pool = None
    endpoint_patch = None
    try:
        languages = {}
        for fixture in fixtures:
            language = registry[fixture["language"]]
            # Explicit refs keep comparisons on exactly the same local images.
            overrides = manifest["images"][language.id]
            languages[language.id] = replace(language, **overrides)
        image_refs = {ref for lang in languages.values() for ref in (lang.compile_image, lang.run_image)}
        images = {ref: client.images.get(ref).id for ref in sorted(image_refs)}
        report.update(
            manifest_sha256=digest(manifest_path),
            inputs_sha256={path.name: digest(path) for path in inputs},
            source_sha256={fixture["source"]: digest(base / fixture["source"]) for fixture in fixtures},
            images=images,
            docker_server=client.version()["Version"],
            pre_warm_containers=settings.PRE_WARM_CONTAINERS,
            pool_size_per_language=settings.POOL_SIZE_PER_LANGUAGE,
            apparmor_profile=settings.DOCKER_APPARMOR_PROFILE,
            watchdog_seconds=settings.CUSTOM_VALIDATOR_WATCHDOG_SECONDS,
            effective_output_limit_bytes=min(limits.output_limit_in_bytes, settings.OUTPUT_LIMIT_BYTES),
            limits=manifest["limits"],
            case_count=len(cases),
            persistence="memory sink only; no PostgreSQL, Valkey, queue or reaper",
        )
        if args.bridge_ref:
            source = git("show", f"{args.bridge_ref}:autojudge/docker_interactive_endpoint.py")
            legacy = types.ModuleType("benchmark_legacy_endpoint")
            exec(compile(source, "<versioned DockerExecEndpoint>", "exec"), legacy.__dict__)
            endpoint_patch = patch.object(interactive_runner, "DockerExecEndpoint", legacy.DockerExecEndpoint)
            endpoint_patch.start()
            report["endpoint_revision"] = git("rev-parse", args.bridge_ref)
            report["endpoint_source_sha256"] = hashlib.sha256(source.encode()).hexdigest()
        else:
            report["endpoint_revision"] = "working tree"
            report["endpoint_source_sha256"] = digest(ROOT / "autojudge/docker_interactive_endpoint.py")
        pool = TimedPool(languages)
        with ThreadPoolExecutor(max_workers=32, thread_name_prefix="benchmark-docker") as executor:

            async def run_one(fixture: dict[str, Any], slot: int) -> dict[str, Any]:
                row: dict[str, Any] = dict(
                    solution=fixture["name"],
                    language=fixture["language"],
                    slot=slot,
                    queries_per_case_declared=fixture.get("queries_per_case"),
                    pool_acquire_s=0.0,
                    container_disposal_s=0.0,
                    artifact_prepare_s=0.0,
                    memory_sink_s=0.0,
                    cases=[],
                )
                token = evaluation.set(row)
                started = time.perf_counter()
                try:
                    validator_language = languages[validator["language"]]
                    contestant_language = languages[fixture["language"]]
                    compile_started = time.perf_counter()
                    validator_compile = await compile_submission(
                        SubmissionSource("benchmark", "validator", (base / validator["source"]).read_text()),
                        validator_language,
                        client,
                        executor,
                    )
                    row["validator_compile_s"] = time.perf_counter() - compile_started
                    compile_started = time.perf_counter()
                    contestant_compile = await compile_submission(
                        SubmissionSource("benchmark", "contestant", (base / fixture["source"]).read_text()),
                        contestant_language,
                        client,
                        executor,
                    )
                    row["contestant_compile_s"] = time.perf_counter() - compile_started
                    if not validator_compile.success or not contestant_compile.success:
                        raise RuntimeError("Fixture compilation failed")
                    result, _ = await run_custom_validator_submission(
                        domain="arena",
                        judgment_id="benchmark",
                        problem_id="benchmark",
                        contestant_language=contestant_language,
                        contestant_artifact=contestant_compile.artifact_data or b"",
                        limits=limits,
                        test_cases=cases,
                        # The replay uses only insert_interactive_attempt.
                        db=cast(DatabaseAccess, MemorySink()),
                        pool_manager=pool,
                        language_registry=languages,
                        docker_client=client,
                        executor=executor,
                        prepared=PreparedCustomValidator(validator_language, validator_compile),
                        user_language_id=fixture["language"],
                    )
                    row["verdict"] = result.classification.verdict if result else None
                    row["all_cases_ac"] = row["verdict"] == Verdict.AC and len(row["cases"]) == len(cases)
                finally:
                    row["evaluation_s"] = time.perf_counter() - started
                    evaluation.reset(token)
                return row

            with instrument():
                for repetition in range(args.repeat):
                    for fixture in manifest["solutions"]:
                        started, cpu_started = time.perf_counter(), time.process_time()
                        async with asyncio.TaskGroup() as tasks:
                            evaluations = [
                                tasks.create_task(run_one(fixture, slot)) for slot in range(args.concurrency)
                            ]
                        rows = [task.result() for task in evaluations]
                        batch = dict(
                            solution=fixture["name"],
                            repetition=repetition + 1,
                            wall_s=time.perf_counter() - started,
                            worker_process_cpu_s=time.process_time() - cpu_started,
                            evaluations=rows,
                        )
                        report["batches"].append(batch)
                        print(
                            json.dumps(
                                {
                                    "solution": fixture["name"],
                                    "wall_s": batch["wall_s"],
                                    "all_ac": all(row["all_cases_ac"] for row in rows),
                                }
                            ),
                            flush=True,
                        )
    finally:
        if pool is not None:
            await pool.shutdown()
        client.close()
        if endpoint_patch is not None:
            endpoint_patch.stop()


def main() -> None:
    """Write a standalone JSON report, including metadata when execution fails."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--concurrency", type=int, choices=(1, 2), default=1)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--cases", type=int)
    parser.add_argument("--bridge-ref", help="Trusted local Git revision supplying only DockerExecEndpoint")
    args = parser.parse_args()
    if args.repeat < 1 or (args.cases is not None and args.cases < 1):
        parser.error("--repeat and --cases must be positive")
    report: dict[str, Any] = dict(
        observed_at=datetime.now(UTC).isoformat(),
        head=git("rev-parse", "HEAD"),
        working_tree_diff_sha256=hashlib.sha256(git("diff", "HEAD").encode()).hexdigest(),
        benchmark_script_sha256=digest(Path(__file__)),
        instrumentation_sha256=digest(Path(__file__).with_name("interactive_benchmark_metrics.py")),
        host=platform.node(),
        platform=platform.platform(),
        python=sys.version,
        cpus=os.cpu_count(),
        concurrency=args.concurrency,
        repeat=args.repeat,
        batches=[],
    )
    logging.basicConfig(level=logging.WARNING)
    try:
        asyncio.run(benchmark(args, report))
        if not all(row["all_cases_ac"] for batch in report["batches"] for row in batch["evaluations"]):
            raise RuntimeError("Benchmark includes incomplete or non-AC evaluations")
    except BaseException as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        args.output.write_text(json.dumps(report, indent=2, default=str) + "\n")


if __name__ == "__main__":
    main()
