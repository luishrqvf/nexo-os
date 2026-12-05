#!/usr/bin/env bash
# Gera a ISO do Nexo OS.
#   sudo ./iso/build-iso.sh      (em qualquer Linux com Docker; ~30-60 min e ~15 GB livres)
# Resultado: dist/nexo-os-AAAAMMDD-amd64.iso
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ISO="$ROOT/iso"

inner() {
  cd "$ISO"
  lb clean --purge || true
  lb config
  lb build
  mkdir -p "$ROOT/dist"
  f="$(ls -1 "$ISO"/*.iso | head -1)"
  out="$ROOT/dist/nexo-os-$(date +%Y%m%d)-amd64.iso"
  mv "$f" "$out"
  (cd "$ROOT/dist" && sha256sum "$(basename "$out")" > "$(basename "$out").sha256")
  echo "ISO pronta: $out ($(du -h "$out" | cut -f1))"
}

if [ "${1:-}" = "--inside" ]; then inner; exit 0; fi
[ "$(id -u)" = 0 ] || { echo "Rode com sudo."; exit 1; }

echo "==> Copiando o Nexo para dentro da imagem"
DEST="$ISO/config/includes.chroot/opt/nexo"
rm -rf "$DEST"; mkdir -p "$DEST"
cp -r "$ROOT/nexo" "$ROOT/requirements.txt" "$DEST/"
find "$DEST" -name __pycache__ -prune -exec rm -rf {} +

if command -v lb >/dev/null 2>&1 && grep -qi '^ID=debian' /etc/os-release; then
  echo "==> live-build local"
  inner
else
  command -v docker >/dev/null || { echo "Precisa de Docker (ou de um Debian com live-build)."; exit 1; }
  echo "==> Gerando dentro de um contêiner Debian 13"
  docker run --rm --privileged -v "$ROOT":/work debian:trixie bash -c '
    set -e
    apt-get update -qq
    apt-get install -y -qq live-build debootstrap ca-certificates xorriso squashfs-tools >/dev/null
    bash /work/iso/build-iso.sh --inside'
fi
