# Bot Sinyal Trading (gratis)

Mengirim sinyal **mean reversion RSI + Bollinger Bands** ke Telegram (@sinyal_akbar_mr_bot)
untuk XAU (Gold futures GC=F), BTC, ETH, SOL di timeframe **15m** dan **1h**.
Jalan otomatis tiap 15 menit di GitHub Actions — gratis untuk repo publik.

## Secrets yang wajib diisi
Settings → Secrets and variables → Actions → New repository secret
- `TELEGRAM_TOKEN` — token dari @BotFather
- `TELEGRAM_CHAT_ID` — chat id kamu

## Tes
Actions → Sinyal Trading → Run workflow (centang "tes") → pesan "Bot sinyal aktif" masuk ke Telegram.

## Catatan
- Harga emas memakai futures GC=F (Yahoo), bisa beda beberapa dolar dari XAUUSD spot broker.
- Jadwal GitHub kadang telat beberapa menit.
- Ubah aset/parameter di bagian "Pengaturan" pada `sinyal.py`.
- Sinyal bantu, **bukan saran keuangan**.
