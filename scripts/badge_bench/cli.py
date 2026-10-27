#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Command line of the badge reconciliation benchmark.

Subcommands: ``generate``, ``run``, ``compare``, ``explain``, ``explain-pages``
(diagnostic plans of every page's history read), ``cleanup`` and ``suite``
(generate when missing, two full runs, one minimal run, compare). ``run`` and
``suite`` take ``--mode single`` (the default) or ``--mode owned`` (#323). See
``docs/BADGE_RECONCILE_BENCHMARK.md``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from . import dbops, snapshot
from .compare import classify_approved_watermark, compare_runs
from .maintenance import cleanup, explain
from .orchestrate import Bench, Limits, generate, run
from .pages import explain_pages
from .procs import REPO_ROOT, resolve_tree
from .report import write_json
from .safety import BenchGate, BenchSafetyError, dev_database_name, parse_admin_dsn
from .scenarios import DEFAULT_NOW, SCENARIOS, scenario


def _override(text: str) -> tuple[str, Any]:
    """Parse ``--set name=value`` into a typed scenario override."""
    name, _, raw = text.partition("=")
    value: Any = raw
    for cast in (int, float):
        try:
            value = cast(raw)
            break
        except ValueError:
            continue
    return name, value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bench_badge_reconcile.py", description=__doc__)
    parser.add_argument("--admin-dsn", required=True, help="postgresql://user@host:port/maintenance_db (no password)")
    parser.add_argument("--out-dir", type=Path, default=REPO_ROOT / ".scratch" / "badge-bench")
    commands = parser.add_subparsers(dest="command", required=True)

    def tree_options(sub: argparse.ArgumentParser) -> None:
        group = sub.add_mutually_exclusive_group()
        group.add_argument("--ref", help="git revision to run (checked out once as a detached worktree)")
        group.add_argument("--tree", type=Path, help="an existing source tree to run (default: this repository)")

    def mode_option(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--mode",
            choices=("single", "owned"),
            default="single",
            help="single: the caller-commits transaction (the cost reference); "
            "owned: the rating worker's cycle, committed page by page (#323)",
        )

    def limit_options(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--timeout", type=float, default=7200.0, help="seconds before the runner is killed")
        sub.add_argument("--max-rss-gib", type=float, default=10.0, help="runner RSS that gets it killed")

    gen = commands.add_parser("generate", help="create, migrate, load and prime a seed database")
    gen.add_argument("--scenario", required=True, choices=sorted(SCENARIOS))
    gen.add_argument("--seed", type=int, default=321)
    gen.add_argument("--seed-db", help="default: noca_bench_<scenario>_seed")
    gen.add_argument("--now", type=datetime.fromisoformat, default=DEFAULT_NOW)
    gen.add_argument("--ledger", choices=("prime", "random"), default="prime")
    gen.add_argument("--set", dest="overrides", action="append", type=_override, default=[], help="name=value")
    gen.add_argument("--replace", action="store_true", help="drop an existing *marked* seed of that name first")
    tree_options(gen)
    limit_options(gen)

    run_cmd = commands.add_parser("run", help="run one measured pass on a clone of a seed")
    run_cmd.add_argument("--seed-db", required=True)
    run_cmd.add_argument("--label", required=True)
    run_cmd.add_argument("--now", type=datetime.fromisoformat, default=None)
    run_cmd.add_argument("--instrument", choices=("full", "minimal"), default="full")
    mode_option(run_cmd)
    run_cmd.add_argument("--capture-sql", action="store_true")
    run_cmd.add_argument("--keep", action="store_true", help="keep the clone after the run")
    run_cmd.add_argument(
        "--override",
        dest="overrides",
        action="append",
        default=[],
        help="arena_badge_<module>.CONSTANT=<int> set in the runner before the pass, e.g. "
        "arena_badge_reconcile.USER_BATCH=500",
    )
    tree_options(run_cmd)
    limit_options(run_cmd)

    cmp_cmd = commands.add_parser("compare", help="compare two runs' snapshots")
    cmp_cmd.add_argument("a", type=Path)
    cmp_cmd.add_argument("b", type=Path)
    cmp_cmd.add_argument("--json", type=Path, default=None)
    cmp_cmd.add_argument(
        "--approved-watermark-change",
        action="store_true",
        help="a is a reference before #323, b a candidate after it: also accept a pair whose only "
        "difference is the approved last_processed_at rule (the raw result is kept and printed)",
    )

    exp = commands.add_parser("explain", help="EXPLAIN ANALYZE the captured slowest statements")
    exp.add_argument("--seed-db", required=True)
    exp.add_argument("--label", required=True, help="label of a run made with --capture-sql")
    exp.add_argument("--top", type=int, default=8)

    pages_cmd = commands.add_parser(
        "explain-pages", help="diagnostic: EXPLAIN every page's history read on the pass's connection"
    )
    pages_cmd.add_argument("--seed-db", required=True)
    pages_cmd.add_argument("--label", required=True)
    pages_cmd.add_argument("--now", type=datetime.fromisoformat, default=None)
    pages_cmd.add_argument(
        "--override", dest="overrides", action="append", default=[], help="as for run, e.g. USER_BATCH"
    )
    tree_options(pages_cmd)
    limit_options(pages_cmd)

    clean = commands.add_parser("cleanup", help="drop marked benchmark databases")
    clean.add_argument("--name", action="append", default=[])
    clean.add_argument("--all-marked", action="store_true")

    suite = commands.add_parser("suite", help="generate if missing, run twice + minimal, compare")
    suite.add_argument("--scenario", required=True, choices=sorted(SCENARIOS))
    suite.add_argument("--seed", type=int, default=321)
    suite.add_argument("--capture-sql", action="store_true")
    mode_option(suite)
    tree_options(suite)
    limit_options(suite)
    return parser


def _compare(a: Path, b: Path, out: Path | None, *, approved_watermark: bool = False) -> int:
    reference, candidate = snapshot.load(a), snapshot.load(b)
    result = compare_runs(reference, candidate)
    accepted = result["equal"]
    if approved_watermark:
        result["approved_watermark"] = classify_approved_watermark(reference, candidate, result)
        accepted = accepted or result["approved_watermark"]["equal_except_approved_watermark"]
    if out is not None:
        write_json(out, result)
    print(json.dumps({k: v for k, v in result.items() if k != "examples"}, indent=2, sort_keys=True))
    if not result["equal"]:
        print(json.dumps(result["examples"], indent=2, sort_keys=True, default=str)[:20_000])
    return 0 if accepted else 1


async def _main(args: argparse.Namespace) -> int:
    if args.command == "compare":
        return _compare(args.a, args.b, args.json, approved_watermark=args.approved_watermark_change)
    admin = parse_admin_dsn(args.admin_dsn)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    bench = Bench(admin, BenchGate(admin, dev_database_name()), args.out_dir)
    limits = Limits(getattr(args, "timeout", 7200.0), int(getattr(args, "max_rss_gib", 10.0) * 1024 * 1024))
    if args.command in ("generate", "run", "suite", "explain-pages"):
        tree = resolve_tree(args.ref, args.tree, args.out_dir / "worktrees")
    if args.command == "generate":
        params = scenario(args.scenario, **dict(args.overrides))
        await generate(
            bench,
            params,
            seed=args.seed,
            now=args.now,
            seed_db=args.seed_db or f"noca_bench_{args.scenario}_seed",
            tree=tree,
            ledger=args.ledger,
            limits=limits,
            replace=args.replace,
        )
        return 0
    if args.command == "run":
        report = await run(
            bench,
            seed_db=args.seed_db,
            tree=tree,
            label=args.label,
            now=args.now,
            instrument=args.instrument,
            capture_sql=args.capture_sql,
            limits=limits,
            keep=args.keep,
            overrides=tuple(args.overrides),
            mode=args.mode,
        )
        return 0 if report["outcome"] == "ok" else 3
    if args.command == "explain-pages":
        result = await explain_pages(
            bench,
            seed_db=args.seed_db,
            tree=tree,
            label=args.label,
            limits=limits,
            now=args.now,
            overrides=tuple(args.overrides),
        )
        return 0 if result["outcome"] == "ok" and result["complete"] else 3
    if args.command == "explain":
        path = await explain(
            bench,
            seed_db=args.seed_db,
            captures=args.out_dir / f"{args.label}.sql.json",
            label=args.label,
            top=args.top,
        )
        bench.say(f"plans written to {path}")
        return 0
    if args.command == "cleanup":
        dropped = await cleanup(bench, names=args.name, all_marked=args.all_marked)
        bench.say(f"dropped {len(dropped)} database(s): {', '.join(dropped) or '-'}")
        return 0
    seed_db = f"noca_bench_{args.scenario}_seed"
    connection = await dbops.connect(admin)
    try:
        exists = seed_db in (await dbops.list_databases(connection, bench.gate))[0]
    finally:
        await connection.close()
    if not exists:
        await generate(
            bench,
            scenario(args.scenario),
            seed=args.seed,
            now=DEFAULT_NOW,
            seed_db=seed_db,
            tree=tree,
            ledger="prime",
            limits=limits,
            replace=False,
        )
    sha = tree.sha[:8] + ("_owned" if args.mode == "owned" else "")
    outcomes = {}
    for suffix, instrument in (("a", "full"), ("b", "full"), ("min", "minimal")):
        label = f"{args.scenario}_{sha}_{suffix}"
        report = await run(
            bench,
            seed_db=seed_db,
            tree=tree,
            label=label,
            now=None,
            instrument=instrument,
            capture_sql=args.capture_sql and suffix == "a",
            limits=limits,
            keep=False,
            mode=args.mode,
        )
        outcomes[label] = report["outcome"]
    a, b = (args.out_dir / f"{args.scenario}_{sha}_{s}.snapshot.json.gz" for s in ("a", "b"))
    if set(outcomes.values()) != {"ok"}:
        bench.say(f"not comparing: outcomes {outcomes}")
        return 3
    return _compare(a, b, args.out_dir / f"{args.scenario}_{sha}.compare.json")


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and run a subcommand; safety refusals exit with status 2."""
    args = _parser().parse_args(argv)
    try:
        return asyncio.run(_main(args))
    except BenchSafetyError as exc:
        print(f"[badge-bench] refused: {exc}")
        return 2
