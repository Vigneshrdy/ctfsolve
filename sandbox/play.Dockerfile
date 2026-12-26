# Toolbox for live play: solver containers and their TCP forwarders. No scanners or brute-force network tools.
# Build: docker build -t ctfsolve-play:2 -f sandbox/play.Dockerfile sandbox/
FROM kalilinux/kali-rolling@sha256:007d88a0c53beea522372fcb259cf07e2134e1fbeb10ac5dcfdaf2b56a3ee8cd

# libc6-i386 runs 32-bit challenge binaries.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      python3 python3-pip python3-pwntools python3-z3 python3-sympy python3-gmpy2 python3-requests \
      python3-scapy python3-pil python3-numpy \
      file binutils xxd bsdextrautils procps libimage-exiftool-perl binwalk checksec \
      steghide stegseek foremost sleuthkit tshark john ruby \
      gdb radare2 ltrace strace gcc libc6-dev libc6-i386 make upx-ucl \
      unzip zip 7zip xz-utils bzip2 qpdf poppler-utils tesseract-ocr ffmpeg sox \
      openssl curl ncat netcat-openbsd socat jq ripgrep nodejs php-cli \
      default-jre-headless jadx apktool \
 && rm -rf /var/lib/apt/lists/*

# Debian's pycryptodome installs as Cryptodome; challenge scripts import Crypto. zsteg is only a gem.
RUN pip install --no-cache-dir --break-system-packages pycryptodome==3.23.0 \
 && gem install --no-document zsteg -v 0.2.13

# Solvers in recorded runs kept asking for these. libzbar0 is what pyzbar loads.
RUN pip install --no-cache-dir --break-system-packages --no-deps opencv-python-headless==5.1.0.95 scipy==1.18.1 \
      websocket-client==1.9.2 pyzbar==0.1.9 pytesseract==0.3.13 ecdsa==0.19.2 qrcode==8.3.1 packaging==26.3 \
 && apt-get update && apt-get install -y --no-install-recommends libzbar0 && rm -rf /var/lib/apt/lists/* \
 && python3 -c "import cv2, scipy.signal, websocket, pytesseract, ecdsa, qrcode, pyzbar.pyzbar, PIL"

# The framework runs containers with --user <host uid:gid> on a read-only root; only /tmp and /work are writable.
ENV HOME=/tmp PWNLIB_NOTERM=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /work
