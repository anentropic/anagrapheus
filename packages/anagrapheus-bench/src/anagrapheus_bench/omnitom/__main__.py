r"""
``python -m anagrapheus_bench.omnitom``: fetch the data, run an arm, report, replay.

    python -m anagrapheus_bench.omnitom prepare
    python -m anagrapheus_bench.omnitom run bench-runs/omnitom-pilot-b-luna --arm B \\
        --model openrouter:openai/gpt-6-luna --split dev --per-category 4 --batch
    python -m anagrapheus_bench.omnitom report bench-runs/omnitom-pilot-*
    python -m anagrapheus_bench.omnitom replay bench-runs/omnitom-pilot-b-luna
    python -m anagrapheus_bench.omnitom rescore bench-runs/omnitom-dev-B-flash \\
        bench-runs/omnitom-dev-B-flash-r2
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import cast

from anagrapheus_bench.batch import BatchAPIError
from anagrapheus_bench.omnitom.data import DIMENSIONS, download, load
from anagrapheus_bench.omnitom.run import (
    OmniConfig,
    load_config,
    load_results,
    replay_run,
    rescore_run,
    run,
)
from anagrapheus_bench.omnitom.score import summarize
from anagrapheus_bench.prices import fetch_route_prices

_DATA = Path("bench-data/omnitom")


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    args = _parser().parse_args(argv)
    os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    data = Path(cast("str", args.data))
    command = cast("str", args.command)
    if command == "prepare":
        print(f"stories in {download(data)}")
        return 0
    stories = load(download(data))
    if command == "run":
        out = Path(cast("str", args.out))
        config = _config(args, out)
        try:
            asyncio.run(run(config, stories, out, concurrency=cast("int", args.concurrency)))
        except BatchAPIError as error:
            print(f"run stopped: {error}", file=sys.stderr)
            return 2
        _report([out])
        return 0
    if command == "report":
        _report([Path(p) for p in cast("list[str]", args.outs)])
        return 0
    if command == "rescore":
        dest = Path(cast("str", args.dest))
        asyncio.run(rescore_run(stories, Path(cast("str", args.src)), dest))
        _report([Path(cast("str", args.src)), dest])
        return 0
    out = Path(cast("str", args.out))
    count, differ = asyncio.run(replay_run(stories, out))
    print(f"replayed {count} stories offline; {len(differ)} differ {differ or ''}")
    return 1 if differ else 0


def _config(args: argparse.Namespace, out: Path) -> OmniConfig:
    path = out / "config.json"
    if path.exists():
        return load_config(out)
    model = cast("str", args.model)
    batch = cast("bool", args.batch)
    settings = json.loads(args.settings) if args.settings else None
    config = OmniConfig.new(
        arm=args.arm,
        model=model,
        split=args.split,
        per_category=args.per_category,
        settings=settings,
        prices=fetch_route_prices([model], batch=batch, settings=settings),
        batch=batch,
    )
    out.mkdir(parents=True, exist_ok=True)
    path.write_text(config.model_dump_json(indent=1))
    return config


def _report(outs: list[Path]) -> None:
    columns = [*DIMENSIONS, "overall"]
    header = "| run | arm | model | stories | " + " | ".join(columns) + " | $ |"
    print(header)
    print("|" + "---|" * (len(columns) + 5))
    for out in outs:
        config = load_config(out)
        results = load_results(out)
        table = summarize([r.score for r in results])
        cost = sum(r.usage.cost_usd for r in results)
        cells = " | ".join(f"{table.get(c, 0.0):.1f}" for c in columns)
        model = config.model.removeprefix("openrouter:")
        print(f"| {out.name} | {config.arm} | {model} | {len(results)} | {cells} | {cost:.4f} |")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m anagrapheus_bench.omnitom")
    parser.add_argument("--data", default=str(_DATA), help=f"default: {_DATA}")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare", help="download the release")
    r = commands.add_parser("run", help="label a split's stories with one arm")
    r.add_argument("out")
    r.add_argument("--arm", choices=["A", "B", "C", "H"], required=True)
    r.add_argument("--model", required=True, help="e.g. openrouter:openai/gpt-6-luna")
    r.add_argument("--split", choices=["dev", "test", "all"], default="dev")
    r.add_argument("--per-category", type=int, help="only this many stories per category")
    r.add_argument("--settings", help="model settings as JSON, e.g. '{\"max_tokens\": 8000}'")
    r.add_argument("--batch", action="store_true", help="through OpenRouter's Batch API")
    r.add_argument("--concurrency", type=int, default=8)
    s = commands.add_parser("report", help="the story-macro table for runs")
    s.add_argument("outs", nargs="+")
    e = commands.add_parser("rescore", help="label a run again from its logs, into a new run")
    e.add_argument("src")
    e.add_argument("dest")
    y = commands.add_parser("replay", help="re-run a run offline from its logs and compare")
    y.add_argument("out")
    return parser


if __name__ == "__main__":
    sys.exit(main())
