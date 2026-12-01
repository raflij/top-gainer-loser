# PRD: Binance Futures Daily Scalping AI Analyzer

## Introduction

Bot Telegram untuk daily scalping pasar Binance USDT-M Futures. Pengguna mengirim teks laporan pasar dari monitor yang sudah ada (5 koin terkuat + 5 terlemah). Bot mengambil kondisi pasar terbaru untuk 10 koin tersebut ditambah BTCUSDT, meminta AI (API kompatibel Anthropic) memilih satu kandidat LONG dan satu kandidat SHORT beserta area Entry, Stop Loss, dan Take Profit. Program memeriksa setiap hasil AI terhadap aturan numerik sebelum mengirim laporan akhir ke Telegram.

Sistem ini adalah pengembangan dari monitor pasar yang sudah ada di repository ini. Kode lama (round pipeline monitor) dipertahankan sebagai sumber laporan input. Kode analyzer baru berada di modul terpisah dengan batas yang jelas: modul analyzer tidak boleh mengubah perilaku pipeline monitor, dan pipeline monitor tidak boleh mengubah modul analyzer secara langsung.

## Goals

1. Menerima laporan pasar teks dari Telegram hanya dari user_id yang diizinkan.
2. Membaca 5 koin terkuat dan 5 koin terlemah beserta perubahan harga, harga, dan volume dari teks laporan.
3. Mengambil data Binance terbaru (harga, mark price, kline 1m/5m/15m/1h, depth bid/ask, funding rate, status pasangan) untuk 10 koin plus BTCUSDT.
4. Meminta AI memilih kandidat LONG (dari 5 terkuat) dan SHORT (dari 5 terlemah) beserta Entry 1/2, SL, TP1/TP2/TP3, alasan, dan tingkat penilaian.
5. Memeriksa hasil AI secara numerik: arah harga, posisi SL/TP terhadap Entry, R:R minimal 1:1,5, jumlah Entry maksimal 2, jumlah TP maksimal 3.
6. Mengambil ulang harga kandidat tepat sebelum pengiriman; membatalkan sinyal bila harga sudah bergerak keluar area.
7. Mengirim laporan final ke Telegram dengan format tetap.
8. Tidak pernah membuka, menutup, atau mengubah transaksi Binance.

## Non-Goals

- Tidak ada eksekusi transaksi otomatis (buy/sell/posisi).
- Tidak ada akses saldo akun, leverage akun, atau mode margin akun.
- Tidak ada penyimpanan riwayat pasar; hanya state update_id Telegram dan masa berlaku sinyal aktif.
- Tidak ada pengiriman laporan susulan untuk jadwal yang terlewat.
- Tidak ada tampilan web atau antarmuka selain Telegram.

## User Stories

### US-001: Penerimaan laporan pasar dari Telegram

**Description:** Sebagai pengguna, saya ingin mengirim atau meneruskan teks laporan pasar ke bot agar bot memulai analisis scalping.

**Acceptance Criteria:**

- [ ] Bot menjalankan long polling getUpdates secara terus-menerus menggunakan token bot dari secrets yang ada.
- [ ] Bot hanya memproses pesan dari user_id yang terdaftar dalam konfigurasi `telegram_allowed_user_ids`.
- [ ] Bot menyimpan `update_id` terakhir yang sudah diproses ke state lokal (berkas state) dan tidak memproses ulang update_id yang sudah tercatat.
- [ ] Bot menolak pesan yang bukan teks (`message.text` kosong atau null) dengan balasan singkat.
- [ ] Bot menyimpan waktu laporan (dari isi laporan, zona WIB/UTC sesuai format laporan) dan waktu penerimaan bot secara terpisah; kedua nilai tidak boleh saling menggantikan.
- [ ] Bot membandingkan waktu penerimaan dengan waktu laporan; selisih lebih dari 60 menit (konfigurasi `max_report_age_minutes`) menyebabkan penolakan dengan pesan yang menjelaskan batas usia laporan.
- [ ] Bot memverifikasi bahwa teks laporan memuat 5 koin terkuat dan 5 koin terlemah, masing-masing dengan nama pasangan, perubahan harga (persen 24 jam), harga, dan volume.
- [ ] Nama koin terduplikasi antar atau dalam kelompok ditolak.
- [ ] Setelah lolos pemeriksaan, laporan diteruskan ke US-002; waktu laporan dan waktu penerimaan ikut terbawa.
- [ ] Uji: pengiriman pesan dari user_id tidak diizinkan tidak diproses.
- [ ] Uji: pengiriman update_id yang sama dua kali hanya diproses sekali.

**Sumber kebenaran:**

- [Telegram Bot API - getUpdates](https://core.telegram.org/bots/api#getupdates)
- [Telegram Bot API - sendMessage](https://core.telegram.org/bots/api#sendmessage)

### US-002: Penarikan data Binance untuk analisis

**Description:** Sebagai sistem, saya ingin mengambil kondisi pasar terbaru untuk 10 koin laporan ditambah BTCUSDT agar AI menganalisis harga terkini, bukan hanya data 24 jam dari laporan.

**Acceptance Criteria:**

- [ ] Modul data menggunakan klien Binance yang sudah ada (`main.BinanceClient.get`) untuk seluruh permintaan; tidak ada jalur `requests.get` langsung di modul ini.
- [ ] `client.begin_round()` dipanggil sebelum permintaan pertama dalam satu putaran analisis; kegagalan membatalkan putaran melalui `client.cancel_round(error)` sesuai konvensi yang ada.
- [ ] Data yang diambil untuk setiap koin:
  - `GET /fapi/v1/ticker/24hr?symbol=` untuk harga terakhir, perubahan harga, dan volume 24 jam.
  - `GET /fapi/v1/premiumIndex?symbol=` untuk mark price dan funding rate beserta waktu funding berikutnya.
  - `GET /fapi/v1/klines?symbol=&interval=1m`, `5m`, `15m`, `1h` (terbaru satu batang untuk masing-masing periode).
  - `GET /fapi/v1/depth?symbol=&limit=5` untuk bid dan ask terdekat.
- [ ] Data BTCUSDT diambil dengan endpoint dan periode yang sama sebagai pembanding pasar; data yang hilang pada BTCUSDT membatalkan putaran.
- [ ] Batang kline yang belum menutup (waktu penutupan lebih baru dari waktu server saat diterima) diberi penanda `is_partial=True` dan diteruskan ke prompt AI sebagai data sementara; kline yang sudah menutup tidak diberi penanda.
- [ ] Koin laporan yang tidak ditemukan dalam jawaban exchangeInfo (status bukan TRADING, bukan PERPETUAL USDT) dikeluarkan dari kandidat; sisa koin yang valid tetap diproses.
- [ ] Jika seluruh koin dalam satu kelompok (5 terkuat atau 5 terlemah) tidak valid, sistem membatalkan analisis dan memberitahu pengguna; tidak ada harga pengganti yang dibuat.
- [ ] Seluruh data dalam satu putaran berasal dari satu pemanggilan `begin_round()`; data antar putaran tidak boleh dicampur.
- [ ] Uji: injeksi FakeSession (sesuai pola test yang ada) membuktikan semua permintaan melewati BinanceClient dan tidak ada akses jaringan langsung dari modul data.

**Sumber kebenaran:**

- [Binance USD-M Futures - Market Data](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data)
- [Binance - Liquidation Protocols (perbedaan harga terakhir dan mark price)](https://www.binance.com/en/support/faq/detail/360033525271)

### US-003: Analisis AI kandidat LONG dan SHORT

**Description:** Sebagai pengguna, saya ingin AI memilih satu kandidat LONG dari 5 terkuat dan satu kandidat SHORT dari 5 terlemah beserta harga Entry, SL, dan TP agar saya mendapat rekomendasi yang konsisten tanpa memeriksa 10 koin satu per satu.

**Acceptance Criteria:**

- [ ] Modul AI berkomunikasi dengan API kompatibel Anthropic melalui `POST {base_url}/v1/messages` dengan header `x-api-key` atau `Authorization: Bearer` dan `anthropic-version` sesuai konfigurasi.
- [ ] Konfigurasi modul: `ai_base_url` (default `http://127.0.0.1:20128/v1`), `ai_api_key`, `ai_model`, `ai_api_version`, `ai_max_tokens`, `ai_timeout_seconds` (default 15), `ai_max_retries` (default 1). Nilai kosong wajib ditolak sebagai ConfigurationError; pesan error tidak menampilkan nilai kunci.
- [ ] Prompt sistem kepada AI memuat aturan tetap:
  - LONG hanya dari daftar 5 terkuat; SHORT hanya dari daftar 5 terlemah.
  - Arah LONG: SL di bawah Entry, TP di atas Entry; arah SHORT: SL di atas Entry, TP di bawah Entry.
  - Entry maksimal 2; TP maksimal 3; R:R target utama minimal 1:1,5.
  - Data kline yang diberi penanda sementara harus dibedakan oleh AI dari kline yang sudah menutup.
  - Hasil harus berupa JSON dengan skema: `analysis_time`, `long` (`symbol`, `confidence` TINGGI/SEDANG/RENDAH, `entry` (`entry_1` opsional `entry_2`), `stop_loss`, `take_profit` (maksimal 3), `reason` (daftar string)), `short` (struktur sama).
  - AI tidak boleh menambahkan kunci, alamat, atau instruksi di luar skema; hasil di luar skema ditolak.
- [ ] Jika AI mengembalikan JSON tidak lengkap atau tidak sesuai skema, sistem meminta perbaikan satu kali (pesan klarifikasi berisi error validasi yang ditemukan); kegagalan kedua menghentikan proses dan memberitahu pengguna.
- [ ] Timeout lebih dari `ai_timeout_seconds` diperlakukan sebagai kegagalan; percobaan ulang mematuhi `ai_max_retries` maksimal 1.
- [ ] Uji: mock HTTP response membuktikan skema JSON wajib lengkap; contoh: `take_profit` berisi 4 entri - ditolak; `long.symbol` bukan dari daftar 5 terkuat - ditolak.

**Sumber kebenaran:**

- [Anthropic Messages API](https://platform.claude.com/docs/en/api/overview)
- [Anthropic API Versioning](https://platform.claude.com/docs/en/api/versioning)
- [NIST Generative AI Profile - pengawasan hasil AI](https://nvlpubs.nist.gov/nistpubs/ai/NIST.AI.600-1.pdf)

### US-004: Pemeriksaan akhir dan pengiriman laporan

**Description:** Sebagai pengguna, saya ingin setiap hasil AI diperiksa sebelum dikirim agar angka yang saya lihat dapat dipercaya.

**Acceptance Criteria:**

- [ ] Nama koin LONG dan SHORT berasal dari daftar laporan; koin lain ditolak.
- [ ] SL LONG < Entry LONG; TP LONG > Entry LONG; SL SHORT > Entry SHORT; TP SHORT < Entry SHORT. Pelanggaran membatalkan kandidat.
- [ ] R:R dihitung per Entry dengan rumus:
  - LONG: `(TP - Entry) / (Entry - SL)`
  - SHORT: `(Entry - TP) / (SL - Entry)`
  - R:R target utama (TP1) harus 1:1,5 atau lebih; bila tidak terpenuhi, kandidat dibatalkan.
- [ ] Entry maksimal 2 dan TP maksimal 3; kelebihan jumlah ditolak.
- [ ] Harga rata-rata Entry 1 dan Entry 2 dihitung dengan bobot jumlah kontrak: `P_avg = (P1*Q1 + P2*Q2) / (Q1 + Q2)`; bila jumlah kontrak sama, rata-rata sederhana.
- [ ] Tepat sebelum pengiriman, sistem mengambil harga terakhir kandidat LONG dan SHORT melalui endpoint ticker. Bila harga sudah melewati area Entry atau SL sudah tersentuh, sinyal dibatalkan dan pengguna diberitahu; sistem tidak mengirim sinyal kedaluwarsa.
- [ ] Masa berlaku sinyal: 5 menit sejak pengiriman (konfigurasi `signal_validity_minutes`). Sinyal setelah 5 menit tidak boleh digunakan ulang; pengguna harus meminta analisis baru.
- [ ] Laporan Telegram mengikuti format tetap:
  - Kepala: tanggal WIB, waktu, mode Cross, leverage 20x, alokasi acuan 1-2% total margin, masa berlaku sinyal.
  - Blok LONG: penilaian (TINGGI/SEDANG/RENDAH), harga saat analisis, alasan, Entry 1/2, SL, TP1/TP2/TP3, R:R per Entry dan R:R harga rata-rata.
  - Blok SHORT: struktur sama.
  - Catatan risiko: peringatan Cross 20x, alokasi bukan batas kerugian, harga dapat berubah setelah laporan dikirim, sinyal bukan jaminan keuntungan.
- [ ] Laporan menggunakan pengiriman yang sudah ada (`main.deliver_telegram_report`) dengan konfigurasi retry yang ada.
- [ ] Uji: contoh numerik R:R LONG `(0.8650-0.8460)/(0.8460-0.8240)` = 0.8636 - ditolak karena kurang 1:1,5; contoh numerik R:R `(0.8820-0.8460)/(0.8460-0.8240)` = 1.6364 - diterima.

**Sumber kebenaran:**

- [Binance Cross Margin Guide - risiko saldo bersama](https://www.binance.com/en/support/faq/detail/360041505471)

## Functional Requirements

- FR-1: Bot menerima pesan teks dari Telegram hanya dari user_id yang diizinkan (konfigurasi `telegram_allowed_user_ids`).
- FR-2: Bot membaca 5 koin terkuat dan 5 koin terlemah dari teks laporan: nama pasangan, perubahan harga persen, harga, volume.
- FR-3: Bot menolak laporan lebih dari 60 menit usia (konfigurasi `max_report_age_minutes`).
- FR-4: Bot menyimpan `update_id` terakhir untuk mencegah pemrosesan ganda.
- FR-5: Bot mengambil harga, mark price, kline 1m/5m/15m/1h, bid/ask, funding rate, dan status pasangan untuk 10 koin plus BTCUSDT dalam satu putaran BinanceClient.
- FR-6: Kline yang belum menutup ditandai data sementara dan diteruskan ke AI sebagai informasi terpisah dari kline yang sudah menutup.
- FR-7: AI memilih minimal 1 LONG dari 5 terkuat dan minimal 1 SHORT dari 5 terlemah.
- FR-8: AI mengembalikan JSON dengan skema: `analysis_time`, `long`, `short`, masing-masing memuat `symbol`, `confidence`, `entry`, `stop_loss`, `take_profit`, `reason`.
- FR-9: Jika JSON AI tidak sesuai skema, sistem meminta perbaikan satu kali lalu menghentikan proses bila tetap gagal.
- FR-10: Sistem memeriksa arah harga: SL LONG < Entry, TP LONG > Entry, SL SHORT > Entry, TP SHORT < Entry.
- FR-11: Sistem menghitung R:R per Entry dan R:R harga rata-rata; target utama (TP1) harus R:R 1:1,5 atau lebih.
- FR-12: Sistem mengambil ulang harga kandidat tepat sebelum pengiriman; sinyal dibatalkan jika harga bergerak keluar area Entry atau SL tersentuh.
- FR-13: Sistem menyimpan masa berlaku sinyal (default 5 menit); sinyal kedaluwarsa tidak boleh digunakan ulang.
- FR-14: Laporan Telegram memuat penilaian, harga, alasan, Entry, SL, TP, R:R, dan catatan risiko dalam format tetap.
- FR-15: Seluruh pengambilan Binance melewati `main.BinanceClient.get`; kegagalan membatalkan putaran melalui `client.cancel_round(error)`.
- FR-16: Modul analyzer berada di berkas terpisah dari pipeline monitor; pipeline monitor tidak berubah perilahnya setelah refactor.

## Technical Considerations

- Bahasa: Python 3.10+, mengikuti konvensi repository (satu dependensi eksternal `requests`, seluruh perhitungan angka memakai `decimal.Decimal`).
- Struktur berkas:
  - `analyzer/telegram_receivers.py` - long polling, validasi user_id, parsing laporan, state update_id.
  - `analyzer/binance_market_data.py` - penarikan data koin analisis dan BTCUSDT.
  - `analyzer/ai_analyzer.py` - komunikasi API, validasi skema JSON, satu kali permintaan perbaikan.
  - `analyzer/report_validator.py` - pemeriksaan numerik akhir dan penyusunan teks laporan.
  - `analyzer/settings.py` - kunci konfigurasi baru yang ditambahkan ke settings.json dan secrets.json.
- Konfigurasi baru (ditambahkan ke `settings.json`):
  - `telegram_allowed_user_ids` (list int, wajib tidak kosong).
  - `max_report_age_minutes` (int, default 60).
  - `ai_base_url` (string, default `http://127.0.0.1:20128/v1`).
  - `ai_api_key` (string, wajib diisi; tidak boleh placeholder `REPLACE...` seperti pola secrets yang ada).
  - `ai_model` (string, wajib diisi).
  - `ai_api_version` (string, wajib diisi).
  - `ai_max_tokens` (int, default 4096).
  - `ai_timeout_seconds` (int, default 15).
  - `ai_max_retries` (int, default 1).
  - `signal_validity_minutes` (int, default 5).
  - `reference_margin_total_usdt` (string/int desimal, acuan perencanaan posisi, bukan saldo akun).
- Secrets: `ai_api_key` ditambahkan ke `secrets.json` di samping `telegram_bot_token` dan `telegram_chat_id`.
- Zona waktu: zona Asia/Jakarta untuk tampilan laporan; semua timestamp state memakai UTC timezone-aware sesuai konvensi yang ada.

## Success Metrics

- Laporan pasar valid menghasilkan satu analisis AI dengan minimal 1 LONG dan 1 SHORT dalam waktu kurang dari 90 detik sejak pesan diterima.
- Nol sinyal dikirim dengan harga yang tidak lolos pemeriksaan numerik.
- Nol pemrosesan ganda untuk update_id yang sama.
- Uji numerik R:R, arah SL/TP, dan jumlah Entry/TP lulus seluruh kasus dalam US-004.

## Open Questions

1. Nilai `ai_model` dan `ai_api_version` yang didukung oleh layanan di `http://127.0.0.1:20128/v1` - perlu dikonfirmasi sebelum rilis.
2. Format teks laporan monitor yang sudah ada: apakah sudah memuat volume per koin, atau volume perlu ditambahkan ke format laporan monitor?
3. Batas durasi posisi 1-4 jam: apakah perlu ditampilkan sebagai catatan pada laporan, atau hanya sebagai acuan pengguna?
4. Simulasi total margin 10 USDT ke posisi 200 USDT: nilai `reference_margin_total_usdt` default berapa untuk konfigurasi awal?
