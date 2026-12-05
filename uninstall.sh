#!/usr/bin/env bash
# Remove o serviço e o modo quiosque. Seus dados em ~/.nexo são mantidos.
set -e
[ "$(id -u)" = 0 ] || { echo "Rode com sudo."; exit 1; }
systemctl disable --now nexo.service 2>/dev/null || true
rm -f /etc/systemd/system/nexo.service /usr/local/bin/nexo /usr/local/bin/nexo-session
rm -rf /etc/systemd/system/getty@tty1.service.d/autologin.conf /opt/nexo
U="${SUDO_USER:-}"; [ -n "$U" ] && sed -i '/Nexo OS: no tty1/,/nexo-session; fi/d' "$(getent passwd "$U" | cut -d: -f6)/.bash_profile" 2>/dev/null || true
systemctl daemon-reload
echo "Nexo removido. Dados preservados em ~/.nexo"
