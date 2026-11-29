"""The dataset assistant as mounted in the builder (server/assistant.py).

The engine is proposer-llm, whose own tests cover the turn loop and the
readers, and the pack has its tests in test_assistant_pack.py. These check
the mounting: the builder's setting names, /api/config, the wizard's
request and proposal shapes going through the mount, the builder running
without the package, and who gets which model: the local one for everyone
who may use the builder, Claude for a master only. The local model is a
scripted httpx.MockTransport and Claude a scripted fake client.
"""
import importlib
import json
import sys

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from proposer import claude, engine, llm, net
from tbpipeline.server import assistant, auth, files

FOLDER = 'https://example.org/vcf/'


def chunk(content=None, tool_calls=None, finish=None):
    delta = {}
    if content is not None:
        delta['content'] = content
    if tool_calls is not None:
        delta['tool_calls'] = tool_calls
    return {'id': 'x', 'object': 'chat.completion.chunk',
            'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}


def text_reply(text):
    return [chunk(content=text), chunk(finish='stop')]


def tool_reply(name, arguments):
    call = {'index': 0, 'id': 'call_1', 'type': 'function',
            'function': {'name': name, 'arguments': json.dumps(arguments)}}
    return [chunk(tool_calls=[call]), chunk(finish='tool_calls')]


class FakeModel:
    """Scripted OpenAI-compatible /chat/completions, recording requests."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    def __call__(self, request: httpx.Request):
        self.requests.append(json.loads(request.content))
        text = ''.join('data: %s\n\n' % json.dumps(c) for c in self.replies.pop(0))
        return httpx.Response(200, headers={'Content-Type': 'text/event-stream'},
                              content=(text + 'data: [DONE]\n\n').encode())


def events_of(response):
    events = []
    for block in response.text.split('\n\n'):
        if block.strip() and not block.startswith(':'):
            event, data = block.split('\n')
            events.append((event[7:], json.loads(data[6:])))
    return events


@pytest.fixture(autouse=True)
def no_claude_and_no_login(monkeypatch):
    for name in ('TB_ASSISTANT_CLAUDE_API_KEY', 'PROPOSER_CLAUDE_API_KEY', 'ANTHROPIC_API_KEY',
                 'TB_ADMIN_PASSWORD', 'TB_MASTER_PASSWORD', 'TB_ADMIN_USER', 'TB_MASTER_USER',
                 'TB_SESSION_SECRET'):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def client():
    app = FastAPI()
    app.add_middleware(auth.Protect)
    app.include_router(auth.router, prefix='/api')
    app.include_router(assistant.router, prefix='/api')
    app.include_router(files.router, prefix='/api')
    return TestClient(app)


@pytest.fixture
def run(monkeypatch, client):
    """POST /api/assistant with a fake model; every checked URL is reachable."""
    monkeypatch.setenv('TB_ASSISTANT_URL', 'http://model.test/v1')
    monkeypatch.setenv('TB_ASSISTANT_MODEL', 'qwen3:8b')
    monkeypatch.setattr(llm, '_omit_reasoning', False)

    async def fake_check(urls):
        return [{'url': u, 'ok': True, 'status': 200, 'size': 8_000_000, 'error': None}
                for u in urls]
    monkeypatch.setattr(net, 'check_urls', fake_check)

    def go(fake, message, **context):
        monkeypatch.setattr(engine, 'transport', httpx.MockTransport(fake))
        response = client.post('/api/assistant', json={
            'messages': [{'role': 'user', 'content': message}],
            'context': {'draft_id': None, 'step': 'accessions', 'form': None, 'build': None,
                        **context}})
        assert response.status_code == 200, response.text
        return events_of(response)
    return go


def test_off_unless_configured(monkeypatch, client):
    monkeypatch.delenv('TB_ASSISTANT_URL', raising=False)
    response = client.post('/api/assistant', json={
        'messages': [{'role': 'user', 'content': 'hi'}], 'context': {}})
    assert response.status_code == 503
    assert 'TB_ASSISTANT_URL' in response.json()['detail']      # the builder's name for it
    config = client.get('/api/config').json()
    assert config['assistant'] is False and config['assistant_model'] is None
    assert config['assistant_provider'] is None
    monkeypatch.setenv('TB_ASSISTANT_URL', 'http://host.docker.internal:11434/v1')
    monkeypatch.delenv('TB_ASSISTANT_MODEL', raising=False)
    config = client.get('/api/config').json()
    assert config['assistant'] is True and config['assistant_model'] == 'qwen3:14b'
    assert config['assistant_provider'] == 'local'
    monkeypatch.setenv('TB_ASSISTANT_MODEL', 'qwen3:8b')
    assert client.get('/api/config').json()['assistant_model'] == 'qwen3:8b'


def test_builder_settings_reach_the_assistant(monkeypatch):
    monkeypatch.setenv('TB_ASSISTANT_URL', 'http://model.test/v1/')
    monkeypatch.setenv('TB_ASSISTANT_API_KEY', 'secret')
    monkeypatch.setenv('TB_ASSISTANT_TIMEOUT', '45')
    monkeypatch.setenv('TB_ASSISTANT_CONTEXT_CHARS', '14000')
    assert llm.base_url() == 'http://model.test/v1'
    assert llm._headers()['Authorization'] == 'Bearer secret'
    assert engine.turn_timeout() == 45 and engine.context_chars() == 14000
    # One switch for the builder's own URL guard and the assistant's.
    monkeypatch.delenv('TB_BUILDER_ALLOW_PRIVATE_URLS', raising=False)
    assert not net.private_urls_allowed()
    monkeypatch.setenv('TB_BUILDER_ALLOW_PRIVATE_URLS', '1')
    assert net.private_urls_allowed() and files._private_urls_allowed()


def test_a_turn_through_the_mount(run):
    fake = FakeModel(
        tool_reply('propose_accessions', {
            'base_url': FOLDER, 'source': 'Folder listing',
            'rows': [{'name': 'RF 001', 'label': 'Heinz 1706', 'species': 'S. lycopersicum',
                      'vcf': 'RF_001.vcf.gz'}]}),
        text_reply('Proposed one accession.'))
    events = run(fake, 'Add RF 001')
    assert [e for e, _ in events][0] == 'status' and events[-1] == ('done', {})
    (card,) = [d for e, d in events if e == 'proposal']
    # The shape the wizard applies (web/src/features/datasets/assistant/types.ts).
    assert set(card) == {'id', 'kind', 'title', 'note', 'source', 'links', 'more', 'action',
                         'applicable', 'payload'}
    assert card['kind'] == 'accessions' and card['applicable'] is True
    assert card['payload']['rows'] == [{
        'name': 'RF_001', 'label': 'Heinz 1706', 'group': 'S. lycopersicum', 'sample': None,
        'info': {}, 'vcf': {'source': 'url', 'location': FOLDER + 'RF_001.vcf.gz',
                            'name': 'RF_001.vcf.gz', 'size': 8_000_000}}]
    body = fake.requests[0]
    assert body['model'] == 'qwen3:8b'
    assert {t['function']['name'] for t in body['tools']} == {
        'read_paper', 'list_directory', 'read_table', 'check_urls', 'propose_reference',
        'propose_accessions', 'propose_rename_map', 'propose_options', 'propose_sheet'}
    system = body['messages'][0]['content']
    assert 'dataset assistant of Tersect Browser' in system
    assert 'Current wizard step: accessions' in system and 'The form is empty.' in system


def test_failed_build_shows_the_rename_map(run):
    """The wizard sends the form and the failed build; the card is worked out
    from them before the model says anything."""
    form = {'reference': {'id': 'SL2.50', 'sequences': [{'name': 'SL2.50ch01'}],
                          'chromosomes': ['SL2.50ch01', 'SL2.50ch02']},
            'vcfs': [{'file': {'source': 'upload', 'location': 'u1', 'name': 'a.vcf.gz'},
                      'samples': ['A'], 'contigs': ['chr1', 'chr2']}],
            'accessions': [{'name': 'A'}]}
    build = {'id': 'b1', 'status': 'failed', 'log': [],
             'error': {'stage': 'accessions', 'file': 'a.vcf.gz',
                       'message': 'No VCF contig matches the reference',
                       'fix': {'step': 'accessions', 'kind': 'rename-map'}}}
    fake = FakeModel(text_reply('The VCF names its chromosomes chr1 and chr2.'))
    events = run(fake, 'Explain the build error', step='build', form=form, build=build)
    assert events[0][0] == 'proposal'
    card = events[0][1]
    assert card['kind'] == 'rename-map'
    assert card['payload'] == {'files': ['a.vcf.gz'],
                               'map': {'chr1': 'SL2.50ch01', 'chr2': 'SL2.50ch02'}}
    system = fake.requests[0]['messages'][0]['content']
    assert 'CONTIGS DO NOT MATCH THE REFERENCE' in system and 'Build b1 (status failed)' in system


def test_builder_runs_without_the_package(monkeypatch):
    monkeypatch.setenv('TB_ASSISTANT_URL', 'http://model.test/v1')
    monkeypatch.setitem(sys.modules, 'proposer', None)      # import proposer -> ImportError
    try:
        importlib.reload(assistant)
        assert not assistant.installed() and not assistant.enabled()
        app = FastAPI()
        app.include_router(assistant.router, prefix='/api')
        app.include_router(files.router, prefix='/api')
        client = TestClient(app)
        assert client.get('/api/config').json()['assistant'] is False
        response = client.post('/api/assistant', json={})
        assert response.status_code == 503 and 'not installed' in response.json()['detail']
    finally:
        monkeypatch.undo()
        importlib.reload(assistant)
    assert assistant.installed()


# ------------------------------------------- Claude, for a master only --

class FakeClaude:
    """Stands for anthropic.AsyncAnthropic: answers every request with `text`."""

    def __init__(self, text='Paste the DOI and I will read the paper.'):
        from types import SimpleNamespace as NS
        self.NS, self.text, self.requests = NS, text, []
        self.messages = NS(stream=self.stream)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, **params):
        self.requests.append(params)
        NS, text = self.NS, self.text

        class Stream:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def __aiter__(self):
                yield NS(type='content_block_delta', delta=NS(type='text_delta', text=text))

            async def get_final_message(self):
                return NS(content=[NS(type='text', text=text)], stop_reason='end_turn')
        return Stream()


@pytest.fixture
def site(monkeypatch, client):
    """A server with both logins and a Claude key, and no local model."""
    monkeypatch.delenv('TB_ASSISTANT_URL', raising=False)
    monkeypatch.setenv('TB_ADMIN_PASSWORD', 'admin password')
    monkeypatch.setenv('TB_MASTER_PASSWORD', 'master password')
    monkeypatch.setenv('TB_ASSISTANT_CLAUDE_API_KEY', 'sk-test')
    auth._failures.clear()
    fake = FakeClaude()
    monkeypatch.setattr(claude, 'client', lambda transport=None: fake)

    def sign_in(role):
        client.post('/api/logout')
        response = client.post('/api/login', json={'username': role,
                                                   'password': role + ' password'})
        assert response.json()['role'] == role
    client.sign_in, client.claude = sign_in, fake
    return client


ASK = {'messages': [{'role': 'user', 'content': 'How do I start?'}],
       'context': {'draft_id': None, 'step': 'reference', 'form': None, 'build': None}}


def test_claude_is_the_fallback_for_a_master(site):
    site.sign_in('master')
    config = site.get('/api/config').json()
    assert config['assistant'] is True and config['assistant_provider'] == 'claude'
    assert config['assistant_model'] == 'claude-haiku-5-5'

    response = site.post('/api/assistant', json=ASK)
    assert response.status_code == 200, response.text
    events = events_of(response)
    assert ('text', {'delta': site.claude.text}) in events and events[-1] == ('done', {})
    (request,) = site.claude.requests
    assert request['model'] == 'claude-haiku-5-5'
    assert 'Tersect' in request['system'] and request['messages'][-1]['content'] == \
        'How do I start?'


def test_the_pack_is_told_where_the_turn_runs(site, monkeypatch):
    """The pack pins its search skill by this, so the client must not be able
    to claim it."""
    seen = []
    real = assistant.pack.skills
    monkeypatch.setattr(assistant.pack, 'skills',
                        lambda turn: seen.append(turn.context.get('provider')) or real(turn))
    site.sign_in('master')
    site.post('/api/assistant', json=ASK)
    monkeypatch.setenv('TB_ASSISTANT_URL', 'http://model.test/v1')
    monkeypatch.setattr(llm, '_omit_reasoning', False)
    monkeypatch.setattr(engine, 'transport', httpx.MockTransport(
        FakeModel(text_reply('Hello.'))))
    site.post('/api/assistant', json=dict(ASK, context=dict(ASK['context'], provider='claude')))
    assert seen == ['claude', 'local']


def test_an_admin_has_no_assistant_on_claude(site):
    site.sign_in('admin')
    config = site.get('/api/config').json()
    assert config['assistant'] is False and config['assistant_provider'] is None
    assert config['assistant_model'] is None
    response = site.post('/api/assistant', json=ASK)
    assert response.status_code == 403
    assert response.json()['detail'] == assistant.CLAUDE_ONLY_FOR_MASTER
    assert site.claude.requests == []


def test_nobody_reaches_claude_without_signing_in(site, monkeypatch):
    site.post('/api/logout')
    assert site.get('/api/config').json()['assistant'] is False
    assert site.post('/api/assistant', json=ASK).status_code == 401
    # Nor on a server with a key and no login at all: there is no master.
    monkeypatch.delenv('TB_ADMIN_PASSWORD')
    monkeypatch.delenv('TB_MASTER_PASSWORD')
    assert site.get('/api/config').json()['assistant'] is False
    assert site.post('/api/assistant', json=ASK).status_code == 403
    assert site.claude.requests == []


def test_the_local_model_comes_first_for_everyone(site, monkeypatch):
    monkeypatch.setenv('TB_ASSISTANT_URL', 'http://model.test/v1')
    monkeypatch.setenv('TB_ASSISTANT_MODEL', 'qwen3:8b')
    monkeypatch.setattr(llm, '_omit_reasoning', False)
    monkeypatch.setattr(engine, 'transport', httpx.MockTransport(
        FakeModel(*[text_reply('From the local model.')] * 2)))
    for role in ('admin', 'master'):
        site.sign_in(role)
        config = site.get('/api/config').json()
        assert (config['assistant_provider'], config['assistant_model']) == ('local', 'qwen3:8b')
        events = events_of(site.post('/api/assistant', json=ASK))
        assert ('text', {'delta': 'From the local model.'}) in events
    assert site.claude.requests == []


def test_a_bad_request_is_refused_before_the_stream(site):
    site.sign_in('master')
    assert site.post('/api/assistant', json={'messages': []}).status_code == 422
    assert site.post('/api/assistant', content=b'not json').status_code == 422
    assert site.post('/api/assistant', json={'messages': [
        {'role': 'assistant', 'content': 'Hello'}]}).status_code == 400


# --------------------------------------- adding to an existing dataset --

class FakeDrafts:
    def __init__(self, *docs):
        self.docs = {doc['_id']: doc for doc in docs}

    def find_one(self, query, projection=None):
        return self.docs.get(query['_id'])


@pytest.fixture
def stored(monkeypatch, tmp_path):
    """An add-mode draft for a dataset with two accessions, and a new-dataset draft."""
    manifest = tmp_path / 'manifest.yaml'
    manifest.write_text('dataset: {id: Tomato}\nreference: {id: SL2.50, fasta: ref.fa}\n'
                        'samples:\n  - {name: RF_001, vcf: a.vcf.gz}\n'
                        '  - {name: RF_003, vcf: c.vcf.gz}\n')
    monkeypatch.setattr(assistant.drafts, 'collection', lambda: FakeDrafts(
        {'_id': 'adding', 'mode': 'add', 'base_dataset': 'Tomato'},
        {'_id': 'fresh', 'mode': 'new', 'base_dataset': None}))
    monkeypatch.setattr(assistant.builds, 'last_manifest',
                        lambda dataset: str(manifest) if dataset == 'Tomato' else None)


def test_the_base_dataset_of_an_add_draft_is_read_from_the_server(stored):
    assert assistant.base_of('adding') == {'dataset': 'Tomato', 'accessions': ['RF_001', 'RF_003']}
    assert assistant.base_of('fresh') is None
    assert assistant.base_of('no-such-draft') is None
    assert assistant.base_of(None) is None and assistant.base_of({'$ne': ''}) is None


def test_a_dataset_without_a_readable_manifest_still_counts_as_adding(stored, monkeypatch):
    monkeypatch.setattr(assistant.builds, 'last_manifest', lambda dataset: None)
    assert assistant.base_of('adding') == {'dataset': 'Tomato', 'accessions': []}


def test_a_database_that_is_down_does_not_stop_the_assistant(monkeypatch):
    def down():
        raise RuntimeError('no database')
    monkeypatch.setattr(assistant.drafts, 'collection', down)
    assert assistant.base_of('adding') is None


def test_the_pack_gets_the_base_from_the_server_not_the_client(stored, run, monkeypatch):
    seen = []
    real = assistant.pack.describe
    monkeypatch.setattr(assistant.pack, 'describe',
                        lambda turn: seen.append(turn.context.get('base')) or real(turn))
    spoofed = {'dataset': 'Other', 'accessions': []}
    run(FakeModel(text_reply('Hello.')), 'Hi', draft_id='adding', base=spoofed)
    run(FakeModel(text_reply('Hello.')), 'Hi', draft_id='fresh', base=spoofed)
    assert seen == [{'dataset': 'Tomato', 'accessions': ['RF_001', 'RF_003']}, None]
