"""Read and check ad-hoc signatures of Mach-O files and bundles, the way macOS does before it runs them."""
from __future__ import annotations

import hashlib
import plistlib
import struct
from pathlib import Path

HASHES = {1: ("sha1", 20), 2: ("sha256", 32), 3: ("sha256", 20), 4: ("sha384", 48)}
CPU = {0x0100000C: "arm64", 0x01000007: "x86_64"}


def executable(path: Path) -> Path:
    if path.is_dir():
        info = plistlib.loads((path / "Contents/Info.plist").read_bytes())
        return path / "Contents/MacOS" / info["CFBundleExecutable"]
    return path


def slices(data: bytes) -> dict:
    """architecture -> bytes of that part"""
    found = {}
    if struct.unpack_from(">I", data)[0] == 0xCAFEBABE:
        spans = []
        for i in range(struct.unpack_from(">I", data, 4)[0]):
            _, _, offset, size, _ = struct.unpack_from(">5I", data, 8 + 20 * i)
            spans.append((offset, size))
    else:
        spans = [(0, len(data))]
    for offset, size in spans:
        part = data[offset:offset + size]
        magic, cpu, sub = struct.unpack_from("<3I", part)
        if magic != 0xFEEDFACF or cpu not in CPU:
            raise ValueError("not a 64-bit Mach-O file for arm64 or x86_64")
        name = "arm64e" if cpu == 0x0100000C and sub & 0xFFFFFF == 2 else CPU[cpu]
        if name in found:
            raise ValueError(f"{name} is in the file twice")
        found[name] = part
    return found


def blobs(part: bytes) -> dict:
    """slot -> blob of the embedded signature"""
    at = 32
    for _ in range(struct.unpack_from("<I", part, 16)[0]):
        command, size = struct.unpack_from("<II", part, at)
        if command == 0x1D:
            start, length = struct.unpack_from("<II", part, at + 8)
            sig = part[start:start + length]
            magic, _, count = struct.unpack_from(">3I", sig)
            if magic != 0xFADE0CC0:
                raise ValueError("unknown signature format")
            found = {}
            for i in range(count):
                slot, offset = struct.unpack_from(">II", sig, 12 + 8 * i)
                found[slot] = sig[offset:offset + struct.unpack_from(">I", sig, offset + 4)[0]]
            found["start"] = start
            return found
        at += size
    raise ValueError("not signed")


def directory(part: bytes) -> bytes:
    """The code directory macOS picks: the strongest hash, SHA-256 here."""
    found = blobs(part)
    all_of_them = [found[s] for s in (0, *range(0x1000, 0x1005)) if s in found]
    return max(all_of_them, key=lambda cd: cd[37] if cd[37] != 3 else 1)


def cdhashes(path: Path) -> dict:
    out = {}
    for name, part in slices(executable(path).read_bytes()).items():
        cd = directory(part)
        out[name] = hashlib.new(HASHES[cd[37]][0], cd).digest()[:20]
    return out


def identifier(path: Path) -> str:
    cd = directory(next(iter(slices(executable(path).read_bytes()).values())))
    start = struct.unpack_from(">I", cd, 20)[0]
    return cd[start:cd.index(b"\0", start)].decode()


def verify(path: Path) -> None:
    path = Path(path)
    for name, part in slices(executable(path).read_bytes()).items():
        found, cd = blobs(part), directory(part)
        first, _, special, count, limit = struct.unpack_from(">5I", cd, 16)
        size, kind, _, page = cd[36:40]
        algorithm, want = HASHES[kind]
        if size != want or limit != found["start"] or count != -(-limit >> page):
            raise ValueError(f"{name}: the signature doesn't cover the whole file")
        for i in range(count):
            block = part[i << page:min(limit, (i + 1) << page)]
            if hashlib.new(algorithm, block).digest()[:size] != cd[first + i * size:first + (i + 1) * size]:
                raise ValueError(f"{name}: page {i} doesn't match its signature")
        seal = {1: None, 3: None}
        if path.is_dir():
            seal[1] = (path / "Contents/Info.plist").read_bytes()
            seal[3] = (path / "Contents/_CodeSignature/CodeResources").read_bytes()
        for slot in (2, 5, 7):
            if slot in found:
                seal[slot] = found[slot]
        for slot, content in seal.items():
            if content is None:
                continue
            at = first - slot * size
            if slot > special or hashlib.new(algorithm, content).digest()[:size] != cd[at:at + size]:
                raise ValueError(f"{name}: slot {slot} doesn't match its signature")
    if path.is_dir():
        resources = plistlib.loads((path / "Contents/_CodeSignature/CodeResources").read_bytes())["files2"]
        for item in (path / "Contents").rglob("*"):
            rel = str(item.relative_to(path / "Contents"))
            if not item.is_file() or rel.startswith("_CodeSignature/") or rel == "Info.plist" or item == executable(path):
                continue
            entry = resources.get(rel)
            if not entry or hashlib.sha256(item.read_bytes()).digest() != entry["hash2"]:
                raise ValueError(f"{rel} isn't sealed in the bundle")
