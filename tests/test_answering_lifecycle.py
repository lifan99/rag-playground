"""问答取消/线程提交边界；只用临时库和受控线程，不发送模型请求。"""
import asyncio
from copy import deepcopy
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

from rag_app.answering import answer_question
from rag_app.documents.records import Store
from rag_app.lifecycle import DocumentBusy
from rag_app.model_session import ModelSessionStore
from rag_app.tracing import QueryTrace


class AnsweringLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='rag-answering-lifecycle-')
        self.addCleanup(self.temporary.cleanup)
        self.store = Store(Path(self.temporary.name))
        self.trace = QueryTrace('/ask')
        self.trace.bind('synthetic question', None)
        self.sessions = ModelSessionStore()
        self.model = AsyncMock()

    async def answer(self):
        return await answer_question(
            'synthetic question', None, mode='lexical', store=self.store, encoder=None,
            trace=self.trace, sessions=self.sessions, session_id=None, expected_revision=None,
            model_client=self.model, generation_enabled=True,
        )

    async def test_followup_prioritizes_current_lexical_terms_and_preserves_dense_input(self):
        from langchain_core.messages import AIMessage, HumanMessage
        for strategy,mode,priority in [('fixed','lexical','new topic'),('fixed_retry','hybrid','new topic'),
            ('fixed','dense',None),('fixed_retry','dense',None),('agent','lexical','new topic'),
            ('agent','hybrid','new topic'),('agent','dense',None),('tools','lexical',None)]:
            captured=[]
            def read(store,question,ids,**kwargs):
                captured.append((question,kwargs.get('priority_question')))
                return {'outcome':'insufficient_evidence','answer':'No evidence','citations':[],'follow_up_questions':[]}
            with patch('rag_app.answering.search_documents',side_effect=read):
                for question in ('new topic', 'what about its cost?'):
                    await answer_question(question,None,mode=mode,store=self.store,encoder=None,
                        trace=self.trace,sessions=self.sessions,session_id=None,expected_revision=None,
                        model_client=self.model,generation_enabled=True,generation_strategy=strategy,
                        conversation_messages=[HumanMessage(content='old topic'), AIMessage(content='old reply')])
            independent = ('new topic', None) if strategy in ('fixed', 'agent') else ('old topic\nnew topic',priority)
            self.assertEqual(captured, [independent, ('old topic\nwhat about its cost?', 'what about its cost?' if priority else None)])
        self.model.call.assert_not_called()

    async def test_external_cancel_keeps_worker_fence_and_discards_late_trace(self):
        entered = threading.Event()
        release = threading.Event()
        late_error = RuntimeError('Authorization: Bearer synthetic-private-marker')

        def delayed_read(*args, trace, **kwargs):
            entered.set()
            if not release.wait(3):
                raise AssertionError('Test failed to release worker')
            trace['late_marker'] = 'worker-only mutation'
            raise late_error

        before = deepcopy(self.trace.record)
        with patch('rag_app.answering.search_documents', side_effect=delayed_read), \
             self.assertLogs('rag_app.answering', level='ERROR') as logs:
            task = asyncio.create_task(self.answer())
            try:
                async with asyncio.timeout(1):
                    while not entered.is_set():
                        await asyncio.sleep(0)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                with self.assertRaises(DocumentBusy):
                    with self.store.gate.exclusive():
                        pass
                self.assertEqual(self.trace.record, before)
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                async with asyncio.timeout(1):
                    while not logs.records:
                        await asyncio.sleep(0)
            self.assertEqual(len(logs.records), 1)
            self.assertEqual(logs.records[0].getMessage(),
                             f'operation=late_retrieval trace_id={self.trace.ident} exception_type=RuntimeError')
            self.assertNotIn('document_id=', logs.output[0])
            self.assertNotIn('Authorization', logs.output[0])
            self.assertNotIn('synthetic-private-marker', logs.output[0])
            self.assertIsNone(logs.records[0].exc_info)
        with self.store.gate.exclusive():
            pass
        self.assertEqual(self.trace.record, before)
        self.model.call.assert_not_called()

    async def test_executor_submission_failure_releases_gate_and_propagates(self):
        failure = RuntimeError('synthetic executor submission failure')
        before = deepcopy(self.trace.record)
        loop = asyncio.get_running_loop()
        with patch.object(loop, 'run_in_executor', side_effect=failure):
            with self.assertRaises(RuntimeError) as raised:
                await self.answer()
        self.assertIs(raised.exception, failure)
        with self.store.gate.exclusive():
            pass
        self.assertEqual(self.trace.record, before)
        self.model.call.assert_not_called()


if __name__ == '__main__':
    unittest.main()
