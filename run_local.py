"""Run one local-only process; no reload worker can disturb ingestion recovery."""
import argparse
import fcntl
from pathlib import Path
import threading
import uvicorn

from rag_app.api import create_app
from rag_app.config import validate_model_proxy
from rag_app.worker_lease import WorkerLockLease


def _default_write_lease_factory(lock_file):
    """Borrow the launcher's flock only on its owning event-loop thread."""
    owner_thread = threading.get_ident()

    def acquire():
        if threading.get_ident() != owner_thread:
            raise RuntimeError('Default write leases must be acquired on the owner thread')
        # The concrete file stays open until uvicorn.run returns on this same
        # thread. Each submitted write closes only its duplicate after finishing.
        return WorkerLockLease.duplicate(lock_file.fileno())

    return acquire


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--embedding-model-dir", type=Path, help="Verified local BGE model directory; optional, never downloads")
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parent / "data")
    parser.add_argument('--model-proxy', default=None,
                        help='Optional local HTTP proxy for model requests, e.g. http://127.0.0.1:7897; default: direct')
    parser.add_argument('--background-jobs', action='store_true',
                        help='Enable one in-process worker for HTTP indexing jobs; offline CLI jobs stay queued')
    parser.add_argument('--durable-imports', action='store_true',
                        help='Persist parsed-upload indexing intent; requires --background-jobs')
    args = parser.parse_args()
    try:
        args.model_proxy = validate_model_proxy(args.model_proxy)
    except ValueError as error:
        parser.error(str(error))
    if args.durable_imports and not args.background_jobs:
        parser.error('--durable-imports requires --background-jobs')
    if args.background_jobs:
        # This mode acquires the same lock inside lifespan, before initialization,
        # and retains it until its actual worker thread has stopped.
        uvicorn.run(create_app(args.data_dir, embedding_model_dir=args.embedding_model_dir, model_proxy=args.model_proxy,
                              background_jobs=True,
                              durable_imports=args.durable_imports),
                    host='127.0.0.1', port=args.port, access_log=False)
        raise SystemExit(0)
    args.data_dir.mkdir(parents=True, exist_ok=True)
    with (args.data_dir / ".local-service.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("该数据目录已有本地服务在使用，请使用现有服务或不同的测试目录。")
        uvicorn.run(create_app(args.data_dir, embedding_model_dir=args.embedding_model_dir, model_proxy=args.model_proxy,
                              write_lease_factory=_default_write_lease_factory(lock)),
                    host="127.0.0.1", port=args.port, access_log=False)
