#!/bin/bash
# CI only: set up, log in, make a user, fetch a file over SMB.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
export SAMBA_DIR=/tmp/samba-gui SHARE_DIR=/tmp/samba-share GUI_PASSWORD='Test $1 "passwort"'
mkdir -p "$here/../data/out"; echo inhalt > "$here/../data/out/probe.txt"; chmod 600 "$here/../data/out/probe.txt"
bash "$here/setup.sh"
code() { curl -s -o /dev/null -w '%{http_code}' "$@"; }
[ "$(code http://127.0.0.1/users)" = 401 ]
[ "$(code -u admin:falsch http://127.0.0.1/users)" = 401 ]
[ "$(code -u "admin:$GUI_PASSWORD" http://127.0.0.1/users)" = 200 ]
! docker port samba-gui | grep 8080
curl -s -o /dev/null -u "admin:$GUI_PASSWORD" --data-urlencode name=marc --data-urlencode password=smb-geheim --data-urlencode confirm_password=smb-geheim http://127.0.0.1/users/create
smb() { docker exec samba-gui smbclient "$@"; }
smb //127.0.0.1/pi-image -U 'marc%smb-geheim' -c 'get probe.txt /tmp/probe.txt'
[ "$(docker exec samba-gui cat /tmp/probe.txt)" = inhalt ]
if smb //127.0.0.1/pi-image -N -c ls; then echo "Zugriff ohne Anmeldung"; exit 1; fi
if smb //127.0.0.1/pi-image -U 'marc%smb-geheim' -c 'put /etc/hostname x'; then echo "beschreibbar"; exit 1; fi
curl -s -o /dev/null -u "admin:$GUI_PASSWORD" --data-urlencode name=daten --data-urlencode path=/shares --data-urlencode browseable=on http://127.0.0.1/shares/create
sleep 2
smb //127.0.0.1/daten -U 'marc%smb-geheim' -c 'put /etc/hostname y; ls'
bash "$here/setup.sh"   # a second run keeps everything
smb //127.0.0.1/pi-image -U 'marc%smb-geheim' -c ls
bash "$here/setup.sh" stop
echo "Samba-Test bestanden"
