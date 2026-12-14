"""Local launch arguments, base identity and private startup redaction."""
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlsplit


REDACTOR = ContextVar('testpilot_startup_redactor', default=None)
_URL = re.compile(r'^https?://', re.I)
# Also cover resource URLs in platform diagnostics, not just the publication URL.
# Native error text can contain a decoded URL, including spaces and quoted
# OData expressions. The end of its query is not necessarily the next quote
# or space. Conservatively hide the remainder of that diagnostic line.
_URL_QUERY = re.compile(r'(?i)(\bhttps?://[^\s<>"?#]*|/[^\s<>"?#]*)([?#])[^\r\n]*')
_URL_AUTH = re.compile(r'(?i)(https?://)[^/?#\s<>"]+@')
_LAUNCH_EXE = re.compile(r'(?i)\b1cv8c?(?:\.exe)?\b')
_LAUNCH_MODE = re.compile(r'(?i)\benterprise\b')
_LAUNCH_PORT = re.compile(r'(?i)[/-](?:testclient\b|tport)')


class ConfigError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def url_base(base):
    return isinstance(base, str) and _URL.match(base) is not None


def safe_urls(text):
    # Query/fragment can themselves contain @; remove those before userinfo.
    text = _URL_QUERY.sub(r'\1\2***', text)
    return _URL_AUTH.sub(r'\1***@', text)


class BaseSpec:
    def __init__(self, base, server=False):
        if not isinstance(base, str) or not base.strip() or ('\0' in base and not url_base(base)):
            raise ConfigError('invalid_arguments', 'Specify a nonempty infobase path, server address or publication URL.')
        self.mode = 'ws' if url_base(base) else 'server' if server else 'file'
        self.value = base
        self.url = None
        if self.mode == 'ws':
            if server:
                raise ConfigError('conflicting_base_arguments', 'A publication URL cannot be used with server=true.')
            try:
                parsed = urlsplit(base)
                if (any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in base)
                        or not parsed.hostname or parsed.username is not None or parsed.password is not None
                        or '#' in base or '\\' in parsed.netloc or parsed.netloc.endswith(':')
                        or parsed.port is not None and not 1 <= parsed.port <= 65535):
                    raise ValueError()
            except ValueError:
                raise ConfigError('invalid_base_url', 'Use an HTTP(S) publication URL with a host and valid port, '
                                  'without userinfo, whitespace or a fragment. Supply credentials separately.') from None
            self.url = parsed

    @property
    def argument(self):
        return {'file': '/F', 'server': '/S', 'ws': '/WS'}[self.mode] + self.value

    @property
    def display(self):
        return self.value.split('?', 1)[0] + '?***' if self.url is not None and '?' in self.value else self.value

    def database_key(self):
        if self.mode == 'file':
            return 'file:' + os.path.normcase(str(Path(self.value).expanduser().resolve()))
        if self.mode == 'server':
            return 'server:' + self.value.strip().replace('/', '\\').casefold()
        url = self.url
        identity = (url.scheme, url.hostname, url.port or (443 if url.scheme == 'https' else 80),
                    url.path, '?' in self.value, url.query)
        return 'ws:' + hashlib.sha256(json.dumps(identity, ensure_ascii=True).encode('ascii')).hexdigest()


def database_key(base, server=False):
    return BaseSpec(os.fspath(base), server).database_key()


# The scanner recognizes launch selectors/output and credential-bearing switches.
# Longer documented switches take precedence over /F, /S, /P, /N and /C.
# Suboptions of Proxy and HttpsCert/CA belong to their group, not the base.
_VALUES = frozenset('ibconnectionstring ibname ws wsn wsp f s p n c out execute proxy httpscert httpsca '
                    'slev sregmode filedialogfilterformat debugurl debuggerurl '
                    'l vl zp tport testclient testmanager testclientid testclientname '
                    'logui loguibrowser loadcfg dumpcfg updatecfg dumpib restoreib '
                    'addinfobase connectionstring appautoapprove launchparam'.split())
_FLAGS = frozenset('disablestartupdialogs disablestartupmessages disableunrecoverableerrormessage '
                   'disablehwlicenses disablemodal disableasync forceuseoflocalprocessing '
                   'wsa debug http thinclient fullclient testclient testmanager '
                   'safemode filedialogscompatibilitymode sso pws saonrestart clearcache '
                   'httpsforcesslv3 httpsforcetls1_0 forceuseoftcpexchange'.split())
_SELECTORS = frozenset({'f', 's', 'ws', 'ibname', 'ibconnectionstring'})
_GROUPS = {'proxy': {'phost', 'pport', 'puser', 'ppwd', 'purl', 'puseauth'},
           'httpscert': {'file', 'pwd', 'win', 'select', 'store', 'subject'},
           'httpsca': {'file', 'pwd', 'win', 'store'}}
_OPTIONS = sorted(_VALUES | _FLAGS, key=len, reverse=True)


def _option(arg, options):
    if len(arg) < 2 or arg[0] not in '/-':
        return None, ''
    body = arg[1:]
    lower = body.lower()
    for name in options:
        if lower.startswith(name):
            return name, body[len(name):].lstrip().lstrip('=')
    return None, ''


def _group_options(value, group):
    """Split only documented suboptions, honoring quotes in grouped argv."""
    options = sorted(_GROUPS[group], key=len, reverse=True)
    value = value.strip()
    if not value:
        return []
    segments, start, quoted = [], 0, False
    for i, char in enumerate(value):
        if char == '"':
            quoted = not quoted
        elif not quoted and i > 0 and value[i - 1].isspace() and char in '/-' and _option(value[i:], options)[0]:
            segments.append(value[start:i].rstrip())
            start = i
    segments.append(value[start:].rstrip())
    return [(name, val) for segment in segments if (part := _option(segment, options))[0] is not None
            for name, val in (part,)]


def scan(extra_args):
    """Return recognized switches and values without rewriting the caller's argv."""
    args = [str(arg) for arg in extra_args or ()]
    result = []
    i, group = 0, None
    while i < len(args):
        arg = args[i]
        i += 1
        suboptions = _group_options(arg, group) if group else []
        if suboptions and _option(arg, sorted(_GROUPS[group], key=len, reverse=True))[0] is not None:
            for ordinal, (name, value) in enumerate(suboptions):
                if not value and i < len(args) and ordinal == len(suboptions) - 1 and name not in ('win', 'select', 'puseauth'):
                    value, i = args[i], i + 1
                result.append((group + '.' + name, value))
            continue
        group = None
        name, value = _option(arg, _OPTIONS)
        if name is None:
            continue
        if name in _GROUPS:
            group = name
            # Platform syntax also permits a single argv token containing the
            # suboption string (rather than separate -PPwd/-pwd tokens).
            nested = _group_options(value, name)
            result.extend((name + '.' + sub, val) for sub, val in nested)
            if not value and i < len(args) and not args[i].startswith(('/', '-')):
                nested = _group_options(args[i], name)
                i += 1
                result.extend((name + '.' + sub, val) for sub, val in nested)
        elif name == 'slev' and not value and i < len(args) and args[i] in ('0', '1', '2'):
            value, i = args[i], i + 1
        elif name != 'slev' and name in _VALUES and name not in _FLAGS and not value and i < len(args):
            value, i = args[i], i + 1
        result.append((name, value))
    return result


def validate_launch(base, server=False, extra_args=None):
    spec = BaseSpec(base, server)
    if spec.mode == 'ws' and any(name in _SELECTORS for name, _ in scan(extra_args)):
        raise ConfigError('conflicting_base_arguments', 'Use only base to select the publication; remove the extra base selector.')
    return spec


class Redactor:
    """Secrets live only in this request/capture; never serialize this object."""
    def __init__(self, arguments):
        secrets = set()

        def add(value):
            if isinstance(value, str) and value:
                for v in (value, unquote(value), quote(value, safe=''), quote_plus(value),
                          value.strip('"')):
                    if v:
                        secrets.add(v)

        add(arguments.get('password'))
        for name, value in scan(arguments.get('extra_args')):
            if name in ('p', 'wsp', 'proxy.ppwd', 'httpscert.pwd', 'httpsca.pwd', 'c'):
                add(value)
        # Query values and userinfo are private even if the supplied URL is invalid.
        urls = [arguments.get('base')] + [v for _, v in scan(arguments.get('extra_args'))]
        for value in urls:
            if not url_base(value):
                continue
            try:
                url = urlsplit(value)
                add(url.username)
                add(url.password)
                add(url.query)
                for raw_part in url.query.split('&'):
                    name, separator, value = raw_part.partition('=')
                    if separator:
                        add(value)  # Preserve the original percent-encoding spelling.
                for _, parameter in parse_qsl(url.query, keep_blank_values=True):
                    add(parameter)
            except ValueError:
                add(value)
        self._set_secrets(secrets)

    def _set_secrets(self, secrets):
        self._secrets = tuple(sorted(secrets, key=len, reverse=True))
        self._encoded_patterns = {}
        for secret in self._secrets:
            pieces = re.split(r'(%[0-9a-fA-F]{2})', secret)
            if len(pieces) > 1:
                # Percent escape hex is case-insensitive, the rest of a
                # credential is not. Keep exact case for the ordinary text.
                self._encoded_patterns[secret] = re.compile(''.join(
                    '%' + ''.join('[' + ch.lower() + ch.upper() + ']' if ch.isalpha() else ch for ch in part[1:])
                    if i % 2 else re.escape(part) for i, part in enumerate(pieces)))
        self._replacement = next((marker for marker in ('***', '[redacted]', '•••', '█', '')
                                  if all(secret not in marker for secret in self._secrets)), '')

    def hide_private_path(self, path):
        value = os.fspath(path)
        aliases = {value, value.replace('\\', '/'), value.replace('\\', '\\\\')}
        self._set_secrets(set(self._secrets) | aliases | {quote(v, safe='') for v in aliases})

    def text(self, value, *, left=False, right=False):
        value = value.replace('\0', '')
        if _LAUNCH_EXE.search(value) and _LAUNCH_MODE.search(value) and _LAUNCH_PORT.search(value):
            # A wrapper may echo its entire argv, including arbitrary /C or
            # other application-defined secrets that the CLI scanner cannot know.
            lines = value.splitlines()
            full = {i for i, line in enumerate(lines) if _LAUNCH_EXE.search(line)
                    and _LAUNCH_MODE.search(line) and _LAUNCH_PORT.search(line)}
            if not full:
                value = '[startup command omitted]'  # Ambiguous multiline argv.
            else:
                safe, continuation = [], False
                for i, line in enumerate(lines):
                    if i in full or continuation:
                        if i in full:
                            safe.append('[startup command omitted]')
                        continuation = line.rstrip().endswith(('\\', '^', '`', ','))
                    elif re.match(r'^\s*(?:argv|arguments|command line)\s*[:=]', line, re.I):
                        safe.append('[startup command omitted]')
                        continuation = line.rstrip().endswith(('[', ',', '\\'))
                    else:
                        safe.append(line)
                value = '\n'.join(safe)
        # Head/tail capture may split a credential. Mask a matching partial
        # secret at a clipped boundary, before replacing complete occurrences.
        if left or right:
            for secret in self._secrets:
                bound = min(len(secret) - 1, len(value))
                if left:
                    for n in range(bound, 0, -1):
                        if value.startswith(secret[-n:]):
                            value = self._replacement + value[n:]
                            break
                if right:
                    for n in range(bound, 0, -1):
                        if value.endswith(secret[:n]):
                            value = value[:-n] + self._replacement
                            break
        value = safe_urls(value)
        for secret in self._secrets:
            encoded = self._encoded_patterns.get(secret)
            value = encoded.sub(lambda _: self._replacement, value) if encoded is not None else value.replace(secret, self._replacement)
        return value

    def result(self, value, diagnostic=False):
        if isinstance(value, str):
            return self.text(value) if diagnostic else value
        if isinstance(value, dict):
            structural = {'code', 'stage', 'connection_id', 'platform_output_status', 'output_capture_status',
                          'exit_code_source', 'desktop', 'readiness_check', 'shutdown', 'shutdown_reason',
                          'external_open_mode', 'suggested_action', 'protocol_state', 'exception_type'}
            diagnostics = {'error', 'message', 'connected', 'connect_error', 'cleanup_error', 'platform_error',
                           'diagnostics', 'connection_details', 'details', 'last_error', 'dialog', 'reason'}
            return {k: (safe_urls(v) if k == 'base' and isinstance(v, str) else v if k in structural
                        else self.result(v, diagnostic or k in diagnostics)) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.result(v, diagnostic) for v in value]
        return value

    def arguments(self, value):
        return {k: ('***' if k == 'password' and v else '[omitted]' if k == 'extra_args' and v is not None
                    else self.result(v, True)) for k, v in value.items()}


def redact(value):
    mask = REDACTOR.get()
    return mask.result(value) if mask is not None else value
