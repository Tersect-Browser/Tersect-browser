"""A login for the builder: who may add, change and delete datasets.

    GET  /api/session   {required, authenticated, username, role}
    POST /api/login     {username, password} -> a session cookie
    POST /api/logout

Three kinds of visitor:

    not signed in   views datasets. The browser's viewer never calls the
                    builder, so a public site stays fully readable.
    admin           everything the builder does: drafts, uploads, builds,
                    deleting, the server folder, and the assistant when it
                    runs on this server's own model.
    master          the same, and may use what costs the operator money or
                    sends data off the server: the assistant on Claude
                    (assistant.py).

Off unless a password is set: the builder is then open to whoever can reach
it, as on a laptop or behind a site-wide password, and nobody is a master.
With one set, every request is refused unless it carries a valid session or
is one of the few public ones below. That is decided here, in one place and
by default, so that a route added later is protected without anyone
remembering to.

    TB_ADMIN_USER       user name of the admin login (default "admin")
    TB_ADMIN_PASSWORD   its password; setting it switches the login on
    TB_MASTER_USER      user name of the master login (default "master")
    TB_MASTER_PASSWORD  its password; setting it creates the master login
                        (and switches the login on)
    TB_SESSION_SECRET   signs the cookie. Default: derived from the
                        passwords, so sessions survive a restart and end
                        when a password changes.
    TB_SESSION_HOURS    how long a session lasts (default 12)

The session is a signed cookie (no server-side store): user name, role and
expiry, with an HMAC-SHA256 over them. It is HttpOnly and SameSite=Strict,
which is also what keeps another site from using it (no separate CSRF token).
"""
import base64
import hashlib
import hmac
import json
import os
import threading
import time

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel
from starlette.responses import JSONResponse

COOKIE = 'tb_session'

# Reachable without a session: the login itself, and what the web app asks
# before it knows who is there.
PUBLIC = {
    ('GET', '/api/session'),
    ('POST', '/api/login'),
    ('POST', '/api/logout'),
    ('GET', '/api/config'),
}

# Wrong passwords are slowed down per client: after MAX_FAILURES within
# WINDOW seconds further attempts are refused until the window has passed.
MAX_FAILURES = 5
WINDOW = 300

router = APIRouter()
_failures: dict[str, list[float]] = {}
_lock = threading.Lock()


MASTER, ADMIN = 'master', 'admin'
# In the order a login is tried: with the same user name and password for
# both, the higher role wins.
ROLES = (MASTER, ADMIN)


def username(role: str = ADMIN) -> str:
    return os.environ.get('TB_%s_USER' % role.upper(), '').strip() or role


def password(role: str = ADMIN) -> str:
    return os.environ.get('TB_%s_PASSWORD' % role.upper(), '')


def required() -> bool:
    return any(password(role) for role in ROLES)


def _secret() -> bytes:
    given = os.environ.get('TB_SESSION_SECRET', '')
    if given:
        return given.encode()
    # Without a master login this is what it was before there were roles, so
    # adding the code does not end anyone's session.
    material = password(ADMIN).encode()
    if password(MASTER):
        material += b'\0master:' + password(MASTER).encode()
    return hashlib.sha256(b'tersect-session:' + material).digest()


def _hours() -> float:
    try:
        return max(0.1, float(os.environ.get('TB_SESSION_HOURS', '12')))
    except ValueError:
        return 12.0


def _sign(payload: bytes) -> str:
    return hmac.new(_secret(), payload, hashlib.sha256).hexdigest()


def issue(user: str, now: float | None = None, role: str = ADMIN) -> tuple[str, int]:
    """A session token for `user` in `role`, and its lifetime in seconds."""
    lifetime = int(_hours() * 3600)
    expires = int((now if now is not None else time.time()) + lifetime)
    # No "=" padding: a cookie value with one is sent in quotes.
    payload = base64.urlsafe_b64encode(
        json.dumps({'u': user, 'e': expires, 'r': role}).encode()).rstrip(b'=')
    return '%s.%s' % (payload.decode(), _sign(payload)), lifetime


def session(token: str | None, now: float | None = None) -> tuple[str, str] | None:
    """(user name, role) a token was issued to, or None if it is not valid now."""
    if not token or '.' not in token:
        return None
    payload, _, signature = token.rpartition('.')
    if not hmac.compare_digest(_sign(payload.encode()), signature):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        expires, user = float(data['e']), str(data['u'])
        role = str(data.get('r', ADMIN))     # tokens from before there were roles
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if expires < (now if now is not None else time.time()):
        return None
    # A session of a login that has since been renamed or removed is no longer one.
    if role not in ROLES or not password(role) or user != username(role):
        return None
    return user, role


def verify(token: str | None, now: float | None = None) -> str | None:
    """The user name a token was issued to, or None if it is not valid now."""
    found = session(token, now)
    return found[0] if found else None


def _cookie_value(scope) -> str | None:
    for name, value in scope.get('headers') or []:
        if name == b'cookie':
            for part in value.decode('latin-1').split(';'):
                key, _, found = part.strip().partition('=')
                if key == COOKIE:
                    # Some clients send the value back in the quotes it came in.
                    return found.strip('"')
    return None


def role(request: Request) -> str | None:
    """The role of whoever sent the request: 'master', 'admin' or None (not
    signed in, or a server without a login, where nobody has a role)."""
    found = session(request.cookies.get(COOKIE)) if required() else None
    return found[1] if found else None


def _client(request: Request) -> str:
    # Behind the proxy every request comes from the proxy; it passes the
    # visitor's address on. Only used to slow down guessing.
    forwarded = request.headers.get('x-forwarded-for', '').split(',')[0].strip()
    return forwarded or (request.client.host if request.client else 'unknown')


def _recent_failures(client: str, now: float) -> list[float]:
    recent = [at for at in _failures.get(client, []) if now - at < WINDOW]
    if recent:
        _failures[client] = recent
    else:
        _failures.pop(client, None)
    return recent


class Protect:
    """ASGI middleware: refuses builder requests without a session when the
    login is on. Plain ASGI rather than a response-wrapping middleware, so
    that the event streams (build progress, the assistant) pass untouched."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or not required():
            return await self.app(scope, receive, send)
        method = scope['method'].upper()
        if method == 'HEAD':
            method = 'GET'
        path = scope['path'].rstrip('/') or '/'
        if method == 'OPTIONS' or (method, path) in PUBLIC \
                or verify(_cookie_value(scope)):
            return await self.app(scope, receive, send)
        response = JSONResponse({'detail': 'Sign in to manage datasets.'}, status_code=401)
        return await response(scope, receive, send)


class Login(BaseModel):
    username: str
    password: str


def _state(found: tuple[str, str] | None) -> dict:
    user, role = found or (None, None)
    return {'required': required(), 'authenticated': found is not None,
            'username': user, 'role': role}


@router.get('/session')
def get_session(request: Request):
    return _state(session(request.cookies.get(COOKIE)) if required() else None)


@router.post('/login')
def post_login(body: Login, request: Request, response: Response):
    if not required():
        raise HTTPException(400, 'This server has no login.')
    client, now = _client(request), time.time()
    with _lock:
        if len(_recent_failures(client, now)) >= MAX_FAILURES:
            raise HTTPException(429, 'Too many attempts. Try again in a few minutes.')
    # Every login is compared in full whatever the others say, in constant time.
    matched = None
    for candidate in reversed(ROLES):       # so that the first of ROLES wins
        good_user = hmac.compare_digest(body.username.strip().encode(),
                                        username(candidate).encode())
        good_password = hmac.compare_digest(body.password.encode(),
                                            password(candidate).encode())
        if good_user and good_password and password(candidate):
            matched = candidate
    if matched is None:
        with _lock:
            _failures.setdefault(client, []).append(now)
        raise HTTPException(401, 'Wrong user name or password.')
    with _lock:
        _failures.pop(client, None)
    token, lifetime = issue(username(matched), now, matched)
    secure = request.headers.get('x-forwarded-proto', request.url.scheme) == 'https'
    response.set_cookie(COOKIE, token, max_age=lifetime, path='/', httponly=True,
                        samesite='strict', secure=secure)
    return _state((username(matched), matched))


@router.post('/logout')
def post_logout(response: Response):
    response.delete_cookie(COOKIE, path='/')
    return _state(None)
