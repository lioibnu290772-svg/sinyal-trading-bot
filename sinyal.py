"""
Bot sinyal Mean Reversion (RSI + Bollinger Bands) -> Telegram.
Jalan gratis di GitHub Actions tiap 15 menit. Hanya library bawaan Python.

Aturan sama dengan indikator TradingView "Sinyal MR RSI+BB -> Telegram":
  XAUUSD: pola dihitung dari futures GC=F (Yahoo), level dikonversi ke spot (Swissquote).
  BUY  : close bar sebelumnya < lower BB, close bar ini kembali > lower BB,
         RSI terendah 3 bar terakhir < 30, ADX < 25, RSI timeframe atas < 50
  SELL : kebalikannya (upper BB, RSI > 70, RSI TF atas > 50)
  SL   : 1.5 x ATR ; TP1 = tengah BB ; TP2 = band seberang
Hanya sinyal bantu, BUKAN saran keuangan.

Env: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID (dari GitHub Secrets).
"""
import json
import math
import os
import sys
import time
import urllib.request

# ---------------- Pengaturan ----------------
ASET = {
    # nama tampil : (sumber, simbol)
    "XAUUSD": ("yahoo", "GC=F"),   # pola dari futures, level dikonversi ke spot
    "BTCUSD": ("coinbase", "BTC-USD"),
    "ETHUSD": ("coinbase", "ETH-USD"),
    "SOLUSD": ("coinbase", "SOL-USD"),
}
TIMEFRAME = ["15m", "1h"]          # timeframe sinyal
HTF = {"15m": "1h", "1h": "4h"}    # timeframe konfirmasi
BB_LEN, BB_MULT = 20, 2.0
RSI_LEN, RSI_OS, RSI_OB = 14, 30, 70
ADX_LEN, ADX_MAX = 14, 25
ATR_LEN, SL_ATR = 14, 1.5
COOLDOWN_BAR = 4
CEK_BAR_TERAKHIR = 2               # cek 2 bar tertutup terakhir (jaga2 jadwal telat)
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
UA = "Mozilla/5.0 (sinyal-bot; +github actions)"
TF_DETIK = {"15m": 900, "1h": 3600, "4h": 14400}


# ---------------- Ambil data ----------------
def http_json(url, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except Exception as e:  # noqa
            last = e
            time.sleep(2 * (i + 1))
    raise last


def candles_yahoo(sym, tf):
    interval = {"15m": "15m", "1h": "60m"}[tf]
    rng = {"15m": "10d", "1h": "60d"}[tf]
    for host in ("query2", "query1"):
        try:
            d = http_json(f"https://{host}.finance.yahoo.com/v8/finance/chart/{sym}?range={rng}&interval={interval}")
            break
        except Exception:
            d = None
    if not d:
        raise RuntimeError("Yahoo gagal")
    r = d["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    out = []
    for t, o, h, l, c in zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"]):
        if None in (o, h, l, c):
            continue
        out.append((int(t), float(o), float(h), float(l), float(c)))
    return out


def candles_coinbase(sym, tf):
    gran = {"15m": 900, "1h": 3600}[tf]
    d = http_json(f"https://api.exchange.coinbase.com/products/{sym}/candles?granularity={gran}")
    # format: [time, low, high, open, close, volume], terbaru dulu
    out = [(int(x[0]), float(x[3]), float(x[2]), float(x[1]), float(x[4])) for x in d]
    return sorted(out)


def ambil(sumber, sym, tf):
    if sumber == "coinbase":
        try:
            return candles_coinbase(sym, tf)
        except Exception:
            return candles_yahoo(sym.replace("-USD", "-USD"), tf)
    return candles_yahoo(sym, tf)


def harga_spot_xau():
    """Harga XAUUSD spot terkini (mid) dari feed publik Swissquote."""
    d = http_json("https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/XAU/USD", tries=2)
    p = d[0]["spreadProfilePrices"][0]
    return (p["bid"] + p["ask"]) / 2


def selisih_futures(sym, raw):
    """Selisih futures - spot (USD) untuk konversi level. None kalau bukan emas / gagal."""
    if sym != "GC=F" or not raw:
        return None
    try:
        return raw[-1][4] - harga_spot_xau()
    except Exception as e:
        print("Spot XAU gagal:", e)
        return None


def ke_spot(s, off):
    if off is None:
        return s
    s = dict(s)
    for k in ("entry", "sl", "tp1", "tp2"):
        s[k] -= off
    return s


def tutup_saja(c, tf, now=None):
    """Buang bar yang belum tutup."""
    now = now or time.time()
    return [x for x in c if x[0] + TF_DETIK[tf] <= now]


def resample(c, detik):
    out = {}
    for t, o, h, l, cl in c:
        k = t - t % detik
        if k not in out:
            out[k] = [k, o, h, l, cl]
        else:
            b = out[k]
            b[2] = max(b[2], h); b[3] = min(b[3], l); b[4] = cl
    return [tuple(v) for _, v in sorted(out.items())]


# ---------------- Indikator (cara hitung Pine) ----------------
def sma(x, n):
    return [None if i < n - 1 else sum(x[i - n + 1:i + 1]) / n for i in range(len(x))]


def stdev(x, n):  # populasi, seperti ta.stdev Pine
    out = []
    for i in range(len(x)):
        if i < n - 1:
            out.append(None); continue
        w = x[i - n + 1:i + 1]; m = sum(w) / n
        out.append(math.sqrt(sum((v - m) ** 2 for v in w) / n))
    return out


def rma(x, n):
    out, prev = [], None
    for i, v in enumerate(x):
        if v is None:
            out.append(None); continue
        if prev is None:
            seed = [a for a in x[max(0, i - n + 1):i + 1] if a is not None]
            if len(seed) < n:
                out.append(None); continue
            prev = sum(seed) / n
        else:
            prev = (prev * (n - 1) + v) / n
        out.append(prev)
    return out


def rsi(close, n):
    up = [None] + [max(close[i] - close[i - 1], 0) for i in range(1, len(close))]
    dn = [None] + [max(close[i - 1] - close[i], 0) for i in range(1, len(close))]
    ru, rd = rma(up, n), rma(dn, n)
    out = []
    for u, d in zip(ru, rd):
        if u is None or d is None:
            out.append(None)
        elif d == 0:
            out.append(100.0)
        elif u == 0:
            out.append(0.0)
        else:
            out.append(100 - 100 / (1 + u / d))
    return out


def true_range(h, l, c):
    return [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, len(c))]


def adx(h, l, c, n):
    tr = rma(true_range(h, l, c), n)
    pdm = [None] + [(h[i] - h[i - 1]) if (h[i] - h[i - 1]) > (l[i - 1] - l[i]) and (h[i] - h[i - 1]) > 0 else 0 for i in range(1, len(c))]
    mdm = [None] + [(l[i - 1] - l[i]) if (l[i - 1] - l[i]) > (h[i] - h[i - 1]) and (l[i - 1] - l[i]) > 0 else 0 for i in range(1, len(c))]
    sp, sm = rma(pdm, n), rma(mdm, n)
    dx = []
    for t, p, m in zip(tr, sp, sm):
        if None in (t, p, m) or t == 0:
            dx.append(None); continue
        pdi, mdi = 100 * p / t, 100 * m / t
        dx.append(0.0 if pdi + mdi == 0 else 100 * abs(pdi - mdi) / (pdi + mdi))
    return rma(dx, n)


# ---------------- Sinyal ----------------
def cari_sinyal(c, htf_c):
    t = [x[0] for x in c]; h = [x[2] for x in c]; l = [x[3] for x in c]; cl = [x[4] for x in c]
    basis = sma(cl, BB_LEN); sd = stdev(cl, BB_LEN)
    up = [None if b is None else b + BB_MULT * s for b, s in zip(basis, sd)]
    lo = [None if b is None else b - BB_MULT * s for b, s in zip(basis, sd)]
    r = rsi(cl, RSI_LEN)
    atr = rma(true_range(h, l, cl), ATR_LEN)
    ax = adx(h, l, cl, ADX_LEN)
    ht = [x[0] for x in htf_c]; hr = rsi([x[4] for x in htf_c], RSI_LEN)

    def htf_rsi_at(ts):  # RSI bar TF atas yang sudah tutup sebelum ts
        val = None
        for tt, rv in zip(ht, hr):
            if tt <= ts - TF_DETIK_HTF:  # bar htf yang sudah selesai
                val = rv
        return val

    hasil = []
    for i in range(len(c) - CEK_BAR_TERAKHIR, len(c)):
        if i < 3 or None in (lo[i], lo[i - 1], up[i], up[i - 1], r[i], atr[i], ax[i]):
            continue
        rs3 = [v for v in r[i - 2:i + 1] if v is not None]
        hr_now = htf_rsi_at(t[i] + TF_DETIK_SIG)
        if hr_now is None:
            continue
        trend_ok = ax[i] < ADX_MAX
        side = None
        if cl[i - 1] < lo[i - 1] and cl[i] > lo[i] and min(rs3) < RSI_OS and hr_now < 50:
            side = "BUY"
        elif cl[i - 1] > up[i - 1] and cl[i] < up[i] and max(rs3) > RSI_OB and hr_now > 50:
            side = "SELL"
        if side and trend_ok:
            e = cl[i]
            sl = e - SL_ATR * atr[i] if side == "BUY" else e + SL_ATR * atr[i]
            tp1 = basis[i]
            tp2 = up[i] if side == "BUY" else lo[i]
            hasil.append(dict(i=i, t=t[i], side=side, entry=e, sl=sl, tp1=tp1, tp2=tp2,
                              rr=abs(tp1 - e) / abs(e - sl), rsi=r[i], hrsi=hr_now, adx=ax[i],
                              rsi_ext=min(rs3) if side == "BUY" else max(rs3)))
    return hasil


TF_DETIK_SIG = 0
TF_DETIK_HTF = 0


def fmt(x):
    if x >= 1000:
        return f"{x:,.2f}"
    if x >= 1:
        return f"{x:.3f}"
    return f"{x:.6f}"


def pesan(nama, tf, s, off=None):
    s = ke_spot(s, off)
    jam = time.strftime("%d %b %H:%M", time.gmtime(s["t"] + TF_DETIK[tf] + 7 * 3600))
    buy = s["side"] == "BUY"
    ikon = "🟢 BUY" if buy else "🔴 SELL"
    if buy:
        jelas = (f"Harga sempat turun menembus batas bawah Bollinger Band, lalu candle {tf} ditutup "
                 f"kembali di dalam band. RSI sempat oversold ({s['rsi_ext']:.0f}) dan sekarang {s['rsi']:.0f}, "
                 f"tanda tekanan jual mulai habis. RSI {HTF[tf]} {s['hrsi']:.0f} (di bawah 50) mendukung pantulan naik.")
    else:
        jelas = (f"Harga sempat naik menembus batas atas Bollinger Band, lalu candle {tf} ditutup "
                 f"kembali di dalam band. RSI sempat overbought ({s['rsi_ext']:.0f}) dan sekarang {s['rsi']:.0f}, "
                 f"tanda tekanan beli mulai habis. RSI {HTF[tf]} {s['hrsi']:.0f} (di atas 50) mendukung koreksi turun.")
    jelas += (f" Pasar sedang sideways (ADX {s['adx']:.0f}), cocok untuk mean reversion. "
              f"TP di tengah band (R:R {s['rr']:.2f}), SL {SL_ATR}x ATR dari entry.")
    catatan = ""
    if nama == "XAUUSD":
        catatan = (f"\nLevel sudah dikonversi ke XAUUSD spot (futures - {off:.1f} USD)." if off is not None
                   else "\n⚠️ Harga spot gagal diambil: level masih harga futures GC=F, cek di chart broker.")
    return (f"{ikon} {nama} ({tf}) · {jam} WIB\n\n"
            f"{jelas}\n\n"
            f"Entry: {fmt(s['entry'])}\n"
            f"TP: {fmt(s['tp1'])} (lanjutan {fmt(s['tp2'])})\n"
            f"SL: {fmt(s['sl'])}\n"
            f"{catatan}\n"
            f"Sinyal bantu, bukan saran keuangan.")


def kirim(text):
    token = os.environ.get("TELEGRAM_TOKEN"); chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[DRY RUN]\n" + text + "\n"); return
    data = json.dumps({"chat_id": chat, "text": text}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()


def status_terkini(c, htf_c, tf, off=None):
    """Ringkasan kondisi bar tertutup terakhir (untuk mode --ringkasan)."""
    h = [x[2] for x in c]; l = [x[3] for x in c]; cl = [x[4] for x in c]
    basis = sma(cl, BB_LEN)[-1]; sd = stdev(cl, BB_LEN)[-1]
    up, lo = basis + BB_MULT * sd, basis - BB_MULT * sd
    r = rsi(cl, RSI_LEN)[-1]; ax = adx(h, l, cl, ADX_LEN)[-1]
    hr = rsi([x[4] for x in htf_c], RSI_LEN)[-1]
    p = cl[-1]
    pos = (p - lo) / (up - lo) * 100 if up > lo else 50  # 0 = lower band, 100 = upper band
    if p < lo:
        ket = "di BAWAH lower band, tunggu close balik ke dalam (calon BUY)"
    elif p > up:
        ket = "di ATAS upper band, tunggu close balik ke dalam (calon SELL)"
    elif pos <= 15 and r < 40:
        ket = "dekat lower band, pantau calon BUY"
    elif pos >= 85 and r > 60:
        ket = "dekat upper band, pantau calon SELL"
    else:
        ket = "netral / tengah band"
    tren = "trending kuat, sinyal MR difilter" if ax >= ADX_MAX else "sideways, cocok MR"
    return (f"  {tf}: {fmt(p - (off or 0))} | RSI {r:.0f} | RSI {HTF[tf]} {hr:.0f} | ADX {ax:.0f} ({tren})\n"
            f"      posisi band {pos:.0f}% -> {ket}")


def main():
    global TF_DETIK_SIG, TF_DETIK_HTF
    if "--ringkasan" in sys.argv:
        sinyal_aktif = []
        baris = ["📊 Ringkasan pasar " + time.strftime("%d %b %H:%M", time.gmtime(time.time() + 7 * 3600)) + " WIB"]
        for nama, (src, sym) in ASET.items():
            baris.append(f"\n{nama}")
            try:
                raw15 = ambil(src, sym, "15m")
                off = selisih_futures(sym, raw15)
                c15 = tutup_saja(raw15, "15m")
                c1h = tutup_saja(ambil(src, sym, "1h"), "1h")
                c4h = tutup_saja(resample(c1h, TF_DETIK["4h"]), "4h")
                if sym == "GC=F":
                    baris[-1] += " (spot)" if off is not None else " (futures GC=F, spot gagal diambil)"
                baris.append(status_terkini(c15, c1h, "15m", off))
                baris.append(status_terkini(c1h, c4h, "1h", off))
                for tf, c, hc in (("15m", c15, c1h), ("1h", c1h, c4h)):
                    TF_DETIK_SIG, TF_DETIK_HTF = TF_DETIK[tf], TF_DETIK[HTF[tf]]
                    for s in cari_sinyal(c, hc):
                        baris.append(f"  ⚡ Ada sinyal {s['side']} {tf} (detail di pesan berikutnya)")
                        sinyal_aktif.append(pesan(nama, tf, s, off))
            except Exception as e:
                baris.append(f"  gagal ambil data: {e}")
        baris.append("\n⚠️ Bukan saran keuangan.")
        kirim("\n".join(baris))
        for p in sinyal_aktif:
            kirim(p)
        return
    if "--tes" in sys.argv:
        kirim("✅ Bot sinyal aktif. Memantau XAU, BTC, ETH, SOL di 15m & 1h (RSI + Bollinger).")
        return
    try:
        state = json.load(open(STATE_FILE))
    except Exception:
        state = {}
    berubah, error = False, []
    for nama, (src, sym) in ASET.items():
        data_1h = None
        off = "belum"
        for tf in TIMEFRAME:
            try:
                raw = ambil(src, sym, tf)
                if off == "belum":
                    off = selisih_futures(sym, raw)
                c = tutup_saja(raw, tf)
                if tf == "15m":
                    data_1h = data_1h or tutup_saja(ambil(src, sym, "1h"), "1h")
                    htf_c = data_1h
                else:
                    data_1h = c
                    htf_c = tutup_saja(resample(c, TF_DETIK["4h"]), "4h")
                TF_DETIK_SIG, TF_DETIK_HTF = TF_DETIK[tf], TF_DETIK[HTF[tf]]
                for s in cari_sinyal(c, htf_c):
                    key = f"{sym}|{tf}"
                    last = state.get(key, 0)
                    if s["t"] <= last:
                        continue  # sudah dikirim
                    if last and (s["t"] - last) / TF_DETIK[tf] <= COOLDOWN_BAR:
                        continue
                    kirim(pesan(nama, tf, s, None if off == "belum" else off))
                    state[key] = s["t"]; berubah = True
                    print("Terkirim:", key, s["side"])
            except Exception as e:  # satu aset gagal tidak menghentikan yang lain
                error.append(f"{nama} {tf}: {e}")
    if berubah:
        json.dump(state, open(STATE_FILE, "w"), indent=1, sort_keys=True)
    for e in error:
        print("GAGAL:", e)
    if error and len(error) == len(ASET) * len(TIMEFRAME):
        sys.exit(1)


if __name__ == "__main__":
    main()
