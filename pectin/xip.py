"""Take the macOS SDK and one compiler library out of an Xcode .xip, on Linux and without unpacking all of Xcode.

A .xip is a xar archive. Its member Content is a pbzx stream, xz blocks of 16 MB, that holds a cpio archive.
Identical files are hard links there: the first has the data, the others only a placeholder of the same size.
"""
from __future__ import annotations

import collections
import hashlib
import lzma
import os
import shutil
import struct
import sys
import time
import xml.etree.ElementTree as ET
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SDKS = "/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/"
CLANG = "/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/lib/clang/"
RUNTIME = "/lib/darwin/libclang_rt.osx.a"
PLACEHOLDER = b"NULLcanary"
ASIDE = 64 << 20  # linked files outside the SDK are kept up to this size, as one inside may need their data
SKIP = ("/usr/share/", "/usr/lib/swift/")


def place(name: str) -> str | None:
    """Where a file of Xcode.app goes, or None for the ones that aren't needed."""
    if SDKS in name:
        rest = name.split(SDKS, 1)[1]
        return None if ".swiftmodule" in rest or any(part in f"/{rest}/" for part in SKIP) else rest
    return "rt" + RUNTIME if CLANG in name and name.endswith(RUNTIME) else None


def placeholder(body: bytes) -> bool:
    return len(body) <= ASIDE and body == PLACEHOLDER[:len(body)].ljust(len(body), b"\0")


def content(f) -> tuple:
    """offset, length and SHA-1 (or None) of the member Content"""
    magic, header, _, packed, plain, _ = struct.unpack(">IHHQQI", f.read(28))
    if magic != 0x78617221:
        raise ValueError("das ist keine .xip-Datei")
    f.seek(header)
    toc = zlib.decompress(f.read(packed))
    if len(toc) != plain:
        raise ValueError("das Inhaltsverzeichnis ist beschädigt")
    for item in ET.fromstring(toc).find("toc").findall("file"):
        if item.findtext("name") == "Content":
            data = item.find("data")
            if data.find("encoding").get("style") != "application/octet-stream":
                raise ValueError("Content ist unerwartet gepackt")
            sha = data.find("archived-checksum")
            sha = sha.text.strip().lower() if sha is not None and (sha.get("style") or "").lower() == "sha1" else None
            return header + packed + int(data.findtext("offset")), int(data.findtext("length")), sha
    raise ValueError("in der .xip fehlt Content")


def blocks(f, length: int, digest, progress):
    """The unpacked pieces of the pbzx stream, in order. xz runs on all cores."""
    left = length

    def take(size: int) -> bytes:
        nonlocal left
        data = f.read(size) if size <= left else b""
        if len(data) != size:
            raise ValueError("die .xip ist unvollständig, bitte neu herunterladen")
        left -= size
        digest.update(data)
        return data

    if take(4) != b"pbzx":
        raise ValueError("unbekanntes Format in der .xip (erwartet war pbzx)")
    take(8)
    workers = os.cpu_count() or 2
    queue = collections.deque()
    with ThreadPoolExecutor(workers) as pool:
        while left or queue:
            while left and len(queue) < workers * 2:
                plain, packed = struct.unpack(">QQ", take(16))
                if packed > 1 << 28:
                    raise ValueError("unerwartet großer Block in der .xip")
                data = take(packed)
                queue.append(pool.submit(lzma.decompress, data) if packed != plain else data)
            piece = queue.popleft()
            progress(length - left)
            yield piece if isinstance(piece, bytes) else piece.result()


class Reader:
    def __init__(self, pieces) -> None:
        self.pieces, self.data, self.at = pieces, b"", 0

    def read(self, size: int, keep: bool = True) -> bytes:
        parts = []
        while size:
            if self.at == len(self.data):
                self.data, self.at = next(self.pieces, None), 0
                if self.data is None:
                    raise ValueError("das Archiv in der .xip endet zu früh")
            part = min(size, len(self.data) - self.at)
            if keep:
                parts.append(self.data[self.at:self.at + part])
            self.at += part
            size -= part
        return b"".join(parts)


def extract(xip: Path, target: Path, say=print) -> None:
    """Write MacOSX.sdk and rt/ into the empty directory target."""
    last = time.monotonic()

    def progress(done: int) -> None:
        nonlocal last
        if time.monotonic() - last >= 10:
            last = time.monotonic()
            say(f"Lese Xcode: {100 * done / length:.0f} %")

    seen, count, aside = {}, 0, target / "links"
    aside.mkdir()
    with xip.open("rb") as f:
        start, length, want = content(f)
        f.seek(start)
        digest = hashlib.sha1()  # xar's own checksum: finds a damaged download
        pieces = blocks(f, length, digest, progress)
        reader = Reader(pieces)
        while True:
            head = reader.read(76)
            if head[:6] != b"070707":
                raise ValueError(f"unbekanntes Archiv in der .xip ({head[:6]!r})")
            node, mode, links = head[6:18], int(head[18:24], 8), int(head[36:42], 8)
            name = reader.read(int(head[59:65], 8))[:-1].decode()
            size = int(head[65:76], 8)
            if name == "TRAILER!!!":
                break
            where = place(name)
            linked = links > 1 and mode & 0o170000 == 0o100000
            body = reader.read(size, keep=where is not None or (linked and node not in seen and size <= ASIDE))
            if where is None:
                if linked and node not in seen and len(body) == size and not placeholder(body):
                    seen[node] = aside / node.decode()
                    seen[node].write_bytes(body)
                continue
            if ".." in Path(where).parts or where.startswith("/"):
                raise ValueError(f"unsicherer Name in der .xip: {name}")
            path, kind = target / where, mode & 0o170000
            if any((target / parent).is_symlink() for parent in Path(where).parents):
                raise ValueError(f"unsicherer Pfad in der .xip: {name}")
            if kind == 0o040000:
                path.mkdir(parents=True, exist_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_symlink() or path.exists():
                path.unlink()
            if kind == 0o120000:
                os.symlink(body.decode(), path)
            elif kind == 0o100000:
                if linked and placeholder(body):
                    if node in seen:
                        body = seen[node].read_bytes()
                    if len(body) != size or (size and placeholder(body)):
                        raise ValueError(f"zu {name} fehlt in der .xip der Inhalt")
                path.write_bytes(body)
                if linked:
                    seen.setdefault(node, path)
                count += 1
        for _ in pieces:  # the rest of the stream, for the checksum
            pass
    shutil.rmtree(aside)
    if want and digest.hexdigest() != want:
        raise ValueError("die Prüfsumme der .xip stimmt nicht, bitte neu herunterladen")
    say(f"{count} Dateien aus Xcode übernommen")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: xip.py XCODE.xip NEW_DIRECTORY")
    Path(sys.argv[2]).mkdir()
    extract(Path(sys.argv[1]), Path(sys.argv[2]))
