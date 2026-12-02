"""Read selected LSPK v13 resource members without unpacking the whole archive.

Adapted from the earlier PakResources helper. Decompression comes from the
read-only codec in this research tree, not from the game's SaveBackups folder.
"""
from __future__ import annotations

import importlib.util
import mmap
import struct
import sys
import zlib
from pathlib import Path


def _load_codec():
    name = "_dos2_resource_codec"
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parent.parent / "state-capture" / "codec.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load the research codec at {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    return module


_codec = _load_codec()


class PakResources:
    def __init__(self, path):
        self.path = Path(path)
        self.file = self.path.open("rb")
        self.data = None
        try:
            self.data = mmap.mmap(self.file.fileno(), 0, access=mmap.ACCESS_READ)
            self._read_index()
        except BaseException:
            self.close()
            raise

    def _read_index(self):
        if len(self.data) < 40:
            raise _codec.CodecError("Truncated LSPK resource archive")
        footer_size, magic = struct.unpack_from("<I4s", self.data, len(self.data) - 8)
        if magic != b"LSPK" or footer_size != 40:
            raise _codec.CodecError("Unsupported LSPK resource footer")
        footer_at = len(self.data) - footer_size
        version, offset, size, _parts, flags, _priority, _digest = struct.unpack_from(
            "<IIIHBB16s", self.data, footer_at
        )
        if version != 13 or flags & 4:
            raise _codec.CodecError("Only non-solid LSPK v13 resources are supported")
        if size < 4 or offset + size > footer_at:
            raise _codec.CodecError("Resource file table is outside the archive")
        count = struct.unpack_from("<I", self.data, offset)[0]
        raw = _codec._lz4_block_decompress(self.data[offset + 4:offset + size], count * 280)
        self.entries = {}
        for name, start, packed, unpacked, part, cflags, crc in struct.iter_unpack("<256s6I", raw):
            name = name.split(b"\0", 1)[0].decode("utf-8")
            if name in self.entries:
                raise _codec.CodecError(f"Duplicate resource member: {name}")
            self.entries[name] = {
                "offset": start, "packed": packed, "unpacked": unpacked,
                "part": part, "flags": cflags, "crc": crc,
            }

    def read(self, name):
        entry = self.entries[name]
        if entry["part"] != 0:
            raise _codec.CodecError("Resource member belongs to another archive part")
        end = entry["offset"] + entry["packed"]
        if end > len(self.data):
            raise _codec.CodecError("Resource member is outside the archive")
        raw = self.data[entry["offset"]:end]
        if entry["crc"] and zlib.crc32(raw) & 0xffffffff != entry["crc"]:
            raise _codec.CodecError(f"Resource member CRC mismatch: {name}")
        method = entry["flags"] & 15
        expected = entry["packed"] if method == 0 else entry["unpacked"]
        return _codec._decompress(raw, method, expected)

    def close(self):
        if self.data is not None:
            self.data.close()
        self.file.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
