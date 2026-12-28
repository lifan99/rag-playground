"""Committed local conversations, using the official async SQLite saver.

This is history persistence, not execution resumption. There is one replaceable
checkpoint per conversation; no model tasks, credentials or intermediate graph
state are saved. A failed request never leaves a half tool exchange in history.
"""
from contextlib import asynccontextmanager
from copy import deepcopy
import json
from hashlib import sha256
import re
import time
from uuid import UUID, uuid4

import aiosqlite
from anyio import to_thread
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from .errors import ServiceError

COOKIE = 'rag_conversation_owner'
MAX_TURNS = 40
MAX_CONVERSATIONS = 50
MAX_HISTORY_BYTES = 6000
DEFERRED_SOURCE_ERRORS = {'DOCUMENT_BUSY', 'DOCUMENT_NOT_PARSED', 'SOURCE_UNIT_UNAVAILABLE'}
AGENT_FIELDS = ('mode', 'framework', 'model_rounds', 'tool_calls', 'max_model_rounds', 'max_tool_calls', 'actions', 'stop_reason')


def ident(value):
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise ServiceError(422, 'INVALID_REQUEST', '对话 ID 无效。') from None


def context_messages(turns, *, include_gaps=False):
    """Whole successful user/assistant pairs, newest four and at most 6 KiB.

No source quotes, tool calls, failed output or stale citations enter history.
The actual HTTP client's complete request budget remains authoritative.
"""
    pairs, used = [], 0
    for turn in reversed(turns):
        result = turn.get('result')
        if turn['status'] != 'completed' or not result:
            continue
        outcome = result['outcome']
        if include_gaps and outcome == 'insufficient_evidence':
            answer = '上轮没有足够的资料。'
        elif include_gaps and outcome == 'out_of_scope':
            # A follow-up may ask for general information after a refusal.
            # Keep the user's subject without turning the notice into evidence.
            answer = '上轮请求超出服务范围，未给出结论。'
        elif outcome in ('answered', 'partial', 'needs_clarification'):
            # Strip old citation numbers. Only this turn's evidence can be cited.
            answer = re.sub(r'\[\d+\]', '', '\n'.join([result['answer'], *result.get('follow_up_questions', [])]))
        else:
            continue
        question = turn['question']
        size = len((question + answer).encode('utf-8'))
        if used + size > MAX_HISTORY_BYTES or len(pairs) == 4:
            break
        # A terse reply can resolve an earlier clarification without repeating
        # the subject. Keep the status local, outside the model's message text.
        pairs.insert(0, [HumanMessage(content=question),
                         AIMessage(content=answer, response_metadata={'outcome': result['outcome']})])
        used += size
    return [message for pair in pairs for message in pair]


class Conversations:
    def __init__(self, root, store):
        self.path = root / 'conversations.sqlite3'
        self.store = store
        self.saver = None
        self.busy = set()
        self.deferred_verification = set()

    @asynccontextmanager
    async def open(self):
        if self.path.is_symlink():
            raise RuntimeError('Conversation database must not be a symlink.')
        async with aiosqlite.connect(self.path) as connection:
            # Persist primitives only. Never deserialize arbitrary Python objects.
            self.saver = AsyncSqliteSaver(connection, serde=JsonPlusSerializer(allowed_msgpack_modules=[]))
            await self.saver.setup()
            try:
                # Startup may have completed a previously accepted document
                # deletion. Reconcile saved history before accepting requests.
                updates = []
                self.deferred_verification.clear()
                async for item in self.saver.alist(None):
                    record = deepcopy(item.checkpoint['channel_values']['conversation'])
                    owner = item.config['configurable']['thread_id'].split(':')[0]
                    try:
                        changed = await to_thread.run_sync(self.invalidate_sources, record)
                    except ServiceError as exc:
                        if exc.code not in DEFERRED_SOURCE_ERRORS:
                            raise
                        self.deferred_verification.add((owner, record['id']))
                        continue
                    if changed:
                        updates.append((owner, record))
                for owner, record in updates:
                    await self.save(owner, record)
                yield self
            finally:
                self.saver = None

    def config(self, owner, conversation_id):
        return {'configurable': {'thread_id': ident(owner) + ':' + ident(conversation_id), 'checkpoint_ns': ''}}

    async def save(self, owner, record):
        # 同一会话覆盖同一个检查点，避免旧快照继续保留已失效的来源内容。
        checkpoint = empty_checkpoint()
        checkpoint['id'] = record['id']
        checkpoint['channel_values'] = {'conversation': record}
        checkpoint['channel_versions'] = {'conversation': 1}
        encoded = json.dumps(record, ensure_ascii=False)
        if len(encoded.encode('utf-8')) > 1024 * 1024:
            raise ServiceError(413, 'CONVERSATION_LIMIT', '本地对话已满，请新建对话。')
        await self.saver.aput(self.config(owner, record['id']), checkpoint, {'source': 'update', 'step': 0, 'parents': {}}, {'conversation': 1})

    async def list(self, owner):
        owner = ident(owner)
        prefix = owner + ':'
        records = []
        async for item in self.saver.alist(None):
            if item.config['configurable']['thread_id'].startswith(prefix):
                record = item.checkpoint['channel_values']['conversation']
                # A title can quote a source. Recheck its content when the owner opens the chat.
                title = '来源待核验' if (owner, record['id']) in self.deferred_verification else record['title']
                records.append({'id': record['id'], 'title': title, 'updated': record['updated'], 'turn_count': len(record['turns'])})
        return sorted(records, key=lambda item: item['updated'], reverse=True)

    async def create(self, owner, settings):
        if len(await self.list(owner)) >= MAX_CONVERSATIONS:
            raise ServiceError(413, 'CONVERSATION_LIMIT', '最多保存 50 个本地对话，请先删除不需要的对话。')
        record = {'id': str(uuid4()), 'title': '新对话', 'updated': time.time(), 'settings': settings, 'turns': []}
        await self.save(owner, record)
        return record

    def invalidate_sources(self, record):
        # 不只检查文档还在不在：版本、页文本和实际引文任一失配，整轮旧内容都必须失效。
        changed = False
        for turn in record['turns']:
            result = turn.get('result')
            if not result:
                continue
            try:
                valid = self._sources_match(turn)
            except ServiceError as exc:
                if exc.code not in ('DOCUMENT_NOT_FOUND', 'DOCUMENT_DELETED', 'PAGE_NOT_FOUND'):
                    raise
                valid = False
            if not valid:
                turn.pop('source_anchor', None)
                turn.update(status='source_invalid', question='（关联来源已失效，历史内容已清理）', result=None, sources=[])
                changed = True
        if changed:
            record['title'] = '来源已失效的对话'
        return changed

    def _sources_match(self, turn):
        sources = turn.get('sources', [])
        for proof in sources:
            if self.source_identity(proof['document_id'], proof['page_number']) != proof:
                return False
        for citation in turn['result'].get('citations', []):
            page = self.store.page(citation['document_id'], citation['page_number'])
            proof = self.source_identity(citation['document_id'], citation['page_number'], page['text'])
            start, end = citation.get('start_offset'), citation.get('end_offset')
            if start is not None or end is not None:
                if not (type(start) is int and type(end) is int and 0 <= start < end <= len(page['text'])
                        and page['text'][start:end] == citation['quote']):
                    return False
            if (citation['quote'] not in page['text'] or
                    citation['document_version'] != page['document']['provenance']['document_version'] or
                    proof not in sources):
                return False
        return True

    @staticmethod
    def find_citation(record, turn_id, citation_id):
        for turn in record['turns']:
            if turn['id'] == turn_id and turn['status'] == 'completed' and turn.get('result'):
                return next((c for c in turn['result'].get('citations', []) if c['citation_id'] == citation_id), None)
        return None

    def source_identity(self, document_id, page_number, text=None):
        if text is None:
            text = self.store.page(document_id, page_number)['text']
        with self.store.connection() as connection:
            row = connection.execute('SELECT revision_id FROM document_evidence WHERE document_id=?', (document_id,)).fetchone()
        return {'document_id': document_id, 'page_number': page_number,
                'revision_id': row[0] if row else None, 'page_sha256': sha256(text.encode('utf-8')).hexdigest()}

    @asynccontextmanager
    async def claim(self, owner, conversation_id):
        key = self.config(owner, conversation_id)['configurable']['thread_id']
        if key in self.busy:
            raise ServiceError(409, 'CONVERSATION_BUSY', '当前对话仍在处理，请等待或停止后再操作。')
        self.busy.add(key)
        try:
            yield
        finally:
            self.busy.discard(key)

    async def _checkpoint(self, owner, conversation_id):
        item = await self.saver.aget_tuple(self.config(owner, conversation_id))
        if item is None:
            raise ServiceError(404, 'CONVERSATION_NOT_FOUND', '对话不存在或不属于当前浏览器。')
        return item

    async def _get(self, owner, conversation_id):
        item = await self._checkpoint(owner, conversation_id)
        record = deepcopy(item.checkpoint['channel_values']['conversation'])
        try:
            changed = await to_thread.run_sync(self.invalidate_sources, record)
        except ServiceError as exc:
            if exc.code in DEFERRED_SOURCE_ERRORS:
                self.deferred_verification.add((ident(owner), record['id']))
            raise
        if changed:
            await self.save(owner, record)
        self.deferred_verification.discard((ident(owner), record['id']))
        return record

    async def get(self, owner, conversation_id):
        async with self.claim(owner, conversation_id):
            return await self._get(owner, conversation_id)

    @asynccontextmanager
    async def turn(self, owner, conversation_id, settings, *, inherit_mode=False):
        async with self.claim(owner, conversation_id):
            record = await self._get(owner, conversation_id)
            # 历史只在固定范围和模式下续接，切换设置必须新建会话，不能沿用旧问答背景。
            if inherit_mode:
                settings = {**settings, 'retrieval_mode': record['settings']['retrieval_mode']}
            if record['settings'] != settings:
                raise ServiceError(409, 'CONVERSATION_SCOPE_CHANGED', '文档范围或模式已变化，请新建对话。')
            if len(record['turns']) >= MAX_TURNS:
                raise ServiceError(413, 'CONVERSATION_LIMIT', '本对话已达 40 轮，请新建对话。')
            yield record

    @asynccontextmanager
    async def record_failure(self, owner, record, question):
        """只记录已开始作答的历史轮次；校验锚点和保存成功结果在此边界之外。"""
        if record is None:
            yield
            return
        try:
            yield
        except ServiceError as error:
            await self.append(owner, record, question, error_code=error.code, agent=getattr(error, 'agent_state', None))
            raise
        except Exception:
            await self.append(owner, record, question, error_code='INTERNAL_ERROR')
            raise

    async def append(self, owner, record, question, result=None, error_code=None, agent=None, source_refs=(), source_anchor=None):
        safe_result = None
        if result is not None:
            safe_result = {key: deepcopy(result[key]) for key in ('outcome', 'answer', 'citations', 'follow_up_questions', 'notice') if key in result}
            agent = result.get('generation', {}).get('agent')
        # 新响应和旧历史字段使用同一份允许保存的摘要；实际查询串只在本次响应里。
        agent_summary = {key: deepcopy(agent[key]) for key in AGENT_FIELDS if key in agent} if agent else None
        if safe_result is not None and agent_summary is not None:
            safe_result['generation'] = {'agent': agent_summary}
        if safe_result is not None and result.get('generation', {}).get('retry'):
            safe_result.setdefault('generation', {})['retry'] = {key: deepcopy(result['generation']['retry'][key])
                for key in ('performed', 'model_requests', 'stop_reason') if key in result['generation']['retry']}
        sources = []
        # 模型看过但没有引用的证据也影响本轮结果；来源失效时同样要撤下这段历史。
        refs = [*(safe_result or {}).get('citations', []), *source_refs]
        for document, page in dict.fromkeys((ref['document_id'], ref['page_number']) for ref in refs):
            sources.append(await to_thread.run_sync(self.source_identity, document, page))
        turn = {'id': str(uuid4()), 'question': question, 'status': 'completed' if result else 'failed',
                'result': safe_result, 'error_code': error_code, 'created': time.time(), 'sources': sources,
                'agent': agent_summary}
        if source_anchor is not None:
            turn['source_anchor'] = source_anchor
        record['turns'].append(turn)
        if len(record['turns']) == 1:
            record['title'] = question[:60]
        record['updated'] = time.time()
        await self.save(owner, record)

    async def delete(self, owner, conversation_id):
        async with self.claim(owner, conversation_id):
            await self._checkpoint(owner, conversation_id)
            await self.saver.adelete_thread(self.config(owner, conversation_id)['configurable']['thread_id'])
            self.deferred_verification.discard((ident(owner), ident(conversation_id)))

    async def purge_document(self, document_id):
        updates = []
        async for item in self.saver.alist(None):
            record = deepcopy(item.checkpoint['channel_values']['conversation'])
            affected = False
            for turn in record['turns']:
                refs = [*(turn.get('result') or {}).get('citations', []), *turn.get('sources', [])]
                if any(c['document_id'] == document_id for c in refs):
                    turn.pop('source_anchor', None)
                    turn.update(status='source_invalid', question='（关联来源已删除，历史内容已清理）', result=None, sources=[])
                    affected = True
            if affected:
                record['title'] = '来源已删除的对话'
                updates.append((item.config['configurable']['thread_id'].split(':')[0], record))
        for owner, record in updates:
            await self.save(owner, record)
