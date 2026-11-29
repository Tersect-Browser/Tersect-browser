"""Read tools of the find-the-data skill that this pack writes itself.

    search_web              a general web search, for data on a project's own
                            site or an institute's file server
    read_page               a web page's title and the links on it that look
                            like data (a files folder, a download page)
    search_variant_archive  studies in the European Variation Archive (EVA),
                            where variant calls are deposited as VCFs

The repository searches of the skill (Zenodo, Dryad, …) are ToolUniverse's own
tools, named in __init__.py. These two are written here because the pack
wants less than ToolUniverse offers (its web search can also send the query
to other services, chosen by the caller: here the model gives a query and a
count, nothing else) or something it does not have (EVA can only be listed
there, by a species code the model would have to guess; and the engine's page
reader is made for papers, so on a project's page it shows the site menu and
not the "VCF files" link further down).

A web search sends the query the model wrote to public search engines. Like
every read tool, results are untrusted text for the model, bounded in size.
"""
import json
import re
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

from pydantic import BaseModel, Field

from proposer import read
from proposer.pack import Tool
from proposer.proposal import clip

WEB_RESULTS = 8
EVA_STUDIES = 'https://www.ebi.ac.uk/eva/webservices/rest/v1/meta/studies/all'
EVA_FILES = 'https://ftp.ebi.ac.uk/pub/databases/eva/%s/'
EVA_BYTES = 8 << 20
EVA_KEEP = 6 * 3600          # seconds the study list is kept
EVA_SHOWN = 12

_eva = {'at': 0.0, 'studies': []}


# ------------------------------------------------------------ web search --

class WebArgs(BaseModel):
    query: str = Field(min_length=3, max_length=200)
    max_results: int = Field(default=WEB_RESULTS, ge=1, le=WEB_RESULTS)


SHORT_QUERY = 5              # words kept when a long query found nothing
SMALL_WORDS = frozenset('a an and at by for from in of on or the to with its their'.split())


def found_in(raw: str) -> list[dict] | None:
    """The results in ToolUniverse's web_search answer; None if it is not
    in the shape expected."""
    try:
        data = json.loads(raw.partition('\n')[2])
        found = (data.get('data') or data).get('results') or []
    except (ValueError, AttributeError):
        return None
    return [item for item in found if isinstance(item, dict)]


def shorter(query: str) -> str | None:
    """The first few telling words of a long query, or None if it is short
    already. Search engines return nothing for a whole paper title."""
    words = [word for word in re.findall(r'[\w.-]+', query) if word.lower() not in SMALL_WORDS]
    return ' '.join(words[:SHORT_QUERY]) if len(words) > SHORT_QUERY else None


def web_results(found: list[dict], note: str = '') -> str:
    """Search results as a short numbered list."""
    if not found:
        return read.UNTRUSTED + ('No results. Use three to five telling words: the species, '
                                 'the project or consortium name, "VCF".')
    lines = ['%d. %s\n   %s\n   %s' % (number, clip(str(item.get('title') or ''), 120),
                                       item.get('url') or '',
                                       clip(str(item.get('snippet') or ''), 240))
             for number, item in enumerate(found, 1)]
    return read.UNTRUSTED + note + '\n'.join(lines)


def web_tool(catalogue) -> Tool:
    async def search(query, count):
        return await catalogue.run('web_search', {
            'query': query, 'max_results': count, 'search_type': 'general'})

    async def run(args: WebArgs, turn):
        raw = await search(args.query, args.max_results)
        found = found_in(raw)
        if found is None:
            return raw              # not the shape expected: as it came, still marked
        note = ''
        if not found and shorter(args.query):
            found = found_in(await search(shorter(args.query), args.max_results)) or []
            note = 'Nothing for the full query; results for "%s":\n' % shorter(args.query)
        return web_results(found, note)

    return Tool('search_web', 'Search the web. Returns titles, URLs and snippets. Use it to '
                'find the page or folder where a project publishes its files; then open what '
                'you found with read_page (a page) or list_directory (a folder) before '
                'relying on it.',
                WebArgs, run, status='Searching the web…', timeout=70,
                parameters={'type': 'object', 'required': ['query'], 'properties': {
                    'query': {'type': 'string', 'description': 'Three to five telling words, '
                              'e.g. "tomato 150 genomes VCF". Not a whole paper title.'},
                    'max_results': {'type': 'integer', 'description': '1 to %d' % WEB_RESULTS}}})


# ------------------------------------------------------------- web page --

PAGE_BYTES = 2 << 20
PAGE_LINKS = 30
# A link that may lead to files: by where it points or what it is called.
DATA_LINK = re.compile(r'ftp|vcf|\bbcf\b|download|\.gz\b|\.zip\b|/data\b|/files?\b|release|'
                       r'variant|genotyp|\bsnps?\b|dataset|supplement|zenodo|figshare|dryad|'
                       r'doi\.org|/pub/', re.IGNORECASE)


class PageArgs(BaseModel):
    url: str = Field(min_length=8, max_length=600)


class _Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.links = '', []
        self._in_title, self._href, self._label = False, None, []

    def handle_starttag(self, tag, attrs):
        if tag == 'title':
            self._in_title = True
        elif tag == 'a':
            self._href, self._label = dict(attrs).get('href'), []

    def handle_endtag(self, tag):
        if tag == 'title':
            self._in_title = False
        elif tag == 'a' and self._href:
            self.links.append((self._href, ' '.join(''.join(self._label).split())))
            self._href = None

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif self._href is not None:
            self._label.append(data)


def data_links(html: str, base: str) -> tuple[str, list[tuple[str, str]], int]:
    """(page title, links that look like data as (url, label), links in all)."""
    parser = _Links()
    try:
        parser.feed(html)
    except Exception:           # broken markup: keep what was read so far
        pass
    seen, chosen = set(), []
    for href, label in parser.links:
        url = urljoin(base, href.strip())
        if urlparse(url).scheme not in ('http', 'https', 'ftp') or url in seen:
            continue
        seen.add(url)
        if DATA_LINK.search(href) or DATA_LINK.search(label):
            chosen.append((url, label))
    return ' '.join(parser.title.split()), chosen, len(seen)


async def read_page(args: PageArgs, turn) -> str:
    fetched = await read.fetch(args.url, max_bytes=PAGE_BYTES, timeout=30, accept='text/html')
    if not fetched.ok:
        raise read.ToolError('%s answered %s' % (args.url, fetched.status))
    title, links, total = data_links(fetched.text(), fetched.url)
    lines = ['Page %s' % fetched.url, 'Title: %s' % (clip(title, 160) or '(none)')]
    if not links:
        lines.append('None of its %d links looks like data (files, downloads, FTP).' % total)
    else:
        lines.append('%d of its %d links look like data:' % (len(links), total))
        lines += ['- %s%s' % (url, '  (%s)' % clip(label, 70) if label else '')
                  for url, label in links[:PAGE_LINKS]]
        if len(links) > PAGE_LINKS:
            lines.append('[%d more not shown]' % (len(links) - PAGE_LINKS))
    return read.UNTRUSTED + '\n'.join(lines)


def page_tool() -> Tool:
    return Tool('read_page', "Open a web page (a project's site, a download page) and list "
                'the links on it that lead to data: files folders, FTP, downloads. Follow a '
                'folder link with list_directory.',
                PageArgs, read_page, status='Reading the page…', timeout=40,
                parameters={'type': 'object', 'required': ['url'], 'properties': {
                    'url': {'type': 'string', 'description': 'The page to open.'}}})


# ------------------------------------------- European Variation Archive --

class ArchiveArgs(BaseModel):
    query: str = Field(min_length=2, max_length=120)


async def eva_studies() -> list[dict]:
    if _eva['studies'] and time.time() - _eva['at'] < EVA_KEEP:
        return _eva['studies']
    fetched = await read.fetch(EVA_STUDIES, max_bytes=EVA_BYTES, timeout=40,
                               accept='application/json')
    if not fetched.ok:
        raise read.ToolError('the European Variation Archive answered %s' % fetched.status)
    try:
        studies = json.loads(fetched.body)['response'][0]['result']
    except (ValueError, KeyError, IndexError, TypeError):
        raise read.ToolError('the European Variation Archive did not return its study list')
    _eva.update(at=time.time(), studies=[s for s in studies if isinstance(s, dict)])
    return _eva['studies']


def match_studies(studies: list[dict], query: str) -> list[dict]:
    """Studies whose id, name, description or species contain every word."""
    words = query.lower().split()
    found = []
    for study in studies:
        text = ' '.join(str(study.get(key) or '') for key in (
            'id', 'name', 'description', 'speciesCommonName', 'speciesScientificName',
            'center', 'assemblyAccession')).lower()
        if all(word in text for word in words):
            found.append(study)
    return found


def describe_study(study: dict) -> str:
    project = str(study.get('id') or '')
    return '%s: %s\n   %s; assembly %s; %s samples\n   files: %s' % (
        project, clip(str(study.get('name') or ''), 140),
        study.get('speciesScientificName') or study.get('speciesCommonName') or 'species ?',
        study.get('assemblyAccession') or '?', study.get('numSamples') or '?',
        EVA_FILES % project)


async def search_archive(args: ArchiveArgs, turn) -> str:
    found = match_studies(await eva_studies(), args.query)
    if not found:
        return ('No study in the European Variation Archive matches all of: %s. Try the '
                'species alone, or a project accession (PRJEB…).' % args.query)
    lines = [describe_study(study) for study in found[:EVA_SHOWN]]
    if len(found) > EVA_SHOWN:
        lines.append('[%d more; add a word to narrow it]' % (len(found) - EVA_SHOWN))
    return read.UNTRUSTED + '%d studies:\n' % len(found) + '\n'.join(lines)


def archive_tool() -> Tool:
    return Tool('search_variant_archive', 'Search the European Variation Archive (EVA), where '
                'projects deposit variant calls as VCF files. Every word must match the '
                "study's name, description, species or accession. Each hit gives a files "
                'folder to open with list_directory.',
                ArchiveArgs, search_archive, status='Searching the variant archive…',
                timeout=60,
                parameters={'type': 'object', 'required': ['query'], 'properties': {
                    'query': {'type': 'string', 'description': 'e.g. "wheat exome", '
                              '"Arabidopsis", "PRJEB31218"'}}})
