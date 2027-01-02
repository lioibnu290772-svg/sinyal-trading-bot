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
        dalam = ((lo[i] - l[i]) if side == 1 else (h[i] - up[i])) / atr[i]
        res.append(dict(i=i, t=t[i], side=side, cl=cl[i], op=o[i], tp=basis[i], atr=atr[i], adx=ax[i],
                        jam=time.gmtime(t[i] + STEP + 7 * 3600).tm_hour,
                        rx=(min(rs3) if side == 1 else 100 - max(rs3)), dalam=dalam))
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



# ================================================================ KRIPTO
STABIL = {"USDC", "FDUSD", "TUSD", "USDP", "DAI", "EUR", "AEUR", "EURI", "PAXG", "XAUT", "BUSD", "USD1", "USDE", "BFUSD", "RLUSD", "XUSD", "UST"}


def top_koin(n=30):
    d = S.http_json("https://data-api.binance.vision/api/v3/ticker/24hr")
    rows = [x for x in d if x["symbol"].endswith("USDT") and x["symbol"][:-4] not in STABIL
            and "USD" not in x["symbol"][:-4] and len(x["symbol"][:-4]) >= 2
            and not any(k in x["symbol"] for k in ("UP", "DOWN", "BULL", "BEAR"))]
    rows.sort(key=lambda x: -float(x["quoteVolume"]))
    return [x["symbol"] for x in rows[:n]]


def klines(sym, interval, hari):
    step = {"15m": 900, "1h": 3600}[interval]
    out = {}
    t = (int(time.time()) - hari * 86400) * 1000
    while True:
        d = S.http_json(f"https://data-api.binance.vision/api/v3/klines?symbol={sym}&interval={interval}&startTime={t}&limit=1000", tries=2)
        if not d:
            break
        for x in d:
            out[int(x[0]) // 1000] = (int(x[0]) // 1000, float(x[1]), float(x[2]), float(x[3]), float(x[4]))
        t = int(d[-1][0]) + step * 1000
        if len(d) < 1000:
            break
        time.sleep(0.1)
    return [x for x in sorted(out.values()) if x[0] + step <= time.time()]


def trade(c, i, d, sl, tp, biaya_pct, horizon):
    """Entry di open candle i+1 (data real-time, bot jalan tiap 5 menit). R setelah biaya."""
    if i + 1 >= len(c):
        return None
    e = c[i + 1][1]
    risk = abs(e - sl)
    if risk <= 0 or (sl - e) * d >= 0 or (tp - e) * d <= 0:
        return None
    biaya = e * biaya_pct / risk
    akhir = min(i + horizon, len(c) - 1)
    for k in range(i + 1, akhir + 1):
        if (c[k][3] <= sl) if d == 1 else (c[k][2] >= sl):
            return -1.0 - biaya
        if (c[k][2] >= tp) if d == 1 else (c[k][3] <= tp):
            return (tp - e) * d / risk - biaya
    return (c[akhir][4] - e) * d / risk - biaya


_CACHE = {}


def sinyal_strategi(c, strat, prm):
    """Daftar (i, side, sl, tp) per strategi."""
    key = id(c)
    if key not in _CACHE:
        o = [x[1] for x in c]; h = [x[2] for x in c]; l = [x[3] for x in c]; cl = [x[4] for x in c]
        _CACHE[key] = dict(o=o, h=h, l=l, cl=cl, atr=S.rma(S.true_range(h, l, cl), 14), e50=ema(cl, 50), e200=ema(cl, 200),
                           basis=S.sma(cl, 20), sd=S.stdev(cl, 20), adx=S.adx(h, l, cl, 14), r7=S.rsi(cl, 7), r14=S.rsi(cl, 14))
    K = _CACHE[key]
    o, h, l, cl, atr, e50, e200 = K["o"], K["h"], K["l"], K["cl"], K["atr"], K["e50"], K["e200"]
    out = []
    if strat == "mr":          # pantulan Bollinger + RSI (seperti XAU), TP tengah band
        bb, rl, os_, slm, filt = prm
        basis, sd, ax = K["basis"], K["sd"], K["adx"]
        r = K["r7"] if rl == 7 else K["r14"]
        for i in range(210, len(c) - 1):
            if None in (basis[i], sd[i], r[i], ax[i], atr[i]) or ax[i] >= 30:
                continue
            lo, up = basis[i] - bb * sd[i], basis[i] + bb * sd[i]
            lo1, up1 = basis[i - 1] - bb * sd[i - 1], basis[i - 1] + bb * sd[i - 1]
            rs3 = [v for v in r[i - 2:i + 1] if v is not None]
            tren = e50[i] - e50[i - 5]
            if (l[i] < lo or cl[i - 1] < lo1) and cl[i] > lo and min(rs3) < os_ and (not filt or tren > 0):
                out.append((i, 1, cl[i] - slm * atr[i], basis[i]))
            elif (h[i] > up or cl[i - 1] > up1) and cl[i] < up and max(rs3) > 100 - os_ and (not filt or tren < 0):
                out.append((i, -1, cl[i] + slm * atr[i], basis[i]))
    elif strat == "breakout":  # tembus high/low N candle searah EMA200, SL ATR, TP kelipatan R
        n, slm, rr = prm
        for i in range(210, len(c) - 1):
            if atr[i] is None:
                continue
            hh = max(h[i - n:i]); ll = min(l[i - n:i])
            if cl[i] > hh and cl[i] > e200[i] and e50[i] > e200[i]:
                sl = cl[i] - slm * atr[i]; out.append((i, 1, sl, cl[i] + rr * (cl[i] - sl)))
            elif cl[i] < ll and cl[i] < e200[i] and e50[i] < e200[i]:
                sl = cl[i] + slm * atr[i]; out.append((i, -1, sl, cl[i] - rr * (sl - cl[i])))
    elif strat == "pullback":  # tren EMA50>EMA200, RSI14 turun ke zona lalu berbalik, candle searah
        rlo, slm, rr = prm
        r = K["r14"]
        for i in range(210, len(c) - 1):
            if None in (r[i], r[i - 1], atr[i]):
                continue
            if e50[i] > e200[i] and cl[i] > e200[i] and r[i - 1] < rlo <= r[i] and cl[i] > o[i]:
                sl = cl[i] - slm * atr[i]; out.append((i, 1, sl, cl[i] + rr * (cl[i] - sl)))
            elif e50[i] < e200[i] and cl[i] < e200[i] and r[i - 1] > 100 - rlo >= r[i] and cl[i] < o[i]:
                sl = cl[i] + slm * atr[i]; out.append((i, -1, sl, cl[i] - rr * (sl - cl[i])))
    return out


BTC_TREN = {}   # waktu tutup bar 4h BTC -> +1 naik / -1 turun / 0 campuran


def btc_tren_di(t):
    """Tren BTC 4h dari bar 4h terakhir yang sudah tutup pada waktu t."""
    k = (t // 14400) * 14400          # awal bar 4h yang sedang berjalan = waktu tutup bar sebelumnya
    return BTC_TREN.get(k, 0)


def uji_kripto(data, tf, strat, prm, horizon, biaya_pct=0.0012, cd=4, btc=0):
    hasil_semua = []
    step = {"15m": 900, "1h": 3600, "4h": 14400}[tf]
    for sym, c in data.items():
        last = -10 ** 9
        for i, d, sl, tp in sinyal_strategi(c, strat, prm):
            if i - last <= cd:
                continue
            if btc and btc_tren_di(c[i][0] + step) * d <= 0:
                continue              # hanya searah tren BTC 4 jam
            r = trade(c, i, d, sl, tp, biaya_pct, horizon)
            if r is None:
                continue
            hasil_semua.append((c[i][0], r, sym, d))
            last = i
    hasil_semua.sort()
    return hasil_semua


# ---------------------------------------------------------------- riset kripto 1 jam dan 4 jam, 2 tahun (2 Jan 2027)
HARI_RISET = 730
LANGKAH = {"1h": 3600, "4h": 14400}
CD = 4                       # jeda candle antar sinyal koin yang sama (sama dengan bot)


def biaya_koin(rank):
    """Biaya + slippage pulang-pergi: koin kecil lebih mahal."""
    return 0.0012 if rank < 50 else 0.0020


def dasar_grid():
    g = []
    for bb in (2.0, 2.5):
        for rl, os_ in ((7, 20), (14, 30)):
            for slm in (1.0, 1.5, 2.5):
                for filt in (0, 1):
                    g.append(("mr", (bb, rl, os_, slm, filt), 48))
    for rlo in (35, 40, 45):
        for slm in (1.5, 2.0, 2.5):
            for rr in (1.0, 1.5, 2.0):
                g.append(("pullback", (rlo, slm, rr), 96))
    for n in (20, 55):
        for slm in (1.5, 2.5):
            for rr in (1.5, 2.0, 3.0):
                g.append(("breakout", (n, slm, rr), 96))
    return g


def proses_koin(arg):
    """Semua calon trade satu koin: {idx_dasar: [(i, t, side, r, rr, tren4h_searah, adx)]}"""
    rank, sym, c, tren, tf = arg
    step = LANGKAH[tf]; kali = 1 if tf == "1h" else 0.625      # horizon 4 jam: mr 30, lainnya 60 candle
    c4 = S.resample(c, 14400)
    if tf == "4h":
        c = c4 = [x for x in c4 if x[0] + 14400 <= c[-1][0] + 3600]
    cl4 = [x[4] for x in c4]
    a, b = ema(cl4, 50), ema(cl4, 200)
    t4 = {x[0] + 14400: (1 if cl4[j] > b[j] and a[j] > b[j] else -1 if cl4[j] < b[j] and a[j] < b[j] else 0)
          for j, x in enumerate(c4) if j >= 200}
    by = biaya_koin(rank)
    out = {}
    for k, (strat, prm, hz) in enumerate(dasar_grid()):
        rows = []
        for i, d, sl, tp in sinyal_strategi(c, strat, prm):
            tt = c[i][0] + step
            k4 = tt // 14400 * 14400
            if tren.get(k4, 0) * d <= 0:
                continue
            e = c[i + 1][1]
            if (e - sl) * d <= 0 or (tp - e) * d <= 0 or (e - c[i][4]) * d > 0.35 * abs(tp - c[i][4]):
                continue
            r = trade(c, i, d, sl, tp, by, int(hz * kali))
            if r is None:
                continue
            rows.append((i, tt, d, r, abs(tp - e) / abs(e - sl), t4.get(k4, 0) * d > 0, _CACHE[id(c)]["adx"][i] or 0))
        out[k] = rows
    _CACHE.clear()
    return rank, sym, out


def saring(per_koin, k, minrr, f4, adxmin, step=3600):
    res = []
    for rank, sym, out in per_koin:
        last = -10 ** 9
        for i, t, d, r, rr, ok4, ax in out[k]:
            if rr < minrr or (f4 and not ok4) or ax < adxmin or i - last <= CD:
                continue
            last = i
            res.append((t, rank, d, r, sym))
    res.sort()
    return res


def batasi(res, maks=3, jendela=4 * 3600):
    """Batas bot: maks sinyal baru per arah per 4 jam, koin volume besar didahulukan."""
    out, akt = [], {1: [], -1: []}
    for x in res:
        akt[x[2]] = [t for t in akt[x[2]] if x[0] - t < jendela]
        if len(akt[x[2]]) < maks:
            akt[x[2]].append(x[0]); out.append(x)
    return out


def ukur(res, hari):
    if not res:
        return dict(n=0, avg=0, wr=0, t=0, ph=0, dd=0, pf=0)
    rs = [x[3] for x in res]
    avg = sum(rs) / len(rs)
    per = defaultdict(float)
    for x in res:                                # t-stat dikelompokkan per hari: koin bergerak bareng
        per[x[0] // 86400] += x[3] - avg
    se = math.sqrt(sum(v * v for v in per.values())) / len(rs)
    puncak = tot = dd = 0
    for r in rs:
        tot += r; puncak = max(puncak, tot); dd = max(dd, puncak - tot)
    rugi = -sum(r for r in rs if r < 0)
    return dict(n=len(rs), avg=avg, wr=100 * sum(r > 0 for r in rs) / len(rs), t=avg / se if se else 0, ph=len(rs) / hari,
                dd=dd, pf=sum(r for r in rs if r > 0) / rugi if rugi else 99)


def f(m):
    return f"n{m['n']:5d} ({m['ph']:.1f}/hr) WR{m['wr']:.0f}% {m['avg']:+.3f}R t{m['t']:+.1f} PF{m['pf']:.2f} DD{m['dd']:.0f}R"


def nilai_varian(nama, tf, strat, res, bag, seg, th, hl, hu):
    cap = batasi(res)
    lat = [x for x in res if x[0] < th]; uji = [x for x in res if x[0] >= th]
    fo = [ukur([x for x in lat if bag[j] <= x[0] < bag[j + 1]], hl / 3)["avg"] for j in range(3)]
    x = dict(nama=nama, tf=tf, strat=strat, res=res, cap=cap, fo=fo, l=ukur(lat, hl), u=ukur(uji, hu),
             cl=ukur([y for y in cap if y[0] < th], hl), cu=ukur([y for y in cap if y[0] >= th], hu), ca=ukur(cap, hl + hu),
             sg=[ukur([y for y in cap if seg[k] <= y[0] < seg[k + 1]], 1)["avg"] for k in range(6)])
    x["lolos"] = min(fo) > 0 and x["u"]["avg"] > 0 and x["cu"]["avg"] > 0 and x["ca"]["t"] >= 2 and x["l"]["n"] >= 150
    return x


def main():
    import kripto as K
    from concurrent.futures import ThreadPoolExecutor
    from multiprocessing import Pool
    p("Riset KRIPTO 4 JAM vs 1 JAM, 2 TAHUN " + time.strftime("%d %b %Y %H:%M", time.gmtime(time.time() + 7 * 3600)) + " WIB")
    koin, _ = K.top_koin({})

    def ambil(s):
        try:
            return s, klines(s, "1h", HARI_RISET)
        except Exception as e:
            p(s, "gagal:", e); return s, []
    with ThreadPoolExecutor(6) as ex:
        data = [(s, c) for s, c in ex.map(ambil, koin) if len(c) >= 200 * 24]
    d = dict(data)
    b4 = S.resample(d["BTCUSDT"], 14400)
    bc = [x[4] for x in b4]; a, b = ema(bc, 50), ema(bc, 200)
    tren = {x[0] + 14400: (1 if bc[j] > b[j] and a[j] > b[j] else -1 if bc[j] < b[j] and a[j] < b[j] else 0)
            for j, x in enumerate(b4) if j >= 200}
    t0 = d["BTCUSDT"][0][0] + 210 * 14400; t1 = d["BTCUSDT"][-1][0]
    th = t0 + (t1 - t0) * 0.7
    bag = [t0 + (th - t0) * k / 3 for k in range(4)]
    seg = [t0 + (t1 + 1 - t0) * k / 6 for k in range(7)]
    hl, hu = (th - t0) / 86400, (t1 - th) / 86400
    tgl = lambda t: time.strftime("%d %b %y", time.gmtime(t))
    p(f"{len(data)} koin ({sum(c[0][0] < t0 for _, c in data)} punya riwayat penuh), {tgl(t0)} s/d {tgl(t1)}. Latih 70% awal (s/d {tgl(th)}), UJI 30% akhir. "
      "Biaya 0.12% (50 koin teratas) / 0.20%. Semua searah tren BTC 4 jam.")
    for k in range(6):
        v = [x for t, x in tren.items() if seg[k] <= t < seg[k + 1]]
        p(f"Periode {k + 1}: {tgl(seg[k])} - {tgl(seg[k + 1])} | tren BTC naik {100 * v.count(1) / len(v):.0f}% turun {100 * v.count(-1) / len(v):.0f}%")
    G = dasar_grid(); H = []
    for tf in ("4h", "1h"):
        with Pool() as po:
            pk = po.map(proses_koin, [(n, s, c, tren, tf) for n, (s, c) in enumerate(data)], chunksize=2)
        for k, (strat, prm, hz) in enumerate(G):
            for minrr in ((0, 0.8, 1.0, 1.3) if strat == "mr" else (0,)):
                for f4 in ((0, 1) if tf == "1h" or strat == "mr" else (0,)):
                    for ax in ((0,) if strat == "mr" else (0, 20, 25)):
                        res = [x for x in saring(pk, k, minrr, f4, ax, LANGKAH[tf]) if x[0] >= t0]
                        H.append(nilai_varian(f"{tf} {strat} {prm} rr>={minrr} tren4h{f4} adx>={ax}", tf, strat, res, bag, seg, th, hl, hu))
        del pk

    def cetak(x):
        p(("LOLOS " if x["lolos"] else "") + x["nama"])
        p("   latih " + f(x["l"]) + " | bagian " + " ".join("%+.2f" % v for v in x["fo"]) + " | UJI " + f(x["u"]))
        p("   dgn batas bot: latih " + f(x["cl"]) + " | UJI " + f(x["cu"]))
        p("   dgn batas bot, 2 tahun: " + f(x["ca"]) + " | per periode " + " ".join("%+.2f" % v for v in x["sg"]))
        for nm, sd in (("LONG", 1), ("SHORT", -1)):
            z = [y for y in x["cap"] if y[2] == sd]
            p(f"      {nm} dgn batas bot: latih {f(ukur([y for y in z if y[0] < th], hl))} | UJI {f(ukur([y for y in z if y[0] >= th], hu))}")
    N = {x["nama"]: x for x in H}
    p(f"\n{len(H)} varian. LOLOS = untung di 3 bagian latih, untung di UJI, dan dengan batas bot t >= 2 selama 2 tahun.")
    p("\n== PERNAH / SEDANG DIPAKAI BOT")
    lama = ["4h pullback (40, 2.0, 1.5) rr>=0 tren4h0 adx>=0", "4h mr (2.0, 7, 20, 2.5, 0) rr>=0 tren4h0 adx>=0",
            "4h mr (2.0, 7, 20, 2.5, 0) rr>=1.0 tren4h0 adx>=0", "1h mr (2.0, 7, 20, 2.5, 0) rr>=1.0 tren4h0 adx>=0",
            "1h pullback (35, 1.5, 1.0) rr>=0 tren4h0 adx>=0"]
    for n in lama:
        cetak(N[n])
    p("Gabungan bot 4 jam lama (pullback + mr):")
    cetak(nilai_varian("gabungan 4h", "4h", "gab", sorted(N[lama[0]]["res"] + N[lama[1]]["res"]), bag, seg, th, hl, hu))
    batas_des = t1 - 240 * 86400
    p("Data SEBELUM 240 hari terakhir (tidak dipakai saat strategi 4 jam dipilih Des 2026):")
    for n in lama[:2]:
        z = [y for y in N[n]["res"] if y[0] < batas_des]
        p("   " + n + ": " + f(ukur(z, (batas_des - t0) / 86400)) + " | dgn batas bot " + f(ukur(batasi(z), (batas_des - t0) / 86400)))
    for tf in ("4h", "1h"):
        for strat in ("mr", "pullback", "breakout"):
            v = sorted([x for x in H if x["tf"] == tf and x["strat"] == strat and x["l"]["n"] >= 150], key=lambda x: -x["cl"]["t"])
            m = lambda k: sum(x[k]["avg"] for x in v) / max(1, len(v))
            p(f"\n== {tf} {strat}: {len(v)} varian, rata-rata latih {m('l'):+.3f}R UJI {m('u'):+.3f}R | dgn batas bot latih {m('cl'):+.3f}R UJI {m('cu'):+.3f}R"
              f" | UJI positif {sum(x['cu']['avg'] > 0 for x in v)} | LOLOS {sum(x['lolos'] for x in v)}. 4 teratas menurut LATIH:")
            for x in v[:4]:
                cetak(x)
    L = sorted([x for x in H if x["lolos"]], key=lambda x: -x["ca"]["t"])
    p(f"\n== SEMUA YANG LOLOS: {len(L)} (menurut t 2 tahun, maks 25)")
    for x in L[:25]:
        p(f"{x['nama']} | {f(x['ca'])} | latih {x['cl']['avg']:+.3f} UJI {x['cu']['avg']:+.3f} | periode " + " ".join("%+.2f" % v for v in x["sg"]))
    open("riset_hasil.txt", "w").write("\n".join(OUT) + "\n")


if __name__ == "__main__":
    main()
