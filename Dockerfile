# syntax=docker/dockerfile:1
FROM rust:1-trixie AS tool
WORKDIR /src
COPY apfs-tool/ .
RUN ./fetch-apfs.sh && cargo build --release --locked
RUN git clone -q https://github.com/linux-apfs/apfsprogs /apfsprogs \
 && git -C /apfsprogs checkout -q b9c4cb404f88ffab6c4f260bbab29a8fb4784907 \
 && make -s -C /apfsprogs/apfsck

FROM debian:trixie-slim AS malum
# The toolchain is the one ProjectMalum's malum-xlate/README.md lists for Linux.
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-cryptography liblzfse1 openssl curl ca-certificates tzdata git pigz \
      gcc-aarch64-linux-gnu binutils-aarch64-linux-gnu clang lld llvm libc6-dev-arm64-cross \
 && rm -rf /var/lib/apt/lists/*
# Pinned: the builder uses Malum's internals, so a newer Malum has to be tried first.
ARG MALUM_COMMIT=9e7ee669cf7396244d7f8dba8023988901025196
RUN git init -q /opt/malum && cd /opt/malum \
 && git fetch -q --depth 1 https://github.com/Cam396/ProjectMalum "$MALUM_COMMIT" && git checkout -q FETCH_HEAD
COPY --from=tool /src/target/release/apfs-tool /apfsprogs/apfsck/apfsck /usr/local/bin/
COPY builder.py pectin_target.py entrypoint.sh /app/
ENV MALUM_DIR=/opt/malum DATA_DIR=/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
VOLUME /data
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["all"]

# --- Pectin: docker compose -f docker-compose.pectin.yml build ---
FROM debian:trixie-slim AS llvm
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates xz-utils && rm -rf /var/lib/apt/lists/*
# The version Pectin builds with. The full release has 9 GB, this keeps what the build calls.
RUN curl -fsSL -o /llvm.txz https://github.com/llvm/llvm-project/releases/download/llvmorg-23.1.7/LLVM-23.1.7-Linux-X64.tar.xz \
 && echo "18d3b71c62d87d2593e10fb8043b2c7484f3467fd2628c0055ff4629bfe48d78  /llvm.txz" | sha256sum -c \
 && mkdir /opt/llvm && tar -xJf /llvm.txz -C /opt/llvm --strip-components 1 --wildcards '*/lib/clang/*' \
      '*/bin/clang' '*/bin/clang++' '*/bin/clang-23' '*/bin/lld' '*/bin/ld.lld' '*/bin/ld64.lld' '*/bin/llvm-tblgen' \
      '*/bin/llvm-ar' '*/bin/llvm-ranlib' '*/bin/llvm-nm' '*/bin/llvm-lipo' '*/bin/llvm-objcopy' '*/bin/llvm-otool' \
      '*/bin/llvm-objdump' '*/bin/llvm-strip' '*/bin/llvm-install-name-tool' '*/bin/llvm-config' && rm /llvm.txz
RUN curl -fsSL -o /rcs.tgz "https://github.com/indygreg/apple-platform-rs/releases/download/apple-codesign%2F0.29.0/apple-codesign-0.29.0-x86_64-unknown-linux-musl.tar.gz" \
 && echo "dbe85cedd8ee4217b64e9a0e4c2aef92ab8bcaaa41f20bde99781ff02e600002  /rcs.tgz" | sha256sum -c \
 && tar -xzf /rcs.tgz -C /usr/local/bin --strip-components 1 --wildcards '*/rcodesign'

FROM malum AS pectin
RUN apt-get update && apt-get install -y --no-install-recommends \
      make ninja-build cmake meson bison flex device-tree-compiler patch xz-utils g++ libexpat1-dev zlib1g-dev \
      python3-pip mtools file qemu-user \
 && rm -rf /var/lib/apt/lists/*
COPY --from=llvm /opt/llvm /opt/llvm
COPY --from=llvm /usr/local/bin/rcodesign /usr/local/bin/
ARG PECTIN_COMMIT=3fe0705be7b96dc822ed074476ec808b1b0c9222
COPY pectin/ /app/pectin/
RUN git init -q /opt/pectin && cd /opt/pectin \
 && git fetch -q --depth 1 https://github.com/Cosmo/pectin "$PECTIN_COMMIT" && git checkout -q FETCH_HEAD \
 && git apply /app/pectin/pectin-linux.patch && ln -s /app/pectin/shims/codesign /usr/bin/codesign
# Runs Apple's Rosetta translator, a macOS program for ARM, in QEMU.
RUN aarch64-linux-gnu-gcc -O2 -static -pthread -o /usr/local/bin/machorun /app/pectin/aot/machorun.c /app/pectin/aot/darwin.c -lm
ENV PECTIN_DIR=/opt/pectin PECTIN_LLVM=/opt/llvm BUILDER_TARGET=pectin

# Without --target, docker builds the last stage: Malum, as before.
FROM malum
