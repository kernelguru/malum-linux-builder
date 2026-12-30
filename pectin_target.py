"""Pectin instead of Malum, on Linux: `builder.py --target pectin`.

Pectin's own scripts build the kernel, the graphics driver and the adapted Rosetta. They call Apple's tools by name;
pectin/shims stands in for those. The macOS SDK has to come from the user's own Xcode: its .xip in data/sdk.
Downloads, raw images, APFS and packing are the builder's own steps.
"""
from __future__ import annotations

import hashlib
import json
import lzma
import os
import plistlib
import resource
import shutil
import subprocess
import sys
import tarfile
import time
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import builder as b
import extract_ipsw
import gpt
import install_media as media
import macos_account

HERE = Path(__file__).resolve().parent / "pectin"
PECTIN = Path(os.environ.get("PECTIN_DIR", "/opt/pectin"))
LLVM = Path(os.environ.get("PECTIN_LLVM", "/opt/llvm"))
STEPS = ("check", "download", "decrypt", "convert", "apple", "driver", "rosetta", "image", "verify", "setup", "pack")
ROSETTA_IMAGE = "rosetta-libraries.dmg"
ROSETTA_DIGEST = "sha256:d2d35e62654a74b0eb9eaa71fe49733ca2d70c0b239af38054772f38b8d97551"  # Pectin's restore.py
KERNELCACHE = "b9dd1cdf46a499b43fbd2a304ee0da2a2311bfbde5f7bc7bd1cf1e3b9c4b8142"
MAC_KERNELCACHE = "2d5bd65de9a4e6b6df5bea206b782fc81dd4f7506c7f201c7f4073a6c6ef429c"
DEVICE_TREE = "c37e061292b2f9c21f5f30c735f0fa5702dd3dd8cd1606b3189e4dce50946903"
CACHES = ("Ap,BaseSystemTrustCache", "StaticTrustCache", "Cryptex1,SystemTrustCache", "Cryptex1,AppTrustCache")
DYLD = "System/Library/dyld"
MACHORUN = os.environ.get("MACHORUN", "/usr/local/bin/machorun")  # pectin/aot, runs Apple's translator in QEMU
AOT = "Library/Apple/usr/lib/libRosettaAot.dylib"
INTEL_BYTES = 64_000_000_000  # Pectin asks for a 64 GB drive for Intel apps
APFS_PART, ISC_PART = 3, 4
MIB = 1 << 20

if PECTIN.is_dir():
    sys.path[:0] = [str(PECTIN / "tools"), str(PECTIN / "tools/prepare")]


def home() -> Path:
    return b.DATA / "pectin"


def output() -> Path:
    return home() / "build/output"  # set by Pectin's Makefile


def environment() -> dict:
    sdk = home() / "sdk"
    return {**os.environ,
            "PATH": f"{HERE / 'shims'}:{LLVM / 'bin'}:{os.environ['PATH']}",
            "PECTIN_LLVM": str(LLVM), "PECTIN_SDK": str(sdk / "MacOSX.sdk"), "PECTIN_XCODE_RT": str(sdk / "rt"),
            "HOST_CC": str(LLVM / "bin/clang"), "HOST_CXX": str(LLVM / "bin/clang++"),
            "PECTIN_CLANG": str(LLVM / "bin/clang"), "PECTIN_LD64_LLD": str(LLVM / "bin/ld64.lld"),
            "LLVM_CONFIG": str(LLVM / "bin/llvm-config"),
            "PECTIN_INPUTS": str(home() / "inputs"), "PECTIN_OUTPUT": str(output()), "PECTIN_SETUP": "1"}


# --- check ----------------------------------------------------------------------------------------------------------

SDK_FILES = ("MacOSX.sdk/usr/include/stdio.h", "MacOSX.sdk/usr/include/c++/v1/vector", "MacOSX.sdk/usr/lib/libSystem.tbd",
             "MacOSX.sdk/usr/lib/libc++.tbd", "MacOSX.sdk/usr/lib/libexpat.tbd", "MacOSX.sdk/usr/lib/libz.tbd",
             "MacOSX.sdk/System/Library/Frameworks/IOKit.framework/Headers/IOKitLib.h",
             "MacOSX.sdk/System/Library/Frameworks/CoreFoundation.framework/Headers/CoreFoundation.h",
             "rt/lib/darwin/libclang_rt.osx.a")


IMPORT = "2 "  # raised when an SDK that was taken over earlier has to be read again


def try_sdk() -> None:
    """Compile and link a little against the SDK, so trouble with it shows here and not somewhere in Mesa."""
    source, made = home() / "try.cpp", home() / "try"
    source.write_text("#include <errno.h>\n#include <limits.h>\n#include <math.h>\n#include <pthread.h>\n#include <stdio.h>\n"
                      "#include <stdlib.h>\n#include <string.h>\n#include <sys/mman.h>\n#include <sys/stat.h>\n#include <time.h>\n"
                      "#include <unistd.h>\n#ifdef __cplusplus\n#include <string>\n#include <vector>\n#endif\n"
                      "int main(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); puts(\"\"); return sysconf(_SC_PHYS_PAGES) > INT_MAX; }\n")
    sdk = home() / "sdk/MacOSX.sdk"
    for arch in ("arm64", "x86_64"):
        for tool, kind in (("mac-clang", "c"), ("mac-clang++", "c++")):
            done = subprocess.run([HERE / "shims" / tool, "-arch", arch, "-mmacosx-version-min=15.0", "-isysroot", sdk, "-x", kind, source, "-o", made],
                                  env=environment(), text=True, errors="replace", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if done.returncode:
                print("\n".join(done.stdout.splitlines()[:40]), flush=True)
                raise b.Failed(f"Mit dem macOS-SDK lässt sich nichts übersetzen ({kind}, {arch}), siehe oben")
    source.unlink()
    made.unlink()
    b.say("Das macOS-SDK funktioniert mit dem Compiler im Container")


def unpack_sdk() -> None:
    """The macOS SDK from data/sdk: an Xcode .xip as Apple offers it, or pectin-sdk.tar.gz from pectin/pi/sdk-export.sh"""
    box, target = b.DATA / "sdk", home() / "sdk"
    found = sorted(box.glob("*.xip")) or sorted(box.glob("pectin-sdk.tar.gz"))
    if not found:
        if all((target / name).exists() for name in SDK_FILES):  # taken over earlier, the archive may go
            if (target / "stamp").read_text().startswith(IMPORT):
                return
            raise b.Failed("Das macOS-SDK wurde unvollständig übernommen. Die Xcode-.xip bitte noch einmal nach data/sdk/ legen")
        raise b.Failed("Das macOS-SDK fehlt. Xcode von https://developer.apple.com/download/all/ als .xip nach data/sdk/ legen")
    if len(found) > 1:
        raise b.Failed(f"In data/sdk/ liegen mehrere Xcode-Archive: {', '.join(p.name for p in found)}. Bitte nur eins")
    archive = found[0]
    stamp = f"{IMPORT}{archive.name} {archive.stat().st_size} {archive.stat().st_mtime_ns}"
    if (target / "stamp").is_file() and (target / "stamp").read_text() == stamp:
        return
    part = target.with_name("sdk.part")
    shutil.rmtree(part, ignore_errors=True)
    part.mkdir(parents=True)
    b.say(f"Hole das macOS-SDK aus {archive.name}")
    if archive.suffix == ".xip":
        sys.path.insert(0, str(HERE))
        import xip
        try:
            xip.extract(archive, part, b.say)
        except (ValueError, lzma.LZMAError, zlib.error) as error:
            raise b.Failed(f"{archive.name}: {error}") from None
    else:
        with tarfile.open(archive) as f:
            f.extractall(part, filter="tar")
    if not (part / "MacOSX.sdk").is_dir():  # Xcode has one real folder and links with the version in their names
        real = [path for path in part.glob("*.sdk") if path.is_dir() and not path.is_symlink()]
        if len(real) != 1:
            raise b.Failed(f"In {archive.name} fehlt das macOS-SDK")
        (part / "MacOSX.sdk").unlink(missing_ok=True)
        real[0].rename(part / "MacOSX.sdk")
    if missing := [name for name in SDK_FILES if not (part / name).exists()]:
        raise b.Failed(f"In {archive.name} fehlt {missing[0]}")
    (part / "stamp").write_text(stamp)
    shutil.rmtree(target, ignore_errors=True)
    part.rename(target)
    settings = target / "MacOSX.sdk/SDKSettings.json"
    version = json.loads(settings.read_text()).get("Version", "?") if settings.is_file() else "?"
    b.say(f"macOS-SDK {version} liegt bereit. {archive.name} wird nicht mehr gebraucht")


def check(args) -> None:
    for name in ("meson", "ninja", "cmake", "dtc", "bison", "flex", "make", "g++", "mformat", "mcopy", "rcodesign"):
        if not shutil.which(name):
            raise b.Failed(f"{name} fehlt im Container")
    for path in (LLVM / "bin/clang", LLVM / "bin/ld64.lld", LLVM / "bin/llvm-tblgen", PECTIN / "kernel/build.py", Path("/usr/bin/codesign")):
        if not path.exists():
            raise b.Failed(f"{path} fehlt im Container")
    if not qemu() or not Path(MACHORUN).exists():
        raise b.Failed("QEMU oder machorun fehlt im Container")
    if "setup" in args.steps and args.size_gib << 30 < 31_000_000_000:
        raise b.Failed("Pectin braucht mindestens 31 GB, also --size-gib 29 oder mehr")
    b.check(args)
    if "driver" in args.steps:
        unpack_sdk()


# --- downloads --------------------------------------------------------------------------------------------------------

def decrypt(args) -> None:
    with zipfile.ZipFile(b.ipsw()) as archive:
        with archive.open(media.manifest_identity(archive)["Cryptex1,RosettaOS"]["Info"]["Path"]) as f:
            encrypted = f.read(4) == b"AEA1"
    # Like AppOS this one isn't encrypted in 27.2.1. Without a digest here it's checked against Apple's manifest.
    media.IMAGES["Cryptex1,RosettaOS"] = (ROSETTA_IMAGE, ROSETTA_DIGEST if encrypted else None)
    b.decrypt(args)


def convert(args) -> None:
    b.convert(args)
    path, out = b.DATA / "images" / ROSETTA_IMAGE, b.DATA / "raw" / (ROSETTA_IMAGE + ".raw")
    if b.layout(path)[0] == "udif" and not out.exists():
        b.dmg_to_raw.convert_dmg(path, out)
    b.tool("info", b.source(ROSETTA_IMAGE))


def mac_kernel(archive: zipfile.ZipFile) -> dict:
    """The kernel of a Mac17,7 in the same manifest. Pectin takes its drivers for USB serial ports."""
    found = [i["Manifest"]["KernelCache"] for i in plistlib.loads(archive.read("BuildManifest.plist"))["BuildIdentities"]
             if (i["Info"]["DeviceClass"], i["Info"]["Variant"]) == ("j714cap", media.IDENTITY[1])]
    if len(found) != 1:
        raise b.Failed("Im IPSW fehlt der Kernel des Mac17,7")
    return found[0]


def apple(_args) -> None:
    """The parts of the IPSW the kernel is made from, checked against the manifest and Pectin's own digests."""
    target = home() / "inputs/apple"
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(b.ipsw()) as archive:
        manifest = {**media.manifest_identity(archive), "MacKernelCache": mac_kernel(archive)}

        def read(key: str) -> tuple:
            data, name = archive.read(manifest[key]["Info"]["Path"]), Path(manifest[key]["Info"]["Path"]).name
            if hashlib.sha384(data).digest() != manifest[key]["Digest"]:
                raise b.Failed(f"{name} aus dem IPSW ist beschädigt")
            return name, data

        for key in CACHES:
            name, data = read(key)
            (target / name).write_bytes(data)
        for key, name, digest in (("KernelCache", "vma2_raw.img", KERNELCACHE), ("MacKernelCache", "mac_raw.img", MAC_KERNELCACHE),
                                  ("DeviceTree", "DeviceTree.vma2macosap.bin", DEVICE_TREE)):
            plain = extract_ipsw.unwrap_im4p(read(key)[1])
            if hashlib.sha256(plain).hexdigest() != digest:
                raise b.Failed(f"{name} hat nicht die Prüfsumme, die Pectin erwartet")
            (target / name).write_bytes(plain)
    b.say("Kernel, Gerätebaum und Trust-Caches von Apple liegen bereit")


# --- kernel, driver, Rosetta --------------------------------------------------------------------------------------------

def missing_file() -> None:
    for name in ("BOOT/kernel_2712.img", "Library/GPUBundles/PectinMetal.bundle/Contents/MacOS/PectinMetal", AOT):
        if not (output() / name).is_file():
            raise b.Failed(f"{output() / name} fehlt, zuerst den Schritt driver ausführen")


def driver(_args) -> None:
    """`make runtime` of Pectin: Mesa, LLVM, the Metal plug-in, the adapted Rosetta, then the kernel that trusts them."""
    unpack_sdk()
    try_sdk()
    inputs = home() / "inputs"
    if not all((inputs / "apple" / name).is_file() for name in ("vma2_raw.img", "mac_raw.img")):
        raise b.Failed("zuerst den Schritt apple ausführen")
    build = PECTIN / "build"
    (home() / "build").mkdir(parents=True, exist_ok=True)
    if not build.is_symlink():
        build.symlink_to(home() / "build")
    shutil.copyfile(PECTIN / "tools/prepare/26B131.json", inputs / "reference.json")
    env, log = environment(), home() / "driver.log"
    fetch = "import sys; from pathlib import Path; import sources; sources.runtime(Path(sys.argv[1]), intel=True)"
    b.say("Lade Pectins Quellen (Mesa, LLVM, Firmware, Rosetta)")
    if subprocess.run([sys.executable, "-c", fetch, str(inputs)], env={**env, "PYTHONPATH": str(PECTIN / "tools/prepare")}, cwd=PECTIN).returncode:
        raise b.Failed("Pectins Quellen ließen sich nicht laden oder haben eine falsche Prüfsumme")
    shutil.rmtree(output(), ignore_errors=True)
    output().mkdir(parents=True)
    b.say("Baue Treiber und Kernel. Beim ersten Mal dauert LLVM am längsten. Protokoll: data/pectin/driver.log")
    with log.open("w") as f:
        code = subprocess.run(["make", "runtime"], cwd=PECTIN, env=env, stdout=f, stderr=subprocess.STDOUT).returncode
    if code:
        lines = log.read_text(errors="replace").splitlines()
        first = next((i for i, line in enumerate(lines) if "error:" in line or "Error" in line), len(lines))
        print("\n".join(["…", *lines[max(0, first - 5):first + 25], "… Ende des Protokolls:", *lines[-25:]]), flush=True)
        raise b.Failed("make runtime ist fehlgeschlagen, siehe data/pectin/driver.log")
    missing_file()
    for line in log.read_text(errors="replace").splitlines():
        if line.startswith(("CDHASH_", "Verified ", "26B131 compat")):
            b.say(line)


def translations() -> list:
    return sorted((b.DATA / "translations").glob("aot_shared_cache.*"))


def qemu() -> str | None:
    return shutil.which("qemu-aarch64") or shutil.which("qemu-aarch64-static")


def memory() -> tuple:
    """GB of memory and swap: all, available"""
    v = {line.split(":")[0]: int(line.split()[1]) / 1e6 for line in Path("/proc/meminfo").read_text().splitlines()}
    return v["MemTotal"] + v["SwapTotal"], v["MemAvailable"] + v["SwapFree"]


def translator(library: Path, box: Path, log: Path):
    """Apple's helper with this libRosettaAot.dylib, run in QEMU by machorun: a function that translates one file of the
    shared cache. None if functions of macOS are missing."""
    helper = box / "oahd-helper"
    b.tool("get", f"{b.source(b.OS)}:system:/usr/libexec/rosetta/oahd-helper", helper)
    run = [qemu(), "-cpu", "max", MACHORUN, "--lib", f"/{AOT}={library}"]
    found = subprocess.run([*run, "--imports", helper], text=True, errors="replace", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    log.write_text(found.stdout)
    if found.returncode:
        wanted = [line for line in found.stdout.splitlines() if line.startswith(("MISSING", "machorun:"))]
        print("\n".join(wanted or found.stdout.splitlines()[-20:]), flush=True)
        b.say(f"Dem Mini-Lader fehlt etwas für Apples Übersetzer, siehe oben und data/pectin/{log.name}")
        return None

    def work(cache: Path, result: Path) -> bool:
        threads = os.cpu_count() or 1
        while (code := once(cache, result, threads)) == -9:  # killed, as the memory ran out
            total, free = memory()
            if threads == 1:
                raise b.Failed(f"Der Arbeitsspeicher reicht nicht für {cache.name} ({total:.0f} GB samt Auslagerung, {free:.0f} GB frei). "
                               "Mehr Speicher geben oder eine Auslagerungsdatei anlegen, dann geht es an dieser Stelle weiter")
            threads = max(1, threads // 3)
            b.say(f"Der Arbeitsspeicher war voll ({total:.0f} GB samt Auslagerung). Neuer Versuch mit {threads} statt mehr Threads")
        return code == 0

    def once(cache: Path, result: Path, threads: int) -> int:
        """0: it worked, otherwise the exit code or 1"""
        begun = time.monotonic()
        result.unlink(missing_ok=True)
        with cache.open("rb") as source, result.open("xb+") as out, log.open("a") as text:
            text.write(f"--- {cache.name}\n")
            text.flush()
            files = source.fileno(), out.fileno()
            code = subprocess.run([*run, helper, *map(str, files)], pass_fds=files, stdout=text, stderr=text,
                                  env={**os.environ, "MACHORUN_THREADS": str(threads)}).returncode
            out.seek(0)
            good = code == 0 and out.read(8) == b"AotCache"
        if code == -9:
            return code
        if not good:
            print("\n".join(log.read_text(errors="replace").splitlines()[-20:]), flush=True)
            b.say(f"Die Übersetzung von {cache.name} ist gescheitert (Code {code}), siehe data/pectin/{log.name}")
            return code or 1
        b.say(f"{cache.name} übersetzt: {result.stat().st_size / 1e6:.0f} MB in {(time.monotonic() - begun) / 60:.1f} Minuten, "
              f"Speicherbedarf bisher höchstens {resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1e6:.1f} GB")
        return 0

    return work


def translate(key: str) -> bool:
    """Apple's translator, a macOS program for ARM, run in QEMU by machorun. False if it doesn't get along with that."""
    box, target = home() / "translator", b.DATA / "translations"
    shutil.rmtree(box, ignore_errors=True)
    box.mkdir()
    shutil.copy(output() / AOT, box / "libRosettaAot.dylib")
    work = translator(box / "libRosettaAot.dylib", box, home() / "translate.log")
    if not work:
        return False
    folder = f"{b.source(ROSETTA_IMAGE)}:first:/{DYLD}"
    names = sorted(name for name in subprocess.check_output([b.APFS, "ls", folder], text=True).splitlines()
                   if name.startswith("dyld_shared_cache_x86_64") and not name.endswith((".atlas", ".map")))
    if not names:
        raise b.Failed("Apples Intel-Bibliotheken fehlen")
    made = home() / "translations.part"  # finished files stay when a later one fails
    if not (made / "key").is_file() or (made / "key").read_text() != key:
        shutil.rmtree(made, ignore_errors=True)
        made.mkdir()
        (made / "key").write_text(key)
    b.say("Arbeitsspeicher samt Auslagerung: {:.0f} GB, davon frei: {:.0f} GB".format(*memory()))
    b.say(f"Übersetze {len(names)} Intel-Bibliotheken in QEMU. Das dauert je Datei einige Minuten, Protokoll: data/pectin/translate.log")
    for i, name in enumerate(names):
        result = made / f"aot_shared_cache.{i}"
        if not result.is_file():
            b.tool("get", f"{folder}/{name}", box / name)
            if not work(box / name, box / "result"):
                return False
            (box / name).unlink()
            (box / "result").rename(result)
        b.say(f"{i + 1} von {len(names)} fertig")
    (made / "key").unlink()
    (made / "translator.sha256").write_text(key + "\n")
    if target.is_dir() and not any(target.iterdir()):
        target.rmdir()
    made.rename(target)
    shutil.rmtree(box)
    shutil.rmtree(home() / "pi-rosetta", ignore_errors=True)  # not needed any more
    return True


def for_the_pi(key: str) -> None:
    """The other way: everything the Pi needs to translate the libraries in macOS."""
    box = home() / "pi-rosetta"
    if not (box / "translator.sha256").is_file() or (box / "translator.sha256").read_text().split()[0] != key:
        shutil.rmtree(box, ignore_errors=True)
        (box / "usr/lib").mkdir(parents=True)
        b.tool("get", f"{b.source(ROSETTA_IMAGE)}:first:/{DYLD}", box / "dyld")
        for path in (box / "dyld").iterdir():
            if not path.name.startswith("dyld_shared_cache_x86_64"):
                path.unlink()
        shutil.copy(output() / AOT, box / "usr/lib")
        shutil.copy(PECTIN / "tools/rosetta/adapt.py", box)
        for name in ("translate.sh", "translate.py"):
            shutil.copy(HERE / "pi" / name, box)
        (box / "translator.sha256").write_text(key + "\n")
    b.say("Ersatzweg für Intel-Apps: data/pectin/pi-rosetta auf den Pi kopieren, dort `sh translate.sh` ausführen und "
          "den Ordner translations nach data/ zurückkopieren. Bis dahin geht es ohne Intel-Apps weiter")


def rosetta(args) -> None:
    """Translate Apple's Intel libraries with the adapted Rosetta, whose code runs on the Pi's processor."""
    if args.size_gib << 30 < INTEL_BYTES:
        b.say("Unter 64 GB lässt Pectin Intel-Apps weg, also gibt es nichts zu übersetzen")
        return
    missing_file()
    key = hashlib.sha256((output() / AOT).read_bytes()).hexdigest()
    if translations():
        made = b.DATA / "translations/translator.sha256"
        if not made.is_file() or made.read_text().split()[0] != key:
            raise b.Failed("data/translations passt nicht zum aktuellen Rosetta. Ordner löschen und neu übersetzen")
        b.say(f"{len(translations())} Übersetzungen sind schon da")
    elif not translate(key):
        for_the_pi(key)


# --- the disk image ------------------------------------------------------------------------------------------------------

def intel(args) -> bool:
    if args.size_gib * (1 << 30) < INTEL_BYTES:
        b.say("Unter 64 GB lässt Pectin Intel-Apps weg, dieses Image also auch")
        return False
    if not translations():
        b.say("Ohne Übersetzungen kommen die Intel-Bibliotheken nicht ins Image")
        return False
    return True


def write_boot(image: Path, part: dict, files: Path) -> None:
    """FAT32 with a folder for the overlays, which Malum's writer can't make."""
    start, size = part["first_lba"] * gpt.SECTOR, (part["last_lba"] + 1 - part["first_lba"]) * gpt.SECTOR
    fat, back = home() / "boot.fat", home() / "boot.back"
    fat.unlink(missing_ok=True)
    shutil.rmtree(back, ignore_errors=True)
    with fat.open("wb") as f:
        f.truncate(size)
    quiet = {**os.environ, "MTOOLS_SKIP_CHECK": "1"}
    subprocess.run(["mformat", "-i", str(fat), "-F", "-v", "BOOT", "-H", str(part["first_lba"]), "::"], check=True, env=quiet)
    subprocess.run(["mcopy", "-i", str(fat), "-s", "-Q", *map(str, sorted(files.iterdir())), "::"], check=True, env=quiet)
    back.mkdir()
    subprocess.run(["mcopy", "-i", str(fat), "-s", "-n", "::*", str(back)], check=True, env=quiet)
    tree = lambda top: {str(p.relative_to(top)): p.read_bytes() for p in top.rglob("*") if p.is_file()}  # noqa: E731
    if tree(back) != tree(files):
        raise b.Failed("BOOT ließ sich nicht richtig schreiben")
    subprocess.run(["dd", f"if={fat}", f"of={image}", f"bs={MIB}", f"seek={start // MIB}", "conv=notrunc,sparse", "status=none"], check=True)
    fat.unlink()
    shutil.rmtree(back)


def copies(target: str, with_intel: bool) -> list:
    return b.copies(target) + ([(f"{b.source(ROSETTA_IMAGE)}:first", f"{target}:preboot:/Cryptexes/Rosetta")] if with_intel else [])


def update(_args) -> None:
    """The new kernel and driver for a Pi that already runs this builder's Pectin, with a script that installs them."""
    missing_file()
    layout, box, out = pectin_layout(), home() / "pectin-update", b.DATA / "out/pectin-update.tar.gz"
    shutil.rmtree(box, ignore_errors=True)
    box.mkdir()
    shutil.copytree(output() / "BOOT", box / "BOOT")
    (box / "BOOT/nvram.bin").write_bytes(layout.empty_banks())
    shutil.copytree(output() / "Library/GPUBundles/PectinMetal.bundle", box / "PectinMetal.bundle")
    for name in ("lib/libRosettaAot.dylib", "libexec/oah/libRosettaRuntime"):  # only to compare
        (box / "rosetta" / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(output() / "Library/Apple/usr" / name, box / "rosetta" / name)
    shutil.copy(HERE / "pi/update.sh", box)
    files = sorted(p for p in box.rglob("*") if p.is_file())
    (box / "SHA256SUMS").write_text("".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(box)}\n" for p in files))
    out.parent.mkdir(exist_ok=True)
    with tarfile.open(out, "w:gz") as archive:
        archive.add(box, box.name, filter=lambda info: info.replace(uid=0, gid=0, uname="", gname="", deep=False))
    shutil.rmtree(box)
    b.say(f"{out}: {out.stat().st_size / 1e6:.0f} MB. Auf dem Pi auspacken und dort `sudo sh update.sh` starten")


def pectin_layout():
    """Pectin's layout.py. Malum has another module called nvram, so Pectin's has to be found first."""
    folder = str(PECTIN / "platform/device-tree")
    sys.path.insert(0, folder)
    try:
        import layout
    finally:
        sys.path.remove(folder)
    return layout


def image(args) -> None:
    layout = pectin_layout()

    kernel = output() / "BOOT/kernel_2712.img"
    if not kernel.is_file():
        raise b.Failed("Der Kernel fehlt, zuerst den Schritt driver ausführen")
    part, size, root, with_intel = b.part_image(), args.size_gib << 30, uuid4(), intel(args)
    part.parent.mkdir(exist_ok=True)
    for old in (part, b.finished(), b.packed()):
        old.unlink(missing_ok=True)
    primary, secondary, parts = layout.partition_map(size, root)
    with part.open("wb") as f:
        f.truncate(size)
        f.write(primary)
        f.seek(size - len(secondary))
        f.write(secondary)
    with part.open("rb") as f:
        table = gpt.partitions(f)
    if [(p["first_lba"] * 512, (p["last_lba"] + 1) * 512) for p in table] != [(p[2], p[3]) for p in parts]:
        raise b.Failed("Die Partitionstabelle stimmt nicht")
    target = f"{part}@{APFS_PART}"
    b.tool("format", target, "Macintosh HD - Data:data", "Preboot:preboot", "VM:vm", "Macintosh HD:system")
    b.tool("format", f"{part}@{ISC_PART}", "iSCPreboot:preboot", "xART:xart", "Hardware:hardware")
    for src, dst in copies(target, with_intel):
        b.tool("copy", src, dst)

    boot = home() / "boot"
    shutil.rmtree(boot, ignore_errors=True)
    shutil.copytree(output() / "BOOT", boot)
    template = (PECTIN / "config/cmdline.txt").read_text()
    (boot / "cmdline.txt").write_text(layout.boot_command(template, root, hdmi_boot="verbose" if args.verbose_boot else "logo"))
    (boot / ".metadata_never_index").touch()
    (boot / "nvram.bin").write_bytes(layout.empty_banks())  # macOS keeps settings there, see Pectin's docs/runtime.md
    write_boot(part, table[1], boot)
    (home() / "image.json").write_text(json.dumps({"root": str(root), "intel": with_intel}))
    b.say(f"Image angelegt: {args.size_gib} GiB, belegt {part.stat().st_blocks * 512 / 1e9:.1f} GB")


def state() -> dict:
    return json.loads((home() / "image.json").read_text())


def verify(_args) -> None:
    target = f"{b.need_part()}@{APFS_PART}"
    b.tool("info", target)
    b.tool("info", f"{b.need_part()}@{ISC_PART}")
    if sum(b.tool("compare", src, dst, codes=(0, 3)) for src, dst in copies(target, state()["intel"])):
        raise b.Failed("Die Kopie weicht vom Original ab, siehe DIFFERENT-Zeilen oben")
    b.say("Die Kopie stimmt mit Apples Images überein")


# --- account, driver and settings: Pectin's tools/prepare/install.sh ------------------------------------------------------

def root_file(path: Path, data: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    path.write_bytes(data)
    path.chmod(mode)


def edit(path: Path, change) -> None:
    prefs = plistlib.loads(path.read_bytes()) if path.is_file() else {}
    change(prefs)
    root_file(path, plistlib.dumps(prefs, fmt=plistlib.FMT_BINARY))
    os.chown(path, 0, 0)


def own(top: Path) -> None:
    """root:wheel, nobody else may write"""
    for path in (top, *top.rglob("*")):
        os.lchown(path, 0, 0)
        if not path.is_symlink():
            path.chmod(path.stat().st_mode & 0o7755 | (0o755 if path.is_dir() else 0o644))


def add_account(data: Path, args) -> str:
    rec = macos_account.load_record(b.record_path())
    name, guid = rec["name"][0], rec["generateduid"][0]
    db = data / "private/var/db/dslocal/nodes/Default"
    if (db / "users" / f"{name}.plist").exists():
        raise b.Failed(f"Das Konto {name} gibt es im Image schon")
    root_file(db / "users" / f"{name}.plist", plistlib.dumps(rec, fmt=plistlib.FMT_BINARY), 0o600)
    for group in ("admin", "staff"):
        path = db / "groups" / f"{group}.plist"
        mode = path.stat().st_mode & 0o7777
        edit(path, lambda g: (g.setdefault("users", []).append(name), g.setdefault("groupmembers", []).append(guid)))
        path.chmod(mode)
    folder = data / "Users" / name
    folder.parent.mkdir(exist_ok=True)
    shutil.copytree(data / "Library/User Template/Non_localized", folder, symlinks=True)
    ssh = folder / ".ssh"
    ssh.mkdir(exist_ok=True)
    (ssh / "authorized_keys").write_text(b.ssh_key() + "\n")
    if not args.no_german_keyboard:
        keyboard = plistlib.dumps(b.HITOOLBOX, fmt=plistlib.FMT_BINARY)
        root_file(data / b.KEYBOARD_FILE, keyboard)
        root_file(folder / b.KEYBOARD_FILE, keyboard, 0o600)
    for path in (folder, *folder.rglob("*")):
        os.lchown(path, macos_account.UID, macos_account.GID)
    folder.chmod(0o750)
    ssh.chmod(0o700)
    (ssh / "authorized_keys").chmod(0o600)
    root_file(data / "private/var/db/.AppleSetupDone", b"")
    return name


def fill(data: Path, args, with_intel: bool) -> str:
    """Pectin's additions to the Data volume, in a copy of the files concerned."""
    bundle = output() / "Library/GPUBundles/PectinMetal.bundle"
    types = "System/Library/CoreServices/CoreTypes.bundle/Contents/Library"
    program = f"{types}/PectinMetal.bundle/Contents/MacOS/PectinMetal"
    new = data.with_name("new")  # all of this belongs to root
    (new / program).parent.mkdir(parents=True)
    shutil.copy(bundle / "Contents/MacOS/PectinMetal", new / program)
    shutil.copytree(PECTIN / "platform/PectinTypes.bundle", new / types / "PectinTypes.bundle", ignore=shutil.ignore_patterns(".DS_Store"))
    shutil.copytree(bundle, new / "Library/GPUBundles/PectinMetal.bundle")
    link = new / "Library/GPUBundles/PectinMetal.bundle/Contents/MacOS/PectinMetal"
    link.unlink()
    link.symlink_to("/" + program)
    if with_intel:
        shutil.copytree(output() / "Library/Apple/usr", new / "Library/Apple/usr", symlinks=True)
    script = "".join(f"/usr/sbin/scutil --set {key} {args.hostname}; " for key in ("ComputerName", "LocalHostName", "HostName"))
    root_file(new / "Library/LaunchDaemons/local.pectin.names.plist", plistlib.dumps(
        {"Label": "local.pectin.names", "RunAtLoad": True,
         "ProgramArguments": ["/bin/sh", "-c", script + f"/usr/sbin/systemsetup -settimezone {args.timezone}"]}))
    own(new)
    shutil.copytree(new, data, symlinks=True, dirs_exist_ok=True)
    for path in new.rglob("*"):
        os.lchown(data / path.relative_to(new), 0, 0)
    shutil.rmtree(new)

    edit(data / "Library/Preferences/com.apple.loginwindow.plist", lambda p: p.update(SHOWFULLNAME=True))
    # QuartzCore would allocate surfaces in Apple's GPU format, which the Pi's can't read.
    edit(data / "Library/Preferences/com.apple.WindowServer.plist", lambda p: p.update(CAEnableIOSurfaceCompression=False))
    # fairplayd exits before it answers on a Pi, and Music would wait for it.
    edit(data / "private/var/db/com.apple.xpc.launchd/disabled.plist",
         lambda p: p.update({"com.apple.fairplayd": True, "com.openssh.sshd": False}))
    return add_account(data, args)


def setup(args) -> None:
    img, stage, with_intel = f"{b.need_part()}@{APFS_PART}", b.DATA / "stage", state()["intel"]
    if not b.record_path().is_file():
        raise b.Failed("Es gibt noch kein Benutzerkonto. Zuerst: … builder account")
    b.check_names(args)
    shutil.rmtree(stage, ignore_errors=True)
    data = stage / "data"
    data.mkdir(parents=True)
    for path in ("private/var/db/dslocal", "private/var/db/com.apple.xpc.launchd", "Library/User Template/Non_localized"):
        b.tool("get", f"{img}:data:/{path}", data / path, codes=(0, 4))
    for name in ("com.apple.loginwindow.plist", "com.apple.WindowServer.plist", "com.apple.HIToolbox.plist"):
        b.tool("get", f"{img}:data:/Library/Preferences/{name}", data / "Library/Preferences" / name, codes=(0, 4))
    if not (data / "private/var/db/dslocal/nodes/Default/groups/admin.plist").is_file():
        raise b.Failed("Im Image fehlt Apples Benutzerdatenbank")
    before = b.fingerprint(data)
    name = fill(data, args, with_intel)
    b.write_changes(img, data, before, stage)

    if with_intel:  # Apple's translations depend on a mode of Apple's processors, so they make way for ours
        folder = f"{img}:preboot:/Cryptexes/Rosetta/{DYLD}"
        names = subprocess.check_output([b.APFS, "ls", folder], text=True).splitlines()
        for entry in names:
            if not entry.startswith("dyld_shared_cache_x86_64"):
                b.tool("rm", f"{folder}/{entry}")
        box = stage / "aot"
        box.mkdir()
        for path in translations():
            os.link(path, box / path.name)  # more than 7 GB together
            (box / path.name).chmod(0o755)
            os.chown(box / path.name, 0, 0)
        b.tool("put", box, folder)
        names = subprocess.check_output([b.APFS, "ls", folder], text=True).splitlines()
        if not {"dyld_shared_cache_x86_64", "aot_shared_cache.0"} <= set(names):
            raise b.Failed("Die Intel-Bibliotheken sind unvollständig")
        b.say("Intel-Bibliotheken mit den Übersetzungen eingesetzt")
    shutil.rmtree(stage)
    b.part_image().replace(b.finished())
    b.say(f"Fertig: Konto {name}, Hostname {args.hostname}, {args.timezone}, SSH mit data/account/ssh_key")


# --- self-test --------------------------------------------------------------------------------------------------------------

def selftest(_args) -> None:
    """Image, account and Rosetta steps on made-up data, once for a 32 GB card and once with Intel apps."""
    b.DATA = b.DATA / "selftest"
    shutil.rmtree(b.DATA, ignore_errors=True)
    try:
        tree = b.DATA / "tree"
        template = tree / b.TEMPLATE[1:]
        groups = template / "private/var/db/dslocal/nodes/Default/groups"
        groups.mkdir(parents=True)
        for name in ("admin", "staff"):
            (groups / f"{name}.plist").write_bytes(plistlib.dumps({"name": [name]}, fmt=plistlib.FMT_BINARY))
        (template / "Library/User Template/Non_localized/Desktop").mkdir(parents=True)
        (template / "System/Library").mkdir(parents=True)
        (template / "Users").mkdir()
        (tree / "usr/lib").mkdir(parents=True)
        (tree / "usr/lib/big.bin").write_bytes(os.urandom(3 * MIB))
        (output() / AOT).parent.mkdir(parents=True)
        (tree / "usr/libexec/rosetta").mkdir(parents=True)
        build_translator(tree / "usr/libexec/rosetta/oahd-helper", output() / AOT)
        cache = b.DATA / "intel" / DYLD
        cache.mkdir(parents=True)
        for name in ("dyld_shared_cache_x86_64", "dyld_shared_cache_x86_64.01", "aot_shared_cache.0", "aot_shared_cache.7"):
            (cache / name).write_bytes(b"Apple " + name.encode() * 5000)
        (b.DATA / "images").mkdir()
        (b.DATA / "raw").mkdir()
        for name, source in ((b.OS, tree), (b.SYSTEMOS, tree / "usr"), (b.APPOS, tree / "usr"), (ROSETTA_IMAGE, b.DATA / "intel")):
            raw = b.DATA / "raw" / (name + ".raw")
            with raw.open("wb") as f:
                f.truncate(300 * MIB)
            b.tool("format", raw, "Macintosh HD:system")
            b.tool("seed", source, f"{raw}:system")

        boot, bundle = output() / "BOOT", output() / "Library/GPUBundles/PectinMetal.bundle/Contents/MacOS"
        (boot / "overlays").mkdir(parents=True)
        for name in ("kernel_2712.img", "config.txt", "bcm2712-rpi-5-b.dtb", "bcm2712d0-rpi-5-b.dtb", "overlays/dwc2.dtbo"):
            (boot / name).write_bytes(os.urandom(70000))
        bundle.mkdir(parents=True)
        (bundle / "PectinMetal").write_bytes(os.urandom(2 * MIB))
        usr = output() / "Library/Apple/usr"
        (usr / "libexec/oah").mkdir(parents=True)
        (usr / "libexec/oah/runtime").symlink_to("/usr/libexec/rosetta/runtime")
        b.record_path().parent.mkdir()
        macos_account.write_private(b.record_path(), plistlib.dumps(macos_account.record("test", "geheim")))
        b.ssh_key()

        for size in (29, 60):
            options = SimpleNamespace(size_gib=size, hostname="pectin", timezone="Europe/Berlin", no_german_keyboard=False, verbose_boot=False)
            rosetta(options)
            if size == 60:
                check_translations()
            for step in (image, verify, setup, b.apfsck):
                step(options)
            check_image(size == 60)
        b.say("Selbsttest für Pectin bestanden")
    finally:
        shutil.rmtree(b.DATA, ignore_errors=True)


def build_translator(helper: Path, library: Path) -> None:
    """Two small macOS programs for ARM in place of Apple's."""
    for target, extra, link in ((library, ["-DLIBRARY"], ["-dylib", "-install_name", f"/{AOT}"]), (helper, [], [library])):
        made = b.DATA / "selftest.o"
        subprocess.run([LLVM / "bin/clang", "-target", "arm64-apple-macos15", "-O1", "-ffreestanding", "-fno-stack-protector", *extra, "-c",
                        HERE / "aot/selftest.c", "-o", made], check=True)
        subprocess.run([LLVM / "bin/ld64.lld", "-arch", "arm64", "-platform_version", "macos", "15.0", "15.0", "-fixup_chains",
                        "-undefined", "dynamic_lookup", *link, made, "-o", target], check=True)
        made.unlink()


def check_translations() -> None:
    names = ["dyld_shared_cache_x86_64", "dyld_shared_cache_x86_64.01"]
    if len(translations()) != 2:
        raise b.Failed("Die Übersetzung in QEMU ging nicht")
    for path, name in zip(translations(), names):
        if path.read_bytes() != b"AotCache" + bytes(v ^ 0x5A for v in b"Apple " + name.encode() * 5000):
            raise b.Failed(f"{path.name} ist falsch übersetzt")
    key = (b.DATA / "translations/translator.sha256").read_text().strip()
    rosetta(SimpleNamespace(size_gib=60))  # finds them
    for_the_pi(key)
    if sorted(p.name for p in (home() / "pi-rosetta/dyld").iterdir()) != names:
        raise b.Failed("pi-rosetta ist unvollständig")


def check_image(with_intel: bool) -> None:
    done = f"{b.finished()}@{APFS_PART}"

    def seen(where: str) -> bytes | None:
        path = b.DATA / "seen"
        path.unlink(missing_ok=True)
        return path.read_bytes() if b.tool("get", f"{done}:{where}", path, codes=(0, 4)) == 0 else None

    with b.finished().open("rb") as f:
        table = gpt.partitions(f)
        f.seek(MIB)
        store = f.read(MIB)
    if [p["name"] for p in table] != ["Pectin Store", "BOOT", "Pectin System", "iBootSystemContainer"] or any(store):
        raise b.Failed("Die Partitionen stimmen nicht")
    if f"root=PARTUUID={table[2]['guid'].upper()}" not in (home() / "boot/cmdline.txt").read_text():
        raise b.Failed("cmdline.txt zeigt auf die falsche Partition")
    if plistlib.loads(seen("data:/private/var/db/dslocal/nodes/Default/groups/admin.plist")).get("users") != ["test"]:
        raise b.Failed("Das Konto ist nicht in der Gruppe admin")
    if seen("data:/System/Library/CoreServices/CoreTypes.bundle/Contents/Library/PectinMetal.bundle/Contents/MacOS/PectinMetal") \
            != (output() / "Library/GPUBundles/PectinMetal.bundle/Contents/MacOS/PectinMetal").read_bytes():
        raise b.Failed("Der Grafiktreiber fehlt")
    if (seen("data:/Library/Apple/usr/lib/libRosettaAot.dylib") is not None) != with_intel:
        raise b.Failed("Rosetta ist nicht so im Image, wie es sein soll")
    folder = f"preboot:/Cryptexes/Rosetta/{DYLD}"
    if with_intel:
        names = subprocess.check_output([b.APFS, "ls", f"{done}:{folder}"], text=True).split()
        if sorted(names) != ["aot_shared_cache.0", "aot_shared_cache.1", "dyld_shared_cache_x86_64", "dyld_shared_cache_x86_64.01"]:
            raise b.Failed(f"Falsche Intel-Bibliotheken: {names}")
        if not seen(folder + "/aot_shared_cache.0").startswith(b"AotCache"):
            raise b.Failed("Apples Übersetzung ist noch im Image")
