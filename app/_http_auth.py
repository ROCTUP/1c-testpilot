"""Optional private-service HTTP authentication, independent of the 1C protocol."""
import hmac
from itertools import product
import os
import re
import stat


TOKEN_ENV = 'TC1C_HTTP_TOKEN'
FILE_ENV = 'TC1C_HTTP_TOKEN_FILE'
_MAX_BYTES = 4096
_TOKEN = re.compile(rb'[A-Za-z0-9._~+/\-]+=*')


class ConfigError(ValueError):
    pass


def _read_file(path):
    # Check regular-file type before opening, and again on the opened descriptor.
    # A bounded nonblocking open also avoids waiting on a substituted POSIX FIFO.
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            raise ValueError
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0) |
                              getattr(os, 'O_NONBLOCK', 0)), 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError
            value = stream.read(_MAX_BYTES + 6)
        if len(value) > _MAX_BYTES + 5:
            raise ValueError
        value = value.decode('utf-8-sig', errors='strict')
    except (OSError, ValueError, UnicodeError):
        raise ConfigError(f'{FILE_ENV} must name a readable small UTF-8 regular file.') from None
    if value.endswith('\r\n'):
        return value[:-2]
    if value.endswith('\n'):
        return value[:-1]
    return value


def load():
    """Read once when building HTTP, never during stdio or Python API import."""
    value, path = os.environ.get(TOKEN_ENV, ''), os.environ.get(FILE_ENV, '')
    if value and path:
        raise ConfigError(f'Set only one of {TOKEN_ENV} and {FILE_ENV}.')
    if not value and not path:
        return None
    source = FILE_ENV if path else TOKEN_ENV
    if path:
        value = _read_file(path)
    try:
        token = value.encode('ascii')
    except UnicodeError:
        token = b''
    if not 1 <= len(token) <= _MAX_BYTES or not _TOKEN.fullmatch(token):
        raise ConfigError(f'{source} must contain one valid ASCII Bearer token (1..4096 bytes).')
    return StaticVerifier(token)


def consume_environment():
    """Only the dedicated HTTP CLI calls this, after retaining its configuration."""
    for name in (TOKEN_ENV, FILE_ENV):
        os.environ.pop(name, None)


class StaticVerifier:
    def __init__(self, token):
        self._token = token

    async def verify_token(self, candidate):
        from mcp.server.auth.provider import AccessToken
        try:
            value = candidate.encode('ascii')
        except UnicodeError:
            return None
        if not hmac.compare_digest(value, self._token):
            return None
        return AccessToken(token=candidate, client_id='testpilot-static', scopes=[])


_BASE64URL = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'
# secrets.token_urlsafe(32): 43 base64url characters, with just four data bits
# in the final character. The remaining prefix is literal.
_CAPABILITY_PATH = tuple(frozenset(ch) for ch in '/artifacts/') + (frozenset(_BASE64URL),)*42 + (frozenset(_BASE64URL[::4]),)


def _capability_overlap(path):
    """Intersection of a Starlette path template and the capability URL shape.

    Track reachable offsets (only 54 positions), not sample secret values. The
    stock converters are regular languages; for the capability alphabet float
    is equivalent to int, and UUID has 16 possible hyphen layouts. Unknown
    custom converters are conservatively treated as possibly matching.
    """
    from starlette.routing import PARAM_REGEX
    shape = _CAPABILITY_PATH
    size = len(shape)

    def literal(positions, value):
        return {i+len(value) for i in positions if i+len(value)<=size
                and all(ch in shape[i+j] for j,ch in enumerate(value))}

    def endings(start, kind):
        if kind == 'path' or kind not in ('str','int','float','uuid'):
            yield from range(start,size+1)
        elif kind == 'uuid':
            hexes=frozenset('0123456789abcdefABCDEF')
            for hyphens in product((False, True), repeat=4):
                chars=[]
                for width,separator in zip((8,4,4,4,12),(*hyphens,False)):
                    chars.extend([hexes]*width)
                    if separator:chars.append(frozenset('-'))
                if start+len(chars)<=size and all(shape[start+j]&allowed for j,allowed in enumerate(chars)):
                    yield start+len(chars)
        else:
            digits=frozenset('0123456789')
            for i in range(start,size):
                if not (shape[i]-{'/'} if kind=='str' else shape[i]&digits):break
                yield i+1

    reachable={0}; end=0
    for match in PARAM_REGEX.finditer(path):
        reachable=literal(reachable,path[end:match.start()])
        kind=(match.group(2) or ':str')[1:]
        reachable={j for i in reachable for j in endings(i,kind)}
        if not reachable:return False
        end=match.end()
    return size in literal(reachable,path[end:])


def _artifact_collision(route):
    """Detect a higher-priority GET/HEAD route overlapping an actual download."""
    from starlette.routing import Mount, Route
    if not isinstance(route, (Route, Mount)):
        return False
    if isinstance(route, Route) and route.methods is not None and not route.methods.intersection({'GET', 'HEAD'}):
        return False
    path = route.path.rstrip('/')+'/{path:path}' if isinstance(route, Mount) else route.path
    return _capability_overlap(path)


class Gate:
    def __init__(self, app, *, verifier, routes, artifact_route):
        from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
        from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
        from starlette.middleware.authentication import AuthenticationMiddleware
        self.app, self.routes, self.artifact_route = app, routes, artifact_route
        self.protected = AuthenticationMiddleware(AuthContextMiddleware(RequireAuthMiddleware(app, [])),
                                                  backend=BearerAuthBackend(verifier))

    def _artifact_request(self, scope):
        from starlette.routing import Match
        if self.artifact_route is None or scope.get('method') not in ('GET', 'HEAD'):
            return False
        # Respect the real route order, methods and ASGI root_path. Never allow
        # an arbitrary handler just because its URL begins with /artifacts/.
        for route in self.routes:
            if route.matches(scope)[0] is Match.FULL:
                return route is self.artifact_route
        return False

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or self._artifact_request(scope):
            return await self.app(scope, receive, send)
        headers = [v for k, v in scope.get('headers', ()) if k.lower() == b'authorization']
        if len(headers) > 1:
            from starlette.responses import JSONResponse
            response = JSONResponse({'error': 'invalid_token', 'error_description': 'Authentication required'},
                                    status_code=401, headers={'WWW-Authenticate': 'Bearer error="invalid_token"'})
            return await response(scope, receive, send)
        return await self.protected(scope, receive, send)


def install(app, verifier, artifact_route=None):
    if verifier is None:
        return app
    routes = app.routes
    if artifact_route is not None:
        if artifact_route not in routes or any(_artifact_collision(r) for r in routes[:routes.index(artifact_route)]):
            raise ConfigError('The HTTP routes conflict with the artifact download route. Choose a distinct MCP path.')
    app.add_middleware(Gate, verifier=verifier, routes=routes, artifact_route=artifact_route)
    return app
