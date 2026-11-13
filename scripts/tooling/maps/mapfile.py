#!/usr/bin/env python3
"""Read and write the chunked .map format ("CkMp") used by Generals and Zero Hour.

A map is a table of chunk names followed by a stream of chunks:
  chunk := id:u32 version:u16 size:i32 data[size]
Containers (ObjectsList, SidesList, ...) hold nested chunks inside their data, after any
fields of their own, so nesting is only resolved by the code that knows the schema.
"""

import struct
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Tuple

DICT_BOOL, DICT_INT, DICT_REAL, DICT_ASCII, DICT_UNICODE = 0, 1, 2, 3, 4


def refpack_decompress(src: bytes) -> bytes:
    """Decompress an EA RefPack stream (the body of an 'EAR\\0' wrapped map)."""
    flags = src[0]
    size_len = 4 if flags & 0x80 else 3
    i = 2
    if (src[0] << 8 | src[1]) & 0x0100:
        i += size_len
    expected = int.from_bytes(src[i:i + size_len], "big")
    i += size_len
    out = bytearray()
    n = len(src)
    while i < n:
        b0 = src[i]
        if b0 < 0x80:
            b1 = src[i + 1]
            i += 2
            lit = b0 & 3
            out += src[i:i + lit]
            i += lit
            count = ((b0 & 0x1C) >> 2) + 3
            offset = ((b0 & 0x60) << 3) + b1 + 1
        elif b0 < 0xC0:
            b1, b2 = src[i + 1], src[i + 2]
            i += 3
            lit = b1 >> 6
            out += src[i:i + lit]
            i += lit
            count = (b0 & 0x3F) + 4
            offset = ((b1 & 0x3F) << 8) + b2 + 1
        elif b0 < 0xE0:
            b1, b2, b3 = src[i + 1], src[i + 2], src[i + 3]
            i += 4
            lit = b0 & 3
            out += src[i:i + lit]
            i += lit
            count = ((b0 & 0x0C) << 6) + b3 + 5
            offset = ((b0 & 0x10) << 12) + (b1 << 8) + b2 + 1
        elif b0 < 0xFC:
            i += 1
            lit = ((b0 & 0x1F) << 2) + 4
            out += src[i:i + lit]
            i += lit
            continue
        else:
            i += 1
            lit = b0 & 3
            out += src[i:i + lit]
            break
        start = len(out) - offset
        if count <= offset:
            out += out[start:start + count]
        else:
            for _ in range(count):
                out.append(out[-offset])
    if expected and len(out) != expected:
        raise ValueError(f"RefPack size mismatch: expected {expected}, got {len(out)}")
    return bytes(out)


def unwrap(data: bytes) -> bytes:
    """Return raw CkMp bytes from a possibly EA-compressed map file."""
    if data[:4] == b"EAR\0":
        return refpack_decompress(data[8:])
    if data[:4] != b"CkMp":
        raise ValueError(f"unsupported map header {data[:4]!r}")
    return data


@dataclass
class Chunk:
    name: str
    version: int
    data: bytes


@dataclass
class MapFile:
    table: List[Tuple[str, int]] = field(default_factory=list)
    chunks: List[Chunk] = field(default_factory=list)

    def ids(self) -> Dict[str, int]:
        return {name: cid for name, cid in self.table}

    def names(self) -> Dict[int, str]:
        return {cid: name for name, cid in self.table}

    def get(self, name: str) -> Chunk:
        for chunk in self.chunks:
            if chunk.name == name:
                return chunk
        raise KeyError(name)

    def replace(self, chunk: Chunk) -> None:
        for i, existing in enumerate(self.chunks):
            if existing.name == chunk.name:
                self.chunks[i] = chunk
                return
        raise KeyError(chunk.name)


def parse_map(raw: bytes) -> MapFile:
    raw = unwrap(raw)
    count = struct.unpack_from("<i", raw, 4)[0]
    pos = 8
    mf = MapFile()
    for _ in range(count):
        length = raw[pos]
        name = raw[pos + 1:pos + 1 + length].decode("latin-1")
        pos += 1 + length
        cid = struct.unpack_from("<I", raw, pos)[0]
        pos += 4
        mf.table.append((name, cid))
    names = mf.names()
    while pos < len(raw):
        cid, version, size = struct.unpack_from("<IHi", raw, pos)
        pos += 10
        mf.chunks.append(Chunk(names[cid], version, raw[pos:pos + size]))
        pos += size
    if pos != len(raw):
        raise ValueError("trailing bytes after last chunk")
    return mf


def serialize_chunks(chunks: List[Chunk], ids: Dict[str, int]) -> bytes:
    out = bytearray()
    for chunk in chunks:
        out += struct.pack("<IHi", ids[chunk.name], chunk.version, len(chunk.data))
        out += chunk.data
    return bytes(out)


def serialize_map(mf: MapFile) -> bytes:
    out = bytearray(b"CkMp")
    out += struct.pack("<i", len(mf.table))
    for name, cid in mf.table:
        encoded = name.encode("latin-1")
        out += bytes([len(encoded)]) + encoded + struct.pack("<I", cid)
    out += serialize_chunks(mf.chunks, mf.ids())
    return bytes(out)


def split_subchunks(data: bytes, start: int, names: Dict[int, str]) -> List[Chunk]:
    """Split data[start:] into nested chunks."""
    chunks = []
    pos = start
    while pos < len(data):
        cid, version, size = struct.unpack_from("<IHi", data, pos)
        pos += 10
        chunks.append(Chunk(names[cid], version, data[pos:pos + size]))
        pos += size
    if pos != len(data):
        raise ValueError("nested chunk overruns its container")
    return chunks


class Reader:
    """Little-endian cursor over a chunk's data."""

    def __init__(self, data: bytes, pos: int = 0):
        self.data = data
        self.pos = pos

    def int(self) -> int:
        v = struct.unpack_from("<i", self.data, self.pos)[0]
        self.pos += 4
        return v

    def ushort(self) -> int:
        v = struct.unpack_from("<H", self.data, self.pos)[0]
        self.pos += 2
        return v

    def byte(self) -> int:
        v = self.data[self.pos]
        self.pos += 1
        return v

    def real(self) -> float:
        v = struct.unpack_from("<f", self.data, self.pos)[0]
        self.pos += 4
        return v

    def bytes(self, n: int) -> bytes:
        v = self.data[self.pos:self.pos + n]
        if len(v) != n:
            raise ValueError("read past end of chunk")
        self.pos += n
        return v

    def ascii(self) -> str:
        n = self.ushort()
        return self.bytes(n).decode("latin-1")

    def unicode_raw(self) -> bytes:
        n = self.ushort()
        return struct.pack("<H", n) + self.bytes(n * 2)

    def remaining(self) -> int:
        return len(self.data) - self.pos

    def rest(self) -> bytes:
        return self.data[self.pos:]


class Writer:
    def __init__(self):
        self.buf = bytearray()

    def int(self, v: int) -> None:
        self.buf += struct.pack("<i", v)

    def ushort(self, v: int) -> None:
        self.buf += struct.pack("<H", v)

    def byte(self, v: int) -> None:
        self.buf.append(v & 0xFF)

    def real(self, v: float) -> None:
        self.buf += struct.pack("<f", v)

    def bytes(self, b: bytes) -> None:
        self.buf += b

    def ascii(self, s: str) -> None:
        raw = s.encode("latin-1")
        self.ushort(len(raw))
        self.buf += raw

    def result(self) -> bytes:
        return bytes(self.buf)


Dict = List[Tuple[int, int, object]]  # (name id, type, value)


def read_dict(r: Reader) -> Dict:
    pairs: Dict = []
    for _ in range(r.ushort()):
        key_and_type = r.int()
        kind = key_and_type & 0xFF
        key = key_and_type >> 8
        if kind == DICT_BOOL:
            value: object = r.byte()
        elif kind == DICT_INT:
            value = r.int()
        elif kind == DICT_REAL:
            value = r.real()
        elif kind == DICT_ASCII:
            value = r.ascii()
        elif kind == DICT_UNICODE:
            value = r.unicode_raw()
        else:
            raise ValueError(f"unknown dict value type {kind}")
        pairs.append((key, kind, value))
    return pairs


def write_dict(w: Writer, pairs: Dict) -> None:
    w.ushort(len(pairs))
    for key, kind, value in pairs:
        w.int((key << 8) | kind)
        if kind == DICT_BOOL:
            w.byte(value)
        elif kind == DICT_INT:
            w.int(value)
        elif kind == DICT_REAL:
            w.real(value)
        elif kind == DICT_ASCII:
            w.ascii(value)
        else:
            w.bytes(value)
