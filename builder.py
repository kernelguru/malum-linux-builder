#!/usr/bin/env python3
"""Build a macOS 27.2.1 disk image for the Raspberry Pi 5 on Linux, without a Mac.

ProjectMalum does the download, the kernel and the boot partition. This replaces the two things it needs a Mac
for: Apple's `aea` program and everything done with diskutil (apfs-tool). Finished steps are skipped on the next run.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import os
import plistlib
import re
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
import macos_account  # noqa: E402
import malum_install  # noqa: E402

MIB = 1 << 20
BOOT_BYTES = 512 * MIB
GB_NEEDED = 100
STEPS = ("check", "download", "decrypt", "convert", "kernel", "image", "verify", "setup", "pack")
EXTRA = ("account", "apfsck", "selftest")
OS, SYSTEMOS, APPOS = nvme.OS_DMG, nvme.SYSTEMOS_DMG, nvme.APPOS_DMG
TEMPLATE = "/System/Library/Templates/Data"
TARGET = "malum"  # or pectin, with pectin_target.py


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
    if "setup" in args.steps and not record_path().is_file():
        raise Failed("Es gibt noch kein Benutzerkonto. Zuerst: docker compose run --rm builder account")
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


def part_image() -> Path:
    """The image until setup has finished it. Only a finished one is called malum.img or pectin.img."""
    return DATA / "out" / f"{TARGET}.img.part"


def finished() -> Path:
    return DATA / "out" / f"{TARGET}.img"


def packed() -> Path:
    return DATA / "out" / f"{TARGET}.img.gz"


def need_part() -> Path:
    if not part_image().is_file():
        raise Failed("kein unfertiges Image da, zuerst den Schritt image ausführen")
    return part_image()


def image(args) -> None:
    part = part_image()
    part.parent.mkdir(exist_ok=True)
    for old in (part, finished(), packed()):
        old.unlink(missing_ok=True)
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
    say(f"Image angelegt: {args.size_gib} GiB, belegt {part.stat().st_blocks * 512 / 1e9:.1f} GB")


def verify(_args) -> None:
    img = need_part()
    tool("info", f"{img}@2")
    tool("info", f"{img}@3")
    if sum(tool("compare", src, dst, codes=(0, 3)) for src, dst in copies(f"{img}@2")):
        raise Failed("Die Kopie weicht vom Original ab, siehe DIFFERENT-Zeilen oben")
    say("Die Kopie stimmt mit Apples Images überein")


# --- account and settings -----------------------------------------------------------------------------------------

def record_path() -> Path:
    return DATA / "account" / "account.plist"


def account(args) -> None:
    """Ask for the password on the terminal. Only its salted hash is stored."""
    box = record_path().parent
    box.mkdir(mode=0o700, exist_ok=True)
    try:
        macos_account.check_name(args.user)
        secret = macos_account.check_password(getpass.getpass(f"Passwort für {args.user} (wird nicht angezeigt): "))
        if getpass.getpass("Noch einmal: ") != secret:
            raise Failed("Die beiden Passwörter sind verschieden")
        rec = macos_account.record(args.user, secret)
    except (ValueError, EOFError) as error:
        raise Failed(str(error) or "keine Eingabe möglich, bitte mit docker compose run starten") from None
    record_path().unlink(missing_ok=True)
    macos_account.write_private(record_path(), plistlib.dumps(rec))
    ssh_key()
    say(f"Konto {args.user} vorgemerkt. Es kommt beim nächsten Lauf ins Image")


def ssh_key() -> str:
    """The public key for the account. data/account/ssh_key.pub can be the user's own; otherwise a pair is made."""
    public, private = DATA / "account/ssh_key.pub", DATA / "account/ssh_key"
    if not public.is_file():
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

        key = Ed25519PrivateKey.generate()
        private.unlink(missing_ok=True)
        macos_account.write_private(private, key.private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption()))
        public.write_bytes(key.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH) + b" malum\n")
        say("SSH-Schlüssel angelegt: data/account/ssh_key")
    return nvme.read_public_key(public)


def metal_bundle() -> Path:
    media.STEP = "metal"
    return media.fetch_plugin(DATA / "metal")


# German, for the login window (all users) and for the account
KEYBOARD = {"InputSourceKind": "Keyboard Layout", "KeyboardLayout ID": 3, "KeyboardLayout Name": "German"}
HITOOLBOX = {"AppleCurrentKeyboardLayoutInputSourceID": "com.apple.keylayout.German",
             "AppleDefaultAsciiInputSource": KEYBOARD, "AppleEnabledInputSources": [KEYBOARD],
             "AppleInputSourceHistory": [KEYBOARD], "AppleSelectedInputSources": [KEYBOARD]}
KEYBOARD_FILE = "Library/Preferences/com.apple.HIToolbox.plist"


def fingerprint(root: Path) -> dict:
    """relative path -> what `put` would write, for everything but directories"""
    found = {}
    for p in root.rglob("*"):
        st = p.lstat()
        if p.is_symlink():
            found[str(p.relative_to(root))] = (os.readlink(p), st.st_uid, st.st_gid)
        elif p.is_file():
            found[str(p.relative_to(root))] = (hashlib.sha256(p.read_bytes()).hexdigest(), st.st_mode, st.st_uid, st.st_gid)
    return found


def check_names(args) -> None:
    if not re.fullmatch(r"[A-Za-z0-9-]{1,63}", args.hostname):
        raise Failed("Der Hostname darf nur Buchstaben, Ziffern und Bindestriche enthalten")
    if not re.fullmatch(r"[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*", args.timezone):
        raise Failed("Die Zeitzone muss wie Europe/Berlin aussehen")


def drop_unchanged(data: Path, before: dict) -> None:
    after = fingerprint(data)
    for path in set(before) & set(after):
        if before[path] == after[path]:
            (data / path).unlink()
    if gone := set(before) - set(after):
        raise Failed(f"unerwartet gelöscht: {sorted(gone)[:5]}")


def read_back(img: str, tree: Path, volume: str, stage: Path) -> None:
    for path, want in fingerprint(tree).items():
        back = stage / "back" / volume / path
        code = subprocess.run([APFS, "get", f"{img}:{volume}:/{path}", back]).returncode
        if code or fingerprint(stage / "back" / volume).get(path) != want:
            raise Failed(f"{path} steht nicht richtig im Image")
        back.unlink()
    say(f"{len(fingerprint(tree))} Dateien auf {volume} geschrieben und zurückgelesen")


def write_changes(img: str, data: Path, before: dict, stage: Path) -> None:
    """Lay the changed files of a staged Data volume over the one in the image."""
    drop_unchanged(data, before)
    tool("put", data, f"{img}:data")
    read_back(img, data, "data", stage)


def setup(args) -> None:
    """What Malum's Mac build does to the mounted volumes, done to a copy of the files concerned and laid over them."""
    img, stage = f"{need_part()}@2", DATA / "stage"
    if not record_path().is_file():
        raise Failed("Es gibt noch kein Benutzerkonto. Zuerst: docker compose run --rm builder account")
    check_names(args)
    bundle = metal_bundle()
    shutil.rmtree(stage, ignore_errors=True)
    data, system, change = stage / "data", stage / "system", stage / "change"
    for path in ("private/var/db/dslocal", "private/var/db/com.apple.xpc.launchd", "Library/User Template/Non_localized",
                 "Library/Preferences", "private/etc/ssh"):
        tool("get", f"{img}:data:/{path}", data / path, codes=(0, 4))
    for path in ("System/Library/User Template/Non_localized", "System/Library/CoreServices/SystemVersion.plist",
                 "usr/bin/true", "usr/libexec/cc_fips_test"):
        tool("get", f"{img}:system:/{path}", system / path, codes=(0, 4))
    if not (system / "usr/libexec/cc_fips_test").is_file() or not (system / "usr/bin/true").is_file():
        raise Failed("cc_fips_test oder true fehlt im System")

    before = fingerprint(data)
    nvme.provision_data(data, None, None, args.hostname, args.timezone, nvme.DEFAULT_NTP_SERVER, enable_sshd=True, graphics=True)
    try:
        name = macos_account.install(data, system, record_path(), None, ssh_key())
    except ValueError as error:
        raise Failed(str(error)) from None
    if not args.no_german_keyboard:
        layout_file = plistlib.dumps(HITOOLBOX, fmt=plistlib.FMT_BINARY)
        nvme.root_file(data / KEYBOARD_FILE, layout_file)
        own = data / "Users" / name / KEYBOARD_FILE
        own.write_bytes(layout_file)
        os.chown(own, macos_account.UID, macos_account.GID)
        own.chmod(0o600)
    drop_unchanged(data, before)

    # corecrypto's self-test can't pass on Malum's rewritten libraries, and launchd panics on that
    fips = change / "usr/libexec/cc_fips_test"
    fips.parent.mkdir(parents=True)
    shutil.copyfile(system / "usr/bin/true", fips)
    fips.chmod(0o755)
    shutil.copytree(bundle, change / nvme.METAL_BUNDLE_DIR / bundle.name)
    for p in change.rglob("*"):
        os.chown(p, 0, 0)
    tool("mv", f"{img}:system:/usr/libexec/cc_fips_test", "cc_fips_test.orig")
    tool("put", change, f"{img}:system")
    tool("put", data, f"{img}:data")

    read_back(img, data, "data", stage)  # read every written file back
    read_back(img, change, "system", stage)
    shutil.rmtree(stage)
    part_image().replace(finished())
    say(f"Fertig: Konto {name}, Hostname {args.hostname}, {args.timezone}, SSH mit data/account/ssh_key")


def pack(_args) -> None:
    """A .gz that Raspberry Pi Imager and balenaEtcher write as it is."""
    src, out = finished(), packed()
    if not src.is_file():
        raise Failed(f"out/{src.name} gibt es noch nicht")
    part = out.with_suffix(".part")
    with part.open("wb") as f:
        if subprocess.run(["pigz", "-3", "-c", str(src)], stdout=f).returncode:
            raise Failed("pigz ist fehlgeschlagen")
    part.replace(out)
    out.chmod(0o600)
    src.chmod(0o600)  # both hold the account's password hash
    say(f"{out}: {out.stat().st_size / 1e9:.1f} GB")


def apfsck(_args) -> None:
    """linux-apfs' checker on the finished image. Needs room for a copy of each partition's used blocks."""
    img = finished()
    if not img.is_file():
        raise Failed(f"out/{img.name} gibt es noch nicht")
    bad = []
    with img.open("rb") as f:
        parts = [p for p in gpt.partitions(f) if p["type"] in (nvme.APFS_TYPE, nvme.ISC_TYPE)]
    for p in parts:
        box, size = DATA / "out" / f"check{p['index']}.part", (p["last_lba"] - p["first_lba"] + 1) * gpt.SECTOR
        try:
            subprocess.run(["dd", f"if={img}", f"of={box}", f"bs={MIB}", "conv=sparse", "status=none",
                            f"skip={p['first_lba'] * gpt.SECTOR // MIB}", f"count={size // MIB}"], check=True)
            say(f"apfsck prüft Partition {p['index']}")
            if subprocess.run(["apfsck", "-cw", str(box)]).returncode:
                bad.append(p["name"])
        finally:
            box.unlink(missing_ok=True)
    if bad:
        raise Failed(f"apfsck beanstandet: {', '.join(bad)}")
    say("apfsck: keine Fehler")


# --- self-test ----------------------------------------------------------------------------------------------------

def selftest(_args) -> None:
    """The image step on made-up data instead of Apple's, checked with apfsck."""
    global DATA, metal_bundle
    DATA = DATA / "selftest"
    shutil.rmtree(DATA, ignore_errors=True)
    try:
        tree = DATA / "tree"
        (tree / TEMPLATE[1:] / "private/var/db").mkdir(parents=True)
        (tree / TEMPLATE[1:] / "private/var/db/ü.plist").write_text("template" * 50)
        (tree / "usr/lib").mkdir(parents=True)
        # the files setup works on
        group = tree / TEMPLATE[1:] / "private/var/db/dslocal/nodes/Default/groups"
        group.mkdir(parents=True)
        for name in ("admin", "staff"):
            (group / f"{name}.plist").write_bytes(plistlib.dumps({"name": [name]}, fmt=plistlib.FMT_BINARY))
        (group.parents[2]).chmod(0o700)
        (tree / "System/Library/User Template/Non_localized/Desktop").mkdir(parents=True)
        (tree / "System/Library/CoreServices").mkdir()
        (tree / "System/Library/CoreServices/SystemVersion.plist").write_bytes(
            plistlib.dumps({"ProductVersion": "27.2.1", "ProductBuildVersion": "26B131"}))
        (tree / "usr/bin").mkdir()
        (tree / "usr/libexec").mkdir()
        (tree / "usr/bin/true").write_bytes(b"true" * 5000)
        (tree / "usr/libexec/cc_fips_test").write_bytes(b"fips" * 5000)
        bundle = DATA / "metal" / malum_install.metal_plugin.NAME
        (bundle / "Contents/MacOS").mkdir(parents=True)
        (bundle / "Contents/MacOS/MalumV3DMetal").write_bytes(os.urandom(3 * MIB))
        metal_bundle = lambda: bundle  # noqa: E731
        record_path().parent.mkdir()
        macos_account.write_private(record_path(), plistlib.dumps(macos_account.record("test", "geheim")))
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
        options = SimpleNamespace(size_gib=6, hostname="malum", timezone="Europe/Berlin", no_german_keyboard=False)
        for step in (image, verify, setup, pack, apfsck):
            step(options)
        done = f"{DATA / 'out/malum.img'}@2"
        for where, want in (("system:/usr/libexec/cc_fips_test", b"true" * 5000), ("system:/usr/libexec/cc_fips_test.orig", b"fips" * 5000)):
            tool("get", f"{done}:{where}", DATA / "seen")
            if (DATA / "seen").read_bytes() != want:
                raise Failed(f"{where} hat den falschen Inhalt")
        tool("get", f"{done}:data:/private/var/db/dslocal/nodes/Default/groups/admin.plist", DATA / "seen")
        if plistlib.loads((DATA / "seen").read_bytes()).get("users") != ["test"]:
            raise Failed("das Konto ist nicht in der Gruppe admin")
        say("Selbsttest bestanden")
    finally:
        shutil.rmtree(DATA, ignore_errors=True)


def main() -> int:
    global TARGET
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("step", nargs="*", metavar="SCHRITT", help=f"all (Standard) oder einzeln: {', '.join(STEPS + EXTRA)}; "
                    "bei Pectin statt kernel: apple, driver, rosetta, dazu update für einen Pi, auf dem es schon läuft")
    ap.add_argument("--target", choices=("malum", "pectin"), default=os.environ.get("BUILDER_TARGET", "malum"),
                    help="welches macOS-für-den-Pi-Projekt ins Image kommt")
    ap.add_argument("--size-gib", type=int, help="Größe des Images (Standard 28, bei Pectin 29; Intel-Apps ab 60)")
    ap.add_argument("--console", choices=("rp1", "debug"), default="rp1", help="serielle Konsole: GPIO14/15 oder Debug-Buchse")
    ap.add_argument("--boot-args", default="", help="zusätzliche XNU-Boot-Argumente")
    ap.add_argument("--user", default="marc", help="Kurzname des Kontos, für den Schritt account")
    ap.add_argument("--hostname", help="Standard: malum oder pectin")
    ap.add_argument("--timezone", default="Europe/Berlin")
    ap.add_argument("--no-german-keyboard", action="store_true", help="Tastaturbelegung nicht auf Deutsch stellen")
    ap.add_argument("--ignore-space", action="store_true", help="trotz zu wenig Speicherplatz starten")
    ap.add_argument("--verbose-boot", action="store_true", help="nur Pectin: Startmeldungen statt Logo auf dem Bildschirm")
    args = ap.parse_args()
    TARGET, module, order = args.target, globals(), STEPS
    if TARGET == "pectin":
        sys.modules["builder"] = sys.modules[__name__]  # pectin_target uses this module, not a second copy
        import pectin_target
        module, order = {**globals(), **vars(pectin_target)}, pectin_target.STEPS
    args.size_gib = args.size_gib or (29 if TARGET == "pectin" else 28)
    args.hostname = args.hostname or TARGET
    steps = args.step or ["all"]
    if steps == ["all"]:
        steps = list(order)
    args.steps = steps
    unknown = set(steps) - set(order + EXTRA + (("update",) if TARGET == "pectin" else ()))
    if unknown:
        ap.error(f"unbekannter Schritt: {', '.join(unknown)}")
    lib = extract_ipsw.find_liblzfse()
    if lib:
        os.environ.setdefault("MALUM_LZFSE_SO", lib)
    for n, name in enumerate(steps, 1):
        say(f"===== {n}/{len(steps)} {name} =====")
        started = time.monotonic()
        try:
            module[name](args)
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
