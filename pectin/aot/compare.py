"""Does the mini-loader translate the way a Mac does? Apple's unchanged translator should give the very file Apple ships.

    docker compose -f docker-compose.pectin.yml run --rm --entrypoint python3 builder /app/pectin/aot/compare.py [NUMBER]
"""
import os
import re
import shutil
import sys

sys.path.insert(0, "/app")
import builder as b  # noqa: E402
import pectin_target as p  # noqa: E402

number = int(sys.argv[1]) if len(sys.argv) > 1 else 0  # the smallest
folder = f"{b.source(p.ROSETTA_IMAGE)}:first:/{p.DYLD}"
box = p.home() / "compare"
shutil.rmtree(box, ignore_errors=True)
box.mkdir(parents=True)
try:
    packages = sorted((p.home() / "inputs").rglob("RosettaUpdateAuto.pkg"))
    if not packages:
        raise b.Failed("RosettaUpdateAuto.pkg fehlt noch, der Schritt driver lädt es")
    os.environ.update(p.environment())
    sys.path.insert(0, str(p.PECTIN / "tools/rosetta"))
    import adapt
    with adapt.unpacked(packages[0]) as usr:
        shutil.copy(usr / adapt.AOT, box / "libRosettaAot.dylib")
    work = p.translator(box / "libRosettaAot.dylib", box, p.home() / "compare.log")
    if not work:
        sys.exit(1)
    name = "dyld_shared_cache_x86_64" + (f".{number:02}" if number else "")
    b.tool("get", f"{folder}/{name}", box / name)
    b.tool("get", f"{folder}/aot_shared_cache.{number}", box / "apple")
    b.say(f"Übersetze {name} mit Apples unverändertem Übersetzer in QEMU, zum Vergleich mit Apples Datei")
    if not work(box / name, box / "ours"):
        sys.exit(1)
    print("\n".join(line for line in (p.home() / "compare.log").read_text(errors="replace").splitlines() if re.match("machorun:", line)))
    ours, apple = (box / "ours").open("rb"), (box / "apple").open("rb")
    print("Kopf hier ", ours.read(0xC0).hex())
    print("Kopf Apple", apple.read(0xC0).hex())
    at = blocks = different = 0
    first = []
    ours.seek(0)
    apple.seek(0)
    while (one := ours.read(4096)) + (two := apple.read(4096)):
        if one != two:
            different += 1
            if len(first) < 5:
                at_byte = next((i for i, (x, y) in enumerate(zip(one, two)) if x != y), min(len(one), len(two)))
                first.append(f"{at + at_byte:#x}: {one[at_byte & ~15:][:32].hex()} / {two[at_byte & ~15:][:32].hex()}")
        at += 4096
        blocks += 1
    sizes = (box / "ours").stat().st_size, (box / "apple").stat().st_size
    if not different:
        b.say(f"IDENTISCH mit Apples Datei, alle {sizes[0]} Byte")
    else:
        print("Größe", *sizes)
        print("\n".join(first))
        b.say(f"{different} von {blocks} Blöcken sind anders")
except b.Failed as error:
    sys.exit(f"FEHLER: {error}")
finally:
    shutil.rmtree(box, ignore_errors=True)
