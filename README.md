# malum-linux-builder

Baut unter Linux ein Image mit macOS 27.2.1 (26B131) für den Raspberry Pi 5 (8 GB), ohne Mac und ohne VM.
Download, Kernel und Boot-Partition kommen von [ProjectMalum](https://github.com/Cam396/ProjectMalum). Dieses
Repo ersetzt die Teile, für die Malum einen Mac braucht: Apples Programm `aea` und die APFS-Arbeit mit `diskutil`.

> **Stand: Experiment.** Das Image enthält Benutzerkonto, Grafiktreiber und Malums Anpassungen und wird vollständig
> geprüft. Gebootet hat davon noch kein Pi.

## Voraussetzungen

- Docker auf x86-64. Es wird nichts gemountet, daher sollte ein unprivilegierter LXC genügen.
- rund 100 GB frei
- Internetzugang zu Apple, GitHub und Raspberry Pis Firmware-Repos

## Benutzen

```bash
git clone https://github.com/kernelguru/malum-linux-builder /opt/malum-linux-builder
cd /opt/malum-linux-builder
docker compose pull || docker compose build
docker compose run --rm builder selftest   # wenige Sekunden, ohne Apple-Dateien
docker compose run --rm builder account    # Passwort festlegen (Benutzer marc, anders mit --user NAME)
docker compose up -d                       # alles, im Hintergrund
docker compose logs -f                     # zuschauen, Strg+C beendet nur die Anzeige
```

Abbrechen ist jederzeit möglich (`docker compose stop`). `docker compose up -d` macht beim letzten fertigen Schritt
weiter, der Download setzt an der abgebrochenen Stelle fort.

| Schritt | Was passiert |
|---|---|
| `check` | Werkzeuge und freier Speicherplatz |
| `download` | macOS von Apple laden (25,6 GB) und Prüfsumme vergleichen |
| `decrypt` | System- und Cryptex-Images entschlüsseln und prüfen |
| `convert` | in Rohimages umwandeln |
| `kernel` | Kernel für den Pi bauen, Boot-Dateien zusammenstellen |
| `image` | Partitionen und Volumes anlegen, macOS hineinkopieren |
| `verify` | jede kopierte Datei mit Apples Original vergleichen |
| `setup` | Konto, Grafiktreiber, Einstellungen; ergibt `data/out/malum.img` |
| `pack` | `data/out/malum.img.gz` für Raspberry Pi Imager oder balenaEtcher |

Zusätzlich: `account` legt das Konto fest, `apfsck` prüft das fertige Image mit einem unabhängigen Programm.

Einzelne Schritte: `docker compose run --rm builder image verify setup pack`. Alle Optionen: `… builder --help`.
Jeder Lauf schreibt ein Log nach `data/logs/`.

## Karte schreiben und starten

1. `malum.img.gz` mit Raspberry Pi Imager („Eigenes Image“, keine Anpassungen) auf eine SD-Karte ab 32 GB schreiben.
2. NVMe und andere Laufwerke vom Pi abziehen, LAN und Monitor anschließen.
3. Der erste Start kann 20 Minuten dauern.

SSH geht nur mit Schlüssel: `ssh -i data/account/ssh_key marc@malum.local`. Wer einen eigenen Schlüssel nutzen will,
legt den öffentlichen Teil vor `setup` als `data/account/ssh_key.pub` ab. macOS-Updates auf dem Pi nicht installieren.

**Das fertige Image enthält macOS und den Passwort-Hash des Kontos, also nicht weitergeben.**

## Image per Samba holen

```bash
sudo bash samba/setup.sh
```

Das Script richtet Samba mit einer einfachen Weboberfläche
([samba-admin-ui](https://github.com/florianibach/samba-admin-ui)) auf Port 80 ein und fragt nach einem Passwort dafür.
Unter *Users* legst du einen Samba-Benutzer an, danach ist das Image unter `\\\\SERVER\\pi-image` lesbar. Nur im eigenen
Netz betreiben: Die Weboberfläche läuft ohne HTTPS. Neues Passwort: `samba/setup.sh password`, anhalten:
`samba/setup.sh stop`.

## Wie der APFS-Teil funktioniert

Apples Systemvolume ist versiegelt und lässt sich unter Linux nicht ändern. Malums Kernel prüft das Siegel nicht.
`apfs-tool` legt deshalb neue, unversiegelte Volumes an und kopiert den Inhalt Datei für Datei hinein: Daten,
Attribute, komprimierte Dateien unverändert, Hardlinks, Besitzer, Flags und Zeitstempel. System und Data bilden
eine Volume-Gruppe.

## Rechtliches

Im Repo und im Docker-Image ist nichts von Apple. Der Inhalt von `data/` enthält macOS und gehört nicht ins Netz.
Apples Lizenz erlaubt macOS nur auf Apple-Hardware.

Der eigene Code steht unter der [MIT-Lizenz](LICENSE). Verwendet werden:

- [ProjectMalum](https://github.com/Cam396/ProjectMalum) von cam396 (MIT), mit Teilen aus
  [Pectin](https://github.com/Cosmo/pectin) von Cosmo; Lizenztexte im Docker-Image unter `/opt/malum`
- [aurora-silicon/apfs](https://github.com/aurora-silicon/apfs) (MIT oder GPL-2.0, hier MIT)
- [apfsprogs](https://github.com/linux-apfs/apfsprogs) (GPL-2.0), als eigenständiges Prüfprogramm für den Selbsttest
