# PRD: Binance Futures Daily Scalping AI Analyzer

> Versi dokumen: Clean Baseline (1 Desember 2026)  
> Acuan tunggal produk dan implementasi, sinkron 1-to-1 dengan `prd.json`.  
> Seluruh integrasi dengan kode repository eksisting (`main.py`, penerima Telegram, format laporan monitor) wajib diverifikasi pada bagian *Open Questions / Pre-Development Checks* sebelum coding.

---

## Introduction

Bot Telegram read-only untuk daily scalping pasar Binance USDⓈ-M USDT-margined perpetual futures. Pengguna mengirim teks laporan pasar dari monitor lama yang berisi tepat lima koin terkuat dan lima koin terlemah.

Analyzer mengambil data pasar publik terbaru untuk sepuluh simbol tersebut ditambah `BTCUSDT` sebagai pembanding, meminta model AI melalui Anthropic-compatible Messages API untuk memilih maksimal satu kandidat LONG dan satu kandidat SHORT beserta level Entry, Stop Loss, Take Profit, alasan, dan penilaian kualitatif.

Seluruh keluaran AI divalidasi secara deterministik di sisi lokal memakai aritmetika `Decimal` dan filter resmi Binance (`tickSize`, `stepSize`, `minQty`, `maxQty`, `MIN_NOTIONAL`), lalu diverifikasi ulang setelah analisis terhadap snapshot terbaru, `aggTrades`, dan `markPriceKlines`. Laporan plain-text berbahasa Indonesia dikirim ke chat pribadi Telegram pengirim laporan. Analyzer tidak pernah membuka, mengubah, atau menutup transaksi Binance, dan tidak mengubah perilaku pipeline monitor lama.

## Goals

1. Menerima laporan teks hanya dari pengguna Telegram yang diizinkan pada chat pribadi melalui satu penerima update aktif per token.
2. Membaca secara deterministik tepat lima koin terkuat dan lima koin terlemah beserta perubahan 24 jam, harga laporan, dan `quoteVolume` USDT.
3. Mengambil data pasar publik Binance USDⓈ-M untuk sepuluh simbol dan `BTCUSDT` (ticker 24 jam, Mark Price/funding, best bid/ask, dan kline 1m/5m/15m/1h dengan pemisahan candle selesai vs provisional).
4. Meminta AI memilih maksimal satu kandidat LONG dari kelompok terkuat dan satu kandidat SHORT dari kelompok terlemah dalam batas maksimal 2 AI call per analisis.
5. Memvalidasi output AI secara lokal (schema, keanggotaan grup, tipe `Decimal`, urutan harga, exact `tickSize`, gross R:R terhadap TP1, serta simulasi alokasi opsional).
6. Memverifikasi kandidat terpilih pasca-analisis menggunakan depth indikatif, snapshot segar, `aggTrades`, dan `markPriceKlines` sebelum laporan diterbitkan.
7. Mengirim laporan plain-text Bahasa Indonesia yang membedakan data terverifikasi, estimasi opsional, arah tidak tersedia, masa berlaku, dan risiko Cross.
8. Menjaga seluruh alur dalam satu deadline monotonik dan terisolasi penuh dari putaran, jadwal, dan state monitor lama.

## Non-Goals

- Tidak ada eksekusi order otomatis, modifikasi posisi, atau manajemen transaksi.
- Tidak ada API Key/Secret Key Binance maupun akses endpoint privat (saldo akun, posisi terbuka, leverage aktual, margin mode akun).
- Tidak menghitung atau mensimulasikan liquidation price, maintenance margin, atau kerugian maksimum akun.
- Tidak mengubah leverage atau margin mode akun Binance pengguna.
- Tidak menyimpan arsip payload pasar penuh setelah analisis selesai; state lokal hanya menyimpan metadata deduplikasi dan status pemrosesan yang dibatasi jumlahnya.
- Tidak ada laporan susulan terjadwal, antarmuka web, atau jaminan keuntungan/fill order.

---

## User Stories

### US-001: Pengaturan analyzer dan pemuatan rahasia

**Description:** Sebagai operator, saya ingin konfigurasi dan rahasia analyzer divalidasi secara terpisah saat startup agar kesalahan konfigurasi hanya menghentikan analyzer tanpa memengaruhi startup atau perilaku monitor lama.

**Acceptance Criteria:**

- [ ] Buat `analyzer/__init__.py` dan `analyzer/settings.py` untuk memuat pengaturan non-rahasia dari `settings.json` serta `telegram_bot_token` dan `ai_api_key` dari `secrets.json` (atau secret store eksisting repository) tanpa mengubah loader monitor lama.
- [ ] Validasi `telegram_allowed_user_ids` sebagai daftar tidak kosong berisi integer positif unik; tolak eksplisit nilai `bool` (`isinstance(v, bool)`) pada setiap field integer.
- [ ] Validasi batas waktu dan fetch beserta default: `max_report_age_minutes > 0` (default `60`), `signal_validity_minutes > 0` (default `5`), `analysis_deadline_seconds > 0` (default `90`), `market_data_timeout_seconds > 0` (default `25`), `market_data_max_snapshot_seconds > 0` (default `15`), `kline_limit_per_interval` dalam `1..100` (default `30`), dan `depth_limit_selected_symbols` dalam `[5, 10, 20, 50, 100, 500, 1000]` (default `20`). Wajib penuhi `market_data_timeout_seconds <= analysis_deadline_seconds` dan `ai_timeout_seconds <= analysis_deadline_seconds`.
- [ ] Tegakkan invarian pelaporan terkunci (dengan default sama): `sl_reference_price_type == "MARK_PRICE"`, `leverage_reference == 20`, `margin_mode_reference == "CROSS"`, dan `ai_max_calls_per_analysis == 2`.
- [ ] Validasi `ai_messages_url` sebagai URL HTTPS absolut ber-host dan pertahankan path-nya persis apa adanya; validasi `ai_model` tidak kosong, `ai_api_version` opsional/string (default `"2023-06-01"`, header di-omit bila `null`/kosong), `ai_auth_mode` dalam `{"x-api-key", "bearer"}`, `ai_max_tokens > 0` (default `4096`), `ai_timeout_seconds > 0` (default `30`), dan `ai_structured_output_supported` bertipe boolean (default `false`).
- [ ] Parse `position_margin_allocation_pct`, `target_rr`, nilai `entry_allocation_split`, dan `reference_margin_total_usdt` opsional secara ketat dari string JSON menjadi `decimal.Decimal` (tolak float JSON dan boolean). Wajib: alokasi dalam `[1.0, 2.0]`, `target_rr > 0` (default `"1.5"`), nilai split > 0 berjumlah tepat `100` (default `{"entry_1": "50", "entry_2": "50"}`), dan `reference_margin_total_usdt` berupa `null` atau `> 0`.
- [ ] Tolak `telegram_bot_token` dan `ai_api_key` yang hilang, kosong, atau placeholder; sediakan helper redaksi rahasia agar secret tidak muncul pada log, exception, atau `__repr__`. Pastikan `secrets.json` tercakup di `.gitignore`.
- [ ] Unit test `tests/test_analyzer_settings.py` mencakup default valid, penolakan bool-as-int, parsing Decimal string, penolakan float, validasi silang timeout, invarian terkunci, URL/depth invalid, validasi/redaksi rahasia, dan `reference_margin_total_usdt` opsional.

### US-002: Parser laporan pasar dan validasi timestamp

**Description:** Sebagai analyzer, saya ingin parsing murni yang deterministik terhadap laporan monitor Indonesia lama agar input yang rusak, ambigu, tidak lengkap, atau kedaluwarsa ditolak tanpa menebak angka.

**Acceptance Criteria:**

- [ ] Buat fungsi parsing murni di `analyzer/report_parser.py` untuk mengekstrak `report_time`, tepat lima simbol terkuat, dan tepat lima simbol terlemah, masing-masing memuat simbol, perubahan 24 jam, harga laporan, dan `quoteVolume` USDT 24 jam bertipe `Decimal` finite.
- [ ] Dasarkan parsing secara ketat pada fixture laporan monitor aktual yang dikonfirmasi sebelum coding (nama bulan Indonesia, pemisah angka, dan label zona waktu `UTC` atau `WIB`); jangan menebak tata letak yang belum diuji.
- [ ] Wajibkan zona waktu eksplisit `UTC` atau `WIB` pada `report_time`, konversikan ke `datetime` UTC-aware, dan simpan label zona waktu sumbernya. Tolak timezone hilang, ambigu, atau tidak dikenal.
- [ ] Dengan clock yang dapat diinjeksi, tolak laporan yang lebih tua dari `max_report_age_minutes` terhadap `received_time` atau lebih dari `120` detik di masa depan.
- [ ] Wajibkan tepat lima entri per kelompok, simbol USDT huruf besar yang unik di dalam maupun antar kelompok, harga laporan `> 0`, `quoteVolume >= 0`, dan perubahan 24 jam bertipe `Decimal` finite (menerima nilai positif, nol, maupun negatif saat kondisi pasar menyeluruh hijau/merah). Pertahankan urutan asli laporan.
- [ ] Tolak teks yang memuat lebih dari satu header laporan, bagian terkuat/terlemah ganda, lebih dari satu kandidat timestamp, angka rusak, `NaN`, atau `Infinity`.
- [ ] Bila laporan monitor aktual tidak memuat field wajib (misalnya `quoteVolume`), kembalikan error parsing eksplisit sebagai blocker integrasi tanpa mengarang angka atau mengubah format laporan lama.
- [ ] Unit test `tests/test_report_parser.py` mencakup fixture laporan aktual, UTC/WIB dan bulan Indonesia, pemisah angka, timezone hilang, stale/future timestamp, perubahan 24 jam satu-tanda saat pasar ekstrem, duplikat, jumlah kelompok salah, dan baris rusak.

### US-003: Integrasi penerima Telegram, otorisasi, dan state pesan

**Description:** Sebagai pengguna, saya ingin analyzer menerima pesan privat yang sah melalui satu penerima update Telegram aktif dan menyimpan state secara tahan banting agar pesan terdeduplikasi dan tidak dikirim ulang otomatis saat hasil kirim tidak pasti.

**Acceptance Criteria:**

- [ ] Audit mekanisme penerima update Telegram eksisting sebelum coding dan buat `analyzer/telegram_receiver.py`. Gunakan kembali atau sambungkan ke receiver/webhook yang sudah memakai `telegram_bot_token`; jangan membuat consumer `getUpdates` kedua dan jangan memanggil `deleteWebhook` otomatis.
- [ ] Jika polling mandiri diperlukan, tegakkan kepemilikan tunggal lintas proses per token memakai OS lockfile (`fcntl`/`msvcrt`) dan hentikan penerima baru secara bersih bila terjadi konflik `getUpdates`/webhook (HTTP 409) tanpa menyentuh webhook aktif.
- [ ] Terima hanya update dengan `chat.type == "private"`, `message.from.id` ada di `telegram_allowed_user_ids`, dan `message.text` string tidak kosong. Abaikan pengguna tidak berizin, chat non-private, dan tipe update lain tanpa memanggil Binance atau AI.
- [ ] Simpan `analyzer_state.json` berisi `next_offset` dan peta `records` terbatas (maksimal 1.000 `update_id` terbaru) yang mencatat `update_id`, `chat_id`, `message_id`, `telegram_message_time`, `received_time`, `report_time` (UTC ISO-8601), `status`, dan `failure_reason` tersanitasi.
- [ ] Tulis state secara atomik melalui temporary file di direktori yang sama dengan `flush` + `fsync` + `os.replace`, diserialisasi di bawah lock penerima.
- [ ] Gunakan lima state eksplisit: `RECEIVED`, `PROCESSING`, `SENT`, `FAILED`, dan `DELIVERY_UNKNOWN`. Simpan `RECEIVED` sebelum memajukan `next_offset`. Lakukan deduplikasi berdasarkan keanggotaan `update_id` eksak, bukan hanya perbandingan high-water numerik.
- [ ] Saat restart: `RECEIVED` boleh dilanjutkan; record `PROCESSING` yang tertinggal diubah menjadi `FAILED` (`failure_reason: "interrupted_on_restart"`); `DELIVERY_UNKNOWN` tidak pernah diproses ulang atau dikirim ulang otomatis.
- [ ] Balas ke `chat.id` pesan masuk menggunakan `reply_parameters.message_id` (jangan hardcode `telegram_chat_id` lama). Tandai kegagalan jaringan/timeout pengiriman yang hasilnya tidak pasti sebagai `DELIVERY_UNKNOWN` tanpa retry otomatis.
- [ ] Unit test `tests/test_telegram_receiver.py` mencakup otorisasi, chat non-private, duplikat `update_id`, OS lock/HTTP 409, penulisan atomik, pemangkasan state terbatas, pemulihan restart, `reply_parameters`, dan `DELIVERY_UNKNOWN`.

### US-004: Audit shared client Binance dan pengambilan data awal

**Description:** Sebagai analyzer, saya ingin mengambil snapshot data pasar publik yang terukur dan terlacak untuk sepuluh simbol laporan serta `BTCUSDT` melalui shared client teraudit tanpa mengganggu state monitor lama.

**Acceptance Criteria:**

- [ ] Audit `main.BinanceClient.get`, `begin_round()`, `cancel_round()`, timeout, dan rate limit sebelum dipakai ulang. Buat `analyzer/market_data.py` menggunakan shared client publik yang disetujui dengan request context milik analyzer sehingga error/timeout analyzer tidak pernah memanggil `cancel_round()` atau mengubah state monitor lama.
- [ ] Ambil `GET /fapi/v1/time` (jam server otoritatif) dan `GET /fapi/v1/exchangeInfo` (di-cache dengan TTL terdokumentasi, mis. 15 menit, dan di-refresh bila simbol tidak ditemukan atau cache kedaluwarsa).
- [ ] Validasi tiap simbol harus memenuhi `status == "TRADING"`, `contractType == "PERPETUAL"`, `quoteAsset == "USDT"`, dan `marginAsset == "USDT"`. Ekstrak `PRICE_FILTER.tickSize`, `LOT_SIZE` (`stepSize`, `minQty`, `maxQty`), dan `MIN_NOTIONAL.notional` sebagai `Decimal`; jangan menggantinya dengan `pricePrecision` atau `quantityPrecision`.
- [ ] Untuk tiap simbol valid dan `BTCUSDT`, ambil ticker 24 jam per simbol (gunakan `quoteVolume` untuk volume USDT), `/fapi/v1/premiumIndex` (Mark Price dan funding rate), `/fapi/v1/ticker/bookTicker` (best bid/ask), serta kline 1m, 5m, 15m, dan 1h sebanyak `kline_limit_per_interval`. Pisahkan candle selesai dari candle berjalan (provisional) berdasarkan waktu tutup candle vs waktu server.
- [ ] Kegagalan `/fapi/v1/time`, `/fapi/v1/exchangeInfo`, konteks `BTCUSDT`, atau inisialisasi shared client menghentikan analisis secara fatal. Kegagalan per simbol laporan ditangani independen dengan alasan ringkas tersanitasi; satu arah tetap diproses bila arah lain kosong, dan analisis berhenti dengan status gagal bila kedua kelompok kosong.
- [ ] Catat timestamp exchange (bila tersedia) bersama waktu lokal UTC request start/end per respons; jangan menyebut endpoint terpisah sebagai satu snapshot atomik.
- [ ] Gunakan concurrency terbatas (mis. maks 5 worker), jangan memanggil `ticker/24hr` tanpa parameter `symbol`, hormati header rate-limit Binance, lakukan backoff pada HTTP 429 mengikuti `Retry-After` hanya selama sisa deadline memungkinkan, dan hentikan segera semua request Binance serta gagalkan analisis pada HTTP 418.
- [ ] Terapkan `market_data_timeout_seconds` dan sisa deadline pada setiap request. Seluruh request Binance wajib bersifat publik tanpa kredensial akun/trading.
- [ ] Unit test `tests/test_market_data.py` mencakup isolasi shared client, caching/filter `exchangeInfo` (`tickSize`, `stepSize`, `minQty`/`maxQty`, `MIN_NOTIONAL`), `quoteVolume`, pemisahan candle provisional, kegagalan per simbol vs fatal, dan HTTP 429/418.

### US-005: Depth kandidat dan verifikasi sentuhan setelah analisis

**Description:** Sebagai analyzer, saya ingin memeriksa ulang hanya kandidat terpilih menggunakan snapshot segar, depth indikatif, `aggTrades`, dan `markPriceKlines` agar setup yang stale atau sudah tersentuh tidak pernah dikirim.

**Acceptance Criteria:**

- [ ] Perluas `analyzer/market_data.py` dengan fungsi verifikasi kandidat terpilih yang mengambil `GET /fapi/v1/depth?symbol=<symbol>&limit=<depth_limit_selected_symbols>` hanya untuk kandidat LONG/SHORT terpilih yang lolos validasi lokal (perlakukan depth terlihat sebagai indikatif karena order RPI tidak tampil pada endpoint ini).
- [ ] Setelah validasi lokal AI selesai, ambil ulang `last_price`, `mark_price`, best bid/ask, dan depth kandidat terpilih sambil mencatat timestamp tiap respons. Batalkan kandidat bila snapshot wajib lebih tua dari `market_data_max_snapshot_seconds`.
- [ ] Ambil `GET /fapi/v1/aggTrades` mencakup `[analysis_time_ms, verification_time_ms]` untuk verifikasi sentuhan Entry/TP: halaman 1 memakai `startTime`, `endTime`, dan `limit=1000`; bila halaman penuh dan interval belum selesai, halaman lanjutan memakai `fromId = last_agg_id + 1` TANPA `startTime`/`endTime` (mencegah error Binance `-1128`) hingga waktu trade `> verification_time_ms`, dibatasi maksimal 5 halaman.
- [ ] Ambil `GET /fapi/v1/markPriceKlines` interval `1m` mencakup `[analysis_time_ms, verification_time_ms]` untuk verifikasi Stop Loss berbasis `MARK_PRICE`. Untuk candle 1m yang tumpang tindih dengan `analysis_time_ms`, batalkan kandidat secara konservatif bila rentang candle mencapai SL.
- [ ] Terapkan pemeriksaan arah tahan-gap pada seluruh `aggTrades` di interval, candle 1m Mark Price yang tumpang tindih, dan snapshot final: batalkan LONG bila ada trade `price <= entry_1` atau `price >= tp_1`, ada `mark_low <= stop_loss`, atau harga final melanggar `stop_loss < entry_1 < final_last_price < tp_1` (serta `final_mark_price > stop_loss`). Terapkan kebalikannya secara persis untuk SHORT.
- [ ] Jika pagination `aggTrades` mencapai batas 5 halaman sebelum menutup `verification_time_ms`, atau endpoint verifikasi wajib gagal/timeout, tandai verifikasi tidak lengkap dan batalkan kandidat terkait.
- [ ] Unit test `tests/test_touch_verification.py` mencakup cakupan fetch depth, snapshot stale, pagination `aggTrades` (memastikan `fromId` tidak digabung dengan `startTime`/`endTime` dan batas 5 halaman), pemeriksaan tahan-gap Entry/TP/SL LONG/SHORT, candle Mark Price tumpang tindih, cek sisi harga final, dan kegagalan endpoint.

### US-006: Klien API Messages kompatibel Anthropic dan prompt builder

**Description:** Sebagai analyzer, saya ingin klien Messages API dan prompt builder yang terkendali tanpa tools agar AI hanya menerima konteks pasar tervalidasi dan menghasilkan JSON yang diparse ketat.

**Acceptance Criteria:**

- [ ] Buat `analyzer/ai_client.py` yang mengirim HTTPS POST persis ke `ai_messages_url` tanpa mengubah segmen path, menyertakan `Content-Type: application/json`, tepat satu header autentikasi (`x-api-key` atau `Authorization: Bearer`), serta header `anthropic-version` bila `ai_api_version` tidak kosong.
- [ ] Bila `ai_structured_output_supported` bernilai `true`, kirim parameter output JSON schema sesuai kontrak provider; bila `false` (default), minta JSON mentah sesuai schema dalam teks respons dan terapkan parsing serta validasi lokal yang identik.
- [ ] Susun prompt awal semata-mata dari laporan terparse dan snapshot Binance awal yang tervalidasi (timestamp, pembedaan candle selesai vs provisional, konteks `BTCUSDT`, `quoteVolume` 24 jam, best bid/ask, Mark Price, dan funding rate — tanpa depth pra-seleksi). Perlakukan seluruh teks laporan dan angka pasar sebagai data tidak tepercaya; jangan berikan tools, kredensial, atau akses eksternal.
- [ ] Sediakan dua prompt builder follow-up dalam batas ketat maksimal 2 AI call per analisis: (a) perbaikan schema/validasi dengan daftar error validasi konkret, atau (b) penggantian satu arah kandidat yang gagal verifikasi dengan menyertakan arah target dan daftar simbol yang dikecualikan sementara arah yang sudah lolos dikunci.
- [ ] Validasi HTTP 200, content-type JSON, blok teks tidak kosong, dan `stop_reason == "end_turn"`; tolak output kosong, `refusal`, `max_tokens`, `tool_use`, atau amplop respons tidak valid. Catat `response.model` dan request ID (bila ada) ke log tanpa gagal karena alias nama model gateway.
- [ ] Parse teks JSON model dengan `json.loads(..., parse_float=Decimal, parse_int=int, object_pairs_hook=<penolak-key-duplikat>)` serta tolak duplicate key, `NaN`, `Infinity`, root non-objek, atau teks non-JSON saat parsing ketat gagal.
- [ ] Batasi timeout setiap request dengan `min(ai_timeout_seconds, remaining_deadline_seconds)`, jangan retry error 4xx non-transient, dan cegah call ketiga. Jangan pernah membocorkan `ai_api_key`, `telegram_bot_token`, atau header autentikasi ke prompt, log, exception, atau test.
- [ ] Unit test `tests/test_ai_client.py` mencakup URL exact, header autentikasi eksklusif, header `anthropic-version` opsional, structured output on/off, prompt repair dan replacement satu arah, parsing Decimal/duplicate-key, penolakan refusal/truncation/tool_use, batas deadline, dan redaksi rahasia.

### US-007: Schema output AI, validasi harga, R:R, dan estimator alokasi

**Description:** Sebagai analyzer, saya ingin validasi lokal deterministik atas kandidat AI serta perhitungan R:R dan alokasi berbasis `Decimal` agar hanya setup yang valid secara matematis dan tepat `tickSize` yang masuk tahap verifikasi akhir.

**Acceptance Criteria:**

- [ ] Buat `analyzer/analysis_validator.py` yang menegakkan schema output tetap: objek root dengan tepat key `"long"` dan `"short"` (tanpa key tambahan). Setiap kandidat non-null wajib memiliki tepat key: `symbol`, `confidence` (`"TINGGI"`|` "SEDANG"`|`"RENDAH"`), `entry_1`, `entry_2` (number atau `null`), `stop_loss`, `take_profit` (1–3 number), dan `reason` (1–3 string tidak kosong, masing-masing `<= 240` karakter).
- [ ] Izinkan suatu arah bernilai `null` hanya bila kelompok input validnya kosong ATAU arah tersebut tidak diminta (dikunci pada replacement call satu arah). Selain itu, wajibkan tepat satu simbol dari kelompok yang sesuai (terkuat untuk LONG, terlemah untuk SHORT) dan tolak simbol yang sama pada LONG dan SHORT.
- [ ] Wajibkan seluruh harga berupa JSON number positif finite yang dinormalisasi ke `Decimal` (tolak boolean, numeric string, nol, negatif, `NaN`, dan `Infinity`) serta pastikan setiap harga merupakan kelipatan exact `PRICE_FILTER.tickSize` tanpa pembulatan atau snapping diam-diam.
- [ ] Validasi susunan harga terhadap `last_price` snapshot analisis awal: LONG wajib memenuhi `SL < Entry 2 < Entry 1 < last_price` (atau `SL < Entry 1 < last_price`) dan seluruh TP di atas Entry 1 dengan `TP1 < TP2 < TP3`; SHORT memakai kebalikannya. Tolak Entry duplikat.
- [ ] Hitung gross R:R tiap Entry terhadap TP1 memakai `Decimal`: LONG `(TP1 - Entry) / (Entry - SL)` dan SHORT `(Entry - TP1) / (SL - Entry)`. Tandai tiap Entry `"MEMENUHI"` (`>= target_rr`) atau `"DI BAWAH TARGET"` (`< target_rr`); kandidat di bawah target tetap lolos dengan peringatan, sementara denominator `<= 0` atau arah salah ditolak.
- [ ] Bila `reference_margin_total_usdt` diisi, hitung per kandidat: estimasi margin (`reference_margin * allocation_pct / 100`), estimasi notional (`margin * 20`), notional per Entry mengikuti `entry_allocation_split` untuk 2 Entry atau `100%` pada Entry 1 untuk 1 Entry, estimasi quantity dibulatkan ke bawah ke `LOT_SIZE.stepSize`, flag kepatuhan `minQty`/`maxQty` dan `MIN_NOTIONAL.notional`, harga rata-rata simulasi berbobot quantity, serta combined gross R:R terhadap TP1.
- [ ] Bila `reference_margin_total_usdt` bernilai `null`, kosongkan (`None`) seluruh field estimasi nominal, notional, quantity, dan harga rata-rata simulasi; jangan mengarang saldo akun, liquidation price, maintenance margin, atau kerugian maksimum akun.
- [ ] Unit test `tests/test_analysis_validator.py` mencakup penolakan schema/extra key, aturan null (grup kosong vs replacement lock), keanggotaan grup, penolakan bool/string/invalid number, exact `tickSize`, urutan harga LONG/SHORT, perhitungan dan status R:R, round-down `stepSize`, cek `minQty`/`maxQty`/`MIN_NOTIONAL`, rata-rata berbobot 1 vs 2 Entry, dan margin acuan `null`.

### US-008: Penyusun laporan Telegram berbahasa Indonesia

**Description:** Sebagai pengguna, saya ingin laporan sinyal dan status gagal dalam teks biasa berbahasa Indonesia yang ringkas, konsisten, dan membedakan data terverifikasi, penilaian kualitatif AI, estimasi opsional, arah kosong, serta risiko Cross.

**Acceptance Criteria:**

- [ ] Buat `analyzer/report_builder.py` yang menghasilkan pesan plain-text Bahasa Indonesia tetap (`parse_mode` tidak digunakan) dengan seluruh waktu tampilan dikonversi dari UTC ke `Asia/Jakarta` (`WIB`).
- [ ] Tampilkan header: tanggal laporan, waktu laporan, waktu analisis, waktu penerbitan konservatif (dicatat tepat sebelum percobaan kirim pertama setelah verifikasi), waktu kedaluwarsa (`issuance_time + signal_validity_minutes`), `Mode acuan: CROSS`, `Leverage acuan: 20x`, persentase `position_margin_allocation_pct` aktual (dalam rentang acuan 1–2%), serta keterangan bahwa ketiganya acuan laporan, bukan pengaturan akun Binance.
- [ ] Untuk setiap kandidat LONG/SHORT terverifikasi, tampilkan simbol, penilaian AI berlabel `(kualitatif, tidak terkalibrasi)`, harga terakhir saat analisis, perubahan 24 jam, `quoteVolume` 24 jam USDT, waktu data, alasan tersanitasi, Entry 1/2, SL (`MARK_PRICE`), TP1/2/3, gross R:R dan status target per Entry (tanpa status/dash bila Entry 2 `TIDAK ADA`), serta status verifikasi (`LOLOS`).
- [ ] Bila `reference_margin_total_usdt` terisi, tampilkan sub-blok `Simulasi Alokasi (Estimasi)` (estimasi margin, notional, quantity per Entry beserta peringatan bila melanggar `minQty`/`maxQty`/`MIN_NOTIONAL`, harga rata-rata simulasi berbobot, dan R:R gabungan simulasi). Bila `null`, tampilkan satu baris `Simulasi nominal: TIDAK DIKONFIGURASI` tanpa angka rekaan.
- [ ] Untuk arah yang tidak tersedia, tampilkan `[LONG/SHORT] — TIDAK TERSEDIA` beserta alasan lokal dan jangan melabeli laporan satu arah sebagai pasangan LONG+SHORT lengkap. Sediakan penyusun pesan status gagal plain-text tersanitasi bila kedua arah gagal atau analisis error.
- [ ] Sertakan blok `CATATAN RISIKO` wajib (Cross memakai margin bersama, 1–2% adalah acuan margin awal bukan batas kerugian maksimum, estimasi tidak mencakup fee/funding/slippage, sentuhan harga bukan jaminan fill, analyzer tidak mengetahui saldo/posisi/liquidation price, eksekusi manual).
- [ ] Pastikan setiap pesan Telegram berukuran `<= 4096` karakter dengan membatasi panjang teks dinamis dan, hanya jika tetap terlampaui, memecah secara deterministik menjadi maksimal 2 pesan plain-text pada batas blok kandidat SHORT tanpa markup atau kebocoran rahasia.
- [ ] Unit test `tests/test_report_builder.py` mencakup konversi WIB, expiry dari issuance time, format 1 Entry vs 2 Entry (tanpa dash menggantung), sub-blok simulasi nominal terisi vs `null`, disclosure arah parsial, template status gagal, disclosure risiko Cross, sanitasi teks dinamis, dan batas/pemecahan `<= 4096` karakter.

### US-009: Orkestrasi analyzer dan isolasi monitor lama

**Description:** Sebagai operator, saya ingin seluruh alur analyzer diatur oleh satu deadline monotonik dan batas dua AI call sembari menjaga isolasi penuh dari monitor lama serta sifat read-only terhadap Binance.

**Acceptance Criteria:**

- [ ] Buat `analyzer/orchestrator.py` untuk mengoordinasikan alur: update sah -> `report_parser` -> data Binance awal -> AI Call #1 -> `analysis_validator` -> verifikasi pasca-analisis -> (opsional satu AI Call #2) -> `report_builder` -> balasan Telegram ke `chat.id` asal.
- [ ] Mulai timer deadline monotonik (`analysis_deadline_seconds`) saat laporan pengguna sah diterima untuk diproses dan teruskan sisa waktu ke seluruh panggilan eksternal. Jika deadline terlewati sebelum sinyal dikirim, jangan pernah mengirim harga sinyal stale; kirim pesan status gagal ringkas secara best-effort bila Telegram masih tersedia.
- [ ] Tegakkan batas total maksimal 2 AI call per analisis: bila Call #1 gagal validasi JSON/schema/aturan bisnis, gunakan Call #2 hanya untuk perbaikan; bila Call #1 lolos validasi lokal namun kandidat gagal verifikasi akhir, gunakan Call #2 hanya untuk mengganti satu kandidat gagal dari kelompok asal yang sama (mengecualikan simbol ditolak, tidak memakai ulang harga ditolak, dan menjalankan ulang validasi lokal + verifikasi sentuhan penuh). Jangan menjalankan perbaikan dan penggantian dalam satu analisis.
- [ ] Bila kedua arah gagal verifikasi akhir, Call #2 hanya dapat mengganti maksimal satu arah (arah lainnya dilaporkan tidak tersedia). Izinkan pelaporan satu arah yang lolos verifikasi dengan penjelasan eksplisit untuk arah yang kosong; bila keduanya tidak lolos, kirim pesan status gagal saja.
- [ ] Catat `issuance_time` konservatif segera setelah verifikasi akhir dan sebelum percobaan kirim Telegram pertama, simpan transisi state (`RECEIVED -> PROCESSING -> SENT | FAILED | DELIVERY_UNKNOWN`), dan jangan auto-replay record `FAILED` atau `DELIVERY_UNKNOWN`.
- [ ] Integrasikan entrypoint analyzer dengan repository tanpa mengubah jadwal monitor, format laporan lama, ranking, round state, `cancel_round()`, maupun test lama. Pertahankan penggunaan Binance yang murni read-only (nol endpoint akun/order/leverage/margin).
- [ ] Unit test end-to-end ter-mock `tests/test_analyzer_orchestrator.py` mencakup sukses LONG+SHORT, laporan satu arah, jalur repair-only Call #2, replacement-only Call #2, pencegahan call ketiga, kehabisan kandidat grup, deadline habis, `DELIVERY_UNKNOWN`, koeksistensi receiver, dan isolasi monitor lama.
- [ ] Quality gate lulus bersih: `python -m compileall -q main.py analyzer tests` dan `python -m unittest discover -s tests` (termasuk seluruh test `tests/test_main.py` eksisting).

---

## AI Output Schema

AI mengembalikan tepat satu objek JSON dengan properti `long` dan `short`. Suatu arah bernilai `null` hanya bila: (1) kelompok sumber terkait tidak memiliki simbol valid, atau (2) arah tersebut sudah terverifikasi dan tidak diminta pada panggilan penggantian satu arah (Call #2). Alasan arah tidak tersedia selalu disusun oleh aplikasi, bukan AI.

Program sendiri yang menentukan `analysis_time`, timestamp snapshot, timestamp verifikasi, dan `expires_at`.

### JSON Schema Formal (Draft 2020-12)

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "additionalProperties": false,
  "required": ["long", "short"],
  "properties": {
    "long": { "oneOf": [{ "$ref": "#/$defs/candidate" }, { "type": "null" }] },
    "short": { "oneOf": [{ "$ref": "#/$defs/candidate" }, { "type": "null" }] }
  },
  "$defs": {
    "candidate": {
      "type": "object",
      "additionalProperties": false,
      "required": ["symbol", "confidence", "entry_1", "entry_2", "stop_loss", "take_profit", "reason"],
      "properties": {
        "symbol": { "type": "string", "pattern": "^[A-Z0-9]+USDT$" },
        "confidence": { "type": "string", "enum": ["TINGGI", "SEDANG", "RENDAH"] },
        "entry_1": { "type": "number", "exclusiveMinimum": 0 },
        "entry_2": { "oneOf": [{ "type": "number", "exclusiveMinimum": 0 }, { "type": "null" }] },
        "stop_loss": { "type": "number", "exclusiveMinimum": 0 },
        "take_profit": {
          "type": "array",
          "minItems": 1,
          "maxItems": 3,
          "items": { "type": "number", "exclusiveMinimum": 0 }
        },
        "reason": {
          "type": "array",
          "minItems": 1,
          "maxItems": 3,
          "items": { "type": "string", "minLength": 1, "maxLength": 240 }
        }
      }
    }
  }
}
```

### Contoh Jawaban Valid

```json
{
  "long": {
    "symbol": "VANAUSDT",
    "confidence": "TINGGI",
    "entry_1": 0.8460,
    "entry_2": 0.8380,
    "stop_loss": 0.8240,
    "take_profit": [0.8650, 0.8820, 0.9050],
    "reason": [
      "Struktur 5m dan 15m membentuk higher low di atas area breakout.",
      "Volume quote 24 jam tinggi dengan spread bookTicker rapat."
    ]
  },
  "short": null
}
```

### Kontrak Panggilan Follow-Up (Call #2)

- **Jalur Repair (validasi lokal gagal):** Kirim daftar error validasi konkret dan minta ulang objek JSON penuh sesuai schema di atas.
- **Jalur Replacement (verifikasi akhir gagal):** Kirim arah target yang perlu diganti dan daftar simbol yang dikecualikan; arah yang sudah lolos dikunci oleh orchestrator dan boleh bernilai `null` pada respons Call #2 (bila tetap diisi AI, nilainya diabaikan oleh orchestrator).

---

## Functional Requirements

- **FR-1:** Analyzer hanya memproses pesan teks Telegram dari `telegram_allowed_user_ids` pada `chat.type == "private"`.
- **FR-2:** Satu token Telegram hanya memiliki satu penerima update aktif; analyzer menyambung ke receiver/webhook eksisting bila sudah ada.
- **FR-3:** Parser membaca tepat lima simbol terkuat dan lima simbol terlemah beserta perubahan 24 jam, harga laporan, dan `quoteVolume` USDT tanpa menebak angka.
- **FR-4:** Laporan wajib memiliki timezone eksplisit (`UTC`/`WIB`) dan lolos pengecekan umur serta future-skew.
- **FR-5:** State dan `next_offset` Telegram disimpan secara atomik dan berkapasitas terbatas untuk deduplikasi tanpa replay/resend otomatis pada `DELIVERY_UNKNOWN`.
- **FR-6:** Aturan pasangan Binance diambil dari `exchangeInfo` (`status=TRADING`, `contractType=PERPETUAL`, `USDT`-margined) termasuk `tickSize`, `stepSize`, `minQty`, `maxQty`, dan `MIN_NOTIONAL`.
- **FR-7:** Data pasar awal mencakup `ticker/24hr` (`quoteVolume`), `premiumIndex`, `bookTicker`, dan kline 1m/5m/15m/1h untuk sepuluh simbol dan `BTCUSDT`.
- **FR-8:** Candle berjalan (provisional) selalu dipisahkan dari candle selesai.
- **FR-9:** Order book `depth` hanya diambil pasca-seleksi untuk kandidat LONG/SHORT terpilih, tidak pada tahap prompt awal.
- **FR-10:** AI memilih maksimal satu LONG dari kelompok terkuat dan satu SHORT dari kelompok terlemah dalam batas maksimal 2 AI call.
- **FR-11:** AI memberikan 1–2 Entry, 1 SL, 1–3 TP, 1–3 alasan (`<= 240` karakter), dan penilaian kualitatif (`TINGGI`/`SEDANG`/`RENDAH`).
- **FR-12:** AI dipanggil melalui `ai_messages_url` persis sebagaimana dikonfigurasi sesuai kontrak Messages API provider.
- **FR-13:** Output AI divalidasi secara lokal terhadap schema, keanggotaan grup, tipe `Decimal`, urutan harga vs `last_price` awal, dan kelipatan exact `tickSize`.
- **FR-14:** Gross R:R dihitung per Entry terhadap TP1; nilai `< target_rr` ditampilkan dengan status `DI BAWAH TARGET`.
- **FR-15:** Simulasi nominal margin, notional, estimasi quantity (termasuk cek `minQty`/`maxQty`/`MIN_NOTIONAL`), dan rata-rata berbobot hanya dihitung jika `reference_margin_total_usdt` diisi.
- **FR-16:** Kandidat tervalidasi diverifikasi ulang terhadap snapshot segar, `aggTrades` (pagination bebas error `-1128`, maks 5 halaman), dan `markPriceKlines` 1m; setup tersentuh, stale, atau tak terverifikasi dibatalkan.
- **FR-17:** Masa berlaku sinyal dihitung dari `issuance_time` konservatif sesaat sebelum percobaan kirim pertama.
- **FR-18:** Laporan plain-text Bahasa Indonesia memuat arah valid, alasan arah kosong, harga, R:R, acuan CROSS/20x/alokasi, waktu WIB, expiry, dan catatan risiko; kegagalan total mengirim template status gagal.
- **FR-19:** Seluruh panggilan eksternal tunduk pada satu deadline monotonik (`analysis_deadline_seconds`).
- **FR-20:** Seluruh request Binance melewati shared client teraudit dengan context analyzer terisolasi.
- **FR-21:** Analyzer tidak mengubah jadwal, format laporan, ranking, round state, maupun test monitor lama.
- **FR-22:** Analyzer murni read-only terhadap Binance tanpa fitur transaksi atau kredensial akun.

---

## Business Rules

### BR-001: Pemilihan arah

- LONG hanya berasal dari lima simbol terkuat yang lolos filter Binance; SHORT hanya dari lima simbol terlemah yang lolos filter Binance.
- Pilih maksimal satu kandidat per arah; simbol yang sama tidak boleh muncul di kedua arah.
- Jika satu kelompok tidak memiliki simbol valid atau gagal verifikasi akhir, arah tersebut dinyatakan `TIDAK TERSEDIA` dengan alasan lokal; arah lain tetap boleh dilaporkan.
- Jika tidak ada arah yang valid/lolos verifikasi, kirim pesan status gagal, bukan laporan sinyal.
- Penilaian `RENDAH` atau R:R di bawah target tidak otomatis membatalkan kandidat yang susunan harganya valid; kekurangan ditampilkan eksplisit.

### BR-002: Susunan harga dan `tickSize`

- **Validasi lokal (terhadap `last_price` awal):**
  - LONG 2 Entry: `SL < Entry 2 < Entry 1 < last_price` dan `Entry 1 < TP1 < TP2 < TP3` (sesuai jumlah TP).
  - LONG 1 Entry: `SL < Entry 1 < last_price` dan `Entry 1 < TP1 < TP2 < TP3`.
  - SHORT memakai kebalikannya: `SL > Entry 2 > Entry 1 > last_price` (atau `SL > Entry 1 > last_price`) dan `Entry 1 > TP1 > TP2 > TP3`.
- Entry 1 selalu level lebih dekat ke harga pasar; Entry 2 adalah pullback lebih dalam (LONG) atau pantulan lebih tinggi (SHORT). Entry duplikat ditolak.
- Seluruh harga AI wajib merupakan kelipatan exact `PRICE_FILTER.tickSize` dalam aritmetika `Decimal`. Harga off-tick ditolak tanpa rounding atau snapping otomatis.

### BR-003: Risk-to-Reward

- LONG: `R:R = (TP1 - Entry) / (Entry - SL)`.
- SHORT: `R:R = (Entry - TP1) / (SL - Entry)`.
- Dihitung per Entry terhadap `TP1` dengan target minimal default `1.5` (`1:1,5`).
- Nilai `< target_rr` ditandai `DI BAWAH TARGET`; nilai `>= target_rr` ditandai `MEMENUHI`.
- Gross R:R tidak memasukkan fee, funding, slippage, maupun eksekusi aktual.

### BR-004: Leverage dan alokasi

- Acuan pelaporan: `Mode: CROSS`, `Leverage acuan: 20x`, dan `Alokasi acuan: 1–2%` total margin per posisi (sesuai `position_margin_allocation_pct`).
- Alokasi adalah rencana margin awal per kandidat, bukan batas kerugian maksimum dan bukan persentase risiko terhadap SL.
- LONG dan SHORT memiliki alokasi terpisah dan tidak diasumsikan saling melindungi (hedge) pada mode Cross.
- Bila `reference_margin_total_usdt` diisi:
  - `indicative_margin = reference_margin_total_usdt * (position_margin_allocation_pct / 100)`
  - `indicative_notional = indicative_margin * 20`
  - Untuk 2 Entry, bagi notional sesuai `entry_allocation_split`; untuk 1 Entry, gunakan 100% ke Entry 1.
  - `est_qty = floor_to_step(entry_notional / entry_price, stepSize)`
  - Periksa `minQty`, `maxQty`, dan `est_qty * entry_price >= MIN_NOTIONAL.notional`; beri peringatan bila tidak memenuhi.
  - Harga rata-rata simulasi dihitung berbobot `est_qty`, dan R:R gabungan dihitung terhadap TP1 dan SL.
- Bila `reference_margin_total_usdt` bernilai `null`, tidak ada angka nominal/quantity simulasi yang dihitung atau ditampilkan.

### BR-005: Masa berlaku dan verifikasi akhir

- Masa berlaku default 5 menit (`signal_validity_minutes`), dihitung dari `issuance_time` konservatif sesaat sebelum percobaan kirim Telegram pertama: `expires_at = issuance_time + signal_validity_minutes`.
- Verifikasi akhir menggunakan `aggTrades` (Entry/TP) dan `markPriceKlines` 1m (SL) pada rentang `[analysis_time, verification_time]` ditambah snapshot final (`<= market_data_max_snapshot_seconds`).
- Kandidat dibatalkan bila terjadi salah satu kondisi berikut:
  - LONG: ada trade `<= Entry 1`, trade `>= TP1`, `mark_low <= SL`, atau harga final melanggar `SL < Entry 1 < final_last_price < TP1` / `final_mark_price <= SL`.
  - SHORT: ada trade `>= Entry 1`, trade `<= TP1`, `mark_high >= SL`, atau harga final melanggar `TP1 < final_last_price < Entry 1 < SL` / `final_mark_price >= SL`.
  - Data snapshot stale, pagination `aggTrades` tidak menutup interval dalam 5 halaman, atau endpoint verifikasi gagal.
- Sentuhan harga transaksi bukan jaminan order pengguna terisi.

---

## Telegram Report Format

Format menggunakan plain text (`parse_mode` dihilangkan), ringkas untuk layar ponsel, dan dijamin `<= 4096` karakter per pesan.

### 1. Template Laporan Sinyal

```text
⚡ BINANCE FUTURES SCALPING ANALYSIS
Tanggal laporan: [DD MMM YYYY]
Waktu laporan: [HH:MM WIB]
Waktu analisis: [HH:MM:SS WIB]
Waktu penerbitan: [HH:MM:SS WIB]
Berlaku sampai: [HH:MM:SS WIB]
Mode acuan: CROSS | Leverage acuan: 20x
Alokasi acuan: [PCT]% total margin per posisi (rentang 1–2%, acuan laporan bukan setting akun)

🟢 LONG — [SYMBOL]
Penilaian AI: [TINGGI/SEDANG/RENDAH] (kualitatif, tidak terkalibrasi)
Harga terakhir saat analisis: [PRICE]
Perubahan 24 jam: [PERCENT]%
Volume quote 24 jam: [QUOTE_VOLUME] USDT
Waktu data: [HH:MM:SS WIB]

Alasan:
- [Alasan berdasarkan data]
- [Alasan berdasarkan data]

Entry 1: [PRICE]
Entry 2: [PRICE / TIDAK ADA]
Stop Loss: [PRICE] (Acuan: MARK_PRICE)
Take Profit 1: [PRICE]
Take Profit 2: [PRICE / TIDAK ADA]
Take Profit 3: [PRICE / TIDAK ADA]
R:R Entry 1 (ke TP1): 1:[RATIO] — [MEMENUHI / DI BAWAH TARGET]
R:R Entry 2 (ke TP1): [1:RATIO — MEMENUHI / 1:RATIO — DI BAWAH TARGET / TIDAK ADA]
Verifikasi sentuhan & kesegaran data: LOLOS

[Jika reference_margin_total_usdt diisi:]
Simulasi Alokasi (Estimasi, bukan order aktual):
- Margin acuan: [MARGIN] USDT | Notional: [NOTIONAL] USDT
- Est. Qty Entry 1: [QTY_1] [catatan minQty/maxQty/MIN_NOTIONAL jika ada]
- Est. Qty Entry 2: [QTY_2 / TIDAK ADA] [catatan jika ada]
- Harga rata-rata simulasi: [WEIGHTED_AVG] | R:R gabungan: 1:[COMBINED_RR]
[Jika reference_margin_total_usdt null:]
Simulasi nominal: TIDAK DIKONFIGURASI

🔴 SHORT — TIDAK TERSEDIA
Alasan lokal: [Alasan ringkas tersanitasi, mis. tidak ada simbol lolos verifikasi akhir]

CATATAN RISIKO:
- Acuan CROSS 20x & alokasi 1–2% adalah referensi laporan, bukan pengaturan akun Binance.
- Cross memakai margin bersama; kerugian satu posisi dapat memengaruhi posisi lain.
- Alokasi 1–2% adalah acuan margin awal, bukan batas kerugian maksimum.
- Estimasi nominal/quantity tidak mencakup fee, funding, slippage, maupun fill aktual.
- Analyzer tidak mengetahui saldo, posisi terbuka, atau liquidation price akun.
- Sentuhan harga transaksi tidak menjamin order terisi; transaksi dilakukan manual.
```

*(Catatan: bila kedua arah tersedia, blok `🔴 SHORT — [SYMBOL]` mengikuti struktur blok `🟢 LONG` secara identik. Bila hanya satu arah tersedia, header/blok arah kosong wajib tampil sebagai `TIDAK TERSEDIA` dan tidak disebut pasangan lengkap.)*

### 2. Template Pesan Status Gagal / Ditolak

```text
⚠️ BINANCE FUTURES SCALPING ANALYSIS — TIDAK DAPAT DIPROSES
Waktu permintaan: [HH:MM:SS WIB]
Status: [KATEGORI_GAGAL, mis. LAPORAN KADALUWARSA / DATA PASAR TIDAK TERSEDIA / KANDIDAT TIDAK LOLOS VERIFIKASI / DEADLINE TERLAMPAUI]
Detail: [Ringkasan singkat tersanitasi tanpa stack trace atau rahasia]
Tindakan: Kirim ulang laporan monitor terbaru bila layanan pasar sudah normal.
```

### Contoh Perhitungan R:R

LONG dengan `Entry 1 = 0.8460`, `SL = 0.8240`, dan `TP1 = 0.8650`:

`(0.8650 - 0.8460) / (0.8460 - 0.8240) = 0.0190 / 0.0220 = 0.8636` -> `1:0.86` (**DI BAWAH TARGET** terhadap `1:1.50`).

Jika `TP1 = 0.8820`:

`(0.8820 - 0.8460) / (0.8460 - 0.8240) = 0.0360 / 0.0220 = 1.6364` -> `1:1.64` (**MEMENUHI** target `1:1.50`).

---

## Technical Considerations

### Bahasa dan dependensi

- Python 3.10+ (atau versi yang sudah dipakai repository; jangan menaikkan versi Python tanpa kebutuhan).
- Utamakan standard library (`decimal`, `json`, `datetime`, `zoneinfo`, `time.monotonic`, `tempfile`, `os`, `urllib.parse`, `concurrent.futures`) dan dependensi yang sudah ada di repository.
- Seluruh harga, volume, filter, R:R, dan estimasi nominal memakai `decimal.Decimal`.
- Timestamp internal disimpan sebagai UTC-aware (`datetime.timezone.utc`); tampilan laporan dikonversi ke `Asia/Jakarta`. Deadline menggunakan `time.monotonic()`.

### Batas modul

```text
analyzer/
├── __init__.py
├── settings.py            # Loader & validasi settings.json + secrets.json + secret redactor
├── report_parser.py       # Pure parser laporan monitor Indonesia & validasi timestamp
├── telegram_receiver.py   # Integrasi receiver/webhook, otorisasi, OS lock, state atomik, reply
├── market_data.py         # Fetch Binance publik (US-004) + depth & touch verification (US-005)
├── ai_client.py           # Klien Messages API, prompt builder (awal/repair/replacement), parser ketat
├── analysis_validator.py  # JSON Schema, validasi semantik/tickSize, R:R, estimator alokasi
├── report_builder.py      # Penyusun plain-text sinyal & status gagal (WIB, <= 4096 char)
└── orchestrator.py        # Pipeline end-to-end, deadline monotonik, batas 2 AI call, isolasi monitor
```

### Integrasi dengan repository lama

- Audit `main.BinanceClient.get`, `begin_round()`, `cancel_round()`, dan `deliver_telegram_report()` sebelum digunakan ulang.
- Pastikan analyzer memakai request context terpisah; error/timeout analyzer tidak pernah memanggil `cancel_round()` pada putaran monitor lama.
- Bila repository lama sudah menerima update Telegram pada `telegram_bot_token` yang sama, sambungkan handler analyzer ke receiver eksisting tanpa menjalankan consumer `getUpdates` kedua.

### Konfigurasi analyzer

Pengaturan non-rahasia pada `settings.json`:

| Nama | Tipe | Default / Aturan |
|---|---|---|
| `telegram_allowed_user_ids` | `list[int]` | Wajib, tidak kosong, unik, positif, tolak `bool` |
| `max_report_age_minutes` | `int` | `60` (`> 0`) |
| `signal_validity_minutes` | `int` | `5` (`> 0`) |
| `analysis_deadline_seconds` | `int` | `90` (`> 0`) |
| `market_data_timeout_seconds` | `int` | `25` (`> 0`, `<= analysis_deadline_seconds`) |
| `market_data_max_snapshot_seconds` | `int` | `15` (`> 0`) |
| `kline_limit_per_interval` | `int` | `30` (`1..100`) |
| `depth_limit_selected_symbols` | `int` | `20` (nilai Binance: `5, 10, 20, 50, 100, 500, 1000`) |
| `sl_reference_price_type` | `string` | `"MARK_PRICE"` (invarian terkunci) |
| `leverage_reference` | `int` | `20` (invarian terkunci) |
| `margin_mode_reference` | `string` | `"CROSS"` (invarian terkunci) |
| `position_margin_allocation_pct` | `Decimal` string | Wajib, `"1.0"`–`"2.0"` inklusif (tolak float JSON) |
| `entry_allocation_split` | `dict[str, Decimal str]` | `{"entry_1": "50", "entry_2": "50"}` (tiap nilai `> 0`, jumlah tepat `100`) |
| `reference_margin_total_usdt` | `Decimal` string / `null` | `null` (opsional; bila diisi wajib `> 0`) |
| `target_rr` | `Decimal` string | `"1.5"` (`> 0`) |
| `ai_messages_url` | `string` | Wajib, HTTPS absolut, path dipakai verbatim |
| `ai_model` | `string` | Wajib, tidak kosong |
| `ai_api_version` | `string` / `null` | `"2023-06-01"` (header `anthropic-version` di-omit bila `null`/kosong) |
| `ai_auth_mode` | `string` | `"x-api-key"` atau `"bearer"` |
| `ai_max_tokens` | `int` | `4096` (`> 0`) |
| `ai_timeout_seconds` | `int` | `30` (`> 0`, `<= analysis_deadline_seconds`) |
| `ai_max_calls_per_analysis` | `int` | `2` (invarian terkunci) |
| `ai_structured_output_supported` | `bool` | `false` (aktifkan hanya setelah uji kontrak provider) |

Rahasia pada `secrets.json` (masuk `.gitignore`, izin akses dibatasi service account):

| Nama | Keterangan |
|---|---|
| `telegram_bot_token` | Token bot Telegram (tolak kosong/placeholder) |
| `ai_api_key` | Kunci API penyedia AI (tolak kosong/placeholder) |

### Data Binance (Endpoint & Batas Teknis)

- Base URL publik USDⓈ-M Futures: `https://fapi.binance.com` (tanpa API key).
- Estimasi bobot tahap awal (11 simbol: 10 laporan + `BTCUSDT`): `time` (1) + `exchangeInfo` cached (1) + `ticker/24hr` per simbol (11) + `premiumIndex` per simbol (11) + `bookTicker` per simbol (22) + `klines` 4 interval × `limit=30` (44) = ~90 weight. Jalankan dengan bounded concurrency (maks 5 worker).
- Tahap verifikasi (hanya 1–2 kandidat terpilih): `depth` (5–10), `ticker/24hr` atau `ticker/price` (1), `premiumIndex` (1), `bookTicker` (2), `markPriceKlines` 1m (1), `aggTrades` (bobot **20/halaman**, maks 5 halaman).
- **Aturan pagination `aggTrades`:** Halaman pertama memakai `startTime`, `endTime`, `limit=1000`. Halaman berikutnya wajib memakai `fromId = last_agg_id + 1` **tanpa** `startTime`/`endTime` (Binance mengembalikan error `-1128` bila keduanya digabung), berhenti saat timestamp trade `> verification_time_ms`.
- Tangani HTTP 429 dengan backoff mengikuti `Retry-After` selama sisa deadline mencukupi; hentikan segera semua panggilan Binance pada HTTP 418.

### Penggunaan Messages API kompatibel Anthropic

- Kirim POST persis ke `ai_messages_url` (jangan menambahkan `/v1/messages` otomatis).
- Untuk native Anthropic API, gunakan header `x-api-key` dan `anthropic-version` sesuai versi terdokumentasi (`2023-06-01` sebagai baseline stabil, dapat diubah via konfigurasi). Gateway pihak ketiga dapat memakai `Authorization: Bearer` dan mengosongkan `ai_api_version` bila tidak diperlukan.
- AI tidak diberi tools, akses internet, atau kredensial. Semua data pasar diperlakukan sebagai untrusted input (mitigasi Prompt Injection & Excessive Agency).
- Validasi `stop_reason == "end_turn"`; tolak `max_tokens`, `refusal`, dan `tool_use`.

### State dan pemrosesan pesan (`analyzer_state.json`)

```json
{
  "next_offset": 100245,
  "records": {
    "100244": {
      "update_id": 100244,
      "chat_id": 123456789,
      "message_id": 551,
      "telegram_message_time": "2026-12-01T14:20:01Z",
      "received_time": "2026-12-01T14:20:02Z",
      "report_time": "2026-12-01T14:15:00Z",
      "issuance_time": "2026-12-01T14:20:19Z",
      "status": "SENT",
      "failure_reason": null
    }
  }
}
```

- Retensi `records` dibatasi maksimal 1.000 `update_id` terbaru (FIFO berdasarkan urutan masuk) agar ukuran file state tidak tumbuh tanpa batas.
- State valid: `RECEIVED`, `PROCESSING`, `SENT`, `FAILED`, `DELIVERY_UNKNOWN`.
- Penulisan dilakukan atomik: tulis temp file pada direktori yang sama -> `flush()` -> `os.fsync()` -> `os.replace()`.
- `sendMessage` Telegram tidak memiliki application idempotency key; kegagalan jaringan yang ambigu dicatat sebagai `DELIVERY_UNKNOWN` dan tidak dikirim ulang otomatis.

---

## Success Metrics

- [ ] Laporan monitor valid menghasilkan kandidat LONG dan/atau SHORT terverifikasi tanpa fabrikasi simbol, harga, atau nominal.
- [ ] Waktu penyelesaian analisis menargetkan `< 90` detik pada p95 dalam kondisi jaringan/layanan eksternal normal (target layanan, bukan jaminan SLA eksternal).
- [ ] 100% harga dan R:R pada laporan berasal dari kalkulasi `Decimal` terverifikasi dan kelipatan exact `tickSize`.
- [ ] Nol pemrosesan ganda untuk `update_id` yang sama dalam jendela retensi state dan nol konflik receiver ganda pada token yang sama.
- [ ] Nol pemanggilan endpoint akun/trading Binance dan nol regresi pada `tests/test_main.py`.
- [ ] Nol kebocoran secret pada log, exception, prompt, laporan Telegram, maupun output unit test.

---

## Test Scenarios

| No. | Skenario | Hasil yang diharapkan |
|---:|---|---|
| 1 | Konfigurasi valid & default | Settings dan secrets termuat terpisah; default terpasang benar. |
| 2 | `bool` sebagai `int` / JSON `float` pada Decimal / timeout `> deadline` | Konfigurasi ditolak sebelum startup. |
| 3 | Secret kosong atau placeholder | Startup analyzer gagal; secret tidak muncul di log/exception. |
| 4 | Laporan valid 5 terkuat + 5 terlemah (UTC & WIB, bulan Indonesia) | 10 simbol terparse sesuai urutan, timestamp UTC-aware. |
| 5 | Laporan pasar ekstrem (semua hijau/semua merah) | Tetap terparse valid selama angka finite dan urutan terjaga. |
| 6 | Timezone hilang, laporan stale/future, duplikat simbol, atau jumlah `!= 5` | Laporan ditolak secara deterministik. |
| 7 | User tidak berizin / chat grup / duplikat `update_id` | Diabaikan tanpa memanggil Binance atau AI. |
| 8 | Token sudah dipakai receiver/webhook atau konflik HTTP 409 | Analyzer menyambung ke receiver eksisting / berhenti bersih tanpa `deleteWebhook`. |
| 9 | Restart saat `PROCESSING` atau `DELIVERY_UNKNOWN` | `PROCESSING` menjadi `FAILED (interrupted_on_restart)`; `DELIVERY_UNKNOWN` tidak dikirim ulang. |
| 10 | Simbol bukan `PERPETUAL`/`TRADING`/USDT atau melanggar filter | Simbol ditandai invalid; simbol lain tetap diproses. |
| 11 | `BTCUSDT`, `/fapi/v1/time`, atau `exchangeInfo` gagal | Analisis berhenti fatal dengan pesan status gagal. |
| 12 | HTTP 429 / HTTP 418 Binance | 429 backoff sesuai `Retry-After` dalam deadline; 418 hentikan segera dan gagalkan analisis. |
| 13 | AI mengembalikan extra field, duplicate key, numeric string, `bool`, atau simbol di luar grup | Ditolak validator; maksimal 1 repair call (Call #2). |
| 14 | Harga off-tick (`tickSize`) atau urutan Entry/SL/TP salah | Ditolak tanpa pembulatan otomatis. |
| 15 | Gross R:R `< 1.5` vs `>= 1.5` | Keduanya tampil dengan label akurat (`DI BAWAH TARGET` vs `MEMENUHI`). |
| 16 | `reference_margin_total_usdt` terisi vs `null` | Terisi: tampilkan simulasi + cek `minQty`/`maxQty`/`MIN_NOTIONAL` + rata-rata berbobot; `null`: `TIDAK DIKONFIGURASI`. |
| 17 | Entry/TP tersentuh di `aggTrades` (termasuk gap) atau SL tersentuh di `markPriceKlines` 1m | Kandidat dibatalkan; maksimal 1 replacement call satu arah (Call #2) bila Call #2 belum terpakai. |
| 18 | Pagination `aggTrades` > 1 halaman dan batas 5 halaman | Halaman 2+ memakai `fromId` tanpa `startTime`/`endTime`; jika > 5 halaman belum selesai, kandidat dibatalkan. |
| 19 | Satu arah lolos verifikasi, arah lain gagal | Laporan satu arah dikirim dengan blok arah kosong `TIDAK TERSEDIA` + alasan lokal. |
| 20 | Kedua arah gagal atau deadline 90 detik habis | Tidak mengirim harga sinyal; kirim pesan status gagal tersanitasi. |
| 21 | Respons AI `max_tokens` / `refusal` / `tool_use` atau kebutuhan call ke-3 | Respons ditolak; call ke-3 dicegah. |
| 22 | Monitor lama berjalan bersamaan & analyzer timeout | Monitor lama tidak berubah; `cancel_round()` milik monitor lama tidak pernah dipanggil. |

---

## Open Questions / Pre-Development Checks

Verifikasi item berikut pada repository dan provider aktual sebelum memulai US-001..US-009:

1. **Audit `main.BinanceClient`:** Pastikan kontrak `get`, `begin_round()`, `cancel_round()`, timeout, dan isolasi state terhadap monitor lama.
2. **Audit Penerima Telegram:** Konfirmasi apakah `telegram_bot_token` saat ini memakai `getUpdates` atau webhook, lalu tetapkan titik hook analyzer tanpa consumer ganda.
3. **Fixture Laporan Monitor Aktual:** Ambil minimal 1 sampel nyata dari monitor lama dan pastikan timestamp, zona waktu (`UTC`/`WIB`), 5 simbol per grup, perubahan 24 jam, harga laporan, dan `quoteVolume` USDT tersedia.
4. **Kontrak Penyedia AI:** Konfirmasi `ai_messages_url`, `ai_model`, `ai_auth_mode`, kebutuhan `ai_api_version`, dan apakah `ai_structured_output_supported` teruji berfungsi pada provider target.
5. **Preferensi Simulasi Nominal:** Tentukan apakah operator mengisi `reference_margin_total_usdt` atau membiarkannya `null` (default aman).

---

## Acuan dan Catatan Standar

| Acuan | Digunakan untuk |
|---|---|
| Binance USDⓈ-M Futures REST API | Endpoint market data, `exchangeInfo` filters (`PRICE_FILTER`, `LOT_SIZE`, `MIN_NOTIONAL`), `aggTrades`, `markPriceKlines`, `depth`. |
| Binance Futures General Information | Request weight, aturan parameter endpoint, backoff HTTP 429, dan penghentian pada HTTP 418. |
| Anthropic Messages API & Versioning | Kontrak endpoint Messages, autentikasi header, header `anthropic-version`, dan validasi `stop_reason`. |
| Telegram Bot API | `getUpdates`, offset, webhook exclusivity, `reply_parameters`, dan batas 4.096 karakter `sendMessage`. |
| Python Standard Library (`json`, `decimal`, `datetime`, `zoneinfo`) | Parsing JSON ketat (`parse_float=Decimal`, `object_pairs_hook`), aritmetika desimal eksak, dan timezone aware. |
| NIST AI RMF 1.0 & Generative AI Profile (NIST AI 600-1) | Panduan sukarela pengelolaan risiko AI, verifikasi keluaran, dan pembatasan kewenangan. |
| OWASP Top 10 for LLM Applications (2025) | Mitigasi Prompt Injection (LLM01), Improper Output Handling (LLM05), dan Excessive Agency (LLM06). |

Tautan resmi:

- Binance USDⓈ-M Market Data: https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api
- Binance USDⓈ-M General Info: https://developers.binance.com/docs/derivatives/usds-margined-futures/general-info
- Binance Exchange Information: https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Exchange-Information
- Binance Aggregate Trades: https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Compressed-Aggregate-Trades-List
- Binance Mark Price Klines: https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Mark-Price-Kline-Candlestick-Data
- Anthropic Messages API: https://docs.anthropic.com/en/api/messages
- Anthropic API Versioning: https://docs.anthropic.com/en/api/versioning
- Telegram Bot API: https://core.telegram.org/bots/api
- Python `json`: https://docs.python.org/3/library/json.html
- Python `decimal`: https://docs.python.org/3/library/decimal.html
- Python `datetime`: https://docs.python.org/3/library/datetime.html
- NIST AI RMF: https://www.nist.gov/itl/ai-risk-management-framework
- NIST AI 600-1 (GenAI Profile): https://www.nist.gov/publications/artificial-intelligence-risk-management-framework-generative-artificial-intelligence
- OWASP Top 10 for LLM Applications: https://genai.owasp.org/llm-top-10/

---

## Keputusan Akhir

| Komponen | Keputusan |
|---|---|
| Penerimaan laporan Telegram | Satu receiver aktif per token; chat pribadi terotorisasi saja |
| Sumber simbol | 5 terkuat & 5 terlemah dari laporan monitor lama + `BTCUSDT` |
| Data Binance | Publik USDⓈ-M Futures via shared client teraudit & context terisolasi |
| Seleksi kandidat AI | Maksimal 1 LONG & 1 SHORT; maksimal 2 AI call (initial + 1 repair/replacement) |
| Validasi harga & filter | `Decimal`, exact `tickSize` (tanpa rounding), `stepSize`, `minQty`/`maxQty`, `MIN_NOTIONAL` |
| Target R:R | Gross R:R terhadap TP1, minimal `1:1.5` (di bawah target tetap tampil dengan peringatan) |
| Acuan risiko & alokasi | CROSS 20x, alokasi awal 1–2% per posisi (referensi laporan saja) |
| Verifikasi akhir | Snapshot segar + `aggTrades` (maks 5 halaman, bebas `-1128`) + `markPriceKlines` 1m |
| Isolasi monitor lama & trading | 100% read-only; nol perubahan pada pipeline, jadwal, format, dan round state lama |
