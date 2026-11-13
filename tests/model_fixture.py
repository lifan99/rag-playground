"""Synthetic protocol envelopes and real HTTP session setup for product tests."""
import json


def model_settings(protocol='ollama', **changes):
    settings = dict(provider_id='ollama', protocol='ollama', model='synthetic-model',
                    endpoint='http://127.0.0.1:11434', context_window=8192)
    if protocol == 'openai':
        settings.update(provider_id='openai_compatible_a', protocol='openai',
                        endpoint='https://model.invalid/v1', api_key='synthetic-session-key')
    settings.update(changes)
    return settings


def configure_model(client, protocol='ollama', **changes):
    # Exercise the public validation/CAS path; never insert a session behind the API.
    revision = client.get('/model-session').json()['config_revision'] or 'none'
    response = client.post('/model-session', json=model_settings(protocol, **changes),
                           headers={'X-Model-Revision': revision})
    assert response.status_code == 200, response.text
    revision = response.json()['config_revision']
    client.headers['X-Model-Revision'] = revision
    return revision


def model_reply(payload, protocol='ollama'):
    content = json.dumps(payload)
    if protocol == 'openai':
        return {'choices': [{'message': {'content': content}, 'finish_reason': 'stop'}]}
    return {'message': {'content': content}, 'done': True, 'done_reason': 'stop'}
