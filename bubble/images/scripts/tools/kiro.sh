#!/bin/bash
set -euo pipefail

# Install the pinned native Kiro CLI bundle. Version and checksums are injected
# from pins.json; never execute Kiro's moving installer during an image build.
ARCH=$(dpkg --print-architecture)
case "$ARCH" in
    amd64)
        KIRO_ARCHIVE="kirocli-x86_64-linux.tar.gz"
        KIRO_SHA256="$KIRO_CLI_SHA256_X64"
        ;;
    arm64)
        # Kiro's GNU arm64 build requires glibc 2.39. The official musl artifact
        # is portable across Bubble's supported Debian/Ubuntu base images.
        KIRO_ARCHIVE="kirocli-aarch64-linux-musl.tar.gz"
        KIRO_SHA256="$KIRO_CLI_SHA256_ARM64"
        ;;
    *)
        echo "Unsupported architecture: $ARCH" >&2
        exit 1
        ;;
esac

KIRO_URL="https://prod.download.cli.kiro.dev/stable/${KIRO_CLI_VERSION}/${KIRO_ARCHIVE}"
KIRO_TMP=$(mktemp -d)
curl -fsSL "$KIRO_URL" -o "$KIRO_TMP/kiro-cli.tar.gz"
echo "${KIRO_SHA256}  $KIRO_TMP/kiro-cli.tar.gz" | sha256sum -c -
tar -xzf "$KIRO_TMP/kiro-cli.tar.gz" -C "$KIRO_TMP"
install -m 0755 "$KIRO_TMP/kirocli/bin/kiro-cli" /usr/local/bin/kiro-cli
# Kiro 2.x ships separate chat and terminal helpers; 3.x folds them into kiro-cli.
for helper in kiro-cli-chat kiro-cli-term; do
    if [ -f "$KIRO_TMP/kirocli/bin/$helper" ]; then
        install -m 0755 "$KIRO_TMP/kirocli/bin/$helper" "/usr/local/bin/$helper"
    fi
done
rm -rf "$KIRO_TMP"

echo "Kiro CLI installed: $(kiro-cli --version 2>/dev/null || echo 'unknown version')"
