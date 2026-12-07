"""Measure ``report insights`` on a dense synthetic store (G1L-908).

Seeds a store spread over one year, then runs the calculation in a fresh
process and prints its duration, peak resident memory, and peak Python heap:

    uv run python tests/benchmark_insights.py --database .agent-tmp/bench.sqlite
    uv run python tests/benchmark_insights.py --database postgresql+psycopg://...

"""

from __future__ import annotations

import argparse
import json
import resource
import subprocess
import sys
import time
import tracemalloc
from pathlib import Path

from sqlalchemy.engine import Engine

sys.path.insert(0, str(Path(__file__).parent))


def _engine(database: str) -> Engine:
    from cli_consumption.storage import create_database_engine

    if "://" in database:
        return create_database_engine(database)
    return create_database_engine(Path(database))


def _measure(database: str) -> dict[str, float]:
    from cli_consumption.insights_report import InsightsQuery, aggregate_insights

    engine = _engine(database)
    tracemalloc.start()
    began = time.perf_counter()
    aggregate_insights(engine, InsightsQuery())
    seconds = time.perf_counter() - began
    heap = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    engine.dispose()
    return {
        "seconds": round(seconds, 2),
        "max_rss_mib": round(
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1
        ),
        "python_heap_peak_mib": round(heap / 2**20, 1),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", required=True)
    parser.add_argument("--conversations", type=int, default=2_200)
    parser.add_argument("--records-per-conversation", type=int, default=140)
    parser.add_argument("--measure", action="store_true")
    parser.add_argument("--skip-seed", action="store_true")
    arguments = parser.parse_args()
    if arguments.measure:
        print(json.dumps(_measure(arguments.database)))
        return
    if not arguments.skip_seed:
        from insights_random import seed_dense_database

        engine = _engine(arguments.database)
        records = seed_dense_database(
            engine,
            conversations=arguments.conversations,
            records_per_conversation=arguments.records_per_conversation,
        )
        engine.dispose()
        print(json.dumps({"records": records}))
    result = subprocess.run(  # noqa: S603 - fixed arguments, this interpreter
        [sys.executable, __file__, "--database", arguments.database, "--measure"],
        check=True,
        capture_output=True,
        text=True,
    )
    print(json.dumps({"mode": "sql", **json.loads(result.stdout)}))


if __name__ == "__main__":
    main()
