"""Generate XSD for the supported Kafka adapter YAML profile.

The compiler keeps parsing, semantic types, XSD emission and file publication
separate within this single-file command-line tool.
"""

import argparse
import os
import re
import sys
import tempfile
from collections import defaultdict, deque
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path

import yaml
from lxml import etree


# Validated model and input errors

class SchemaWarning(UserWarning):
    """Warning category for adapter profile adjustments."""


class SchemaError(ValueError):
    """An expected input error with a stable category and source path."""

    def __init__(self, category: str, path: str, message: str):
        self.category = category
        self.path = path
        self.message = message
        super().__init__(f"[{category}] {path}: {message}")


@dataclass(frozen=True)
class SimpleType:
    name: str
    base: str
    facets: tuple[tuple[str, str], ...]
    path: str
    description: str = ""
    declared: bool = True


@dataclass(frozen=True)
class Property:
    name: str
    type_name: str
    lower: int
    upper: int | None
    path: str
    description: str = ""
    nullable: bool = False
    required: bool = False
    min_items: int | None = None  # JSON length for a list represented by repeated XML elements.


@dataclass(frozen=True)
class SchemaUse:
    body: dict
    nullable: bool
    path: str  # Location of the non-null branch in the input.


@dataclass(frozen=True)
class FieldDefinition:
    schema: dict
    path: str
    owner: str
    has_siblings: bool
    required: bool


@dataclass(frozen=True)
class SchemaValue:
    type_name: str
    value: object
    path: str
    nullable: bool = False
    items: Property | None = None


@dataclass(frozen=True)
class ObjectType:
    name: str
    properties: tuple[Property, ...]
    path: str
    description: str = ""
    array_value: bool = False
    is_open: bool = False
    ordered: bool = True


@dataclass(frozen=True)
class Model:
    namespace: str
    simple_types: tuple[SimpleType, ...]
    object_types: tuple[ObjectType, ...]
    # Inline message payloads can introduce types used only for checking examples.
    example_types: tuple[SimpleType | ObjectType, ...] = ()

# Bounded YAML loading

MAX_BYTES = 10 * 1024 * 1024
MAX_DEPTH = 128
MAX_NODES = 100_000


class SchemaLoader(yaml.SafeLoader):
    pass


# JSON scalar semantics: dates remain strings, yes/no remain strings and
# decimal/scientific values retain their original precision.
SchemaLoader.yaml_implicit_resolvers = {
    key: [(tag, regex) for tag, regex in values
          if tag not in {"tag:yaml.org,2002:bool", "tag:yaml.org,2002:timestamp",
                         "tag:yaml.org,2002:int", "tag:yaml.org,2002:float"}]
    for key, values in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
SchemaLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$"), list("tf"))
SchemaLoader.add_implicit_resolver(
    "tag:yaml.org,2002:int", re.compile(r"^-?(?:0|[1-9][0-9]*)$"), list("-0123456789"))
SchemaLoader.add_implicit_resolver(
    "tag:yaml.org,2002:float",
    re.compile(r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+(?:[eE][+-]?[0-9]+)?|[eE][+-]?[0-9]+)$"),
    list("-0123456789"))


def _mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        if key_node.tag == "tag:yaml.org,2002:merge":
            raise SchemaError("yaml", str(key_node.start_mark), "YAML merge keys are not supported")
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str):
            raise SchemaError("yaml", str(key_node.start_mark), "mapping keys must be strings")
        if key in result:
            raise SchemaError("duplicate-key", str(key_node.start_mark), f"duplicate key {key!r}")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


def _decimal(loader, node):
    try:
        value = Decimal(loader.construct_scalar(node))
    except InvalidOperation as exc:
        raise SchemaError("yaml", str(node.start_mark), "invalid decimal value") from exc
    if not value.is_finite():
        raise SchemaError("yaml", str(node.start_mark), "numbers must be finite")
    return value


SchemaLoader.add_constructor("tag:yaml.org,2002:map", _mapping)
SchemaLoader.add_constructor("tag:yaml.org,2002:float", _decimal)


def check_document(value):
    """Validate containers iteratively; repeated aliases cannot amplify work unboundedly."""
    stack = [(value, "$", 0, False)]
    active = set()
    count = 0
    while stack:
        current, path, depth, leaving = stack.pop()
        if leaving:
            active.remove(id(current))
            continue
        count += 1
        if count > MAX_NODES or depth > MAX_DEPTH:
            raise SchemaError("limit", path, "document exceeds nesting or node limit")
        if isinstance(current, (dict, list)):
            if id(current) in active:
                raise SchemaError("yaml-cycle", path, "recursive YAML aliases are not supported")
            active.add(id(current))
            stack.append((current, path, depth, True))
            if isinstance(current, dict):
                for key, child in current.items():
                    if not isinstance(key, str):
                        raise SchemaError("yaml", path, "mapping keys must be strings")
                    stack.append((child, f"{path}.{key}", depth + 1, False))
            else:
                stack.extend((child, f"{path}[{i}]", depth + 1, False)
                             for i, child in enumerate(current))
        elif current is not None and not isinstance(current, (str, bool, int, Decimal)):
            raise SchemaError("yaml", path, "only JSON-compatible scalar values are supported")
        elif isinstance(current, Decimal) and not current.is_finite():
            raise SchemaError("yaml", path, "numbers must be finite")


def load_document(path: Path):
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise SchemaError("limit", "$", f"input exceeds {MAX_BYTES} bytes")
    try:
        value = yaml.load(data.decode("utf-8-sig"), Loader=SchemaLoader)
    except (UnicodeError, yaml.YAMLError, RecursionError, ValueError) as exc:
        if isinstance(exc, SchemaError):
            raise
        raise SchemaError("yaml", "$", str(exc)) from exc
    check_document(value)
    if not isinstance(value, dict):
        raise SchemaError("shape", "$", "root must be a mapping")
    return value

# Primitive types and portable facets

UUID_PATTERN = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
BASES = {
    "string": {None: "xs:string", "uuid": "tns:UUID", "date": "xs:date",
               "time": "xs:time", "date-time": "xs:dateTime", "email": "xs:string"},
    "integer": {None: "xs:integer", "int32": "xs:int", "int64": "xs:long"},
    "number": {None: "xs:decimal", "float": "xs:float", "double": "xs:double"},
    "boolean": {None: "xs:boolean"},
}
STRING_KEYS = {"minLength", "maxLength", "pattern"}
NUMBER_KEYS = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"}


def nonnegative(value, path):
    if isinstance(value, Decimal) and value.is_finite() and value == value.to_integral_value():
        number(value, path)
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SchemaError("value", path, "expected a nonnegative integer")
    return value


def number(value, path):
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise SchemaError("value", path, "expected a finite number")
    result = Decimal(value)
    if not result.is_finite():
        raise SchemaError("value", path, "expected a finite number")
    if len(result.as_tuple().digits) > 1000 or abs(result.as_tuple().exponent) > 1000:
        raise SchemaError("limit", path, "numeric representation exceeds 1000 digits/exponent")
    return result


def lexical(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def scalar_lexical(kind, value):
    return str(int(value)) if kind == "integer" else lexical(value)


def portable_pattern(pattern, path):
    """Translate ASCII atoms/classes and greedy repetitions from search to XSD match.

    Leading ^ and trailing $ are translated as assertions, not XSD literals.
    Wildcard dots, user groups, alternation and non-ASCII classes are outside
    the profile.
    """
    if not isinstance(pattern, str) or not pattern:
        raise SchemaError("pattern", path, "expected a nonempty portable expression")
    if len(pattern) > 4096:
        raise SchemaError("limit", path, "pattern exceeds 4096 characters")
    original_pattern = pattern
    anchored_start = pattern.startswith("^")
    if anchored_start:
        pattern = pattern[1:]
    backslashes_before_end = len(pattern[:-1]) - len(pattern[:-1].rstrip("\\"))
    anchored_end = pattern.endswith("$") and backslashes_before_end % 2 == 0
    if anchored_end:
        pattern = pattern[:-1]
    result = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "[":
            end = pattern.find("]", i + 1)
            body = pattern[i + 1:end] if end >= 0 else ""
            if not body or not re.fullmatch(r"[A-Za-z0-9 _\-]+", body):
                raise SchemaError("pattern", path, "only positive ASCII character classes are supported")
            result.append(pattern[i:end + 1])
            i = end + 1
        elif c == "\\" and i + 1 < len(pattern):
            escaped = pattern[i + 1]
            if escaped == "d":
                result.append("[0-9]")
            elif escaped in r"\.?*+{}()|[]^$-":
                result.append(escaped if escaped in "^$" else "\\" + escaped)
            else:
                raise SchemaError("pattern", path, "unsupported escape")
            i += 2
        elif c.isascii() and (c.isalnum() or c in " _-:/,@%"):
            result.append(c)
            i += 1
        else:
            raise SchemaError("pattern", path, "unsupported atom; anchors, groups and wildcard dots are not supported")
        if i < len(pattern) and pattern[i] in "?*+":
            result.append(pattern[i])
            i += 1
        elif i < len(pattern) and pattern[i] == "{":
            match = re.match(r"\{([0-9]+)(?:,([0-9]*))?\}", pattern[i:])
            if not match:
                raise SchemaError("pattern", path, "invalid repetition")
            lower, upper = match.groups()
            if int(lower) > 1000 or (upper and int(upper) > 1000):
                raise SchemaError("limit", path, "explicit repetition exceeds 1000")
            if upper and int(lower) > int(upper):
                raise SchemaError("pattern", path, "invalid repetition bounds")
            result.append(match.group())
            i += len(match.group())
    try:
        re.compile(original_pattern, re.ASCII)
    except re.error as exc:
        raise SchemaError("pattern", path, str(exc)) from exc
    prefix = "" if anchored_start else r"[\s\S]*"
    # JSON Schema patterns have no multiline flag: $ requires the input end.
    suffix = "" if anchored_end else r"[\s\S]*"
    return prefix + "(" + "".join(result) + ")" + suffix


def primitive(schema, path):
    kind = schema["type"]
    fmt = schema.get("format")
    if fmt is not None and not isinstance(fmt, str):
        raise SchemaError("format", path + ".format", "expected a string")
    if fmt not in BASES[kind]:
        raise SchemaError("format", path + ".format", f"unsupported format {fmt!r} for {kind}")
    base = BASES[kind][fmt]
    allowed = STRING_KEYS if kind == "string" and fmt in {None, "email"} else NUMBER_KEYS if kind in {"integer", "number"} else set()
    invalid = (STRING_KEYS | NUMBER_KEYS).intersection(schema).difference(allowed)
    if invalid:
        raise SchemaError("facet", path, f"constraints incompatible with type/format: {sorted(invalid)}")
    facets = []
    if kind == "string" and fmt in {None, "email"}:
        for key in ("minLength", "maxLength"):
            if key in schema:
                facets.append((key, str(nonnegative(schema[key], path + "." + key))))
        if schema.get("minLength", 0) > schema.get("maxLength", schema.get("minLength", 0)):
            raise SchemaError("facet", path, "minLength exceeds maxLength")
        if "pattern" in schema:
            facets.append(("pattern", portable_pattern(schema["pattern"], path + ".pattern")))
    if kind in {"integer", "number"}:
        bounds = []
        for inclusive, exclusive, inc_facet, exc_facet in (
                ("minimum", "exclusiveMinimum", "minInclusive", "minExclusive"),
                ("maximum", "exclusiveMaximum", "maxInclusive", "maxExclusive")):
            if inclusive in schema and exclusive in schema:
                raise SchemaError("facet", path, f"use either {inclusive} or {exclusive}, not both")
            key = exclusive if exclusive in schema else inclusive
            if key in schema:
                value = number(schema[key], path + "." + key)
                if kind == "integer":
                    if inclusive == "minimum":
                        bound = int(value.to_integral_value(rounding="ROUND_CEILING"))
                        if key == exclusive and Decimal(bound) == value:
                            bound += 1
                    else:
                        bound = int(value.to_integral_value(rounding="ROUND_FLOOR"))
                        if key == exclusive and Decimal(bound) == value:
                            bound -= 1
                    facets.append((inc_facet, str(bound)))
                else:
                    facets.append((exc_facet if key == exclusive else inc_facet, lexical(value)))
                bounds.append((value, key == exclusive))
            else:
                bounds.append(None)
        lower, upper = bounds
        if lower and upper and (lower[0] > upper[0] or
                               (lower[0] == upper[0] and (lower[1] or upper[1]))):
            raise SchemaError("facet", path, "numeric range is empty")
        if kind == "integer":
            # Detect intervals containing no integer, even when decimal bounds differ.
            if lower and upper:
                lo = int(lower[0].to_integral_value(rounding="ROUND_CEILING"))
                hi = int(upper[0].to_integral_value(rounding="ROUND_FLOOR"))
                if lower[1] and lo == lower[0]:
                    lo += 1
                if upper[1] and hi == upper[0]:
                    hi -= 1
                if lo > hi:
                    raise SchemaError("facet", path, "range contains no integer")
        if "multipleOf" in schema:
            step = number(schema["multipleOf"], path + ".multipleOf")
            if step <= 0:
                raise SchemaError("facet", path + ".multipleOf", "step must be positive")
            digits = list(step.as_tuple().digits)
            exponent = step.as_tuple().exponent
            while len(digits) > 1 and digits[-1] == 0:
                digits.pop()
                exponent += 1
            if kind == "integer" and step == 1:
                pass
            elif base == "xs:decimal" and digits == [1] and exponent <= 0:
                facets.append(("fractionDigits", str(-exponent)))
            else:
                raise SchemaError("representation", path + ".multipleOf", "step cannot be represented exactly by this type")
    if "enum" in schema:
        values = schema["enum"]
        if not isinstance(values, list) or not values:
            raise SchemaError("enum", path + ".enum", "expected a nonempty list")
        if kind == "boolean" or fmt == "uuid":
            raise SchemaError("representation", path + ".enum", "enum is not supported for this type/format")
        seen = set()
        for index, value in enumerate(values):
            value_path = f"{path}.enum[{index}]"
            check_scalar(kind, value, value_path)
            if value in seen:
                raise SchemaError("enum", value_path, "duplicate value")
            seen.add(value)
            facets.append(("enumeration", scalar_lexical(kind, value)))
        names = schema.get("x-enumNames")
        if "x-enumNames" in schema and (not isinstance(names, list) or len(names) != len(values)
                                  or any(not isinstance(v, str) for v in names)):
            raise SchemaError("annotation", path + ".x-enumNames", "expected one string label per enum value")
    elif "x-enumNames" in schema:
        raise SchemaError("annotation", path + ".x-enumNames", "requires enum")
    return base, tuple(facets)


def check_scalar(kind, value, path):
    valid = {"string": isinstance(value, str), "boolean": isinstance(value, bool),
             "integer": (isinstance(value, int) and not isinstance(value, bool)) or
                        (isinstance(value, Decimal) and value.is_finite() and value == value.to_integral_value()),
             "number": isinstance(value, (int, Decimal)) and not isinstance(value, bool)}[kind]
    if not valid:
        raise SchemaError("value", path, f"value does not match {kind}")
    if kind in {"integer", "number"}:
        number(value, path)

# Schema resolution and adapter profile

SCHEMA_REF = "#/components/schemas/"
ANNOTATIONS = {"title", "description", "deprecated", "default", "examples", "$comment"}
STRUCTURE = {"type", "$ref", "allOf", "anyOf", "properties", "required", "items", "minItems", "maxItems", "format", "enum", "additionalProperties"}


def field_constraints(schema):
    """Compare validation and XDTO layout at schema nodes, preserving property names and literal values."""
    if not isinstance(schema, dict):
        return schema
    constraints = {}
    for key, value in schema.items():
        if key in ANNOTATIONS or (key.startswith("x-") and key != "x-ordered"):
            continue
        if key == "properties" and isinstance(value, dict):
            value = {name: field_constraints(child) for name, child in value.items()}
        elif key == "items":
            value = field_constraints(value)
        elif key in ("allOf", "anyOf") and isinstance(value, list):
            value = [field_constraints(branch) for branch in value]
        elif key == "x-ordered":
            value = value is not False
        constraints[key] = value
    return constraints


def mapping(value, path):
    if not isinstance(value, dict):
        raise SchemaError("shape", path, "expected a mapping")
    return value


def nullable_type(schema, path):
    kinds = schema.get("type")
    if not isinstance(kinds, list):
        return schema, False
    if len(kinds) != 2 or kinds.count("null") != 1:
        raise SchemaError("type", path + ".type", "expected one value type and 'null'")
    if "allOf" in schema:
        raise SchemaError("unsupported", path, "use a null branch around the object composition")
    body = {**schema, "type": kinds[1 - kinds.index("null")]}
    values = schema.get("enum")
    if not isinstance(values, list):
        return body, True
    # enum constrains null as well. Only its non-null members become XSD facets.
    if None not in values:
        return body, False
    if values.count(None) != 1 or len(values) == 1:
        raise SchemaError("enum", path + ".enum", "expected unique values and a non-null member")
    index = values.index(None)
    body["enum"] = values[:index] + values[index + 1:]
    if "x-enumNames" in schema:
        labels = schema["x-enumNames"]
        if not isinstance(labels, list) or len(labels) != len(values) or not isinstance(labels[index], str):
            raise SchemaError("annotation", path + ".x-enumNames", "expected one string label per enum value")
        body["x-enumNames"] = labels[:index] + labels[index + 1:]
    return body, True


def xml_name(name, path):
    if not isinstance(name, str) or not name or not (name[0].isalpha() or name[0] == "_"):
        raise SchemaError("name", path, "name must start with a letter or underscore")
    if any(not (c.isalnum() or c in "_.-") for c in name):
        raise SchemaError("name", path, "only letters, digits, underscore, dot and hyphen are supported")
    return name


def type_name(name, path):
    xml_name(name, path)
    result = "".join(part[0].upper() + part[1:] for part in re.split(r"[._-]", name) if part)
    return xml_name(result, path)


def local_reference(ref, prefix, definitions, path):
    if not isinstance(ref, str) or not ref.startswith(prefix):
        raise SchemaError("reference", path, f"expected {prefix}<name>")
    name = ref[len(prefix):]
    if not name or "/" in name or "~" in name or name not in definitions:
        raise SchemaError("reference", path, f"unknown or unsupported reference {ref!r}")
    return name


def name_words(name):
    """Split identifiers without breaking uppercase abbreviations."""
    for part in re.split(r"[._-]", name):
        start = 0
        for index in range(1, len(part)):
            current, previous = part[index], part[index - 1]
            if current.isupper() and (previous.islower() or
                    (previous.isupper() and index + 1 < len(part) and part[index + 1].islower())):
                yield part[start:index]
                start = index
        if part:
            yield part[start:]


def channel_type_name(stem, schema_key, schemas, path):
    """Recover abbreviation spelling only from the payload's schema reference chain."""
    abbreviations = {}
    seen = set()
    key = schema_key
    while True:
        if key in seen:
            raise SchemaError("alias-cycle", "$.components.schemas." + key, "cyclic type aliases")
        seen.add(key)
        for word in name_words(key):
            if len(word) > 1 and word.isupper():
                abbreviations[word.casefold()] = word
        schema = schemas[key]
        if not isinstance(schema, dict) or "$ref" not in schema:
            break
        key = local_reference(schema["$ref"], SCHEMA_REF, schemas, "$.components.schemas." + key + ".$ref")
    xml_name(stem, path)
    result = "".join(abbreviations.get(word.casefold(), word[0].upper() + word[1:])
                     for word in name_words(stem))
    return xml_name(result, path)


def channel_names(document, schemas, prefix, suffix):
    channels = document.get("channels", {})
    if not isinstance(channels, dict):
        raise SchemaError("shape", "$.channels", "expected a mapping")
    messages = document.get("components", {}).get("messages", {})
    result = {}
    for channel_key, raw in sorted(channels.items()):
        path = f"$.channels.{channel_key}"
        channel = mapping(raw, path)
        address = channel.get("address")
        if address is None:
            continue
        if not isinstance(address, str) or not address:
            raise SchemaError("name", path + ".address", "expected a nonempty address")
        entries = mapping(channel.get("messages", {}), path + ".messages")
        for key, entry in sorted(entries.items()):
            entry_path = path + ".messages." + key
            message = mapping(entry, entry_path)
            if "$ref" in message:
                definitions = mapping(messages, "$.components.messages")
                message_key = local_reference(message["$ref"], "#/components/messages/", definitions, entry_path + ".$ref")
                message = mapping(definitions[message_key], "$.components.messages." + message_key)
            payload = message.get("payload")
            # Only a direct schema reference can supply a component's name.
            if not isinstance(payload, dict) or "$ref" not in payload:
                continue
            schema_key = local_reference(payload["$ref"], SCHEMA_REF, schemas, entry_path + ".payload.$ref")
            stem = address
            if prefix and stem.startswith(prefix):
                stem = stem[len(prefix):]
            if suffix and stem.endswith(suffix):
                stem = stem[:-len(suffix)]
            proposed = channel_type_name(stem, schema_key, schemas, path + ".address")
            if schema_key in result and result[schema_key] != proposed:
                raise SchemaError("name-conflict", path, f"schema {schema_key!r} has conflicting channel names")
            result[schema_key] = proposed
    return result


def messages_with_examples(document):
    groups = [("$.components.messages", document["components"].get("messages", {}))]
    for channel_key, channel in sorted(document.get("channels", {}).items()):
        groups.append((f"$.channels.{channel_key}.messages", channel.get("messages", {})))
    for group_path, entries in groups:
        for key, raw in sorted(mapping(entries, group_path).items()):
            path = f"{group_path}.{key}"
            message = mapping(raw, path)
            # A referenced component is checked once at its declaration.
            if "$ref" not in message and "examples" in message:
                yield path, message


class Compiler:
    def __init__(self, document, namespace, prefix, suffix):
        check_document(document)
        mapping(document, "$")
        components = mapping(document.get("components"), "$.components")
        self.raw_schemas = mapping(components.get("schemas"), "$.components.schemas")
        if not self.raw_schemas:
            raise SchemaError("shape", "$.components.schemas", "at least one schema is required")
        if not isinstance(namespace, str) or any(c.isspace() for c in namespace) or not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", namespace):
            raise SchemaError("namespace", "$", "namespace must be a nonempty absolute URI without whitespace")
        if namespace.lower().startswith("http://v8.1c.ru/edi/edi_stnd/enterprisedata/"):
            raise SchemaError("namespace", "$", "use a custom namespace, not the EnterpriseData namespace")
        if namespace in {"http://www.w3.org/2001/XMLSchema", "http://www.w3.org/XML/1998/namespace", "http://www.w3.org/2000/xmlns/"}:
            raise SchemaError("namespace", "$", "reserved XML namespaces cannot own this model")
        if not isinstance(prefix, str) or not isinstance(suffix, str):
            raise SchemaError("name", "$", "prefix and suffix must be strings")
        self.namespace = namespace
        self.schemas = {}
        for key, raw in self.raw_schemas.items():
            path = "$.components.schemas." + key
            xml_name(key, path)
            self.schemas[key] = self.schema(raw, path)
        self.canonical = {}
        for key in self.schemas:
            self.resolve_alias(key)
        channels = channel_names(document, {key: use.body for key, use in self.schemas.items()}, prefix, suffix)
        canonical_channels = {}
        for key, proposed in channels.items():
            key = self.canonical[key]
            if key in canonical_channels and canonical_channels[key] != proposed:
                raise SchemaError("name-conflict", "$.components.schemas." + key, "aliases/channels propose conflicting names for one type")
            canonical_channels[key] = proposed
        self.names = {key: canonical_channels.get(key, type_name(key, "$.components.schemas." + key)) for key in self.schemas}
        self.types = {}
        self.owners = {}
        self.uuid_type_name = "UUID"
        self.resolved = {}
        self.active_definitions = set()
        self.pending_values = []
        self.base_fields = {}
        self.expanded_properties = 0

    def reference(self, schema, path):
        return local_reference(schema["$ref"], SCHEMA_REF, self.raw_schemas, path + ".$ref")

    def resolve_alias(self, key):
        aliases = []
        seen = set()
        while key not in self.canonical:
            if key in seen:
                raise SchemaError("alias-cycle", "$.components.schemas." + key, "cyclic type aliases")
            use = self.schemas[key]
            if "$ref" not in use.body:
                self.canonical[key] = key
                break
            seen.add(key)
            aliases.append(key)
            key = self.reference(use.body, use.path)
        target = self.canonical[key]
        nullable = self.schemas[key].nullable
        for alias in reversed(aliases):
            use = self.schemas[alias]
            nullable = nullable or use.nullable
            self.canonical[alias] = target
            self.schemas[alias] = replace(use, nullable=nullable)

    def schema(self, raw, path):
        schema = mapping(raw, path)
        unknown = set(schema).difference(STRUCTURE | ANNOTATIONS | STRING_KEYS | NUMBER_KEYS)
        unknown = {key for key in unknown if not key.startswith("x-")}
        if unknown:
            raise SchemaError("unsupported", path, f"unsupported schema keywords: {sorted(unknown)}")
        for key in ("title", "description", "$comment"):
            if key in schema and not isinstance(schema[key], str):
                raise SchemaError("annotation", path + "." + key, "expected a string")
        if "deprecated" in schema and not isinstance(schema["deprecated"], bool):
            raise SchemaError("annotation", path + ".deprecated", "expected a boolean")
        if "x-topics" in schema and (not isinstance(schema["x-topics"], list) or
                                     any(not isinstance(v, str) or not v for v in schema["x-topics"])):
            raise SchemaError("annotation", path + ".x-topics", "expected a list of nonempty addresses")
        if "anyOf" in schema:
            branches = schema["anyOf"]
            if (not isinstance(branches, list) or len(branches) != 2 or
                    branches.count({"type": "null"}) != 1):
                raise SchemaError("unsupported", path + ".anyOf", "expected a null branch and one value schema")
            siblings = {k: v for k, v in schema.items() if k != "anyOf"}
            if any(k not in ANNOTATIONS and not k.startswith("x-") for k in siblings):
                raise SchemaError("unsupported", path, "structural siblings of nullable anyOf are unsupported")
            index = 1 - branches.index({"type": "null"})
            branch = self.schema(branches[index], f"{path}.anyOf[{index}]")
            return SchemaUse({**branch.body, **siblings}, True, branch.path)
        nullable = False
        if "$ref" in schema:
            siblings = set(schema).difference(ANNOTATIONS | {"$ref"})
            siblings = {key for key in siblings if not key.startswith("x-")}
            if siblings:
                raise SchemaError("unsupported", path, "structural siblings of $ref are not supported")
            self.reference(schema, path)
        else:
            schema, nullable = nullable_type(schema, path)
            kind = schema.get("type")
            if not isinstance(kind, str) or kind not in set(BASES) | {"object", "array"}:
                raise SchemaError("type", path + ".type", "expected an explicit supported value type")
            if kind == "object":
                applicable = {"properties", "required", "additionalProperties", "allOf"}
            elif kind == "array":
                applicable = {"items", "minItems", "maxItems"}
            else:
                applicable = {"format", "enum"} | STRING_KEYS | NUMBER_KEYS
            if "additionalProperties" in schema and not isinstance(schema["additionalProperties"], bool):
                raise SchemaError("unsupported", path + ".additionalProperties", "expected true or false")
            wrong = set(schema).intersection(STRUCTURE | STRING_KEYS | NUMBER_KEYS).difference(applicable | {"type"})
            if wrong:
                raise SchemaError("keyword", path, f"keywords incompatible with {kind}: {sorted(wrong)}")
        return SchemaUse(schema, nullable, path)

    def occurrence(self, raw, path):
        use = self.schema(raw, path)
        if "$ref" in use.body and self.schemas[self.reference(use.body, use.path)].nullable:
            return replace(use, nullable=True)
        return use

    def register(self, name, path):
        if name in self.owners and self.owners[name] != path:
            raise SchemaError("name-conflict", path, f"type {name!r} conflicts with {self.owners[name]}")
        self.owners[name] = path

    def description(self, schema):
        title = compact_text(schema.get("title", ""))
        description = compact_text(schema.get("description", ""))
        text = title or description
        value_schema = schema.get("items") if schema.get("type") == "array" else schema
        if isinstance(value_schema, dict) and value_schema.get("format") == "email":
            text += " format: email (JSON Schema annotation; XSD string constraints apply)"
        return text.strip()

    def remember_values(self, schema, name, path, nullable, items=None):
        """Record annotations after their occurrence's value context is resolved."""
        entries = []
        if "default" in schema:
            entries.append((schema["default"], path + ".default"))
        if "examples" in schema:
            if not isinstance(schema["examples"], list):
                raise SchemaError("annotation", path + ".examples", "expected a list")
            entries.extend((value, f"{path}.examples[{index}]")
                           for index, value in enumerate(schema["examples"]))
        for value, value_path in entries:
            self.pending_values.append(SchemaValue(name, value, value_path, nullable, items))
        for index, branch in enumerate(schema.get("anyOf", [])):
            if branch != {"type": "null"}:
                branch_path = f"{path}.anyOf[{index}]"
                self.remember_values(branch, name, branch_path, self.occurrence(branch, branch_path).nullable, items)

    def named(self, key):
        key = self.canonical[key]
        if key in self.resolved:
            return self.resolved[key]
        use = self.schemas[key]
        schema, path = use.body, use.path
        name = self.uuid_type_name if schema.get("format") == "uuid" else self.names[key]
        if len(self.active_definitions) >= 100:
            raise SchemaError("limit", path, "reference expansion exceeds 100 nested definitions")
        self.resolved[key] = name  # Object recursion refers to an already allocated identity.
        self.active_definitions.add(key)
        try:
            return self.define(schema, name, path)
        finally:
            self.active_definitions.remove(key)

    def object_fields(self, schema, name, path, ancestors=()):
        own = mapping(schema.get("properties", {}), path + ".properties")
        own_required = schema.get("required", [])
        if not isinstance(own_required, list) or any(not isinstance(v, str) for v in own_required):
            raise SchemaError("required", path + ".required", "expected a list of field names")
        required = set(own_required)
        if len(required) != len(own_required):
            raise SchemaError("required", path + ".required", "duplicate or unknown field names")
        parts = []
        if "allOf" in schema:
            bases = schema["allOf"]
            if not isinstance(bases, list) or not bases:
                raise SchemaError("unsupported", path + ".allOf", "expected local references to base objects")
            for index, base in enumerate(bases):
                base_path = f"{path}.allOf[{index}]"
                if not isinstance(base, dict) or set(base) != {"$ref"}:
                    raise SchemaError("unsupported", base_path, "expected a local reference to a base object")
                key = self.canonical[self.reference(base, base_path)]
                use = self.schemas[key]
                if key in ancestors or use.body.get("type") != "object":
                    raise SchemaError("representation", base_path, "expected an acyclic composition of object types")
                if len(ancestors) >= 100:
                    raise SchemaError("limit", base_path, "base object expansion exceeds 100 levels")
                if key not in self.base_fields:
                    self.base_fields[key] = self.object_fields(use.body, self.names[key], use.path,
                                                               ancestors + (key,))
                parts.append(self.base_fields[key])
        if parts:
            self.expanded_properties += len(own) + sum(len(fields) for fields, _, _ in parts)
            if self.expanded_properties > MAX_NODES:
                raise SchemaError("limit", path + ".allOf", "base object expansion exceeds the property limit")
        field_names = set(own)
        for fields, keys, _ in parts:
            field_names.update(fields)
            required.update(keys)
        if required.difference(field_names):
            raise SchemaError("required", path + ".required", "unknown field names")
        has_siblings = len(field_names) > 1
        declared = {field: FieldDefinition(raw, path + ".properties." + field, name, has_siblings, field in required)
                    for field, raw in own.items()}
        parts.append((declared, required, schema.get("additionalProperties")))
        properties = {}
        openness = None
        for fields, _, additional in parts:
            for field, definition in fields.items():
                prior = properties.get(field)
                if (prior is not None and prior.schema is not definition.schema
                        and field_constraints(prior.schema) != field_constraints(definition.schema)):
                    raise SchemaError("representation", definition.path, f"conflicting allOf definitions of {field!r}")
                # The local declaration follows the bases in allOf order and takes precedence for annotations.
                properties[field] = definition
            if additional is not None and openness is not False:
                openness = additional
        for fields, _, additional in parts:
            if additional is False and properties.keys() - fields.keys():
                raise SchemaError("representation", path, "allOf introduces properties forbidden by a closed branch")
        return properties, required, openness

    def define(self, schema, name, path):
        if schema["type"] == "array":
            row = self.array_items(schema, name + ".Row", path, self.array_bounds(schema, path))
            return self.array_type(schema, name, path, row)
        if schema["type"] in BASES:
            return self.simple_type(schema, name, path, named=True)
        if self.owners.get(name) == path:
            return name  # An inherited inline object can already be defined or under construction.
        self.register(name, path)
        properties, required, openness = self.object_fields(schema, name, path)
        fields = []
        for field, definition in properties.items():
            raw, field_path = definition.schema, definition.path
            xml_name(field, field_path)
            if field == "AdditionalInfo":
                raise SchemaError("representation", field_path, "AdditionalInfo requires a separate platform serialization contract")
            use = self.occurrence(raw, field_path)
            child = use.body
            proposed = definition.owner + "." + type_name(field, field_path)
            is_required = field in required
            description = self.description(child)
            if child.get("type") == "array":
                bounds = self.array_bounds(child, use.path)
                lower, upper = bounds
                # The adapter flattens an object with a single repeated field. XDTO reads maxOccurs=1 as a scalar.
                # An optional array's presence and the number of items need separate occurrence bounds.
                # Inherited fields keep the layout of their declaration.
                needs_container = (not definition.has_siblings or not definition.required
                                   or use.nullable or lower == 0 or upper == 1)
                row = self.array_items(child, proposed + ".Row", use.path, bounds)
                table = not isinstance(self.types.get(row.type_name), SimpleType)
                if table or needs_container:
                    child_name = self.array_type(child, proposed, use.path, row)
                else:
                    fields.append(replace(row, name=field, description=description, required=is_required,
                                          lower=row.lower if is_required else 0))
                    self.remember_values(raw, row.type_name, field_path, use.nullable, items=row)
                    continue
            else:
                child_name = self.child_type(child, proposed, use.path)
            fields.append(Property(field, child_name, int(is_required), 1, field_path, description,
                                   nullable=use.nullable, required=is_required))
            self.remember_values(raw, child_name, field_path, use.nullable)
        self.types[name] = ObjectType(name, tuple(fields), path, self.description(schema),
                                      is_open=bool(openness),
                                      ordered=schema.get("x-ordered") is not False)
        return name

    def simple_type(self, schema, name, path, *, named):
        base, facets = primitive(schema, path)
        if base == "tns:UUID":
            name = self.uuid_type_name
            self.register(name, "<UUID>")
            self.types[name] = SimpleType(name, "xs:string", (("length", "36"), ("pattern", UUID_PATTERN)),
                                          "<UUID>", "UUID identifier")
            return name
        if not named:
            if not facets:
                self.types.setdefault(base, SimpleType(base, base, (), "<" + base + ">", declared=False))
                return base
            self.types[path] = SimpleType(path, base, facets, path, self.description(schema), declared=False)
            return path
        self.register(name, path)
        self.types[name] = SimpleType(name, base, facets, path, self.description(schema))
        return name

    def array_type(self, schema, name, path, row):
        self.register(name, path)
        self.types[name] = ObjectType(name, (row,), path, self.description(schema), array_value=True)
        return name

    @staticmethod
    def array_bounds(schema, path):
        lower = nonnegative(schema.get("minItems", 0), path + ".minItems")
        upper = nonnegative(schema["maxItems"], path + ".maxItems") if "maxItems" in schema else None
        if upper is not None and lower > upper:
            raise SchemaError("representation", path, "inconsistent array bounds")
        return lower, upper

    def array_items(self, schema, proposed, path, bounds):
        lower, upper = bounds
        item_path = path + ".items"
        raw = schema.get("items")
        item = self.occurrence(raw, item_path)
        target = self.schemas[self.canonical[self.reference(item.body, item.path)]] if "$ref" in item.body else item
        if target.body.get("type") == "array":
            raise SchemaError("representation", item_path, "nested arrays are unsupported")
        item_name = self.child_type(item.body, proposed, item.path)
        self.remember_values(raw, item_name, item_path, item.nullable)
        return Property("row", item_name, lower, upper, path, nullable=item.nullable, min_items=lower)

    def child_type(self, schema, proposed, path):
        """Compile a field/item type; its caller owns occurrence annotations."""
        if "$ref" in schema:
            return self.named(self.reference(schema, path))
        if schema["type"] in BASES:
            return self.simple_type(schema, proposed, path, named=False)
        return self.define(schema, proposed, path)

    def remember_message_examples(self, message, path, type_name):
        examples = message["examples"]
        if not isinstance(examples, list):
            raise SchemaError("annotation", path + ".examples", "expected a list")
        payloads = []
        for index, raw in enumerate(examples):
            example_path = f"{path}.examples[{index}]"
            example = mapping(raw, example_path)
            if "payload" in example:
                payloads.append((example["payload"], example_path + ".payload"))
        if not payloads or "payload" not in message:
            return

        payload = message["payload"]
        schema_path = path + ".payload"
        use = self.occurrence(payload, schema_path)
        name = self.child_type(use.body, type_name, use.path)
        self.remember_values(payload, name, schema_path, use.nullable)
        self.pending_values.extend(SchemaValue(name, value, value_path, use.nullable)
                                   for value, value_path in payloads)

    def message_example_types(self, document):
        published = set(self.types)
        # A validation-only UUID must coexist with any user component named UUID.
        self.uuid_type_name = "_MessageUUID"
        for index, (path, message) in enumerate(messages_with_examples(document)):
            self.remember_message_examples(message, path, f"_MessagePayload{index}")
        return tuple(target for name, target in self.types.items() if name not in published)

    def finish(self):
        for key in sorted(self.schemas):
            name = self.named(key)
            self.remember_values(self.raw_schemas[key], name, "$.components.schemas." + key, self.schemas[key].nullable)
        objects = [v for v in self.types.values() if isinstance(v, ObjectType)]
        # Required containment cycles have no finite object instance. Optional
        # edges and zero-row tables provide valid termination points.
        finite = {name for name, value in self.types.items() if isinstance(value, SimpleType)}
        dependencies = {v.name: {p.type_name for p in v.properties if p.lower > 0 and not p.nullable and p.type_name not in finite} for v in objects}
        parents = defaultdict(set)
        for name, children in dependencies.items():
            for child in children:
                parents[child].add(name)
        queue = deque(name for name, children in dependencies.items() if not children)
        while queue:
            name = queue.popleft()
            finite.add(name)
            for parent in parents[name]:
                dependencies[parent].discard(name)
                if not dependencies[parent]:
                    queue.append(parent)
        for target in objects:
            if target.name not in finite:
                raise SchemaError("object-cycle", target.path, "required containment has no finite instance")
        return Model(self.namespace,
                     tuple(sorted((v for v in self.types.values() if isinstance(v, SimpleType)),
                                  key=lambda v: (0 if v.name == "UUID" else 1 if "." not in v.name else 2, v.name))),
                     tuple(sorted(objects, key=lambda v: v.name)))


def compile_document(document, namespace, prefix="", suffix=""):
    compiler = Compiler(document, namespace, prefix, suffix)
    model = compiler.finish()
    model = replace(model, example_types=compiler.message_example_types(document))
    return model, tuple(compiler.pending_values)

# XSD validation and atomic publication

XSD_NS = "http://www.w3.org/2001/XMLSchema"


def node(parent, tag, **attributes):
    return etree.SubElement(parent, etree.QName(XSD_NS, tag), **attributes)


def compact_text(text):
    return " ".join(text.split())


def documentation(parent, text):
    if text:
        node(node(parent, "annotation"), "documentation").text = compact_text(text)


def type_qname(target):
    if isinstance(target, SimpleType) and not target.declared:
        return target.base
    return "tns:" + target.name


def type_attributes(target):
    if isinstance(target, SimpleType) and not target.declared and target.facets:
        return {}
    return {"type": type_qname(target)}


def write_restriction(parent, target):
    restriction = node(parent, "restriction", base=target.base)
    for facet, value in target.facets:
        node(restriction, facet, value=value)


def write_inline_type(element, target):
    if isinstance(target, SimpleType) and not target.declared and target.facets:
        write_restriction(node(element, "simpleType"), target)


def build_schema(model):
    root = etree.Element(etree.QName(XSD_NS, "schema"), nsmap={"xs": XSD_NS, "tns": model.namespace},
                         targetNamespace=model.namespace, elementFormDefault="qualified")
    types = {target.name: target for target in (*model.simple_types, *model.object_types)}
    for target in model.simple_types:
        if not target.declared:
            continue
        simple = node(root, "simpleType", name=target.name)
        documentation(simple, target.description)
        write_restriction(simple, target)
    for target in model.object_types:
        complex_type = node(root, "complexType", name=target.name)
        documentation(complex_type, target.description)
        has_repeated_fields = any(field.upper is None or field.upper > 1 for field in target.properties)
        content = node(complex_type, "sequence" if target.ordered or has_repeated_fields else "all")
        for field in target.properties:
            if field.upper == 0:
                # With maxItems=0 the container has empty content. libxml2 can accept a row for maxOccurs="0".
                continue
            target_type = types[field.type_name]
            attributes = {"name": field.name, **type_attributes(target_type)}
            if field.lower != 1:
                attributes["minOccurs"] = str(field.lower)
            if field.upper != 1:
                attributes["maxOccurs"] = "unbounded" if field.upper is None else str(field.upper)
            if field.nullable:
                attributes["nillable"] = "true"
            element = node(content, "element", **attributes)
            documentation(element, field.description)
            write_inline_type(element, target_type)
        if not target.ordered and has_repeated_fields:
            # XSD 1.0 forbids repeated elements in xs:all. The empty choice
            # sets Ordered to false on XDTO import. Occurrence constraints
            # stay on the XML elements for validation against this XSD.
            node(content, "choice", minOccurs="0")
        if target.is_open:
            node(complex_type, "anyAttribute", processContents="lax")
    return root


def compile_xsd(root, paths=None):
    try:
        return etree.XMLSchema(root)
    except etree.XMLSchemaParseError as exc:
        path = "$"
        error = exc.error_log.last_error
        if paths and error and error.line:
            # Reparsed XSD carries line numbers. Locate the containing type and
            # translate its generated name back to the original YAML definition.
            for child in root:
                if child.sourceline and child.sourceline <= error.line:
                    path = paths.get(child.get("name"), path)
        raise SchemaError("xsd", path, str(exc)) from exc


def primitive_kind(target):
    if target.base in {"xs:integer", "xs:int", "xs:long"}:
        return "integer"
    if target.base in {"xs:decimal", "xs:float", "xs:double"}:
        return "number"
    if target.base == "xs:boolean":
        return "boolean"
    return "string"


def validate_values(model, values):
    """Validate JSON/XDTO values; use XMLSchema for primitive facets only.

    The compiler resolves nullability for each value occurrence. Validate JSON
    presence and collection cardinality directly; XMLSchema checks scalar facets.
    No whole-object XML is manufactured to emulate JSON collections.
    """
    types = {target.name: target for target in (*model.simple_types, *model.object_types, *model.example_types)}
    simple_types = tuple(target for target in types.values() if isinstance(target, SimpleType))
    probes = build_schema(Model(model.namespace, simple_types, ()))
    tags = {}
    for index, target in enumerate(simple_types):
        tag = "Probe" + str(index)
        tags[target.name] = tag
        element = node(probes, "element", name=tag, **type_attributes(target))
        write_inline_type(element, target)
    validator = compile_xsd(probes)

    def validate_simple(name, value, path):
        element = etree.Element(etree.QName(model.namespace, tags[name]))
        try:
            element.text = value
        except ValueError as exc:
            raise SchemaError("representation", path, "value cannot be represented in XML 1.0: " + str(exc)) from exc
        if not validator.validate(element):
            raise SchemaError("value", path, str(validator.error_log.last_error))

    def validate_array(row, value, path, depth):
        if not isinstance(value, list):
            raise SchemaError("value", path, "expected an array")
        if len(value) < row.min_items or (row.upper is not None and len(value) > row.upper):
            raise SchemaError("value", path, "array length violates minItems/maxItems")
        for index, item in enumerate(value):
            validate_value(row.type_name, item, f"{path}[{index}]", depth + 1, row.nullable)

    def validate_value(name, value, path, depth=0, nullable=False):
        if depth > MAX_DEPTH:
            raise SchemaError("limit", path, "example/default nesting exceeds limit")
        target = types[name]
        if value is None:
            if not nullable:
                raise SchemaError("value", path, "null is not allowed in this value context")
            return
        if isinstance(target, SimpleType):
            kind = primitive_kind(target)
            check_scalar(kind, value, path)
            validate_simple(name, scalar_lexical(kind, value), path)
            return
        if target.array_value:
            validate_array(target.properties[0], value, path, depth)
            return
        if not isinstance(value, dict):
            raise SchemaError("value", path, "expected an object")
        if not target.is_open:
            unknown = set(value).difference(field.name for field in target.properties)
            if unknown:
                raise SchemaError("value", path, f"undeclared fields cannot be represented: {sorted(unknown)}")
        for field in target.properties:
            field_path = path + "." + field.name
            if field.name not in value:
                if field.required:
                    raise SchemaError("value", field_path, "required field is missing")
                continue
            child = value[field.name]
            if field.min_items is not None:
                validate_array(field, child, field_path, depth)
            else:
                validate_value(field.type_name, child, field_path, depth + 1, field.nullable)

    for target in simple_types:
        for index, (_, value) in enumerate(facet for facet in target.facets if facet[0] == "enumeration"):
            try:
                validate_simple(target.name, value, target.path + f".enum[{index}]")
            except SchemaError as exc:
                raise SchemaError("enum", exc.path, exc.message) from exc
    for entry in values:
        if entry.items is not None:
            validate_array(entry.items, entry.value, entry.path, 0)
        else:
            validate_value(entry.type_name, entry.value, entry.path, nullable=entry.nullable)


def render(model, values=()):
    try:
        root = build_schema(model)
        data = etree.tostring(root, encoding="UTF-8", xml_declaration=True, pretty_print=True)
        root = etree.fromstring(data)
        paths = {v.name: v.path for v in (*model.simple_types, *model.object_types)}
        compile_xsd(root, paths)
        validate_values(model, values)
        return data
    except (ValueError, TypeError) as exc:
        if isinstance(exc, SchemaError):
            raise
        raise SchemaError("xml", "$", str(exc)) from exc


def atomic_write(path: Path, data: bytes):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, prefix="." + path.name + ".", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)

# Public conversion interface

__all__ = ["SchemaError", "generate_xsd", "convert_file"]


def generate_xsd(document, namespace, *, prefix="", suffix=""):
    """Return validated UTF-8 XSD bytes without touching the filesystem."""
    model, values = compile_document(document, namespace, prefix, suffix)
    return render(model, values)


def convert_file(input_path, output_path, namespace, *, prefix="", suffix=""):
    source = Path(input_path)
    destination = Path(output_path)
    if source.resolve() == destination.resolve() or (destination.exists() and source.samefile(destination)):
        raise SchemaError("path", "$", "input and output must be different files")
    data = generate_xsd(load_document(source), namespace, prefix=prefix, suffix=suffix)
    atomic_write(destination, data)

# Command-line interface

def main(argv=None):
    parser = argparse.ArgumentParser(description="Generate validated XSD from components.schemas in YAML")
    parser.add_argument("input", help="Input YAML file")
    parser.add_argument("output", help="Output XSD file")
    parser.add_argument("-n", "--namespace", required=True, help="Custom XDTO package namespace URI")
    parser.add_argument("--prefix", default="", help="Leading topic address prefix to remove for type naming")
    parser.add_argument("--suffix", default="", help="Trailing topic address suffix to remove for type naming")
    args = parser.parse_args(argv)
    try:
        convert_file(args.input, args.output, args.namespace, prefix=args.prefix, suffix=args.suffix)
    except SchemaError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"[io] {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
