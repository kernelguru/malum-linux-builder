#!/bin/sh
# Bringt ein installiertes Pectin auf den Stand dieses Pakets. Auf dem Pi ausführen: sudo sh update.sh [diskNsM]
# Programme, Dateien und Einstellungen bleiben. Zurück geht es mit: sudo sh zurueck.sh in der angelegten Sicherung.
set -eu
cd "$(dirname "$0")"
root=${PECTIN_ROOT:-}
bundle=$root/Library/GPUBundles/PectinMetal.bundle
program=$root/System/Library/CoreServices/CoreTypes.bundle/Contents/Library/PectinMetal.bundle/Contents/MacOS/PectinMetal
stop() { echo "Abgebrochen: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || [ -n "$root" ] || stop "bitte mit sudo starten"
shasum -a 256 -c SHA256SUMS >/dev/null || stop "das Paket ist beschädigt"
[ -f "$program" ] && [ -L "$bundle/Contents/MacOS/PectinMetal" ] || stop "hier ist kein Pectin aus diesem Builder installiert"
# macOS protects Rosetta's folder while it runs, so an update can't change it. The new kernel only knows this version.
if [ -d "$root/Library/Apple/usr/libexec/oah" ]; then
    for file in lib/libRosettaAot.dylib libexec/oah/libRosettaRuntime; do
        cmp -s "rosetta/$file" "$root/Library/Apple/usr/$file" || stop "Rosetta ist hier ein anderes. Dafür muss das Image neu geschrieben werden"
    done
fi

# The BOOT partition of the disk with the cmdline.txt that names the running system.
part=${1:-}
if [ -z "$part" ]; then
    found=$(diskutil list physical | awk '/ BOOT / { print $NF }')
    [ "$(echo "$found" | grep -c .)" = 1 ] || stop "BOOT ist nicht eindeutig. Mit 'diskutil list' nachsehen und angeben: sudo sh update.sh diskNsM"
    part=$found
fi
mounted=$(diskutil info "$part" | sed -n 's/^ *Mount Point: *//p')
[ -n "$mounted" ] || diskutil mount "$part" >/dev/null || stop "$part lässt sich nicht einhängen"
boot=$(diskutil info "$part" | sed -n 's/^ *Mount Point: *//p')
[ -n "$boot" ] && [ -f "$boot/kernel_2712.img" ] && grep -q "root=PARTUUID=" "$boot/cmdline.txt" || stop "$part ist nicht die Startpartition von Pectin"
need=$(du -sk BOOT | awk '{print $1}')
[ "$(df -k "$boot" | awk 'NR == 2 {print $4}')" -gt "$need" ] || stop "auf BOOT ist zu wenig Platz"

old=$(pwd)/sicherung-$(date +%Y%m%d-%H%M%S)
mkdir "$old" && mkdir -p "$old/BOOT/overlays" || stop "die Sicherung ließ sich nicht anlegen"
for file in $(cd BOOT && find . -type f | sed 's/^\.\///') cmdline.txt; do
    [ ! -f "$boot/$file" ] || cp "$boot/$file" "$old/BOOT/$file"
done
cp "$program" "$old/PectinMetal"
cp -R "$bundle" "$old/PectinMetal.bundle"
cat > "$old/zurueck.sh" <<EOF
#!/bin/sh
# Stellt den Stand vor dem Update wieder her: sudo sh zurueck.sh
set -eu
cd "\$(dirname "\$0")"
[ -n "\$(diskutil info "$part" | sed -n 's/^ *Mount Point: *//p')" ] || diskutil mount "$part" >/dev/null
boot=\$(diskutil info "$part" | sed -n 's/^ *Mount Point: *//p')
[ -f "\$boot/kernel_2712.img" ] || { echo "BOOT fehlt" >&2; exit 1; }
cp -R BOOT/. "\$boot/"
cp PectinMetal "$program.neu" && chmod 755 "$program.neu" && mv -f "$program.neu" "$program"
cp PectinMetal.bundle/Contents/Info.plist "$bundle/Contents/Info.plist"
rm -rf "$bundle/Contents/_CodeSignature" && cp -R PectinMetal.bundle/Contents/_CodeSignature "$bundle/Contents/"
sync
diskutil unmount "$part" >/dev/null
echo "Fertig. Jetzt neu starten: sudo shutdown -r now"
EOF

# Copies under new names first, so an interruption leaves the files that work.
copy() { cp "$1" "$2.neu" && cmp -s "$1" "$2.neu" && mv -f "$2.neu" "$2"; }
mkdir -p "$boot/overlays"
(cd BOOT && find . -type f) | sed 's/^\.\///' | while read -r file; do
    case $file in nvram.bin|config.txt|kernel_2712.img) continue;; esac
    copy "BOOT/$file" "$boot/$file" || exit 1
done
[ -f "$boot/nvram.bin" ] || copy BOOT/nvram.bin "$boot/nvram.bin"
# The USB-C port no longer is a network adapter by default.
sed 's/modules-load=dwc2,g_ether,snd-dummy/modules-load=snd-dummy/' "$boot/cmdline.txt" > "$old/cmdline.neu"
copy "$old/cmdline.neu" "$boot/cmdline.txt"

for folder in Resources _CodeSignature; do
    [ ! -d "PectinMetal.bundle/Contents/$folder" ] || { rm -rf "$bundle/Contents/$folder"; cp -R "PectinMetal.bundle/Contents/$folder" "$bundle/Contents/"; }
done
cp PectinMetal.bundle/Contents/Info.plist "$bundle/Contents/Info.plist"
[ -n "$root" ] || chown -R root:wheel "$bundle"
cp PectinMetal.bundle/Contents/MacOS/PectinMetal "$program.neu"
chmod 755 "$program.neu"
[ -n "$root" ] || chown root:wheel "$program.neu"
mv -f "$program.neu" "$program"
copy BOOT/config.txt "$boot/config.txt"
copy BOOT/kernel_2712.img "$boot/kernel_2712.img"
sync
for file in kernel_2712.img config.txt armstub8-2712.bin; do cmp -s "BOOT/$file" "$boot/$file" || stop "$file kam nicht richtig an"; done
diskutil unmount "$part" >/dev/null || stop "BOOT ließ sich nicht aushängen. Vor dem Neustart: diskutil unmount $part"
echo "Pectin ist aktualisiert. Die alte Fassung liegt in $old"
echo "Jetzt gleich neu starten, bis dahin fehlt neu geöffneten Programmen die Grafik: sudo shutdown -r now"
