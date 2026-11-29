"""Dataset assistant: POST /api/assistant (spec section 9).

    POST /api/assistant    AssistantRequest -> text/event-stream

Contract: web/src/features/datasets/assistant/types.ts. Events:

    event: status    data: {"text": "Reading the paper…"}
    event: text      data: {"delta": "…"}
    event: thinking  data: {"delta": "…"}       (only when the request asks)
    event: proposal  data: Proposal
    event: done      data: {}
    event: error     data: {"message": "…"}     (then the stream ends)

The assistant runs on proposer-llm (github.com/daviddamilola/proposer), which
brings the turn loop, the model clients and the readers (papers, folder
listings, tables, URL checks). What is specific to Tersect Browser is this
repository's pack, tbpipeline/assistant_pack: what the model is told about
the wizard form and the propose tools that map onto it. This module mounts
the pack in the builder under the builder's own setting names.

The model runs on an OpenAI-compatible endpoint on this server or its network
(TB_ASSISTANT_URL), so no paper, file name or genotype is sent to an outside
model service. It may only read and propose. Proposals are checked before
they are shown and are applied, if at all, by the user in the form, where the
usual validation runs. Nothing here writes a draft or starts a build.

A server with no GPU for a local model can fall back to Claude instead:

    TB_ASSISTANT_CLAUDE_API_KEY   an Anthropic API key (or ANTHROPIC_API_KEY)
    TB_ASSISTANT_CLAUDE_MODEL     default claude-haiku-5-5

Claude is used only when TB_ASSISTANT_URL is not set, and only for a master
user (auth.py): it costs the operator money for every turn, and the
conversation and whatever the assistant reads (paper text, file names,
table rows) are sent to Anthropic. The panel says so. An admin has the
assistant when it runs on the local model, and not otherwise.

Without the proposer-llm package the builder still runs: the assistant is
reported as off (/api/config) and POST /api/assistant answers 503.
"""
import os

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from . import auth

try:
    from proposer import engine, llm, server, settings

    from .. import assistant_pack
except ImportError:          # the package is not installed in this environment
    server = None
try:
    from proposer import claude
except ImportError:          # a proposer-llm from before it had a Claude backend
    claude = None

router = APIRouter()
LOCAL, CLAUDE = 'local', 'claude'
CLAUDE_ONLY_FOR_MASTER = ('On this server the assistant runs on Claude, which only a '
                          'master user may use.')

if server is not None:
    # TB_ASSISTANT_URL, _MODEL, _API_KEY, _TIMEOUT, _CONTEXT_CHARS, _REASONING,
    # _THINKING_EFFORT and _CLAUDE_* stand for proposer's PROPOSER_* settings;
    # the URL guard follows the builder's own switch.
    settings.alias('TB_ASSISTANT_', ALLOW_PRIVATE_URLS='TB_BUILDER_ALLOW_PRIVATE_URLS')
    pack = assistant_pack.pack()


def installed() -> bool:
    return server is not None


def local_configured() -> bool:
    return installed() and bool(os.environ.get('TB_ASSISTANT_URL', '').strip())


def claude_configured() -> bool:
    return installed() and claude is not None and claude.configured()


def provider(role: str | None = None) -> str | None:
    """Where the assistant runs for someone in `role`: 'local', 'claude', or
    None when they have no assistant. The local model comes first; Claude is
    the fallback, for a master only."""
    if local_configured():
        return LOCAL
    if claude_configured() and role == auth.MASTER:
        return CLAUDE
    return None


def enabled(role: str | None = None) -> bool:
    """Whether the panel should be offered to someone in `role`."""
    return provider(role) is not None


def model(role: str | None = None) -> str | None:
    """The model the assistant uses for someone in `role`, if they have one."""
    where = provider(role)
    if where is None:
        return None
    return claude.model() if where == CLAUDE else llm.model()


@router.post('/assistant')
async def post_assistant(request: Request):
    if not installed():
        raise HTTPException(503, 'The dataset assistant is not installed on this server '
                                 '(pip install proposer-llm).')
    where = provider(auth.role(request))
    if where is None:
        if claude_configured():
            raise HTTPException(403, CLAUDE_ONLY_FOR_MASTER)
        raise HTTPException(503, 'The assistant is not configured on this server (set '
                                 'TB_ASSISTANT_URL to an OpenAI-compatible endpoint, e.g. '
                                 'a local Ollama, or TB_ASSISTANT_CLAUDE_API_KEY and '
                                 'TB_MASTER_PASSWORD for Claude).')
    try:
        body = engine.Request.model_validate(await request.json())
    except ValueError as error:      # not JSON, or not the request's shape
        raise HTTPException(422, str(error))
    try:
        engine.history(body)         # 400 before the stream starts
    except engine.BadRequest as error:
        raise HTTPException(400, str(error))
    # The pack decides by this what it may add to the turn (its find-the-data
    # skill is for Claude). Set here, whatever the client sent.
    body.context['provider'] = where
    # A proposer-llm from before it had backends takes no third argument.
    stream = (server.event_stream(pack, body, claude) if where == CLAUDE
              else server.event_stream(pack, body))
    return StreamingResponse(stream,
                             media_type='text/event-stream',
                             headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})
