"""What machorun still has to know about Apple's translator. Reads only, prints to standard output:

    docker compose -f docker-compose.pectin.yml run --rm --entrypoint python3 builder /app/pectin/aot/probe.py > probe.txt
"""
import re
import struct
import subprocess
import sys

sys.path.insert(0, "/app")
import builder as b  # noqa: E402
import pectin_target as p  # noqa: E402

HELPER = "/tmp/oahd-helper"
KERNEL = "_fcntl|___fcntl|___sandbox_ms|_sysctlbyname|_mach_vm_remap|_abort_with_payload"


def show(title: str, lines: list, keep: set) -> None:
    print(f"===== {title}")
    last = -1
    for i in sorted(i for i in keep if 0 <= i < len(lines)):
        if i != last + 1:
            print("...")
        print(lines[i])
        last = i


def around(lines: list, pattern: str, before: int, after: int) -> set:
    return {j for i, line in enumerate(lines) if re.search(pattern, line) for j in range(i - before, i + after)}


b.tool("get", f"{b.source(b.OS)}:system:/usr/libexec/rosetta/oahd-helper", HELPER)
library = p.output() / p.AOT
run = [p.qemu(), "-cpu", "max", p.MACHORUN, *(["--lib", f"/{p.AOT}={library}"] if library.is_file() else []), "--imports", HELPER]
print("===== imports", "with the library" if library.is_file() else "of the helper alone", flush=True)
print("\n".join(line for line in subprocess.run(run, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout.splitlines()
                if not line.startswith("ok")))

code = subprocess.check_output([p.LLVM / "bin/llvm-objdump", "--macho", "-d", "--no-show-raw-insn", HELPER], text=True).splitlines()
call = next((i for i, line in enumerate(code) if "stub for: _dyld_shared_subcache_get_info4Rosetta" in line), None)
if call is not None:
    show("after the call", code, set(range(call, call + 620)))
show("offset 0x88", code, around(code, r"\[x(?!29)\d+, #0x(80|88)\]", 10, 8))
show("calls into the kernel", code, around(code, f"stub for: ({KERNEL})$", 24, 14))

folder = f"{b.source(p.ROSETTA_IMAGE)}:first:/{p.DYLD}"
for name in sorted(subprocess.check_output([b.APFS, "ls", folder], text=True).split()):
    if name.endswith((".atlas", ".map")):
        continue
    head = subprocess.check_output([b.APFS, "cat", f"{folder}/{name}", "0", "65536"])
    print(f"===== {name} {head[:16]!r}")
    print(head[:0x240].hex())
    if name.startswith("dyld"):
        offset, count = struct.unpack_from("<II", head, 16)
        for i in range(count):
            print("mapping", *(hex(v) for v in struct.unpack_from("<QQQII", head, offset + 32 * i)))
        images, count = struct.unpack_from("<II", head, 0x1C0)
        listed = subprocess.check_output([b.APFS, "cat", f"{folder}/{name}", str(images), str(32 * count)])
        addresses = [struct.unpack_from("<Q", listed, i)[0] for i in range(0, len(listed) - 31, 32)]
        print("images", hex(images), count, *(hex(v) for v in addresses[:3] + addresses[-2:]))
