#!/bin/bash
# =====================================================================
#  Wii FlashCade - instalador para un servidor Linux (Ubuntu/Debian)
#  Sirve para Oracle Cloud (Always Free), Google Cloud, Clouding.io o cualquier VPS.
#
#  Uso (dentro del servidor, por SSH):
#     curl -sL https://raw.githubusercontent.com/USUARIO/REPO/main/instalar_servidor.sh | sudo bash
#  o, si ya bajaste el archivo:
#     sudo bash instalar_servidor.sh
#
#  Para actualizar después de hacer cambios en GitHub:
#     sudo bash /opt/wiiflashcade/instalar_servidor.sh
# =====================================================================
set -e

REPO="${REPO:-https://github.com/tabletaselfix28-cell/Wii-FlashCade.git}"
RAMA="${RAMA:-main}"
DESTINO="/opt/wiiflashcade"
PUERTO="${PUERTO:-80}"          # 80 = la Wii entra solo con http://IP (sin HTTPS)
USUARIO="wiiflashcade"

if [ "$(id -u)" -ne 0 ]; then
  echo "Ejecuta este script con sudo."; exit 1
fi

echo "== Instalando programas necesarios =="
apt-get update -qq
apt-get install -y -qq git python3 python3-pil > /dev/null

echo "== Descargando / actualizando el proyecto desde GitHub =="
if [ -d "$DESTINO/.git" ]; then
  git -C "$DESTINO" fetch -q origin "$RAMA"
  git -C "$DESTINO" reset -q --hard "origin/$RAMA"
else
  rm -rf "$DESTINO"
  git clone -q -b "$RAMA" "$REPO" "$DESTINO"
fi

# servidor.py puede estar en la raíz del repo o dentro de una carpeta
SERVIDOR=$(find "$DESTINO" -maxdepth 3 -name servidor.py -not -path "*/.git/*" | head -n 1)
if [ -z "$SERVIDOR" ]; then
  echo "No encontré servidor.py en el repositorio."; exit 1
fi
CARPETA=$(dirname "$SERVIDOR")
[ -f "$CARPETA/instalar_servidor.sh" ] && cp -f "$CARPETA/instalar_servidor.sh" "$DESTINO/instalar_servidor.sh" 2>/dev/null || true

echo "== Creando usuario del servicio =="
id "$USUARIO" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "$USUARIO"
mkdir -p "$CARPETA/cache"
chown -R "$USUARIO":"$USUARIO" "$CARPETA/cache"

echo "== Configurando el servicio (arranca solo al prender el servidor) =="
cat > /etc/systemd/system/wiiflashcade.service <<EOF
[Unit]
Description=Wii FlashCade
After=network-online.target
Wants=network-online.target

[Service]
User=$USUARIO
WorkingDirectory=$CARPETA
Environment=PORT=$PUERTO
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 $SERVIDOR
Restart=always
RestartSec=5
AmbientCapabilities=CAP_NET_BIND_SERVICE

[Install]
WantedBy=multi-user.target
EOF

# Oracle Cloud (y otros) traen el firewall interno cerrado: abrir el puerto
if command -v iptables >/dev/null 2>&1 && iptables -S INPUT 2>/dev/null | grep -q -- "-j REJECT"; then
  if ! iptables -C INPUT -p tcp --dport "$PUERTO" -j ACCEPT 2>/dev/null; then
    echo "== Abriendo el puerto $PUERTO en el firewall interno =="
    iptables -I INPUT 1 -p tcp --dport "$PUERTO" -j ACCEPT
    command -v netfilter-persistent >/dev/null 2>&1 && netfilter-persistent save >/dev/null 2>&1 || true
  fi
fi

systemctl daemon-reload
systemctl enable -q wiiflashcade
systemctl restart wiiflashcade
sleep 3

IP=$(curl -s -m 5 https://api.ipify.org || hostname -I | awk '{print $1}')
echo ""
echo "=========================================================="
if systemctl is-active -q wiiflashcade; then
  echo "  LISTO. Wii FlashCade está funcionando."
else
  echo "  El servicio no arrancó. Revisa con:  journalctl -u wiiflashcade -n 50"
fi
if [ "$PUERTO" = "80" ]; then
  echo "  En la Wii abre:   http://$IP"
else
  echo "  En la Wii abre:   http://$IP:$PUERTO"
fi
echo "  Ver mensajes:     journalctl -u wiiflashcade -f"
echo "  Actualizar:       sudo bash $DESTINO/instalar_servidor.sh"
echo "=========================================================="
