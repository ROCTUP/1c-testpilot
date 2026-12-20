"""Resolve the registered Vanessa phrases independently of any running application."""
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
import json
import re

from .syntax import split_keyword


_ARG = re.compile(
    r'''"(?:\\.|""|[^"\\])*"|'(?:\\.|''|[^'\\])*'|\$[^$\r\n]+\$|<[^<>]+>'''
    r'''|(?<![\w.,])[-+]?\d+(?:[.,]\d+)*(?![\w.,])'''
)
_ID = re.compile(r'[\W_]+')


def key(text):
    return _ID.sub('', text.casefold())


def phrase(text, *, keyword=True):
    """Return a literal-word signature and the original arguments in source order."""
    if keyword:
        _, text = split_keyword(text)
    spans = list(_ARG.finditer(text))
    return key(_ARG.sub(' ', text)), tuple(match[0] for match in spans)


@dataclass(frozen=True)
class Entry:
    library: str
    identifier: str
    report_name: str | None = None
    handler: str | None = None

    def reference(self):
        return dict(library=self.library)


class Catalogue:
    def __init__(self, source):
        from .bindings import HANDLERS

        self.version = source['version']
        self.index = {}
        libraries = source['libraries']
        entries = []
        seen = set()
        for library, identifier, signatures, *options in source['entries']:
            if type(library) is not int or not 0 <= library < len(libraries):
                raise ValueError(f'Invalid Vanessa library index for {identifier!r}.')
            pair = (libraries[library], identifier)
            if pair in seen:
                raise ValueError(f'Duplicate Vanessa registration: {pair!r}.')
            seen.add(pair)
            metadata = options[0] if options else {}
            if (len(options) > 1 or not isinstance(metadata, dict)
                    or metadata.keys() - {'handler', 'report_name'}
                    or any(not isinstance(value, str) or not value for value in metadata.values())):
                raise ValueError(f'Invalid Vanessa registration metadata: {pair!r}.')
            entry = Entry(*pair, **metadata)
            if entry.handler is not None and entry.handler not in HANDLERS:
                raise ValueError(f'Unknown Vanessa handler {entry.handler!r} for {pair!r}.')
            entries.append(entry)
            for marker, count in signatures:
                self.index.setdefault((marker, count), []).append(entry)
        self.entries = tuple(entries)

    def match(self, text, *, condition=False, parsed=False):
        marker, args = phrase(text, keyword=not parsed)
        choices = self.index.get((marker, len(args))) or self.index.get((marker, None)) or ()
        if parsed and not choices:
            return self.match(text, condition=condition)
        if condition:
            preferred = next((entry for entry in choices if entry.identifier.endswith('тогда')), None)
            if preferred is not None:
                return preferred, args
        return next(iter(choices), None), args


@lru_cache(maxsize=1)
def stock():
    return Catalogue(json.loads(files(__package__).joinpath('steps.json').read_text(encoding='utf-8')))
