#!/bin/sh
# Lädt die Rufzeichenliste der BNetzA (PDF) und wandelt sie in Text um.
# Braucht curl und pdftotext (Paket poppler-utils).
#
#   update-bnetza.sh <URL-der-PDF> [Zieldatei]
#
# Die aktuelle URL steht auf der Amateurfunk-Seite der Bundesnetzagentur
# ("Rufzeichenliste"). Als Cronjob, z. B. einmal im Monat:
#   0 4 1 * * joinbot /opt/joinbot/update-bnetza.sh 'https://...pdf'
set -eu
url="${1:?URL der Rufzeichenliste (PDF) fehlt}"
out="${2:-/var/lib/joinbot/bnetza.txt}"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
curl -fsSL --max-time 300 -o "$tmp/liste.pdf" "$url"
pdftotext -layout "$tmp/liste.pdf" "$tmp/liste.txt"
# Schutz vor einer leeren oder kaputten Datei: die Liste hat zehntausende Einträge
lines="$(grep -cE '\bD[A-R][0-9][A-Z]{1,4}\b' "$tmp/liste.txt" || true)"
if [ "$lines" -lt 10000 ]; then
    echo "Nur $lines Zeilen mit Rufzeichen gefunden, alte Liste bleibt." >&2
    exit 1
fi
mv "$tmp/liste.txt" "$out"
chmod 644 "$out"
echo "$lines Zeilen mit Rufzeichen nach $out geschrieben."
