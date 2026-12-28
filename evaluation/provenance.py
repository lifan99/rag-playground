"""Observe the isolated replay's HTTP packets and check citations outside the generator."""
from contextlib import contextmanager
import hashlib
import json
import re
from unittest.mock import patch


def _packet(messages):
    # The final user message starts the current turn. Previous user messages
    # are untrusted text, even if they happen to look like evidence JSON.
    start = max(i for i, m in enumerate(messages) if m['role'] == 'user')
    return [item for m in messages[start:] if m['role'] in ('user', 'tool')
            for item in json.loads(m['content'])['untrusted_evidence']]


def _links(content):
    """Model IDs in rendering order, before the application assigns display IDs."""
    payload = json.loads(content)
    if payload.get('outcome') != 'answered':
        return []
    if 'short_answer' in payload:
        return [payload['short_answer']['citation_ids']]
    if 'claims' in payload:
        return [entry['citation_ids'] for entry in payload['claims']]
    return [entry['citation_ids'] for section in ('possible_causes', 'steps', 'verification')
            for entry in payload[section]]


@contextmanager
def observe_evidence(client):
    """For one sequential synthetic /ask only. Never copy credentials or headers."""
    model = client.app.state.model_client
    call = model.call
    receipt = {'packets': [], 'packet': [], 'links': []}

    async def dispatched(request):
        # Read the actual serialized body. The final request may re-pack all
        # prior tool results, so concatenating previous requests is unsafe.
        packet = _packet(json.loads(request.content)['messages'])
        receipt['packets'].append(packet)
        receipt['packet'] = packet

    async def observed_call(*args, **kwargs):
        response = await call(*args, **kwargs)
        if not response.tool_calls:
            try:
                receipt['links'] = _links(response.content)
            except (ValueError, KeyError, TypeError, AttributeError):
                receipt['links'] = None
        return response

    hooks = model.client.event_hooks['request']
    hooks.append(dispatched)
    try:
        with patch.object(model, 'call', observed_call):
            yield receipt
    finally:
        hooks.remove(dispatched)


def _same_source(item, span):
    return (type(item['page_number']) is int and item['page_number'] == span['page_number']
            and item['document_id'] == span['document_id']
            and item['document_version'] == span['document_version']
            and all(type(item[key]) is int and item[key] == span[key] for key in ('start_offset', 'end_offset')))


def _display_ids(links, sent, answer):
    display, markers = {}, []
    for group in links:
        if not isinstance(group, list) or not group or len(group) != len(set(group)):
            return None
        for model_id in group:
            if type(model_id) is not int or model_id not in sent:
                return None
            markers.append(str(display.setdefault(model_id, len(display) + 1)))
    return display if re.findall(r'\[(\d+)\]', answer or '') == markers else None


def _verify(client, citations, sources, receipt):
    packet, spans, links = receipt['packet'], receipt['spans'], receipt['links']
    if not isinstance(links, list) or len(spans) != len(packet):
        return False
    pages, sent = {}, {}
    for item, span in zip(packet, spans, strict=True):
        ident, number, model_id = span['document_id'], span['page_number'], span['citation_id']
        if ident not in sources:
            raise ValueError('Out-of-scope evidence')
        if (type(model_id) is not int or model_id < 1 or model_id in sent
                or type(item['citation_id']) is not int or item['citation_id'] != model_id
                or type(number) is not int or number < 1):
            return False
        version = sources[ident].get('version') or None
        if span['document_version'] != version or item['document_version'] != version:
            return False
        # Agent tool packets carry source coordinates. Fixed packets identify
        # the local span via their call-local ID and show only page or section.
        if 'document_id' in item and not _same_source(item, span):
            return False
        if 'page_number' in item and item['page_number'] != number:
            return False
        if (ident, number) not in pages:
            page = client.get(f'/documents/{ident}/pages/{number}')
            if not page.is_success:
                return False
            pages[ident, number] = page.json()
        source = pages[ident, number]
        if 'document' in source and source['document']['provenance']['document_version'] != version:
            return False
        if item.get('section'):
            if item['section'] != source['source_unit']['label']:
                return False
        elif 'page_number' not in item:
            return False
        start, end, quote = span['start_offset'], span['end_offset'], item['quote']
        if not (type(start) is int and type(end) is int and 0 <= start < end <= len(source['text'])
                and source['text'][start:end] == quote
                and hashlib.sha256(quote.encode()).hexdigest() == span['quote_sha256']):
            return False
        sent[model_id] = (item, span)

    display = _display_ids(links, sent, receipt['answer'])
    if display is None or len(display) != len(citations):
        return False
    for model_id, citation in zip(display, citations, strict=True):
        wire, span = sent[model_id]
        if (type(citation['citation_id']) is not int or citation['citation_id'] != display[model_id]
                or not _same_source(citation, span) or citation['quote'] != wire['quote']
                or citation['document_title'] != wire['document_title']
                or citation.get('section') != wire.get('section')):
            return False
    return True


def check_citations(client, citations, sources, sent):
    """Reject incomplete evidence receipts, including old (document, page) pairs."""
    result = []
    for citation in citations:
        source = sources.get(citation['document_id'])
        if not source:
            raise ValueError('Out-of-scope citation')
        result.append(dict(citation_id=citation['citation_id'], doc=source['id'], version=citation.get('document_version'),
                           page=citation['page_number'], quote=citation['quote'],
                           start_offset=citation.get('start_offset'), end_offset=citation.get('end_offset')))
    try:
        valid = _verify(client, citations, sources, sent)
    except (KeyError, TypeError, AttributeError, IndexError):
        valid = False
    return result, valid


def verified_record(row):
    """A saved page-only boolean is not proof. Recheck the compact replay receipt."""
    try:
        if row['quotes_verified'] is not True or not isinstance(row['model_citations'], list):
            return False
        sent = {s['citation_id']: s for s in row['sent_spans']}
        if len(sent) != len(row['sent_spans']) or any(type(i) is not int or i < 1 for i in sent):
            return False
        display = _display_ids(row['model_citations'], sent, row['answer'])
        if display is None or len(display) != len(row['citations']):
            return False
        for model_id, shown in zip(display, row['citations'], strict=True):
            span = sent[model_id]
            if (type(shown['citation_id']) is not int or shown['citation_id'] != display[model_id]
                    or shown['doc'] != span['doc'] or shown['version'] != span['document_version']
                    or shown['page'] != span['page_number']
                    or not all(type(shown[k]) is int and shown[k] == span[k] for k in ('start_offset', 'end_offset'))
                    or shown['end_offset'] - shown['start_offset'] != len(shown['quote'])
                    or hashlib.sha256(shown['quote'].encode()).hexdigest() != span['quote_sha256']):
                return False
        return True
    except (KeyError, TypeError, AttributeError):
        return False
