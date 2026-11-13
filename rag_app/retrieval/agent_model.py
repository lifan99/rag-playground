"""LangChain model interface over the project's bounded HTTP client.

Only the supplied async operation knows the short-lived credential. It is not
a model field, identifying parameter, checkpoint value or callback payload.
"""
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import PrivateAttr


class BoundedChatModel(BaseChatModel):
    _operation = PrivateAttr()

    def __init__(self, operation):
        super().__init__(cache=False, callbacks=[])
        self._operation = operation

    @property
    def _llm_type(self):
        return 'local-bounded-http'

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        # create_agent owns routing. The operation owns the fixed allowed schema
        # and per-round choice, so model-supplied kwargs cannot widen either.
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise NotImplementedError('Use the asynchronous agent entry point.')

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        message = await self._operation(messages)
        return ChatResult(generations=[ChatGeneration(message=message)])
