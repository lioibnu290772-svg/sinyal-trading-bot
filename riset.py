"""
Riset kualitas sinyal (dijalankan di GitHub Actions, hasil ditulis ke riset_hasil.txt).

1) Rekap LIVE: sinyal yang benar-benar terkirim 7 hari terakhir + yang di-abort / dilewati.
2) Backtest grid XAU 15m (data Yahoo 60 hari, candle lengkap) dengan walk-forward 3 bagian:
   variasi BB, RSI, ADX, filter tren timeframe atas, konfirmasi candle, SL, jeda setelah SL beruntun,
   dan cara entry (langsung di close vs. telat 1 candle seperti kondisi live).
3) Uji singkat kripto (Coinbase 60 hari).
"""
import json
import math
import subprocess
import sys
import time
from collections import defaultdict

import sinyal as S

OUT = []


def p(*a):
    s = " ".join(str(x) for x in a)
    print(s)
    OUT.append(s)


# ---------------------------------------------------------------- data
def yahoo_15m_60d(sym="GC=F"):
    d = S.http_json(f"https://query2.finance.yahoo.com/v8/finance/chart/{sym}?range=60d&interval=15m")
    r = d["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    mkt = r["meta"].get("regularMarketTime", time.time())
    c = [(int(t), float(o), float(h), float(l), float(x)) for t, o, h, l, x in
         zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"])
         if None not in (o, h, l, x) and int(t) % 900 == 0]
    return [x for x in c if x[0] + 900 <= mkt]          # hanya candle yang datanya sudah lengkap


def coinbase_15m(sym, hari=60):
    akhir = int(time.time()) // 900 * 900
    awal = akhir - hari * 86400
    out = {}
    t = awal
    while t < akhir:
        t2 = min(t + 299 * 900, akhir)
        a = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
        b = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t2))
        try:
            d = S.http_json(f"https://api.exchange.coinbase.com/products/{sym}/candles?granularity=900&start={a}&end={b}")
            for x in d:
                out[int(x[0])] = (int(x[0]), float(x[3]), float(x[2]), float(x[1]), float(x[4]))
        except Exception as e:
            print("coinbase gagal", sym, a, e)
        t = t2
        time.sleep(0.25)
    c = sorted(out.values())
    return [x for x in c if x[0] + 900 <= time.time()]


# ---------------------------------------------------------------- indikator tambahan
def ema(x, n):
    out, prev, k = [], None, 2 / (n + 1)
    for v in x:
        prev = v if prev is None else prev + k * (v - prev)
        out.append(prev)
    return out


STEP = 900   # detik per candle sinyal (900 = 15m, 300 = 5m)
TP_FRAC = 1.0   # TP = sekian bagian jarak entry ke tengah band


def htf_features(c):
    """Fitur 15m, 1 jam & 4 jam (hanya dari bar yang sudah tutup) untuk tiap bar sinyal."""
    m15 = S.resample(c, 900)
    e15 = ema([x[4] for x in m15], 50)
    h1 = S.resample(c, 3600)
    cl1 = [x[4] for x in h1]
    e50, e200 = ema(cl1, 50), ema(cl1, 200)
    r1 = S.rsi(cl1, 14)
    h4 = S.resample(c, 14400)
    cl4 = [x[4] for x in h4]
    e50_4 = ema(cl4, 50)
    feats = []
    j = -1
    j4 = -1
    jm = -1
    for x in c:
        tend = x[0] + STEP
        while jm + 1 < len(m15) and m15[jm + 1][0] + 900 <= tend:
            jm += 1
        while j + 1 < len(h1) and h1[j + 1][0] + 3600 <= tend:
            j += 1
        while j4 + 1 < len(h4) and h4[j4 + 1][0] + 14400 <= tend:
            j4 += 1
        if j < 205 or j4 < 55:
            feats.append(None)
            continue
        feats.append(dict(
            c1=cl1[j], e50=e50[j], e200=e200[j], slope50=e50[j] - e50[j - 5], rsi1=r1[j],
            c4=cl4[j4], e50_4=e50_4[j4], slope15=(e15[jm] - e15[jm - 5]) if jm >= 55 else 0.0,
        ))
    return feats


# ---------------------------------------------------------------- kandidat sinyal
def kandidat(c, bb, rsi_len, os_, mode):
    t = [x[0] for x in c]; o = [x[1] for x in c]; h = [x[2] for x in c]; l = [x[3] for x in c]; cl = [x[4] for x in c]
    basis = S.sma(cl, S.BB_LEN); sd = S.stdev(cl, S.BB_LEN)
    up = [None if b is None else b + bb * s for b, s in zip(basis, sd)]
    lo = [None if b is None else b - bb * s for b, s in zip(basis, sd)]
    r = S.rsi(cl, rsi_len)
    atr = S.rma(S.true_range(h, l, cl), S.ATR_LEN)
    ax = S.adx(h, l, cl, S.ADX_LEN)
    res = []
    for i in range(60, len(c) - 2):
        if None in (lo[i], lo[i - 1], up[i], up[i - 1], r[i], atr[i], ax[i]):
            continue
        rs3 = [v for v in r[i - 2:i + 1] if v is not None]
        if mode == "wick":
            bpx = (l[i] < lo[i] or cl[i - 1] < lo[i - 1]) and cl[i] > lo[i]
            spx = (h[i] > up[i] or cl[i - 1] > up[i - 1]) and cl[i] < up[i]
        else:
            bpx = cl[i - 1] < lo[i - 1] and cl[i] > lo[i]
            spx = cl[i - 1] > up[i - 1] and cl[i] < up[i]
        side = 0
        if bpx and min(rs3) < os_:
            side = 1
        elif spx and max(rs3) > 100 - os_:
            side = -1
        if not side:
            continue
        res.append(dict(i=i, t=t[i], side=side, cl=cl[i], op=o[i], tp=basis[i], atr=atr[i], adx=ax[i],
                        jam=time.gmtime(t[i] + STEP + 7 * 3600).tm_hour))
    return res


def hasil(c, s, sl_mult, entry_mode, biaya, horizon=16, tunda=1):
    """R hasil satu sinyal. entry_mode: 'close' (langsung) atau 'telat' (masuk di close candle berikutnya)."""
    i, d = s["i"], s["side"]
    e0 = s["cl"]
    sl = e0 - d * sl_mult * s["atr"]
    if (s["tp"] - e0) * d <= 0.2 * abs(e0 - sl):
        return None
    tp = e0 + (s["tp"] - e0) * TP_FRAC
    start = i + 1
    e = e0
    if entry_mode == "telat":
        if i + tunda >= len(c):
            return None
        for nb in c[i + 1:i + tunda + 1]:
            # candle sesudahnya sudah menyentuh TP atau SL -> sinyal tidak bisa diambil
            if (nb[2] >= tp if d == 1 else nb[3] <= tp) or (nb[3] <= sl if d == 1 else nb[2] >= sl):
                return None
        e = c[i + tunda][4]
        if (e - e0) * d > 0.4 * (tp - e0) * d:      # harga sudah lari >40% ke TP -> dilewati
            return None
        start = i + tunda + 1
    risk = abs(e - sl)
    if risk <= 0:
        return None
    akhir = min(i + horizon, len(c) - 1)
    for k in range(start, akhir + 1):
        if (c[k][3] <= sl) if d == 1 else (c[k][2] >= sl):
            return -1.0 - biaya / risk
        if (c[k][2] >= tp) if d == 1 else (c[k][3] <= tp):
            return (tp - e) * d / risk - biaya / risk
    return (c[akhir][4] - e) * d / risk - biaya / risk


def lolos_filter(s, f, ft):
    d = s["side"]
    if s["adx"] >= f["adx"]:
        return False
    if f["warna"] and ((s["cl"] - s["op"]) * d <= 0):
        return False
    if f["sesi"] == "tanpa_us_buka" and s["jam"] in (19, 20, 21, 22):
        return False
    if f["sesi"] == "tanpa_asia" and 0 <= s["jam"] < 7:
        return False
    if f["htf"] != "none":
        x = ft[s["i"]]
        if x is None:
            return False
        if f["htf"] == "ema50" and (x["c1"] - x["e50"]) * d < 0:
            return False
        if f["htf"] == "ema200" and (x["c1"] - x["e200"]) * d < 0:
            return False
        if f["htf"] == "slope50" and x["slope50"] * d < 0:
            return False
        if f["htf"] == "slope15" and x["slope15"] * d < 0:
            return False
        if f["htf"] == "slope_keduanya" and (x["slope50"] * d < 0 or x["slope15"] * d < 0):
            return False
        if f["htf"] == "ema50_4h" and (x["c4"] - x["e50_4"]) * d < 0:
            return False
        if f["htf"] == "rsi1h" and ((x["rsi1"] >= 50) if d == 1 else (x["rsi1"] <= 50)):
            return False
        if f["htf"] == "anti_ekstrem":   # jangan lawan tren kuat: buy ditolak bila 1h jauh di bawah ema50 (& sebaliknya)
            jarak = (x["c1"] - x["e50"]) / max(s["atr"], 1e-9)
            if jarak * d < -6:
                return False
    return True


def simulasi(c, cands, outc, f, cd, streak, ft):
    """Pilih sinyal berurutan dengan cooldown & jeda setelah SL beruntun. outc: dict i -> R (atau None)."""
    dipilih = []
    last_i = -10 ** 9
    jeda_sampai = -1
    beruntun = 0
    for s in cands:
        i = s["i"]
        if i <= jeda_sampai or i - last_i <= cd:
            continue
        if not lolos_filter(s, f, ft):
            continue
        r = outc.get(i)
        if r is None:
            continue
        dipilih.append((s["t"], r))
        last_i = i
        if r <= -0.99:
            beruntun += 1
            if streak and beruntun >= streak[0]:
                jeda_sampai = i + streak[1]
                beruntun = 0
        else:
            beruntun = 0
    return dipilih


def metrik(dip, hari):
    n = len(dip)
    if not n:
        return dict(n=0, per_hari=0, wr=0, avg=0, total=0, pf=0, maxL=0, dd=0)
    rs = [r for _, r in dip]
    w = sum(1 for r in rs if r > 0)
    gp = sum(r for r in rs if r > 0); gl = -sum(r for r in rs if r < 0)
    maxL = cur = 0
    for r in rs:
        cur = cur + 1 if r <= -0.99 else 0
        maxL = max(maxL, cur)
    eq = pk = dd = 0.0
    for r in rs:
        eq += r; pk = max(pk, eq); dd = max(dd, pk - eq)
    return dict(n=n, per_hari=n / hari, wr=w / n * 100, avg=sum(rs) / n, total=sum(rs),
                pf=gp / gl if gl else 99, maxL=maxL, dd=dd)


def grid(nama, c, biaya, kecil=False):
    ft = htf_features(c)
    t0, t1 = c[0][0], c[-1][0]
    hari_total = len({time.strftime("%Y-%m-%d", time.gmtime(x[0] + 7 * 3600)) for x in c if time.gmtime(x[0] + 7 * 3600).tm_wday < 5})
    t_hold = t0 + (t1 - t0) * 0.75                      # 25% terakhir = data uji, TIDAK dipakai memilih
    batas = [t0 + (t_hold - t0) * k / 3 for k in range(4)]
    def hari_di(a, b):
        return max(1, len({time.strftime("%Y-%m-%d", time.gmtime(x[0] + 7 * 3600)) for x in c
                           if a <= x[0] < b and time.gmtime(x[0] + 7 * 3600).tm_wday < 5}))
    hari_fold = [hari_di(batas[k], batas[k + 1]) for k in range(3)]
    hari_hold = hari_di(t_hold, t1 + 1)
    hasil_semua = []
    bbs = [1.8, 2.0, 2.2]
    rsis = [7, 14]
    oss = [25, 30]
    modes = ["wick", "close"]
    adxs = [20, 25, 30, 99]
    htfs = ["none", "ema50", "ema200", "slope50", "ema50_4h", "rsi1h", "anti_ekstrem"]
    warnas = [0, 1]
    sls = [1.5, 2.0, 2.5, 3.0]
    streaks = [None, (2, 16), (2, 32)]
    sesis = ["all", "tanpa_us_buka", "tanpa_asia"]
    entries = ["close", "telat"]
    cds = [2]
    if kecil:
        bbs, rsis, oss, sesis, cds = [1.8, 2.0], [7, 14], [30], ["all"], [2]
        htfs = ["none", "ema50", "ema200", "slope50", "rsi1h"]
        streaks = [None, (2, 16)]
    for bb in bbs:
        for rl in rsis:
            for os_ in oss:
                for mode in modes:
                    cands = kandidat(c, bb, rl, os_, mode)
                    for em in entries:
                        for slm in sls:
                            outc = {s["i"]: hasil(c, s, slm, em, biaya) for s in cands}
                            for adx_ in adxs:
                                for htf in htfs:
                                    for wr in warnas:
                                        for ses in sesis:
                                            f = dict(adx=adx_, htf=htf, warna=wr, sesi=ses)
                                            for st in streaks:
                                                for cd in cds:
                                                    dip = simulasi(c, cands, outc, f, cd, st, ft)
                                                    folds = []
                                                    for k in range(3):
                                                        part = [x for x in dip if batas[k] <= x[0] < batas[k + 1]]
                                                        folds.append(metrik(part, hari_fold[k]))
                                                    latih = [x for x in dip if x[0] < t_hold]
                                                    m = metrik(latih, sum(hari_fold))
                                                    hold = metrik([x for x in dip if x[0] >= t_hold], hari_hold)
                                                    hasil_semua.append(dict(bb=bb, rsi=rl, os=os_, mode=mode, entry=em, sl=slm,
                                                                            adx=adx_, htf=htf, warna=wr, sesi=ses, streak=st, cd=cd,
                                                                            m=m, folds=folds, hold=hold))
    return hasil_semua, hari_total


def fmt_cfg(x):
    st = "-" if not x["streak"] else f"{x['streak'][0]}SL->{x['streak'][1] // 4}j"
    return (f"bb{x['bb']} rsi{x['rsi']}/{x['os']} {x['mode']:5s} entry={x['entry']:5s} SL{x['sl']} adx<{x['adx']} "
            f"htf={x['htf']} warna={x['warna']} sesi={x['sesi']} jeda={st} cd{x['cd']}")


def fmt_m(m):
    return (f"n={m['n']:3d} ({m['per_hari']:.1f}/hr) WR {m['wr']:4.1f}% avg {m['avg']:+.3f}R PF {m['pf']:.2f} "
            f"tot {m['total']:+.1f}R maxSLberuntun {m['maxL']} DD {m['dd']:.1f}R")


def laporan(nama, hs, hari, min_hari=2.5, max_hari=7.0):
    p(f"\n===== {nama}: {len(hs)} konfigurasi diuji, {hari} hari bursa =====")
    def cari(pred):
        return [x for x in hs if pred(x)]
    # konfigurasi live sekarang
    for x in hs:
        if (x["bb"], x["rsi"], x["os"], x["mode"], x["sl"], x["adx"], x["htf"], x["warna"], x["sesi"], x["streak"], x["cd"]) == \
           (1.8, 7, 30, "wick", 2.0, 30, "none", 0, "all", None, 2):
            p(f"LIVE SEKARANG [{x['entry']}] latih: {fmt_m(x['m'])}")
            p("   per bagian: " + " | ".join(f"{f['avg']:+.3f}R n{f['n']}" for f in x["folds"]))
            p(f"   UJI (25% terakhir): {fmt_m(x['hold'])}")
    kandidat_ok = cari(lambda x: min_hari <= x["m"]["per_hari"] <= max_hari and x["entry"] == "telat"
                       and all(f["n"] >= 8 and f["avg"] > 0 for f in x["folds"]))
    p(f"\nKonfigurasi (entry telat, {min_hari}-{max_hari} sinyal/hari) yang untung di SEMUA 3 bagian waktu: {len(kandidat_ok)}")
    skor = lambda x: min(f["avg"] for f in x["folds"]) * math.sqrt(x["m"]["n"]) - 0.02 * x["m"]["maxL"]
    top = sorted(kandidat_ok, key=skor, reverse=True)
    if top:
        uji_pos = sum(1 for x in top[:25] if x["hold"]["avg"] > 0)
        p(f"Dari 25 teratas, yang tetap untung di data UJI: {uji_pos}/25 ; rata-rata UJI {sum(x['hold']['avg'] for x in top[:25]) / len(top[:25]):+.3f}R")
    for x in top[:25]:
        p(fmt_cfg(x))
        p("   latih: " + fmt_m(x["m"]) + " | bagian: " + " ".join(f"{f['avg']:+.2f}" for f in x["folds"]))
        p("   UJI  : " + fmt_m(x["hold"]))
    # dampak tiap filter (rata-rata semua konfigurasi entry telat)
    p("\nDampak rata-rata tiap pilihan di data UJI (entry telat, konfigurasi lain dirata-rata):")
    for key in ("bb", "rsi", "os", "mode", "sl", "adx", "htf", "warna", "sesi", "streak", "cd"):
        grup = defaultdict(list)
        for x in hs:
            if x["entry"] == "telat" and x["m"]["n"] >= 20:
                grup[str(x[key])].append(x["hold"] if x["hold"]["n"] else x["m"])
        baris = []
        for k, ms in grup.items():
            baris.append(f"{k}: avg {sum(m['avg'] for m in ms) / len(ms):+.3f}R, {sum(m['per_hari'] for m in ms) / len(ms):.1f}/hr, "
                         f"maxSL {sum(m['maxL'] for m in ms) / len(ms):.1f}")
        p(f"  {key:6s} -> " + " | ".join(baris))


# ---------------------------------------------------------------- rekap live
def rekap_live():
    p("===== REKAP LIVE (sinyal benar-benar terkirim) =====")
    st = json.load(open(S.STATE_FILE))
    batal = set(st.get("batal", []))
    hs = subprocess.run(["git", "log", "--format=%H %ct", "--", "state.json"], capture_output=True, text=True).stdout.split("\n")
    lewat = set()
    for line in hs:
        if not line.strip():
            continue
        h = line.split()[0]
        try:
            d = json.loads(subprocess.run(["git", "show", f"{h}:state.json"], capture_output=True, text=True).stdout)
        except Exception:
            continue
        for k, v in d.items():
            if k.startswith("lewat|") and isinstance(v, int):
                lewat.add((k[6:], v))
    p(f"Sinyal di-ABORT (data candle berubah): {len(batal)}")
    for b in sorted(batal, key=lambda x: int(x.split('|')[2])):
        sym, tf, t = b.split("|")
        p(f"   {time.strftime('%d/%m %H:%M', time.gmtime(int(t) + S.TF_DETIK[tf] + 7 * 3600))} WIB {sym} {tf}")
    p(f"Sinyal DILEWATI karena basi (>20 menit saat terdeteksi): {len(lewat)}")
    for k, t in sorted(lewat, key=lambda x: x[1]):
        sym, tf = k.split("|")
        p(f"   {time.strftime('%d/%m %H:%M', time.gmtime(t + S.TF_DETIK[tf] + 7 * 3600))} WIB {sym} {tf}")
    # hasil sinyal terkirim (sama seperti /rekap, tanpa kirim Telegram)
    kirim_asli = S.kirim
    pesan = []
    S.kirim = lambda text, balas_ke=None: pesan.append(text)
    try:
        S.kirim_rangkuman(hari=7)
    finally:
        S.kirim = kirim_asli
    for m in pesan:
        for line in m.split("\n"):
            p("   " + line)


def uji_target(nama, c, biaya, daftar, cd_default=2):
    """Bandingkan beberapa konfigurasi tertentu: per bagian waktu, data UJI, sinyal/hari, SL beruntun."""
    ft = htf_features(c)
    t0, t1 = c[0][0], c[-1][0]
    t_hold = t0 + (t1 - t0) * 0.75
    batas = [t0 + (t_hold - t0) * k / 3 for k in range(4)]
    def hari_di(a, b):
        return max(1, len({time.strftime("%Y-%m-%d", time.gmtime(x[0] + 7 * 3600)) for x in c
                           if a <= x[0] < b and time.gmtime(x[0] + 7 * 3600).tm_wday < 5}))
    hf = [hari_di(batas[k], batas[k + 1]) for k in range(3)]
    hh = hari_di(t_hold, t1 + 1)
    p(f"\n===== TARGET {nama}: {len(c)} candle, {sum(hf) + hh} hari =====")
    cache = {}
    for label, k in daftar:
        kk = (k["bb"], k["rsi"], k["os"], k["mode"])
        if kk not in cache:
            cache[kk] = kandidat(c, *kk)
        cands = cache[kk]
        for em in ("telat", "close"):
            outc = {s_["i"]: hasil(c, s_, k["sl"], em, biaya) for s_ in cands}
            f = dict(adx=k["adx"], htf=k["htf"], warna=k["warna"], sesi=k.get("sesi", "all"))
            dip = simulasi(c, cands, outc, f, k.get("cd", cd_default), k.get("streak"), ft)
            folds = [metrik([x for x in dip if batas[j] <= x[0] < batas[j + 1]], hf[j]) for j in range(3)]
            hold = metrik([x for x in dip if x[0] >= t_hold], hh)
            semua = metrik(dip, sum(hf) + hh)
            lat = " ".join("%+.2f" % f_["avg"] for f_ in folds)
            p(f"{label:28s} [{em:5s}] latih {lat} | "
              f"UJI {hold['avg']:+.3f}R n{hold['n']} WR{hold['wr']:.0f}% maxSL{hold['maxL']} | "
              f"SEMUA {semua['avg']:+.3f}R {semua['per_hari']:.1f}/hr WR{semua['wr']:.0f}% PF{semua['pf']:.2f} "
              f"maxSL{semua['maxL']} DD{semua['dd']:.1f}R tot{semua['total']:+.1f}R")


def yahoo_5m_60d(sym="GC=F"):
    d = S.http_json(f"https://query2.finance.yahoo.com/v8/finance/chart/{sym}?range=60d&interval=5m")
    r = d["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    mkt = r["meta"].get("regularMarketTime", time.time())
    c = [(int(t), float(o), float(h), float(l), float(x)) for t, o, h, l, x in
         zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"])
         if None not in (o, h, l, x) and int(t) % 300 == 0]
    return [x for x in c if x[0] + 300 <= mkt]


def binance_5m(sym="PAXGUSDT", hari=60):
    out = {}
    awal = (int(time.time()) - hari * 86400) * 1000
    for host in ("data-api.binance.vision", "api.binance.com", "api.binance.us"):
        out = {}
        t = awal
        try:
            while True:
                d = S.http_json(f"https://{host}/api/v3/klines?symbol={sym}&interval=5m&startTime={t}&limit=1000", tries=2)
                if not d:
                    break
                for x in d:
                    out[int(x[0]) // 1000] = (int(x[0]) // 1000, float(x[1]), float(x[2]), float(x[3]), float(x[4]))
                t = int(d[-1][0]) + 300000
                if len(d) < 1000:
                    break
                time.sleep(0.2)
            if out:
                p(f"   sumber {sym}: {host} ({len(out)} candle)")
                break
        except Exception as e:
            p(f"   {host} gagal: {e}")
    c = sorted(out.values())
    return [x for x in c if x[0] + 300 <= time.time()]


def coinbase_5m(sym="PAXG-USD", hari=60):
    akhir = int(time.time()) // 300 * 300
    awal = akhir - hari * 86400
    out = {}
    t = awal
    gagal = 0
    while t < akhir:
        t2 = min(t + 299 * 300, akhir)
        a = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
        b = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t2))
        try:
            for x in S.http_json(f"https://api.exchange.coinbase.com/products/{sym}/candles?granularity=300&start={a}&end={b}", tries=2):
                out[int(x[0])] = (int(x[0]), float(x[3]), float(x[2]), float(x[1]), float(x[4]))
        except Exception as e:
            gagal += 1
            if gagal > 3:
                p(f"   coinbase {sym} gagal: {e}")
                return []
        t = t2
        time.sleep(0.2)
    c = sorted(out.values())
    return [x for x in c if x[0] + 300 <= time.time()]


def jam_bursa(c):
    """Hanya jam pasar emas buka (Senin-Jumat, bukan jeda harian 04:00-05:00 WIB) supaya sebanding dengan XAU."""
    out = []
    for x in c:
        g = time.gmtime(x[0])
        wib = time.gmtime(x[0] + 7 * 3600)
        if g.tm_wday == 5 or (g.tm_wday == 6 and g.tm_hour < 22) or (g.tm_wday == 4 and g.tm_hour >= 21):
            continue
        if wib.tm_hour == 4:
            continue
        out.append(x)
    return out


def riset_5m(nama, c, biaya, tunda_list, horizon=24):
    """Grid fokus untuk 5m. Pilih konfigurasi hanya dari 75% data awal, lalu cek di 25% terakhir (UJI)."""
    global STEP
    STEP = 300
    ft = htf_features(c)
    t0, t1 = c[0][0], c[-1][0]
    t_hold = t0 + (t1 - t0) * 0.75
    batas = [t0 + (t_hold - t0) * k / 3 for k in range(4)]
    def hari_di(a, b):
        return max(1, len({time.strftime("%Y-%m-%d", time.gmtime(x[0] + 7 * 3600)) for x in c
                           if a <= x[0] < b and time.gmtime(x[0] + 7 * 3600).tm_wday < 5}))
    hf = [hari_di(batas[k], batas[k + 1]) for k in range(3)]
    hh = hari_di(t_hold, t1 + 1)
    p(f"\n===== {nama}: {len(c)} candle 5m, ~{sum(hf) + hh} hari, biaya {biaya:.2f} USD/trade =====")
    atrs = S.rma(S.true_range([x[2] for x in c], [x[3] for x in c], [x[4] for x in c]), 14)
    a_ok = [a for a in atrs if a]
    p(f"   ATR 5m rata-rata {sum(a_ok) / len(a_ok):.2f} USD")
    for tunda in tunda_list:
        semua = []
        for bb in (1.8, 2.0, 2.2):
            for rl in (7, 14):
                for os_ in (25, 30):
                    for mode in ("wick", "close"):
                        cands = kandidat(c, bb, rl, os_, mode)
                        for slm in (1.5, 2.0, 2.5, 3.0):
                            outc = {s_["i"]: hasil(c, s_, slm, "telat", biaya, horizon, tunda) for s_ in cands}
                            for adx_ in (25, 30, 99):
                                for htf in ("none", "slope50", "slope15", "slope_keduanya"):
                                    for wr in (0, 1):
                                        f = dict(adx=adx_, htf=htf, warna=wr, sesi="all")
                                        dip = simulasi(c, cands, outc, f, 3, None, ft)
                                        folds = [metrik([x for x in dip if batas[j] <= x[0] < batas[j + 1]], hf[j]) for j in range(3)]
                                        latih = metrik([x for x in dip if x[0] < t_hold], sum(hf))
                                        hold = metrik([x for x in dip if x[0] >= t_hold], hh)
                                        semua.append(dict(cfg=f"bb{bb} rsi{rl}/{os_} {mode:5s} SL{slm} adx<{adx_} htf={htf} warna={wr}",
                                                          folds=folds, m=latih, hold=hold))
        ok = [x for x in semua if x["m"]["per_hari"] >= 1.5 and all(f["n"] >= 8 and f["avg"] > 0 for f in x["folds"])]
        skor = lambda x: min(f["avg"] for f in x["folds"]) * math.sqrt(x["m"]["n"])
        top = sorted(ok, key=skor, reverse=True)[:12]
        p(f"\n-- {nama} entry telat {tunda} candle ({tunda * 5} menit): {len(semua)} konfigurasi, "
          f"{len(ok)} untung di semua 3 bagian (>=1.5 sinyal/hari)")
        if top:
            p(f"   12 teratas: rata-rata UJI {sum(x['hold']['avg'] for x in top) / len(top):+.3f}R, "
              f"untung di UJI {sum(1 for x in top if x['hold']['avg'] > 0)}/{len(top)}")
        for x in top:
            p("   " + x["cfg"])
            p("      latih: " + fmt_m(x["m"]) + " | bagian " + " ".join("%+.2f" % f["avg"] for f in x["folds"]))
            p("      UJI  : " + fmt_m(x["hold"]))
        # rata-rata seluruh grid (gambaran umum ada edge atau tidak)
        rata = [x["hold"]["avg"] for x in semua if x["hold"]["n"] >= 10]
        if rata:
            p(f"   rata-rata SEMUA konfigurasi di UJI: {sum(rata) / len(rata):+.3f}R "
              f"(positif {sum(1 for r in rata if r > 0)}/{len(rata)})")


def korelasi(a, b):
    """Korelasi return 5m dua seri (waktu sama) dan selisih harga rata-rata."""
    da = {x[0]: x[4] for x in a}; db = {x[0]: x[4] for x in b}
    ts = sorted(set(da) & set(db))
    ra, rb = [], []
    for t0, t1 in zip(ts, ts[1:]):
        if t1 - t0 == 300:
            ra.append(da[t1] - da[t0]); rb.append(db[t1] - db[t0])
    n = len(ra)
    if n < 50:
        return "data bersama terlalu sedikit"
    ma, mb = sum(ra) / n, sum(rb) / n
    cov = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    va = math.sqrt(sum((x - ma) ** 2 for x in ra)); vb = math.sqrt(sum((y - mb) ** 2 for y in rb))
    sel = [da[t] - db[t] for t in ts]
    return f"{n} pasangan, korelasi return 5m {cov / (va * vb):.2f}, selisih harga rata-rata {sum(sel) / len(sel):+.2f}"


def main():
    global TP_FRAC, STEP
    p("Riset TP tipis XAU 15m dijalankan " + time.strftime("%d %b %Y %H:%M", time.gmtime(time.time() + 7 * 3600)) + " WIB")
    STEP = 900
    c = yahoo_15m_60d()
    ft = htf_features(c)
    t0, t1 = c[0][0], c[-1][0]
    t_hold = t0 + (t1 - t0) * 0.75
    hari = len({time.strftime("%Y-%m-%d", time.gmtime(x[0] + 7 * 3600)) for x in c if time.gmtime(x[0] + 7 * 3600).tm_wday < 5})
    hh = max(1, len({time.strftime("%Y-%m-%d", time.gmtime(x[0] + 7 * 3600)) for x in c
                     if x[0] >= t_hold and time.gmtime(x[0] + 7 * 3600).tm_wday < 5}))
    p(f"{len(c)} candle 15m, {hari} hari bursa, biaya 0.40 USD/trade, entry telat 1 candle (seperti live)")
    cands = kandidat(c, 1.8, 7, 30, "wick")
    f = dict(adx=30, htf="slope50", warna=0, sesi="all")      # = aturan live Kualitas A
    per = {}
    for frac in (0.4, 0.5, 0.6, 0.75, 1.0):
        TP_FRAC = frac
        outc = {s_["i"]: hasil(c, s_, 2.0, "telat", 0.40) for s_ in cands}
        dip = simulasi(c, cands, outc, f, 2, None, ft)
        per[frac] = dict(dip)
        m = metrik(dip, hari); u = metrik([x for x in dip if x[0] >= t_hold], hh)
        p(f"TP {int(frac * 100):3d}% jarak ke tengah band: SEMUA {fmt_m(m)}")
        p(f"                                   UJI  {fmt_m(u)}")
    for a_, b_ in ((0.5, 1.0), (0.6, 1.0), (0.4, 1.0)):
        ts = sorted(set(per[a_]) & set(per[b_]))
        dip = [(t, 0.5 * per[a_][t] + 0.5 * per[b_][t]) for t in ts]
        m = metrik(dip, hari); u = metrik([x for x in dip if x[0] >= t_hold], hh)
        p(f"SPLIT 1/2 lot di TP{int(a_ * 100)}% + 1/2 lot di TP100%: SEMUA {fmt_m(m)}")
        p(f"                                   UJI  {fmt_m(u)}")
        wr_cepat = sum(1 for t in ts if per[a_][t] > 0) / max(1, len(ts)) * 100
        p(f"   peluang minimal TP cepat kena: {wr_cepat:.0f}%")
    open("riset_hasil.txt", "w").write("\n".join(OUT) + "\n")


if __name__ == "__main__":
    main()
