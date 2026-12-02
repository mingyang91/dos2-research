"""Small regressions for JSON identity and non-global input boundaries."""
from __future__ import annotations

import unittest
import struct
from types import SimpleNamespace

from codec import CodecError, LSFNode, LsfDocument, _decode_value
from decoder import DecodeError, _inventory_tree, _json_value, _root_nodes


class DecoderBoundaryTests(unittest.TestCase):
    def test_large_handle_remains_a_json_string(self) -> None:
        handle = (1 << 53) + 1
        self.assertEqual(_json_value(handle, "Handle"), str(handle))

    def test_binary_values_use_explicit_base64_encoding(self) -> None:
        self.assertEqual(
            _json_value(b"\x00\xff", "Payload"),
            {"encoding": "base64", "data": "AP8="},
        )

    def test_lsf_without_global_roots_is_rejected(self) -> None:
        document = SimpleNamespace(nodes=[LSFNode("VersionHash", -1)])
        with self.assertRaisesRegex(DecodeError, "not a global save capture"):
            _root_nodes(document)

    def test_binary_guid_matches_paired_textual_template(self) -> None:
        raw = bytes.fromhex("27339aad5644a742f49bd67ac90c4fe5")
        self.assertEqual(_decode_value(31, raw), "ad9a3327-4456-42a7-9bf4-7ad60cc9e54f")

    def test_container_contents_follow_inventory_parent_without_item_link(self) -> None:
        def node(name, **values):
            return LSFNode(name, -1, {key: SimpleNamespace(value=value) for key, value in values.items()})
        document = SimpleNamespace(nodes=[
            node("Inventory", Parent=1, EquipmentSlots=2),
            node("Item", Parent=10, Slot=2, Amount=1),
            node("Inventory", Parent=20, EquipmentSlots=0),
            node("Item", Parent=30, Slot=0, Amount=5),
        ])
        counts = {"items": 0, "nested_items": 0, "nested_inventories": 0}
        result = _inventory_tree(
            document, [[], [], [], []], 10, {10: {"node": 0}, 30: {"node": 2}},
            {1: [10], 20: [30]},
            {10: [{"node": 1, "handle": 20}], 30: [{"node": 3, "handle": 40}]},
            set(), counts, expected_parent=1, owner_type="character",
        )
        nested_item = result["items"][0]["container_inventory"]["items"][0]
        self.assertEqual((nested_item["id"], nested_item["attributes"]["Amount"]), ("40", 5))
        self.assertEqual(counts, {"items": 2, "nested_items": 1, "nested_inventories": 1})

    def test_item_attributes_carry_world_placement(self) -> None:
        """Translate/Rotate/Scale/Level are read, not dropped by the attribute list."""
        def node(name, **values):
            return LSFNode(name, -1, {key: SimpleNamespace(value=value) for key, value in values.items()})
        document = SimpleNamespace(nodes=[
            node("Inventory", Parent=1, EquipmentSlots=1),
            node("Item", Parent=10, Slot=1, Amount=1, Level="RC_Main",
                 Translate=[345.5, 3.25, 119.0], Rotate=[0.0, 0.0, 0.0, 1.0], Scale=1.0),
        ])
        counts = {"items": 0, "nested_items": 0, "nested_inventories": 0}
        result = _inventory_tree(
            document, [[], [], []], 10, {10: {"node": 0}}, {1: [10]},
            {10: [{"node": 1, "handle": 20}]},
            set(), counts, expected_parent=1, owner_type="character",
        )
        attributes = result["items"][0]["attributes"]
        self.assertEqual(attributes["Level"], "RC_Main")
        self.assertEqual(attributes["Translate"], [345.5, 3.25, 119.0])
        self.assertEqual(attributes["Rotate"], [0.0, 0.0, 0.0, 1.0])
        self.assertEqual(attributes["Scale"], 1.0)

class LsfMetadataTests(unittest.TestCase):
    @staticmethod
    def document(metadata=1, *, following=0, value_offset=5, child_attribute=-1):
        labels = (b"Root", b"Child", b"First", b"Second")
        names = struct.pack("<IH", 1, len(labels)) + b"".join(struct.pack("<H", len(label)) + label for label in labels)
        kind = (2 << 6) | 22
        if metadata == 1:
            nodes = struct.pack("<IiiiIiii", 0, -1, -1, 1, 1, 0, -1, child_attribute)
            attrs = struct.pack("<IIiIIIiI", 3, kind, -1, 0, 2, kind, following, value_offset)
            values = b"B\0gapA\0"
        else:
            nodes = struct.pack("<IiiIii", 0, 0, -1, 1, -1, 0)
            attrs = struct.pack("<IIiIIi", 2, kind, 0, 3, kind, 0)
            values = b"A\0B\0"
        sections = (names, nodes, attrs, values)
        sizes = [size for section in sections for size in (len(section), 0)]
        header = struct.pack("<4sII8IBBHI", b"LSOF", 3, 0, *sizes, 0, 0, 0, metadata)
        return header + b"".join(sections)

    def test_compact_and_extended_tables_produce_the_same_named_tree(self):
        for metadata in (0, 1):
            with self.subTest(metadata=metadata):
                document = LsfDocument(self.document(metadata))
                self.assertEqual([(node.name, node.parent) for node in document.nodes], [("Root", -1), ("Child", 0)])
                self.assertEqual({key: attr.value for key, attr in document.nodes[0].attrs.items()}, {"First": "A", "Second": "B"})

    def test_extended_attribute_offset_is_bounded(self):
        with self.assertRaises(CodecError):
            LsfDocument(self.document(value_offset=7))

    def test_extended_attribute_cycles_and_sharing_are_rejected(self):
        for changes in ({"following": 1}, {"child_attribute": 1}):
            with self.subTest(changes=changes), self.assertRaises(CodecError):
                LsfDocument(self.document(**changes))



if __name__ == "__main__":
    unittest.main()
