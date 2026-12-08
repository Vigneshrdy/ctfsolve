# Challenge sandbox. Base pinned by digest for reproducible benchmarks; packages listed explicitly.
# Build:  docker build -t ctfsolve-sandbox:kali-2026.1 sandbox/
# Record: docker run --rm ctfsolve-sandbox:kali-2026.1 dpkg-query -W > sandbox/packages.lock.txt
FROM kalilinux/kali-rolling@sha256:007d88a0c53beea522372fcb259cf07e2134e1fbeb10ac5dcfdaf2b56a3ee8cd

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      python3 \
      xxd \
      openssl \
      file \
      binutils \
      bsdextrautils \
      unzip \
 && rm -rf /var/lib/apt/lists/*

# The framework runs the container with --user <host uid:gid>; no HOME writes are needed.
WORKDIR /challenge
