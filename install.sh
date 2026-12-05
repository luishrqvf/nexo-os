#!/usr/bin/env bash
# Instalador do Nexo OS para Debian 12+/Ubuntu 22.04+
#   sudo ./install.sh                 -> instala o serviço (acesse http://127.0.0.1:7070)
#   sudo ./install.sh --ollama        -> também instala o Ollama e um modelo local
#   sudo ./install.sh --kiosk         -> o computador liga direto no Nexo (sem desktop tradicional)
set -euo pipefail

KIOSK=0; OLLAMA=0; MODEL="qwen2.5:7b"
for a in "$@"; do case "$a" in
  --kiosk) KIOSK=1;; --ollama) OLLAMA=1;; --model=*) MODEL="${a#*=}";;
  *) echo "opção desconhecida: $a"; exit 1;; esac; done

[ "$(id -u)" = 0 ] || { echo "Rode com sudo."; exit 1; }
U="${SUDO_USER:-}"; [ -n "$U" ] && [ "$U" != root ] || { echo "Rode com sudo a partir do seu usuário normal."; exit 1; }
H="$(getent passwd "$U" | cut -d: -f6)"
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST=/opt/nexo

echo "==> Pacotes do sistema"
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip bubblewrap xdg-utils curl openssl xdotool scrot imagemagick >/dev/null

echo "==> Copiando Nexo para $DEST"
rm -rf "$DEST/nexo"; mkdir -p "$DEST"
cp -r "$SRC/nexo" "$SRC/requirements.txt" "$DEST/"
python3 -m venv "$DEST/venv"
"$DEST/venv/bin/pip" install -q --upgrade pip
"$DEST/venv/bin/pip" install -q -r "$DEST/requirements.txt"
"$DEST/venv/bin/pip" install -q faster-whisper || echo "Aviso: voz indisponível (faster-whisper não instalou)"

cat > /usr/local/bin/nexo <<CMD
#!/bin/sh
cd $DEST && exec $DEST/venv/bin/python -m nexo.cli "\$@"
CMD
chmod +x /usr/local/bin/nexo

echo "==> Serviço systemd (roda como $U)"
cat > /etc/systemd/system/nexo.service <<UNIT
[Unit]
Description=Nexo OS - nucleo de agentes
After=network-online.target
Wants=network-online.target

[Service]
User=$U
Environment=HOME=$H
WorkingDirectory=$DEST
ExecStart=$DEST/venv/bin/python -m nexo
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now nexo.service

if [ "$OLLAMA" = 1 ]; then
  echo "==> Ollama + modelo $MODEL (pode demorar)"
  command -v ollama >/dev/null || curl -fsSL https://ollama.com/install.sh | sh
  systemctl enable --now ollama || true
  sleep 3; ollama pull "$MODEL"
  cd "$DEST" && sudo -u "$U" HOME="$H" "$DEST/venv/bin/python" - <<PY
from nexo.config import Settings
Settings().update({"llm": {"provider": "openai", "base_url": "http://localhost:11434/v1", "model": "$MODEL"}})
PY
  systemctl restart nexo
fi

if [ "$KIOSK" = 1 ]; then
  echo "==> Modo sistema: login automático direto no Nexo"
  apt-get install -y -qq cage >/dev/null
  apt-get install -y -qq chromium >/dev/null 2>&1 || apt-get install -y -qq chromium-browser >/dev/null
  BROWSER="$(command -v chromium || command -v chromium-browser)"
  mkdir -p /etc/systemd/system/getty@tty1.service.d
  cat > /etc/systemd/system/getty@tty1.service.d/autologin.conf <<GETTY
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin $U --noclear %I \$TERM
GETTY
  cat > /usr/local/bin/nexo-session <<SESS
#!/bin/sh
# Espera o núcleo subir e abre a interface em tela cheia
for i in \$(seq 1 60); do curl -fs http://127.0.0.1:7070/api/settings >/dev/null && break; sleep 1; done
exec cage -s -- $BROWSER --kiosk --app=http://127.0.0.1:7070 --noerrdialogs --disable-infobars \
  --no-first-run --disable-session-crashed-bubble --user-data-dir=$H/.nexo/browser
SESS
  chmod +x /usr/local/bin/nexo-session
  PROFILE="$H/.bash_profile"
  grep -q nexo-session "$PROFILE" 2>/dev/null || cat >> "$PROFILE" <<'PROF'

# Nexo OS: no tty1, abre a interface do sistema (Ctrl+Alt+F2 = terminal de emergência)
if [ "$(tty)" = /dev/tty1 ] && [ -z "$WAYLAND_DISPLAY" ]; then exec /usr/local/bin/nexo-session; fi
PROF
  chown "$U:$U" "$PROFILE"
  usermod -aG video,input,render "$U" 2>/dev/null || true
  echo "   Reinicie o computador para entrar direto no Nexo."
fi

echo
echo "Pronto. Interface: http://127.0.0.1:7070   |   Terminal: nexo \"o que fazer\""
echo "Configure o provedor de IA em Configurações (Ollama local, OpenAI-compatível ou Anthropic)."
