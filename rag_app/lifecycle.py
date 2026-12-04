"""同一数据目录共享的进程内门禁：普通操作可并行，删除/重建在空闲时独占。"""
import asyncio
from contextlib import contextmanager
import threading
import weakref

from starlette.responses import JSONResponse


class DocumentBusy(Exception):
    pass


class LifecycleGate:
    def __init__(self):
        self._lock = threading.Lock()
        self._active = 0
        self._exclusive_active = False

    def enter(self):
        with self._lock:
            if self._exclusive_active:
                raise DocumentBusy
            self._active += 1

    def leave(self):
        with self._lock:
            self._active -= 1

    @contextmanager
    def operation(self):
        self.enter()
        try:
            yield
        finally:
            self.leave()

    @contextmanager
    def exclusive(self):
        """有活动操作时立即拒绝；不等待排空，不排队重试。"""
        with self._lock:
            if self._exclusive_active or self._active:
                raise DocumentBusy
            self._exclusive_active = True
        try:
            yield
        finally:
            with self._lock:
                self._exclusive_active = False


class ReadTimeout(TimeoutError):
    """The read was submitted, but waiting for it timed out."""


async def read_before_deadline(store, operation, deadline, *, on_late_error=None):
    """提交前占用门禁，线程结束时释放。取消或超时都只停止等待。"""
    store.gate.enter()

    def read():
        try:
            return operation()
        finally:
            store.gate.leave()

    try:
        future = asyncio.get_running_loop().run_in_executor(None, read)
    except BaseException:
        # 提交失败时线程还没有接手门禁。
        store.gate.leave()
        raise

    def discard_late_result(done):
        if not done.cancelled():
            error = done.exception()
            if error is not None and on_late_error is not None:
                on_late_error(error)

    try:
        async with asyncio.timeout_at(deadline):
            return await asyncio.shield(future)
    except asyncio.CancelledError:
        future.add_done_callback(discard_late_result)
        raise
    except TimeoutError:
        future.add_done_callback(discard_late_result)
        raise ReadTimeout from None


_gates = weakref.WeakValueDictionary()
_registry_lock = threading.Lock()


def gate_for(root):
    key = str(root.resolve())
    with _registry_lock:
        gate = _gates.get(key)
        if gate is None:
            gate = LifecycleGate()
            _gates[key] = gate
        return gate


class DocumentOperationsMiddleware:
    """Keep the fence until file/JSON responses have finished producing bodies.

    It is inside the existing local request protection. The trace middleware
    may archive later; its separate tombstone check prevents resurrection.
    """
    def __init__(self, app, gate):
        self.app, self.gate = app, gate

    async def __call__(self, scope, receive, send):
        path = scope.get('path', '')
        tracked = (path in ('/documents', '/library') or path.startswith(('/documents/', '/library/'))
                   or path in ('/search', '/ask', '/compare', '/retrieval/status', '/retrieval/index', '/conversations')
                   or path.startswith('/conversations/') or path.startswith('/query-traces/'))
        method = scope.get('method')
        is_document_delete = (
            method == 'DELETE'
            and len(path.strip('/').split('/')) == 2
            and path.startswith('/documents/')
        )
        is_index_build = method == 'POST' and (
            path == '/retrieval/index'
            or (path.startswith('/documents/') and path.endswith('/index'))
        )
        # 这些入口自行取得独占权；先计入普通操作会使它们被自己拦住。
        exclusive_write = is_document_delete or is_index_build
        if scope['type'] != 'http' or not tracked or exclusive_write:
            return await self.app(scope, receive, send)
        try:
            self.gate.enter()
        except DocumentBusy:
            response = JSONResponse({'document_id': None, 'status': 'failed', 'error': {
                'code': 'DOCUMENT_BUSY', 'message': '文档删除或索引正在进行，请稍后手动重试。'}}, status_code=409)
            return await response(scope, receive, send)
        try:
            await self.app(scope, receive, send)
        finally:
            self.gate.leave()
