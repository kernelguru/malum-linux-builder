#!/bin/bash
# Samba mit einfacher Weboberfläche (floibach/samba-admin-ui) auf Port 80, mit Passwortabfrage davor.
#
#   sudo bash samba/setup.sh              einrichten, starten oder aktualisieren
#   sudo bash samba/setup.sh password     neues Passwort für die Weboberfläche
#   sudo bash samba/setup.sh stop         anhalten, alle Einstellungen bleiben erhalten
#
# Einstellbar über Umgebungsvariablen:
#   SAMBA_DIR   Konfiguration und Datenbanken       (/opt/samba-gui)
#   SHARE_DIR   Ordner für eigene Freigaben         (/srv/samba)
#   WEB_PORT    Port der Weboberfläche              (80)
#   GUI_PASSWORD  Passwort ohne Rückfrage, für automatische Einrichtung
set -euo pipefail

SAMBA_DIR="${SAMBA_DIR:-/opt/samba-gui}"
SHARE_DIR="${SHARE_DIR:-/srv/samba}"
WEB_PORT="${WEB_PORT:-80}"
IMAGE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/data/out"

die() { echo "Fehler: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "bitte als root starten (sudo)"
docker compose version >/dev/null 2>&1 || die "docker compose fehlt"
case "$WEB_PORT" in ''|*[!0-9]*) die "WEB_PORT muss eine Zahl sein" ;; esac

action="${1:-start}"
if [ "$action" = stop ]; then
  cd "$SAMBA_DIR" && docker compose down
  exit
fi
[ "$action" = start ] || [ "$action" = password ] || die "unbekannter Befehl: $action"

mkdir -p "$SAMBA_DIR"/{samba,samba-lib,data,log} "$IMAGE_DIR"
chmod 700 "$SAMBA_DIR"
if [ ! -d "$SHARE_DIR" ]; then
  mkdir -p "$SHARE_DIR"
  chmod 0777 "$SHARE_DIR"   # Samba-Benutzer gibt es nur im Container; Zugriff regelt Samba
fi

# The UI has no login of its own, so only Caddy is published and asks for one.
if [ "$action" = password ] || [ ! -s "$SAMBA_DIR/Caddyfile" ]; then
  password="${GUI_PASSWORD:-}"
  if [ -z "$password" ]; then
    read -rsp "Passwort für die Weboberfläche (Benutzer admin): " password; echo
    read -rsp "Noch einmal: " again; echo
    [ "$password" = "$again" ] || die "die Passwörter sind verschieden"
  fi
  [ "${#password}" -ge 8 ] || die "mindestens 8 Zeichen"
  hash="$(printf '%s\n' "$password" | docker run --rm -i caddy:2-alpine caddy hash-password)"
  case "$hash" in '$2'*) ;; *) die "Passwort konnte nicht verarbeitet werden" ;; esac
  (umask 077; cat > "$SAMBA_DIR/Caddyfile" <<EOF
:80 {
	basic_auth {
		admin $hash
	}
	reverse_proxy samba:8080
}
EOF
  )
fi

# The UI keeps its own shares in shares.d; what is in this file it leaves alone.
if [ ! -f "$SAMBA_DIR/samba/smb.conf" ]; then
  cat > "$SAMBA_DIR/samba/smb.conf" <<'EOF'
[global]
  workgroup = WORKGROUP
  server role = standalone server
  map to guest = never
  log file = /var/log/samba/log.%m
  max log size = 1000
  smb ports = 445
  disable netbios = yes
  server min protocol = SMB2
  load printers = no
  include = /etc/samba/shares.d/ui/shares.conf

# Das fertige Pi-Image, nur lesbar und nur mit Anmeldung. Die Dateien gehören root, daher force user.
[pi-image]
  path = /pi-image
  read only = yes
  guest ok = no
  force user = root
EOF
fi

cat > "$SAMBA_DIR/docker-compose.yml" <<EOF
name: samba-gui
services:
  samba:
    image: floibach/samba-admin-ui:latest
    container_name: samba-gui
    restart: unless-stopped
    environment:
      TZ: Europe/Berlin
    ports:
      - "445:445"
    volumes:
      - ./samba:/etc/samba
      - ./samba-lib:/var/lib/samba
      - ./data:/data
      - ./log:/var/log/samba
      - "$SHARE_DIR:/shares"
      - "$IMAGE_DIR:/pi-image:ro"
  login:
    image: caddy:2-alpine
    container_name: samba-gui-login
    restart: unless-stopped
    depends_on: [samba]
    ports:
      - "$WEB_PORT:80"
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
EOF

cd "$SAMBA_DIR"
docker compose pull -q
docker compose up -d --remove-orphans || die "Start fehlgeschlagen. Ist Port $WEB_PORT oder 445 schon belegt? Prüfen: ss -tlnp"
[ "$action" = password ] && docker compose restart login

for _ in $(seq 30); do
  code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$WEB_PORT/" || true)"
  [ "$code" = 401 ] && break
  sleep 1
done
[ "$code" = 401 ] || die "die Weboberfläche antwortet nicht wie erwartet (Code $code): docker compose -f $SAMBA_DIR/docker-compose.yml logs"

ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
port=""; [ "$WEB_PORT" = 80 ] || port=":$WEB_PORT"
cat <<EOF

Läuft.
  Weboberfläche:  http://${ip:-IP-DES-SERVERS}$port   (Benutzer admin)
  1. Unter Users einen Samba-Benutzer anlegen.
  2. In Windows öffnen:  \\\\${ip:-IP-DES-SERVERS}\\pi-image
  Eigene Freigaben legst du unter Shares an, der Pfad beginnt mit /shares (hier $SHARE_DIR).
EOF
