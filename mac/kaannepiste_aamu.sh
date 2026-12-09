#!/bin/bash
# Käännepiste: hakee yön A4-raportin ja avaa sen Safariin.
# Ei lähetä mitään salkkuun liittyvää: haetaan aina sama tila- ja raporttitiedosto.
set -euo pipefail
REPO="kp546d54dt-cloud/kaannepiste"
KANSIO="$HOME/Kaannepiste"
mkdir -p "$KANSIO"
TOKEN=$(security find-generic-password -s kaannepiste-github -w)
hae() {  # hae <polku repossa> <kohdetiedosto>
  curl -fsS -H "Authorization: Bearer $TOKEN" -H "Accept: application/vnd.github.raw" \
    "https://api.github.com/repos/$REPO/contents/$1" -o "$2"
}
hae tulokset/tila.json "$KANSIO/tila.json"
PAIVA=$(/usr/bin/plutil -extract datapaiva raw "$KANSIO/tila.json")
AJO=$(/usr/bin/plutil -extract ajopaiva raw "$KANSIO/tila.json")
TANAAN=$(date +%Y-%m-%d); EILEN=$(date -v-1d +%Y-%m-%d)
if [ "$AJO" != "$TANAAN" ] && [ "$AJO" != "$EILEN" ]; then
  osascript -e "display notification \"Viimeisin ajo $AJO – yöajo puuttuu\" with title \"Käännepiste\""
fi
RAPORTTI="$KANSIO/raportti_$PAIVA.html"
[ -f "$RAPORTTI" ] || hae "tulokset/raportti_$PAIVA.html" "$RAPORTTI"
open -a Safari "$RAPORTTI"
