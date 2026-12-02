"""Read-only LSPK v13 and LSF v3 metadata-0/1 parser."""
from __future__ import annotations

import ctypes
import ctypes.util
import hashlib
import os
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping


class CodecError(ValueError):
    pass


_lz4_lib = None


def _lz4():
    global _lz4_lib
    if _lz4_lib is None:
        name = ctypes.util.find_library("lz4") or "/opt/homebrew/lib/liblz4.dylib"
        try:
            lib = ctypes.CDLL(name)
        except OSError as exc:
            raise CodecError(f"cannot load native LZ4 library {name!r}: {exc}") from exc
        lib.LZ4_decompress_safe.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        lib.LZ4_decompress_safe.restype = ctypes.c_int
        lib.LZ4F_createDecompressionContext.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint]
        lib.LZ4F_createDecompressionContext.restype = ctypes.c_size_t
        lib.LZ4F_freeDecompressionContext.argtypes = [ctypes.c_void_p]
        lib.LZ4F_freeDecompressionContext.restype = ctypes.c_size_t
        lib.LZ4F_decompress.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                                        ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p]
        lib.LZ4F_decompress.restype = ctypes.c_size_t
        lib.LZ4F_isError.argtypes = [ctypes.c_size_t]
        lib.LZ4F_isError.restype = ctypes.c_uint
        lib.LZ4F_getErrorName.argtypes = [ctypes.c_size_t]
        lib.LZ4F_getErrorName.restype = ctypes.c_char_p
        _lz4_lib = lib
    return _lz4_lib


def _native_buf(data: bytes):
    return ctypes.create_string_buffer(data, max(1, len(data)))


def _check_lz4f(lib, result: int) -> int:
    if lib.LZ4F_isError(result):
        name = lib.LZ4F_getErrorName(result).decode("ascii", "replace")
        raise CodecError(f"LZ4 frame error: {name}")
    return result


def _lz4_block_decompress(data: bytes, expected: int) -> bytes:
    if expected < 0 or expected > 0x7fffffff or len(data) > 0x7fffffff:
        raise CodecError("LZ4 block length exceeds native API bounds")
    if expected == 0:
        if data:
            raise CodecError("non-empty LZ4 block declares zero output bytes")
        return b""
    lib = _lz4()
    src = _native_buf(data)
    dst = ctypes.create_string_buffer(expected)
    actual = lib.LZ4_decompress_safe(src, dst, len(data), expected)
    if actual < 0:
        raise CodecError("invalid LZ4 block")
    if actual != expected:
        raise CodecError(f"LZ4 block length mismatch: expected {expected}, got {actual}")
    return dst.raw[:actual]


def _lz4_frame_decompress(data: bytes, expected: int) -> bytes:
    if expected < 0:
        raise CodecError("negative LZ4 frame output size")
    lib = _lz4()
    ctx = ctypes.c_void_p()
    _check_lz4f(lib, lib.LZ4F_createDecompressionContext(ctypes.byref(ctx), 100))
    src = _native_buf(data)
    pos = 0
    output = bytearray()
    hint = 1
    try:
        while hint != 0:
            remaining = max(1, min(65536, expected - len(output)))
            dst = ctypes.create_string_buffer(remaining)
            dst_size = ctypes.c_size_t(remaining)
            src_size = ctypes.c_size_t(len(data) - pos)
            hint = _check_lz4f(lib, lib.LZ4F_decompress(
                ctx, dst, ctypes.byref(dst_size), ctypes.byref(src, pos), ctypes.byref(src_size), None
            ))
            pos += src_size.value
            output.extend(dst.raw[:dst_size.value])
            if len(output) > expected:
                raise CodecError(f"LZ4 frame expands beyond declared size {expected}")
            if src_size.value == 0 and dst_size.value == 0 and hint != 0:
                raise CodecError("truncated or stalled LZ4 frame")
            if pos > len(data):
                raise CodecError("LZ4 frame consumed past its input")
        if pos != len(data):
            raise CodecError(f"LZ4 frame has {len(data) - pos} trailing bytes")
        if len(output) != expected:
            raise CodecError(f"LZ4 frame length mismatch: expected {expected}, got {len(output)}")
        return bytes(output)
    finally:
        _check_lz4f(lib, lib.LZ4F_freeDecompressionContext(ctx))


def _decompress(data: bytes, method: int, expected: int, *, frame: bool = False) -> bytes:
    if method == 0:
        out = data
    elif method == 1:
        try:
            dec = zlib.decompressobj()
            out = dec.decompress(data) + dec.flush()
        except zlib.error as exc:
            raise CodecError(f"invalid zlib stream: {exc}") from exc
        if not dec.eof or dec.unused_data or dec.unconsumed_tail:
            raise CodecError("zlib stream is truncated or has trailing data")
    elif method == 2:
        out = _lz4_frame_decompress(data, expected) if frame else _lz4_block_decompress(data, expected)
    else:
        raise CodecError(f"unsupported compression method {method}")
    if len(out) != expected:
        raise CodecError(f"decompressed length mismatch: expected {expected}, got {len(out)}")
    return out


def _ordinal_key(value: str) -> tuple[int, ...]:
    encoded = value.encode("utf-16le", "surrogatepass")
    return struct.unpack("<" + "H" * (len(encoded) // 2), encoded) if encoded else ()


def _archive_md5(files: Mapping[str, bytes]) -> bytes:
    """LSLib PackageWriter.ComputeArchiveHash for v13."""
    digest = hashlib.md5()
    for name in sorted(files, key=_ordinal_key):
        digest.update(files[name])
    return bytes((byte + 1) & 0xff for byte in digest.digest())


@dataclass
class _PackageEntry:
    name: str
    offset: int
    size: int
    uncompressed_size: int
    part: int
    flags: int
    crc: int
    compressed: bytes
    original: bytes


class Package:
    """Read an LSPK v13 package; ``files`` maps member names to raw contents."""

    def __init__(self, path_or_bytes: str | os.PathLike | bytes | bytearray | memoryview):
        if isinstance(path_or_bytes, (bytes, bytearray, memoryview)):
            self.path = None
            self._blob = bytes(path_or_bytes)
        else:
            self.path = Path(path_or_bytes)
            self._blob = self.path.read_bytes()
        self._parse()

    def _parse(self) -> None:
        blob = self._blob
        if len(blob) < 40:
            raise CodecError("package is too short for an LSPK v13 footer")
        footer_size, signature = struct.unpack_from("<I4s", blob, len(blob) - 8)
        if signature != b"LSPK" or footer_size != 40:
            raise CodecError("unsupported package trailer; expected the LSPK v13 footer")
        header_offset = len(blob) - footer_size
        self.version, file_list_offset, file_list_size, self.num_parts, self.flags, self.priority, self.md5 = struct.unpack_from(
            "<IIIHBB16s", blob, header_offset
        )
        if self.version != 13:
            raise CodecError(f"unsupported LSPK version {self.version}; this codec supports v13")
        if self.num_parts != 1:
            raise CodecError(f"unsupported LSPK v13 package with {self.num_parts} parts; single-part packages are supported")
        if self.flags & 0x04:
            raise CodecError("solid LSPK packages are not supported")
        list_end = file_list_offset + file_list_size
        if file_list_size < 4 or file_list_offset < 0 or list_end > header_offset:
            raise CodecError("LSPK file-list range is outside the package")
        count = struct.unpack_from("<I", blob, file_list_offset)[0]
        compressed_list = blob[file_list_offset + 4:list_end]
        records = _lz4_block_decompress(compressed_list, count * 280)
        self.files: dict[str, bytes] = {}
        self._entries: list[_PackageEntry] = []
        for index in range(count):
            record = records[index * 280:(index + 1) * 280]
            name_raw, offset, size, unpacked_size, part, flags, crc = struct.unpack("<256s6I", record)
            name_bytes = name_raw.split(b"\0", 1)[0]
            try:
                name = name_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise CodecError(f"member {index} has an invalid UTF-8 name") from exc
            if not name:
                raise CodecError(f"member {index} has an empty name")
            if name in self.files:
                raise CodecError(f"duplicate package member name {name!r}")
            if part != 0:
                raise CodecError(f"member {name!r} refers to unsupported archive part {part}")
            end = offset + size
            if end > file_list_offset or end > len(blob):
                raise CodecError(f"member {name!r} data range is outside the package")
            compressed = blob[offset:end]
            if zlib.crc32(compressed) & 0xffffffff != crc:
                raise CodecError(f"member {name!r} compressed-data CRC mismatch")
            method = flags & 0x0f
            expected = size if method == 0 else unpacked_size
            if method == 0 and unpacked_size not in (0, size):
                raise CodecError(f"raw member {name!r} has inconsistent uncompressed size")
            content = _decompress(compressed, method, expected)
            self.files[name] = content
            self._entries.append(_PackageEntry(name, offset, size, unpacked_size, part, flags, crc, compressed, content))
        computed = _archive_md5(self.files)
        if computed != self.md5:
            raise CodecError(f"LSPK archive MD5 mismatch: header {self.md5.hex()}, LSLib algorithm {computed.hex()}")
        self._original_names = tuple(self.files)


# LSF AttributeType identifiers from LSLib's AttributeType enum.
_NUMERIC_FORMATS = {
    1: "B", 2: "h", 3: "H", 4: "i", 5: "I", 6: "f", 7: "d",
    19: "?", 24: "Q", 26: "q", 27: "b", 32: "q",
}
_VECTOR_TYPES = {8: ("i", 2), 9: ("i", 3), 10: ("i", 4),
                 11: ("f", 2), 12: ("f", 3), 13: ("f", 4)}
_MATRIX_TYPES = {14: (2, 2), 15: (3, 3), 16: (3, 4), 17: (4, 3), 18: (4, 4)}
_STRING_TYPES = {20, 21, 22, 23}
_WIDE_STRING_TYPES = {29, 30}


@dataclass
class LSFAttribute:
    name: str
    type: int
    raw: bytes
    value: Any = None

    @property
    def type_id(self) -> int:
        return self.type


@dataclass
class LSFNode:
    name: str
    parent: int
    attrs: dict[str, LSFAttribute] = field(default_factory=dict)


def _decode_value(type_id: int, raw: bytes) -> Any:
    fmt = _NUMERIC_FORMATS.get(type_id)
    if fmt:
        if len(raw) != struct.calcsize("<" + fmt):
            return raw
        return struct.unpack("<" + fmt, raw)[0]
    if type_id in _VECTOR_TYPES:
        code, count = _VECTOR_TYPES[type_id]
        if len(raw) != struct.calcsize("<" + code * count):
            return raw
        return struct.unpack("<" + code * count, raw)
    if type_id in _MATRIX_TYPES:
        rows, cols = _MATRIX_TYPES[type_id]
        if len(raw) != rows * cols * 4:
            return raw
        vals = struct.unpack("<" + "f" * (rows * cols), raw)
        return tuple(tuple(vals[col * rows + row] for col in range(cols)) for row in range(rows))
    if type_id in _STRING_TYPES or type_id in _WIDE_STRING_TYPES:
        try:
            return raw.split(b"\0", 1)[0].decode("utf-8")
        except UnicodeDecodeError:
            return raw
    if type_id == 31 and len(raw) == 16:
        import uuid
        normalized = bytearray(raw)
        for offset in range(8, 16, 2):
            normalized[offset], normalized[offset + 1] = normalized[offset + 1], normalized[offset]
        return str(uuid.UUID(bytes_le=bytes(normalized)))
    if type_id == 0 and not raw:
        return None
    return raw


def _parse_name_ref(value: int, buckets: list[list[str]]) -> str:
    bucket, index = value >> 16, value & 0xffff
    if bucket >= len(buckets) or index >= len(buckets[bucket]):
        raise CodecError(f"invalid LSF name reference {bucket}:{index}")
    return buckets[bucket][index]


class LsfDocument:
    """Read LSOF v3 documents with compact or explicit-adjacency metadata."""

    def __init__(self, blob: bytes | bytearray | memoryview):
        self._original = bytes(blob)
        self.nodes: list[LSFNode] = []
        self._parse()

    def _parse(self) -> None:
        blob = self._original
        if len(blob) < 52:
            raise CodecError("LSF blob is shorter than the v3 header")
        (magic, self.version, self.engine_version, strings_unpacked, strings_packed,
         nodes_unpacked, nodes_packed, attrs_unpacked, attrs_packed, values_unpacked,
         values_packed, self.compression_flags, self.unknown2, self.unknown3,
         self.metadata_format) = struct.unpack_from("<4sII8IBBHI", blob, 0)
        if magic != b"LSOF":
            raise CodecError(f"invalid LSF signature {magic!r}")
        if self.version != 3:
            raise CodecError(f"unsupported LSF version {self.version}; this codec supports v3")
        if self.metadata_format not in (0, 1):
            raise CodecError(f"unsupported LSF metadata format {self.metadata_format}; this codec supports 0 and 1")
        method = self.compression_flags & 0x0f
        cursor = 52
        sections = []
        for packed, unpacked, frame in ((strings_packed, strings_unpacked, False),
                                        (nodes_packed, nodes_unpacked, True),
                                        (attrs_packed, attrs_unpacked, True),
                                        (values_packed, values_unpacked, True)):
            size = packed if packed else unpacked
            end = cursor + size
            if end > len(blob):
                raise CodecError("LSF section extends beyond the input blob")
            section = blob[cursor:end]
            sections.append(section if not packed else _decompress(section, method, unpacked, frame=frame))
            cursor = end
        if cursor != len(blob):
            raise CodecError(f"LSF has {len(blob) - cursor} unexplained trailing bytes")
        names_raw, nodes_raw, attrs_raw, values_raw = sections
        buckets = self._read_names(names_raw)
        # LSLib's LSFNodeEntryV3 / LSFAttributeEntryV3 use 16-byte records
        # with explicit attribute links and value offsets (metadata format 1).
        # https://github.com/Norbyte/lslib/blob/master/LSLib/LS/Resources/LSF/LSFCommon.cs
        stride = 16 if self.metadata_format == 1 else 12
        if len(nodes_raw) % stride or len(attrs_raw) % stride:
            raise CodecError(f"LSF node/attribute table length is not a multiple of {stride}")
        offsets = []
        next_attr = {}
        if self.metadata_format == 1:
            raw_nodes = [(name, first_attr, parent)
                         for name, parent, _sibling, first_attr in struct.iter_unpack("<Iiii", nodes_raw)]
            raw_attrs = []
            for index, (name, type_and_length, following, start) in enumerate(struct.iter_unpack("<IIiI", attrs_raw)):
                end = start + (type_and_length >> 6)
                if end > len(values_raw):
                    raise CodecError(f"LSF attribute {index} extends beyond the values table")
                raw_attrs.append((name, type_and_length, following))
                offsets.append((start, end))
                next_attr[index] = following
        else:
            raw_nodes = list(struct.iter_unpack("<Iii", nodes_raw))
            raw_attrs = list(struct.iter_unpack("<IIi", attrs_raw))
            value_offset = 0
            groups: dict[int, list[int]] = {}
            for index, (name_ref, type_and_length, group) in enumerate(raw_attrs):
                length = type_and_length >> 6
                end = value_offset + length
                if end > len(values_raw):
                    raise CodecError(f"LSF attribute {index} extends beyond the values table")
                offsets.append((value_offset, end))
                value_offset = end
                groups.setdefault(group, []).append(index)
            if value_offset != len(values_raw):
                raise CodecError("LSF value table has bytes not referenced by attributes")
            for indices in groups.values():
                for prev, nxt in zip(indices, indices[1:]):
                    next_attr[prev] = nxt
                next_attr[indices[-1]] = -1
        self.nodes = []
        claimed_attributes = set()
        for index, (name_ref, first_attr, parent) in enumerate(raw_nodes):
            if parent < -1 or parent >= index:
                raise CodecError(f"LSF node {index} has invalid parent index {parent}")
            node = LSFNode(_parse_name_ref(name_ref, buckets), parent)
            cursor_attr = first_attr
            visited = set()
            while cursor_attr != -1:
                if cursor_attr < 0 or cursor_attr >= len(raw_attrs) or cursor_attr in visited or cursor_attr in claimed_attributes:
                    raise CodecError(f"LSF node {index} has an invalid, cyclic, or shared attribute chain")
                visited.add(cursor_attr)
                claimed_attributes.add(cursor_attr)
                attr_name_ref, type_and_length, _group = raw_attrs[cursor_attr]
                start, end = offsets[cursor_attr]
                type_id = type_and_length & 0x3f
                raw = values_raw[start:end]
                attr = LSFAttribute(_parse_name_ref(attr_name_ref, buckets), type_id, raw, _decode_value(type_id, raw))
                node.attrs[attr.name] = attr
                cursor_attr = next_attr.get(cursor_attr, -1)
            self.nodes.append(node)
        if len(claimed_attributes) != len(raw_attrs):
            raise CodecError("LSF contains attributes that are not reachable from a node")

    @staticmethod
    def _read_names(data: bytes) -> list[list[str]]:
        if len(data) < 4:
            raise CodecError("LSF name table is truncated")
        count = struct.unpack_from("<I", data, 0)[0]
        pos = 4
        buckets = []
        for _ in range(count):
            if pos + 2 > len(data):
                raise CodecError("LSF name bucket is truncated")
            num_names = struct.unpack_from("<H", data, pos)[0]
            pos += 2
            bucket = []
            for _ in range(num_names):
                if pos + 2 > len(data):
                    raise CodecError("LSF name length is truncated")
                length = struct.unpack_from("<H", data, pos)[0]
                pos += 2
                end = pos + length
                if end > len(data):
                    raise CodecError("LSF name is truncated")
                try:
                    bucket.append(data[pos:end].decode("utf-8"))
                except UnicodeDecodeError as exc:
                    raise CodecError("LSF name table contains invalid UTF-8") from exc
                pos = end
            buckets.append(bucket)
        if pos != len(data):
            raise CodecError(f"LSF name table has {len(data) - pos} trailing bytes")
        return buckets
