"""
Sinyal Kripto Barbar - bot sinyal kripto gratis (GitHub Actions + Telegram).

Data: Binance (data-api.binance.vision, real-time, tanpa akun). Memantau sampai 200 koin USDT dengan volume
terbesar. Strategi & parameter dipilih dari riset (riset.py) di 30 koin terbesar saja.

Perintah Telegram (ke bot @sinyal_kripto_barbar_bot):
  /sinyal            -> minta sinyal sekarang: sinyal yang masih layak masuk + koin yang hampir memenuhi syarat
  /sinyal SOL        -> kondisi satu koin
  /start atau /scan  -> sinyal terkirim yang masih berjalan dan strategi aktif
  /rekap             -> hasil sinyal 7 hari terakhir (kena TP / SL)
  /pasar             -> ringkasan pasar kripto (BTC, koin paling naik/turun, Fear & Greed)
"""
import json
import os
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import sinyal as S   # pakai fungsi indikator yang sama dengan bot emas

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kripto_state.json")
BINANCE = "https://data-api.binance.vision/api/v3"
UA = "Mozilla/5.0 (sinyal-kripto-bot)"
STABIL = {"USDC", "FDUSD", "TUSD", "USDP", "DAI", "EUR", "AEUR", "EURI", "PAXG", "XAUT", "BUSD", "USD1", "USDE",
          "BFUSD", "RLUSD", "XUSD", "UST"}
JUMLAH_KOIN = 200
VERSI_KOIN = 3               # naikkan kalau aturan pemilihan koin berubah, supaya daftar langsung dibuat ulang
MIN_VOLUME = 500_000         # volume 24 jam minimal (USDT), supaya koin yang terlalu sepi tidak ikut
PARALEL = 16                 # jumlah unduhan bersamaan, supaya 200 koin tetap cepat
# token saham di Binance (akhiran B), bukan kripto
TOKEN_SAHAM = {x + "B" for x in ("NVDA", "TSLA", "AAPL", "MSFT", "AMZN", "GOOGL", "META", "MSTR", "COIN", "HOOD",
                                 "CRCL", "SPY", "QQQ", "SNDK", "SPCX", "SOXL", "SOXS", "ANT")}
BIAYA = 0.0012               # perkiraan biaya + slippage per trade (0.12% dari harga)
MAKS_KEJAR = 0.35            # jangan kirim kalau harga live sudah bergerak >35% dari entry ke TP

# Strategi terpilih dari riset (diisi setelah riset): lihat STRATEGI di bawah.
# Riset 2 Jan 2027 (2 tahun, 165 koin, lihat riset_hasil.txt): 39 dari 309 varian 4 jam lolos, 0 dari 426 varian 1 jam.
# 1 jam tetap dikirim atas permintaan pemilik, dengan peringatan di pesannya.
STRATEGI = [
    dict(id="pb4h", tf="4h", strat="pullback", prm=(35, 2.0, 1.0), horizon=60, cd=4, min_rr=0, min_adx=25,
         ket="Pullback searah tren 4 jam + filter tren BTC", horizon_teks="10 hari", label="\u2b50 4 JAM \u00b7 lolos uji 2 tahun",
         catatan="Uji 2 tahun, 165 koin: winrate \u00b159%, rata-rata +0.14R per sinyal. Hasil nyata bisa lebih rendah."),
    dict(id="mr4h", tf="4h", strat="mr", prm=(2.0, 7, 20, 2.5, 0), horizon=30, cd=4, min_rr=0, min_adx=0,
         ket="Pantulan Bollinger 4 jam + filter tren BTC", horizon_teks="5 hari", label="\U0001f539 4 JAM \u00b7 hasil uji 2 tahun positif",
         catatan="Uji 2 tahun, 165 koin: winrate \u00b164%, rata-rata +0.10R per sinyal. Hasil nyata bisa lebih rendah."),
    dict(id="mr1h", tf="1h", strat="mr", prm=(2.0, 7, 20, 2.5, 0), horizon=48, cd=4, min_rr=1.0, min_adx=0,
         ket="Pantulan Bollinger 1 jam + filter tren BTC", horizon_teks="2 hari", label="\u26a0\ufe0f 1 JAM \u00b7 TIDAK lolos uji, untuk demo saja",
         catatan="Uji 2 tahun, 165 koin: winrate \u00b148%, rata-rata -0.04R per sinyal (sedikit rugi)."),
]
# sudah tidak mengirim sinyal, hanya supaya sinyal lama tetap bisa dinilai di /rekap
STRATEGI_LAMA = [dict(id="pb1h", tf="1h", horizon=96)]
MAKS_LEVERAGE = 3
RISIKO = 0.5                 # % modal yang hilang kalau kena SL
MAKS_PER_ARAH = 3            # maks sinyal baru per strategi per arah per 4 jam: koin kripto bergerak bareng
TF_DETIK = {"15m": 900, "1h": 3600, "4h": 14400}


# ---------------------------------------------------------------- utilitas
def http_json(url, tries=3):
    err = None
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            err = e
            time.sleep(1 + k)
    raise err


def kirim(text):
    token = os.environ.get("KRIPTO_TOKEN"); chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[DRY RUN]\n" + text + "\n"); return None
    data = json.dumps({"chat_id": chat, "text": text, "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        try:
            return json.loads(r.read().decode())["result"]["message_id"]
        except Exception:
            return None


def perintah_baru(state):
    token = os.environ.get("KRIPTO_TOKEN"); chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return set()
    try:
        d = http_json(f"https://api.telegram.org/bot{token}/getUpdates?offset={state.get('tg_offset', 0) + 1}&timeout=0", tries=1)
    except Exception as e:
        print("getUpdates dilewati:", e)
        return set()
    minta = set()
    for u in d.get("result", []):
        state["tg_offset"] = max(state.get("tg_offset", 0), u["update_id"])
        m = u.get("message") or {}
        if str(m.get("chat", {}).get("id")) != str(chat):
            continue
        teks = (m.get("text") or "").strip().lower()
        kata = teks.split()
        cmd = kata[0].split("@")[0] if kata else ""
        if cmd in ("/sinyal", "/signal", "sinyal", "signal"):
            koin = "".join(h for h in kata[1].upper() if h.isalnum()) if len(kata) > 1 else ""
            minta.add(("sinyal", koin[:-4] if koin.endswith("USDT") else koin))
        elif cmd in ("/start", "/scan"):
            minta.add("scan")
        elif cmd in ("/rekap", "/rangkuman", "/hasil"):
            minta.add("rekap")
        elif cmd in ("/pasar", "/analisa", "/berita"):
            minta.add("pasar")
    return minta


def fmt(x):
    if x >= 1000:
        return f"{x:,.2f}"
    if x >= 10:
        return f"{x:.3f}"
    if x >= 1:
        return f"{x:.4f}"
    if x >= 0.01:
        return f"{x:.5f}"
    return f"{x:.8f}"


def jam(t):
    return time.strftime("%d %b %H:%M", time.gmtime(t + 7 * 3600))


# ---------------------------------------------------------------- data
def top_koin(state):
    """Koin USDT volume terbesar 24 jam, maks JUMLAH_KOIN (diperbarui tiap 6 jam)."""
    umur = time.time() - state.get("koin_t", 0)
    awal_jam = time.time() % 3600 < 600         # menit 0-10: candle baru tutup, utamakan kirim sinyal dulu
    if state.get("koin") and state.get("koin_n") == VERSI_KOIN and umur < (12 if awal_jam else 6) * 3600:
        return state["koin"], False
    d = http_json(f"{BINANCE}/ticker/24hr")
    rows = [x for x in d if x["symbol"].endswith("USDT") and x["symbol"][:-4] not in STABIL and x["symbol"][:-4] not in TOKEN_SAHAM
            and float(x["quoteVolume"]) >= MIN_VOLUME
            and "USD" not in x["symbol"][:-4] and len(x["symbol"][:-4]) >= 2
            and not any(k in x["symbol"] for k in ("UP", "DOWN", "BULL", "BEAR"))]
    kini = time.time()                          # koin yang sudah dihentikan Binance: harga terakhirnya basi
    rows = [x for x in rows if kini - x.get("closeTime", kini * 1000) / 1000 < 3600]
    rows.sort(key=lambda x: -float(x["quoteVolume"]))
    def cukup_lama(sym):                         # koin baru (riwayat < 200 hari) dilewati
        try:
            d = http_json(f"{BINANCE}/klines?symbol={sym}&interval=1d&limit=200", tries=2)
            return len(d) >= 200 and time.time() - int(d[-1][0]) / 1000 < 2 * 86400
        except Exception:
            return False

    calon = [x["symbol"] for x in rows[:JUMLAH_KOIN + 60]]
    with ThreadPoolExecutor(PARALEL) as ex:
        lolos = list(ex.map(cukup_lama, calon))
    koin = [sym for sym, ok in zip(calon, lolos) if ok][:JUMLAH_KOIN]
    if not koin:
        raise RuntimeError("Daftar koin kosong: data Binance gagal diambil")
    state["koin"] = koin
    state["koin_t"] = int(time.time())
    state["koin_n"] = VERSI_KOIN
    return state["koin"], True


def candles(sym, tf, limit=400, sampai=None):
    url = f"{BINANCE}/klines?symbol={sym}&interval={tf}&limit={limit}"
    if sampai:
        url += f"&endTime={int(sampai * 1000)}"
    d = http_json(url, tries=2)
    step = TF_DETIK[tf]
    return [(int(x[0]) // 1000, float(x[1]), float(x[2]), float(x[3]), float(x[4])) for x in d
            if int(x[0]) // 1000 + step <= time.time()]          # hanya candle yang sudah tutup


def unduh_semua(koin, tf):
    """Candle semua koin sekaligus: {simbol: candles}. Koin yang gagal tidak dimasukkan."""
    def satu(sym):
        try:
            return sym, candles(sym, tf, 500)
        except Exception as e:
            print("Data gagal:", sym, e)
            return sym, None
    with ThreadPoolExecutor(PARALEL) as ex:
        return {sym: c for sym, c in ex.map(satu, koin) if c}


def harga_live(sym):
    try:
        return float(http_json(f"{BINANCE}/ticker/price?symbol={sym}", tries=1)["price"])
    except Exception:
        return None


# ---------------------------------------------------------------- strategi (sama persis dengan riset.py)
def ema(x, n):
    out, prev, k = [], None, 2 / (n + 1)
    for v in x:
        prev = v if prev is None else prev + k * (v - prev)
        out.append(prev)
    return out


def indikator(c):
    o = [x[1] for x in c]; h = [x[2] for x in c]; l = [x[3] for x in c]; cl = [x[4] for x in c]
    return dict(o=o, h=h, l=l, cl=cl, atr=S.rma(S.true_range(h, l, cl), 14), e50=ema(cl, 50), e200=ema(cl, 200),
                basis=S.sma(cl, 20), sd=S.stdev(cl, 20), adx=S.adx(h, l, cl, 14), r7=S.rsi(cl, 7), r14=S.rsi(cl, 14))


def sinyal_di(K, i, strat, prm):
    """(side, sl, tp, alasan) kalau candle i memenuhi syarat strategi, else None."""
    o, h, l, cl, atr, e50, e200 = K["o"], K["h"], K["l"], K["cl"], K["atr"], K["e50"], K["e200"]
    if i < 210 or atr[i] is None:
        return None
    if strat == "mr":
        bb, rl, os_, slm, filt = prm
        basis, sd, ax = K["basis"], K["sd"], K["adx"]
        r = K["r7"] if rl == 7 else K["r14"]
        if None in (basis[i], sd[i], r[i], ax[i]) or ax[i] >= 30:
            return None
        lo, up = basis[i] - bb * sd[i], basis[i] + bb * sd[i]
        lo1, up1 = basis[i - 1] - bb * sd[i - 1], basis[i - 1] + bb * sd[i - 1]
        rs3 = [v for v in r[i - 2:i + 1] if v is not None]
        tren = e50[i] - e50[i - 5]
        if (l[i] < lo or cl[i - 1] < lo1) and cl[i] > lo and min(rs3) < os_ and (not filt or tren > 0):
            return (1, cl[i] - slm * atr[i], basis[i],
                    f"Harga sempat menembus band bawah Bollinger lalu ditutup kembali di dalam band. RSI({rl}) sempat "
                    f"{min(rs3):.0f} (jenuh jual), ADX {ax[i]:.0f} (tidak trending kuat). Peluang pantulan ke tengah band.")
        if (h[i] > up or cl[i - 1] > up1) and cl[i] < up and max(rs3) > 100 - os_ and (not filt or tren < 0):
            return (-1, cl[i] + slm * atr[i], basis[i],
                    f"Harga sempat menembus band atas Bollinger lalu ditutup kembali di dalam band. RSI({rl}) sempat "
                    f"{max(rs3):.0f} (jenuh beli), ADX {ax[i]:.0f} (tidak trending kuat). Peluang koreksi ke tengah band.")
        return None
    if strat == "breakout":
        n, slm, rr = prm
        hh = max(h[i - n:i]); ll = min(l[i - n:i])
        if cl[i] > hh and cl[i] > e200[i] and e50[i] > e200[i]:
            sl = cl[i] - slm * atr[i]
            return (1, sl, cl[i] + rr * (cl[i] - sl),
                    f"Harga menembus high {n} candle terakhir ({fmt(hh)}) dan berada di atas EMA200, EMA50 di atas EMA200 "
                    f"(tren naik). Breakout searah tren.")
        if cl[i] < ll and cl[i] < e200[i] and e50[i] < e200[i]:
            sl = cl[i] + slm * atr[i]
            return (-1, sl, cl[i] - rr * (sl - cl[i]),
                    f"Harga menembus low {n} candle terakhir ({fmt(ll)}) dan berada di bawah EMA200, EMA50 di bawah EMA200 "
                    f"(tren turun). Breakdown searah tren.")
        return None
    if strat == "pullback":
        rlo, slm, rr = prm
        r = K["r14"]
        if None in (r[i], r[i - 1]):
            return None
        if e50[i] > e200[i] and cl[i] > e200[i] and r[i - 1] < rlo <= r[i] and cl[i] > o[i]:
            sl = cl[i] - slm * atr[i]
            return (1, sl, cl[i] + rr * (cl[i] - sl),
                    f"Tren naik (EMA50 di atas EMA200). Harga sempat koreksi (RSI14 di bawah {rlo}) lalu berbalik naik "
                    f"(RSI {r[i]:.0f}, candle hijau). Masuk saat koreksi selesai.")
        if e50[i] < e200[i] and cl[i] < e200[i] and r[i - 1] > 100 - rlo >= r[i] and cl[i] < o[i]:
            sl = cl[i] + slm * atr[i]
            return (-1, sl, cl[i] - rr * (sl - cl[i]),
                    f"Tren turun (EMA50 di bawah EMA200). Harga sempat memantul (RSI14 di atas {100 - rlo}) lalu berbalik "
                    f"turun (RSI {r[i]:.0f}, candle merah). Masuk saat pantulan selesai.")
    return None


def tren_btc():
    """+1 tren BTC 4 jam naik, -1 turun, 0 campuran (bar 4 jam terakhir yang sudah tutup)."""
    c = candles("BTCUSDT", "4h", 400)
    cl = [x[4] for x in c]
    e50, e200 = ema(cl, 50)[-1], ema(cl, 200)[-1]
    if cl[-1] > e200 and e50 > e200:
        return 1
    if cl[-1] < e200 and e50 < e200:
        return -1
    return 0


# ---------------------------------------------------------------- pesan
def pesan(sym, st, side, entry, sl, tp, alasan, t_bar, live=None):
    nama = sym[:-4]
    buy = side == 1
    rr = abs(tp - entry) / abs(entry - sl)
    sl_pct = abs(entry - sl) / entry * 100
    tp_pct = abs(tp - entry) / entry * 100
    jenis = "\U0001f7e2 LONG" if buy else "\U0001f534 SHORT"
    pasar = "\u2705 Bisa SPOT (beli koinnya) atau futures long" if buy else "\u26a0\ufe0f Hanya FUTURES (short), tidak bisa spot"
    lev = max(1, min(MAKS_LEVERAGE, int(10 / max(sl_pct, 0.5))))
    posisi = RISIKO / sl_pct * 100              # % modal supaya rugi di SL = RISIKO
    teks = (f"{st['label']}\n{jenis} {nama}/USDT ({st['tf']}) \u00b7 {jam(t_bar + TF_DETIK[st['tf']])} WIB\n"
            f"Strategi: {st['ket']}\n{pasar}\n\n"
            f"{alasan} R:R {rr:.2f}. {st['catatan']}"
            + (" Catatan: di backtest, sinyal LONG lebih lemah daripada SHORT; pakai lot kecil." if buy else "")
            + "\n\n"
            f"Entry: {fmt(entry)}" + (" (harga live saat dikirim)" if live else "") + "\n"
            f"TP: {fmt(tp)} ({'+' if buy else '-'}{tp_pct:.2f}%)\n"
            f"SL: {fmt(sl)} ({'-' if buy else '+'}{sl_pct:.2f}%)\n\n"
            f"Futures: nilai posisi maks {posisi:.0f}% modal (rugi di SL = {RISIKO}% modal), leverage maks {lev}x, margin isolated. "
            f"Kalau {st['horizon_teks']} belum kena TP/SL, pertimbangkan tutup.\n"
            f"Sinyal bantu, bukan saran keuangan.")
    return teks


# ---------------------------------------------------------------- inti
def cek_strategi(state, koin, st, btc, data, kirim_sinyal=True):
    """Cari sinyal di candle tertutup terakhir untuk semua koin. Kembalikan daftar sinyal yang terkirim."""
    terkirim = []
    for sym in koin:
        c = data.get(sym)
        if not c or len(c) < 260:
            continue
        K = indikator(c)
        i = len(c) - 1
        if time.time() - (c[i][0] + TF_DETIK[st["tf"]]) > 0.5 * TF_DETIK[st["tf"]] + 600:
            continue                     # candle terakhir sudah lama tutup (bot sempat telat), jangan kirim basi
        hasil = sinyal_di(K, i, st["strat"], st["prm"])
        if not hasil:
            continue
        side, sl, tp, alasan = hasil
        key = f"{sym}|{st['id']}"
        bar = c[i][0]
        if state.setdefault("dicek", {}).get(key) == bar:
            continue                     # candle ini sudah diputuskan
        live = harga_live(sym)
        entry = live or c[i][4]
        baru = [r for r in state.get("riwayat", []) if r["side"] == side and r["id"] == st["id"]
                and time.time() - r["dikirim"] < 4 * 3600]
        if side * btc <= 0:
            lewat = "melawan / tanpa tren BTC"
        elif (K["adx"][i] or 0) < st["min_adx"]:
            lewat = "ADX di bawah batas"
        elif (entry - sl) * side <= 0 or (tp - entry) * side <= 0:
            lewat = "harga sudah lewat SL/TP"
        elif (entry - c[i][4]) * side > MAKS_KEJAR * abs(tp - c[i][4]):
            lewat = "harga sudah lari"
        elif abs(tp - entry) / abs(entry - sl) < st["min_rr"]:
            lewat = f"R:R {abs(tp - entry) / abs(entry - sl):.2f} terlalu kecil"
        elif bar - state.get("terakhir", {}).get(key, 0) <= st["cd"] * TF_DETIK[st["tf"]]:
            lewat = "jeda koin yang sama"
        elif len(baru) >= MAKS_PER_ARAH:
            lewat = "sudah banyak sinyal searah"
        else:
            lewat = None
        if lewat:
            print(f"Dilewati ({lewat}):", key, side)
            state["dicek"][key] = bar
            continue
        if not kirim_sinyal:
            continue
        kirim(pesan(sym, st, side, entry, sl, tp, alasan + f" Tren BTC 4 jam sedang {'naik' if btc > 0 else 'turun'}, searah sinyal.",
                    bar, live))
        state["dicek"][key] = bar
        state.setdefault("terakhir", {})[key] = bar
        state.setdefault("riwayat", []).append(dict(sym=sym, id=st["id"], tf=st["tf"], t=bar, side=side,
                                                    entry=entry, sl=sl, tp=tp, dikirim=int(time.time())))
        terkirim.append(sym)
        print("Terkirim:", key, side)
    return terkirim


def nilai(r, st):
    """Status sinyal tersimpan: TP / SL / KEDALUWARSA / BERJALAN (dicek dengan candle 15m sesudah dikirim)."""
    akhir = r["t"] + TF_DETIK[r["tf"]] + st["horizon"] * TF_DETIK[r["tf"]]
    mulai = r["dikirim"]
    c = []
    try:
        d = http_json(f"{BINANCE}/klines?symbol={r['sym']}&interval=15m&startTime={mulai * 1000}&limit=1000", tries=2)
        c = [(int(x[0]) // 1000, float(x[1]), float(x[2]), float(x[3]), float(x[4])) for x in d]
    except Exception:
        return "?", 0.0
    risk = abs(r["entry"] - r["sl"])
    for x in c:
        if x[0] > akhir:
            break
        if (x[3] <= r["sl"]) if r["side"] == 1 else (x[2] >= r["sl"]):
            return "SL", -1.0
        if (x[2] >= r["tp"]) if r["side"] == 1 else (x[3] <= r["tp"]):
            return "TP", abs(r["tp"] - r["entry"]) / risk
    if time.time() < akhir:
        return "BERJALAN", ((c[-1][4] if c else r["entry"]) - r["entry"]) * r["side"] / risk
    sisa = [x for x in c if x[0] <= akhir]
    return "KEDALUWARSA", ((sisa[-1][4] if sisa else r["entry"]) - r["entry"]) * r["side"] / risk


def kirim_rekap(state, hari=7):
    batas = time.time() - hari * 86400
    daftar = [r for r in state.get("riwayat", []) if r["dikirim"] >= batas]
    if not daftar:
        kirim(f"\U0001f4d2 Rekap {hari} hari: belum ada sinyal kripto yang terkirim."); return
    peta = {s["id"]: s for s in STRATEGI + STRATEGI_LAMA}
    hit = {"TP": 0, "SL": 0, "KEDALUWARSA": 0, "BERJALAN": 0, "?": 0}
    tot, baris = 0.0, []
    for r in daftar:
        st = peta.get(r["id"])
        if not st:
            continue
        status, R = nilai(r, st)
        hit[status] += 1
        if status in ("TP", "SL", "KEDALUWARSA"):
            tot += R
        ikon = {"TP": "\u2705", "SL": "\u274c", "KEDALUWARSA": "\u23f1", "BERJALAN": "\u23f3", "?": "\u2754"}[status]
        baris.append(f"{ikon} {jam(r['t'] + TF_DETIK[r['tf']])} {r['sym'][:-4]} {r['tf']} "
                     f"{'LONG' if r['side'] == 1 else 'SHORT'} @ {fmt(r['entry'])}: {status} ({R:+.2f}R)")
    selesai = hit["TP"] + hit["SL"]
    wr = f"{hit['TP'] / selesai * 100:.0f}%" if selesai else "-"
    kirim(f"\U0001f4d2 Rekap sinyal kripto {hari} hari\n"
          f"\u2705 TP: {hit['TP']}   \u274c SL: {hit['SL']}   \u23f1 Kedaluwarsa: {hit['KEDALUWARSA']}   \u23f3 Berjalan: {hit['BERJALAN']}\n"
          f"Winrate (TP vs SL): {wr} | Total: {tot:+.2f}R\n\n" + "\n".join(baris[-40:]) +
          "\n\nR = kelipatan risiko (jarak entry ke SL). Bukan saran keuangan.")


def kirim_pasar(state):
    try:
        d = http_json(f"{BINANCE}/ticker/24hr")
    except Exception as e:
        kirim(f"Ringkasan pasar gagal: {e}"); return
    koin, _ = top_koin(state)
    peta = {x["symbol"]: x for x in d}
    rows = [peta[k] for k in koin if k in peta]
    naik = sorted(rows, key=lambda x: -float(x["priceChangePercent"]))[:5]
    turun = sorted(rows, key=lambda x: float(x["priceChangePercent"]))[:5]
    btc = peta.get("BTCUSDT"); eth = peta.get("ETHUSDT")
    baris = [f"\U0001f30d PASAR KRIPTO \u00b7 {jam(time.time())} WIB", ""]
    for x in (btc, eth):
        if x:
            baris.append(f"{x['symbol'][:-4]}: {fmt(float(x['lastPrice']))} ({float(x['priceChangePercent']):+.2f}% 24 jam)")
    try:
        c = candles("BTCUSDT", "4h", 300)
        cl = [x[4] for x in c]
        e50, e200 = ema(cl, 50)[-1], ema(cl, 200)[-1]
        r = S.rsi(cl, 14)[-1]
        tren = "NAIK" if cl[-1] > e200 and e50 > e200 else ("TURUN" if cl[-1] < e200 and e50 < e200 else "CAMPURAN")
        baris.append(f"Tren BTC 4 jam: {tren} (EMA50 {fmt(e50)}, EMA200 {fmt(e200)}, RSI {r:.0f})")
        baris.append("Altcoin biasanya mengikuti arah BTC; sinyal LONG lebih aman saat tren BTC naik, SHORT saat turun.")
    except Exception as e:
        print("BTC 4h gagal:", e)
    try:
        fg = http_json("https://api.alternative.me/fng/?limit=1", tries=1)["data"][0]
        baris.append(f"Fear & Greed Index: {fg['value']} ({fg['value_classification']})")
    except Exception:
        pass
    baris.append("")
    baris.append("\U0001f4c8 Paling naik 24 jam: " + ", ".join(f"{x['symbol'][:-4]} {float(x['priceChangePercent']):+.1f}%" for x in naik))
    baris.append("\U0001f4c9 Paling turun 24 jam: " + ", ".join(f"{x['symbol'][:-4]} {float(x['priceChangePercent']):+.1f}%" for x in turun))
    baris.append("")
    baris.append(f"Dipantau: {len(koin)} koin volume terbesar Binance. Bukan saran keuangan.")
    kirim("\n".join(baris))


MASIH_LAYAK = {"4h": 3, "1h": 3}     # /sinyal: sinyal dari maksimal 3 candle terakhir
MAKS_TELAT = 0.15                    # /sinyal: harga belum bergerak >15% jarak entry ke TP


def calon(K, i, st, btc):
    """(kedekatan 0-1, keterangan) kalau koin hampir memenuhi syarat strategi searah tren BTC, else None."""
    cl, e50, e200, adx = K["cl"][i], K["e50"][i], K["e200"][i], K["adx"][i] or 0
    if st["strat"] == "pullback":
        x = K["r14"][i]
        if x is None or adx < st["min_adx"] or (cl - e200) * btc <= 0 or (e50 - e200) * btc <= 0:
            return None
        batas = st["prm"][0] if btc > 0 else 100 - st["prm"][0]
        jarak = (x - batas) * btc             # <= 0: RSI sudah di zona, tinggal menunggu berbalik
        if jarak > 8:
            return None
        arah = "naik" if btc > 0 else "turun"
        return (1 - max(0, jarak) / 8, f"RSI {x:.0f}, tinggal menunggu berbalik {arah}" if jarak <= 0
                else f"RSI {x:.0f}, perlu {'turun' if btc > 0 else 'naik'} ke {batas} lalu berbalik {arah}")
    bb, rl, os_ = st["prm"][:3]
    x = K["r7"][i] if rl == 7 else K["r14"][i]
    if None in (x, K["basis"][i], K["sd"][i]) or adx >= 30 or K["sd"][i] <= 0:
        return None
    z = (cl - K["basis"][i]) / K["sd"][i] * -btc         # seberapa jauh ke arah band yang ditunggu
    if z < bb - 0.5 or (x if btc < 0 else 100 - x) < 70:
        return None
    return min(1, z / bb), f"harga dekat band {'bawah' if btc > 0 else 'atas'}, menunggu pantulan (RSI {x:.0f})"


def minta_sinyal(state, koin, cari=""):
    """Balasan /sinyal. Tidak memaksakan sinyal: kalau tidak ada yang memenuhi syarat, katakan apa adanya."""
    if cari:
        if cari + "USDT" not in koin:
            kirim(f"{cari} tidak ada di daftar pantauan ({len(koin)} koin volume terbesar Binance). Contoh: /sinyal SOL"); return
        koin = [cari + "USDT"]
    btc = tren_btc()
    tren = {1: "NAIK (hanya LONG)", -1: "TURUN (hanya SHORT)", 0: "CAMPURAN"}[btc]
    data = {tf: unduh_semua(koin, tf) for tf in {s["tf"] for s in STRATEGI}}
    harga = {x["symbol"]: float(x["price"]) for x in http_json(f"{BINANCE}/ticker/price")}
    siap, tunggu = [], []
    for u, st in enumerate(STRATEGI):
        step = TF_DETIK[st["tf"]]
        for sym in koin:
            c = data[st["tf"]].get(sym)
            live = harga.get(sym)
            if not btc or not live or not c or len(c) < 260 or time.time() - c[-1][0] > 2 * step + 600:
                continue
            K = indikator(c)
            n = len(c) - 1
            ada = False
            for i in range(n, n - MASIH_LAYAK[st["tf"]], -1):
                h = sinyal_di(K, i, st["strat"], st["prm"])
                if not h or h[0] != btc or (K["adx"][i] or 0) < st["min_adx"]:
                    continue
                side, sl, tp, alasan = h
                if (live - sl) * side <= 0 or (tp - live) * side <= 0:
                    break
                if (live - c[i][4]) * side > MAKS_TELAT * abs(tp - c[i][4]) or abs(tp - live) / abs(live - sl) < st["min_rr"]:
                    break
                cek = dict(sym=sym, tf=st["tf"], t=c[i][0], side=side, entry=c[i][4], sl=sl, tp=tp, dikirim=c[i][0] + step)
                if nilai(cek, st)[0] == "BERJALAN":          # belum kena TP/SL sejak candle sinyal tutup
                    siap.append((u, koin.index(sym), sym, st, side, live, sl, tp, alasan, c[i][0]))
                    ada = True
                break
            k = None if ada else calon(K, n, st, btc)
            if k and st["tf"] == "4h":
                tunggu.append((-k[0], u, koin.index(sym), f"\u2022 {sym[:-4]} ({'LONG' if btc > 0 else 'SHORT'} 4h): {k[1]}"))
    siap.sort(key=lambda x: x[:2])
    for _, _, sym, st, side, live, sl, tp, alasan, t in siap[:5]:
        umur = int((time.time() - t - TF_DETIK[st["tf"]]) / 60)
        kirim("\U0001f4e9 Permintaan /sinyal\n" + pesan(sym, st, side, live, sl, tp, alasan, t, live)
              + f"\nSinyal ini muncul {umur // 60} jam {umur % 60} menit lalu, entry disesuaikan ke harga sekarang.")
    teks = f"\U0001f50e /sinyal{' ' + cari if cari else ''} \u00b7 {jam(time.time())} WIB\nTren BTC 4 jam: {tren}\n\n"
    if siap:
        teks += f"{len(siap)} sinyal masih layak masuk" + (", 5 teratas sudah dikirim di atas.\n" if len(siap) > 5 else ", sudah dikirim di atas.\n")
    elif not btc:
        teks += "Tidak ada sinyal: tren BTC belum jelas, lebih baik menunggu.\n"
    else:
        teks += "Tidak ada sinyal yang layak masuk saat ini. Lebih baik menunggu daripada memaksakan posisi.\n"
    if cari and data["4h"].get(koin[0]):
        K = indikator(data["4h"][koin[0]])
        a, b, x = K["e50"][-1], K["e200"][-1], K["cl"][-1]
        arah = "NAIK" if x > b and a > b else "TURUN" if x < b and a < b else "CAMPURAN"
        teks += f"\n{cari} 4 jam: harga {fmt(harga.get(koin[0], x))}, tren {arah}, RSI {K['r14'][-1] or 0:.0f}, ADX {K['adx'][-1] or 0:.0f}\n"
    tunggu.sort()
    if tunggu:
        lihat, baris = set(), []
        for _, _, k, t in tunggu:
            if k not in lihat:
                lihat.add(k); baris.append(t)
        teks += "\nHampir memenuhi syarat (BELUM sinyal, jangan masuk dulu):\n" + "\n".join(baris[:6]) + "\n"
    tutup = (int(time.time()) // 14400 + 1) * 14400
    kirim(teks + f"\nCandle 4 jam berikutnya tutup {jam(tutup)} WIB. Bukan saran keuangan.")


def scan_sekarang(state):
    koin, _ = top_koin(state)
    temuan = []
    for st in STRATEGI + STRATEGI_LAMA:
        for r in state.get("riwayat", []):
            if r["id"] != st["id"] or time.time() - r["dikirim"] > st["horizon"] * TF_DETIK[r["tf"]]:
                continue
            status, R = nilai(r, st)
            if status == "BERJALAN":
                temuan.append(f"\u267b\ufe0f {r['sym'][:-4]} {r['tf']} {'LONG' if r['side'] == 1 else 'SHORT'} "
                              f"(dikirim {jam(r['dikirim'])}) masih berjalan: entry {fmt(r['entry'])}, TP {fmt(r['tp'])}, "
                              f"SL {fmt(r['sl'])}, sekarang {R:+.2f}R")
    btc = state.get("btc", 0)
    teks = (f"\U0001f50d Scan kripto {jam(time.time())} WIB\n"
            f"Tren BTC 4 jam: {({1: 'NAIK (hanya sinyal LONG)', -1: 'TURUN (hanya sinyal SHORT)', 0: 'CAMPURAN (tidak ada sinyal baru)'})[btc]}\n\n")
    if temuan:
        teks += "Sinyal yang masih berjalan:\n" + "\n".join(temuan) + "\n\n"
    else:
        teks += "Belum ada sinyal yang masih berjalan.\n\n"
    teks += ("Sinyal baru dikirim otomatis begitu candle " + "/".join(sorted({s['tf'] for s in STRATEGI})) +
             f" tutup dan syaratnya terpenuhi di salah satu dari {len(koin)} koin.\n"
             "Strategi aktif:\n" + "\n".join(f"\u2022 {s['ket']} ({s['tf']})" for s in STRATEGI) +
             "\n\n/sinyal = minta sinyal sekarang, /sinyal SOL = cek satu koin, /rekap = hasil 7 hari, /pasar = ringkasan pasar. "
             "Bukan saran keuangan.")
    kirim(teks)


def main():
    try:
        state = json.load(open(STATE_FILE))
    except Exception:
        state = {}
    if "--tes" in sys.argv:
        kirim("\u2705 Sinyal Kripto Barbar aktif. Memantau sampai 200 koin volume terbesar Binance. "
              "Kirim /sinyal untuk minta sinyal, /rekap untuk hasil, /pasar untuk ringkasan pasar.")
        return
    if not os.environ.get("KRIPTO_TOKEN") and "--uji" not in sys.argv:
        print("Secret TELEGRAM_TOKEN_KRIPTO belum diisi: bot kripto belum jalan.")
        return
    lama = json.dumps(state, sort_keys=True)
    try:
        jalan(state)
    finally:                             # simpan walau gagal di tengah, supaya sinyal yang sudah terkirim tidak dikirim ulang
        batas = time.time() - 30 * 86400
        state["riwayat"] = [r for r in state.get("riwayat", []) if r["dikirim"] >= batas]
        state["dicek"] = {k: v for k, v in state.get("dicek", {}).items() if time.time() - v < 2 * 86400}
        if json.dumps(state, sort_keys=True) != lama:
            json.dump(state, open(STATE_FILE, "w"), indent=1, sort_keys=True)


def jalan(state):
    koin, baru = top_koin(state)
    minta = perintah_baru(state)
    if "scan" in minta:
        scan_sekarang(state)
    if "rekap" in minta:
        kirim_rekap(state)
    if "pasar" in minta:
        kirim_pasar(state)
    for tf in sorted({s["tf"] for s in STRATEGI}, key=lambda x: -TF_DETIK[x]):      # 4 jam didahulukan
        bar = int(time.time()) // TF_DETIK[tf] * TF_DETIK[tf] - TF_DETIK[tf]      # candle tertutup terakhir
        catat = state.setdefault("pindai", {}).get(tf, {})
        sisa = [k for k in catat["gagal"] if k in koin] if catat.get("bar") == bar else koin
        if not sisa:
            print(f"Candle {tf} ini sudah dipindai, menunggu candle berikutnya.")
            continue
        perbarui_btc(state)
        data = unduh_semua(sisa, tf)
        print(f"Dipindai {len(sisa)} koin {tf}, data masuk {len(data)}")
        for st in STRATEGI:
            if st["tf"] == tf:
                cek_strategi(state, sisa, st, state["btc"], data)
        state["pindai"][tf] = {"bar": bar, "gagal": [k for k in sisa if k not in data]}
    for m in sorted((x for x in minta if isinstance(x, tuple)))[:3]:      # /sinyal, sesudah sinyal otomatis
        try:
            minta_sinyal(state, koin, m[1])
        except Exception as e:
            print("Permintaan /sinyal gagal:", e)
            kirim("Permintaan /sinyal gagal karena data Binance sedang bermasalah. Coba kirim lagi beberapa menit lagi.")


def perbarui_btc(state):
    btc = tren_btc()                     # kalau gagal, run ini berhenti dan diulang 5 menit lagi
    if btc != state.get("btc"):
        if "btc" in state:
            kirim(f"\U0001f9ed Tren BTC 4 jam berubah jadi {({1: 'NAIK', -1: 'TURUN', 0: 'CAMPURAN'})[btc]}. "
                  + ({1: "Bot sekarang hanya mengirim sinyal LONG (bisa spot).", -1: "Bot sekarang hanya mengirim sinyal SHORT (futures).",
                      0: "Bot berhenti mengirim sinyal baru sampai tren BTC jelas."})[btc])
        state["btc"] = btc


if __name__ == "__main__":
    main()
