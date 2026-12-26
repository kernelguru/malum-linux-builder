#!/usr/bin/env python3
"""Build a macOS 27.2.1 disk image for the Raspberry Pi 5 on Linux, without a Mac.

ProjectMalum does the download, the kernel and the boot partition. This replaces the two things it needs a Mac
for: Apple's `aea` program and everything done with diskutil (apfs-tool). Finished steps are skipped on the next run.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import time
import traceback
import uuid
from pathlib import Path
from types import SimpleNamespace

MALUM = Path(os.environ.get("MALUM_DIR", "/opt/malum"))
DATA = Path(os.environ.get("DATA_DIR", "/data"))
APFS = os.environ.get("APFS_TOOL", "/usr/local/bin/apfs-tool")
sys.path.insert(0, str(MALUM / "malum-xlate"))

import build_nvme_image as nvme  # noqa: E402
import dmg_to_raw  # noqa: E402
import extract_ipsw  # noqa: E402
import fetch_macos27_rootfs as wkms  # noqa: E402
import gpt  # noqa: E402
import install_events as events  # noqa: E402
import install_media as media  # noqa: E402
import malum_install  # noqa: E402

MIB = 1 << 20
BOOT_BYTES = 512 * MIB
GB_NEEDED = 100
STEPS = ("check", "download", "decrypt", "convert", "kernel", "image", "verify")
OS, SYSTEMOS, APPOS = nvme.OS_DMG, nvme.SYSTEMOS_DMG, nvme.APPOS_DMG
TEMPLATE = "/System/Library/Templates/Data"


class Failed(Exception):
    pass


def say(text: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)


def tool(*args: object, codes: tuple = (0,)) -> int:
    print("+ apfs-tool", *args, flush=True)
    code = subprocess.run([APFS, *map(str, args)]).returncode
    if code not in codes:
        raise Failed(f"apfs-tool {args[0]} endete mit Code {code}")
    return code


# --- check --------------------------------------------------------------------------------------------------------

def check(args) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    for name in ("clang", "ld.lld", "llvm-objcopy", "aarch64-linux-gnu-gcc", "curl", "openssl"):
        if not shutil.which(name):
            raise Failed(f"{name} fehlt im Container")
    lib = extract_ipsw.find_liblzfse()
    if not lib:
        raise Failed("liblzfse fehlt im Container")
    used = sum(p.stat().st_blocks * 512 for p in DATA.rglob("*") if p.is_file())
    free = shutil.disk_usage(DATA).free
    say(f"Frei: {free / 1e9:.0f} GB, vom Builder belegt: {used / 1e9:.0f} GB")
    if free + used < GB_NEEDED * 1e9 and not args.ignore_space:
        raise Failed(f"Es werden rund {GB_NEEDED} GB gebraucht. Mit --ignore-space trotzdem starten")


# --- download and decrypt -----------------------------------------------------------------------------------------

def ipsw() -> Path:
    return media.ipsw_path(DATA)


def download(_args) -> None:
    media.STEP = "download"
    say(f"IPSW: {media.download_ipsw(DATA)}")


class Stream:
    """Stands in for the Path that decrypt_aea_file() opens, so the archive is read straight out of the IPSW."""

    def __init__(self, src, size: int, name: str) -> None:
        self.src, self.size, self.name = src, size, name

    def stat(self):
        return SimpleNamespace(st_size=self.size)

    def open(self, _mode: str):
        return self.src


def decrypt_without_aea(src, total: int, _key: bytes, out, label: str) -> str:
    """media.decrypt() without /usr/bin/aea. The caller compares the digest with its pinned one."""
    plain = Path(out.name + ".plain")
    plain.unlink(missing_ok=True)
    try:
        wkms.decrypt_aea_file(Stream(src, total, label), plain)
        digest = hashlib.sha256()
        with plain.open("rb") as f:
            while chunk := f.read(8 * MIB):
                digest.update(chunk)
        os.replace(plain, out.name)
    finally:
        plain.unlink(missing_ok=True)
        plain.with_suffix(plain.suffix + ".part").unlink(missing_ok=True)
    return "sha256:" + digest.hexdigest()


def decrypt(_args) -> None:
    media.STEP = "decrypt"
    media.decrypt = decrypt_without_aea
    for name, digest in media.extract_images(ipsw(), DATA / "images").items():
        say(f"{name}: {digest[:23]}…")


# --- raw images ---------------------------------------------------------------------------------------------------

def layout(path: Path) -> tuple[str, int | None]:
    """What an image is: udif, or raw with the APFS partition's number (None: the file is the container)."""
    with path.open("rb") as f:
        head = f.read(4096)
        f.seek(-512, os.SEEK_END)
        if f.read(4) == b"koly":
            return "udif", None
        if head[32:36] == b"NXSB":
            return "raw", None
        if head[512:520] == b"EFI PART":
            parts = [p for p in gpt.partitions(f) if p["type"] == nvme.APFS_TYPE]
            if len(parts) == 1:
                return "raw", parts[0]["index"]
            raise Failed(f"{path.name}: {len(parts)} APFS-Partitionen, erwartet war eine")
        f.seek(1024)
        magic = f.read(2)
    raise Failed(f"{path.name}: unbekanntes Format (Anfang {head[:16].hex()}, bei 1024 {magic!r})")


def source(name: str) -> str:
    """apfs-tool's IMAGE[@PART] for one of Apple's images."""
    path = DATA / "raw" / (name + ".raw")
    if not path.exists():
        path = DATA / "images" / name
    kind, part = layout(path)
    if kind != "raw":
        raise Failed(f"{path.name} ist noch nicht umgewandelt")
    return f"{path}@{part}" if part else str(path)


def convert(_args) -> None:
    for name in (OS, SYSTEMOS, APPOS):
        path, out = DATA / "images" / name, DATA / "raw" / (name + ".raw")
        kind, _ = layout(path)
        if kind == "udif" and not out.exists():
            out.parent.mkdir(exist_ok=True)
            dmg_to_raw.convert_dmg(path, out)
        else:
            say(f"{name}: {'schon umgewandelt' if kind == 'udif' else 'ist bereits ein Rohimage'}")
        tool("info", source(name))


# --- kernel and BOOT ----------------------------------------------------------------------------------------------

def kernel(args) -> None:
    out = DATA / "kernel"
    cdhashes = list(malum_install.metal_plugin.CDHASHES)  # so the graphics driver can be added without a new kernel
    boot_args = malum_install.build_kernel.merged_boot_args(args.boot_args)
    build = malum_install.build_kernel
    if build.finished(out, build.identity(args.console, boot_args, cdhashes)):
        say("Kernel ist schon gebaut")
    else:
        cmd = [sys.executable, str(MALUM / "malum-xlate/build_kernel.py"), str(ipsw()), "--out-dir", str(out),
               "--console", args.console, "--boot-args", boot_args, "--cdhashes", ",".join(cdhashes)]
        if subprocess.run(cmd, cwd=MALUM).returncode:
            raise Failed("der Kernel-Build ist fehlgeschlagen")
    say(f"Kernel geprüft: {malum_install.check_kernel(out / build.KERNEL)['boot_args']}")
    malum_install.check_trusts(out / build.KERNEL, cdhashes)
    boot_args_ns = SimpleNamespace(
        kernel=out / build.KERNEL, armstub=out / malum_install.build_armstub.STUB, config=malum_install.DEFAULT_CONFIG,
        cache=DATA, no_radio_firmware=False, radio_firmware=None)
    malum_install.check_armstub(boot_args_ns.armstub)
    media.STEP = "boot"
    say("BOOT: " + ", ".join(malum_install.stage_boot(DATA / "boot", boot_args_ns)))
    say("WLAN/Bluetooth-Firmware: " + malum_install.stage_radio(DATA / "boot" / "kernel_2712.img", boot_args_ns))


# --- the disk image -----------------------------------------------------------------------------------------------

def make_table(path: Path, size: int) -> dict:
    """BOOT, the system's container and the 2 GiB iSC container at the end, as Malum's Mac build lays them out."""
    sectors, align = size // gpt.SECTOR, MIB // gpt.SECTOR
    isc_first = (sectors - 34 - nvme.ISC_BYTES // gpt.SECTOR) // align * align
    boot_last = align + BOOT_BYTES // gpt.SECTOR - 1
    spans = [(nvme.EFI_TYPE, "EFI", align, boot_last), (nvme.APFS_TYPE, "macOS", boot_last + 1, isc_first - 1),
             (nvme.ISC_TYPE, "iSC", isc_first, isc_first + nvme.ISC_BYTES // gpt.SECTOR - 1)]
    parts = [{"type": t, "guid": str(uuid.uuid4()).upper(), "first_lba": a, "last_lba": b, "name": n}
             for t, n, a, b in spans]
    with path.open("wb") as f:
        f.truncate(size)
    with path.open("r+b") as f:
        gpt.write_table(f, sectors, parts, uuid.uuid4())
    return {"boot": parts[0]["guid"], "root": parts[1]["guid"], "isc": parts[2]["guid"]}


def copies(target: str) -> list[tuple[str, str]]:
    return [(f"{source(OS)}:system", f"{target}:system"),
            (f"{source(OS)}:system:{TEMPLATE}", f"{target}:data"),
            (f"{source(SYSTEMOS)}:first", f"{target}:preboot:/Cryptexes/OS"),
            (f"{source(APPOS)}:first", f"{target}:preboot:/Cryptexes/App")]


def image(args) -> None:
    out, part = DATA / "out" / "malum.img", DATA / "out" / "malum.img.part"
    out.parent.mkdir(exist_ok=True)
    out.unlink(missing_ok=True)
    guids = make_table(part, args.size_gib << 30)
    tool("format", f"{part}@2", "Data:data", "Preboot:preboot", "VM:vm", "Macintosh HD:system")
    tool("format", f"{part}@3", "iSCPreboot:preboot", "xART:xart", "Hardware:hardware")
    failed = [src for src, dst in copies(f"{part}@2") if tool("copy", src, dst, codes=(0, 1))]  # try them all
    if failed:
        for src in failed:
            tool("info", src.split(":")[0], codes=(0, 1))
        raise Failed(f"{len(failed)} von 4 Kopien sind fehlgeschlagen: {', '.join(failed)}")
    if (DATA / "boot").is_dir():
        nvme.fill_boot(part, DATA / "boot", guids["root"], {"format": 1, "builder": "malum-linux-builder", "guids": guids})
    else:
        say("Keine BOOT-Dateien: Der Schritt kernel ist noch nicht gelaufen")
    part.replace(out)
    say(f"Image: {out} ({args.size_gib} GiB, belegt {out.stat().st_blocks * 512 / 1e9:.1f} GB)")


def verify(_args) -> None:
    img = f"{DATA / 'out' / 'malum.img'}@2"
    tool("info", img)
    tool("info", f"{DATA / 'out' / 'malum.img'}@3")
    if sum(tool("compare", src, dst, codes=(0, 3)) for src, dst in copies(img)):
        raise Failed("Die Kopie weicht vom Original ab, siehe DIFFERENT-Zeilen oben")
    say("Die Kopie stimmt mit Apples Images überein")


# --- self-test ----------------------------------------------------------------------------------------------------

def selftest(_args) -> None:
    """The image step on made-up data instead of Apple's, checked with apfsck."""
    global DATA
    DATA = DATA / "selftest"
    shutil.rmtree(DATA, ignore_errors=True)
    try:
        tree = DATA / "tree"
        (tree / TEMPLATE[1:] / "private/var/db").mkdir(parents=True)
        (tree / TEMPLATE[1:] / "private/var/db/ü.plist").write_text("template" * 50)
        (tree / "usr/lib").mkdir(parents=True)
        for i in range(400):
            (tree / "usr/lib" / f"lib{i}.txt").write_text(f"{i} " * (i * 40))
            (tree / "usr/lib" / f"rand{i}.bin").write_bytes(os.urandom(i * 97))
        (tree / "usr/lib/big.bin").write_bytes(os.urandom(3 * MIB))
        os.link(tree / "usr/lib/big.bin", tree / "usr/lib/hard.bin")
        os.symlink("lib/big.bin", tree / "usr/link")
        (tree / "usr/lib/lib7.txt").chmod(0o4755)
        os.chown(tree / "usr/lib/lib8.txt", 501, 20)
        (DATA / "images").mkdir()
        (DATA / "raw").mkdir()
        large = tree / "usr/lib/large.bin"  # its resource fork is over 64 MiB, like Apple's Metal archives
        large.write_bytes(os.urandom(90 * MIB).translate(bytes(i & 0x7F for i in range(256))))
        for name in (OS, SYSTEMOS, APPOS):
            if name != OS:
                large.unlink(missing_ok=True)
            raw = DATA / "raw" / (name + ".raw")
            with raw.open("wb") as f:
                f.truncate(300 * MIB)
            tool("format", raw, "Macintosh HD:system")
            tool("seed", tree, f"{raw}:system")
        image(SimpleNamespace(size_gib=6))
        verify(None)
        with (DATA / "out/malum.img").open("rb") as f:
            for p in gpt.partitions(f)[1:]:
                box = DATA / f"part{p['index']}.img"
                size = (p["last_lba"] - p["first_lba"] + 1) * gpt.SECTOR
                subprocess.run(["dd", f"if={DATA / 'out/malum.img'}", f"of={box}", f"bs={MIB}", "conv=sparse", "status=none",
                                f"skip={p['first_lba'] * gpt.SECTOR // MIB}", f"count={size // MIB}"], check=True)
                if subprocess.run(["apfsck", "-cw", str(box)]).returncode:
                    raise Failed(f"apfsck meldet Fehler in Partition {p['index']}")
        say("Selbsttest bestanden")
    finally:
        shutil.rmtree(DATA, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("step", nargs="*", metavar="SCHRITT", help=f"all, selftest oder einzeln: {', '.join(STEPS)}")
    ap.add_argument("--size-gib", type=int, default=28, help="Größe des Images (Standard 28, passt auf eine 32-GB-Karte)")
    ap.add_argument("--console", choices=("rp1", "debug"), default="rp1", help="serielle Konsole: GPIO14/15 oder Debug-Buchse")
    ap.add_argument("--boot-args", default="", help="zusätzliche XNU-Boot-Argumente")
    ap.add_argument("--ignore-space", action="store_true", help="trotz zu wenig Speicherplatz starten")
    args = ap.parse_args()
    steps = args.step or ["all"]
    if steps == ["all"]:
        steps = list(STEPS)
    unknown = set(steps) - set(STEPS) - {"selftest"}
    if unknown:
        ap.error(f"unbekannter Schritt: {', '.join(unknown)}")
    lib = extract_ipsw.find_liblzfse()
    if lib:
        os.environ.setdefault("MALUM_LZFSE_SO", lib)
    for n, name in enumerate(steps, 1):
        say(f"===== {n}/{len(steps)} {name} =====")
        started = time.monotonic()
        try:
            globals()[name](args)
        except (Failed, media.MediaError, events.InstallError) as error:
            say(f"FEHLER in {name}: {error}")
            return 1
        except Exception as error:  # noqa: BLE001 - the log needs the place, the last line the reason
            traceback.print_exc()
            say(f"UNERWARTETER FEHLER in {name}: {error}")
            return 1
        say(f"{name} fertig nach {time.monotonic() - started:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
