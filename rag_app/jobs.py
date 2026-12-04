"""Durable rebuild queue shared by the offline CLI and optional HTTP worker.

Queue control uses a separate SQLite file so queued cancellation is possible
while the worker owns the same process lock as run_local.py and rag_app.cli.
The CLI is bounded; the optional service worker never retries failed work itself.
"""
import argparse
import fcntl
import json
import os
import resource
import sqlite3
import time
from pathlib import Path
from uuid import UUID, uuid4

from .db import connect
from .documents.records import Store, document_id, now
from .errors import ServiceError
from .job_payload import LEXICAL_MODES, matches_http_job, valid_rebuild_payload
from .retrieval.index import rebuild
from .safe_paths import absolute_path, open_directory


class JobConflict(ValueError):
    """The requested transition is not allowed."""


def _decode_payload(value):
    """A damaged persisted row must not roll back its claim and starve the queue."""
    try:
        return json.loads(value)
    except (ValueError, TypeError, RecursionError):
        return None


class JobQueue:
    def __init__(self, root):
        self.root = absolute_path(Path(root))
        self.db = self.root / "jobs.sqlite3"

    def initialize(self):
        fd = open_directory(self.root, create=True)
        os.close(fd)
        with connect(self.db) as c:
            # Serialize schema inspection and migration across service/CLI entry.
            c.execute('BEGIN IMMEDIATE')
            c.execute("""CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                state TEXT NOT NULL CHECK(state IN ('queued','running','succeeded','failed','interrupted','cancelled')),
                payload_json TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
                max_attempts INTEGER NOT NULL CHECK(max_attempts BETWEEN 1 AND 5),
                claim_token TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                error_code TEXT,
                result_json TEXT,
                elapsed_s REAL,
                peak_rss_kib INTEGER,
                origin TEXT NOT NULL DEFAULT 'offline' CHECK(origin IN ('offline','http'))
            )""")
            if 'origin' not in {row['name'] for row in c.execute('PRAGMA table_info(jobs)')}:
                c.execute("ALTER TABLE jobs ADD COLUMN origin TEXT NOT NULL DEFAULT 'offline' CHECK(origin IN ('offline','http'))")
            c.execute("CREATE INDEX IF NOT EXISTS jobs_pending ON jobs(state,created_at,job_id)")
            # Enforce the single-active-job invariant even across queue connections.
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS jobs_one_running ON jobs(state) WHERE state='running'")

    def enqueue(self, document_ids=None, *, lexical=None, max_attempts=3, request_id=None):
        if lexical is not None and lexical not in LEXICAL_MODES:
            raise ValueError("Unknown lexical mode")
        if type(max_attempts) is not int or not 1 <= max_attempts <= 5:
            raise ValueError("max_attempts must be between 1 and 5")
        ids = sorted({document_id(value) for value in document_ids}) if document_ids is not None else None
        if ids == []:
            raise ValueError("Empty document scope")
        ident = UUID(request_id).hex if request_id is not None else uuid4().hex
        origin = 'http' if request_id is not None else 'offline'
        payload = {'version': 2, 'operation': 'rebuild', 'document_ids': ids, 'lexical': lexical or 'active'}
        if origin == 'http' and not matches_http_job(payload, origin, max_attempts):
            raise ValueError('HTTP jobs require one document and the standard lexical policy')
        encoded, timestamp = json.dumps(payload), now()
        with connect(self.db) as c:
            c.execute('BEGIN IMMEDIATE')
            previous = c.execute('SELECT payload_json,max_attempts,origin FROM jobs WHERE job_id=?', (ident,)).fetchone()
            if previous is not None:
                raw = previous['payload_json']
                legacy_encoding = json.dumps(dict(payload, version=1, lexical='tf'))
                if (origin != 'http' or raw not in (encoded, legacy_encoding)
                        or not matches_http_job(_decode_payload(raw), previous['origin'], previous['max_attempts'], ids[0])):
                    raise JobConflict('Request ID already belongs to different task parameters')
            else:
                c.execute("""INSERT INTO jobs(job_id,state,payload_json,max_attempts,created_at,updated_at,origin)
                             VALUES(?,'queued',?,?,?,?,?)""",
                          (ident,encoded,max_attempts,timestamp,timestamp,origin))
        return self.get(ident)

    def replay_http(self, document, request_id):
        """Read an existing HTTP receipt without checking source/worker state.

        None means a new request; conflicting parameters raise JobConflict.
        Replay validates decoded fields; enqueue additionally compares the
        exact serialized v1 or v2 record inside its write transaction.
        """
        document = document_id(document)
        try:
            previous = self.get(UUID(request_id).hex)
        except JobConflict:
            return None
        if not matches_http_job(previous['payload'], previous['origin'], previous['max_attempts'], document):
            raise JobConflict('Request ID already belongs to different task parameters')
        return previous

    def get(self, ident):
        with connect(self.db) as c:
            row = c.execute("SELECT * FROM jobs WHERE job_id=?", (ident,)).fetchone()
        if row is None:
            raise JobConflict("Unknown job")
        result = dict(row)
        # Claims are internal ownership tokens, not part of the user-facing record.
        result.pop("claim_token")
        result["payload"] = _decode_payload(result.pop("payload_json"))
        if result["payload"] is None:
            result["payload_error"] = "JOB_PAYLOAD_INVALID"
        encoded_result = result.pop('result_json')
        decoded_result = _decode_payload(encoded_result) if encoded_result is not None else None
        if encoded_result is not None and not isinstance(decoded_result, dict):
            result['result'] = None
            result['result_error'] = 'JOB_RESULT_INVALID'
        else:
            result['result'] = decoded_result
        return result

    def list(self, *, limit=None, offset=0, origin=None, newest_first=False):
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 100):
            raise ValueError('Invalid job list limit')
        if type(offset) is not int or offset < 0 or origin not in (None, 'offline', 'http'):
            raise ValueError('Invalid job list filter')
        if type(newest_first) is not bool:
            raise ValueError('Invalid job list ordering')
        query, parameters = 'SELECT job_id FROM jobs', []
        if origin is not None:
            query += ' WHERE origin=?'
            parameters.append(origin)
        query += ' ORDER BY created_at DESC,job_id DESC' if newest_first else ' ORDER BY created_at,job_id'
        if limit is not None:
            query += ' LIMIT ? OFFSET ?'
            parameters.extend((limit, offset))
        with connect(self.db) as c:
            ids = [r[0] for r in c.execute(query, parameters)]
        return [self.get(ident) for ident in ids]

    def cancel(self, ident):
        # 只取消尚未领取的任务；运行中的重建不可强行中断，也不能把已提交结果标成取消。
        with connect(self.db) as c:
            changed = c.execute("UPDATE jobs SET state='cancelled',updated_at=? WHERE job_id=? AND state='queued'",
                                (now(),ident)).rowcount
            if changed != 1:
                raise JobConflict("Only queued jobs can be cancelled")
        return self.get(ident)

    def retry(self, ident):
        with connect(self.db) as c:
            changed = c.execute("""UPDATE jobs SET state='queued',claim_token=NULL,updated_at=?,error_code=NULL,
                                   result_json=NULL,elapsed_s=NULL,peak_rss_kib=NULL
                                   WHERE job_id=? AND state IN ('failed','interrupted') AND attempts<max_attempts""",
                                (now(),ident)).rowcount
            if changed != 1:
                raise JobConflict("Only failed/interrupted jobs below the attempt limit can be retried")
        return self.get(ident)

    def _recover(self):
        """Call only while holding the service lock: a prior worker cannot live."""
        # 取得进程锁后才能认定旧 worker 已退出；中断任务保留为 interrupted，等待显式重试。
        with connect(self.db) as c:
            return c.execute("""UPDATE jobs SET state='interrupted',claim_token=NULL,
                                error_code='WORKER_INTERRUPTED',updated_at=? WHERE state='running'""",
                             (now(),)).rowcount

    def _claim(self, *, origin=None):
        if origin not in (None, 'offline', 'http'):
            raise ValueError('Invalid job origin')
        with connect(self.db) as c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("SELECT 1 FROM jobs WHERE state='running'").fetchone():
                return None
            row = c.execute("""SELECT job_id,payload_json,origin,max_attempts FROM jobs
                               WHERE state='queued' AND attempts<max_attempts AND (? IS NULL OR origin=?)
                               ORDER BY created_at,job_id LIMIT 1""", (origin,origin)).fetchone()
            if row is None:
                return None
            token = uuid4().hex
            c.execute("""UPDATE jobs SET state='running',attempts=attempts+1,claim_token=?,updated_at=?
                         WHERE job_id=? AND state='queued'""", (token,now(),row["job_id"]))
            payload = _decode_payload(row["payload_json"])
            if row['origin'] == 'http':
                if matches_http_job(payload, row['origin'], row['max_attempts']):
                    # A v1 HTTP caller never selected TF. Resolve its fixed legacy
                    # marker just like an active-mode v2 job; keep the receipt intact.
                    payload = dict(payload, version=2, lexical='active')
                else:
                    payload = None
            return row["job_id"], token, payload

    def _defer_busy(self, ident, token):
        """Only for rebuild's gate rejection, before any index work has started."""
        # 只有尚未开始索引工作的门禁拒绝才退还次数；执行失败不能走此分支自动重试。
        with connect(self.db) as c:
            changed = c.execute("""UPDATE jobs SET state='queued',attempts=attempts-1,
                                   claim_token=NULL,updated_at=?
                                   WHERE job_id=? AND state='running' AND claim_token=? AND attempts>0""",
                                (now(), ident, token)).rowcount
            if changed != 1:
                raise JobConflict('Job claim is no longer owned')

    def _finish(self, ident, token, *, result=None, error_code=None, elapsed_s=0):
        # 任务 ID 只标识任务，claim_token 才标识本次执行，防止旧 worker 的迟到结果覆盖新执行。
        state = "failed" if error_code else "succeeded"
        with connect(self.db) as c:
            changed = c.execute("""UPDATE jobs SET state=?,result_json=?,error_code=?,claim_token=NULL,
                                   updated_at=?,elapsed_s=?,peak_rss_kib=?
                                   WHERE job_id=? AND state='running' AND claim_token=?""",
                                (state,json.dumps(result) if result is not None else None,error_code,now(),
                                 elapsed_s,resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,ident,token)).rowcount
            if changed != 1:
                raise JobConflict("Job claim is no longer owned")


def _execute(store, payload, preserve_vectors=False):
    if not valid_rebuild_payload(payload):
        raise ServiceError(400, "JOB_PAYLOAD_INVALID", "Invalid persisted job payload.")
    lexical = None if payload['lexical'] == 'active' else payload['lexical']
    return rebuild(store, payload['document_ids'], lexical=lexical, _legacy_scoped_override=payload['version'] == 1,
                   preserve_vectors=preserve_vectors)


def execute_claim(queue, claim, *, initialized_store=None, defer_busy=False):
    """Finish one owned claim; the caller owns the cross-process lock.

    Online callers must reuse their initialized Store. Reinitialization would
    mistake a concurrent upload for an interrupted one and remove its original.
    """
    if defer_busy and initialized_store is None:
        raise ValueError('Busy deferral requires the service-owned initialized Store')
    ident, token, payload = claim
    started = time.monotonic()
    try:
        store = initialized_store
        if store is None:
            store = Store(queue.root)
            store.initialize()
        if queue.get(ident)['origin'] == 'http':
            result = _execute(store, payload, True)
        else:
            result = _execute(store, payload)
    except (ServiceError,sqlite3.Error,OSError,ValueError,RuntimeError,MemoryError) as error:
        if defer_busy and isinstance(error, ServiceError) and error.code == 'DOCUMENT_BUSY':
            queue._defer_busy(ident, token)
            return None
        queue._finish(ident,token,error_code=getattr(error,'code',type(error).__name__),
                      elapsed_s=time.monotonic()-started)
    else:
        queue._finish(ident,token,result=result,elapsed_s=time.monotonic()-started)
    return queue.get(ident)


def work(queue, *, max_jobs=1):
    """Bounded synchronous worker. The process lock covers recovery and all work."""
    if type(max_jobs) is not int or not 1 <= max_jobs <= 100:
        raise ValueError("max_jobs must be between 1 and 100")
    # O_NOFOLLOW also prevents an accidentally redirected lock from giving a
    # false impression of exclusive ownership of this data directory.
    fd = os.open(queue.root / ".local-service.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd,"a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ServiceError(409,"LOCAL_SERVICE_RUNNING","Stop the local service or other worker first.") from None
        recovered = queue._recover()
        completed = []
        for _ in range(max_jobs):
            claim = queue._claim()
            if claim is None:
                break
            completed.append(execute_claim(queue, claim))
        return {"recovered_interrupted":recovered,"jobs":completed}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",type=Path,required=True)
    sub = parser.add_subparsers(dest="operation",required=True)
    enqueue = sub.add_parser("enqueue")
    enqueue.add_argument("--document",action="append")
    enqueue.add_argument("--lexical", choices=LEXICAL_MODES,
                         help="Defaults to the active mode at execution; changing modes requires a full rebuild")
    enqueue.add_argument("--max-attempts",type=int,default=3)
    sub.add_parser("list")
    for name in ("retry","cancel"):
        sub.add_parser(name).add_argument("job_id")
    worker = sub.add_parser("work")
    worker.add_argument("--max-jobs",type=int,default=1)
    args = parser.parse_args(argv)
    try:
        queue = JobQueue(args.root)
        queue.initialize()
        if args.operation == "enqueue":
            result = queue.enqueue(args.document,lexical=args.lexical,max_attempts=args.max_attempts)
        elif args.operation == "list":
            result = queue.list()
        elif args.operation == "work":
            result = work(queue,max_jobs=args.max_jobs)
        else:
            result = getattr(queue,args.operation)(args.job_id)
        print(json.dumps(result,ensure_ascii=False))
        return 1 if args.operation == "work" and any(job["state"] != "succeeded" for job in result["jobs"]) else 0
    except (ServiceError,sqlite3.Error,OSError,ValueError,RuntimeError) as error:
        print(json.dumps({"status":"failed","error_code":getattr(error,"code",type(error).__name__)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
