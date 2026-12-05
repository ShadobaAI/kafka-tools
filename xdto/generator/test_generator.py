"""Contract regressions for the YAML profile and its XSD representation."""

import copy
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from itertools import product
from pathlib import Path
from unittest.mock import patch

from lxml import etree

sys.path.insert(0, str(Path(__file__).resolve().parent))
from asyncapi2xsd import SchemaError, convert_file, generate_xsd, load_document

NS = "urn:kafka:generator:test"
XS = {"xs": "http://www.w3.org/2001/XMLSchema"}
SCRIPT = Path(__file__).resolve().parent / "asyncapi2xsd.py"


def obj(fields, required=(), **annotations):
    return {"type": "object", "properties": fields, "required": list(required), **annotations}


def document(**schemas):
    return {"components": {"schemas": schemas}}


def ref(name):
    return {"$ref": "#/components/schemas/" + name}


def nullable_ref(name):
    return {"anyOf": [{"type": "null"}, ref(name)]}


def tree(spec, **options):
    return etree.fromstring(generate_xsd(spec, NS, **options))


def validator(spec, name="A"):
    root = tree(spec)
    etree.SubElement(root, "{" + XS["xs"] + "}element", name="Root", type="tns:" + name)
    return etree.XMLSchema(root)


def instance(text):
    return etree.fromstring((f'<Root xmlns="{NS}">' + text + '</Root>').encode())


def nil_field(name):
    return f'<{name} xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:nil="true"/>'


class GeneratorTests(unittest.TestCase):
    def test_type_declaration_order(self):
        spec = document(
            Zulu={"type": "string"}, Alpha={"type": "integer"},
            ZObject=obj({"value": {"type": "string", "minLength": 1}}),
            AObject=obj({"second": {"type": "string", "minLength": 1}, "first": {"type": "string", "minLength": 1},
                         "id": {"type": "string", "format": "uuid"}}))
        root = tree(spec)
        self.assertEqual(
            ["UUID", "Alpha", "Zulu", "AObject", "ZObject"],
            [element.get("name") for element in root])
        self.assertEqual(["second", "first", "id"], root.xpath(
            "//xs:complexType[@name='AObject']/xs:sequence/xs:element/@name", namespaces=XS))
        self.assertEqual(3, len(root.xpath("xs:complexType/xs:sequence/xs:element/xs:simpleType/xs:restriction/xs:minLength", namespaces=XS)))
        self.assertEqual([], root.xpath("//xs:element[@type]/xs:simpleType", namespaces=XS))
        spec["components"]["schemas"] = dict(reversed(list(spec["components"]["schemas"].items())))
        self.assertEqual(etree.tostring(root), etree.tostring(tree(spec)))

    def rejects(self, spec, category=None):
        with self.assertRaises(SchemaError) as caught:
            generate_xsd(spec, NS)
        if category:
            self.assertEqual(category, caught.exception.category)
        return caught.exception

    def test_minimal_optional_and_required(self):
        spec = document(A=obj({"id": {"type": "integer"}, "comment": {"type": "string"}}, ["id"]))
        root = tree(spec)
        fields = root.xpath("//xs:complexType[@name='A']//xs:element", namespaces=XS)
        self.assertEqual(["1", "0"], [v.get("minOccurs", "1") for v in fields])
        self.assertEqual(["false", "false"], [v.get("nillable", "false") for v in fields])
        self.assertEqual(["xs:integer", "xs:string"], [v.get("type") for v in fields])
        self.assertEqual([], root.xpath("xs:simpleType", namespaces=XS))
        valid = validator(spec)
        self.assertTrue(valid.validate(instance("<id>0</id>")))
        self.assertFalse(valid.validate(instance("<id>0</id>" + nil_field("comment"))))
        self.assertFalse(valid.validate(instance("")))
        self.assertTrue(valid.validate(instance("<id>1</id><comment/>")))

    def test_common_primitive_reference_preserves_facets(self):
        spec = document(Code={"type": "string", "minLength": 2}, A=obj({"code": ref("Code")}, ["code"]))
        root = tree(spec)
        self.assertEqual([], root.xpath("//xs:complexType[@name='Code']", namespaces=XS))
        valid = validator(spec)
        self.assertTrue(valid.validate(instance("<code>AB</code>")))
        self.assertFalse(valid.validate(instance("<code>A</code>")))

    def test_alias_reuses_identity(self):
        root = tree(document(A={"type": "string"}, Alias=ref("A"), Consumer=obj({"value": ref("Alias")})))
        self.assertEqual([], root.xpath("//*[@name='Alias']"))
        self.assertEqual(["tns:A"], root.xpath("//xs:element[@name='value']/@type", namespaces=XS))

    def test_alias_cycle(self):
        self.rejects(document(A=ref("B"), B=ref("A")), "alias-cycle")
        self.rejects(document(A=nullable_ref("B"), B=ref("A")), "alias-cycle")

    def test_nullable_references_and_enum(self):
        state = {"type": "string", "enum": ["ready"]}
        maybe = {**nullable_ref("State"), "default": None}
        schema = obj({"strict": ref("State"), "local": nullable_ref("State"), "alias": ref("Alias")},
                     ["alias"], examples=[{"alias": None}, {"strict": "ready", "local": None, "alias": "ready"}])
        spec = document(State=state, Maybe=maybe, Alias={**ref("Maybe"), "examples": [None]}, A=schema)
        root = tree(spec)
        fields = root.xpath("xs:complexType[@name='A']//xs:element", namespaces=XS)
        self.assertEqual(["tns:State"] * 3, [e.get("type") for e in fields])
        self.assertEqual([None, "true", "true"], [e.get("nillable") for e in fields])
        valid = validator(spec)
        self.assertTrue(valid.validate(instance(nil_field("local") + nil_field("alias"))))
        self.assertFalse(valid.validate(instance(nil_field("strict") + nil_field("alias"))))
        self.assertFalse(valid.validate(instance("<alias>bad</alias>")))
        for invalid in ({}, {"strict": None, "alias": None}):
            schema["examples"] = [invalid]
            self.rejects(spec, "value")
        maybe["anyOf"][1]["default"] = None
        self.assertEqual("$.components.schemas.Maybe.anyOf[1].default", self.rejects(document(State=state, Maybe=maybe), "value").path)

    def test_nullable_type_list_keeps_enum_constraints(self):
        schema = {"type": ["string", "null"], "enum": [None, "ok"], "x-enumNames": ["Empty", "OK"], "default": None}
        spec = document(Choice=schema, A=obj({"choice": ref("Choice")}, ["choice"]))
        valid = validator(spec)
        self.assertTrue(valid.validate(instance(nil_field("choice"))))
        self.assertTrue(valid.validate(instance("<choice>ok</choice>")))
        self.assertFalse(valid.validate(instance("<choice>other</choice>")))
        schema.update(enum=["ok"], **{"x-enumNames": ["OK"]})
        self.rejects(spec, "value")
        del schema["default"]
        self.assertFalse(validator(spec).validate(instance(nil_field("choice"))))

    def test_nullable_object_composition(self):
        base = obj({"id": {"type": "integer"}, "details": obj({"code": {"type": "string"}})}, ["id"])
        flags = obj({"enabled": {"type": "boolean"}})
        body = obj({"label": {"type": ["string", "null"]}}, ["label", "enabled"], allOf=[ref("Base"), ref("Flags")])
        extended = {"anyOf": [body, {"type": "null"}], "examples": [None, {"id": 0, "enabled": False, "label": None}]}
        spec = document(Base=base, Flags=flags, Extended=extended, A=obj({"value": ref("Extended")}, ["value"]))
        root = tree(spec)
        fields = root.xpath("xs:complexType[@name='Extended']//xs:element", namespaces=XS)
        self.assertEqual(["id", "details", "enabled", "label"], [field.get("name") for field in fields])
        self.assertEqual("tns:Base.Details", fields[1].get("type"))
        valid = validator(spec)
        self.assertTrue(valid.validate(instance(nil_field("value"))))
        self.assertFalse(valid.validate(instance("")))
        self.assertTrue(valid.validate(instance("<value><id>0</id><enabled>false</enabled>" + nil_field("label") + "</value>")))
        self.assertFalse(valid.validate(instance("<value><id>0</id>" + nil_field("label") + "</value>")))
        extended["examples"] = [{"id": 0, "enabled": False}]
        self.assertEqual("$.components.schemas.Extended.examples[0].label", self.rejects(spec, "value").path)
        spec["components"]["schemas"]["Extended"] = {**body, "default": None}
        self.rejects(spec, "value")

    def test_object_composition_constraints(self):
        base = obj({"id": {"type": "integer"}})
        shared = document(Base=base, Left=obj({}, allOf=[ref("Base")]), Right=ref("Base"),
                          A=obj({}, ["id"], allOf=[ref("Left"), ref("Right")]))
        self.assertTrue(validator(shared).validate(instance("<id>5</id>")))
        self.assertFalse(validator(shared).validate(instance("")))
        for invalid in (document(A=obj({}, allOf=[ref("A")])), document(A=obj({}, allOf=[ref("B")]), B={"type": "string"}),
                        document(A=obj({"id": {"type": "string"}}, allOf=[ref("Base")]), Base=base),
                        document(A=obj({"extra": {"type": "string"}}, allOf=[ref("Base")]), Base={**base, "additionalProperties": False})):
            self.rejects(invalid, "representation")

    def test_inherited_row_keeps_its_declaring_type(self):
        row = obj({"id": {"type": "integer"}}, ["id"])
        base = obj({"row": {"type": "array", "minItems": 1, "items": row}}, ["row"])
        # A is compiled before Base. Z inherits the same field through an alias.
        spec = document(Base=base, Alias=ref("Base"), A=obj({"extra": {"type": "string"}}, allOf=[ref("Base")]),
                        Z=obj({}, allOf=[ref("Alias")]))
        root = tree(spec)
        for owner in ("Base", "A", "Z"):
            field = root.find(f"xs:complexType[@name='{owner}']/xs:sequence/xs:element[@name='row']", XS)
            self.assertEqual(("tns:Base.Row", "1"), (field.get("type"), field.get("maxOccurs", "1")))
        self.assertEqual(1, len(root.findall("xs:complexType[@name='Base.Row']", XS)))
        item = root.find("xs:complexType[@name='Base.Row']/xs:sequence/xs:element", XS)
        self.assertEqual(("tns:Base.Row.Row", "unbounded"), (item.get("type"), item.get("maxOccurs")))
        valid = validator(spec)
        self.assertTrue(valid.validate(instance("<row><row><id>1</id></row></row><extra>ok</extra>")))
        self.assertFalse(valid.validate(instance("<extra>ok</extra>")))

        base["properties"]["row"]["minItems"] = 2
        base["required"] = []
        spec["components"]["schemas"]["A"]["required"] = ["row"]
        root = tree(spec)
        for owner, lower in (("Base", "0"), ("A", "1")):
            field = root.find(f"xs:complexType[@name='{owner}']/xs:sequence/xs:element[@name='row']", XS)
            self.assertEqual(("tns:Base.Row", lower), (field.get("type"), field.get("minOccurs", "1")))
        self.assertTrue(validator(spec).validate(instance("<row><row><id>1</id></row><row><id>2</id></row></row>")))

    def test_allof_fields_compare_constraints_separately_from_annotations(self):
        field = {"type": "integer", "minimum": 1}
        base = obj({"id": {**field, "title": "Base ID", "default": 1}}, ["id"])
        other = obj({"id": {**field, "description": "Other ID", "$comment": "from another source"}})
        local = {**field, "description": "Local ID", "examples": [2], "deprecated": False}
        spec = document(Base=base, Other=other, Shared=obj({}, allOf=[ref("Base"), ref("Other")]),
                        A=obj({"id": local}, allOf=[ref("Base"), ref("Other")]))
        root = tree(spec)
        for owner, label in (("Base", "Base ID"), ("Shared", "Other ID"), ("A", "Local ID")):
            element = root.find(f"xs:complexType[@name='{owner}']/xs:sequence/xs:element[@name='id']", XS)
            self.assertEqual(label, element.findtext("xs:annotation/xs:documentation", namespaces=XS))
        valid = validator(spec)
        self.assertTrue(valid.validate(instance("<id>2</id>")))
        self.assertFalse(valid.validate(instance("<id>0</id>")))
        self.assertFalse(valid.validate(instance("")))
        local["examples"] = [0]
        self.assertEqual("$.components.schemas.A.properties.id.examples[0]", self.rejects(spec, "value").path)
        local["examples"] = [2]
        base["properties"]["id"]["default"] = 0
        self.assertEqual("$.components.schemas.Base.properties.id.default", self.rejects(spec, "value").path)
        base["properties"]["id"]["default"] = 1
        local["minimum"] = 0
        self.rejects(spec, "representation")

    def test_allof_preserves_nested_property_names_and_xdto_layout(self):
        item = obj({"description": {"type": "string", "title": "Original"}}, ["description"])
        array = {"type": "array", "items": item}
        override = copy.deepcopy(array)
        override["items"]["properties"]["description"]["title"] = "Updated"
        spec = document(Base=obj({"list": array}), A=obj({"list": override}, allOf=[ref("Base")],
                                                         examples=[{"list": [{"description": "abc"}]}]))
        tree(spec)
        override["items"]["properties"]["description"]["type"] = "integer"
        self.rejects(spec, "representation")
        override["items"]["properties"]["description"]["type"] = "string"
        override["items"]["x-ordered"] = False
        self.rejects(spec, "representation")

    def test_alias_in_optional_object_recursion(self):
        root = tree(document(Alias=ref("ОбщиеСвойстваNode"), ОбщиеСвойстваNode=obj({"parent": ref("Alias")})))
        self.assertEqual(1, len(root.xpath("//xs:complexType", namespaces=XS)))

    def test_channel_name_of_alias_is_applied_to_target(self):
        for alias in (ref("Base"), nullable_ref("Base")):
            spec = document(Base=obj({}), Alias=alias)
            spec["channels"] = {"one": {"address": "crm.order.changed", "messages": {"inline": {"payload": ref("Alias")}}}}
            self.assertEqual(["Order"], tree(spec, prefix="crm.", suffix=".changed").xpath("//xs:complexType/@name", namespaces=XS))

    def test_required_containment_cycle(self):
        self.rejects(document(ОбщиеСвойстваA=obj({"next": ref("ОбщиеСвойстваA")}, ["next"])), "object-cycle")
        recursive = obj({"next": nullable_ref("Node")}, ["next"], examples=[{"next": {"next": None}}])
        self.assertTrue(validator(document(Node=recursive), "Node").validate(instance(nil_field("next"))))

    def test_reference_depth_limit(self):
        schemas = {f"ОбщиеСвойстваN{i}": obj({"next": ref(f"ОбщиеСвойстваN{i+1}")}) for i in range(110)}
        schemas["ОбщиеСвойстваN110"] = obj({})
        self.rejects({"components": {"schemas": schemas}}, "limit")

    def test_uuid_shared_type_and_strict_shape(self):
        spec = document(UUID={"type": "string", "format": "uuid"}, A=obj({"id": ref("UUID"), "other": {"type": ["string", "null"], "format": "uuid"}}, ["id"]))
        root = tree(spec)
        self.assertEqual(1, len(root.xpath("//xs:simpleType[@name='UUID']", namespaces=XS)))
        valid = validator(spec)
        uuid = "11111111-1111-1111-1111-111111111111"
        self.assertTrue(valid.validate(instance(f"<id>{uuid}</id>" + nil_field("other"))))
        self.assertFalse(valid.validate(instance(f"<id>x{uuid}x</id>")))
        self.assertFalse(valid.validate(instance("<id>not-a-uuid</id>")))

    def test_uuid_name_collision(self):
        self.rejects(document(UUID={"type": "string"}, A=obj({"id": {"type": "string", "format": "uuid"}})), "name-conflict")

    def test_inline_group_gets_semantic_name(self):
        root = tree(document(A=obj({"address": obj({"city": {"type": "string"}, "zip": {"type": "string"}})})))
        self.assertEqual(["tns:A.Address"], root.xpath("//xs:element[@name='address']/@type", namespaces=XS))

    def test_referenced_plain_group_gets_shared_identity(self):
        root = tree(document(Address=obj({"city": {"type": "string"}}), A=obj({"address": ref("Address")})))
        self.assertEqual(["tns:Address"], root.xpath("//xs:element[@name='address']/@type", namespaces=XS))
        self.assertEqual(1, len(root.xpath("xs:complexType[@name='Address']", namespaces=XS)))

    def test_named_object_keeps_its_array_field(self):
        spec = document(Lines=obj({"entry": {"type": "array", "items": ref("Line"), "minItems": 1, "maxItems": 3}}), Line=obj({"quantity": {"type": "number"}}, ["quantity"]), A=obj({"lines": nullable_ref("Lines")}))
        root = tree(spec)
        self.assertEqual(["tns:Lines.Entry"], root.xpath("//xs:complexType[@name='Lines']//xs:element/@type", namespaces=XS))
        self.assertEqual(["tns:Line"], root.xpath("//xs:complexType[@name='Lines.Entry']//xs:element/@type", namespaces=XS))
        valid = validator(spec)
        self.assertTrue(valid.validate(instance("<lines/>")))
        self.assertTrue(valid.validate(instance(nil_field("lines"))))
        row = "<row><quantity>1</quantity></row>"
        self.assertTrue(valid.validate(instance("<lines><entry>" + row + "</entry></lines>")))
        self.assertFalse(valid.validate(instance("<lines><entry/></lines>")))
        self.assertFalse(valid.validate(instance("<lines><entry>" + row * 4 + "</entry></lines>")))

    def test_array_and_object_with_row_have_distinct_xml_and_json_shapes(self):
        strings = {"type": "array", "minItems": 1, "items": {"type": "string"}}
        with_array = document(A=obj({"tags": strings}, examples=[{"tags": ["x"]}]))
        with_object = document(A=obj({"tags": obj({"row": strings}, ["row"])},
                                     examples=[{"tags": {"row": ["x"]}}]))
        array_xml = instance("<tags><row>x</row></tags>")
        object_xml = instance("<tags><row><row>x</row></row></tags>")
        self.assertTrue(validator(with_array).validate(array_xml))
        self.assertFalse(validator(with_array).validate(object_xml))
        self.assertTrue(validator(with_object).validate(object_xml))
        self.assertFalse(validator(with_object).validate(array_xml))
        with_array["components"]["schemas"]["A"]["examples"] = [{"tags": {"row": ["x"]}}]
        with_object["components"]["schemas"]["A"]["examples"] = [{"tags": ["x"]}]
        self.rejects(with_array, "value")
        self.rejects(with_object, "value")

    def test_singleton_array_of_nullable_items_is_distinct_from_nullable_scalar(self):
        integer = {"type": ["integer", "null"]}
        one = {"type": "array", "minItems": 1, "maxItems": 1, "items": integer}
        scalar = validator(document(A=obj({"v": integer}, ["v"], examples=[{"v": None}])))
        spec = document(A=obj({"v": one}, ["v"], examples=[{"v": [None]}, {"v": [5]}]))
        array = validator(spec)
        for xml in (nil_field("v"), "<v>5</v>"):
            self.assertTrue(scalar.validate(instance(xml)))
            self.assertFalse(array.validate(instance(xml)))
        for xml in ("<v>" + nil_field("row") + "</v>", "<v><row>5</row></v>"):
            self.assertTrue(array.validate(instance(xml)))
            self.assertFalse(scalar.validate(instance(xml)))
        for xml in ("", "<v/>", "<v><row>1</row><row>2</row></v>"):
            self.assertFalse(array.validate(instance(xml)))
        spec["components"]["schemas"]["A"]["examples"] = [{"v": None}]
        self.rejects(spec, "value")
        one["type"] = ["array", "null"]
        array = validator(spec)
        self.assertTrue(array.validate(instance(nil_field("v"))))
        self.assertTrue(array.validate(instance("<v>" + nil_field("row") + "</v>")))

    def test_required_rows_cardinality(self):
        spec = document(A=obj({"row": {"type": "array", "minItems": 1, "maxItems": 2, "items": obj({"name": {"type": "string"}})}}, ["row"]))
        valid = validator(spec)
        self.assertFalse(valid.validate(instance("")))
        self.assertFalse(valid.validate(instance("<row/>")))
        self.assertTrue(valid.validate(instance("<row><row><name>one</name></row></row>")))

    def test_xml_bounds_for_tags_and_table_rows(self):
        bounds = {"type": "array", "minItems": 2, "maxItems": 10}
        valid = validator(document(A=obj({"tags": {**bounds, "items": {"type": "string"}},
                                          "lines": {**bounds, "items": obj({})}}, ["tags", "lines"])))
        for count in (0, 1, 2, 10, 11):
            for tags, rows in ((count, 2), (2, count)):
                with self.subTest(tags=tags, rows=rows):
                    xml = "<tags>x</tags>" * tags + "<lines>" + "<row/>" * rows + "</lines>"
                    self.assertEqual(2 <= count <= 10, valid.validate(instance(xml)))

    def test_unrepresentable_collections_rejected(self):
        for limit in (True, -1):
            with self.subTest(limit=limit):
                self.rejects(document(A=obj({"row": {"type": "array", "maxItems": limit, "items": obj({})}})))
        self.rejects(document(A={"type": "array", "items": {"type": "array", "items": obj({})}}), "representation")

    def test_inline_enum_in_table_row(self):
        spec = document(A=obj({"row": {"type": "array", "items": obj({"kind": {"type": "string", "enum": ["one", "two"]}}, ["kind"])}}))
        valid = validator(spec)
        self.assertTrue(valid.validate(instance("<row><row><kind>one</kind></row></row>")))
        self.assertFalse(valid.validate(instance("<row><row><kind>other</kind></row></row>")))

    def test_simple_lists_among_properties(self):
        spec = document(A=obj({"id": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string", "maxLength": 50}}, "fixedTags": {"type": "array", "minItems": 1, "maxItems": 3, "items": {"type": "string", "minLength": 2, "maxLength": 30}}}, ["fixedTags"]))
        valid = validator(spec)
        self.assertTrue(valid.validate(instance("<tags/><fixedTags>ab</fixedTags>")))
        self.assertFalse(valid.validate(instance(nil_field("tags") + "<fixedTags>ab</fixedTags>")))
        self.assertFalse(valid.validate(instance("")))
        self.assertFalse(valid.validate(instance("<fixedTags>a</fixedTags>")))
        self.assertFalse(valid.validate(instance("<fixedTags>ab</fixedTags>" * 4)))
        self.assertFalse(valid.validate(instance("<tags><row>" + "x" * 51 + "</row></tags><fixedTags>ab</fixedTags>")))

    def test_legacy_document_collection_definitions(self):
        legacy = load_document(SCRIPT.parent.parent / "examples" / "asyncapi_example.yaml")
        source = legacy["components"]["schemas"]["TestDocumentPayload"]
        fields = {key: source["properties"][key] for key in ("tags", "fixedTags", "lines")}
        spec = document(A=obj(fields, ["fixedTags", "lines"]), LineStatus=legacy["components"]["schemas"]["LineStatus"])
        root = etree.fromstring(generate_xsd(spec, NS))
        self.assertEqual(root.xpath("string(xs:complexType[@name='A']/xs:sequence/xs:element[@name='fixedTags']/@maxOccurs)", namespaces=XS), "3")
        self.assertEqual(root.xpath("string(xs:complexType[@name='A.Lines']/xs:sequence/"
                                    "xs:element[@name='row']/@maxOccurs)", namespaces=XS), "100")

    def test_table_among_properties_and_json_examples(self):
        spec = document(A=obj({"id": {"type": "string"}, "lines": {"type": "array", "minItems": 1, "maxItems": 2, "items": obj({"quantity": {"type": "integer"}}, ["quantity"]), "examples": [[{"quantity": 1}]]}}, ["lines"], examples=[{"lines": [{"quantity": 1}]}]))
        valid = validator(spec)
        self.assertTrue(valid.validate(instance("<lines><row><quantity>1</quantity></row></lines>")))
        self.assertFalse(valid.validate(instance("")))
        self.assertFalse(valid.validate(instance("<lines/>")))
        self.assertFalse(valid.validate(instance("<lines>" + "<row><quantity>1</quantity></row>" * 3 + "</lines>")))
        spec["components"]["schemas"]["A"]["examples"] = [{"lines": []}]
        self.rejects(spec, "value")

    def test_multiple_tables_have_distinct_row_types(self):
        spec = document(A=obj({"first": {"type": "array", "items": obj({"name": {"type": "string"}})}, "second": {"type": "array", "items": obj({"count": {"type": "integer"}})}}))
        valid = validator(spec)
        self.assertTrue(valid.validate(instance("<first><row><name>a</name></row></first><second><row><count>2</count></row></second>")))

    def test_simple_enum_list_and_array_annotations(self):
        spec = document(Code={"type": "string", "enum": ["one", "two"]}, A=obj({"tags": {"type": "array", "items": ref("Code"), "default": ["one"], "examples": [["two"]]}}))
        valid = validator(spec)
        self.assertTrue(valid.validate(instance("<tags><row>one</row><row>two</row></tags>")))
        self.assertFalse(valid.validate(instance("<tags><row>other</row></tags>")))
        spec["components"]["schemas"]["A"]["properties"]["tags"]["default"] = ["other"]
        self.rejects(spec, "value")

    def test_enum_and_annotations(self):
        root = tree(document(State={"type": "string", "enum": ["new", "done"], "x-enumNames": ["New", "Done"]}))
        self.assertEqual(["new", "done"], root.xpath("//xs:enumeration/@value", namespaces=XS))
        for schema in ({"type": "integer", "enum": ["wrong"]}, {"type": "string", "enum": []},
                       {"type": "string", "enum": ["a", "a"]}, {"type": "string", "enum": ["a"], "x-enumNames": []}):
            self.rejects(document(A=schema))

    def test_integer_accepts_integral_decimal_values(self):
        tree(document(A={"type": "integer", "enum": [Decimal("1.0"), 2], "default": Decimal("1.00")}))
        self.rejects(document(A={"type": "integer", "enum": [Decimal("1.1")]}), "value")

    def test_name_collisions(self):
        self.rejects({"components": {"schemas": {"order-details": obj({}), "order_details": obj({})}}}, "name-conflict")
        tree(document(A=obj({"some-name": {"type": "string"}, "some_name": {"type": "integer"}})))
        tree(document(A=obj({"some-name": {"type": "string", "minLength": 1}, "some_name": {"type": "integer", "minimum": 1}})))

    def test_unknown_keywords_formats_and_wrong_required(self):
        for schema in ({"allOf": [ref("A")]}, {"type": "string", "const": "fixed"},
                       {"type": "string", "format": "custom"}, {"type": ["string", "integer", "null"]},
                       {"type": [None, "string"]}, {"type": "null"}, {"type": "string", "nullable": True},
                       {"anyOf": [{"type": "string"}, {"type": "integer"}]}, {"oneOf": [ref("A")]},
                       {"type": "string", "additionalProperties": True},
                       {"type": "string", "minimum": 1}):
            self.rejects(document(A=schema))
        for required in (["missing"], ["value", "value"], "value", [True]):
            self.rejects(document(A=obj({"value": {"type": "string"}}, required) if isinstance(required, list) else {"type": "object", "properties": {}, "required": required}), "required")

    def test_refs_in_annotations_are_not_dependencies(self):
        tree(document(A=obj({"literal": {"type": "string"}}, examples=[{"literal": "#/components/schemas/NotAType"}], **{"x-data": {"$ref": "https://example.invalid"}})))

    def test_unsupported_or_unknown_reference(self):
        for value in ("https://example.invalid/A", "#/components/messages/A", "#/components/schemas/missing"):
            self.rejects(document(A=obj({"value": {"$ref": value}})), "reference")

    def test_decimal_precision_and_integer_bounds(self):
        huge = Decimal("1234567890.123456789012")
        root = tree(document(A={"type": "number", "minimum": huge, "multipleOf": Decimal("0.0100")}))
        self.assertEqual([str(huge)], root.xpath("//xs:minInclusive/@value", namespaces=XS))
        self.assertEqual(["2"], root.xpath("//xs:fractionDigits/@value", namespaces=XS))
        spec = document(A={"type": "integer", "exclusiveMinimum": Decimal("1.5"), "maximum": Decimal("3.8")})
        valid = validator(spec)
        self.assertTrue(valid.validate(instance("2")))
        self.assertFalse(valid.validate(instance("1")))
        self.rejects(document(A={"type": "integer", "minimum": Decimal("0.1"), "maximum": Decimal("0.9")}), "facet")

    def test_invalid_facets_and_nonexact_step(self):
        for schema in ({"type": "number", "minimum": True}, {"type": "number", "minimum": 2, "maximum": 1},
                       {"type": "string", "minLength": -1}, {"type": "string", "minLength": 2, "maxLength": 1},
                       {"type": "number", "multipleOf": Decimal("0.05")},
                       {"type": "integer", "minimum": 0, "exclusiveMinimum": 1}):
            self.rejects(document(A=schema))

    def test_portable_regex_preserves_search(self):
        spec = document(A={"type": "string", "pattern": "[A-Z]{2}"})
        valid = validator(spec)
        for value in ("AB", "zABz", "\nAB\n"):
            self.assertTrue(valid.validate(instance(value)), value)
        self.assertFalse(valid.validate(instance("Ab")))
        for pattern in (".+", "(a|b)", r"\w+", "[z-a]", "a+?"):
            self.rejects(document(A={"type": "string", "pattern": pattern}), "pattern")

    def test_anchored_patterns(self):
        valid = validator(document(A=obj({"code": {"type": "string", "pattern": "^[A-Z]{2}$"}})))
        for text in ("AB",):
            self.assertTrue(valid.validate(instance(f"<code>{text}</code>")))
        for text in ("xAB", "ABx", "A", "AB\n", "AB\u2028", "AB\n\n"):
            self.assertFalse(valid.validate(instance(f"<code>{text}</code>")))

    def test_closed_objects_and_email_annotation(self):
        array = tree(document(Emails={"type": "array", "items": {"type": "string", "format": "email"}}))
        self.assertEqual(["xs:string"], array.xpath("//xs:element[@name='row']/@type", namespaces=XS))
        self.assertIn("format: email", " ".join(array.xpath("//xs:documentation/text()", namespaces=XS)))
        spec = document(A=obj({"email": {"type": "string", "format": "email", "maxLength": 3}}, additionalProperties=False, examples=[{"email": "a@b"}]))
        root = tree(spec)
        self.assertIn("format: email", " ".join(root.xpath("//xs:documentation/text()", namespaces=XS)))
        spec["components"]["schemas"]["A"]["examples"] = [{"email": "a@b", "extra": 1}]
        self.rejects(spec, "value")

    def test_object_flags_apply_to_each_definition(self):
        unordered = {"x-ordered": False}
        row = obj({"qty": {"type": "integer"}, "unit": {"type": "string"}},
                  additionalProperties=True, **unordered)
        spec = document(A=obj({"header": ref("Header"), "lines": {"type": "array", "items": row}},
                              additionalProperties=True, **unordered),
                        Header=obj({"details": {"type": "object", "additionalProperties": True, **unordered}},
                                   additionalProperties=False),
                        List=obj({"values": {"type": "array", "minItems": 1, "items": {"type": "string"}}}, **unordered),
                        Direct=obj({"values": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                                    "other": {"type": "string"}}, ["values"], **unordered))
        root = tree(spec)
        self.assertEqual({"A", "A.Lines.Row", "Header.Details"},
                         set(root.xpath("xs:complexType[xs:anyAttribute]/@name", namespaces=XS)))
        self.assertEqual({"A", "Header.Details", "A.Lines.Row", "List"},
                         set(root.xpath("xs:complexType[xs:all]/@name", namespaces=XS)))
        self.assertEqual(["Direct"], root.xpath(
            "xs:complexType[xs:sequence/xs:choice[@minOccurs='0' and not(*)]]/@name", namespaces=XS))
        self.assertEqual({"Header", "A.Lines", "List.Values"},
                         set(root.xpath("xs:complexType[xs:sequence[not(xs:choice)]]/@name", namespaces=XS)))
        valid = validator(spec)
        header = "<header><details extra='ok'/></header>"
        lines = "<lines><row extra='ok'><unit>pcs</unit><qty>2</qty></row></lines>"
        self.assertTrue(valid.validate(instance(lines + header)))
        self.assertFalse(valid.validate(instance(lines + header.replace("<header>", "<header extra='x'>"))))
        self.assertFalse(valid.validate(instance(lines.replace("<qty>2</qty>", "<qty>x</qty>") + header)))

    def test_only_boolean_false_on_objects_enables_unordered_mode(self):
        fields = {"first": {"type": "string"}, "second": {"type": "string"}}
        for options in ({}, {"x-ordered": True}, {"x-ordered": "false"}, {"x-ordered": 0}):
            with self.subTest(options=options):
                valid = validator(document(A=obj(fields, **options)))
                self.assertTrue(valid.validate(instance("<first>a</first><second>b</second>")))
                self.assertFalse(valid.validate(instance("<second>b</second><first>a</first>")))
        root = tree(document(A={"type": "array", "items": obj(fields), "x-ordered": False}))
        self.assertTrue(root.xpath("xs:complexType[@name='A']/xs:sequence[not(xs:choice)]", namespaces=XS))
        self.assertTrue(root.xpath("xs:complexType[@name='A.Row']/xs:sequence[not(xs:choice)]", namespaces=XS))

    def test_additional_properties_in_examples_and_defaults(self):
        extra = {"extra": [{"value": 1}, None]}
        for options in ({}, {"additionalProperties": False}, {"additionalProperties": True}):
            with self.subTest(options=options):
                spec = document(A=obj({"id": {"type": "integer"}}, ["id"], **options,
                                      default={"id": 1, **extra}, examples=[{"id": 2, **extra}]))
                if options.get("additionalProperties"):
                    tree(spec)
                    for invalid in (extra, {"id": "bad", **extra}):
                        spec["components"]["schemas"]["A"]["examples"] = [invalid]
                        self.rejects(spec, "value")
                else:
                    self.rejects(spec, "value")
        for invalid in ({"type": "string"}, "true", "false", 0, 1, None):
            with self.subTest(invalid=invalid):
                error = self.rejects(document(A=obj({}, additionalProperties=invalid)), "unsupported")
                self.assertEqual("$.components.schemas.A.additionalProperties", error.path)

    def test_documentation_uses_trimmed_title(self):
        root = tree(document(A={"type": "string", "title": " Заголовок\n ", "description": " Описание\n\n  в несколько\nстрок "}))
        self.assertEqual(["Заголовок"], root.xpath("//xs:documentation/text()", namespaces=XS))

    def test_documentation_falls_back_to_trimmed_description(self):
        for title in ("", " \n\t "):
            root = tree(document(A={"type": "string", "title": title, "description": " Описание\n\n  в несколько\nстрок "}))
            self.assertEqual(["Описание в несколько строк"], root.xpath("//xs:documentation/text()", namespaces=XS))

    def test_matching_title_and_description_are_not_duplicated(self):
        root = tree(document(A={"type": "string", "title": "Дата", "description": "\n Дата\n\n"}))
        self.assertEqual(["Дата"], root.xpath("//xs:documentation/text()", namespaces=XS))

    def test_root_and_referenced_array_examples(self):
        spec = document(Values={"type": "array", "minItems": 1, "maxItems": 1, "items": {"type": "integer"}, "examples": [[1]]}, A=obj({"values": ref("Values")}, examples=[{"values": [1]}]))
        valid = validator(spec)
        self.assertTrue(valid.validate(instance("<values><row>1</row></values>")))
        self.assertFalse(valid.validate(instance("<values/>")))
        self.assertFalse(valid.validate(instance("<values><row>1</row><row>2</row></values>")))
        spec["components"]["schemas"]["Values"]["examples"] = [[]]
        self.rejects(spec, "value")

    def test_array_alias_reuses_the_named_container(self):
        spec = document(Values={"type": "array", "items": {"type": "string"}}, Alias=nullable_ref("Values"),
                        JsonArray=obj({}), A=obj({"plain": ref("JsonArray"), "values": ref("Alias")}))
        root = tree(spec)
        self.assertEqual(["A", "JsonArray", "Values"], root.xpath("xs:complexType/@name", namespaces=XS))
        self.assertEqual(["row"], root.xpath("xs:complexType[@name='Values']/xs:sequence/xs:element/@name",
                                             namespaces=XS))
        field = root.find("xs:complexType[@name='A']/xs:sequence/xs:element[@name='values']", XS)
        self.assertEqual(("tns:Values", "true"), (field.get("type"), field.get("nillable")))

    def test_zero_and_one_element_simple_arrays(self):
        spec = document(A=obj({"empty": {"type": "array", "minItems": 0, "maxItems": 0, "items": {"type": "string"}}, "single": {"type": "array", "minItems": 1, "maxItems": 1, "items": {"type": "string"}}}, ["single"], examples=[{"single": ["one"], "empty": []}]))
        valid = validator(spec)
        self.assertTrue(valid.validate(instance("<empty/><single><row>one</row></single>")))
        self.assertFalse(valid.validate(instance("<empty><row>x</row></empty><single><row>one</row></single>")))
        self.assertFalse(valid.validate(instance("<single><row>one</row><row>two</row></single>")))

    def test_example_xsd_files_are_reproducible(self):
        examples = SCRIPT.parent.parent / "examples"
        cases = (
            ("kfk-test", "http://v8.fsk.ru/kfk/test/1.0", "1c.", "", "TestCatalogs"),
            ("asyncapi_example", "http://v8.fsk.ru/example/kfk/1.0", "1c.", ".changed", "TestDocument"),
            ("kfk-unit", "http://v8.fsk.ru/kfk/unit/1.0", "", "", "TestConversion"),
        )
        for stem, namespace, prefix, suffix, expected_type in cases:
            with self.subTest(stem=stem):
                generated = generate_xsd(load_document(examples / (stem + ".yaml")), namespace, prefix=prefix, suffix=suffix)
                stored = (examples / (stem + ".xsd")).read_bytes()
                self.assertEqual(generated.replace(b"\r\n", b"\n"), stored.replace(b"\r\n", b"\n"))
                root = etree.fromstring(generated)
                self.assertTrue(root.xpath("xs:complexType[@name=$name]", namespaces=XS, name=expected_type))
                etree.XMLSchema(root)

    def test_required_keys_with_zero_minimum(self):
        fields = {"name": {"type": "string", "minLength": 0}, "number": {"type": "number", "minimum": 0},
                  "tags": {"type": "array", "minItems": 0, "items": {"type": "string"}}}
        example = {"name": "", "number": 0, "tags": []}
        spec = document(A=obj(fields, list(fields), examples=[example]))
        valid = validator(spec)
        self.assertTrue(valid.validate(instance("<name/><number>0</number><tags/>")))
        self.assertFalse(valid.validate(instance("<name/><number>0</number>")))
        for key in fields:
            for invalid in ({k: v for k, v in example.items() if k != key}, {**example, key: None}):
                spec["components"]["schemas"]["A"]["examples"] = [invalid]
                self.assertEqual("$.components.schemas.A.examples[0]." + key, self.rejects(spec, "value").path)

    def test_presence_and_null_matrix(self):
        for required in (False, True):
            for nullable in (False, True):
                with self.subTest(required=required, nullable=nullable):
                    field = {"type": ["null", "string"] if nullable else "string", "minLength": 3}
                    schema = obj({"value": field}, ["value"] if required else [])
                    spec = document(A=schema)
                    element = tree(spec).find(".//xs:element", XS)
                    self.assertEqual(str(int(required)), element.get("minOccurs", "1"))
                    self.assertEqual(str(nullable).lower(), element.get("nillable", "false"))
                    valid = validator(spec)
                    cases = (({}, "", not required), ({"value": None}, nil_field("value"), nullable),
                             ({"value": ""}, "<value/>", False), ({"value": "abc"}, "<value>abc</value>", True))
                    for value, xml, accepted in cases:
                        self.assertEqual(accepted, valid.validate(instance(xml)))
                        schema["examples"] = [value]
                        if accepted:
                            tree(spec)
                        else:
                            self.rejects(spec, "value")
                    del schema["examples"]
                    field["default"] = None
                    if nullable:
                        tree(spec)
                    else:
                        self.assertEqual("$.components.schemas.A.properties.value.default", self.rejects(spec, "value").path)

    def test_default_minimum_for_array_items(self):
        fields = {"text": {"type": "string"}, "integer": {"type": "integer"}, "number": {"type": "number"},
                  "boolean": {"type": "boolean"}, "date": {"type": "string", "format": "date"}, "group": obj({}),
                  "array": {"type": "array", "items": {"type": "string"}}}
        root = tree(document(A=obj(fields, list(fields))))
        elements = root.xpath("xs:complexType[@name='A']/xs:sequence/xs:element", namespaces=XS)
        self.assertEqual(["1"] * 7, [element.get("minOccurs", "1") for element in elements])
        self.assertEqual(["xs:string", "xs:integer", "xs:decimal", "xs:boolean", "xs:date", "tns:A.Group", "tns:A.Array"],
                         [element.get("type") for element in elements])
        self.assertEqual(["0"], root.xpath("xs:complexType[@name='A.Array']//xs:element/@minOccurs", namespaces=XS))
        self.assertTrue(all(element.get("nillable") is None for element in elements))

    def test_working_yaml_profile(self):
        working = SCRIPT.parent.parents[2] / "AsyncAPI-4.15.1.yaml"
        if not working.exists():
            self.skipTest("external working YAML is not part of the tools repository")
        root = etree.fromstring(generate_xsd(load_document(working), NS, prefix="crm.", suffix=".changed"))
        etree.XMLSchema(root)
        guid = root.xpath("xs:complexType[@name='Property.Traits.Row']/*/xs:element[@name='guid']", namespaces=XS)
        self.assertEqual(1, len(guid))
        self.assertEqual("1", guid[0].get("minOccurs", "1"))
        self.assertEqual("false", guid[0].get("nillable", "false"))

    def test_xsd_default_attributes_are_omitted(self):
        root = tree(document(A=obj({"required": {"type": "string"}, "nullable": {"type": ["string", "null"]},
                                    "many": {"type": "array", "minItems": 0, "items": {"type": "string"}}}, ["required", "many"])))
        self.assertEqual([], root.xpath("//xs:element[@minOccurs='1' or @maxOccurs='1' or @nillable='false']", namespaces=XS))
        self.assertTrue(root.xpath("//xs:element[@name='nullable' and @nillable='true']", namespaces=XS))
        self.assertTrue(root.xpath("xs:complexType[@name='A.Many']//xs:element[@name='row' and @minOccurs='0' and @maxOccurs='unbounded']", namespaces=XS))
        self.assertIsNone(root.get("attributeFormDefault"))

    def test_optional_positive_minimum_with_a_sibling(self):
        array = {"type": "array", "minItems": 1, "maxItems": 2, "items": {"type": ["integer", "null"]}}
        schema = obj({"list": array, "other": {"type": "string"}}, examples=[{}, {"list": [None]}, {"list": [1, None]}])
        spec = document(A=schema)
        valid = validator(spec)
        self.assertTrue(valid.validate(instance("")))
        self.assertFalse(valid.validate(instance("<list/>")))
        self.assertFalse(valid.validate(instance(nil_field("list"))))
        self.assertTrue(valid.validate(instance("<list>" + nil_field("row") + "</list>")))
        self.assertFalse(valid.validate(instance("<list>" + nil_field("row") * 3 + "</list>")))
        for invalid in ({"list": []}, {"list": None}):
            schema["examples"] = [invalid]
            self.rejects(spec, "value")

    def test_array_required_minimum_matrix(self):
        flags = (False, True)
        combinations = product(flags, flags, (0, 2), flags, flags, flags)
        for rows, required, lower, referenced, nullable, item_nullable in combinations:
            with self.subTest(rows=rows, required=required, lower=lower, referenced=referenced,
                              nullable=nullable, item_nullable=item_nullable):
                item = obj({"v": {"type": "integer"}}, ["v"]) if rows else {"type": "integer"}
                if item_nullable:
                    item["type"] = [item["type"], "null"]
                array = {"type": ["array", "null"] if nullable else "array",
                         "minItems": lower, "maxItems": 3, "items": item}
                field = ref("Values") if referenced else array
                schema = obj({"list": field, "other": {"type": "string"}}, ["list"] if required else [])
                spec = document(A=schema, Values=array) if referenced else document(A=schema)
                valid = validator(spec)
                wrapped = referenced or rows or nullable or lower == 0 or not required
                tag = "row" if wrapped else "list"
                xml_item = f"<{tag}><v>1</v></{tag}>" if rows else f"<{tag}>1</{tag}>"
                filled = [{"v": 1}] * 2 if rows else [1, 1]
                cases = (({}, "", not required), ({"list": None}, nil_field("list"), nullable),
                         ({"list": []}, "<list/>", lower == 0),
                         ({"list": [None, None]}, nil_field(tag) * 2, item_nullable),
                         ({"list": filled}, xml_item * 2, True),
                         ({"list": filled * 2}, xml_item * 4, False))
                for value, xml, accepted in cases:
                    if wrapped and isinstance(value.get("list"), list) and value["list"]:
                        xml = "<list>" + xml + "</list>"
                    self.assertEqual(accepted, valid.validate(instance(xml)), xml)
                    schema["examples"] = [value]
                    if accepted:
                        tree(spec)
                    else:
                        self.rejects(spec, "value")
                del schema["examples"]
                field["default"] = None
                if nullable:
                    tree(spec)
                else:
                    self.rejects(spec, "value")

    def test_reference_zero_minimum_and_nullable_context(self):
        spec = document(Text={"type": "string", "minLength": 0},
                        A=obj({"text": ref("Text")}, ["text"], examples=[{"text": ""}]))
        root = tree(spec)
        self.assertEqual("1", root.find(".//xs:element", XS).get("minOccurs", "1"))
        for invalid in ({}, {"text": None}):
            spec["components"]["schemas"]["A"]["examples"] = [invalid]
            self.rejects(spec, "value")

        for minimum in (Decimal("-0.5"), Decimal("0"), Decimal("0.5")):
            with self.subTest(minimum=minimum):
                number = {"type": "integer", "minimum": minimum}
                root = tree(document(Number=number, Alias=ref("Number"),
                                     A=obj({"direct": number, "linked": ref("Alias")}, ["direct", "linked"])))
                fields = root.xpath("xs:complexType[@name='A']/xs:sequence/xs:element", namespaces=XS)
                self.assertEqual(["1", "1"], [field.get("minOccurs", "1") for field in fields])

    def test_integral_decimal_cardinality_and_invalid_enum_labels(self):
        tree(document(A=obj({"list": {"type": "array", "minItems": Decimal('1.0'), "maxItems": Decimal('2.0'), "items": {"type": "string"}}})))
        self.rejects(document(A={"type": "string", "enum": ["one"], "x-enumNames": None}), "annotation")

    def test_unrepresentable_xml_value_has_original_path(self):
        error = self.rejects(document(A={"type": "string", "examples": ["\x00"]}), "representation")
        self.assertEqual("$.components.schemas.A.examples[0]", error.path)

    def test_portable_regex_literal_escapes_and_digits(self):
        for pattern, good, bad in ((r"\^", "x^x", "xx"), (r"a\.", "xa.x", "xabx"), (r"\d{2}", "x12x", "x1x")):
            valid = validator(document(A={"type": "string", "pattern": pattern}))
            self.assertTrue(valid.validate(instance(good)))
            self.assertFalse(valid.validate(instance(bad)))

    def test_large_numeric_and_pattern_representations_are_bounded(self):
        self.rejects(document(A={"type": "number", "minimum": Decimal("1e100000")}), "limit")
        self.rejects(document(A={"type": "string", "pattern": "a{10000000000}"}), "limit")
        self.rejects(document(A={"type": "string", "pattern": "a" * 4097}), "limit")
        # A valid decimal beyond libxml's implementation capacity must fail,
        # rather than being truncated or published as a usable XSD.
        error = self.rejects(document(A={"type": "number", "minimum": Decimal("123456789012345678901234567890.123456789")}))
        self.assertEqual("$.components.schemas.A", error.path)

    def test_defaults_examples_and_enum_members_are_validated(self):
        tree(document(A={"type": "integer", "default": 0, "examples": [0, 1]}))
        for schema in ({"type": "integer", "minimum": 1, "default": 0},
                       {"type": "string", "minLength": 2, "enum": ["x"]},
                       {"type": "boolean", "examples": ["false"]},
                       obj({"name": {"type": "string"}}, ["name"], default={})):
            self.rejects(document(A=schema))

    def test_message_examples_match_schema_examples(self):
        body = obj({"comment": {"type": ["string", "null"]},
                    "tags": {"type": "array", "minItems": 1, "maxItems": 2, "items": {"type": "string"}}},
                   ["comment"])
        spec = document(Body=body, Alias=ref("Body"))
        message = {"payload": ref("Alias")}
        spec["components"]["messages"] = {"Event": message}
        link = {"$ref": "#/components/messages/Event"}
        spec["channels"] = {"first": {"messages": {"event": link}}, "second": {"messages": {"event": link}}}
        expected = generate_xsd(spec, NS)
        cases = (({"comment": None}, None), ({"comment": "", "tags": ["a", "b"]}, None),
                 ({}, ".comment"), (None, ""), ({"comment": "", "tags": []}, ".tags"),
                 ({"comment": "", "tags": ["a", "b", "c"]}, ".tags"),
                 ({"comment": "", "tags": [None]}, ".tags[0]"))
        for value, error_suffix in cases:
            with self.subTest(value=value):
                body["examples"] = [value]
                if error_suffix is None:
                    self.assertEqual(expected, generate_xsd(spec, NS))
                else:
                    self.assertEqual("$.components.schemas.Body.examples[0]" + error_suffix,
                                     self.rejects(spec, "value").path)
                del body["examples"]
                message["examples"] = [{"headers": {"origin": "test"}}, {"payload": value}]
                if error_suffix is None:
                    self.assertEqual(expected, generate_xsd(spec, NS))
                else:
                    self.assertEqual("$.components.messages.Event.examples[1].payload" + error_suffix,
                                     self.rejects(spec, "value").path)
                del message["examples"]

    def test_inline_channel_payload_examples_do_not_publish_types(self):
        spec = document(Code={"type": "string", "enum": ["A"]})
        row = obj({"code": ref("Code"), "amount": {"type": "integer", "minimum": 2}}, ["code", "amount"])
        message = {"payload": {"type": ["array", "null"], "minItems": 1, "items": row}}
        spec["channels"] = {"events": {"messages": {"inline": message}}}
        expected = generate_xsd(spec, NS)
        message["examples"] = [{"payload": None}, {"payload": [{"code": "A", "amount": 2}]}]
        self.assertEqual(expected, generate_xsd(spec, NS))
        message["examples"].append({"payload": [{"code": "A", "amount": 1}]})
        self.assertEqual("$.channels.events.messages.inline.examples[2].payload[0].amount",
                         self.rejects(spec, "value").path)

    def test_inline_uuid_format_coexists_with_component_named_uuid(self):
        spec = document(UUID={"type": "integer"})
        expected = generate_xsd(spec, NS)
        body = obj({"id": {"type": "string", "format": "uuid"}, "sequence": ref("UUID")}, ["id", "sequence"])
        value = {"id": "550e8400-e29b-41d4-a716-446655440000", "sequence": 3}
        spec["components"]["messages"] = {"Event": {"payload": body, "examples": [{"payload": value}]}}
        self.assertEqual(expected, generate_xsd(spec, NS))
        value["id"] = "invalid"
        self.assertEqual("$.components.messages.Event.examples[0].payload.id", self.rejects(spec, "value").path)

    def test_message_payload_uses_nullability_of_the_referenced_alias(self):
        spec = document(Count={"type": "integer"}, Maybe=nullable_ref("Count"))
        expected = generate_xsd(spec, NS)
        message = {"payload": ref("Maybe"), "examples": [{"payload": None}, {"payload": 0}]}
        spec["components"]["messages"] = {"CountEvent": message}
        self.assertEqual(expected, generate_xsd(spec, NS))
        message["payload"] = ref("Count")
        self.assertEqual("$.components.messages.CountEvent.examples[0].payload", self.rejects(spec, "value").path)

    def test_stable_schema_order_and_input_not_mutated(self):
        spec = document(B=obj({"name": {"type": "string"}}), A={"type": "string"})
        before = copy.deepcopy(spec)
        first = generate_xsd(spec, NS)
        second = generate_xsd(document(A={"type": "string"}, B=obj({"name": {"type": "string"}})), NS)
        self.assertEqual(first, second)
        self.assertEqual(before, spec)

    def test_optional_channel_naming_all_messages(self):
        spec = document(A=obj({}), B=obj({}))
        spec["components"]["messages"] = {"First": {"payload": ref("A")}, "Second": {"payload": ref("B")}}
        spec["channels"] = {"one": {"address": "crm.order.changed", "messages": {"a": {"$ref": "#/components/messages/First"}, "b": {"$ref": "#/components/messages/Second"}}}}
        # Both messages mapped to the same name would collide; the second cannot disappear.
        with self.assertRaises(SchemaError):
            generate_xsd(spec, NS, prefix="crm.", suffix=".changed")
        spec["channels"]["one"]["messages"].pop("b")
        root = tree(spec, prefix="crm.", suffix=".changed")
        self.assertEqual(["B", "Order"], root.xpath("//xs:complexType/@name", namespaces=XS))
        spec["channels"]["other"] = {"address": "crm.other.changed", "messages": {"a": {"$ref": "#/components/messages/First"}}}
        with self.assertRaises(SchemaError) as caught:
            generate_xsd(spec, NS, prefix="crm.", suffix=".changed")
        self.assertEqual("name-conflict", caught.exception.category)

    def test_namespace_and_shapes(self):
        for spec in ({}, {"components": {"schemas": {}}}, {"components": {"schemas": []}}):
            self.rejects(spec, "shape")
        for namespace in ("", ":bad", "relative", "http://www.w3.org/2001/XMLSchema", "http://v8.1c.ru/edi/edi_stnd/EnterpriseData/1.25", "urn:with space"):
            with self.assertRaises(SchemaError):
                generate_xsd(document(A=obj({})), namespace)


class FileTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="kafka-xdto-tests-")
        self.addCleanup(self.directory.cleanup)
        self.source = Path(self.directory.name) / "input.yaml"
        self.output = Path(self.directory.name) / "output.xsd"

    def source_text(self, text):
        self.source.write_text(text, encoding="utf-8")

    def test_loader_duplicates_and_cycles(self):
        for text in ("a: 1\na: 2\n", "a: &cycle {next: *cycle}\n", "true: value\n", "a: &base {x: 1}\nb: {<<: *base}\n", "a: !!float .nan\n"):
            self.source_text(text)
            with self.assertRaises(SchemaError):
                load_document(self.source)

    def test_loader_bounds_alias_amplification_and_nesting(self):
        text = "a0: &a0 [x]\n" + "".join(f"a{i}: &a{i} [*a{i-1}, *a{i-1}]\n" for i in range(1, 20))
        self.source_text(text)
        with self.assertRaises(SchemaError) as caught:
            load_document(self.source)
        self.assertEqual("limit", caught.exception.category)
        self.source_text("a: " + "[" * 150 + "x" + "]" * 150)
        with self.assertRaises(SchemaError):
            load_document(self.source)

    def test_loader_json_scalars_and_decimal_precision(self):
        self.source_text("date: 2026-09-15\nyes: yes\nflag: false\nvalue: 1.23456789012345678901234567890\nexponent: 1e-30\n")
        value = load_document(self.source)
        self.assertEqual("2026-09-15", value["date"])
        self.assertEqual("yes", value["yes"])
        self.assertIs(False, value["flag"])
        self.assertEqual(Decimal("1.23456789012345678901234567890"), value["value"])
        self.assertEqual(Decimal("1e-30"), value["exponent"])

    def test_conversion_and_same_path(self):
        self.source_text("components:\n  schemas:\n    A: {type: string}\n")
        convert_file(self.source, self.output, NS)
        etree.XMLSchema(etree.parse(str(self.output)))
        with self.assertRaises(SchemaError):
            convert_file(self.source, self.source, NS)

    def test_documented_example_end_to_end(self):
        result = subprocess.run([sys.executable, str(SCRIPT), str(SCRIPT.parent / "supported-example.yaml"), str(self.output), "-n", NS], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        root = etree.parse(str(self.output))
        etree.XMLSchema(root)
        self.assertEqual(["tns:OrderLines.Row"], root.xpath("//xs:complexType[@name='OrderLines']//xs:element/@type", namespaces=XS))
        row = root.xpath("//xs:complexType[@name='OrderLines.Row']//xs:element", namespaces=XS)[0]
        self.assertEqual(("tns:OrderLine", "0", "100"), (row.get("type"), row.get("minOccurs"), row.get("maxOccurs")))

    def test_exported_nullable_yaml(self):
        self.source_text("""components:
  schemas:
    State: {type: string, enum: [active]}
    MaybeState:
      anyOf:
        - type: 'null'
        - $ref: '#/components/schemas/State'
    States:
      type: [array, 'null']
      minItems: 1
      items: {$ref: '#/components/schemas/MaybeState'}
      examples: [null, [null, active]]
    Base:
      type: object
      properties: {id: {type: integer, minimum: 0}}
      required: [id]
    Payload:
      anyOf:
        - type: 'null'
        - allOf:
            - $ref: '#/components/schemas/Base'
          type: object
          properties:
            states: {$ref: '#/components/schemas/States'}
            date: {type: [string, 'null'], format: date}
          required: [states]
      examples: [null, {id: 0, states: null}, {id: 0, states: [null], date: null}]
""")
        convert_file(self.source, self.output, NS)
        root = etree.parse(str(self.output))
        etree.XMLSchema(root)
        fields = root.xpath("//xs:complexType[@name='Payload']//xs:element", namespaces=XS)
        self.assertEqual([("id", None, "1", "false"), ("states", "tns:States", "1", "true"),
                          ("date", "xs:date", "0", "true")],
                         [(e.get("name"), e.get("type"), e.get("minOccurs", "1"), e.get("nillable", "false"))
                          for e in fields])
        restriction = fields[0].find("xs:simpleType/xs:restriction", XS)
        self.assertEqual("xs:integer", restriction.get("base"))
        self.assertEqual("0", restriction.find("xs:minInclusive", XS).get("value"))
        row = root.xpath("//xs:complexType[@name='States']//xs:element", namespaces=XS)[0]
        self.assertEqual(("tns:State", "1", "true"), (row.get("type"), row.get("minOccurs", "1"), row.get("nillable")))

    def test_failed_model_preserves_existing_output(self):
        self.output.write_bytes(b"previous")
        self.source_text("components:\n  schemas:\n    A: {type: integer, enum: [wrong]}\n")
        with self.assertRaises(SchemaError):
            convert_file(self.source, self.output, NS)
        self.assertEqual(b"previous", self.output.read_bytes())

    def test_invalid_message_example_preserves_existing_output(self):
        self.output.write_bytes(b"previous")
        self.source_text("""components:
  schemas:
    Body: {type: object, properties: {comment: {type: string}}, required: [comment]}
  messages:
    Event:
      payload: {$ref: '#/components/schemas/Body'}
      examples: [{payload: {}}]
""")
        with self.assertRaises(SchemaError) as caught:
            convert_file(self.source, self.output, NS)
        self.assertEqual("$.components.messages.Event.examples[0].payload.comment", caught.exception.path)
        self.assertEqual(b"previous", self.output.read_bytes())

    def test_failed_replace_preserves_output_and_cleans_temporary(self):
        self.output.write_bytes(b"previous")
        self.source_text("components:\n  schemas:\n    A: {type: string}\n")
        with patch("asyncapi2xsd.os.replace", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError):
                convert_file(self.source, self.output, NS)
        self.assertEqual(b"previous", self.output.read_bytes())
        self.assertEqual({"input.yaml", "output.xsd"}, {p.name for p in self.output.parent.iterdir()})

    def test_cli_exit_code_and_clean_diagnostics(self):
        self.source_text("components:\n  schemas:\n    A: {type: integer, default: wrong}\n")
        result = subprocess.run([sys.executable, str(SCRIPT), str(self.source), str(self.output), "-n", NS], capture_output=True, text=True)
        self.assertEqual(2, result.returncode)
        self.assertIn(".default", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.output.exists())
        self.source_text("components:\n  schemas:\n    A: {type: string}\n")
        result = subprocess.run([sys.executable, str(SCRIPT), str(self.source), str(self.output), "-n", NS], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue(self.output.exists())


if __name__ == "__main__":
    unittest.main()
