# syntax=docker/dockerfile:1
FROM rust:1-trixie AS tool
WORKDIR /src
COPY apfs-tool/ .
RUN ./fetch-apfs.sh && cargo build --release --locked
RUN git clone -q https://github.com/linux-apfs/apfsprogs /apfsprogs \
 && git -C /apfsprogs checkout -q b9c4cb404f88ffab6c4f260bbab29a8fb4784907 \
 && make -s -C /apfsprogs/apfsck

FROM debian:trixie-slim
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
COPY builder.py entrypoint.sh /app/
ENV MALUM_DIR=/opt/malum DATA_DIR=/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
VOLUME /data
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["all"]
