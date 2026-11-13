"""Synthetic parser branch and trace privacy tests; no external requests."""
import copy
import json
import tempfile
import time
import unittest

import httpx
from fastapi.testclient import TestClient

from rag_app.api import create_app
from rag_app.errors import ServiceError
from rag_app.model_session import ModelConfig
from rag_app.retrieval.index import rebuild
from rag_app.retrieval.model_call import ModelClient, _parse_response, safe_response_diagnostic
from tests.fixtures import pdf_bytes
from tests.model_fixture import configure_model

PRIVATE = 'synthetic-private-diagnostic-canary'
CALL = {'id': PRIVATE, 'type': 'function', 'function': {'name': 'search_documents', 'arguments': '{"query":"'+PRIVATE+'"}'}}


def response(content='public answer', finish='stop', calls=None):
    message = {'content': content, 'reasoning_content': PRIVATE}
    if calls is not None:
        message['tool_calls'] = calls
    return {'choices': [{'message': message, 'finish_reason': finish}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 25}}


class ResponseDiagnosticsTests(unittest.TestCase):
    def test_exact_failure_branches_preserve_usage_and_public_errors(self):
        cases = [(b'bad-json-'+PRIVATE.encode(), 'response_json', None, 'GENERATION_INVALID_OUTPUT'),
                 ({'usage': {'prompt_tokens': 100, 'completion_tokens': 25}}, 'openai_choices', True, 'GENERATION_INVALID_OUTPUT'),
                 ({'choices': [{}]}, 'openai_message', False, 'GENERATION_INVALID_OUTPUT'),
                 ({'choices': [{'message': {}}]}, 'openai_content_field', False, 'GENERATION_INVALID_OUTPUT'),
                 ({'choices': [{'message': {'content': PRIVATE}}]}, 'openai_finish_field', False, 'GENERATION_INVALID_OUTPUT'),
                 (response(PRIVATE, PRIVATE), 'response_finish', True, 'GENERATION_INVALID_OUTPUT'),
                 (response(42), 'response_content_type', True, 'GENERATION_INVALID_OUTPUT'),
                 (response(' '), 'response_empty_text', True, 'GENERATION_INVALID_OUTPUT'),
                 (response(PRIVATE, 'length'), 'response_truncated', True, 'GENERATION_TRUNCATED'),
                 (response(PRIVATE, 'content_filter'), 'openai_refusal', True, 'GENERATION_REFUSED'),
                 (response(calls=[CALL]), 'unexpected_tool_calls', True, 'GENERATION_INVALID_OUTPUT')]
        for body, branch, known, code in cases:
            with self.subTest(branch=branch):
                attempt = {}
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                with self.assertRaises(ServiceError) as caught:
                    _parse_response(data, 'openai', attempt=attempt)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(attempt['response_diagnostic']['branch'], branch)
                self.assertEqual(attempt.get('usage'), {'input_tokens':100,'output_tokens':25} if known else None)
                self.assertNotIn(PRIVATE, json.dumps(attempt)+json.dumps(caught.exception.body()))

    def test_native_tool_validation_branches_and_bounded_counts(self):
        cases = [(None, 'tool_count'), ([CALL]*5, 'tool_count'), ([PRIVATE], 'tool_type')]
        for field, value, branch in [('id', PRIVATE+'!', 'tool_identity'), ('function', [], 'tool_identity')]:
            call=copy.deepcopy(CALL);call[field]=value;cases.append(([call],branch))
        for field, value, branch in [('name', PRIVATE+'!', 'tool_name'), ('arguments', {}, 'tool_arguments'),
                                     ('arguments', PRIVATE*300, 'tool_arguments'), ('arguments', '\ud800', 'tool_arguments'),
                                     ('arguments', PRIVATE, 'tool_arguments_json'),
                                     ('arguments', '["'+PRIVATE+'"]', 'tool_arguments_object')]:
            call=copy.deepcopy(CALL);call['function'][field]=value;cases.append(([call],branch))
        for calls, branch in cases:
            with self.subTest(branch=branch):
                attempt={}
                with self.assertRaises(ServiceError) as caught:
                    _parse_response(json.dumps(response(None,'tool_calls',calls)), 'openai', attempt=attempt, allow_tools=True)
                self.assertEqual(caught.exception.code, 'GENERATION_INVALID_OUTPUT')
                self.assertEqual(attempt['response_diagnostic']['branch'],branch)
                self.assertEqual(attempt['usage'],{'input_tokens':100,'output_tokens':25})
                self.assertNotIn(PRIVATE,json.dumps(attempt))
                self.assertLessEqual(attempt['response_diagnostic'].get('tools_count',0),4)
                self.assertLessEqual(attempt['response_diagnostic'].get('arguments_bytes',0),4097)

    def test_success_and_ollama_leave_only_structure(self):
        for body, protocol, tools, branch in [(response(PRIVATE),'openai',False,'response_parsed'),
            (response(None,'tool_calls',[CALL]),'openai',True,'response_parsed'),
            ({'message':{'content':PRIVATE},'done_reason':'stop','done':True},'ollama',False,'response_parsed')]:
            attempt={};_parse_response(json.dumps(body),protocol,attempt=attempt,allow_tools=tools)
            self.assertEqual(attempt['response_diagnostic']['branch'],branch)
            self.assertNotIn(PRIVATE,json.dumps(attempt))
        attempt={}
        with self.assertRaises(ServiceError):
            _parse_response(json.dumps({'message':{'content':PRIVATE},'done_reason':'stop','done':False}),'ollama',attempt=attempt)
        self.assertEqual(attempt['response_diagnostic']['branch'],'ollama_done')

    def test_second_tool_failure_does_not_inherit_first_tool_shape(self):
        attempt={}
        with self.assertRaises(ServiceError):
            _parse_response(json.dumps(response(None,'tool_calls',[CALL,PRIVATE])),
                            'openai',attempt=attempt,allow_tools=True)
        diagnostic=attempt['response_diagnostic']
        self.assertEqual(diagnostic['branch'],'tool_type')
        self.assertEqual(diagnostic['tool_position'],1)
        self.assertEqual(diagnostic['tools_count'],2)
        self.assertEqual(diagnostic['tool_type'],'string')
        for field in ('id_type','function_type','name_type','arguments_type','arguments_bytes','arguments_object_type'):
            self.assertNotIn(field,diagnostic)

    def test_unknown_fields_values_labels_and_unbounded_counts_are_not_exported(self):
        for bad in (PRIVATE, {'branch':PRIVATE,'content_type':PRIVATE,'tools_count':99999,'arguments_bytes':True,
                              'finish_class':PRIVATE,'raw':PRIVATE,'id':PRIVATE,'arguments':PRIVATE},
                    {'branch':['response_json'],'body_type':{},'tool_position':-1}):
            result=safe_response_diagnostic(bad)
            self.assertIn(result, ({},{'branch':'unknown'}))
            self.assertNotIn(PRIVATE,json.dumps(result))

    def test_http_agent_trace_retains_branch_without_changing_error_contract(self):
        call=copy.deepcopy(CALL);call['function']['arguments']=PRIVATE
        with tempfile.TemporaryDirectory() as directory:
            app=create_app(directory,generation_enabled=True,model_transport=httpx.MockTransport(
                lambda request:httpx.Response(200,json=response(None,'tool_calls',[call]))))
            with TestClient(app) as client:
                ident=app.state.store.ingest(pdf_bytes(),'synthetic.pdf')['document_id']
                rebuild(app.state.store,[ident]);configure_model(client,'openai',api_key=PRIVATE)
                reply=client.post('/ask',json={'question':'ZX768 proxy timeout','document_ids':[ident],'generation_strategy':'agent'})
                self.assertEqual(reply.status_code,502)
                self.assertEqual(reply.json()['error']['code'],'GENERATION_INVALID_OUTPUT')
                trace=client.get('/query-traces/'+reply.headers['X-Trace-ID'])
                generation=trace.json()['generation']
                self.assertEqual(generation['rounds'][0]['response_diagnostic']['branch'],'tool_arguments_json')
                self.assertEqual(generation['rounds'][0]['usage'],{'input_tokens':100,'output_tokens':25})
                self.assertEqual(generation['agent']['tool_calls'],0)
                self.assertNotIn(PRIVATE,reply.text+trace.text)


class ResponsePrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def test_pre_return_privacy_branch_does_not_identify_secret_location(self):
        for body in (response(PRIVATE),response(None,'tool_calls',[CALL])):
            attempt={}
            config=ModelConfig('synthetic','openai','synthetic','https://model.invalid',PRIVATE)
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request:httpx.Response(200,json=body))) as client:
                with self.assertRaises(ServiceError) as caught:
                    await ModelClient(client).call([{'role':'user','content':'public input'}],'text',config,
                        time.monotonic()+2,attempt=attempt,tools=[] if body['choices'][0]['finish_reason']=='tool_calls' else None)
            self.assertEqual(caught.exception.code,'GENERATION_INVALID_OUTPUT')
            self.assertEqual(attempt['response_diagnostic']['branch'],'response_privacy_rejected')
            self.assertNotIn(PRIVATE,json.dumps(attempt)+json.dumps(caught.exception.body()))
