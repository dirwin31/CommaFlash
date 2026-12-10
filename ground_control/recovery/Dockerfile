FROM ubuntu:24.04

RUN apt-get update && apt-get install -y --no-install-recommends \
      binutils busybox-static ca-certificates cpio e2fsprogs gcc git libc6-dev \
      libdrm-dev libfreetype-dev openssl pkg-config python3 util-linux wpasupplicant \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /workspace
