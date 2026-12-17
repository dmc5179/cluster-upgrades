"""A deliberately small YAML reader for OpenShift mirror-set manifests.

Supported YAML is limited to multi-document streams containing indentation-based
block mappings and sequences, ``- key: value`` sequence mappings, comments, and
plain/single/double-quoted scalar values.  JSON is accepted directly.

Flow collections, anchors/aliases, tags, directives, merge keys, block scalars,
explicit keys, and tabs used for indentation are rejected.  This is not a
general-purpose YAML implementation: unsupported constructs fail with
``YAMLError`` instead of being guessed at.
"""

import json
import re
from typing import Any, List, Tuple


class YAMLError(ValueError):
    """Raised when input is invalid or outside yamlmini's supported subset."""


def loads(text: str) -> List[Any]:
    """Return documents from a JSON value or supported YAML stream."""
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return _load_yaml(text)
    return [value]


def load(path: str) -> List[Any]:
    with open(path, "r", encoding="utf-8") as stream:
        return loads(stream.read())


def _load_yaml(text: str) -> List[Any]:
    documents: List[List[Tuple[int, str, int]]] = [[]]
    for number, raw in enumerate(text.splitlines(), 1):
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise YAMLError(f"line {number}: tabs are not supported for indentation")
        content = _strip_comment(raw).rstrip()
        if not content.strip():
            continue
        stripped = content.strip()
        if stripped in ("---", "..."):
            if stripped == "---" and documents[-1]:
                documents.append([])
            continue
        if stripped.startswith("%"):
            raise YAMLError(f"line {number}: YAML directives are not supported")
        indent = len(content) - len(content.lstrip(" "))
        documents[-1].append((indent, content[indent:], number))

    result: List[Any] = []
    for lines in documents:
        if not lines:
            continue
        if lines[0][0] != 0:
            raise YAMLError(f"line {lines[0][2]}: document must start at indentation zero")
        value, position = _parse_block(lines, 0, 0)
        if position != len(lines):
            raise YAMLError(f"line {lines[position][2]}: unexpected indentation")
        result.append(value)
    return result


def _parse_block(lines, position: int, indent: int):
    if position >= len(lines) or lines[position][0] != indent:
        line = lines[position][2] if position < len(lines) else "end of input"
        raise YAMLError(f"line {line}: expected indentation {indent}")
    if lines[position][1] == "-" or lines[position][1].startswith("- "):
        return _parse_sequence(lines, position, indent)
    return _parse_mapping(lines, position, indent)


def _parse_mapping(lines, position: int, indent: int):
    result = {}
    while position < len(lines) and lines[position][0] == indent:
        text, number = lines[position][1], lines[position][2]
        if text == "-" or text.startswith("- "):
            break
        key_text, value_text = _split_mapping(text, number)
        key = _scalar(key_text.strip(), number, key=True)
        if not isinstance(key, str) or not key:
            raise YAMLError(f"line {number}: mapping keys must be non-empty strings")
        if key in result:
            raise YAMLError(f"line {number}: duplicate mapping key {key!r}")
        position += 1
        if value_text.strip():
            result[key] = _scalar(value_text.strip(), number)
        elif position < len(lines) and (lines[position][0] > indent or
                                        (lines[position][0] == indent and
                                         (lines[position][1] == "-" or
                                          lines[position][1].startswith("- ")))):
            child_indent = lines[position][0]
            result[key], position = _parse_block(lines, position, child_indent)
        else:
            result[key] = None
    return result, position


def _parse_sequence(lines, position: int, indent: int):
    result = []
    while position < len(lines) and lines[position][0] == indent:
        text, number = lines[position][1], lines[position][2]
        if text != "-" and not text.startswith("- "):
            break
        item = text[1:].strip()
        position += 1
        if not item:
            if position < len(lines) and lines[position][0] > indent:
                value, position = _parse_block(lines, position, lines[position][0])
            else:
                value = None
            result.append(value)
            continue
        colon = _mapping_colon(item)
        if colon is None:
            result.append(_scalar(item, number))
            if position < len(lines) and lines[position][0] > indent:
                raise YAMLError(f"line {lines[position][2]}: scalar sequence item cannot have children")
            continue

        key_text, value_text = item[:colon], item[colon + 1 :]
        key = _scalar(key_text.strip(), number, key=True)
        if not isinstance(key, str) or not key:
            raise YAMLError(f"line {number}: mapping keys must be non-empty strings")
        mapping = {}
        if value_text.strip():
            mapping[key] = _scalar(value_text.strip(), number)
        elif position < len(lines) and lines[position][0] > indent:
            child_indent = lines[position][0]
            mapping[key], position = _parse_block(lines, position, child_indent)
        else:
            mapping[key] = None

        if position < len(lines) and lines[position][0] > indent:
            continuation_indent = lines[position][0]
            continuation, position = _parse_mapping(lines, position, continuation_indent)
            for extra_key, extra_value in continuation.items():
                if extra_key in mapping:
                    raise YAMLError(f"line {number}: duplicate mapping key {extra_key!r}")
                mapping[extra_key] = extra_value
        result.append(mapping)
    return result, position


def _strip_comment(line: str) -> str:
    quote = None
    escaped = False
    index = 0
    while index < len(line):
        char = line[index]
        if quote == '"':
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif quote == "'":
            if char == "'":
                if index + 1 < len(line) and line[index + 1] == "'":
                    index += 1
                else:
                    quote = None
        elif char in "'\"" and _can_start_quote(line, index):
            quote = char
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index]
        index += 1
    if quote:
        raise YAMLError("unterminated quoted scalar")
    return line


def _mapping_colon(text: str):
    quote = None
    escaped = False
    index = 0
    while index < len(text):
        char = text[index]
        if quote == '"':
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif quote == "'":
            if char == "'":
                if index + 1 < len(text) and text[index + 1] == "'":
                    index += 1
                else:
                    quote = None
        elif char in "'\"" and _can_start_quote(text, index):
            quote = char
        elif char == ":" and (index + 1 == len(text) or text[index + 1].isspace()):
            return index
        index += 1
    return None


def _can_start_quote(text: str, index: int) -> bool:
    """Quotes delimit scalars only at a scalar boundary, not in plain words."""
    preceding = text[:index].rstrip()
    return not preceding or preceding.endswith(":") or preceding.endswith("-")


def _split_mapping(text: str, number: int):
    colon = _mapping_colon(text)
    if colon is None:
        raise YAMLError(f"line {number}: expected 'key: value' mapping")
    return text[:colon], text[colon + 1 :]


def _scalar(value: str, number: int, key: bool = False):
    if not value:
        return "" if key else None
    if value[0] == '"':
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise YAMLError(f"line {number}: invalid double-quoted scalar: {exc.msg}") from exc
        if not isinstance(parsed, str):
            raise YAMLError(f"line {number}: expected a quoted string")
        return parsed
    if value[0] == "'":
        if len(value) < 2 or value[-1] != "'":
            raise YAMLError(f"line {number}: unterminated single-quoted scalar")
        return value[1:-1].replace("''", "'")
    if value[0] in "[{&*!|>":
        raise YAMLError(f"line {number}: unsupported YAML syntax in {value!r}")
    if value.startswith("<<:"):
        raise YAMLError(f"line {number}: YAML merge keys are not supported")
    if re.search(r"\s[&*!][^ ]", value):
        raise YAMLError(f"line {number}: YAML anchors, aliases, and tags are not supported")
    if key:
        return value
    lowered = value.lower()
    if lowered in ("null", "~"):
        return None
    if lowered in ("true", "false"):
        return lowered == "true"
    if re.fullmatch(r"[-+]?(0|[1-9][0-9]*)", value):
        return int(value)
    if re.fullmatch(r"[-+]?(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?", value):
        return float(value)
    return value
