import logging
import sqlite3
import sys

import uvicorn

from .http import LOOPBACK, create_app, from_environment, storage_environment
from .schedule import Scheduler, policy_environment
from .store import ArchiveView


def main():
    if sys.argv[1:] in (['review-refresh'], ['review-tick']):
        try:
            root, _, denials = storage_environment()
            tick = sys.argv[1] == 'review-tick'
            schedule = Scheduler(ArchiveView(root, denials), policy_environment() if tick else None)
            result = schedule.tick() if tick else schedule.refresh()
        except (ValueError, OSError, sqlite3.Error, OverflowError, RecursionError):
            print('review=error', file=sys.stderr)
            return 2
        print(f'review={result}')
        return 0
    if sys.argv[1:]:
        print('Usage: python -m memory_mcp [review-refresh|review-tick]', file=sys.stderr)
        return 2
    # Raw requests, SDK validation exceptions, and storage paths are not logs.
    logging.getLogger('mcp.server').setLevel(logging.CRITICAL)
    try:
        store, token, port, admin, policy = from_environment()
    except (ValueError, OSError, sqlite3.Error):
        print('Startup failed: check memory service and schedule environment settings.',
              file=sys.stderr)
        return 2
    uvicorn.run(create_app(store, token, port, admin=admin, policy=policy), host=LOOPBACK, port=port, http='h11', ws='none',
                access_log=False, proxy_headers=False, limit_concurrency=32, timeout_keep_alive=5)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
