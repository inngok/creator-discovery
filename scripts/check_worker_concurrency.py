"""Verify the restarted local worker, without printing broker credentials."""
import json
import socket
import time

from app.workers.celery_app import app
from app.core.crawl_concurrency import profile_concurrency, worker_concurrency


def main():
    node = f"crawler@{socket.gethostname()}"
    expected = worker_concurrency()
    for attempt in range(5):
        stats = app.control.inspect(destination=[node], timeout=3).stats() or {}
        pool = stats.get(node, {}).get("pool", {})
        actual = pool.get("max-concurrency")
        if actual is not None:
            print(json.dumps({"worker": node, "pid": stats[node].get("pid"), "worker_slots": actual,
                              "profile_slots_per_process": profile_concurrency()}))
            if actual != expected:
                raise SystemExit("Running worker concurrency does not match the configured value")
            return
        time.sleep(2)
    raise SystemExit("The restarted Celery worker did not respond to inspection")


if __name__ == "__main__":
    main()
