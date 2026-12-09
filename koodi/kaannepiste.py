#!/usr/bin/env python3
"""Käännepiste v0 – päivittäinen ajo.

Hakee julkisen datan, laskee indikaattorit (perheet 4 ja 5), kokoaa käännetilat
kolmella tasolla ja kirjoittaa A4-raportin, tilatiedoston sekä syötteen niinä
päivinä, joina jokin kriteeri ylittyy. Kaikki luvut lasketaan tässä koodissa.

Käyttö: python3 kaannepiste.py [--juuri /mnt/project-files/kaannepiste]
"""
import argparse, datetime as dt, hashlib, html, json, math, os, sys, time
import numpy as np
import pandas as pd
import requests

SKEEMAVERSIO = "1.0"
UA = {"User-Agent": "Kaannepiste-tutkimusajo/0.1 (julkisen datan seuranta)"}
FRED_SARJAT = {
    "BAMLH0A0HYM2": "USA:n high yield -luottoriskilisä (ICE BofA OAS)",
    "BAMLC0A4CBBB": "USA:n BBB-yrityslainojen luottoriskilisä (ICE BofA OAS)",
}
PERHEET = {1: "Investoinnit", 2: "Toimitusketju", 3: "Laskentakapasiteetin hinta",
           4: "Rahoitus", 5: "Markkinan sisäinen rakenne", 6: "Sisäpiiri ja omistajat",
           7: "Kieli ja narratiivi", 8: "Fyysiset rajoitteet", 9: "Markkinasentimentti"}
TOTEUTETUT = {4, 5, 9}
Z_RAJA = 2.0          # tarkkailu, kun |z| > 2
KAANNE_PYSYY = 5      # muutosvauhdin merkin vaihdon pitää pysyä 5 kauppapäivää
VARO_PERHEET = 3      # varoitus, kun >= 3 perhettä tarkkailussa samaan suuntaan
VAHV_PAIVAT = 20      # vahvistus: varoitus pysynyt ~4 viikkoa + kurssitrendi kääntynyt
HIST_IKKUNA = 756     # ~3 vuotta kauppapäiviä
HIST_MIN = 250
SARJA_PAIVAT = 130    # raportin aikasarjan pituus
VOLYYMIT = {}
OHLC = {}


# ---------- haku ----------
def hae_yahoo(ticker, raakadir):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{requests.utils.quote(ticker)}?range=5y&interval=1d"
    for yritys in range(3):
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
            r.raise_for_status()
            d = r.json()["chart"]["result"][0]
            break
        except Exception as e:  # noqa
            if yritys == 2:
                print(f"  VIRHE {ticker}: {e}", file=sys.stderr)
                return None, url
            time.sleep(2)
    ts = pd.to_datetime(d["timestamp"], unit="s", utc=True).tz_convert(d["meta"]["exchangeTimezoneName"])
    q = d["indicators"]
    close = q.get("adjclose", [{}])[0].get("adjclose") or q["quote"][0]["close"]
    vol = pd.Series(q["quote"][0].get("volume"), index=pd.DatetimeIndex(ts.date), dtype=float)
    s = pd.Series(close, index=pd.DatetimeIndex(ts.date), name=ticker, dtype=float)
    vol = vol[s.notna()]
    s = s.dropna()
    vol = vol[~vol.index.duplicated(keep="last")]
    s = s[~s.index.duplicated(keep="last")]
    # Pudota kesken oleva päivä: käytetään vain suljettuja kauppapäiviä.
    end = d["meta"].get("currentTradingPeriod", {}).get("regular", {}).get("end")
    if end and time.time() < end and len(s):
        paiva = pd.Timestamp(dt.datetime.fromtimestamp(end, dt.timezone.utc)
                             .astimezone(ts.tz).date())
        s = s[s.index != paiva]
        vol = vol[vol.index != paiva]
    VOLYYMIT[ticker] = vol
    qq = q["quote"][0]
    o = pd.DataFrame({k: qq.get(k) for k in ("open", "high", "low", "close")}, index=pd.DatetimeIndex(ts.date), dtype=float)
    o = o[~o.index.duplicated(keep="last")].dropna()
    OHLC[ticker] = o[o.index.isin(s.index)]
    pd.DataFrame({"close": s, "volume": vol}).to_csv(os.path.join(raakadir, f"{ticker}.csv"))
    return s, url


def hae_fred(sarja, raakadir):
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sarja}"
    # FRED katkaisee yhteyden tuntemattomalta User-Agentilta; curlin oletus toimii
    import subprocess
    teksti = None
    for yritys in range(4):
        r = subprocess.run(["curl", "-sS", "-f", "--http1.1", "-m", "30", url],
                           capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.startswith("observation_date"):
            teksti = r.stdout
            break
        time.sleep(5 + 5 * yritys)
    p_vm = os.path.join(raakadir, f"FRED_{sarja}.csv")
    if teksti is None and os.path.exists(p_vm):
        print(f"  FRED {sarja}: haku epäonnistui, käytetään edellistä tallennettua sarjaa", file=sys.stderr)
        teksti = open(p_vm).read()
    if teksti is None:
        raise RuntimeError(f"FRED-haku epäonnistui: {r.stderr.strip()[:200]}")
    p = os.path.join(raakadir, f"FRED_{sarja}.csv")
    with open(p, "w") as f:
        f.write(teksti)
    df = pd.read_csv(p)
    s = pd.to_numeric(df.iloc[:, 1], errors="coerce")
    s.index = pd.to_datetime(df.iloc[:, 0])
    return s.dropna(), url


# ---------- laskenta ----------
def zluku(s):
    m = s.rolling(HIST_IKKUNA, min_periods=HIST_MIN).mean()
    sd = s.rolling(HIST_IKKUNA, min_periods=HIST_MIN).std()
    return (s - m) / sd


def kaanne(s, jakso=20):
    """Muutosvauhdin (jakso-päivän muutos) merkki vaihtunut ja pysynyt KAANNE_PYSYY päivää.
    Palauttaa +1/-1 uuden suunnan päivinä, joina käänne on voimassa (enintään 10 pv), muuten 0."""
    mv = np.sign(s.diff(jakso))
    pysyva = mv.rolling(KAANNE_PYSYY).apply(lambda a: a[0] if (a == a[0]).all() and a[0] != 0 else 0, raw=True)
    vaihto = (pysyva != 0) & (pysyva.shift(KAANNE_PYSYY) == -pysyva)
    out = pd.Series(0.0, index=s.index)
    out[vaihto] = pysyva[vaihto]
    # käänteen merkintä on voimassa 10 kauppapäivää
    return out.replace(0, np.nan).ffill(limit=10).fillna(0)


def signaali(s, nimi, suunta_kerroin=1, jakso=20, z_ehto_kaanteelle=1.0):
    """Palauttaa DataFramen: arvo, z, suunta (+1/-1/0), tila (1=tarkkailu, 0=ei).
    suunta_kerroin=-1, jos sarjan nousu on markkinalle huono (esim. riskilisä)."""
    z = zluku(s)
    k = kaanne(s, jakso)
    poikkeama = z.abs() > Z_RAJA
    kaannos = (k != 0) & (z.abs() > z_ehto_kaanteelle)
    suunta = np.where(poikkeama, np.sign(z), np.where(kaannos, k, 0)) * suunta_kerroin
    df = pd.DataFrame({"arvo": s, "z": z, "suunta": suunta,
                       "syy": np.where(poikkeama, "poikkeama", np.where(kaannos, "kaanne", ""))})
    df["tila"] = (df["suunta"] != 0).astype(int)
    df.attrs["nimi"] = nimi
    return df


def tekninen(c, v):
    """Tekninen analyysi päiväkursseista. Palauttaa (nykytila-dict, volyymisignaali-df)."""
    ma50, ma200 = c.rolling(50).mean(), c.rolling(200).mean()
    d = c.diff()
    nousu = d.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    lasku = (-d.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rsi = 100 - 100 / (1 + nousu / lasku)
    macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    macd_ero = macd - macd.ewm(span=9, adjust=False).mean()
    risti = np.sign(ma50 - ma200)
    huippu, pohja = c.rolling(252, min_periods=120).max(), c.rolling(252, min_periods=120).min()
    tapahtumat = []
    r20 = risti.iloc[-20:]
    if r20.notna().all() and (r20.diff().fillna(0) != 0).any():
        tapahtumat.append("kultainen risti (50 pv ka > 200 pv ka)" if r20.iloc[-1] > 0
                          else "kuoleman risti (50 pv ka < 200 pv ka)")
    m5 = np.sign(macd_ero.iloc[-6:])
    if (m5.diff().fillna(0) != 0).any():
        tapahtumat.append("MACD kääntyi ylös" if m5.iloc[-1] > 0 else "MACD kääntyi alas")
    r = float(rsi.iloc[-1])
    if r > 70: tapahtumat.append(f"RSI {r:.0f} (yliostettu)")
    if r < 30: tapahtumat.append(f"RSI {r:.0f} (ylimyyty)")
    eh = float(c.iloc[-1] / huippu.iloc[-1] - 1) if pd.notna(huippu.iloc[-1]) else None
    ep = float(c.iloc[-1] / pohja.iloc[-1] - 1) if pd.notna(pohja.iloc[-1]) else None
    if eh is not None and eh > -0.02: tapahtumat.append("52 viikon huipun tuntumassa")
    if ep is not None and ep < 0.02: tapahtumat.append("52 viikon pohjan tuntumassa")
    volsig = None
    if v is not None and v.notna().sum() > HIST_MIN:
        v = v.reindex(c.index).fillna(0)
        suhde = np.log((v.rolling(20).mean() + 1) / (v.rolling(250).mean() + 1))
        volsig = zluku(suhde)
        vz = volsig.iloc[-1]
        if pd.notna(vz) and vz > Z_RAJA:
            tapahtumat.append(f"poikkeava volyymi (z {vz:+.1f})")
    tila = {"trendi": None if pd.isna(ma200.iloc[-1]) else ("ylös" if c.iloc[-1] > ma200.iloc[-1] else "alas"),
            "rsi14": round(r, 1), "macd_suunta": "ylös" if macd_ero.iloc[-1] > 0 else "alas",
            "etaisyys_52vk_huipusta": None if eh is None else round(eh * 100, 1),
            "tapahtumat": tapahtumat}
    # Volyymisignaali perheeseen 5: volyymipiikki (z > 2) yhdessä 20 pv kurssisuunnan kanssa
    vsig = None
    if volsig is not None:
        suunta = np.where(volsig > Z_RAJA, np.sign(c.diff(20)), 0)
        vsig = pd.DataFrame({"arvo": volsig, "z": volsig, "suunta": suunta,
                             "syy": np.where(suunta != 0, "poikkeama", "")}, index=c.index)
        vsig["tila"] = (vsig["suunta"] != 0).astype(int)
    return tila, vsig


def kynttilat(o):
    """Tunnistaa käännekynttilät viimeiseltä kauppapäivältä (päiväkynttilät, raakakurssit).
    Kuvio merkitään vain, jos sitä edeltää 10 pv trendi, jota se voisi kääntää."""
    if o is None or len(o) < 15:
        return []
    a, b = o.iloc[-2], o.iloc[-1]
    muutos = o["close"].iloc[-2] / o["close"].iloc[-12] - 1
    trendi = np.sign(muutos) if abs(muutos) > 0.03 else 0  # vain selvä (>3 %) 10 pv trendi
    runko = abs(b.close - b.open)
    vali = b.high - b.low
    if vali <= 0:
        return []
    ylav = b.high - max(b.open, b.close)
    alav = min(b.open, b.close) - b.low
    out = []
    if trendi < 0 and a.close < a.open and b.close > b.open and b.open <= a.close and b.close >= a.open:
        out.append("nouseva nieleva kynttilä laskun jälkeen")
    if trendi > 0 and a.close > a.open and b.close < b.open and b.open >= a.close and b.close <= a.open:
        out.append("laskeva nieleva kynttilä nousun jälkeen")
    if trendi < 0 and alav >= 2 * runko and ylav <= 0.3 * vali and runko > 0:
        out.append("vasara laskun jälkeen")
    if trendi > 0 and ylav >= 2 * runko and alav <= 0.3 * vali and runko > 0:
        out.append("tähdenlento nousun jälkeen")
    if runko <= 0.05 * vali and abs(muutos) > 0.06 and not out:
        out.append("doji " + ("nousun" if trendi > 0 else "laskun") + " jälkeen")
    return out


def perhetila(signaalit, paiva):
    """Kokoaa perheen tilan päivälle: suunta = enemmistö tarkkailussa olevista signaaleista."""
    summa = sum(int(s["suunta"].get(paiva, 0) or 0) for s in signaalit)
    return int(np.sign(summa))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--juuri", default="/mnt/project-files/kaannepiste")
    a = ap.parse_args()
    J = a.juuri
    raakadir = os.path.join(J, "data", "raaka")
    os.makedirs(raakadir, exist_ok=True)
    tulosdir = os.path.join(J, "tulokset")
    os.makedirs(tulosdir, exist_ok=True)
    conf = json.load(open(os.path.join(J, "koodi", "yhtiot.json")))
    luotu = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    ajo_id = luotu.strftime("%Y%m%dT%H%M%SZ")
    lokit = []

    # --- haku ---
    print("Haetaan kurssit...")
    hinnat, lahteet = {}, {}
    vert = conf["vertailu"]
    for t in [vert, "^VIX", "^VIX3M"] + [y["ticker"] for y in conf["yhtiot"]] + [e["ticker"] for e in conf.get("etf", [])]:
        s, url = hae_yahoo(t, raakadir)
        lahteet[t] = url
        if s is None or len(s) < 60:
            lokit.append(f"Kurssit puuttuvat: {t}")
            continue
        hinnat[t] = s
        time.sleep(0.3)
    if vert not in hinnat:
        sys.exit("Vertailuindeksin kurssit puuttuvat, ajo keskeytetään.")
    kal = hinnat[vert].index
    P = pd.DataFrame({t: s.reindex(s.index.union(kal)).ffill().reindex(kal) for t, s in hinnat.items()})
    data_paiva = kal[-1]

    print("Haetaan FRED...")
    fred = {}
    for sid in FRED_SARJAT:
        try:
            s, url = hae_fred(sid, raakadir)
            fred[sid] = s.reindex(s.index.union(kal)).ffill().reindex(kal)
            lahteet[sid] = url
        except Exception as e:
            lokit.append(f"FRED-sarja puuttuu: {sid} ({e})")

    # --- yhtiötason signaalit (perhe 5: suhteellinen vahvuus) ---
    spy = P[vert]
    yhtio_sig, yhtio_vol, ta_tila = {}, {}, {}
    for y in conf["yhtiot"]:
        t = y["ticker"]
        if t not in P:
            continue
        rs = np.log(P[t] / P[t].shift(63)) - np.log(spy / spy.shift(63))
        yhtio_sig[t] = signaali(rs, f"{t} suhteellinen vahvuus 63 pv vs. {vert}")
        ta, vsig = tekninen(P[t], VOLYYMIT.get(t))
        ta["tapahtumat"] += kynttilat(OHLC.get(t))
        ta_tila[t] = ta
        if vsig is not None:
            vsig.attrs.update(nimi=f"{t} volyymipiikki (20 pv / 250 pv, z) kurssin suuntaan")
            yhtio_vol[t] = vsig

    # --- ETF-signaalit (perhe 5): suhteellinen vahvuus ---
    etf_sig = {}
    for et in conf.get("etf", []):
        t = et["ticker"]
        if t not in P:
            continue
        rs = np.log(P[t] / P[t].shift(63)) - np.log(spy / spy.shift(63))
        d = signaali(rs, f"{t} (ETF) suhteellinen vahvuus 63 pv vs. {vert}")
        d.attrs.update(tunnus=f"F5-ETF-{t}", lahde=lahteet[t])
        etf_sig[t] = (et, d)
        ta_tila[t], _ = tekninen(P[t], VOLYYMIT.get(t))
        ta_tila[t]["tapahtumat"] += kynttilat(OHLC.get(t))
    markkina_etf = [d for et, d in etf_sig.values() if not et["segmentit"]]

    # --- segmenttitason signaalit ---
    seg_perhe_sig = {}   # (seg, perhe) -> [signaali-df]
    seg_trendi = {}      # seg -> +1/-1 kurssitrendi (tasapainoindeksi vs 200 pv ka)
    # perhe 4: markkinatason rahoitussignaalit, sama kaikille perheen 4 segmenteille
    rah = [signaali(fred[s], FRED_SARJAT[s], suunta_kerroin=-1) for s in fred]
    for k, sid in zip(rah, fred):
        k.attrs["lahde"] = lahteet[sid]
        k.attrs["tunnus"] = f"F4-{sid}"
    # perhe 9: markkinasentimentti (markkinatason signaalit)
    sent = []
    if "^VIX" in P:
        v = signaali(P["^VIX"], "VIX-indeksi: S&P 500 -optioiden odotettu heilunta", suunta_kerroin=-1)
        v.attrs.update(tunnus="F9-VIX", lahde=lahteet["^VIX"])
        sent.append(v)
        if "^VIX3M" in P:
            r = signaali(P["^VIX"] / P["^VIX3M"], "VIX / VIX3M: lyhyen ja 3 kk volatiliteetin suhde (yli 1 = pelkoreaktio)", suunta_kerroin=-1)
            r.attrs.update(tunnus="F9-VIX-VIX3M", lahde=lahteet["^VIX3M"])
            sent.append(r)
    for seg in conf["segmentit"]:
        sid = seg["id"]
        jasenet = [y["ticker"] for y in conf["yhtiot"] if sid in y["segmentit"] and y["ticker"] in P]
        if 4 in seg["perheet"] and rah:
            seg_perhe_sig[(sid, 4)] = rah
        if 9 in seg["perheet"] and sent:
            seg_perhe_sig[(sid, 9)] = sent
        if 5 in seg["perheet"] and len(jasenet) >= 3:
            X = P[jasenet]
            leveys = (X > X.rolling(50).mean()).sum(axis=1) / X.notna().sum(axis=1) * 100
            leveys[X.rolling(50).mean().notna().sum(axis=1) < 3] = np.nan
            tuotot = np.log(X / X.shift(1)).mean(axis=1).fillna(0)
            ind = np.exp(tuotot.cumsum())
            rs = np.log(ind / ind.shift(63)) - np.log(spy / spy.shift(63))
            s1 = signaali(leveys, f"Seg {sid} laajuus: osuus yhtiöistä 50 pv keskiarvon yläpuolella (%)")
            s2 = signaali(rs, f"Seg {sid} tasapainoindeksin suhteellinen vahvuus 63 pv vs. {vert}")
            s1.attrs.update(tunnus=f"F5-S{sid}-laajuus", lahde="Yahoo Finance päiväkurssit")
            s2.attrs.update(tunnus=f"F5-S{sid}-rs", lahde="Yahoo Finance päiväkurssit")
            seg_perhe_sig[(sid, 5)] = [s1, s2] + [d for et, d in etf_sig.values() if sid in et["segmentit"]]
            seg_trendi[sid] = np.sign(ind - ind.rolling(200).mean())

    # --- tilat ajassa ---
    paivat = kal[-SARJA_PAIVAT:]
    VAIHE = {0: "neutraali", 1: "tarkkailu", 2: "varoitus", 3: "vahvistettu"}
    SUUNTA = {1: "ylös", -1: "alas", 0: "neutraali"}
    hist_rivit = []
    seg_tila_hist = {seg["id"]: [] for seg in conf["segmentit"]}
    mk_varo_hist = []
    for p in paivat:
        rivi = {"paiva": p.date().isoformat()}
        segtilat = []
        kaikki_parit, parit_lab = [], []
        for seg in conf["segmentit"]:
            sid = seg["id"]
            perheet = [(f, seg_perhe_sig[(sid, f)]) for f in seg["perheet"] if (sid, f) in seg_perhe_sig]
            suunnat = [perhetila(sigs, p) for f, sigs in perheet]
            kaikki_parit += suunnat
            parit_lab += [(sid, f, su) for (f, _), su in zip(perheet, suunnat)]
            ylos, alas = suunnat.count(1), suunnat.count(-1)
            n = len(suunnat)
            if n == 0:
                rivi[f"seg{sid}"] = None
                seg_tila_hist[sid].append((None, 0, 0))
                continue
            suunta = 1 if ylos > alas else (-1 if alas > ylos else 0)
            maara = max(ylos, alas) if suunta else 0
            indeksi = round(100 * maara / n)
            vaihe = 2 if maara >= VARO_PERHEET else (1 if maara >= 1 else 0)
            h = seg_tila_hist[sid]
            if vaihe == 2 and len(h) >= VAHV_PAIVAT and all(x[1] >= 2 and x[2] == suunta for x in h[-VAHV_PAIVAT:]) \
                    and sid in seg_trendi and seg_trendi[sid].get(p, 0) == suunta:
                vaihe = 3
            h.append((indeksi, vaihe, suunta))
            rivi[f"seg{sid}"] = indeksi * (suunta if suunta else 1)
            segtilat.append((vaihe, suunta))
        if markkina_etf:
            kaikki_parit.append(perhetila(markkina_etf, p))
            parit_lab.append((0, 5, kaikki_parit[-1]))
        ylos, alas = kaikki_parit.count(1), kaikki_parit.count(-1)
        msuunta = 1 if ylos > alas else (-1 if alas > ylos else 0)
        mindeksi = round(100 * max(ylos, alas) / len(kaikki_parit)) if kaikki_parit and msuunta else 0
        varo = [s for v, s in segtilat if v >= 2]
        if varo.count(-1) >= 3 or varo.count(1) >= 3:
            mvaihe = 2
            if len(mk_varo_hist) >= VAHV_PAIVAT and all(mk_varo_hist[-VAHV_PAIVAT:]):
                mvaihe = 3
        elif any(v >= 1 for v, s in segtilat):
            mvaihe = 1
        else:
            mvaihe = 0
        mk_varo_hist.append(mvaihe >= 2)
        rivi.update(markkina=mindeksi * (msuunta if msuunta else 1), markkina_vaihe=mvaihe, markkina_suunta=msuunta)
        hist_rivit.append(rivi)
    hist = pd.DataFrame(hist_rivit)
    hist.to_csv(os.path.join(J, "data", "historia.csv"), index=False)

    # --- yhtiötilat (nyt ja edellinen päivä) ---
    def yhtio_tila(t, p):
        sigs = [yhtio_sig[t]] + ([yhtio_vol[t]] if t in yhtio_vol else [])
        su = perhetila(sigs, p)
        return {"suunta": SUUNTA[su], "vaihe": VAIHE[1 if su else 0]}

    nyt, ed = paivat[-1], paivat[-2]

    def sig_json(df, p, tunnus, lahde):
        r = df.loc[p]
        return {"tunnus": tunnus, "perhe": None, "nimi": df.attrs.get("nimi"),
                "arvo": None if pd.isna(r["arvo"]) else round(float(r["arvo"]), 4),
                "z": None if pd.isna(r["z"]) else round(float(r["z"]), 2),
                "suunta": SUUNTA[int(r["suunta"])], "vaihe": VAIHE[int(r["tila"])],
                "syy": r["syy"] or None, "havaintopaiva": p.date().isoformat(), "lahde": lahde,
                "lainaus": None}

    yhtiot_out = []
    for y in conf["yhtiot"]:
        t = y["ticker"]
        if t not in yhtio_sig:
            continue
        sj = sig_json(yhtio_sig[t], nyt, f"F5-{t}-rs", lahteet[t])
        sj["perhe"] = 5
        sigs = [sj]
        if t in yhtio_vol:
            vj = sig_json(yhtio_vol[t], nyt, f"F5-{t}-vol", lahteet[t])
            vj["perhe"] = 5
            sigs.append(vj)
        yhtiot_out.append({"isin": y["isin"], "nimi": y["nimi"], "ticker": t, "segmentit": y["segmentit"],
                           "tila": yhtio_tila(t, nyt), "signaalit": sigs, "tekninen": ta_tila.get(t)})

    etf_out = []
    for t, (et, d) in etf_sig.items():
        sj = sig_json(d, nyt, d.attrs["tunnus"], d.attrs["lahde"])
        sj["perhe"] = 5
        etf_out.append({"ticker": t, "nimi": et["nimi"], "segmentit": et["segmentit"] or "koko markkina",
                        "signaalit": [sj], "tekninen": ta_tila.get(t)})
    segmentit_out, seg_signaalit_out = [], []
    for seg in conf["segmentit"]:
        sid = seg["id"]
        idx, vaihe, suunta = seg_tila_hist[sid][-1]
        tot = [f for f in seg["perheet"] if (sid, f) in seg_perhe_sig]
        segmentit_out.append({"tunnus": sid, "nimi": seg["nimi"], "kaanneindeksi": idx,
                              "suunta": SUUNTA[suunta], "vaihe": VAIHE[vaihe],
                              "perheet": seg["perheet"], "lasketut_perheet": tot,
                              "kattavuus": f"{len(tot)}/{len(seg['perheet'])}"})
        for f in tot:
            for s in seg_perhe_sig[(sid, f)]:
                sj = sig_json(s, nyt, s.attrs["tunnus"], s.attrs["lahde"])
                sj["perhe"] = f
                sj["segmentti"] = sid
                seg_signaalit_out.append(sj)

    # --- ylitykset: vaiheen tai suunnan muutos edelliseen kauppapäivään ---
    ylitykset = []
    m_nyt, m_ed = hist.iloc[-1], hist.iloc[-2]
    if (m_nyt.markkina_vaihe, m_nyt.markkina_suunta) != (m_ed.markkina_vaihe, m_ed.markkina_suunta):
        ylitykset.append({"taso": "markkina", "kohde": "Koko tekoälymarkkina",
                          "ennen": f"{VAIHE[int(m_ed.markkina_vaihe)]} / {SUUNTA[int(m_ed.markkina_suunta)]}",
                          "jalkeen": f"{VAIHE[int(m_nyt.markkina_vaihe)]} / {SUUNTA[int(m_nyt.markkina_suunta)]}"})
    for seg in conf["segmentit"]:
        h = seg_tila_hist[seg["id"]]
        if h[-1][0] is None:
            continue
        if h[-1][1:] != h[-2][1:]:
            ylitykset.append({"taso": "segmentti", "kohde": f"{seg['id']} {seg['nimi']}",
                              "ennen": f"{VAIHE[h[-2][1]]} / {SUUNTA[h[-2][2]]}",
                              "jalkeen": f"{VAIHE[h[-1][1]]} / {SUUNTA[h[-1][2]]}"})
    for y in yhtiot_out:
        e, n = yhtio_tila(y["ticker"], ed), y["tila"]
        if e != n:
            ylitykset.append({"taso": "yritys", "kohde": f"{y['nimi']} ({y['ticker']})",
                              "ennen": f"{e['vaihe']} / {e['suunta']}", "jalkeen": f"{n['vaihe']} / {n['suunta']}"})

    JARJ = {v: k for k, v in VAIHE.items()}
    muutokset = ylitykset
    def on_ylitys(m):
        ev, es = m["ennen"].split(" / ")
        nv, ns = m["jalkeen"].split(" / ")
        # Yrityksen yksittäinen tarkkailusignaali näkyy A4:ssä, mutta syötteen kriteeriksi
        # yritystasolla vaaditaan vähintään varoitus.
        raja = 2 if m["taso"] == "yritys" else 1
        return JARJ[nv] >= raja and (JARJ[nv] > JARJ[ev] or ns != es)
    ylitykset = [m for m in muutokset if on_ylitys(m)]

    laskelma = {"parit": [{"segmentti": a, "perhe": f, "suunta": SUUNTA[su]} for a, f, su in parit_lab],
                "ylos": sum(1 for x in parit_lab if x[2] == 1), "alas": sum(1 for x in parit_lab if x[2] == -1),
                "yhteensa": len(parit_lab)}
    # markkinatason mittarit (arvo, z, tila) raporttia varten
    mittarit = []
    for d in rah + sent + markkina_etf:
        r = d.loc[nyt]
        mittarit.append({"tunnus": d.attrs.get("tunnus"), "nimi": d.attrs.get("nimi"),
                         "arvo": None if pd.isna(r["arvo"]) else round(float(r["arvo"]), 3),
                         "z": None if pd.isna(r["z"]) else round(float(r["z"]), 2),
                         "suunta": SUUNTA[int(r["suunta"])], "vaihe": VAIHE[int(r["tila"])],
                         "sarja": [None if pd.isna(v) else round(float(v), 4) for v in d["arvo"].reindex(paivat)]})
    markkina_out = {"kaanneindeksi": int(abs(m_nyt.markkina)), "suunta": SUUNTA[int(m_nyt.markkina_suunta)],
                    "vaihe": VAIHE[int(m_nyt.markkina_vaihe)],
                    "perhetilat": {}, "laskelma": laskelma}
    for f in sorted(TOTEUTETUT):
        su = [perhetila(v, nyt) for (sid, ff), v in seg_perhe_sig.items() if ff == f]
        if su:
            sm = int(np.sign(sum(su)))
            markkina_out["perhetilat"][str(f)] = {"nimi": PERHEET[f], "suunta": SUUNTA[sm],
                                                  "vaihe": VAIHE[1 if sm else 0]}
    paiva_str = data_paiva.date().isoformat()
    tulos = {"skeemaversio": SKEEMAVERSIO, "ajo_id": ajo_id, "luotu": luotu.isoformat(),
             "datapaiva": paiva_str, "markkina": markkina_out, "segmentit": segmentit_out,
             "segmenttisignaalit": seg_signaalit_out, "yhtiot": yhtiot_out, "etf": etf_out, "ylitykset": ylitykset, "vaihemuutokset": muutokset,
             "mittarit": mittarit, "huomiot": lokit + ["v0: toteutettu perheet 4, 5 ja 9; ISIN-tunnukset puuttuvat; kynnysarvot kalibroimatta."]}

    julkaistu = None
    if ylitykset:
        nimi = f"kaannepiste_{paiva_str}.json"
        p = os.path.join(tulosdir, nimi)
        sisalto = json.dumps(tulos, ensure_ascii=False, indent=1).encode()
        open(p, "wb").write(sisalto)
        open(p + ".sha256", "w").write(f"{hashlib.sha256(sisalto).hexdigest()}  {nimi}\n")
        julkaistu = nimi
    tila = {"skeemaversio": SKEEMAVERSIO, "ajopaiva": luotu.date().isoformat(), "luotu": luotu.isoformat(),
            "datapaiva": paiva_str, "ylityksia": len(ylitykset), "syote": julkaistu}
    json.dump(tila, open(os.path.join(tulosdir, "tila.json"), "w"), ensure_ascii=False, indent=1)

    raportti = tee_raportti(tulos, hist, conf, julkaistu)
    rp = os.path.join(tulosdir, f"raportti_{paiva_str}.html")
    open(rp, "w").write(raportti)
    # A4-PDF tulostusta varten (headless Chrome, jos saatavilla)
    import shutil, subprocess
    chrome = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
    if chrome:
        import re
        d = subprocess.run([chrome, "--headless=new", "--no-sandbox", "--disable-gpu", "--dump-dom", "file://" + rp],
                           capture_output=True, text=True, timeout=120)
        if d.returncode == 0 and 'class="sivu"' in d.stdout:
            valmis = re.sub(r'<script id="sovitus">.*?</script>', "", d.stdout, flags=re.S)
            open(rp, "w").write("<!DOCTYPE html>" + valmis)
        else:
            lokit.append("Sivulle sovitus epäonnistui")
        pdf = rp[:-5] + ".pdf"
        subprocess.run([chrome, "--headless=new", "--no-sandbox", "--disable-gpu", "--no-pdf-header-footer",
                        f"--print-to-pdf={pdf}", "file://" + rp], capture_output=True, timeout=120)
        if not os.path.exists(pdf):
            lokit.append("PDF:n teko epäonnistui")
    else:
        lokit.append("Chrome puuttuu, PDF jäi tekemättä")
    print(json.dumps({"raportti": rp, "syote": julkaistu, "ylityksia": len(ylitykset),
                      "markkina": markkina_out, "lokit": lokit}, ensure_ascii=False))


# ---------- A4-raportti ----------
KYNTTILAT = ("nieleva", "vasara", "tähdenlento", "doji")


def _luku(v):
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else float(v)


def rivikaavio(arvot, vaihe, leveys=330, korkeus=30):
    """Yhden rivin grafiikka: 130 pv aikasarja (alue nollasta) + nykytilan palkki asteikolla −100…+100.
    Mustavalkotulostettava: suunta = paikka nollaviivan ylä/alapuolella, vaihe = palkin täyttö."""
    sw, gx, gw = 200, 214, 116   # aikasarjan leveys, palkin alku ja leveys
    h = korkeus - 4
    y0 = 2 + h / 2
    def y(v): return y0 - (v / 100) * (h / 2)
    o = [f'<svg viewBox="0 0 {leveys} {korkeus}" width="100%" height="{korkeus}" preserveAspectRatio="none">']
    o.append(f'<line x1="0" x2="{sw}" y1="{y0}" y2="{y0}" class="nolla"/>')
    vals = [_luku(v) for v in arvot]
    if all(v is None for v in vals):
        o.append(f'<line x1="0" x2="{sw}" y1="{y0}" y2="{y0}" stroke="#bbb" stroke-dasharray="2 3"/>')
    else:
        n = len(vals)
        pts = [(sw * i / max(n - 1, 1), y(v if v is not None else 0)) for i, v in enumerate(vals)]
        alue = f"0,{y0} " + " ".join(f"{x:.1f},{yy:.1f}" for x, yy in pts) + f" {sw},{y0}"
        o.append(f'<polygon points="{alue}" class="alue"/>')
        o.append('<polyline points="' + " ".join(f"{x:.1f},{yy:.1f}" for x, yy in pts) + '" class="viiva"/>')
    # nykytilan palkki
    cx = gx + gw / 2
    o.append(f'<rect x="{gx}" y="{y0 - 6}" width="{gw}" height="12" class="kehys"/>')
    o.append(f'<line x1="{cx}" x2="{cx}" y1="{y0 - 9}" y2="{y0 + 9}" class="keski"/>')
    v = _luku(vals[-1]) if vals else None
    if v:
        w = abs(v) / 100 * gw / 2
        x = cx if v > 0 else cx - w
        luokka = {1: "tark", 2: "varo", 3: "vahv"}.get(vaihe, "tark")
        o.append(f'<rect x="{x:.1f}" y="{y0 - 5}" width="{w:.1f}" height="10" class="{luokka}"/>')
    o.append('</svg>')
    return "".join(o)


def kipinakaavio(arvot, leveys=200, korkeus=22):
    """Raakasarjan pieni viivakaavio (min–max-skaalaus), mustavalkoinen."""
    v = [x for x in arvot if x is not None]
    if len(v) < 2:
        return ""
    lo, hi = min(v), max(v)
    hi = hi if hi > lo else lo + 1
    n = len(arvot)
    pts = " ".join(f"{leveys * i / (n - 1):.1f},{2 + (korkeus - 4) * (1 - (x - lo) / (hi - lo)):.1f}"
                   for i, x in enumerate(arvot) if x is not None)
    return (f'<svg viewBox="0 0 {leveys} {korkeus}" width="100%" height="{korkeus}" preserveAspectRatio="none">'
            f'<polyline points="{pts}" class="viiva"/></svg>')


def tee_raportti(t, hist, conf, julkaistu):
    e = html.escape
    VJ = {"neutraali": 0, "tarkkailu": 1, "varoitus": 2, "vahvistettu": 3}
    NUOLI = {"ylös": "▲", "alas": "▼", "neutraali": ""}
    m = t["markkina"]
    n = len(hist)
    viikko = hist.iloc[-6] if n > 6 else hist.iloc[0]

    # ---- päivän tilanne (koodin muodostama, sääntöpohjainen teksti) ----
    seg_akt = [s for s in t["segmentit"] if VJ[s["vaihe"]] >= 1]
    if m["vaihe"] == "neutraali":
        otsikko = "Ei käänteen merkkejä koko tekoälymarkkinassa."
    else:
        otsikko = (f"Koko tekoälymarkkina: {m['vaihe']}, suunta {m['suunta']} "
                   f"(käänneindeksi {m['kaanneindeksi']}/100).")
    kommentit = []
    if seg_akt:
        kommentit.append(f"{len(seg_akt)}/7 segmenttiä on tarkkailussa tai ylempänä: " +
                         ", ".join(f"{s['nimi']} {NUOLI[s['suunta']]}" for s in seg_akt) + ".")
    varo = [s for s in t["segmentit"] if VJ[s["vaihe"]] >= 2]
    kommentit.append("Varoitustasolla: " + (", ".join(s["nimi"] for s in varo) if varo else
                     "ei yhtään segmenttiä (vaatii vähintään 3 indikaattoriperhettä samaan suuntaan).") )
    pt = m.get("perhetilat", {})
    if pt:
        kommentit.append("Perheet koko markkinassa: " + "; ".join(
            f"{v['nimi']} {v['vaihe'] if v['vaihe'] != 'neutraali' else 'neutraali'}"
            + (f" {NUOLI[v['suunta']]}" if v['suunta'] != 'neutraali' else "") for v in pt.values()) + ".")
    ero = int(hist["markkina"].iloc[-1] - viikko["markkina"])
    kommentit.append(f"Viikossa markkinan indeksi muuttui {ero:+d} pistettä (etumerkillinen asteikko, − = alas).")
    kaikki = [dict(s, kohde=f"Segmentti {s.get('segmentti')}") for s in t["segmenttisignaalit"]] + \
             [dict(sig, kohde=f"{x['ticker']} (ETF)") for x in t["etf"] for sig in x["signaalit"]] + \
             [dict(sig, kohde=y["nimi"]) for y in t["yhtiot"] for sig in y["signaalit"]]
    nahty, ajurit = set(), []
    for s in sorted([s for s in kaikki if s["vaihe"] != "neutraali" and s["z"] is not None], key=lambda s: -abs(s["z"])):
        if s["tunnus"] in nahty:
            continue
        nahty.add(s["tunnus"])
        ajurit.append(s)
    if ajurit:
        kommentit.append("Voimakkaimmat signaalit: " + "; ".join(
            f"{e(s['nimi'].split(' (')[0] if s['nimi'] else s['tunnus'])} (z {s['z']:+.1f})" for s in ajurit[:4]) + ".")
    ta = t["yhtiot"] + t["etf"]
    kuolema = [x["ticker"] for x in ta if x.get("tekninen") and any("kuoleman risti" in a for a in x["tekninen"]["tapahtumat"])]
    kulta = [x["ticker"] for x in ta if x.get("tekninen") and any("kultainen risti" in a for a in x["tekninen"]["tapahtumat"])]
    if kuolema or kulta:
        kommentit.append(f"Tekninen kuva: kuolemanristi 20 pv sisällä {len(kuolema)} kohteella"
                         + (f" ({', '.join(kuolema[:8])})" if kuolema else "")
                         + f", kultainen risti {len(kulta)}" + (f" ({', '.join(kulta)})" if kulta else "") + ".")
    yl = t["ylitykset"]
    kommentit.append(f"Kriteeriylityksiä {len(yl)}: " + ("syöte " + julkaistu + " tehty." if julkaistu else "syötettä ei tehty."))
    komm_html = "".join(f"<li>{c}</li>" for c in kommentit)

    # ---- kojelauta: mittaritaulu + segmenttiruudut + perhemerkit ----
    def mittari(arvo_s):
        # puoliympyrä −100 (vasen, alas) … +100 (oikea, ylös); osoitin etumerkilliseen arvoon
        cx, cy, r = 90, 80, 66
        def piste(v, rr):
            a = math.pi * (1 - (v + 100) / 200)
            return cx + rr * math.cos(a), cy - rr * math.sin(a)
        o = ['<svg viewBox="0 0 180 104" width="100%">']
        # vyöhykkeet: tarkkailualueet viivoitettuna, keskialue tyhjä
        for v0, v1, lk in ((-100, -1, "tark"), (1, 100, "tark")):
            x0, y0 = piste(v0, r); x1, y1 = piste(v1, r)
            x2, y2 = piste(v1, r - 14); x3, y3 = piste(v0, r - 14)
            o.append(f'<path d="M{x0:.1f},{y0:.1f} A{r},{r} 0 0 1 {x1:.1f},{y1:.1f} L{x2:.1f},{y2:.1f} A{r - 14},{r - 14} 0 0 0 {x3:.1f},{y3:.1f} Z" class="{lk}" opacity=".55"/>')
        x0, y0 = piste(-100, r); x1, y1 = piste(100, r)
        o.append(f'<path d="M{x0:.1f},{y0:.1f} A{r},{r} 0 0 1 {x1:.1f},{y1:.1f}" fill="none" stroke="#111" stroke-width="1.2"/>')
        for v, lab in ((-100, "−100"), (-50, ""), (0, "0"), (50, ""), (100, "+100")):
            xa, ya = piste(v, r); xb, yb = piste(v, r + 5)
            o.append(f'<line x1="{xa:.1f}" y1="{ya:.1f}" x2="{xb:.1f}" y2="{yb:.1f}" stroke="#111" stroke-width="1"/>')
            if lab:
                xt, yt = piste(v, r + 13)
                o.append(f'<text x="{xt:.1f}" y="{yt + 3:.1f}" text-anchor="middle" class="mk">{lab}</text>')
        o.append(f'<text x="{cx - r + 4}" y="{cy + 14}" class="mk">▼ alas</text><text x="{cx + r - 4}" y="{cy + 14}" text-anchor="end" class="mk">ylös ▲</text>')
        xn, yn = piste(arvo_s, r - 4)
        o.append(f'<line x1="{cx}" y1="{cy}" x2="{xn:.1f}" y2="{yn:.1f}" stroke="#111" stroke-width="3" stroke-linecap="round"/>')
        o.append(f'<circle cx="{cx}" cy="{cy}" r="5" fill="#111"/>')
        o.append('</svg>')
        return "".join(o)
    m_s = int(hist["markkina"].iloc[-1])
    ruudut = ""
    for sg in t["segmentit"]:
        vj = VJ[sg["vaihe"]]
        idx = "–" if sg["kaanneindeksi"] is None else f"{sg['kaanneindeksi']}"
        ruudut += (f"<div class='ruutu v{vj}'><div class='palkki'></div><div class='rn'>{sg['tunnus']} {e(sg['nimi'])}</div>"
                   f"<div class='ri'>{NUOLI[sg['suunta']] if sg['kaanneindeksi'] is not None else ''} {idx}</div>"
                   f"<div class='rv'>{'ei dataa' if sg['kaanneindeksi'] is None else e(sg['vaihe'])}</div></div>")
    merkit = "".join(f"<span class='merkki v{VJ[v['vaihe']]}'>{e(v['nimi'])} {NUOLI[v['suunta']]}</span>" for v in pt.values())
    yl_n = len(t["ylitykset"])
    avain = (f"<div class='avain'><span>Viikon muutos <b>{ero:+d}</b></span><span>Kriteeriylityksiä <b>{yl_n}</b></span>"
             f"<span>Kuolemanristejä <b>{len(kuolema)}</b> / kultaisia <b>{len(kulta)}</b></span>"
             f"<span>Vahvin signaali <b>{e(ajurit[0]['kohde']) + ' z ' + format(ajurit[0]['z'], '+.1f') if ajurit else '–'}</b></span></div>")
    kojelauta = (f"<div class='koje'><div class='kv'><div class='kvo'>Koko tekoälymarkkina</div>{mittari(m_s)}"
                 f"<div class='kvl'>{m['kaanneindeksi']} {NUOLI[m['suunta']]}</div><div class='kvv'>{e(m['vaihe'])}</div></div>"
                 f"<div class='ko'><div class='ruudut'>{ruudut}</div><div class='merkit'>Perheet: {merkit}</div></div></div>{avain}")

    # ---- graafinen indeksiosio ----
    rivit = [("Koko tekoälymarkkina", "markkina", VJ[m["vaihe"]], m["kaanneindeksi"], m["suunta"], m["vaihe"], "", True)]
    for s in t["segmentit"]:
        rivit.append((f"{s['tunnus']} {s['nimi']}", f"seg{s['tunnus']}", VJ[s["vaihe"]], s["kaanneindeksi"],
                      s["suunta"], s["vaihe"], s["kattavuus"], False))
    graf = ""
    for nimi, sar, vj, idx, su, va, kat, paa in rivit:
        arvo = "ei dataa" if idx is None else f"{idx} {NUOLI[su]}"
        graf += (f"<tr class='{'paa' if paa else ''}'><td class='nimi'>{e(nimi)}</td>"
                 f"<td class='graf'>{rivikaavio(hist[sar].astype(float).tolist(), vj)}</td>"
                 f"<td class='n arvo'>{arvo}</td><td>{e(va)}</td><td class='n'>{kat}</td></tr>")

    # ---- laskelma ----
    la = m.get("laskelma", {})
    sn = {x["id"]: x["nimi"] for x in conf["segmentit"]}
    def parinimi(x):
        return ("AI-ETF:t (koko markkina)" if x["segmentti"] == 0 else f"seg {x['segmentti']}") + f" · {PERHEET[x['perhe']]}"
    if la:
        suunta_sana = m["suunta"]
        osuvat = [parinimi(x) for x in la["parit"] if x["suunta"] == suunta_sana] if suunta_sana != "neutraali" else []
        maara = max(la["alas"], la["ylos"])
        laskelma_html = (f"<b>Tämän päivän laskelma:</b> segmentti × perhe -pareja on {la['yhteensa']}; niistä tarkkailussa alas {la['alas']} "
                         f"ja ylös {la['ylos']}. Koko markkinan indeksi = {maara} / {la['yhteensa']} = {m['kaanneindeksi']}"
                         + (f" (suunta {suunta_sana}). Parit: {e(', '.join(osuvat))}." if osuvat else ".")
                         + " Segmentin indeksi lasketaan samoin omista perheistään, esim. "
                         + "; ".join(f"{x['nimi']}: {len([1 for y in la['parit'] if y['segmentti'] == x['tunnus'] and y['suunta'] == x['suunta']]) if x['suunta'] != 'neutraali' else 0}"
                                     f" / {len([1 for y in la['parit'] if y['segmentti'] == x['tunnus']])} = {x['kaanneindeksi']}"
                                     for x in t["segmentit"] if x["kaanneindeksi"] is not None and x["vaihe"] != "neutraali")
                         + ". Rahoitus- ja sentimenttiperhe ovat markkinatason mittareita, joten ne lasketaan jokaiseen segmenttiin, jonka perheisiin ne kuuluvat.")
    else:
        laskelma_html = ""

    # ---- markkinatason mittarit ----
    mit_rivit = ""
    for x in t.get("mittarit", []):
        nimi = x["nimi"] or x["tunnus"]
        perhe = "Sentimentti" if x["tunnus"].startswith("F9") else ("Rahoitus" if x["tunnus"].startswith("F4") else "AI-ETF")
        zt = "" if x["z"] is None else f"{x['z']:+.1f}"
        arvo = "" if x["arvo"] is None else (f"{x['arvo'] * 100:+.1f} %" if perhe == "AI-ETF" else f"{x['arvo']:.2f}")
        mit_rivit += (f"<tr><td>{perhe}</td><td>{e(nimi)}</td><td class='graf2'>{kipinakaavio(x['sarja'])}</td>"
                      f"<td class='n'>{arvo}</td><td class='n'>{zt}</td>"
                      f"<td class='nw'>{NUOLI[x['suunta']]} {e(x['vaihe'])}</td></tr>")

    # ---- segmenttien toimijat ----
    seg_rivit = ""
    for sg in conf["segmentit"]:
        yht = [y["nimi"] for y in conf["yhtiot"] if sg["id"] in y["segmentit"]]
        etf = [x["ticker"] for x in conf.get("etf", []) if sg["id"] in x["segmentit"]]
        perh = ", ".join(f"{f} {PERHEET[f]}" + ("" if f in TOTEUTETUT else " (ei vielä)") for f in sg["perheet"])
        seg_rivit += (f"<tr><td class='nw'>{sg['id']} {e(sg['nimi'])}</td><td>{e(', '.join(yht)) or 'ei listattuja yhtiöitä; tila epäsuorista signaaleista'}"
                      f"{('<br><i>ETF:t: ' + e(', '.join(etf)) + '</i>') if etf else ''}</td><td>{e(perh)}</td></tr>")
    etf_m = [x["ticker"] for x in conf.get("etf", []) if not x["segmentit"]]
    if etf_m:
        seg_rivit += f"<tr><td class='nw'>Koko markkina</td><td><i>ETF:t: {e(', '.join(etf_m))}</i></td><td>5 Markkinan sisäinen rakenne</td></tr>"

    # ---- yksityiskohdat ----
    mu = t["vaihemuutokset"]
    yl_rivit = "".join(f"<tr><td>{e(y['taso'])}</td><td>{e(y['kohde'])}</td><td>{e(y['ennen'])}</td><td>{e(y['jalkeen'])}</td><td>{'kyllä' if y in yl else ''}</td></tr>" for y in mu) \
        or "<tr><td colspan='5'>Ei vaihemuutoksia edelliseen kauppapäivään.</td></tr>"
    sig_rivit = "".join(
        f"<tr><td>{e(s['kohde'])}</td><td>{s['perhe']}</td><td>{e(s['nimi'] or '')}</td>"
        f"<td class='n'>{s['z']:+.1f}</td><td class='nw'>{NUOLI[s['suunta']]} {e(s['suunta'])}</td>"
        f"<td>{'poikkeama' if s['syy'] == 'poikkeama' else 'muutosvauhti kääntyi'}</td><td><a href='{e(s['lahde'])}'>lähde</a></td></tr>"
        for s in ajurit) or "<tr><td colspan='7'>Ei tarkkailussa olevia signaaleja.</td></tr>"
    def pros(v): return "" if v is None else f"{v:+.0f} %"
    ta_rivit = ""
    for x in ta:
        tk = x.get("tekninen")
        if not tk or not tk["tapahtumat"]:
            continue
        kyn = [a for a in tk["tapahtumat"] if any(k in a for k in KYNTTILAT)]
        muut = [a for a in tk["tapahtumat"] if a not in kyn]
        ta_rivit += (f"<tr><td>{e(x['nimi'] if 'isin' in x else x['ticker'] + ' (ETF)')}</td><td class='nw'>{NUOLI.get(tk['trendi'] or 'neutraali')} {e(tk['trendi'] or '')}</td>"
                     f"<td class='n'>{tk['rsi14']:.0f}</td><td class='n'>{pros(tk['etaisyys_52vk_huipusta'])}</td>"
                     f"<td>{e('; '.join(muut))}</td><td>{e('; '.join(kyn)) or '–'}</td></tr>")
    ta_rivit = ta_rivit or "<tr><td colspan='6'>Ei teknisiä tapahtumia.</td></tr>"
    n_kyn = sum(1 for x in ta if x.get("tekninen") for a in x["tekninen"]["tapahtumat"] if any(k in a for k in KYNTTILAT))

    return f"""<!DOCTYPE html><html lang="fi"><head><meta charset="utf-8">
<title>Käännepiste {t['datapaiva']}</title>
<style>
@page {{ size: A4; margin: 0; }}
html, body {{ margin: 0; padding: 0; }}
body {{ font: 9.5pt/1.35 -apple-system, "Helvetica Neue", Arial, sans-serif; color:#111; background:#e9ecef; }}
.sivu {{ width: 210mm; height: 296mm; padding: 12mm; box-sizing: border-box; overflow: hidden; background: #fff;
         margin: 8mm auto; box-shadow: 0 1px 4px rgba(0,0,0,.2); page-break-after: always; break-after: page; }}
.sivu:last-of-type {{ page-break-after: auto; break-after: auto; }}
.sisus {{ width: 186mm; }}
@media print {{ html, body {{ background:#fff; width: 210mm; }} .sivu {{ margin: 0; box-shadow: none; }} }}
h1 {{ font-size: 15pt; margin: 0 0 1px; }} h2 {{ font-size: 10.5pt; margin: 12px 0 5px; border-bottom: 1.5px solid #111; padding-bottom: 2px; }}
.meta {{ color:#444; font-size: 8pt; margin-bottom: 8px; }}
.koje {{ display:flex; gap: 8px; align-items: stretch; }}
.kv {{ width: 58mm; border: 1.5px solid #111; border-radius: 4px; padding: 4px 6px; text-align:center; }}
.kvo {{ font-weight:700; font-size: 10pt; }} .kvl {{ font-size: 22pt; font-weight: 800; line-height: 1; margin-top: -4px; }} .kvv {{ font-size: 10pt; }}
svg .mk {{ font-size: 8px; fill:#333; }}
.ko {{ flex: 1; display:flex; flex-direction: column; gap: 6px; }}
.ruudut {{ display:grid; grid-template-columns: repeat(4, 1fr); gap: 5px; }}
.ruutu {{ border: 1px solid #888; border-radius: 3px; padding: 0 5px 4px; position: relative; overflow: hidden; }}
.ruutu .palkki {{ height: 6px; margin: 0 -5px 3px; }}
.ruutu.v1 .palkki {{ background: repeating-linear-gradient(45deg, #111 0 1.5px, #fff 1.5px 4px); }}
.ruutu.v2 .palkki {{ background: #666; }} .ruutu.v3 .palkki {{ background: #111; }}
.ruutu.v1, .ruutu.v2, .ruutu.v3 {{ border: 1.5px solid #111; }}
.rn {{ font-size: 7.5pt; line-height: 1.15; min-height: 2.3em; }} .ri {{ font-size: 15pt; font-weight: 800; line-height: 1.1; }} .rv {{ font-size: 7.5pt; color:#333; }}
.merkit {{ font-size: 8pt; }} .merkki {{ display:inline-block; border:1px solid #888; border-radius: 10px; padding: 1px 7px; margin: 0 3px 2px 0; }}
.merkki.v1 {{ border: 1.5px solid #111; font-weight: 700; background: repeating-linear-gradient(45deg, #ddd 0 1.5px, #fff 1.5px 4px); }}
.merkki.v2, .merkki.v3 {{ border: 1.5px solid #111; font-weight: 700; background:#ccc; }}
.avain {{ display:flex; justify-content: space-between; gap: 6px; margin-top: 6px; font-size: 8.5pt; border-top: 1px solid #111; border-bottom: 1px solid #111; padding: 3px 2px; }}
.tilanne {{ border: 1.5px solid #111; border-radius: 4px; padding: 8px 10px; }}
.tilanne .ots {{ font-size: 12.5pt; font-weight: 700; margin-bottom: 4px; }}
.tilanne ul {{ margin: 0; padding-left: 16px; }} .tilanne li {{ margin: 1px 0; }}
table {{ border-collapse: collapse; width:100%; font-size: 8.5pt; }}
th, td {{ border-bottom:1px solid #d0d0d0; padding:2px 4px; text-align:left; vertical-align:middle; }}
th {{ color:#444; font-weight:600; vertical-align: bottom; }} th.n {{ text-align: right; }} td.n {{ text-align:right; font-variant-numeric: tabular-nums; white-space: nowrap; }} td.nw {{ white-space: nowrap; }}
table.ind td {{ padding: 1px 4px; }} table.ind td.nimi {{ width: 42mm; }} table.ind td.graf {{ width: 92mm; }}
table.ind tr.paa td {{ font-weight: 700; border-bottom: 1.5px solid #111; }} td.arvo {{ font-size: 10pt; font-weight: 600; }}
svg .nolla {{ stroke:#111; stroke-width:.6; }} svg .alue {{ fill:#bdbdbd; }} svg .viiva {{ fill:none; stroke:#111; stroke-width:1; }}
svg .ak {{ font-size: 7px; fill:#555; }} svg .kehys {{ fill:#fff; stroke:#999; stroke-width:.6; }} svg .keski {{ stroke:#111; stroke-width:1; }}
svg .tark {{ fill: url(#viiru); stroke:#111; stroke-width:.8; }} svg .varo {{ fill:#555; stroke:#111; stroke-width:.8; }} svg .vahv {{ fill:#111; }}
.selite {{ display:grid; grid-template-columns: 1fr 1fr; gap: 4px 14px; font-size: 8pt; color:#222; margin-top: 6px; }}
.selite b {{ color:#111; }}
.huom {{ font-size: 8pt; color:#444; margin: 3px 0 4px; }}
.selite1 {{ font-size: 8pt; color:#222; margin-top: 6px; padding: 4px 6px; border-left: 2px solid #111; }}
table.mit td.graf2 {{ width: 48mm; }} table.mit td {{ padding: 1px 4px; }}
</style></head><body>
<svg width="0" height="0" style="position:absolute"><defs><pattern id="viiru" width="4" height="4" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="4" height="4" fill="#fff"/><line x1="0" y1="0" x2="0" y2="4" stroke="#111" stroke-width="1.4"/></pattern></defs></svg>
<section class="sivu"><div class="sisus">
<h1>Käännepiste · heikot signaalit</h1>
<div class="meta">Data {t['datapaiva']} (USA:n pörssin sulkemiseen asti) · ajettu {e(t['luotu'][:16].replace('T', ' '))} UTC · vain julkista dataa · tarkkailutieto, ei sijoitusneuvontaa</div>
{kojelauta}
<h2>Käänneindeksit</h2>
<table class="ind"><tr><th>Taso</th><th>Viimeiset {n} kauppapäivää &nbsp;|&nbsp; nyt (−100 … 0 … +100)</th><th class="n">Indeksi</th><th>Vaihe</th><th class="n">Perheitä</th></tr>{graf}</table>
<div class="selite">
<div><b>Käänneindeksi 0–100</b> kertoo, kuinka suuri osa lasketuista indikaattoriperheistä on tarkkailussa samaan suuntaan. Grafiikassa nollaviivan yläpuoli = käänne ylös, alapuoli = käänne alas. ▲ ylös, ▼ alas.</div>
<div><b>Palkki</b> näyttää nykytilan: tyhjä = neutraali, viivoitettu = tarkkailu, harmaa = varoitus, musta = vahvistettu. Perheitä = laskettuja perheitä / segmentin perheistä.</div>
<div><b>Tarkkailu:</b> indikaattori yli 2 keskihajontaa omasta 3 v historiastaan tai sen muutosvauhti kääntynyt ja pysynyt 5 pv.</div>
<div><b>Varoitus:</b> vähintään 3 perhettä tarkkailussa samaan suuntaan. <b>Vahvistettu:</b> varoitus pysynyt 20 kauppapäivää ja kurssitrendi kääntynyt samaan suuntaan. Koko markkina: varoitus, kun ≥ 3 segmenttiä varoituksessa.</div>
</div>
<div class="selite1">{laskelma_html}</div>
<h2>Markkinatason mittarit: rahoitus, sentimentti (VIX) ja AI-ETF:t</h2>
<table class="mit"><tr><th>Perhe</th><th>Mittari</th><th>130 pv</th><th class="n">Arvo</th><th class="n">z</th><th>Tila</th></tr>{mit_rivit}</table>
<div class="huom">z = poikkeama sarjan omasta 3 vuoden historiasta keskihajontoina. Riskilisän ja VIXin nousu tulkitaan käänteeksi alas. ETF:ien arvo on 63 pv tuotto-ero S&amp;P 500:aan.</div>
</div></section>
<section class="sivu"><div class="sisus">
<h1>Käännepiste · erittelyt {t['datapaiva']}</h1>
<div class="tilanne"><div class="ots">{e(otsikko)}</div><ul>{komm_html}</ul></div>
<h2>Päivän vaihemuutokset</h2>
<div class="huom">Kriteeriylitys = segmentti tai markkina nousee tarkkailuun tai ylemmäs tai vaihtaa suuntaa; yrityksellä vaaditaan varoitus.</div>
<table><tr><th>Taso</th><th>Kohde</th><th>Ennen</th><th>Nyt</th><th>Kriteeriylitys</th></tr>{yl_rivit}</table>
<h2>Tarkkailussa olevat signaalit (voimakkain ensin)</h2>
<table><tr><th>Kohde</th><th>Perhe</th><th>Signaali</th><th class="n">z</th><th>Suunta</th><th>Peruste</th><th>Lähde</th></tr>{sig_rivit}</table>
<h2>Kattavuus ja rajoitukset (v0)</h2>
<div class="huom">Lasketut perheet: 4 Rahoitus (FRED, ICE BofA -luottoriskilisät), 5 Markkinan sisäinen rakenne (Yahoo Finance päiväkurssit, 36 yhtiötä ja 8 AI-ETF:ää: AIQ, BOTZ, CHAT, ARTY koko markkinassa, SMH ja SOXX infrassa, IGV sovelluksissa, GRID energiassa) ja 9 Markkinasentimentti (VIX, VIX/VIX3M). Perheet 1–3 ja 6–8 puuttuvat vielä, joten segmenteissä 1 ja 2 ei ole dataa ja varoitus on mahdollinen vain segmenteissä 5 ja 7. Kynnykset ovat kalibroimattomia. Ei-USD-osakkeiden suhteellinen vahvuus sisältää valuuttavaikutuksen. {' '.join(e(h) for h in t['huomiot'])}</div>
</div></section>
<section class="sivu"><div class="sisus">
<h1>Käännepiste · tekninen analyysi {t['datapaiva']}</h1>
<div class="huom">Ristit 20 ja MACD-käänteet 5 kauppapäivän sisältä; trendi = kurssi 200 pv keskiarvon ylä- tai alapuolella. Kynttilät viimeiseltä päiväkynttilältä, vain jos edeltävä 10 pv trendi on yli 3 % (doji yli 6 %). Kynttiläkuvioita tänään: {n_kyn}. Tekninen analyysi on taustatietoa; volyymipiikki voi nostaa yhtiön tarkkailuun.</div>
<table><tr><th>Kohde</th><th>Trendi</th><th class="n">RSI</th><th class="n">52 vk huipusta</th><th>Ristit, MACD, RSI, volyymi</th><th>Kynttilä</th></tr>{ta_rivit}</table>
<h2>Segmenttien toimijat ja indikaattoriperheet</h2>
<table><tr><th>Segmentti</th><th>Seuratut yhtiöt ja ETF:t</th><th>Perheet</th></tr>{seg_rivit}</table>
</div></section>
<script id="sovitus">
document.querySelectorAll('.sivu .sisus').forEach(function (el) {{
  var mm = 3.7795, vara = 273 * mm, z = 1;
  for (var i = 0; i < 8; i++) {{
    el.style.zoom = z.toString(); el.style.width = (186 / z) + 'mm';
    var h = el.getBoundingClientRect().height;
    if (z === 1 && h <= vara) break;
    var uusi = Math.min(1, z * Math.sqrt(vara / h));
    if (Math.abs(uusi - z) < 0.002 && h <= vara) break;
    z = uusi;
  }}
  while (el.getBoundingClientRect().height > vara && z > 0.4) {{ z -= 0.005; el.style.zoom = z.toString(); el.style.width = (186 / z) + 'mm'; }}
  if (z === 1) {{ el.style.zoom = ''; el.style.width = ''; }} else {{ el.style.zoom = (Math.floor(z * 1000) / 1000).toString(); }}
}});
</script>
</body></html>"""


if __name__ == "__main__":
    main()
