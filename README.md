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

## Pectin statt Malum

> **Stand: Experiment.** Einzelteile und Selbsttest laufen, ein kompletter Lauf mit Apples Dateien steht noch aus.

Dieselben Schritte mit [Pectin](https://github.com/Cosmo/pectin). Kernel, Grafiktreiber und das angepasste Rosetta baut
der Container selbst. Dafür braucht er das macOS-SDK aus deinem eigenen Xcode.

1. **Xcode bereitlegen.** Die `.xip` von [Apple](https://developer.apple.com/download/all/) (kostenlose Apple-ID) nach
   `data/sdk/` legen. Der Builder holt nur das macOS-SDK heraus, danach kann die Datei weg. Sie ist Apples Software und
   gehört nicht auf GitHub. Alternative ohne `.xip`: `pectin/pi/sdk-export.sh` auf einem macOS mit Xcode ausführen und
   `pectin-sdk.tar.gz` nach `data/sdk/` kopieren.
2. **Bauen.**

   ```bash
   alias pb='docker compose -f docker-compose.pectin.yml'
   pb build
   pb run --rm builder selftest
   pb run --rm builder account        # nur, wenn es data/account noch nicht gibt
   pb up -d && pb logs -f
   ```

3. `data/out/pectin.img.gz` auf eine Karte ab 32 GB schreiben (mindestens 31,14 Milliarden Byte).

| Schritt | Was passiert |
|---|---|
| `apple` | Kernel, Gerätebaum und Trust-Caches aus dem IPSW holen |
| `driver` | Mesa, LLVM, Grafiktreiber, Rosetta und Kernel bauen, Protokoll in `data/pectin/driver.log` |
| `rosetta` | Apples Intel-Bibliotheken für den Pi übersetzen, nur bei Images ab 64 GB, Protokoll in `data/pectin/translate.log` |

**Intel-Apps** brauchen ein Laufwerk ab 64 GB:

```bash
pb run --rm builder rosetta image verify setup pack --size-gib 230
```

Apples Übersetzer ist ein macOS-Programm für ARM. Der Container startet ihn mit einem kleinen Lader (`pectin/aot`) in
QEMU, der die nötigen Systemfunktionen von macOS nachbildet. Fehlt eine, zeigt der Schritt `rosetta` ihre Namen und es
geht ohne Intel-Apps weiter. Dann bleibt der Umweg über den Pi: `data/pectin/pi-rosetta` auf den Pi kopieren, dort
`sh translate.sh` ausführen, den Ordner `translations` nach `data/` zurückkopieren und den Befehl oben wiederholen.

**Ein laufendes Pectin aktualisieren**, ohne die Platte neu zu beschreiben:

```bash
pb run --rm builder apple driver update
```

`data/out/pectin-update.tar.gz` auf den Pi kopieren, dort auspacken und im Ordner `sudo sh update.sh` ausführen. Das
Skript legt vorher eine Sicherung mit `zurueck.sh` an.

Startet der Pi nicht: `--verbose-boot` beim Schritt `image` zeigt Meldungen statt des Logos.

## Image per Samba holen

```bash
sudo bash samba/setup.sh
```

Das Script richtet Samba mit einer einfachen Weboberfläche
([samba-admin-ui](https://github.com/florianibach/samba-admin-ui)) auf Port 80 ein und fragt nach einem Passwort dafür.
Unter *Users* legst du einen Samba-Benutzer an, danach ist das Image unter `\\SERVER\pi-image` lesbar. Nur im eigenen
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
