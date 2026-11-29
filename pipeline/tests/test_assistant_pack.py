"""The assistant's Tersect pack (tbpipeline/assistant_pack): what it reads from
the wizard form and what its propose tools put on the cards.

The pack runs in proposer-llm's engine, whose own tests cover the turn loop
and the readers. Here a scripted OpenAI-compatible model (an
httpx.MockTransport) calls the pack's tools, and document fetches and URL
checks are replaced with canned responses, so no network or model is needed.
"""
import asyncio
import json
import os

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from proposer import engine, llm, net, read, server
from tbpipeline import assistant_pack
from tbpipeline.assistant_pack import propose

PACK = assistant_pack.pack()

network = pytest.mark.skipif(not os.environ.get('PROPOSER_NETWORK_TESTS'),
                             reason='set PROPOSER_NETWORK_TESTS=1 to read real papers')

SGN = 'https://solgenomics.net/ftp/genomes/tomato_150/150_VCFs_2.50/'
FASTA = 'https://solgenomics.net/ftp/tomato_genome/assembly/build_2.50/S_lycopersicum_chromosomes.2.50.fa.gz'
GFF = 'https://solgenomics.net/ftp/tomato_genome/annotation/ITAG2.4_release/ITAG2.4_gene_models.gff3.gz'


# ------------------------------------------------------------ fake model --

def chunk(content=None, tool_calls=None, finish=None, reasoning=None):
    delta = {}
    if content is not None:
        delta['content'] = content
    if reasoning is not None:
        delta['reasoning'] = reasoning
    if tool_calls is not None:
        delta['tool_calls'] = tool_calls
    return {'id': 'x', 'object': 'chat.completion.chunk',
            'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}


def call(index, name, arguments, split=True):
    """Tool call chunks, with the arguments split across two deltas."""
    text = arguments if isinstance(arguments, str) else json.dumps(arguments)
    half = len(text) // 2 if split else len(text)
    first = {'index': index, 'id': 'call_%s_%d' % (name, index), 'type': 'function',
             'function': {'name': name, 'arguments': text[:half]}}
    chunks = [chunk(tool_calls=[first])]
    if text[half:]:
        chunks.append(chunk(tool_calls=[{'index': index, 'function': {'arguments': text[half:]}}]))
    return chunks


def text_reply(*deltas):
    return [chunk(content=d) for d in deltas] + [chunk(finish='stop')]


def tool_reply(*calls):
    chunks = []
    for c in calls:
        chunks += c
    return chunks + [chunk(finish='tool_calls')]


class FakeModel:
    """Scripted OpenAI-compatible /chat/completions, recording requests."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    def __call__(self, request: httpx.Request):
        assert request.url.path.endswith('/v1/chat/completions')
        body = json.loads(request.content)
        self.requests.append(body)
        reply = self.replies.pop(0)
        if isinstance(reply, httpx.Response):
            return reply
        text = ''.join('data: %s\n\n' % json.dumps(c) for c in reply) + 'data: [DONE]\n\n'
        return httpx.Response(200, headers={'Content-Type': 'text/event-stream'},
                              content=text.encode())


def events_of(response):
    """Parse an SSE body into [(event, data)], checking the framing."""
    assert response.headers['content-type'].startswith('text/event-stream')
    events = []
    for block in response.text.split('\n\n'):
        if not block.strip() or block.startswith(':'):
            continue
        lines = block.split('\n')
        assert lines[0].startswith('event: ') and lines[1].startswith('data: '), block
        assert len(lines) == 2, block
        events.append((lines[0][7:], json.loads(lines[1][6:])))
    return events


@pytest.fixture
def run(monkeypatch):
    """POST /api/assistant with a fake model; returns (events, fake)."""
    monkeypatch.setenv('PROPOSER_URL', 'http://model.test/v1')
    monkeypatch.setenv('PROPOSER_MODEL', 'qwen3:8b')
    monkeypatch.setattr(llm, '_omit_reasoning', False)
    app = FastAPI()
    app.include_router(server.router(PACK), prefix='/api')
    client = TestClient(app)

    def go(fake, message='Replicate 10.1111/tpj.12616', form=None, step='reference',
           build=None, think=False, history=(), **context):
        monkeypatch.setattr(engine, 'transport', httpx.MockTransport(fake))
        response = client.post('/api/assistant', json={
            'messages': list(history) + [{'role': 'user', 'content': message}],
            'context': {'draft_id': None, 'step': step, 'form': form, 'build': build,
                        **context},
            'think': think})
        assert response.status_code == 200, response.text
        return events_of(response)
    return go


@pytest.fixture
def web(monkeypatch):
    """Canned documents for fetch() and URL checks (404 for anything with 'RF_099')."""
    listing = '<html><body><h1>Index of /x/</h1><pre><a href="../">../</a>\n' + ''.join(
        '<a href="RF_%03d_X.vcf.gz">RF_%03d_X.vcf.gz</a>   08-Sep-2016 15:39   8M\n' % (n, n)
        for n in (1, 2, 3)) + '</pre></body></html>'
    documents = {
        'https://api.crossref.org/works/10.1111/tpj.12616': (200, 'application/json', json.dumps(
            {'message': {'title': ['Exploring genetic variation in the tomato clade'],
                         'author': [{'family': 'Aflitos'}, {'family': 'Schijlen'}],
                         'issued': {'date-parts': [[2014]]},
                         'container-title': ['The Plant Journal']}})),
        'europepmc-search': (200, 'application/json', json.dumps({'resultList': {'result': [
            {'title': 'Exploring genetic variation', 'isOpenAccess': 'N', 'inEPMC': 'N',
             'abstractText': 'We explored genetic variation by sequencing 84 tomato accessions.'}
        ]}})),
        'https://doi.org/10.1111/tpj.12616': (403, 'text/html', 'denied'),
        SGN: (200, 'text/html', listing),
    }
    fetched = []

    async def fake_fetch(url, max_bytes=0, timeout=0, accept=None):
        fetched.append(url)
        key = 'europepmc-search' if 'europepmc/webservices/rest/search' in url else url
        if key not in documents:
            raise read.ToolError('could not connect to %s' % url)
        status, content_type, body = documents[key]
        return read.Fetched(url, status, content_type, body.encode(), False)

    async def fake_check(urls):
        return [{'url': u, 'ok': 'RF_099' not in u, 'status': 404 if 'RF_099' in u else 200,
                 'size': None if 'RF_099' in u else 8_000_000,
                 'error': 'not found (404)' if 'RF_099' in u else None} for u in urls]

    monkeypatch.setattr(read, 'fetch', fake_fetch)
    monkeypatch.setattr(net, 'check_urls', fake_check)
    return fetched


def texts(events):
    return ''.join(d['delta'] for e, d in events if e == 'text')


def proposals(events):
    return [d for e, d in events if e == 'proposal']


# --------------------------------------------------------------- tests --


def test_paper_replication_flow(run, web):
    fake = FakeModel(
        tool_reply(call(0, 'read_paper', {'doi_or_url': '10.1111/tpj.12616'})),
        tool_reply(call(0, 'list_directory', {'url': SGN})),
        tool_reply(
            call(0, 'propose_reference', {'fasta_url': FASTA, 'gff_url': GFF,
                                          'reference_id': 'SL2.50', 'name': 'Tomato 150',
                                          'source': 'SGN tomato_genome/assembly'}),
            call(1, 'propose_accessions', {
                'base_url': SGN, 'source': 'Folder listing 150_VCFs_2.50',
                'rows': [{'name': 'RF 001', 'label': 'Heinz 1706', 'species': 'S. lycopersicum',
                          'vcf': 'RF_001_X.vcf.gz'},
                         {'name': 'RF_002', 'species': 'S. pimpinellifolium',
                          'vcf': SGN + 'RF_002_X.vcf.gz'},
                         {'name': 'RF_099', 'vcf': 'RF_099_X.vcf.gz'}],
                'missing': ['RF_100']})),
        text_reply('I proposed the SL2.50 reference and 2 accessions.'))
    events = run(fake)
    assert [e for e, _ in events][-1] == 'done'
    statuses = [d['text'] for e, d in events if e == 'status']
    assert 'Reading the paper…' in statuses and 'Listing solgenomics.net…' in statuses

    reference, accessions = proposals(events)
    assert reference['kind'] == 'reference' and reference['applicable'] is True
    assert reference['payload']['fasta']['location'] == FASTA
    assert reference['payload']['fasta']['source'] == 'url'
    assert reference['payload']['reference_id'] == 'SL2.50'
    assert reference['source'] == 'SGN tomato_genome/assembly'

    assert accessions['kind'] == 'accessions' and accessions['applicable'] is True
    rows = accessions['payload']['rows']
    assert [r['name'] for r in rows] == ['RF_001', 'RF_002']        # 'RF 001' sanitised
    assert rows[0]['label'] == 'Heinz 1706' and rows[0]['group'] == 'S. lycopersicum'
    assert rows[1]['label'] == 'RF_002'
    assert rows[0]['vcf'] == {'source': 'url', 'location': SGN + 'RF_001_X.vcf.gz',
                              'name': 'RF_001_X.vcf.gz', 'size': 8_000_000}
    assert accessions['payload']['missing'] == ['RF_099', 'RF_100']
    failed = [l for l in accessions['links'] if not l['ok']]
    assert [l['url'] for l in failed] == [SGN + 'RF_099_X.vcf.gz']
    assert failed[0]['error'] == 'not found (404)'
    assert '2 with reachable VCF links' in accessions['note']
    assert accessions['action'] == 'Review 2'

    # What the model was told, round by round.
    paper = fake.requests[1]['messages'][-1]
    assert paper['role'] == 'tool' and 'Aflitos' in paper['content']
    assert 'refuses automated access' in paper['content']
    listing = fake.requests[2]['messages'][-1]['content']
    assert '3 files, 0 folders' in listing and 'RF_001_X.vcf.gz  8M' in listing
    summaries = [m['content'] for m in fake.requests[3]['messages'] if m['role'] == 'tool'][-2:]
    assert summaries[1].startswith('Shown: 2 of 4 accessions with reachable VCFs, 2 missing')
    assert 'RF_099' in summaries[1]
    assert texts(events) == 'I proposed the SL2.50 reference and 2 accessions.'


def test_guessed_vcf_names_send_the_model_back_to_list(run, web):
    """Seen with qwen3:8b: it invented "accession_1.vcf.gz" names without listing
    the folder. No card; the model is told to list, and its retry succeeds."""
    fake = FakeModel(
        tool_reply(call(0, 'propose_accessions', {
            'base_url': SGN, 'source': 'User',
            # The fake web 404s anything containing RF_099.
            'rows': [{'name': 'a1', 'vcf': 'RF_099_accession_1.vcf.gz'},
                     {'name': 'a2', 'vcf': 'RF_099_accession_2.vcf.gz'}]})),
        tool_reply(call(0, 'list_directory', {'url': SGN})),
        tool_reply(call(0, 'propose_accessions', {
            'base_url': SGN, 'source': 'Folder listing',
            'rows': [{'name': 'RF_001', 'vcf': 'RF_001_X.vcf.gz'}]})),
        text_reply('Done.'))
    events = run(fake)
    (accessions,) = proposals(events)          # only the retry produced a card
    assert accessions['applicable'] is True
    told = fake.requests[1]['messages'][-1]['content']
    assert told.startswith('Error: none of the 2 VCF URLs exist')
    assert 'list_directory on ' + SGN in told


def test_accessions_from_a_folder_pattern(run, web):
    """Folder mode: the model names a folder and a pattern instead of writing
    every row (qwen3:8b timed out writing 84 rows)."""
    fake = FakeModel(
        tool_reply(call(0, 'propose_accessions', {
            'base_url': SGN, 'pattern': '*.vcf.gz', 'name_regex': r'^(RF_\d+)',
            'group': 'S. lycopersicum', 'source': 'Folder listing 150_VCFs_2.50'})),
        text_reply('Done.'))
    (accessions,) = proposals(run(fake))
    rows = accessions['payload']['rows']
    assert [r['name'] for r in rows] == ['RF_001', 'RF_002', 'RF_003']
    assert all(r['group'] == 'S. lycopersicum' for r in rows)
    assert rows[0]['vcf']['location'] == SGN + 'RF_001_X.vcf.gz'


def test_folder_pattern_matching_nothing_is_an_error(run, web):
    fake = FakeModel(
        tool_reply(call(0, 'propose_accessions', {
            'base_url': SGN, 'pattern': '*.bcf', 'source': 'Folder listing'})),
        text_reply('Nothing matched.'))
    events = run(fake)
    assert proposals(events) == []
    assert "matches '*.bcf'" in fake.requests[1]['messages'][-1]['content']


def test_unreachable_reference_is_not_applicable(run, web):
    fake = FakeModel(
        tool_reply(call(0, 'propose_reference', {'fasta_url': SGN + 'RF_099.fa.gz',
                                                 'source': 'Methods, para. 1'})),
        text_reply('The FASTA link is not reachable.'))
    events = run(fake)
    (reference,) = proposals(events)
    assert reference['applicable'] is False and reference['payload']['fasta'] is None
    assert reference['links'][0]['ok'] is False


def thinking(events):
    return ''.join(d['delta'] for e, d in events if e == 'thinking')


FORM = {
    'name': 'Tiny', 'description': '',
    'reference': {'id': 'SL2.50', 'fasta': {'source': 'url', 'location': FASTA,
                                            'name': 'S_lycopersicum_chromosomes.2.50.fa.gz'},
                  'gff': None,
                  'sequences': [{'name': 'SL2.50ch%02d' % n, 'length': 1} for n in range(13)],
                  'chromosomes': ['SL2.50ch%02d' % n for n in range(1, 13)], 'gffSeqids': None},
    'vcfs': [{'id': 'v1', 'file': {'source': 'upload', 'location': 'u1', 'name': 'a.vcf.gz'},
              'samples': ['A'], 'contigs': ['chr%d' % n for n in range(13)],
              'hasGenotypes': True, 'inspectError': None, 'selected': ['A'],
              'renameContigs': None},
             {'id': 'v2', 'file': {'source': 'upload', 'location': 'u2', 'name': 'b.vcf.gz'},
              'samples': ['B'], 'contigs': ['SL2.50ch01'], 'hasGenotypes': True,
              'inspectError': None, 'selected': ['B'], 'renameContigs': None}],
    'accessions': [{'id': 'r1', 'name': 'A', 'label': 'A', 'group': '', 'fileId': 'v1',
                    'sample': 'A', 'info': {}},
                   {'id': 'r2', 'name': 'B', 'label': 'B', 'group': '', 'fileId': 'v2',
                    'sample': 'B', 'info': {}}],
    'options': {'effects': 'none', 'snpeffDb': '', 'types': 'snps', 'homozygous': True,
                'useIndex': False, 'index': None, 'indexSamples': None},
}


def test_rename_map_is_computed_from_the_form(run):
    build = {'id': 'b1', 'status': 'failed',
             'error': {'stage': 'accessions', 'message': 'No VCF contig matches the reference',
                       'file': 'a.vcf.gz', 'fix': {'step': 'accessions', 'kind': 'rename-map'}},
             'log': [{'t': 'checking a.vcf.gz'}, {'t': 'contig chr1 not in reference',
                                                  'error': True}]}
    fake = FakeModel(
        tool_reply(call(0, 'propose_rename_map', {'map': {'chr1': 'wrong'},
                                                  'source': 'Build error and VCF header'})),
        text_reply('The VCF calls chromosomes chr1…chr12.'))
    events = run(fake, message='Explain', form=FORM, step='build', build=build)
    # The server shows the computed map before the model runs; the model's own
    # (wrong) map is refused rather than shown as a second card.
    (proposal,) = proposals(events)
    assert [e for e, _ in events][:1] == ['proposal']
    told = [m for m in fake.requests[1]['messages'] if m['role'] == 'tool'][-1]['content']
    assert told.startswith('Error: a rename-map card is already shown')
    assert proposal['kind'] == 'rename-map' and proposal['applicable'] is True
    assert proposal['payload']['files'] == ['a.vcf.gz']
    mapping = proposal['payload']['map']
    assert mapping['chr1'] == 'SL2.50ch01' and mapping['chr12'] == 'SL2.50ch12'
    assert 'chr0' not in mapping           # ch00 is not a chosen chromosome
    system = fake.requests[0]['messages'][0]['content']
    assert 'CONTIGS DO NOT MATCH THE REFERENCE' in system
    assert 'No VCF contig matches the reference' in system and '! contig chr1' in system
    assert 'Accessions (2): A, B' in system


def test_sheet_matches_form_rows(run):
    fake = FakeModel(
        tool_reply(call(0, 'propose_sheet', {'source': 'Pasted table', 'rows': [
            {'name': 'a', 'label': 'Accession A', 'group': 'wild', 'info': {'Origin': 'Peru'}},
            {'name': 'Z', 'label': 'nope'}]})),
        text_reply('Done.'))
    events = run(fake, message='Here is my table', form=FORM, step='accessions')
    (sheet,) = proposals(events)
    assert sheet['payload']['rows'] == [{'name': 'A', 'label': 'Accession A', 'group': 'wild',
                                         'info': {'Origin': 'Peru'}}]
    assert 'not in the form: Z' in sheet['note'] and sheet['applicable'] is True


def test_names_and_rename_helpers():
    assert propose.fix_name('S. lyc LA2706') == 'S._lyc_LA2706'
    assert propose.fix_name('_x') == 'S_x'
    assert propose.suggest_rename_map(['1', 'chr2', 'SL2.50ch03', 'scaf'],
                                                ['SL2.50ch01', 'SL2.50ch02', 'SL2.50ch03']) == {
        '1': 'SL2.50ch01', 'chr2': 'SL2.50ch02'}


# ------------------------------------------------------------- network --


RICE_BUILD = {'id': 'b1', 'status': 'failed', 'log': [],
              'error': {'stage': 'accessions', 'file': 'a.vcf.gz', 'accession': 'A',
                        'message': 'No variants left for A on the chosen chromosomes.',
                        'fix': {'step': 'accessions', 'kind': 'rename-map', 'target': 'A'}}}


def test_rename_card_mid_conversation(run):
    """Seen with the 3K rice build: "Ask the assistant" came after the turns
    that set the dataset up, and the card was skipped."""
    earlier = [{'role': 'user', 'content': 'Replicate the rice paper'},
               {'role': 'assistant', 'content': 'Done.\n[Proposal "Add 4 accessions": accepted by the user]'}]
    fake = FakeModel(text_reply('The contigs differ.'))
    events = run(fake, message='Explain the build error', form=FORM, step='build',
                 build=RICE_BUILD, history=earlier)
    (card,) = proposals(events)
    assert card['kind'] == 'rename-map' and card['applicable'] is True


def test_rename_card_not_repeated(run):
    earlier = [{'role': 'user', 'content': 'Explain the build error'},
               {'role': 'assistant', 'content': 'The contigs differ.\n'
                '[Proposal "Rename 12 contigs in a.vcf.gz": shown in the form, awaiting the user\'s Accept]'}]
    fake = FakeModel(text_reply('Apply the card above.'))
    events = run(fake, message='What now?', form=FORM, step='build', build=RICE_BUILD,
                 history=earlier)
    assert proposals(events) == []


def test_reads_only_papers_get_a_verdict():
    lines = assistant_pack.signals('Reads were deposited as FASTQ in ENA (PRJEB6180).')
    assert lines[0].startswith('VERDICT: this paper appears to publish raw reads only')
    assert not assistant_pack.signals('Variants are provided as VCF files.')[0].startswith('VERDICT')


# ------------------------------------------------- the find-the-data skill --

def turn_with(**context):
    from proposer.pack import Turn
    return Turn(pack=PACK, context=context, emit=None, messages=[])


@pytest.fixture
def search_skill(monkeypatch):
    """Stands for the skill built from ToolUniverse, which the tests do not install."""
    from proposer.skill import Skill
    skill = Skill('find-the-data', assistant_pack.FIND_METHOD, [], title='finding')
    monkeypatch.setattr(assistant_pack, 'find_skill', lambda: skill)
    monkeypatch.delenv('TB_ASSISTANT_FIND_DATA', raising=False)
    return skill


def test_the_search_skill_is_for_claude_by_default(search_skill):
    assert PACK.skills(turn_with(provider='claude', step='reference')) == [search_skill]
    assert PACK.skills(turn_with(provider='local', step='reference')) == []
    assert PACK.skills(turn_with(step='reference')) == []


def test_the_search_skill_can_be_forced_on_or_off(search_skill, monkeypatch):
    monkeypatch.setenv('TB_ASSISTANT_FIND_DATA', 'always')
    assert PACK.skills(turn_with(provider='local')) == [search_skill]
    monkeypatch.setenv('TB_ASSISTANT_FIND_DATA', 'off')
    assert PACK.skills(turn_with(provider='claude')) == []


def test_no_searching_while_a_failed_build_is_explained(search_skill):
    assert PACK.skills(turn_with(provider='claude', build=RICE_BUILD)) == []


def test_without_tooluniverse_there_is_no_skill_and_no_error(monkeypatch):
    import sys
    assistant_pack.find_skill.cache_clear()
    monkeypatch.setitem(sys.modules, 'tooluniverse', None)
    monkeypatch.setattr('importlib.util.find_spec', lambda name, *a: None)
    try:
        assert assistant_pack.find_skill() is None
        assert PACK.skills(turn_with(provider='claude')) == []
    finally:
        assistant_pack.find_skill.cache_clear()


def test_the_method_fits_the_prompt_and_names_only_its_tools():
    from proposer.skill import INSTRUCTION_CHARS
    assert len(assistant_pack.FIND_METHOD) <= INSTRUCTION_CHARS
    assert len(assistant_pack.FIND_TOOLS) == 10 and len(set(assistant_pack.FIND_TOOLS)) == 10
    for name in assistant_pack.FIND_TOOLS + ('search_web', 'read_page',
                                             'search_variant_archive'):
        assert name in assistant_pack.FIND_METHOD, name


class FakeCatalogue:
    """Stands for proposer's ToolUniverse catalogue: records what is run and
    answers with the given results in turn (the last one again after that)."""

    def __init__(self, *results):
        self.results, self.ran = list(results), []

    async def run(self, name, arguments):
        self.ran.append((name, arguments))
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]


def web_answer(*results):
    return read.UNTRUSTED + json.dumps({'status': 'success', 'data': {'results': list(results)}})


def test_web_search_sends_only_a_query_and_a_count():
    from tbpipeline.assistant_pack import find
    raw = read.UNTRUSTED + json.dumps({'status': 'success', 'data': {'results': [
        {'title': '1001 Genomes', 'url': 'https://1001genomes.org/', 'snippet': 'VCFs', 'rank': 1},
        {'title': 'T' * 300, 'url': 'https://example.org/x', 'snippet': 'S' * 900}]}})
    catalogue = FakeCatalogue(raw)
    tool = find.web_tool(catalogue)
    # What the model may set: nothing that picks another search service.
    assert set(tool.parameters['properties']) == {'query', 'max_results'}
    args = tool.args.model_validate({'query': '1001 genomes VCF download', 'max_results': 3})
    text = asyncio.run(tool.run(args, None))
    assert catalogue.ran == [('web_search', {'query': '1001 genomes VCF download',
                                             'max_results': 3, 'search_type': 'general'})]
    assert text.startswith(read.UNTRUSTED)
    assert '1. 1001 Genomes\n   https://1001genomes.org/\n   VCFs' in text
    assert len(text) < 1200                       # long titles and snippets are cut
    with pytest.raises(ValueError):
        tool.args.model_validate({'query': 'x', 'max_results': 50})
    with pytest.raises(ValueError):
        tool.args.model_validate({'query': 'wheat vcf', 'max_results': 50})


def test_web_search_with_nothing_found_says_so():
    from tbpipeline.assistant_pack import find
    tool = find.web_tool(FakeCatalogue(web_answer()))
    text = asyncio.run(tool.run(tool.args.model_validate({'query': 'no such thing'}), None))
    assert 'No results' in text


def test_a_long_query_that_finds_nothing_is_tried_again_shorter():
    from tbpipeline.assistant_pack import find
    hit = {'title': 'Sol Genomics Network', 'url': 'https://solgenomics.net/x', 'snippet': '150'}
    catalogue = FakeCatalogue(web_answer(), web_answer(hit))
    tool = find.web_tool(catalogue)
    title = 'Exploring genetic variation in the tomato clade by whole-genome sequencing VCF'
    text = asyncio.run(tool.run(tool.args.model_validate({'query': title}), None))
    assert [arguments['query'] for _, arguments in catalogue.ran] == [
        title, 'Exploring genetic variation tomato clade']
    assert 'Nothing for the full query; results for "Exploring genetic variation tomato clade"' \
        in text and 'https://solgenomics.net/x' in text
    # A short query is not searched twice.
    catalogue = FakeCatalogue(web_answer())
    tool = find.web_tool(catalogue)
    asyncio.run(tool.run(tool.args.model_validate({'query': 'tomato 150 genomes VCF'}), None))
    assert len(catalogue.ran) == 1


PROJECT_PAGE = """<html><head><title> 150 Tomato Genome
 Resequencing Project </title></head><body>
<a href="/search/locus">Genes</a> <a href="/search/markers">Markers</a>
<a href="/ftp">FTP Site</a> <a href="/tools/blast">BLAST</a>
<a href="https://solgenomics.net/ftp/genomes/tomato_150/">VCF files</a>
<a href="/ftp">FTP data</a> <a href="javascript:void(0)">Menu</a>
<a href="mailto:x@example.org">Contact</a> <a href="about.html">About <b>us</b></a>
</body></html>"""


def test_a_page_is_read_for_its_links_to_data(monkeypatch):
    from tbpipeline.assistant_pack import find

    async def fake_fetch(url, max_bytes=0, timeout=0, accept=None):
        return read.Fetched(url, 200, 'text/html', PROJECT_PAGE.encode(), False)
    monkeypatch.setattr(read, 'fetch', fake_fetch)
    tool = find.page_tool()
    url = 'https://solgenomics.net/organism/Solanum_lycopersicum/tomato_150'
    text = asyncio.run(tool.run(tool.args.model_validate({'url': url}), None))
    assert text.startswith(read.UNTRUSTED)
    assert 'Title: 150 Tomato Genome Resequencing Project' in text
    assert '2 of its 6 links look like data:' in text       # /ftp once; no mailto, no script
    assert '- https://solgenomics.net/ftp  (FTP Site)' in text
    assert '- https://solgenomics.net/ftp/genomes/tomato_150/  (VCF files)' in text
    assert 'markers' not in text and 'about.html' not in text


def test_a_page_without_data_links_or_that_fails_says_so(monkeypatch):
    from tbpipeline.assistant_pack import find
    answers = [read.Fetched('https://example.org/', 200, 'text/html',
                            b'<title>Lab</title><a href="/people">People</a>', False),
               read.Fetched('https://example.org/gone', 404, 'text/html', b'', False)]

    async def fake_fetch(url, max_bytes=0, timeout=0, accept=None):
        return answers.pop(0)
    monkeypatch.setattr(read, 'fetch', fake_fetch)
    tool = find.page_tool()
    text = asyncio.run(tool.run(tool.args.model_validate({'url': 'https://example.org/'}), None))
    assert 'None of its 1 links looks like data' in text
    with pytest.raises(read.ToolError, match='answered 404'):
        asyncio.run(tool.run(tool.args.model_validate({'url': 'https://example.org/gone'}), None))


STUDIES = [
    {'id': 'PRJEB31218', 'name': '1000 wheat exomes project', 'description': 'Exome capture',
     'speciesCommonName': 'Wheat', 'speciesScientificName': 'Triticum aestivum',
     'assemblyAccession': 'GCA_900519105.1', 'numSamples': '1026'},
    {'id': 'PRJEB106343', 'name': 'AGENT - Atlas of Wheat', 'description': 'Genebanks',
     'speciesScientificName': 'Triticum aestivum', 'assemblyAccession': 'GCA_018294505.1',
     'numSamples': '7155'},
    {'id': 'PRJEB1', 'name': 'Rice panel', 'speciesScientificName': 'Oryza sativa'},
]


def test_the_variant_archive_is_searched_by_every_word(monkeypatch):
    from tbpipeline.assistant_pack import find
    fetched = []

    async def fake_fetch(url, max_bytes=0, timeout=0, accept=None):
        fetched.append(url)
        return read.Fetched(url, 200, 'application/json',
                            json.dumps({'response': [{'result': STUDIES}]}).encode(), False)
    monkeypatch.setattr(read, 'fetch', fake_fetch)
    monkeypatch.setitem(find._eva, 'studies', [])
    tool = find.archive_tool()

    def search(query):
        return asyncio.run(tool.run(tool.args.model_validate({'query': query}), None))

    text = search('wheat exome')
    assert text.startswith(read.UNTRUSTED) and '1 studies' in text
    assert 'PRJEB31218: 1000 wheat exomes project' in text and '1026 samples' in text
    assert 'files: https://ftp.ebi.ac.uk/pub/databases/eva/PRJEB31218/' in text
    assert 'AGENT' not in text
    assert '2 studies' in search('triticum') and 'PRJEB106343' in search('prjeb106343')
    assert search('barley').startswith('No study')
    assert fetched == [find.EVA_STUDIES]             # the list is fetched once and kept


# -------------------------------------- adding to an existing dataset --

BASE = {'dataset': 'Tomato SL2.50', 'accessions': ['RF_001', 'RF_003']}
FOLDER_CALL = {'base_url': SGN, 'pattern': '*.vcf.gz', 'name_regex': r'^(RF_\d+)',
               'source': 'Folder listing 150_VCFs_2.50'}


def test_accessions_the_dataset_already_has_are_left_out(run, web):
    fake = FakeModel(tool_reply(call(0, 'propose_accessions', FOLDER_CALL)),
                     text_reply('One new accession; two were already there.'))
    (accessions,) = proposals(run(fake, step='accessions', base=BASE))
    assert [r['name'] for r in accessions['payload']['rows']] == ['RF_002']
    assert accessions['title'] == 'Add 1 accession' and accessions['applicable']
    assert '2 already in the dataset, left out' in accessions['note']
    # The model is told what the dataset holds, and what the server did about it.
    system = fake.requests[0]['messages'][0]['content']
    assert 'MODE: adding accessions to the existing dataset "Tomato SL2.50"' in system
    assert 'It already has 2 accessions (RF_001, RF_003)' in system
    result = fake.requests[1]['messages'][-1]['content']
    assert '2 were left out because "Tomato SL2.50" already has them' in result


def test_nothing_new_to_add_is_said_and_not_applicable(run, web):
    base = dict(BASE, accessions=['RF_001', 'RF_002', 'RF_003'])
    fake = FakeModel(tool_reply(call(0, 'propose_accessions', FOLDER_CALL)),
                     text_reply('The dataset already has all three.'))
    (accessions,) = proposals(run(fake, step='accessions', base=base))
    assert accessions['payload']['rows'] == [] and not accessions['applicable']
    assert 'Nothing new to add from these files' in fake.requests[1]['messages'][-1]['content']


def test_reference_and_options_are_fixed_when_adding(run, web):
    fake = FakeModel(
        tool_reply(call(0, 'propose_reference', {'fasta_url': FASTA, 'reference_id': 'SL2.50',
                                                 'source': 'SGN'}),
                   call(1, 'propose_options', {'types': 'snps', 'source': 'user'})),
        text_reply('The reference and options stay as they are.'))
    events = run(fake, step='accessions', base=BASE)
    assert proposals(events) == []
    results = [m['content'] for m in fake.requests[1]['messages'] if m['role'] == 'tool']
    assert 'its reference cannot be changed. Propose accessions only.' in results[0]
    assert 'its options cannot be changed' in results[1]


def test_a_new_dataset_is_not_treated_as_adding(run, web):
    fake = FakeModel(tool_reply(call(0, 'propose_accessions', FOLDER_CALL)), text_reply('Done.'))
    (accessions,) = proposals(run(fake, step='accessions'))
    assert len(accessions['payload']['rows']) == 3
    assert 'MODE:' not in fake.requests[0]['messages'][0]['content']


def test_unknown_accessions_of_the_base_dataset_make_it_ask():
    lines = assistant_pack.summarise_base({'dataset': 'Tomato', 'accessions': []})
    assert 'could not be read: ask the user which to add' in lines[1]
    assert assistant_pack.summarise_base(None) == []
