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
import datetime
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

# ---------------- Pengaturan ----------------
ASET = {
    # nama tampil : (sumber, simbol)   -- fokus XAUUSD saja (kripto dimatikan 16 Des 2026)
    "XAUUSD": ("yahoo", "GC=F"),   # pola dari futures, level dikonversi ke spot
}
TIMEFRAME = ["15m", "1h"]          # timeframe sinyal
TF_ASET = {}                        # timeframe per aset (default: TIMEFRAME)


def tf_aset(nama):
    return TF_ASET.get(nama, TIMEFRAME)
HTF = {"15m": "1h", "1h": "4h"}    # timeframe konfirmasi
BB_LEN, BB_MULT = 20, 2.0
RSI_LEN, RSI_OS, RSI_OB = 14, 30, 70
ADX_LEN, ADX_MAX = 14, 25
ATR_LEN, SL_ATR = 14, 1.5
COOLDOWN_BAR = 4

# Profil aturan per (simbol, timeframe). Yang tidak disebut memakai PROFIL_DEFAULT.
PROFIL_DEFAULT = dict(bb=BB_MULT, rsi_len=RSI_LEN, os=RSI_OS, adx=ADX_MAX, htf=True,
                      mode="close", sl=SL_ATR, cd=COOLDOWN_BAR, nama="MR ketat")
PROFIL = {
    # XAUUSD 15m - riset 16 Des 2026 (53 hari GC=F 15m, candle lengkap, entry telat 1 candle seperti live):
    #   semua sinyal       : ~2.9/hari, WR 59%, +0.18R/trade, SL beruntun maks 5
    #   searah tren 1 jam  : ~1.2/hari, WR 68%, +0.39R/trade, SL beruntun maks 2  -> KUALITAS A
    #   melawan tren 1 jam : ~1.7/hari, hasil ~impas                              -> KUALITAS B (opsional)
    # Tren 1 jam = kemiringan EMA50 pada chart 1 jam (5 candle terakhir).
    ("GC=F", "15m"): dict(bb=1.8, rsi_len=7, os=30, adx=30, htf=False, mode="wick", sl=2.0, cd=2,
                          kelas=True, hanya_a=True, nama="XAU 15m"),   # 16 Des: hanya Kualitas A yang dikirim
}


def profil(sym, tf):
    return PROFIL.get((sym, tf), PROFIL_DEFAULT)
CEK_BAR_TERAKHIR = 2               # cek 2 bar tertutup terakhir (jaga2 jadwal telat)
TP_CEPAT = 0.6                     # TP cepat = 60% jarak close candle sinyal ke TP (riset 16 Des: WR ~73%)
BATAS_TELAT = 30 * 60              # sinyal otomatis hanya dikirim maks 30 menit setelah candle tutup
MAKS_KEJAR = 0.40                  # jangan kirim kalau harga live sudah bergerak >40% dari entry ke TP
BATAS_CEK_ULANG = 45 * 60          # sinyal terkirim dicek ulang validitasnya selama 45 menit
MISS_ABORT = 2                     # abort hanya kalau pola hilang di 2 pengecekan berturut-turut
JEDA_LENGKAP = 180                 # candle dianggap lengkap 3 menit setelah data Yahoo melewati jam tutupnya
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
    rng = {"15m": "30d", "1h": "60d"}[tf]   # 30 hari: cukup untuk cek kesehatan 3 minggu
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
    step = TF_DETIK[tf]
    # Data futures Yahoo TERLAMBAT ~10 menit. Candle baru dianggap lengkap kalau data terakhir Yahoo
    # (regularMarketTime) sudah melewati jam tutup candle itu.
    data_sampai = int(r["meta"].get("regularMarketTime") or time.time())
    out = []
    for t, o, h, l, c in zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"]):
        if None in (o, h, l, c):
            continue
        if int(t) % step:      # buang "tick" terakhir Yahoo yang jamnya tidak pas (bukan candle)
            continue
        if int(t) + step + JEDA_LENGKAP > data_sampai:   # candle belum lengkap / masih bisa direvisi Yahoo
            continue
        out.append((int(t), float(o), float(h), float(l), float(c)))
    return out


def candles_coinbase(sym, tf):
    gran = {"15m": 900, "1h": 3600}[tf]
    d = http_json(f"https://api.exchange.coinbase.com/products/{sym}/candles?granularity={gran}")
    # format: [time, low, high, open, close, volume], terbaru dulu
    out = [(int(x[0]), float(x[3]), float(x[2]), float(x[1]), float(x[4])) for x in d]
    return sorted(out)


def candles_coinbase_panjang(sym, tf, hari):
    """Candle Coinbase lebih dari 300 buah (dipakai /rekap supaya sinyal beberapa hari lalu tetap bisa dicek)."""
    gran = {"15m": 900, "1h": 3600}[tf]
    akhir = int(time.time()) // gran * gran
    awal = akhir - int(hari * 86400)
    out = {}
    t = awal
    while t < akhir:
        t2 = min(t + 299 * gran, akhir)
        a = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
        b = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t2))
        for x in http_json(f"https://api.exchange.coinbase.com/products/{sym}/candles?granularity={gran}&start={a}&end={b}"):
            out[int(x[0])] = (int(x[0]), float(x[3]), float(x[2]), float(x[1]), float(x[4]))
        t = t2
    return sorted(out.values())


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


SPOT_SAMPEL = []      # [[waktu, harga spot], ...] dari putaran-putaran sebelumnya (disimpan di state.json)
_CACHE_OFFSET = {}


def sampel_spot_xau():
    """Ambil harga spot XAU sekarang dan simpan sebagai sampel. Mengembalikan harga live (atau None)."""
    if "live" in _CACHE_OFFSET:
        return _CACHE_OFFSET["live"]
    try:
        mid = harga_spot_xau()
    except Exception as e:
        print("Spot XAU gagal:", e)
        mid = None
    if mid is not None and (not SPOT_SAMPEL or time.time() - SPOT_SAMPEL[-1][0] >= 14 * 60):
        SPOT_SAMPEL.append([int(time.time()), round(mid, 3)])   # simpan maks 1 sampel / 14 menit
        del SPOT_SAMPEL[:-60]
    _CACHE_OFFSET["live"] = mid
    return mid


def futures_1m():
    """Harga penutupan GC=F per menit (hari ini) dari Yahoo: {menit_epoch: harga}."""
    d = http_json("https://query2.finance.yahoo.com/v8/finance/chart/GC=F?range=1d&interval=1m", tries=2)
    r = d["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    return {int(t) // 60 * 60: float(c) for t, c in zip(r["timestamp"], q["close"]) if c is not None}


def selisih_futures(sym, raw=None):
    """Selisih futures - spot (USD) untuk konversi level. None kalau bukan emas / gagal.
    Dihitung dari harga futures & spot pada MENIT YANG SAMA (sampel spot putaran sebelumnya dicocokkan
    dengan data futures 1 menit yang terlambat ~10 menit), median 8 sampel terakhir."""
    if sym != "GC=F":
        return None
    if "off" in _CACHE_OFFSET:
        return _CACHE_OFFSET["off"]
    live = sampel_spot_xau()
    off = None
    try:
        f1 = futures_1m()
        cocok = [f1[t // 60 * 60] - mid for t, mid in SPOT_SAMPEL if t // 60 * 60 in f1]
        cocok = cocok[-8:]
        if cocok:
            off = sorted(cocok)[len(cocok) // 2]
            print(f"Selisih futures-spot {off:.2f} (median {len(cocok)} sampel waktu-sama)")
    except Exception as e:
        print("Data futures 1 menit gagal:", e)
    if off is None and live is not None and raw:
        off = raw[-1][4] - live            # cadangan kasar (belum ada sampel yang cocok)
        print(f"Selisih futures-spot (perkiraan kasar) {off:.2f}")
    _CACHE_OFFSET["off"] = off
    return off


def harga_live(nama, sym):
    """Harga saat ini (XAU dalam harga spot) untuk cek sebelum sinyal dikirim."""
    try:
        if sym == "GC=F":
            return sampel_spot_xau()
        d = http_json(f"https://api.exchange.coinbase.com/products/{sym}/ticker", tries=2)
        return float(d["price"])
    except Exception as e:
        print("Harga live gagal:", nama, e)
        return None


# ---------------- Berita & analisa pasar ----------------
KALENDER_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"   # kalender ForexFactory (gratis)
JEDA_BERITA = 30 * 60      # tidak kirim sinyal baru 30 menit sebelum s/d 30 menit sesudah berita USD berdampak tinggi
KALENDER = []              # [(epoch, judul, forecast, previous)] - diisi kalender_usd()


def kalender_usd(state=None):
    """Berita USD berdampak tinggi minggu ini (NFP, CPI, FOMC, Retail Sales, dll). Cache 3 jam di state."""
    cache = (state or {}).get("kalender") or {}
    if cache and time.time() - cache.get("t", 0) < 3 * 3600:
        ev = cache.get("ev", [])
    else:
        try:
            d = http_json(KALENDER_URL, tries=2)
            ev = []
            for x in d:
                if x.get("country") != "USD" or x.get("impact") != "High":
                    continue
                try:
                    t = int(datetime.datetime.fromisoformat(x["date"]).timestamp())
                except Exception:
                    continue
                ev.append([t, x.get("title", ""), x.get("forecast", ""), x.get("previous", "")])
            ev.sort()
            if state is not None:
                state["kalender"] = {"t": int(time.time()), "ev": ev}
        except Exception as e:
            print("Kalender berita gagal:", e)
            ev = cache.get("ev", [])
    KALENDER[:] = [tuple(x) for x in ev]
    return KALENDER


def jam_wib(t, fmt_="%a %d %b %H:%M"):
    hari = {"Mon": "Sen", "Tue": "Sel", "Wed": "Rab", "Thu": "Kam", "Fri": "Jum", "Sat": "Sab", "Sun": "Min"}
    s = time.strftime(fmt_, time.gmtime(t + 7 * 3600))
    for en, idn in hari.items():
        s = s.replace(en, idn)
    return s


def berita_diblok(now=None):
    """Berita berdampak tinggi yang sedang dalam jendela larangan (atau None)."""
    now = now or time.time()
    for t, judul, f, p in KALENDER:
        if t - JEDA_BERITA <= now <= t + JEDA_BERITA:
            return (t, judul, f, p)
    return None


def berita_mendatang(jam=3, now=None):
    now = now or time.time()
    return [e for e in KALENDER if now <= e[0] <= now + jam * 3600]


def peringatan_berita(now=None):
    """Satu baris peringatan untuk pesan sinyal kalau ada berita besar dalam 3 jam."""
    now = now or time.time()
    ev = berita_mendatang(3, now)
    if not ev:
        return ""
    t, judul = ev[0][0], ev[0][1]
    menit = int((t - now) / 60)
    return (f"\n⚠️ Berita USD berdampak tinggi: {judul} pukul {jam_wib(t, '%H:%M')} WIB "
            f"(±{menit // 60} jam {menit % 60} menit lagi). Harga bisa melonjak; pastikan SL terpasang "
            f"dan pertimbangkan tutup posisi sebelum rilis.")


def berita_emas(n=5):
    """Judul berita emas 24 jam terakhir (Google News, Bahasa Indonesia; cadangan Bahasa Inggris)."""
    sumber = [
        "https://news.google.com/rss/search?q=" + urllib.parse.quote("harga emas dunia when:1d") + "&hl=id&gl=ID&ceid=ID:id",
        "https://news.google.com/rss/search?q=" + urllib.parse.quote("gold price when:1d") + "&hl=en-US&gl=US&ceid=US:en",
    ]
    hasil = []
    for url in sumber:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as r:
                root = ET.fromstring(r.read())
            for it in root.iter("item"):
                judul = (it.findtext("title") or "").strip()
                if judul and judul not in hasil:
                    hasil.append(judul)
                if len(hasil) >= n:
                    break
        except Exception as e:
            print("Berita gagal:", e)
        if len(hasil) >= n:
            break
    return hasil[:n]


def yahoo_harian(sym, rng="6mo"):
    d = http_json(f"https://query2.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym, safe='')}"
                  f"?range={rng}&interval=1d", tries=2)
    r = d["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    bars = [(int(t), o, h, l, c) for t, o, h, l, c in
            zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"]) if None not in (o, h, l, c)]
    return bars, r["meta"]


def perubahan_harian(sym):
    """(nilai terakhir, perubahan vs penutupan sebelumnya) untuk DXY / yield 10 tahun."""
    bars, meta = yahoo_harian(sym, "1mo")
    akhir = meta.get("regularMarketPrice") or bars[-1][4]
    hari_ini = time.strftime("%Y-%m-%d", time.gmtime(bars[-1][0] + 7 * 3600))
    kemarin = bars[-2][4] if hari_ini == time.strftime("%Y-%m-%d", time.gmtime(time.time() + 7 * 3600)) else bars[-1][4]
    return akhir, akhir - kemarin


def analisa_pasar(state=None, label=""):
    """Analisa harian XAUUSD: harga, tren multi-timeframe, level kunci, faktor penggerak, kalender & berita."""
    if state is not None or not KALENDER:
        kalender_usd(state)
    raw15 = candles_yahoo("GC=F", "15m")
    off = selisih_futures("GC=F", raw15) or 0.0
    live = sampel_spot_xau()
    c15 = tutup_saja(raw15, "15m")
    c1h = tutup_saja(candles_yahoo("GC=F", "1h"), "1h")
    c4h = tutup_saja(resample(c1h, TF_DETIK["4h"]), "4h")
    hb, _ = yahoo_harian("GC=F", "6mo")
    harga = live if live is not None else c15[-1][4] - off
    # bar harian kemarin (bar terakhir = sesi berjalan)
    kmr = hb[-2]
    H, L, C = kmr[2] - off, kmr[3] - off, kmr[4] - off
    P = (H + L + C) / 3
    R1, S1 = 2 * P - L, 2 * P - H
    R2, S2 = P + (H - L), P - (H - L)
    ubah = harga - C
    tutup_h = [x[4] for x in hb]
    e20, e50 = ema(tutup_h, 20)[-1], ema(tutup_h, 50)[-1]
    rsi_d = rsi(tutup_h, 14)[-1]
    atr_d = rma(true_range([x[2] for x in hb], [x[3] for x in hb], tutup_h), 14)[-1]
    def miring(c):
        e = ema([x[4] for x in c], 50)
        return e[-1] - e[-6]
    m1, m4 = miring(c1h), miring(c4h)
    skor = (1 if e20 > e50 else -1) + (1 if m4 > 0 else -1) + (1 if m1 > 0 else -1)
    if skor >= 2:
        bias = "condong NAIK (harian, 4 jam & 1 jam searah naik)" if skor == 3 else "condong NAIK"
    elif skor <= -2:
        bias = "condong TURUN (harian, 4 jam & 1 jam searah turun)" if skor == -3 else "condong TURUN"
    else:
        bias = "CAMPURAN / sideways (timeframe tidak searah)"
    arah_a = "BUY" if m1 > 0 else "SELL"
    baris = [f"🧭 ANALISA XAUUSD · {jam_wib(time.time())} WIB" + (f" ({label})" if label else ""), ""]
    baris.append(f"Harga spot: {fmt(harga)} ({'+' if ubah >= 0 else ''}{ubah:.2f} / {ubah / C * 100:+.2f}% vs penutupan kemarin)")
    baris.append(f"Kemarin: High {fmt(H)} · Low {fmt(L)} · Close {fmt(C)} | Rata-rata gerak harian (ATR) ±{atr_d:.0f} USD")
    baris.append("")
    baris.append("📈 Tren")
    baris.append(f"• Harian: {'naik' if e20 > e50 else 'turun'} (EMA20 {'di atas' if e20 > e50 else 'di bawah'} EMA50), RSI {rsi_d:.0f}")
    baris.append(f"• 4 jam: {'naik' if m4 > 0 else 'turun'} · 1 jam: {'naik' if m1 > 0 else 'turun'}")
    baris.append(f"• Bias: {bias}. Sinyal ⭐Kualitas A saat ini = arah {arah_a} (searah tren 1 jam).")
    baris.append("")
    baris.append("🎯 Level kunci hari ini (pivot)")
    baris.append(f"R2 {fmt(R2)} · R1 {fmt(R1)} · Pivot {fmt(P)} · S1 {fmt(S1)} · S2 {fmt(S2)}")
    try:
        dxy, d_dxy = perubahan_harian("DX-Y.NYB")
        tnx, d_tnx = perubahan_harian("^TNX")
        baris.append("")
        baris.append("💵 Faktor penggerak")
        baris.append(f"• Indeks dolar (DXY) {dxy:.2f} ({d_dxy / (dxy - d_dxy) * 100:+.2f}%): "
                     + ("dolar menguat, biasanya MENEKAN emas" if d_dxy > 0 else "dolar melemah, biasanya MENDUKUNG emas"))
        baris.append(f"• Yield obligasi AS 10 th {tnx:.2f}% ({d_tnx * 100:+.0f} bps): "
                     + ("yield hampir tidak berubah, pengaruhnya netral" if abs(d_tnx) < 0.005 else
                        "yield naik, biasanya MENEKAN emas" if d_tnx > 0 else "yield turun, biasanya MENDUKUNG emas"))
    except Exception as e:
        print("DXY/yield gagal:", e)
    now = time.time()
    besok = (int(now + 7 * 3600) // 86400 + 2) * 86400 - 7 * 3600   # akhir hari besok (WIB)
    ev = [e for e in KALENDER if now - 3600 <= e[0] <= besok]
    baris.append("")
    baris.append("📅 Berita USD berdampak tinggi (hari ini & besok)")
    if ev:
        for t, judul, f, p in ev:
            det = ", ".join(x for x in (f"perkiraan {f}" if f else "", f"sebelumnya {p}" if p else "") if x)
            baris.append(f"• {jam_wib(t)} WIB: {judul}" + (f" ({det})" if det else ""))
        baris.append("  Bot tidak mengirim sinyal baru 30 menit sebelum s/d 30 menit sesudah berita ini.")
    else:
        baris.append("• Tidak ada (atau kalender gagal diambil).")
    judul = berita_emas(5)
    if judul:
        baris.append("")
        baris.append("📰 Berita emas 24 jam terakhir")
        baris += [f"• {j}" for j in judul]
    baris.append("")
    baris.append("⚙️ Kondisi setup")
    baris.append(status_terkini(c15, c1h, "15m", off))
    baris.append(status_terkini(c1h, c4h, "1h", off))
    baris.append("")
    baris.append("Analisa otomatis berbasis aturan, bukan saran keuangan. Kirim /analisa kapan saja.")
    return "\n".join(baris)


SLOT_ANALISA = [(7, 0, "pagi", "sesi Asia"), (13, 0, "siang", "tengah hari"),
                (15, 0, "london", "pembukaan London"), (19, 30, "newyork", "jelang New York")]


def slot_analisa(state):
    """Analisa otomatis 07:00, 13:00, 15:00 & 19:30 WIB (Senin-Jumat). Slot yang terlewat tidak dikirim dobel."""
    wib = time.gmtime(time.time() + 7 * 3600)
    if wib.tm_wday >= 5:              # Sabtu & Minggu
        return False
    menit = wib.tm_hour * 60 + wib.tm_min
    slot = None
    for hh, mm, nama, label in SLOT_ANALISA:
        if menit >= hh * 60 + mm:
            slot = (nama, label)
    if not slot or menit > 23 * 60:
        return False
    kunci = time.strftime("%Y-%m-%d", wib) + "-" + slot[0]
    if state.get("analisa_terakhir") == kunci:
        return False
    try:
        kirim(analisa_pasar(state, slot[1]))
    except Exception as e:
        print("Analisa gagal:", e)
        return False
    state["analisa_terakhir"] = kunci
    return True


def rekap_mingguan(state):
    """Senin mulai 07:00 WIB: kirim rekap 7 hari + cek kesehatan winrate 21 hari (peringatan kalau < 55%)."""
    wib = time.gmtime(time.time() + 7 * 3600)
    if wib.tm_wday != 0 or wib.tm_hour < 7:
        return False
    kunci = time.strftime("%Y-%m-%d", wib)
    if state.get("rekap_mingguan") == kunci:
        return False
    state["rekap_mingguan"] = kunci
    try:
        kirim("\U0001f4c5 Rekap mingguan otomatis (tiap Senin pagi)")
        kirim_rangkuman(7)
        h = kirim_rangkuman(21, diam=True) or {}
        n = h.get("TP", 0) + h.get("SL", 0)
        if n >= 10:
            wr = h["TP"] / n * 100
            if wr < 55:
                kirim(f"\u26a0\ufe0f CEK KESEHATAN BOT: winrate 3 minggu terakhir {wr:.0f}% (TP {h['TP']} / SL {h['SL']}), "
                      f"di bawah batas 55%. Kondisi pasar kemungkinan berubah. Kurangi lot dulu dan minta riset ulang.")
            else:
                kirim(f"\u2705 Cek kesehatan bot: winrate 3 minggu terakhir {wr:.0f}% (TP {h['TP']} / SL {h['SL']}), masih normal.")
    except Exception as e:
        print("Rekap mingguan gagal:", e)
    return True


def cek_siap(state, c, htf_c, pf, off):
    """Peringatan SIAP-SIAP: harga mendekati band searah tren 1 jam, calon sinyal Kualitas A. Bukan sinyal entry."""
    if len(c) < 60 or len(htf_c) < 60 or berita_diblok():
        return False
    cl = [x[4] for x in c]; h = [x[2] for x in c]; l = [x[3] for x in c]
    basis = sma(cl, BB_LEN)[-1]; sd = stdev(cl, BB_LEN)[-1]
    up, lo = basis + pf["bb"] * sd, basis - pf["bb"] * sd
    r = rsi(cl, pf["rsi_len"])[-1]; ax = adx(h, l, cl, ADX_LEN)[-1]
    e = ema([x[4] for x in htf_c], 50); slope = e[-1] - e[-6]
    p = cl[-1]
    pos = (p - lo) / (up - lo) * 100 if up > lo else 50
    side = None
    if slope > 0 and pos <= 15 and r <= 38:
        side = "BUY"
    elif slope < 0 and pos >= 85 and r >= 62:
        side = "SELL"
    if not side or ax >= pf["adx"]:
        return False
    key = "siap|" + side
    if time.time() - state.get(key, 0) < 2 * 3600:          # maks 1 peringatan per arah tiap 2 jam
        return False
    if state.get("GC=F|15m", 0) >= c[-1][0] - 2 * 900:      # sinyal baru saja terkirim
        return False
    o = off or 0
    band = lo if side == "BUY" else up
    jam = time.strftime("%H:%M", time.gmtime(c[-1][0] + 900 + 7 * 3600))
    teks = (f"\U0001f440 SIAP-SIAP {side} XAUUSD (15m) \u00b7 candle {jam} WIB\n\n"
            f"Harga {fmt(p - o)} sudah {'dekat / di bawah band bawah' if side == 'BUY' else 'dekat / di atas band atas'} "
            f"({fmt(band - o)}), RSI({pf['rsi_len']}) {r:.0f}, tren 1 jam {'naik' if side == 'BUY' else 'turun'}, "
            f"ADX {ax:.0f}.\n"
            f"Ini BELUM sinyal entry. Sinyal \u2b50 Kualitas A muncul kalau candle 15m berikutnya ditutup "
            f"kembali ke dalam band {'dengan RSI sempat < ' + str(pf['os']) if side == 'BUY' else 'dengan RSI sempat > ' + str(100 - pf['os'])}. "
            f"Kalau dalam \u00b11 jam tidak muncul sinyal, abaikan peringatan ini.")
    try:
        kirim(teks + peringatan_berita())
    except Exception as e:
        print("Kirim siap-siap gagal:", e)
        return False
    state[key] = int(time.time())
    print("Siap-siap:", side)
    return True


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


def ema(x, n):
    out, prev, k = [], None, 2 / (n + 1)
    for v in x:
        prev = v if prev is None else prev + k * (v - prev)
        out.append(prev)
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
def cari_sinyal(c, htf_c, pf=None, semua=False):
    pf = pf or PROFIL_DEFAULT
    t = [x[0] for x in c]; h = [x[2] for x in c]; l = [x[3] for x in c]; cl = [x[4] for x in c]
    basis = sma(cl, BB_LEN); sd = stdev(cl, BB_LEN)
    up = [None if b is None else b + pf["bb"] * s for b, s in zip(basis, sd)]
    lo = [None if b is None else b - pf["bb"] * s for b, s in zip(basis, sd)]
    r = rsi(cl, pf["rsi_len"])
    atr = rma(true_range(h, l, cl), ATR_LEN)
    ax = adx(h, l, cl, ADX_LEN)
    o = [x[1] for x in c]
    ht = [x[0] for x in htf_c]; hr = rsi([x[4] for x in htf_c], RSI_LEN)
    he = ema([x[4] for x in htf_c], 50)

    def htf_idx(ts):  # indeks bar TF atas terakhir yang sudah tutup sebelum ts
        j = None
        for k, tt in enumerate(ht):
            if tt <= ts - TF_DETIK_HTF:
                j = k
            else:
                break
        return j

    def htf_rsi_at(ts):
        j = htf_idx(ts)
        return None if j is None else hr[j]

    def htf_slope_at(ts):  # kemiringan EMA50 TF atas (5 bar terakhir)
        j = htf_idx(ts)
        return None if j is None or j < 55 else he[j] - he[j - 5]

    hasil = []
    for i in (range(60, len(c)) if semua else range(len(c) - CEK_BAR_TERAKHIR, len(c))):
        if i < 3 or None in (lo[i], lo[i - 1], up[i], up[i - 1], r[i], atr[i], ax[i]):
            continue
        rs3 = [v for v in r[i - 2:i + 1] if v is not None]
        hr_now = htf_rsi_at(t[i] + TF_DETIK_SIG)
        if hr_now is None:
            continue
        trend_ok = ax[i] < pf["adx"]
        if pf["mode"] == "wick":   # ekor candle ATAU close sebelumnya menembus band, close kembali ke dalam
            buy_px = (l[i] < lo[i] or cl[i - 1] < lo[i - 1]) and cl[i] > lo[i]
            sell_px = (h[i] > up[i] or cl[i - 1] > up[i - 1]) and cl[i] < up[i]
        else:                      # close sebelumnya di luar band, close sekarang kembali ke dalam
            buy_px = cl[i - 1] < lo[i - 1] and cl[i] > lo[i]
            sell_px = cl[i - 1] > up[i - 1] and cl[i] < up[i]
        htf_buy = (not pf["htf"]) or hr_now < 50
        htf_sell = (not pf["htf"]) or hr_now > 50
        side = None
        if buy_px and min(rs3) < pf["os"] and htf_buy:
            side = "BUY"
        elif sell_px and max(rs3) > 100 - pf["os"] and htf_sell:
            side = "SELL"
        if side and trend_ok and pf.get("warna"):   # candle sinyal harus searah (close > open untuk BUY)
            if (cl[i] - o[i]) * (1 if side == "BUY" else -1) <= 0:
                side = None
        kelas, slope = None, None
        if side and pf.get("kelas"):
            slope = htf_slope_at(t[i] + TF_DETIK_SIG)
            kelas = "A" if slope is not None and slope * (1 if side == "BUY" else -1) > 0 else "B"
            if kelas == "B" and pf.get("hanya_a"):
                side = None
        if side and trend_ok:
            e = cl[i]
            sl = e - pf["sl"] * atr[i] if side == "BUY" else e + pf["sl"] * atr[i]
            tp1 = basis[i]
            if (tp1 - e) * (1 if side == "BUY" else -1) <= 0.2 * abs(e - sl):
                continue   # TP terlalu dekat, tidak layak
            tp2 = up[i] if side == "BUY" else lo[i]
            hasil.append(dict(i=i, t=t[i], side=side, entry=e, sl=sl, tp1=tp1, tp2=tp2, atr=atr[i],
                              rr=abs(tp1 - e) / abs(e - sl), rsi=r[i], hrsi=hr_now, adx=ax[i],
                              rsi_ext=min(rs3) if side == "BUY" else max(rs3), kelas=kelas, slope=slope))
    return hasil


TF_DETIK_SIG = 0
TF_DETIK_HTF = 0


def fmt(x):
    if x >= 1000:
        return f"{x:,.2f}"
    if x >= 1:
        return f"{x:.3f}"
    return f"{x:.6f}"


def pesan(nama, tf, s, off=None, pf=None):
    pf = pf or PROFIL_DEFAULT
    live = s.get("live")              # harga live saat dikirim (XAU sudah dalam harga spot)
    s = ke_spot(s, off)
    jam = time.strftime("%d %b %H:%M", time.gmtime(s["t"] + TF_DETIK[tf] + 7 * 3600))
    buy = s["side"] == "BUY"
    ikon = "🟢 BUY" if buy else "🔴 SELL"
    band = "bawah" if buy else "atas"
    tembus = "ekor candle atau close sebelumnya" if pf["mode"] == "wick" else "close candle sebelumnya"
    kondisi = "oversold" if buy else "overbought"
    tekanan = "jual" if buy else "beli"
    arah = "pantulan naik" if buy else "koreksi turun"
    kelas = s.get("kelas")
    if kelas == "A":
        label = "⭐ KUALITAS A (searah tren 1 jam)"
    elif kelas == "B":
        label = "⚪ KUALITAS B (melawan tren 1 jam, opsional)"
    else:
        label = ""
    jelas = (f"Harga sempat menembus batas {band} Bollinger Band ({tembus}), lalu candle {tf} ditutup "
             f"kembali di dalam band. RSI({pf['rsi_len']}) sempat {kondisi} ({s['rsi_ext']:.0f}) dan sekarang "
             f"{s['rsi']:.0f}, tanda tekanan {tekanan} mulai habis sehingga peluang {arah} ke tengah band.")
    if pf["htf"]:
        jelas += f" RSI {HTF[tf]} {s['hrsi']:.0f} mendukung arah ini."
    if kelas == "A":
        jelas += f" Tren {HTF[tf]} (EMA50) sedang {'naik' if buy else 'turun'}, searah dengan sinyal ini."
    elif kelas == "B":
        jelas += (f" Tapi tren {HTF[tf]} (EMA50) sedang {'turun' if buy else 'naik'}, jadi sinyal ini melawan tren: "
                  f"di backtest hasilnya hampir impas. Boleh dilewati, atau pakai lot lebih kecil.")
    jelas += f" Pasar sedang sideways (ADX {s['adx']:.0f}), cocok untuk mean reversion."
    entry = live if live is not None else s["entry"]
    rr = abs(s["tp1"] - entry) / abs(entry - s["sl"]) if entry != s["sl"] else 0
    jelas += f" TP di tengah band (R:R {rr:.2f}), SL {pf['sl']}x ATR dari harga close candle sinyal."
    if kelas == "A":
        jelas += (f" Profit tipis: tutup setengah lot di TP cepat, sisanya biarkan ke TP. Kalau cuma pakai 0.01 lot, "
                  f"pilih salah satu: TP cepat (lebih sering kena) atau TP penuh (untung lebih besar).")
    if nama == "XAUUSD" and tf == "15m":
        jelas += (" Backtest 53 hari: Kualitas A ±68% kena TP lebih dulu (SL beruntun maks 2). "
                  "Kalau 4 jam belum kena TP/SL, pertimbangkan tutup.")
    catatan = ""
    if nama == "XAUUSD":
        catatan = (f"\nLevel dalam harga XAUUSD spot (futures - {off:.1f} USD, diukur pada menit yang sama)."
                   if off is not None else "\n⚠️ Harga spot gagal diambil: level masih harga futures GC=F, cek di chart broker.")
    catatan += peringatan_berita()
    if live is not None:
        baris_entry = (f"Entry: {fmt(entry)} (harga live saat dikirim)\n"
                       f"Close candle sinyal: {fmt(s['entry'])}\n")
    else:
        baris_entry = f"Entry: {fmt(s['entry'])}\n"
    return (f"{ikon} {nama} ({tf}) · {jam} WIB\n"
            + (f"{label}\n" if label else "") +
            f"\n{jelas}\n\n"
            f"{baris_entry}"
            + (f"TP cepat: {fmt(s['entry'] + TP_CEPAT * (s['tp1'] - s['entry']))} "
               f"(\u00b1{int(TP_CEPAT * 100)}% jalan ke TP, backtest \u00b173% kena)\n" if s.get("kelas") == "A" else "") +
            f"TP: {fmt(s['tp1'])} (lanjutan {fmt(s['tp2'])})\n"
            f"SL: {fmt(s['sl'])}\n"
            f"{catatan}\n"
            f"Sinyal bantu, bukan saran keuangan.")


def kirim(text, balas_ke=None):
    token = os.environ.get("TELEGRAM_TOKEN"); chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[DRY RUN]" + (f" (balas ke pesan {balas_ke})" if balas_ke else "") + "\n" + text + "\n"); return
    isi = {"chat_id": chat, "text": text}
    if balas_ke:   # tampil sebagai balasan (kutipan) atas pesan sinyal aslinya
        isi["reply_parameters"] = {"message_id": balas_ke, "allow_sending_without_reply": True}
    data = json.dumps(isi).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        try:
            return json.loads(r.read().decode())["result"]["message_id"]
        except Exception:
            return None


def hapus_pesan(message_id):
    """Hapus pesan bot dari chat Telegram (bisa sampai 48 jam setelah dikirim)."""
    token = os.environ.get("TELEGRAM_TOKEN"); chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[DRY RUN] hapus pesan", message_id); return True
    data = json.dumps({"chat_id": chat, "message_id": message_id}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/deleteMessage", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return bool(json.loads(r.read().decode()).get("ok"))
    except Exception as e:
        print("Hapus pesan gagal:", e)
        return False


def diagnosa_bar(c, htf_c, pf, t):
    """Syarat mana yang gagal pada candle t (untuk penjelasan ABORT)."""
    idx = next((k for k, x in enumerate(c) if x[0] == t), None)
    if idx is None:
        return "candle sinyal tidak ada lagi di data Yahoo"
    h = [x[2] for x in c]; l = [x[3] for x in c]; cl = [x[4] for x in c]; o = [x[1] for x in c]
    basis = sma(cl, BB_LEN); sd = stdev(cl, BB_LEN)
    up = [None if b is None else b + pf["bb"] * v for b, v in zip(basis, sd)]
    lo = [None if b is None else b - pf["bb"] * v for b, v in zip(basis, sd)]
    r = rsi(cl, pf["rsi_len"]); ax = adx(h, l, cl, ADX_LEN)[idx]
    rs3 = [v for v in r[idx - 2:idx + 1] if v is not None]
    i = idx
    gagal = []
    if l[i] < lo[i] or cl[i - 1] < lo[i - 1] or cl[i] < lo[i]:   # calon BUY
        if not ((l[i] < lo[i] or cl[i - 1] < lo[i - 1]) and cl[i] > lo[i]):
            gagal.append("close candle tidak lagi kembali ke atas band bawah")
        if min(rs3) >= pf["os"]:
            gagal.append(f"RSI({pf['rsi_len']}) terendah jadi {min(rs3):.0f} (perlu < {pf['os']})")
    elif h[i] > up[i] or cl[i - 1] > up[i - 1] or cl[i] > up[i]:  # calon SELL
        if not ((h[i] > up[i] or cl[i - 1] > up[i - 1]) and cl[i] < up[i]):
            gagal.append("close candle tidak lagi kembali ke bawah band atas")
        if max(rs3) <= 100 - pf["os"]:
            gagal.append(f"RSI({pf['rsi_len']}) tertinggi jadi {max(rs3):.0f} (perlu > {100 - pf['os']})")
    else:
        gagal.append("harga candle tidak lagi menyentuh Bollinger Band")
    if ax >= pf["adx"]:
        gagal.append(f"ADX jadi {ax:.0f} (batas < {pf['adx']})")
    if not gagal:
        gagal.append("TP jadi terlalu dekat dengan entry")
    return "; ".join(gagal) + f" [candle O {o[i]:.2f} H {h[i]:.2f} L {l[i]:.2f} C {cl[i]:.2f}]"


def cek_validitas(state, sym, tf, c, semua_t, nama, htf_c=None, pf=None):
    """Sinyal yang baru terkirim (< BATAS_CEK_ULANG) dicek ulang. Kalau polanya hilang di MISS_ABORT
    pengecekan berturut-turut (bukan cuma sekali karena data Yahoo sempat beda) -> kirim peringatan ABORT."""
    berubah = False
    pesan_ids = state.setdefault("pesan", {})
    miss = state.setdefault("miss", {})
    for kunci, v in list(pesan_ids.items()):
        mid, dikirim = v[0], v[1]
        k_sym, k_tf, t = kunci.split("|")
        if (k_sym, k_tf) != (sym, tf):
            continue
        if time.time() - dikirim > BATAS_CEK_ULANG:
            del pesan_ids[kunci]; miss.pop(kunci, None); berubah = True   # lewat masa cek -> sinyal tetap berlaku
            continue
        t = int(t)
        ada_candle = any(x[0] == t for x in c)
        if t % TF_DETIK[tf] == 0 and ada_candle and t in semua_t:
            if miss.pop(kunci, None) is not None:
                berubah = True
            continue   # masih valid
        if not ada_candle and c and t > c[-1][0]:
            continue   # data belum sampai (jarang) -> cek lagi nanti
        detail = "jam candle tidak valid" if t % TF_DETIK[tf] else (
            diagnosa_bar(c, htf_c, pf, t) if pf else "pola sinyal hilang setelah data candle diperbarui")
        miss[kunci] = miss.get(kunci, 0) + 1; berubah = True
        print(f"Pola hilang ({miss[kunci]}/{MISS_ABORT}):", kunci, detail)
        if miss[kunci] < MISS_ABORT:
            continue   # tunggu satu putaran lagi; sering cuma beda data sesaat
        # Pesan sinyal asli TIDAK dihapus (tetap jadi catatan); kirim peringatan ABORT sebagai balasannya.
        jam = time.strftime("%d %b %H:%M", time.gmtime(t + TF_DETIK[tf] + 7 * 3600))
        try:
            kirim(f"⚠️ SINYAL ABORT — {nama} {tf} ({jam} WIB)\n\n"
                  f"Alasan: data candle sinyal direvisi oleh sumber data, sehingga syaratnya tidak terpenuhi lagi: {detail.split(' [')[0]}.\n"
                  f"Abaikan sinyal yang dibalas ini. Kalau sudah terlanjur entry, kelola manual dari chart broker.\n"
                  f"Sinyal ini tidak dihitung di /rekap.", balas_ke=mid)
        except Exception as e:
            print("Kirim peringatan abort gagal:", e)
            continue   # coba lagi di putaran berikutnya
        state.setdefault("batal", []).append(f"{sym}|{tf}|{t}")
        for e in state.get("ea", []):
            if e["id"] == f"{nama}{tf}{t}":
                e["status"] = "BATAL"   # EA akan menutup posisinya
        print("Sinyal di-abort:", kunci, detail)
        del pesan_ids[kunci]; miss.pop(kunci, None); berubah = True
    return berubah


EA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sinyal_ea.txt")
EA_HORIZON_BAR = 16      # sama dengan batas /rangkuman: 16 candle (15m = 4 jam, 1h = 16 jam)
EA_ASET = {"XAUUSD"}     # aset yang diterbitkan untuk EA MT5


def catat_ea(state, nama, tf, s, off):
    """Simpan sinyal untuk EA MT5 (harga spot). XAU tanpa konversi spot tidak diterbitkan."""
    if nama not in EA_ASET or (nama == "XAUUSD" and off is None):
        return
    sp = ke_spot(s, off)
    t_tutup = s["t"] + TF_DETIK[tf]
    state.setdefault("ea", []).append(dict(
        id=f"{nama}{tf}{s['t']}", nama=nama, tf=tf, side=s["side"],
        entry=round(sp["entry"], 2), tp=round(sp["tp1"], 2), sl=round(sp["sl"], 2),
        t_tutup=t_tutup, kedaluwarsa=t_tutup + EA_HORIZON_BAR * TF_DETIK[tf], status="AKTIF"))


def tulis_file_ea(state):
    """sinyal_ea.txt: satu sinyal per baris, dipisah ';' supaya mudah dibaca EA MQL5. Simpan 48 jam terakhir."""
    batas = time.time() - 48 * 3600
    state["ea"] = [e for e in state.get("ea", []) if e["t_tutup"] >= batas]
    baris = ["# id;nama;tf;side;entry;tp;sl;t_tutup_utc;kedaluwarsa_utc;status"]
    for e in state["ea"]:
        baris.append(";".join(str(e[k]) for k in ("id", "nama", "tf", "side", "entry", "tp", "sl",
                                                   "t_tutup", "kedaluwarsa", "status")))
    isi = "\n".join(baris) + "\n"
    try:
        if open(EA_FILE).read() == isi:
            return
    except Exception:
        pass
    open(EA_FILE, "w").write(isi)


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


def backtest(nama, src, sym, tf="15m", horizon=16, biaya=0.4):
    """Uji aturan live (fungsi cari_sinyal yang sama) pada data ~60 hari."""
    global TF_DETIK_SIG, TF_DETIK_HTF
    if src != "yahoo":
        return f"{nama} {tf}: backtest hanya untuk data Yahoo"
    d = http_json(f"https://query2.finance.yahoo.com/v8/finance/chart/{sym}?range=60d&interval=15m")
    r = d["chart"]["result"][0]; q = r["indicators"]["quote"][0]
    c = [(int(t), float(o), float(h), float(l), float(x)) for t, o, h, l, x in
         zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"]) if None not in (o, h, l, x) and int(t) % 900 == 0]
    c = tutup_saja(c, "15m")
    if tf == "1h":
        c = resample(c, 3600)
    htf_c = resample(c, TF_DETIK[HTF[tf]])
    TF_DETIK_SIG, TF_DETIK_HTF = TF_DETIK[tf], TF_DETIK[HTF[tf]]
    pf = profil(sym, tf)
    hasil, last = [], -10**9
    for s in cari_sinyal(c, htf_c, pf, semua=True):
        i = s["i"]
        if i - last <= pf["cd"] or i >= len(c) - 1:
            continue
        arah = 1 if s["side"] == "BUY" else -1
        risk = abs(s["entry"] - s["sl"]); res = None
        for k in range(i + 1, min(i + horizon, len(c) - 1) + 1):
            hi, lo_ = c[k][2], c[k][3]
            if (lo_ <= s["sl"]) if arah == 1 else (hi >= s["sl"]):
                res = -1.0; break
            if (hi >= s["tp1"]) if arah == 1 else (lo_ <= s["tp1"]):
                res = (s["tp1"] - s["entry"]) * arah / risk; break
        if res is None:
            k = min(i + horizon, len(c) - 1); res = (c[k][4] - s["entry"]) * arah / risk
        hasil.append(res - biaya / risk); last = i
    hari = len({time.strftime("%Y-%m-%d", time.gmtime(x[0] + 7 * 3600)) for x in c})
    n = len(hasil)
    if not n:
        return f"{nama} {tf}: 0 sinyal dalam {hari} hari"
    win = sum(1 for x in hasil if x > 0) / n * 100
    gp = sum(x for x in hasil if x > 0); gl = -sum(x for x in hasil if x < 0)
    return (f"{nama} {tf} [{pf['nama']}]: {n} sinyal / {hari} hari = {n / hari:.2f} per hari | "
            f"winrate {win:.1f}% | rata-rata {sum(hasil) / n:+.3f}R | PF {gp / gl if gl else 99:.2f} | total {sum(hasil):+.1f}R")


def alasan_tidak_ada(c, htf_c, tf, pf, off=None):
    """Jelaskan syarat mana yang belum terpenuhi pada candle tertutup terakhir."""
    h = [x[2] for x in c]; l = [x[3] for x in c]; cl = [x[4] for x in c]
    basis = sma(cl, BB_LEN)[-1]; sd = stdev(cl, BB_LEN)[-1]
    sd2 = stdev(cl, BB_LEN)[-2]; basis2 = sma(cl, BB_LEN)[-2]
    up, lo = basis + pf["bb"] * sd, basis - pf["bb"] * sd
    up2, lo2 = basis2 + pf["bb"] * sd2, basis2 - pf["bb"] * sd2
    r = rsi(cl, pf["rsi_len"]); rs3 = [v for v in r[-3:] if v is not None]
    ax = adx(h, l, cl, ADX_LEN)[-1]
    hr = rsi([x[4] for x in htf_c], RSI_LEN)[-1]
    p = cl[-1]
    pos = (p - lo) / (up - lo) * 100 if up > lo else 50
    sisi = "SELL" if pos >= 50 else "BUY"
    kurang, ok = [], []
    if sisi == "SELL":
        tembus = (h[-1] > up or cl[-2] > up2) if pf["mode"] == "wick" else cl[-2] > up2
        balik = p < up
        if not tembus:
            kurang.append(f"harga belum menembus band atas (posisi {pos:.0f}% band)")
        elif not balik:
            kurang.append("harga masih di atas band atas, tunggu candle close kembali ke dalam")
        else:
            ok.append("pola tembus-balik band atas ✓")
        if max(rs3) > 100 - pf["os"]:
            ok.append(f"RSI({pf['rsi_len']}) {max(rs3):.0f} ✓")
        else:
            kurang.append(f"RSI({pf['rsi_len']}) {r[-1]:.0f}, perlu sempat > {100 - pf['os']}")
        if pf["htf"]:
            (ok if hr > 50 else kurang).append(f"RSI {HTF[tf]} {hr:.0f}" + (" ✓" if hr > 50 else ", perlu > 50"))
    else:
        tembus = (l[-1] < lo or cl[-2] < lo2) if pf["mode"] == "wick" else cl[-2] < lo2
        balik = p > lo
        if not tembus:
            kurang.append(f"harga belum menembus band bawah (posisi {pos:.0f}% band)")
        elif not balik:
            kurang.append("harga masih di bawah band bawah, tunggu candle close kembali ke dalam")
        else:
            ok.append("pola tembus-balik band bawah ✓")
        if min(rs3) < pf["os"]:
            ok.append(f"RSI({pf['rsi_len']}) {min(rs3):.0f} ✓")
        else:
            kurang.append(f"RSI({pf['rsi_len']}) {r[-1]:.0f}, perlu sempat < {pf['os']}")
        if pf["htf"]:
            (ok if hr < 50 else kurang).append(f"RSI {HTF[tf]} {hr:.0f}" + (" ✓" if hr < 50 else ", perlu < 50"))
    if ax < pf["adx"]:
        ok.append(f"ADX {ax:.0f} ✓")
    else:
        kurang.append(f"ADX {ax:.0f} (trending kuat, batas < {pf['adx']})")
    if not kurang:
        kurang.append("pola ada tapi melawan tren 1 jam (hanya Kualitas A yang dikirim), atau TP terlalu dekat / sudah terkirim")
    harga = fmt(p - (off or 0))
    return f"  {tf} ({harga}) calon {sisi}: belum karena " + "; ".join(kurang) + (f". Sudah: " + ", ".join(ok) if ok else "")


def sinyal_masih_valid(c, htf_c, pf, tf, maks_bar=8):
    """Sinyal dalam ~2 jam (15m) terakhir yang belum kena TP/SL dan harga masih dekat entry."""
    hasil = []
    for s in cari_sinyal(c, htf_c, pf, semua=True):
        if s["i"] < len(c) - maks_bar or s["i"] >= len(c) - CEK_BAR_TERAKHIR:
            continue
        arah = 1 if s["side"] == "BUY" else -1
        kena = False
        for k in range(s["i"] + 1, len(c)):
            if (c[k][3] <= s["sl"] if arah == 1 else c[k][2] >= s["sl"]) or \
               (c[k][2] >= s["tp1"] if arah == 1 else c[k][3] <= s["tp1"]):
                kena = True; break
        jarak_tp = abs(s["tp1"] - s["entry"])
        maju = (c[-1][4] - s["entry"]) * arah
        if not kena and maju < 0.3 * jarak_tp:
            hasil.append(s)
    return hasil[-1:]


def ada_perintah_scan(state):
    """Cek pesan Telegram baru (getUpdates). Kembalikan set perintah: {'scan', 'rangkuman'}."""
    token = os.environ.get("TELEGRAM_TOKEN"); chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return set()
    try:
        off = state.get("tg_offset", 0)
        d = http_json(f"https://api.telegram.org/bot{token}/getUpdates?offset={off + 1}&timeout=0", tries=1)
    except Exception as e:   # misal webhook aktif (409) -> abaikan
        print("getUpdates dilewati:", e)
        return set()
    minta = set()
    for u in d.get("result", []):
        state["tg_offset"] = max(state.get("tg_offset", 0), u["update_id"])
        m = u.get("message") or {}
        teks = (m.get("text") or "").strip().lower()
        if str(m.get("chat", {}).get("id")) != str(chat):
            continue
        cmd = teks.split()[0].split("@")[0] if teks else ""
        if cmd in ("/start", "/scan", "/sinyal"):
            minta.add("scan")
        elif cmd in ("/rangkuman", "/rekap", "/hasil"):
            minta.add("rangkuman")
        elif cmd in ("/analisa", "/berita", "/pasar"):
            minta.add("analisa")
    return minta


def riwayat_terkirim():
    """Semua (simbol|tf, waktu bar) sinyal yang pernah terkirim. Dibaca dari state.json["riwayat"];
    kalau belum ada (versi lama), dari riwayat git state.json."""
    try:
        st = json.load(open(STATE_FILE))
    except Exception:
        st = {}
    if "riwayat" in st:
        hasil = set()
        for x in st["riwayat"]:
            sym, tf, t = x.split("|")
            hasil.add((f"{sym}|{tf}", int(t)))
        return sorted(hasil, key=lambda x: x[1])
    return riwayat_git()


def riwayat_git():
    """Riwayat sinyal terkirim dari semua versi state.json di git (dipakai sekali untuk migrasi)."""
    import subprocess
    folder = os.path.dirname(os.path.abspath(__file__))
    versi = []
    try:
        hs = subprocess.run(["git", "log", "--format=%H", "--", "state.json"], cwd=folder,
                            capture_output=True, text=True, timeout=30).stdout.split()
        for h in hs:
            out = subprocess.run(["git", "show", f"{h}:state.json"], cwd=folder,
                                 capture_output=True, text=True, timeout=30).stdout
            versi.append(out)
    except Exception as e:
        print("git log gagal:", e)
    try:
        versi.append(open(STATE_FILE).read())
    except Exception:
        pass
    hasil = set()
    for v in versi:
        try:
            d = json.loads(v)
        except Exception:
            continue
        for k, t in d.items():
            if "|" in k and isinstance(t, int) and not k.startswith("lewat|"):
                hasil.add((k, t))
    return sorted(hasil, key=lambda x: x[1])


def nilai_hasil(c, s, horizon=16):
    """Cek apa yang kena duluan setelah sinyal: TP, SL, kedaluwarsa, atau masih berjalan."""
    arah = 1 if s["side"] == "BUY" else -1
    risk = abs(s["entry"] - s["sl"])
    akhir = min(s["i"] + horizon, len(c) - 1)
    for k in range(s["i"] + 1, akhir + 1):
        if (c[k][3] <= s["sl"]) if arah == 1 else (c[k][2] >= s["sl"]):
            return "SL", -1.0
        if (c[k][2] >= s["tp1"]) if arah == 1 else (c[k][3] <= s["tp1"]):
            return "TP", (s["tp1"] - s["entry"]) * arah / risk
    r = (c[akhir][4] - s["entry"]) * arah / risk
    return ("KEDALUWARSA" if s["i"] + horizon <= len(c) - 1 else "BERJALAN"), r


def kirim_rangkuman(hari=7, diam=False):
    global TF_DETIK_SIG, TF_DETIK_HTF
    batas = time.time() - hari * 86400
    try:
        _st = json.load(open(STATE_FILE))
        batal, detail = set(_st.get("batal", [])), _st.get("detail", {})
    except Exception:
        batal, detail = set(), {}
    daftar = [(k, t) for k, t in riwayat_terkirim() if t >= batas and f"{k}|{t}" not in batal
              and k.split("|")[1] in TF_DETIK and t % TF_DETIK[k.split("|")[1]] == 0]
    if not daftar:
        if not diam:
            kirim(f"📒 Rangkuman {hari} hari: belum ada sinyal otomatis yang terkirim.")
        return {"TP": 0, "SL": 0}
    nama_dari = {sym: (nama, src) for nama, (src, sym) in ASET.items()}
    cache, baris = {}, []
    hit = {"TP": 0, "SL": 0, "KEDALUWARSA": 0, "BERJALAN": 0}
    total_r = 0.0
    per_kelas = {}   # "A"/"B" -> [tp, sl, total_r]
    for key, t in daftar:
        sym, tf = key.split("|")
        if sym not in nama_dari:
            continue
        nama, src = nama_dari[sym]
        try:
            if (sym, tf) not in cache:
                raw = candles_coinbase_panjang(sym, tf, hari + 2) if src == "coinbase" else ambil(src, sym, tf)
                c = tutup_saja(raw, tf)
                if tf == "15m":
                    htf_c = tutup_saja(ambil(src, sym, "1h"), "1h")
                else:
                    htf_c = tutup_saja(resample(c, TF_DETIK["4h"]), "4h")
                TF_DETIK_SIG, TF_DETIK_HTF = TF_DETIK[tf], TF_DETIK[HTF[tf]]
                semua = {x["t"]: x for x in cari_sinyal(c, htf_c, profil(sym, tf), semua=True)}
                cache[(sym, tf)] = (c, semua, selisih_futures(sym, raw))
            c, semua, off = cache[(sym, tf)]
        except Exception as e:
            baris.append(f"⚠️ {nama} {tf}: gagal ambil data ({e})"); continue
        jam = time.strftime("%d/%m %H:%M", time.gmtime(t + TF_DETIK[tf] + 7 * 3600))
        s = semua.get(t)
        simpan = detail.get(f"{key}|{t}")
        if simpan:   # pakai level yang benar-benar dikirim (tidak tergantung hitung ulang pola)
            idx = next((k for k, x in enumerate(c) if x[0] == t), None)
            if idx is not None:
                s = dict(simpan, i=idx, t=t)
        if not s:
            baris.append(f"❔ {jam} {nama} {tf}: tidak bisa dicek ulang (aturan sinyal sudah diganti / data tidak valid)"); continue
        status, r = nilai_hasil(c, s)
        hit[status] += 1
        if status in ("TP", "SL", "KEDALUWARSA"):
            total_r += r
        if s.get("kelas"):
            pk = per_kelas.setdefault(s["kelas"], [0, 0, 0.0])
            if status == "TP":
                pk[0] += 1
            elif status == "SL":
                pk[1] += 1
            if status in ("TP", "SL", "KEDALUWARSA"):
                pk[2] += r
        ikon = {"TP": "✅", "SL": "❌", "KEDALUWARSA": "⏱", "BERJALAN": "⏳"}[status]
        ket = {"TP": "kena TP", "SL": "kena SL", "KEDALUWARSA": "4 jam tanpa TP/SL", "BERJALAN": "masih berjalan"}[status]
        entry = fmt(s["entry"] - (off or 0))
        kls = {"A": " ⭐A", "B": " ⚪B"}.get(s.get("kelas"), "")
        baris.append(f"{ikon} {jam} {nama} {tf}{kls} {s['side']} @ {entry}: {ket} ({r:+.2f}R)")
    selesai = hit["TP"] + hit["SL"]
    wr = f"{hit['TP'] / selesai * 100:.0f}%" if selesai else "-"
    kepala = (f"📒 Rangkuman sinyal {hari} hari terakhir\n"
              f"✅ Berhasil (TP): {hit['TP']}   ❌ Gagal (SL): {hit['SL']}\n"
              f"⏱ Kedaluwarsa: {hit['KEDALUWARSA']}   ⏳ Berjalan: {hit['BERJALAN']}\n"
              f"Winrate (TP vs SL): {wr} | Total: {total_r:+.2f}R\n")
    for k, nm in (("A", "⭐ Kualitas A"), ("B", "⚪ Kualitas B")):
        if k in per_kelas:
            tp_, sl_, r_ = per_kelas[k]
            wr_k = f"{tp_ / (tp_ + sl_) * 100:.0f}%" if tp_ + sl_ else "-"
            kepala += f"{nm}: TP {tp_} / SL {sl_}, winrate {wr_k}, total {r_:+.2f}R\n"
    isi = "\n".join(baris[-35:])
    if diam:
        return hit
    kirim(kepala + "\n" + isi + "\n\nR = kelipatan risiko (jarak entry ke SL). Harga XAU ≈ spot. Bukan saran keuangan.")
    return hit


def scan_sekarang():
    """Mode --scan: dipicu /start di Telegram. Kirim sinyal bagus, atau alasan kenapa tidak ada."""
    global TF_DETIK_SIG, TF_DETIK_HTF
    jam = time.strftime("%d %b %H:%M", time.gmtime(time.time() + 7 * 3600))
    if not KALENDER:
        try:
            kalender_usd(json.load(open(STATE_FILE)))
        except Exception:
            kalender_usd()
    temuan, alasan = [], []
    for nama, (src, sym) in ASET.items():
        try:
            raw15 = ambil(src, sym, "15m")
            off = selisih_futures(sym, raw15)
            c15 = tutup_saja(raw15, "15m")
            c1h = tutup_saja(ambil(src, sym, "1h"), "1h")
            c4h = tutup_saja(resample(c1h, TF_DETIK["4h"]), "4h")
            baris = []
            for tf, c, hc in (("15m", c15, c1h), ("1h", c1h, c4h)):
                if tf not in tf_aset(nama):
                    continue
                TF_DETIK_SIG, TF_DETIK_HTF = TF_DETIK[tf], TF_DETIK[HTF[tf]]
                pf = profil(sym, tf)
                baru = cari_sinyal(c, hc, pf)
                if baru:
                    temuan.append(pesan(nama, tf, baru[-1], off, pf))
                    continue
                lama = sinyal_masih_valid(c, hc, pf, tf)
                if lama:
                    s = lama[-1]
                    temuan.append("♻️ MASIH VALID (sinyal " + str(len(c) - 1 - s["i"]) + " candle lalu, harga sekarang "
                                  + fmt(c[-1][4] - (off or 0)) + ")\n\n" + pesan(nama, tf, s, off, pf))
                    continue
                baris.append(alasan_tidak_ada(c, hc, tf, pf, off))
            if baris:
                alasan.append(f"{nama}\n" + "\n".join(baris))
        except Exception as e:
            alasan.append(f"{nama}: gagal ambil data ({e})")
    if temuan:
        kirim(f"🔍 Scan {jam} WIB: ada {len(temuan)} sinyal layak, detail di pesan berikut.")
        for t in temuan:
            kirim(t)
    info = ""
    blok = berita_diblok()
    if blok:
        info = f"\n\n⛔ Sekarang dekat berita {blok[1]} ({jam_wib(blok[0], '%H:%M')} WIB): bot tidak mengirim sinyal baru sampai 30 menit setelah rilis."
    else:
        ev = berita_mendatang(6)
        if ev:
            info = "\n\n📅 Berita USD berdampak tinggi 6 jam ke depan: " + "; ".join(
                f"{e[1]} {jam_wib(e[0], '%H:%M')} WIB" for e in ev)
    if alasan:
        judul = "Belum ada sinyal yang layak saat ini. Alasannya:" if not temuan else "Timeframe lain belum memenuhi syarat:"
        kirim(f"🔍 Scan {jam} WIB\n{judul}\n\n" + "\n\n".join(alasan) + info
              + "\n\nKirim /start untuk scan ulang, /analisa untuk analisa pasar lengkap. Bukan saran keuangan.")
    elif info:
        kirim(f"🔍 Scan {jam} WIB{info}")


def main():
    global TF_DETIK_SIG, TF_DETIK_HTF
    try:
        SPOT_SAMPEL[:] = json.load(open(STATE_FILE)).get("spot_xau", [])
    except Exception:
        pass
    if "--rangkuman" in sys.argv:
        kirim_rangkuman()
        return
    if "--scan" in sys.argv:
        scan_sekarang()
        return
    if "--backtest" in sys.argv:
        baris = ["🧪 Backtest 60 hari (biaya spread 0.4 USD, batas 4 jam)"]
        for tf in TIMEFRAME:
            try:
                baris.append(backtest("XAUUSD", "yahoo", "GC=F", tf))
            except Exception as e:
                baris.append(f"XAUUSD {tf}: gagal ({e})")
        print("\n".join(baris))
        kirim("\n".join(baris))
        return
    if "--ringkasan" in sys.argv:       # jadwal GitHub 07:03/19:03 -> analisa (tidak dobel dengan putaran 5 menit)
        try:
            state = json.load(open(STATE_FILE))
        except Exception:
            state = {}
        if slot_analisa(state):
            json.dump(state, open(STATE_FILE, "w"), indent=1, sort_keys=True)
        return
    if "--tes" in sys.argv:
        kirim("✅ Bot sinyal aktif. Memantau XAUUSD di 15m & 1h (RSI + Bollinger) + kalender berita USD.")
        return
    try:
        state = json.load(open(STATE_FILE))
    except Exception:
        state = {}
    berubah, error = False, []
    SPOT_SAMPEL[:] = state.get("spot_xau", [])
    if "riwayat" not in state:            # migrasi sekali: riwayat sinyal dari git -> state
        state["riwayat"] = [f"{k}|{t}" for k, t in riwayat_git()]
        berubah = True
    kal_lama = (state.get("kalender") or {}).get("t")
    kalender_usd(state)
    if (state.get("kalender") or {}).get("t") != kal_lama:
        berubah = True
    off_lama = state.get("tg_offset", 0)
    perintah = ada_perintah_scan(state)
    if "scan" in perintah:
        scan_sekarang()
    if "rangkuman" in perintah:
        kirim_rangkuman()
    if "analisa" in perintah:
        try:
            kirim(analisa_pasar())
        except Exception as e:
            kirim(f"Analisa gagal dibuat: {e}")
    if slot_analisa(state):
        berubah = True
    if rekap_mingguan(state):
        berubah = True
    if state.get("tg_offset", 0) != off_lama:
        berubah = True
    siap_data = None
    for nama, (src, sym) in ASET.items():
        data_1h = None
        off = "belum"
        for tf in tf_aset(nama):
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
                pf = profil(sym, tf)
                if any(k.startswith(f"{sym}|{tf}|") for k in state.get("pesan", {})):
                    semua_t = {x["t"] for x in cari_sinyal(c, htf_c, pf, semua=True)}
                    if cek_validitas(state, sym, tf, c, semua_t, nama, htf_c, pf):
                        berubah = True
                if tf == "15m" and pf.get("hanya_a"):
                    siap_data = (c, htf_c, pf, None if off == "belum" else off)
                for s in cari_sinyal(c, htf_c, pf):
                    key = f"{sym}|{tf}"
                    last = state.get(key, 0)
                    if s["t"] <= max(last, state.get("lewat|" + key, 0)):
                        continue  # sudah dikirim / sudah dilewati
                    if last and (s["t"] - last) / TF_DETIK[tf] <= pf["cd"]:
                        continue
                    berubah = True
                    umur = time.time() - (s["t"] + TF_DETIK[tf])
                    if umur > BATAS_TELAT:   # candle sudah lama tutup -> harga entry basi, jangan kirim
                        state["lewat|" + key] = s["t"]
                        print(f"Dilewati (basi {umur / 60:.0f} menit):", key, s["side"])
                        continue
                    blok = berita_diblok()
                    if blok:
                        state["lewat|" + key] = s["t"]
                        print("Dilewati (dekat berita):", key, blok[1])
                        continue
                    off_ok = None if off == "belum" else off
                    if sym == "GC=F" and off_ok is None:
                        state["lewat|" + key] = s["t"]
                        print("Dilewati (selisih spot tidak diketahui):", key)
                        continue
                    # Cek harga LIVE: jangan kirim sinyal yang harganya sudah lewat SL/TP atau sudah lari jauh ke TP
                    sp = ke_spot(s, off_ok)
                    live = harga_live(nama, sym)
                    if live is not None:
                        arah = 1 if s["side"] == "BUY" else -1
                        jarak_tp = (sp["tp1"] - sp["entry"]) * arah
                        maju = (live - sp["entry"]) * arah
                        alasan_lewat = None
                        if (live - sp["sl"]) * arah <= 0:
                            alasan_lewat = "harga live sudah melewati SL"
                        elif (live - sp["tp1"]) * arah >= 0:
                            alasan_lewat = "harga live sudah mencapai TP"
                        elif jarak_tp > 0 and maju > MAKS_KEJAR * jarak_tp:
                            alasan_lewat = f"harga live sudah bergerak {maju / jarak_tp * 100:.0f}% ke TP"
                        if alasan_lewat:
                            state["lewat|" + key] = s["t"]
                            print("Dilewati:", key, s["side"], alasan_lewat)
                            continue
                        s["live"] = live
                    state[key] = s["t"]
                    state.setdefault("riwayat", []).append(f"{key}|{s['t']}")
                    state.setdefault("detail", {})[f"{key}|{s['t']}"] = {
                        k: (round(s[k], 3) if isinstance(s[k], float) else s[k])
                        for k in ("side", "entry", "sl", "tp1", "tp2", "kelas")}
                    mid = kirim(pesan(nama, tf, s, off_ok, pf))
                    if mid:
                        state.setdefault("pesan", {})[f"{key}|{s['t']}"] = [mid, int(time.time())]
                    catat_ea(state, nama, tf, s, None if off == "belum" else off)
                    print("Terkirim:", key, s["side"])
            except Exception as e:  # satu aset gagal tidak menghentikan yang lain
                error.append(f"{nama} {tf}: {e}")
    tulis_file_ea(state)   # selalu ada file untuk EA (juga memangkas entri > 48 jam)
    if siap_data:
        try:
            if cek_siap(state, *siap_data):
                berubah = True
        except Exception as e:
            print("Cek siap-siap gagal:", e)
    if SPOT_SAMPEL != state.get("spot_xau", []):
        state["spot_xau"] = SPOT_SAMPEL[-60:]
        berubah = True
    batas_riwayat = time.time() - 30 * 86400
    state["riwayat"] = [x for x in state.get("riwayat", []) if int(x.split("|")[2]) >= batas_riwayat]
    state["detail"] = {k: v for k, v in state.get("detail", {}).items() if int(k.split("|")[2]) >= batas_riwayat}
    if berubah:
        json.dump(state, open(STATE_FILE, "w"), indent=1, sort_keys=True)
    for e in error:
        print("GAGAL:", e)
    if error and len(error) == len(ASET) * len(TIMEFRAME):
        sys.exit(1)


if __name__ == "__main__":
    main()
