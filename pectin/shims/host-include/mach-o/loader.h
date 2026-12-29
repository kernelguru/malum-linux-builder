/* The few Mach-O types graphics/metal/packaging/slice.hpp needs. It runs on Linux during the build, where Apple's own
   header doesn't compile. Layouts from Apple's documented Mach-O file format. */
#pragma once
#include <stdint.h>
typedef int32_t cpu_type_t;
typedef int32_t cpu_subtype_t;
#define MH_MAGIC_64 0xfeedfacfu
#define MH_BUNDLE 0x8u
#define CPU_TYPE_ARM64 ((cpu_type_t)0x0100000c)
#define CPU_SUBTYPE_ARM64_ALL ((cpu_subtype_t)0)
#define CPU_SUBTYPE_ARM64E ((cpu_subtype_t)2)
#define CPU_SUBTYPE_PTRAUTH_ABI ((cpu_subtype_t)0x80000000)
#define LC_SEGMENT_64 0x19u
#define LC_DYLD_CHAINED_FIXUPS 0x80000034u
struct mach_header_64 {
    uint32_t magic; cpu_type_t cputype; cpu_subtype_t cpusubtype;
    uint32_t filetype, ncmds, sizeofcmds, flags, reserved;
};
struct load_command { uint32_t cmd, cmdsize; };
struct segment_command_64 {
    uint32_t cmd, cmdsize; char segname[16];
    uint64_t vmaddr, vmsize, fileoff, filesize;
    int32_t maxprot, initprot; uint32_t nsects, flags;
};
struct linkedit_data_command { uint32_t cmd, cmdsize, dataoff, datasize; };
