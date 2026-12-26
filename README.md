# malum-linux-builder

Baut unter Linux ein Image mit macOS 27.2.1 (26B131) für den Raspberry Pi 5 (8 GB), ohne Mac und ohne VM.
Download, Kernel und Boot-Partition kommen von [ProjectMalum](https://github.com/Cam396/ProjectMalum). Dieses
Repo ersetzt die Teile, für die Malum einen Mac braucht: Apples Programm `aea` und die APFS-Arbeit mit `diskutil`.

> **Stand: Experiment.** Das Image wird gebaut und geprüft, hat aber noch kein Benutzerkonto, keinen Grafiktreiber
> und keine Anpassungen am System. Gebootet hat davon noch kein Pi.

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
| `image` | `data/out/malum.img` erstellen |
| `verify` | jede kopierte Datei mit Apples Original vergleichen |

Einzelne Schritte: `docker compose run --rm builder image verify`. Alle Optionen: `… builder --help`.
Jeder Lauf schreibt ein Log nach `data/logs/`.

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
