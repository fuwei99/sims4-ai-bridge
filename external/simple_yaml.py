#!/usr/bin/env python3
"""Tiny YAML-subset parser (stdlib only) for roster.yaml / routines.yaml.

The project deliberately has no PyYAML dependency (the target machine does not
ship it), so this module understands just the subset we author by hand:

* nested mappings by indentation (2 spaces)
* block lists (``- item`` and ``- key: value`` with following keys aligned)
* scalars: quoted / bare strings, ints, floats, true/false/yes/no/on/off, null/~
* flow lists ``[a, b]`` and flow maps ``{a: 1, b: x}``
* ``#`` comments and blank lines, optional leading ``---``
* JSON documents are accepted as-is (``json.loads`` first if it starts with ``{``)

Unsupported YAML features (anchors, multi-line block scalars, tags, multi-doc)
raise :class:`YamlError` with the offending line number instead of failing
silently.
"""

import json
import re

__all__ = ['YamlError', 'parse', 'load_file']


class YamlError(ValueError):
    pass


_INT_RE = re.compile(r'^[-+]?\d+$')
_FLOAT_RE = re.compile(r'^[-+]?(\d+\.\d*|\.\d+)([eE][-+]?\d+)?$|^[-+]?\d+[eE][-+]?\d+$')
_BOOL_TRUE = ('true', 'yes', 'on')
_BOOL_FALSE = ('false', 'no', 'off')
_NULLS = ('null', '~', '')


def _strip_comment(line):
    """Remove a trailing ``# comment`` that is not inside quotes."""
    out = []
    quote = None
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            out.append(ch)
            if ch == quote:
                if quote == "'" and i + 1 < len(line) and line[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                quote = None
            elif ch == '\\' and quote == '"' and i + 1 < len(line):
                out.append(line[i + 1])
                i += 2
                continue
        else:
            if ch in ('"', "'"):
                quote = ch
                out.append(ch)
            elif ch == '#' and (i == 0 or line[i - 1] in ' \t'):
                break
            else:
                out.append(ch)
        i += 1
    return ''.join(out).rstrip()


def _tokenize(text):
    lines = []
    for number, raw in enumerate(text.splitlines(), 1):
        raw = raw.replace('\t', '    ') if '\t' in raw[: len(raw) - len(raw.lstrip())] else raw
        stripped = _strip_comment(raw)
        if not stripped.strip():
            continue
        content = stripped.lstrip(' ')
        if content in ('---', '...'):
            continue
        indent = len(stripped) - len(content)
        lines.append((number, indent, content))
    return lines


def _find_colon(text):
    """Index of the first ``:`` (followed by space or EOL) outside quotes/brackets."""
    quote = None
    depth = 0
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
            elif ch == '\\' and quote == '"':
                continue
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch in '[{':
            depth += 1
        elif ch in ']}':
            depth -= 1
        elif ch == ':' and depth == 0:
            if i + 1 == len(text) or text[i + 1] in ' \t':
                return i
    return -1


def _split_flow(text):
    parts = []
    quote = None
    depth = 0
    current = []
    for ch in text:
        if quote:
            current.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
            current.append(ch)
        elif ch in '[{':
            depth += 1
            current.append(ch)
        elif ch in ']}':
            depth -= 1
            current.append(ch)
        elif ch == ',' and depth == 0:
            parts.append(''.join(current).strip())
            current = []
        else:
            current.append(ch)
    tail = ''.join(current).strip()
    if tail or parts:
        parts.append(tail)
    return parts


def _unquote(text, number):
    if len(text) >= 2 and text[0] == text[-1] == '"':
        try:
            return json.loads(text)
        except Exception:
            return text[1:-1].replace('\\"', '"').replace('\\\\', '\\')
    if len(text) >= 2 and text[0] == text[-1] == "'":
        return text[1:-1].replace("''", "'")
    if text and text[0] in ('"', "'"):
        raise YamlError('line %d: unterminated quoted string: %s' % (number, text))
    return text


def _parse_scalar(text, number):
    text = text.strip()
    if not text:
        return None
    if text[0] in ('"', "'"):
        return _unquote(text, number)
    if text.startswith('['):
        if not text.endswith(']'):
            raise YamlError('line %d: unterminated flow list' % number)
        inner = text[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part, number) for part in _split_flow(inner)]
    if text.startswith('{'):
        if not text.endswith('}'):
            raise YamlError('line %d: unterminated flow map' % number)
        inner = text[1:-1].strip()
        result = {}
        if not inner:
            return result
        for part in _split_flow(inner):
            idx = _find_colon(part)
            if idx < 0:
                raise YamlError('line %d: flow map entry needs key: value (%r)' % (number, part))
            key = _unquote(part[:idx].strip(), number)
            result[key] = _parse_scalar(part[idx + 1:], number)
        return result
    if text[0] in ('|', '>', '&', '*', '!'):
        raise YamlError('line %d: unsupported YAML feature %r (anchors/blocks/tags are not supported)'
                        % (number, text[:12]))
    low = text.lower()
    if low in _NULLS:
        return None
    if low in _BOOL_TRUE:
        return True
    if low in _BOOL_FALSE:
        return False
    if _INT_RE.match(text):
        return int(text)
    if _FLOAT_RE.match(text):
        return float(text)
    return text


def _parse_map(lines, i, indent, initial=None):
    result = initial if initial is not None else {}
    while i < len(lines):
        number, line_indent, content = lines[i]
        if line_indent < indent:
            break
        if line_indent > indent:
            raise YamlError('line %d: unexpected indentation (expected %d, got %d)'
                            % (number, indent, line_indent))
        if content.startswith('- ') or content == '-':
            break
        idx = _find_colon(content)
        if idx < 0:
            raise YamlError('line %d: expected "key: value", got %r' % (number, content))
        key = _unquote(content[:idx].strip(), number)
        rest = content[idx + 1:].strip()
        i += 1
        if rest:
            result[key] = _parse_scalar(rest, number)
        else:
            if i < len(lines) and lines[i][1] > indent:
                value, i = _parse_block(lines, i, lines[i][1])
                result[key] = value
            else:
                result[key] = None
    return result, i


def _parse_list(lines, i, indent):
    items = []
    while i < len(lines):
        number, line_indent, content = lines[i]
        if line_indent < indent:
            break
        if line_indent > indent:
            raise YamlError('line %d: unexpected indentation (expected %d, got %d)'
                            % (number, indent, line_indent))
        if not (content.startswith('- ') or content == '-'):
            break
        rest = content[1:].strip()
        i += 1
        if not rest:
            if i < len(lines) and lines[i][1] > indent:
                value, i = _parse_block(lines, i, lines[i][1])
                items.append(value)
            else:
                items.append(None)
            continue
        idx = _find_colon(rest)
        if idx >= 0 and not rest.startswith(('"', "'", '[', '{')):
            # inline start of a mapping: "- key: value"
            key = _unquote(rest[:idx].strip(), number)
            tail = rest[idx + 1:].strip()
            entry = {}
            map_indent = indent + 2
            if tail:
                entry[key] = _parse_scalar(tail, number)
            elif i < len(lines) and lines[i][1] > map_indent:
                value, i = _parse_block(lines, i, lines[i][1])
                entry[key] = value
            else:
                entry[key] = None
            if i < len(lines) and lines[i][1] > indent:
                if lines[i][1] < map_indent:
                    raise YamlError('line %d: unexpected indentation in list item' % lines[i][0])
                entry, i = _parse_map(lines, i, lines[i][1], initial=entry)
            items.append(entry)
        else:
            items.append(_parse_scalar(rest, number))
            if i < len(lines) and lines[i][1] > indent:
                raise YamlError('line %d: unexpected indentation after list item' % lines[i][0])
    return items, i


def _parse_block(lines, i, indent):
    content = lines[i][2]
    if content.startswith('- ') or content == '-':
        return _parse_list(lines, i, indent)
    return _parse_map(lines, i, indent)


def parse(text):
    """Parse YAML-subset *text* into Python objects (dict / list / scalars)."""
    if not isinstance(text, str):
        raise YamlError('parse() expects a string')
    stripped = text.lstrip()
    if stripped.startswith('{') or stripped.startswith('['):
        try:
            return json.loads(text)
        except Exception:
            pass  # fall through: could still be YAML flow style
    lines = _tokenize(text)
    if not lines:
        return None
    value, index = _parse_block(lines, 0, lines[0][1])
    if index < len(lines):
        number, _indent, content = lines[index]
        raise YamlError('line %d: could not parse %r' % (number, content))
    return value


def load_file(path):
    with open(path, 'r', encoding='utf-8') as fh:
        return parse(fh.read())
