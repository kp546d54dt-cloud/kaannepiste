# Käännepiste v0

Ajo: `python3 -I /mnt/project-files/kaannepiste/koodi/kaannepiste.py`
(tarvitsee pandas, numpy, requests ja curlin; verkosta Yahoo Finance, FRED).

- `koodi/yhtiot.json` – seurattu yhtiöjoukko ja segmenttien indikaattoriperheet
- `data/raaka/` – haettu raakadata (kurssit, FRED-sarjat)
- `data/historia.csv` – käänneindeksien aikasarja (etumerkki = suunta)
- `tulokset/raportti_<päivä>.html` – heikkojen signaalien A4, joka päivä
- `tulokset/kaannepiste_<päivä>.json` + `.sha256` – syöte Sijoitusassistentille vain kriteeriylityspäivinä
- `tulokset/tila.json` – ajopäivä ja ylitysten määrä joka ajon jälkeen

Kriteeriylitys = segmentti tai koko markkina siirtyy tarkkailuun tai ylemmäs tai vaihtaa suuntaa;
yritystasolla vaaditaan vähintään varoitus. Yksittäiset yritysten tarkkailusignaalit näkyvät vain A4:ssä.

Toteutettu: perhe 4 (FRED: HY- ja BBB-luottoriskilisät), 5 (suhteellinen vahvuus, laajuus, AI-ETF:t),
9 Markkinasentimentti (VIX, VIX/VIX3M). Puuttuu: 1, 2, 3, 6, 7, 8, ISIN-tunnukset, julkaisu HTTPS-osoitteeseen.
Huom: FRED katkaisee yhteyden tuntemattomalta User-Agentilta, siksi haku tehdään curlin oletuksilla.

Tekninen analyysi (taustatietoa raportissa): trendi vs. 200 pv ka, kulta-/kuolemanristit, RSI14, MACD-käänteet,
etäisyys 52 vk huipusta, volyymipiikit (nostavat yhtiön tarkkailuun) ja kynttiläkuviot (nielevät, vasara,
tähdenlento, doji) päiväkynttilöistä.
