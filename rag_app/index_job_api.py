"""HTTP operations on one workbench index job."""
from uuid import UUID

from fastapi import FastAPI
from starlette.concurrency import run_in_threadpool

from .documents.records import document_id
from .errors import ServiceError
from .jobs import JobConflict
from .schemas import EmptyBody, EnqueueIndex


def require_job_queue(worker):
    if worker is None:
        raise ServiceError(503, 'JOBS_DISABLED', '持久后台索引未启用；当前可使用同步索引。')
    return worker.queue


def register_index_job_routes(app: FastAPI, *, store, worker, run_owned):
    @app.post('/documents/{ident}/index-jobs', status_code=202)
    async def enqueue_index(ident: str, body: EnqueueIndex):
        queue = require_job_queue(worker)
        ident = document_id(ident)
        try:
            # 原回执在来源删除、worker 失败或停止接受写入后仍可读取。
            receipt = await run_in_threadpool(queue.replay_http, ident, body.request_id)
            if receipt is not None:
                return receipt
            check_worker_health()
            return await run_owned(enqueue_new_job, ident, body.request_id)
        except JobConflict:
            raise ServiceError(409, 'JOB_CONFLICT', '此请求 ID 已用于其他任务参数。', ident) from None

    def enqueue_new_job(ident, request_id):
        document = store.get(ident, include_text=False)
        if document['status'] != 'parsed':
            raise ServiceError(409, 'DOCUMENT_NOT_PARSED', '请先完成文档解析。', ident)
        # enqueue 在写事务内复核请求 ID，覆盖两个新请求同时到达的情况。
        job = worker.queue.enqueue([ident], request_id=request_id)
        worker.notify()
        return job

    @app.get('/jobs/{ident}')
    def get_job(ident: str):
        queue = require_job_queue(worker)
        try:
            job_id = UUID(ident).hex
        except (ValueError, TypeError, AttributeError):
            raise ServiceError(422, 'INVALID_REQUEST', '任务 ID 必须是 UUID。') from None
        try:
            job = queue.get(job_id)
        except JobConflict:
            job = None
        if job is None or job['origin'] != 'http':
            raise ServiceError(404, 'JOB_NOT_FOUND', '未找到该后台索引任务。')
        return job

    @app.post('/jobs/{ident}/cancel')
    async def cancel_job(ident: str, body: EmptyBody):
        job = await run_in_threadpool(get_job, ident)
        try:
            return await run_owned(worker.queue.cancel, job['job_id'])
        except JobConflict:
            raise ServiceError(409, 'JOB_CONFLICT', '仅可取消尚未领取的任务。原件将保留。') from None

    @app.post('/jobs/{ident}/retry')
    async def retry_job(ident: str, body: EmptyBody):
        job = await run_in_threadpool(get_job, ident)
        check_worker_health()
        try:
            job = await run_owned(worker.queue.retry, job['job_id'])
        except JobConflict:
            raise ServiceError(409, 'JOB_CONFLICT', '仅可重试未耗尽次数的失败或中断任务。') from None
        worker.notify()
        return job

    def check_worker_health():
        if worker.status()['state'] == 'failed':
            raise ServiceError(503, 'JOB_WORKER_UNAVAILABLE', '后台处理已停止，请重启本地服务后核对任务。')
