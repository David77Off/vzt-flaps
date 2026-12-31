#!/bin/sh
# Nainstaluje denní test klapek na tento stroj: instaluj.sh [složka], výchozí ~/klapky.
# Spouštět jako běžný uživatel, sudo si řekne samo. Časovač nezapíná, test nespouští
# a existující klapky.toml a klapky.env nepřepíše.
set -eu

ZDROJ=$(cd "$(dirname "$0")" && pwd -P)
SLOZKA=${1:-$HOME/klapky}
UZIVATEL=$(id -un)

[ "$UZIVATEL" != root ] || { echo "Spusť to jako běžný uživatel, ne jako root." >&2; exit 1; }
case "$SLOZKA" in
  /*) ;;
  *) echo "Složka musí být zadaná celou cestou." >&2; exit 1 ;;
esac
case "$SLOZKA" in
  *[!A-Za-z0-9/._-]*) echo "V cestě smí být jen písmena bez diakritiky, číslice, tečka, pomlčka a podtržítko." >&2; exit 1 ;;
esac
command -v systemctl >/dev/null || { echo "Chybí systemd." >&2; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || { echo "Je potřeba Python 3.11 nebo novější." >&2; exit 1; }

mkdir -p "$SLOZKA"
[ "$ZDROJ" != "$(cd "$SLOZKA" && pwd -P)" ] || { echo "Rozbal balíček jinam než do $SLOZKA a spusť instalaci odtamtud." >&2; exit 1; }
install -m 755 "$ZDROJ/klapky_test.py" "$SLOZKA/klapky_test.py"
install -m 644 "$ZDROJ/klapky.priklad.toml" "$ZDROJ/README.md" "$SLOZKA/"
[ -e "$SLOZKA/klapky.toml" ] || install -m 644 "$ZDROJ/klapky.priklad.toml" "$SLOZKA/klapky.toml"
if [ ! -e "$SLOZKA/klapky.env" ]; then
  (umask 077; printf '%s\n' "# Tajné údaje. Odkomentuj, co používáš, a hodnotu nech v jednoduchých uvozovkách." \
    "#DISCORD_WEBHOOK=''" "#HA_TOKEN=''" "#LOXONE_USER=''" "#LOXONE_PASS=''" > "$SLOZKA/klapky.env")
fi

if ! "$SLOZKA/venv/bin/python" -m pip --version >/dev/null 2>&1; then
  python3 -m venv --clear "$SLOZKA/venv" || { echo "Chybí venv, nainstaluj ho: sudo apt install python3-venv" >&2; exit 1; }
fi
"$SLOZKA/venv/bin/python" -m pip install --quiet --disable-pip-version-check 'pymodbus>=3.10,<4'

for unit in klapky-test.service klapky-test.timer klapky-uklid.service; do
  sed -e "s|@SLOZKA@|$SLOZKA|g" -e "s|@UZIVATEL@|$UZIVATEL|g" "$ZDROJ/systemd/$unit" |
    sudo install -m 644 -o root -g root /dev/stdin "/etc/systemd/system/$unit"
done
sudo systemctl daemon-reload
sudo systemctl enable --quiet klapky-uklid.service

echo "Nainstalováno do $SLOZKA. Časovač zatím není zapnutý, další kroky jsou v README.md."
