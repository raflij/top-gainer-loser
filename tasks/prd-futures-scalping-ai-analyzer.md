# PRD: Binance Futures Daily Scalping AI Analyzer

**Status:** Revisi hasil audit — baseline untuk pengembangan  
**Versi:** 1.0  
**Tanggal audit:** 01 Desember 2026  
**Bahasa:** Indonesia  
**Sumber input:** `prd-futures-scalping-ai-analyzer.md`

---

## Ringkasan Audit

Rancangan awal sudah memiliki batas penggunaan yang tepat: laporan masuk melalui Telegram, data pasar berasal dari Binance USDT-M Futures, AI membantu memilih kandidat, hasil diperiksa sebelum dikirim, dan transaksi tetap dilakukan secara manual.

Struktur utama tersebut dipertahankan. Revisi berfokus pada ketepatan data, konsistensi aturan, penggunaan API, pengiriman Telegram, dan pemeriksaan hasil AI.

### Temuan yang diperbaiki

| No. | Temuan pada rancangan awal | Perbaikan dalam PRD ini |
|---:|---|---|
| 1 | Setiap periode grafik hanya mengambil satu batang harga. Data ini belum cukup untuk melihat arah dan batas pergerakan sebelumnya. | Mengambil riwayat beberapa batang harga untuk setiap periode, memisahkan data yang sudah selesai dan yang masih berjalan. |
| 2 | Daftar pengambilan data menyebut pemeriksaan pasangan Binance, tetapi belum menetapkan pengambilan `exchangeInfo` secara jelas. | Menambahkan pemeriksaan status pasangan dan aturan harga/jumlah dari Binance. |
| 3 | Volume laporan dinyatakan dalam USDT, tetapi belum dibedakan dari volume dalam satuan koin. | Menggunakan `quoteVolume` sebagai volume dalam mata uang pasangan USDT. |
| 4 | `ai_base_url` berakhir dengan `/v1`, sedangkan alamat permintaan juga menambahkan `/v1/messages`. Ini dapat membentuk alamat `/v1/v1/messages`. | Menggunakan satu alamat lengkap `ai_messages_url`, misalnya `https://api.anthropic.com/v1/messages` atau alamat lengkap dari penyedia yang digunakan. |
| 5 | Hasil AI hanya diperiksa sebagai JSON, tanpa aturan yang cukup untuk memeriksa status akhir jawaban dan hasil yang terpotong. | Memeriksa isi jawaban, status akhir, batas token, penolakan, dan kesesuaian data sebelum dipakai. |
| 6 | Rancangan mensyaratkan satu LONG dan satu SHORT, tetapi juga membatalkan kandidat jika R:R di bawah 1:1,5. Kedua aturan ini dapat bertentangan. | Sistem tetap memilih satu kandidat terbaik per arah bila data tersedia. R:R di bawah 1:1,5 ditampilkan sebagai peringatan, bukan disembunyikan. Susunan harga yang salah tetap ditolak. |
| 7 | Contoh R:R pada dokumen awal tidak konsisten dengan ketentuan TP1 minimal 1:1,5. | Contoh dihitung ulang dan aturan perhitungan dijelaskan untuk setiap Entry. |
| 8 | Harga rata-rata dua Entry dihitung dengan jumlah kontrak, tetapi jumlah kontrak aktual tidak diketahui karena transaksi dilakukan manual. | Harga rata-rata hanya ditampilkan sebagai perkiraan berdasarkan pembagian alokasi yang dikonfigurasi. Hasil aktual mengikuti jumlah kontrak yang benar-benar dibuka pengguna. |
| 9 | Pemeriksaan harga terakhir saja tidak dapat memastikan apakah Entry, SL, atau TP sempat tersentuh di antara dua pemeriksaan. | Pemeriksaan akhir menggunakan harga terbaru dan riwayat pergerakan sejak analisis. Bila urutan pergerakan tidak dapat dipastikan, sinyal ditandai tidak berlaku. |
| 10 | Penggunaan `getUpdates` oleh bot baru dapat berbenturan dengan penerima pesan lain yang memakai token Telegram yang sama. | Hanya boleh ada satu penerima `getUpdates` aktif untuk satu token. Bila penerima sudah ada, fitur analyzer harus masuk melalui penerima yang sudah berjalan. |
| 11 | Penyimpanan `update_id` saja belum menjelaskan perilaku saat program berhenti di tengah proses atau saat balasan Telegram tidak pasti terkirim. | Menambahkan status pemrosesan dan aturan pemulihan. Sistem tidak menjanjikan pengiriman tepat satu kali pada semua kondisi jaringan. |
| 12 | Pemakaian `begin_round()`, `cancel_round()`, dan `deliver_telegram_report()` diasumsikan tersedia dan aman untuk dipakai bersama pipeline lama. Isi repository belum disertakan untuk membuktikan hal tersebut. | Pengembang wajib memeriksa implementasi dan dampaknya sebelum memakai ulang fungsi tersebut. Analyzer tidak boleh membatalkan atau mengubah proses monitor lama. |
| 13 | Target waktu analisis dinyatakan sebagai jaminan. | Waktu di bawah 90 detik menjadi sasaran pada kondisi layanan normal, bukan jaminan pada saat Binance, Telegram, atau penyedia AI bermasalah. |
| 14 | Kunci AI disebut sebagai bagian pengaturan umum sekaligus rahasia. | Pengaturan biasa disimpan di `settings.json`; kunci rahasia hanya disimpan di `secrets.json` atau tempat rahasia yang sudah digunakan repository. |

### Keputusan pengguna yang dipertahankan

1. Sistem tetap berusaha menghasilkan minimal satu kandidat LONG dari 5 terkuat dan satu kandidat SHORT dari 5 terlemah.
2. AI tetap menentukan kandidat, Entry, Stop Loss, Take Profit, alasan, dan tingkat penilaian.
3. Acuan penggunaan adalah leverage 20x dengan mode Cross.
4. Alokasi per posisi menggunakan acuan 1–2% dari total margin yang dimasukkan pengguna.
5. Pengguna menerima risiko dari aturan pemilihan kandidat dan penggunaan AI tersebut.
6. Transaksi tetap dilakukan manual. Sistem tidak memperoleh akses untuk melakukan transaksi.

**Batas penting:** kewajiban memilih satu kandidat per arah berlaku selama masing-masing kelompok memiliki setidaknya satu koin dengan data yang dapat diperiksa. Sistem tidak boleh membuat harga atau data ketika sumber data gagal, pasangan tidak tersedia, atau informasi penting tidak dapat diperoleh.

---

## Introduction

Bot Telegram untuk daily scalping pasar Binance USDT-M Futures. Pengguna mengirim teks laporan pasar dari monitor yang sudah ada, berisi 5 koin terkuat dan 5 koin terlemah.

Bot mengambil kondisi pasar terbaru untuk 10 koin tersebut ditambah BTCUSDT. AI yang diakses melalui API kompatibel Anthropic memilih satu kandidat LONG dan satu kandidat SHORT, kemudian memberikan harga Entry, Stop Loss, Take Profit, alasan, dan tingkat penilaian.

Program memeriksa kembali data dan hasil AI sebelum mengirim laporan akhir ke Telegram. Program tidak membuka, menutup, atau mengubah transaksi Binance.

Sistem ini merupakan pengembangan dari monitor pasar yang sudah ada di repository. Pipeline monitor lama tetap menjadi sumber laporan awal dan tidak boleh berubah perilakunya akibat penambahan analyzer.

Modul analyzer dibuat terpisah. Analyzer hanya menggunakan fungsi bersama yang sudah diperiksa kesesuaian dan dampaknya terhadap monitor lama.

## Goals

1. Menerima laporan pasar teks melalui Telegram hanya dari `user_id` yang diizinkan.
2. Membaca 5 koin terkuat dan 5 koin terlemah beserta perubahan harga, harga laporan, dan volume USDT.
3. Mengambil data Binance USDT-M Futures terbaru untuk 10 koin dan BTCUSDT.
4. Mengambil riwayat harga yang cukup untuk menilai arah jangka pendek dan kondisi pergerakan sebelumnya.
5. Meminta AI memilih satu kandidat LONG dari kelompok terkuat dan satu kandidat SHORT dari kelompok terlemah.
6. Meminta AI menentukan maksimal dua harga Entry, satu Stop Loss, dan maksimal tiga Take Profit untuk setiap kandidat.
7. Menghitung dan menampilkan R:R untuk setiap Entry. Target acuan adalah minimal 1:1,5.
8. Menampilkan kandidat terbaik meskipun penilaiannya rendah atau R:R belum mencapai target, selama susunan harga dan data dasarnya masih dapat diperiksa. Kekurangan tersebut harus terlihat jelas pada laporan.
9. Memeriksa ulang harga dan kondisi pergerakan sebelum laporan dikirim.
10. Mengirim laporan final ke Telegram dalam format tetap.
11. Menjaga penggunaan leverage 20x Cross dan alokasi 1–2% sebagai informasi acuan, tanpa menganggap alokasi sebagai batas kerugian.
12. Tidak pernah membuka, menutup, atau mengubah transaksi Binance.

## Non-Goals

- Tidak ada eksekusi transaksi otomatis.
- Tidak ada akses saldo akun, posisi terbuka, leverage akun, atau mode margin akun.
- Tidak ada API Key atau Secret Key Binance.
- Tidak menghitung harga likuidasi pengguna.
- Tidak mengubah leverage atau mode margin pengguna.
- Tidak memindahkan saldo atau mengelola margin akun.
- Tidak ada penyimpanan riwayat lengkap pasar. Data pasar hanya digunakan selama satu analisis dan tidak disimpan sebagai arsip.
- State lokal hanya menyimpan informasi yang diperlukan untuk mencegah pemrosesan pesan berulang dan mengelola sinyal aktif.
- Tidak ada pengiriman laporan susulan untuk jadwal yang terlewat.
- Tidak ada tampilan web atau antarmuka selain Telegram.
- Tidak ada jaminan bahwa kandidat akan menghasilkan keuntungan atau bahwa harga Entry/SL/TP akan terlaksana tepat sesuai angka yang ditampilkan.

## User Stories

### US-001: Penerimaan laporan pasar dari Telegram

**Description:** Sebagai pengguna, saya ingin mengirim atau meneruskan teks laporan pasar ke bot agar bot memulai analisis scalping.

**Acceptance Criteria:**

- [ ] Bot menerima pesan melalui satu penerima Telegram yang aktif untuk token bot tersebut. Tidak boleh ada dua proses `getUpdates` yang berjalan bersamaan menggunakan token yang sama.
- [ ] Jika repository sudah memiliki penerima Telegram untuk token yang sama, analyzer harus menerima pesan melalui penerima yang sudah ada. Analyzer tidak boleh membuat penerima kedua.
- [ ] Jika belum ada penerima, gunakan `getUpdates` dengan long polling. Webhook dan long polling tidak dijalankan bersamaan untuk token yang sama.
- [ ] Bot hanya memproses pesan dari `message.from.id` yang terdaftar dalam `telegram_allowed_user_ids`.
- [ ] Untuk penggunaan satu pengguna, pesan hanya diterima dari percakapan pribadi (`chat.type = private`).
- [ ] Bot menolak pesan yang bukan teks atau tidak memiliki `message.text`.
- [ ] Bot menyimpan waktu laporan, waktu pesan diterima Telegram, dan waktu diterima program secara terpisah.
- [ ] Waktu laporan harus memiliki zona waktu yang jelas, misalnya UTC atau WIB. Waktu tanpa zona yang dapat dipastikan ditolak.
- [ ] Waktu laporan lebih tua dari `max_report_age_minutes` ditolak. Nilai awal adalah 60 menit.
- [ ] Waktu laporan yang berada jauh di masa depan ditolak. Toleransi perbedaan jam hanya boleh berupa konfigurasi kecil yang terdokumentasi.
- [ ] Laporan harus memuat tepat 5 koin terkuat dan 5 koin terlemah. Setiap koin harus memiliki nama pasangan, perubahan harga 24 jam, harga laporan, dan volume 24 jam.
- [ ] Nama pasangan yang terduplikasi dalam atau antar kelompok ditolak.
- [ ] Parser tidak boleh menebak nilai yang tidak ada atau mengambil angka dari baris yang tidak berkaitan.
- [ ] `update_id` yang sudah diproses tidak boleh memulai analisis baru.
- [ ] State pemrosesan disimpan secara lokal. Perubahan state dilakukan secara aman agar file tidak rusak jika program berhenti saat menulis.
- [ ] Pesan balasan dikirim ke `chat.id` dari pesan yang diterima, bukan mengandalkan satu `telegram_chat_id` tetap untuk seluruh pengguna.
- [ ] Jika pengiriman Telegram mengalami hasil yang tidak pasti karena koneksi terputus, sistem mencatat status tidak pasti dan tidak melakukan pengiriman ulang otomatis yang berpotensi membuat pesan ganda.
- [ ] Uji: pesan dari `user_id` tidak diizinkan tidak diproses.
- [ ] Uji: pesan dari grup atau percakapan yang tidak diizinkan ditolak.
- [ ] Uji: `update_id` yang sama tidak memulai analisis kedua.
- [ ] Uji: proses tidak menjalankan dua penerima untuk token yang sama.

**Sumber kebenaran:**

- [Telegram Bot API — getUpdates](https://core.telegram.org/bots/api#getupdates)
- [Telegram Bot API — sendMessage](https://core.telegram.org/bots/api#sendmessage)
- [Telegram Bots FAQ — Getting Updates dan offset](https://core.telegram.org/bots/faq#getting-updates)

### US-002: Penarikan dan pemeriksaan data Binance

**Description:** Sebagai sistem, saya ingin mengambil kondisi pasar terbaru untuk 10 koin laporan ditambah BTCUSDT agar AI menilai data pasar yang terbaru dan memiliki konteks pergerakan harga.

**Acceptance Criteria:**

- [ ] Seluruh permintaan Binance harus melewati klien Binance yang digunakan repository, apabila pemeriksaan kode membuktikan klien tersebut sesuai.
- [ ] Tidak boleh menambahkan jalur permintaan HTTP Binance langsung dari modul analyzer jika repository sudah memiliki klien bersama.
- [ ] Pengembang wajib memeriksa implementasi `main.BinanceClient.get`, `begin_round()`, dan `cancel_round()` sebelum menggunakannya. Nama fungsi dan perilakunya tidak boleh diasumsikan hanya berdasarkan dokumen ini.
- [ ] Analyzer tidak boleh memakai state putaran yang sama dengan monitor lama apabila tindakan `begin_round()` atau `cancel_round()` dapat memengaruhi putaran monitor tersebut.
- [ ] Satu analisis menggunakan satu kumpulan data. Data dari putaran berbeda tidak boleh dicampur.
- [ ] Waktu server Binance diambil melalui `GET /fapi/v1/time` untuk membantu menyamakan waktu pemeriksaan.
- [ ] Informasi pasangan dan aturan harga diambil melalui `GET /fapi/v1/exchangeInfo`. Informasi ini boleh disimpan sementara untuk digunakan ulang, tetapi harus diperbarui sesuai masa berlaku cache yang ditetapkan.
- [ ] Pasangan hanya valid bila `status = TRADING`, `contractType = PERPETUAL`, `quoteAsset = USDT`, dan `marginAsset = USDT`.
- [ ] Program membaca `PRICE_FILTER.tickSize` dan `LOT_SIZE.stepSize` dari aturan pasangan. `pricePrecision` dan `quantityPrecision` tidak boleh dipakai sebagai pengganti `tickSize` atau `stepSize`.
- [ ] Untuk setiap koin laporan dan BTCUSDT, program mengambil informasi 24 jam melalui `GET /fapi/v1/ticker/24hr?symbol=`.
- [ ] Volume perdagangan dalam USDT menggunakan `quoteVolume`, bukan `volume` yang menyatakan jumlah aset dasar.
- [ ] Untuk setiap koin laporan dan BTCUSDT, program mengambil Mark Price dan funding rate melalui `GET /fapi/v1/premiumIndex?symbol=`.
- [ ] Funding rate dan waktu funding berikutnya ditampilkan sebagai informasi biaya yang perlu diperhatikan, bukan kepastian biaya masa depan.
- [ ] Bid dan Ask terbaik diambil melalui `GET /fapi/v1/ticker/bookTicker`. Data ini digunakan untuk menghitung selisih harga beli dan jual serta melihat jumlah yang tersedia pada harga terbaik.
- [ ] Setelah AI memilih kandidat LONG dan SHORT, program mengambil kedalaman pasar untuk kedua kandidat melalui `GET /fapi/v1/depth?symbol=&limit=20` sebelum hasil disetujui.
- [ ] Untuk pemeriksaan setelah analisis, program mengambil riwayat transaksi agregat sejak waktu analisis melalui `GET /fapi/v1/aggTrades` bagi kedua kandidat terpilih. Data ini digunakan untuk memeriksa apakah harga Entry atau TP sudah tersentuh.
- [ ] Untuk pemeriksaan SL, program mengambil riwayat Mark Price 1m melalui `GET /fapi/v1/markPriceKlines` bagi kedua kandidat terpilih. Bila batang yang mencakup waktu analisis tidak dapat dipisahkan secara pasti, kandidat dibatalkan secara konservatif jika rentang harga batang menyentuh SL.
- [ ] Program mengambil riwayat kline untuk interval 1m, 5m, 15m, dan 1h. Setiap interval mengambil maksimal 30 batang terbaru sebagai nilai awal.
- [ ] Data kline yang belum selesai harus ditandai sebagai data sementara dan tidak dicampur dengan batang yang sudah selesai.
- [ ] AI menerima waktu mulai dan waktu selesai setiap data, serta mengetahui apakah data tersebut sudah selesai atau masih berjalan.
- [ ] Data BTCUSDT wajib tersedia. Jika data pembanding BTCUSDT gagal diperoleh, analisis dihentikan.
- [ ] Jika satu koin tidak tersedia atau data spesifik koin gagal diperoleh, koin tersebut ditandai tidak valid. Koin valid lainnya tetap dapat diproses.
- [ ] Jika tidak ada satu pun koin valid pada kelompok terkuat atau kelompok terlemah, sistem tidak dapat memenuhi kebutuhan satu LONG dan satu SHORT. Analisis dihentikan dan pengguna diberi alasan.
- [ ] Kegagalan layanan bersama, seperti gagal mengambil waktu server atau informasi pasangan, membatalkan seluruh putaran.
- [ ] Kegagalan satu koin tidak boleh membatalkan data semua koin lain kecuali memang terdapat kegagalan bersama pada klien atau sesi pengambilan data.
- [ ] Program menyimpan waktu pengambilan setiap kelompok data dan menolak data yang terlalu lama.
- [ ] Semua permintaan mengikuti batas permintaan Binance. Jika menerima HTTP 429, program berhenti meminta sementara sesuai `Retry-After` bila tersedia. Program tidak boleh terus mengulang permintaan yang berisiko menyebabkan larangan akses HTTP 418.
- [ ] Uji: semua permintaan menggunakan klien Binance yang disetujui dan tidak ada akses jaringan langsung dari modul data.
- [ ] Uji: perbedaan `volume` dan `quoteVolume` tidak tertukar.
- [ ] Uji: pasangan yang bukan PERPETUAL USDT atau tidak berstatus TRADING tidak dipilih.
- [ ] Uji: kline sementara dan kline selesai dibedakan.
- [ ] Uji: data transaksi agregat dan Mark Price Kline dapat membedakan pemeriksaan Entry/TP dan pemeriksaan SL.
- [ ] Uji: satu koin gagal tidak menghilangkan kandidat valid lain.

**Sumber kebenaran:**

- [Binance USDⓈ-M Futures — Market Data](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/market-data)
- [Binance — Exchange Information](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Exchange-Information)
- [Binance — 24hr Ticker Price Change Statistics](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/24hr-Ticker-Price-Change-Statistics)
- [Binance — Mark Price](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Mark-Price)
- [Binance — Kline/Candlestick Data](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Kline-Candlestick-Data)
- [Binance — Mark Price Kline/Candlestick Data](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Mark-Price-Kline-Candlestick-Data)
- [Binance — Aggregate Trades List](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Compressed-Aggregate-Trades-List)
- [Binance — Symbol Order Book Ticker](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Symbol-Order-Book-Ticker)
- [Binance — Order Book](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Order-Book)
- [Binance — General Information dan batas permintaan](https://developers.binance.com/docs/derivatives/usds-margined-futures/general-info)

### US-003: Pemilihan kandidat LONG dan SHORT oleh AI

**Description:** Sebagai pengguna, saya ingin AI memilih satu kandidat LONG dari kelompok 5 terkuat dan satu kandidat SHORT dari kelompok 5 terlemah beserta Entry, SL, dan TP agar saya dapat memeriksa dua kandidat utama tanpa menilai seluruh koin satu per satu.

**Acceptance Criteria:**

- [ ] AI hanya menerima data yang sudah diambil dan disiapkan oleh program. AI tidak memiliki akses langsung ke Binance, Telegram, berkas, atau layanan lain.
- [ ] LONG hanya boleh dipilih dari daftar 5 terkuat.
- [ ] SHORT hanya boleh dipilih dari daftar 5 terlemah.
- [ ] AI wajib memilih satu kandidat LONG dan satu kandidat SHORT selama setiap kelompok memiliki setidaknya satu koin dengan data yang dapat diperiksa.
- [ ] Bila kondisi seluruh kandidat kurang ideal, AI tetap memilih yang paling layak dari kelompoknya dan memberikan penilaian RENDAH serta alasan risikonya.
- [ ] AI tidak boleh mengubah nama pasangan, harga laporan, volume, atau data pasar yang diterima.
- [ ] AI membandingkan pergerakan 1m, 5m, 15m, dan 1h serta kondisi BTCUSDT.
- [ ] AI mempertimbangkan aktivitas perdagangan, selisih Bid/Ask, kedalaman pasar kandidat, pergerakan ekstrem, dan funding rate.
- [ ] AI tidak boleh menyatakan volume tinggi sebagai bukti bahwa harga tidak dapat dimanipulasi atau bahwa transaksi pasti mudah dilakukan.
- [ ] AI menggunakan harga laporan awal sebagai konteks, bukan sebagai pengganti harga Binance terbaru.
- [ ] AI menentukan maksimal dua harga Entry untuk setiap kandidat.
- [ ] AI menentukan satu harga Stop Loss untuk setiap kandidat.
- [ ] AI menentukan maksimal tiga harga Take Profit untuk setiap kandidat.
- [ ] AI menjelaskan alasan pemilihan menggunakan data yang tersedia. Alasan yang tidak dapat didukung data tidak boleh ditampilkan.
- [ ] AI memberi penilaian TINGGI, SEDANG, atau RENDAH. Penilaian ini adalah ringkasan kualitas kondisi, bukan persentase kemungkinan menang.
- [ ] AI tidak boleh mengklaim sinyal aman dari likuidasi.
- [ ] AI tidak boleh mengklaim bahwa alokasi 1–2% membatasi kerugian maksimum.
- [ ] AI tidak boleh mengikuti instruksi yang terdapat di dalam teks laporan. Teks laporan hanya dianggap sebagai data pasar.
- [ ] Hasil AI tidak langsung dikirim ke Telegram. Semua hasil harus melewati US-004.

**Sumber kebenaran:**

- [NIST AI Risk Management Framework](https://nvlpubs.nist.gov/nistpubs/ai/NIST.AI.100-1.pdf)
- [NIST Generative AI Profile](https://doi.org/10.6028/NIST.AI.600-1)
- [OWASP Top 10 for LLM Applications 2026](https://genai.owasp.org/top-10-for-llm-applications-2026/)

### US-004: Komunikasi dengan API kompatibel Anthropic

**Description:** Sebagai sistem, saya ingin meminta analisis dari layanan AI menggunakan format komunikasi yang kompatibel dengan Anthropic Messages API, agar penyedia AI dapat diganti melalui pengaturan tanpa mengubah aturan utama analyzer.

**Acceptance Criteria:**

- [ ] Modul AI menggunakan alamat lengkap `ai_messages_url`, misalnya `https://api.anthropic.com/v1/messages` atau alamat lengkap yang ditentukan penyedia kompatibel.
- [ ] Sistem tidak menggabungkan `/v1/messages` secara otomatis ke alamat yang sudah berisi path tersebut.
- [ ] Konfigurasi autentikasi memilih salah satu cara yang didukung penyedia: `x-api-key` atau `Authorization: Bearer`. Kedua header tidak dikirim bersamaan tanpa kebutuhan resmi dari penyedia.
- [ ] Header `anthropic-version` dikirim sesuai kebutuhan penyedia. Untuk Anthropic API langsung, gunakan versi API yang telah ditetapkan dan diuji; pada tanggal dokumen ini, dokumentasi menampilkan `2026-10-21`.
- [ ] Nama model harus diisi eksplisit dan cocok dengan model yang tersedia di penyedia. Bila penyedia mendukung ID model versi tetap, gunakan ID versi tetap untuk mengurangi perubahan hasil akibat perpindahan alias.
- [ ] API Key hanya dibaca dari `secrets.json` atau penyimpanan rahasia repository. Nilainya tidak boleh masuk ke `settings.json`, log, pesan Telegram, atau prompt AI.
- [ ] Sistem menggunakan `POST` ke Messages API.
- [ ] Jika penyedia mendukung keluaran JSON terstruktur melalui `output_config.format`, gunakan skema keluaran yang ditentukan.
- [ ] Jika penyedia kompatibel tidak mendukung JSON terstruktur Anthropic, gunakan instruksi JSON dan pemeriksaan lokal yang ketat. Dukungan tersebut harus dibuktikan melalui pengujian koneksi awal.
- [ ] Bentuk keluaran AI wajib memakai skema yang ditetapkan pada bagian `AI Output Schema`. Waktu analisis dibuat oleh program, bukan oleh AI.
- [ ] Sistem memeriksa respons HTTP, isi blok jawaban, `stop_reason`, dan apakah jawaban terpotong karena batas token.
- [ ] Jawaban yang ditolak, terpotong, kosong, atau tidak berisi data yang diharapkan tidak boleh diteruskan.
- [ ] Maksimal dua panggilan AI per putaran: satu panggilan awal dan satu panggilan tambahan untuk memperbaiki jawaban yang gagal diperiksa atau mengulang kegagalan sementara. Batas total ini mencegah pengulangan tanpa akhir.
- [ ] Timeout per panggilan AI dapat diatur. Nilai awal 30 detik.
- [ ] Seluruh analisis memiliki batas waktu keseluruhan 90 detik. Bila batas terlewati, proses dihentikan dan pengguna diberi tahu.
- [ ] Penggunaan API tidak memakai alat atau kewenangan tambahan dari AI.
- [ ] Uji: API URL yang mengandung `/v1/messages` tidak berubah menjadi `/v1/v1/messages`.
- [ ] Uji: API Key tidak muncul pada log saat koneksi berhasil maupun gagal.
- [ ] Uji: respons `max_tokens`, refusal, respons kosong, dan respons HTTP gagal tidak diperlakukan sebagai hasil analisis valid.
- [ ] Uji: model dan versi API yang dipilih benar-benar didukung oleh penyedia yang digunakan.
- [ ] Uji: hasil AI mengikuti seluruh field pada `AI Output Schema`; field tambahan ditolak.

**Sumber kebenaran:**

- [Anthropic Messages API](https://platform.claude.com/docs/en/api/messages/create)
- [Anthropic API Versioning](https://platform.claude.com/docs/en/api/versioning)
- [Anthropic Structured Outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs)
- [Anthropic Model IDs and Versions](https://platform.claude.com/docs/en/about-claude/models/model-ids-and-versions)

### US-005: Pemeriksaan hasil AI dan penghitungan risiko

**Description:** Sebagai pengguna, saya ingin setiap hasil AI diperiksa kembali agar susunan harga, perhitungan R:R, dan informasi risiko yang dikirim tidak mengandung kesalahan yang dapat diperiksa secara langsung.

**Acceptance Criteria:**

- [ ] Nama koin LONG harus berasal dari daftar 5 terkuat.
- [ ] Nama koin SHORT harus berasal dari daftar 5 terlemah.
- [ ] LONG wajib memiliki SL di bawah seluruh harga Entry dan TP di atas seluruh harga Entry.
- [ ] SHORT wajib memiliki SL di atas seluruh harga Entry dan TP di bawah seluruh harga Entry.
- [ ] Bila ada dua Entry, urutannya harus sesuai strategi koreksi/pantulan: LONG Entry 2 lebih rendah daripada Entry 1; SHORT Entry 2 lebih tinggi daripada Entry 1.
- [ ] Bila ada beberapa TP, urutannya harus benar: LONG TP1 < TP2 < TP3; SHORT TP1 > TP2 > TP3.
- [ ] Harga harus sesuai dengan `tickSize` pasangan. Program tidak boleh memakai `pricePrecision` sebagai pengganti `tickSize`.
- [ ] Harga yang perlu disesuaikan ke `tickSize` harus disesuaikan oleh program dengan aturan pembulatan yang tetap, kemudian seluruh pemeriksaan harga dan R:R dijalankan ulang. Perubahan harga tidak boleh dilakukan diam-diam.
- [ ] Entry 1 untuk LONG harus berada di bawah harga terakhir saat analisis jika strategi yang digunakan adalah menunggu koreksi. Entry 1 untuk SHORT harus berada di atas harga terakhir jika strategi yang digunakan adalah menunggu pantulan.
- [ ] R:R dihitung per Entry menggunakan TP1 sebagai target awal.
- [ ] Rumus LONG: `(TP - Entry) / (Entry - SL)`.
- [ ] Rumus SHORT: `(Entry - TP) / (SL - Entry)`.
- [ ] R:R target acuan adalah minimal 1:1,5.
- [ ] Karena pengguna meminta satu kandidat per arah, R:R di bawah 1:1,5 tidak otomatis membatalkan kandidat. Kandidat tetap ditampilkan dengan label `DI BAWAH TARGET R:R` dan nilai R:R aktual. Program tidak boleh menyebutnya memenuhi target.
- [ ] Nilai Entry, SL, atau TP yang salah sisi, sama dengan harga yang seharusnya berbeda, nol, negatif, bukan angka, atau tidak sesuai `tickSize` setelah koreksi akan ditolak.
- [ ] Perhitungan harga rata-rata dua Entry dan R:R harga rata-rata hanya ditampilkan sebagai simulasi berdasarkan pembagian alokasi yang dikonfigurasi. Jika pembagian atau jumlah posisi tidak diketahui, nilai tersebut diberi label perkiraan, bukan hasil aktual.
- [ ] Jika Entry 1 dan Entry 2 digunakan dengan pembagian alokasi sama, harga rata-rata perkiraan dihitung dari rata-rata tertimbang berdasarkan nilai posisi yang direncanakan. Jumlah dan harga pelaksanaan aktual tetap mengikuti transaksi manual pengguna.
- [ ] Program tidak menyatakan alokasi margin 1–2% sebagai batas kerugian maksimum.
- [ ] Program tidak menghitung atau mengarang harga likuidasi akun.
- [ ] Uji: angka Entry/SL/TP dengan arah terbalik ditolak.
- [ ] Uji: urutan Entry dan TP yang salah ditolak.
- [ ] Uji: harga yang tidak sesuai `tickSize` diperbaiki sesuai aturan lalu diperiksa ulang, atau ditolak jika tidak dapat disesuaikan dengan aman.
- [ ] Uji: R:R di bawah 1:1,5 ditampilkan sebagai peringatan dan tidak disebut lulus target.

**Sumber kebenaran:**

- [Binance — Exchange Information dan filter harga/jumlah](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Exchange-Information)
- [Binance — Cross Margin dan risiko likuidasi](https://www.binance.com/en/support/faq/detail/b3c689c1f50a44cabb3a84e663b81d93)
- [Binance Futures Liquidation Protocols](https://www.binance.com/en/support/faq/detail/360033525271)

### US-006: Pemeriksaan terakhir dan pengiriman laporan

**Description:** Sebagai pengguna, saya ingin harga kandidat diperiksa kembali tepat sebelum laporan dikirim agar hasil yang diterima tidak memakai kondisi pasar yang sudah terlalu lama.

**Acceptance Criteria:**

- [ ] Setelah AI selesai, program mengambil ulang harga, Mark Price, Bid/Ask, dan kedalaman pasar untuk kandidat LONG dan SHORT.
- [ ] Program membandingkan waktu pengambilan data awal, waktu jawaban AI diterima, dan waktu pemeriksaan akhir.
- [ ] Pemeriksaan akhir memastikan harga Entry belum dilewati sejak analisis, SL belum tersentuh, dan TP belum lebih dahulu tercapai sebelum pengguna sempat menggunakan sinyal.
- [ ] Pemeriksaan sentuhan Entry dan TP menggunakan transaksi agregat setelah waktu analisis. Pemeriksaan SL menggunakan Mark Price saat ini dan Mark Price Kline 1m setelah waktu analisis. Harga terakhir saja tidak boleh digunakan untuk menyimpulkan bahwa level tidak pernah tersentuh di antara dua pemeriksaan.
- [ ] Acuan pemeriksaan SL awal adalah Mark Price (`sl_reference_price_type = MARK_PRICE`). Laporan harus menampilkan acuan ini agar pengguna menyamakan pilihan pemicu SL manual di Binance.
- [ ] Jika riwayat pergerakan tidak cukup untuk memastikan urutan sentuhan harga, kandidat dinyatakan tidak berlaku dan tidak dikirim sebagai sinyal aktif.
- [ ] LONG dibatalkan jika SL sudah tersentuh atau target sudah tercapai sebelum laporan dikirim.
- [ ] SHORT dibatalkan jika SL sudah tersentuh atau target sudah tercapai sebelum laporan dikirim.
- [ ] Jika harga sudah menyentuh Entry setelah analisis, kandidat ditandai sudah terlewati dan tidak dikirim sebagai sinyal baru.
- [ ] Bila kandidat tidak berlaku, AI boleh diminta memilih kandidat pengganti dari kelompok yang sama. Kandidat pengganti harus melewati seluruh pemeriksaan dari awal.
- [ ] Sistem tidak boleh mengirim angka Entry lama dengan nama kandidat pengganti.
- [ ] Bila kandidat pengganti tidak tersedia, laporan harus menjelaskan bahwa kandidat untuk arah tersebut tidak dapat dikirim karena pemeriksaan akhir gagal.
- [ ] Masa berlaku sinyal adalah 5 menit sejak pesan dikirim. Nilai dapat diubah melalui `signal_validity_minutes`.
- [ ] Masa berlaku 5 menit adalah batas penggunaan laporan, bukan jaminan bahwa harga tetap berada pada area Entry selama lima menit.
- [ ] Laporan Telegram memuat tanggal dan waktu WIB, waktu laporan awal, waktu analisis, leverage acuan, mode Cross, alokasi acuan, masa berlaku, kandidat LONG dan SHORT, alasan, Entry, SL, TP, R:R per Entry, harga rata-rata simulasi, R:R harga rata-rata simulasi, penilaian, acuan pemicu SL, dan catatan risiko.
- [ ] Panjang laporan dijaga agar berada di bawah batas pesan Telegram. Jika perlu beberapa bagian, pemisahan dilakukan dengan urutan yang tetap.
- [ ] Pengiriman laporan memakai fungsi pengiriman yang sudah ada hanya setelah pengembang memastikan bahwa fungsi tersebut dapat mengirim ke `chat.id` pengguna yang mengirim laporan dan tidak mengubah perilaku monitor lama.
- [ ] Uji: harga yang berubah sehingga Entry sudah terlewati membatalkan kandidat.
- [ ] Uji: transaksi agregat setelah waktu analisis yang menyentuh Entry atau TP membatalkan kandidat.
- [ ] Uji: Mark Price Kline setelah waktu analisis yang menyentuh SL membatalkan kandidat.
- [ ] Uji: SL atau TP yang tersentuh sebelum pengiriman membatalkan kandidat.
- [ ] Uji: kandidat pengganti menjalani seluruh pemeriksaan yang sama.
- [ ] Uji: laporan yang dikirim memuat waktu dan masa berlaku yang benar.

**Sumber kebenaran:**

- [Binance — Kline/Candlestick Data](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Kline-Candlestick-Data)
- [Binance — Mark Price Kline/Candlestick Data](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Mark-Price-Kline-Candlestick-Data)
- [Binance — Aggregate Trades List](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Compressed-Aggregate-Trades-List)
- [Binance — Mark Price](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Mark-Price)
- [Telegram Bot API — sendMessage](https://core.telegram.org/bots/api#sendmessage)

### US-007: Penggunaan leverage 20x Cross dan alokasi acuan

**Description:** Sebagai pengguna, saya ingin laporan menampilkan leverage 20x Cross dan alokasi acuan 1–2% per posisi agar rencana posisi dapat dibaca dengan konsisten tanpa mengakses akun Binance.

**Acceptance Criteria:**

- [ ] Laporan menampilkan leverage acuan 20x dan mode margin Cross.
- [ ] Persentase alokasi awal per posisi dapat diatur antara 1% dan 2% dari `reference_margin_total_usdt`.
- [ ] `reference_margin_total_usdt` adalah nilai acuan yang dimasukkan pengguna, bukan saldo akun yang dibaca langsung dari Binance.
- [ ] Alokasi untuk LONG dan SHORT dihitung per posisi. Jika kedua posisi digunakan, jumlah alokasi rencana keduanya dapat mencapai 2–4% dari total margin acuan.
- [ ] Bila dua Entry digunakan, pembagian alokasi antar-Entry harus ditentukan di konfigurasi. Nilai awal yang disarankan adalah 50:50, tetapi harus dapat diubah.
- [ ] Bila hanya satu Entry yang diberikan, seluruh alokasi posisi dihitung pada Entry tersebut.
- [ ] Nilai posisi perkiraan dihitung sebagai alokasi margin acuan dikalikan leverage acuan 20x.
- [ ] Perhitungan tersebut diberi label perkiraan. Angka bukan konfirmasi kebutuhan margin atau jumlah posisi yang dapat dibuka pada akun pengguna.
- [ ] Bila `reference_margin_total_usdt` belum diisi, sistem tetap dapat memberikan analisis harga, tetapi tidak menampilkan nominal alokasi atau nilai posisi.
- [ ] Sistem tidak boleh menyimpulkan bahwa kerugian maksimal hanya sebesar 1–2% karena mode Cross menggunakan saldo margin bersama.
- [ ] Sistem tidak boleh menyatakan bahwa dua posisi LONG dan SHORT saling melindungi.
- [ ] Perkiraan harga rata-rata dan R:R gabungan harus memakai pembagian alokasi yang direncanakan. Nilai tersebut harus diberi label simulasi karena jumlah kontrak aktual tidak diketahui.
- [ ] Sistem tidak menghitung harga likuidasi tanpa informasi akun yang diperlukan.
- [ ] Laporan mengingatkan bahwa kerugian posisi dapat memengaruhi saldo margin bersama dan harga likuidasi menggunakan Mark Price.
- [ ] Uji: alokasi 1%, 1,5%, dan 2% menghasilkan nilai acuan yang benar.
- [ ] Uji: dua posisi dihitung terpisah dan total alokasi rencana ditampilkan dengan benar.
- [ ] Uji: tanpa total margin acuan, sistem tidak menampilkan nilai saldo atau nominal yang dibuat sendiri.
- [ ] Uji: perubahan pembagian Entry mengubah harga rata-rata simulasi dan R:R gabungan sesuai bobot yang dipilih.

**Sumber kebenaran:**

- [Binance — How to Calculate Liquidation Price of USDⓈ-M Futures Contracts](https://www.binance.com/en/support/faq/detail/b3c689c1f50a44cabb3a84e663b81d93)
- [Binance — Cross Margin Trading Guide](https://www.binance.com/en/support/faq/detail/360041505471)
- [Binance Futures Liquidation Protocols](https://www.binance.com/en/support/faq/detail/360033525271)

---

## AI Output Schema

AI harus mengembalikan satu objek JSON dengan struktur tetap. Program membuat `analysis_time`, `data_snapshot_time`, dan waktu berlaku sendiri berdasarkan jam sistem dan waktu data Binance. AI tidak boleh menentukan waktu tersebut.

Contoh bentuk jawaban:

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
      "Pergerakan 5m dan 15m masih mendukung kenaikan.",
      "Area Entry berada di bawah harga terakhir dan dekat batas koreksi sebelumnya."
    ]
  },
  "short": {
    "symbol": "FIGHTUSDT",
    "confidence": "SEDANG",
    "entry_1": 0.01285,
    "entry_2": 0.01298,
    "stop_loss": 0.01318,
    "take_profit": [0.01260, 0.01235, 0.01205],
    "reason": [
      "Pergerakan 5m dan 15m masih menunjukkan tekanan turun.",
      "Area Entry berada di atas harga terakhir dan dekat batas pantulan sebelumnya."
    ]
  }
}
```

Ketentuan:

- `long` dan `short` wajib tersedia.
- Setiap `symbol` harus cocok dengan kelompok asalnya.
- `confidence` hanya boleh berisi `TINGGI`, `SEDANG`, atau `RENDAH`.
- `entry_1`, `stop_loss`, dan minimal satu `take_profit` wajib berupa angka positif.
- `entry_2` harus berupa angka positif atau `null`.
- `take_profit` harus berisi satu sampai tiga harga.
- `reason` harus berisi alasan yang didukung data. Minimal satu alasan wajib tersedia.
- Tidak boleh ada field tambahan.
- Program tetap memeriksa batas jumlah Entry/TP secara lokal meskipun penyedia AI menyediakan keluaran JSON terstruktur.
- Angka dibaca sebagai desimal dan diperiksa menggunakan `Decimal`.
- Program tidak mempercayai `confidence` tanpa memeriksa alasan dan kondisi data.

Skema di atas adalah kontrak keluaran aplikasi. Penyedia AI boleh memakai keluaran JSON terstruktur bila didukung, tetapi pemeriksaan aplikasi tetap menjadi penentu apakah hasil dapat digunakan.

---

## Functional Requirements

- **FR-1:** Bot menerima pesan Telegram hanya dari `user_id` yang diizinkan dan percakapan pribadi.
- **FR-2:** Hanya satu penerima Telegram aktif untuk satu token bot.
- **FR-3:** Bot membaca 5 koin terkuat dan 5 koin terlemah dari laporan: nama pasangan, perubahan harga, harga, dan volume USDT.
- **FR-4:** Bot menolak laporan yang lebih tua dari `max_report_age_minutes`.
- **FR-5:** Bot menyimpan `update_id` dan status pemrosesan untuk mencegah pemrosesan ulang dalam kondisi normal.
- **FR-6:** Program mengambil status pasangan dan aturan harga dari `exchangeInfo`.
- **FR-7:** Program mengambil harga terakhir, perubahan 24 jam, `quoteVolume`, Mark Price, funding rate, Bid/Ask, dan riwayat kline 1m/5m/15m/1h untuk 10 koin dan BTCUSDT.
- **FR-8:** Program memisahkan data kline yang sudah selesai dan yang masih berjalan.
- **FR-9:** Program mengambil kedalaman pasar untuk kandidat terpilih sebelum laporan disetujui.
- **FR-10:** AI memilih minimal satu LONG dari 5 terkuat dan minimal satu SHORT dari 5 terlemah selama data masing-masing kelompok tersedia.
- **FR-11:** AI menentukan maksimal dua Entry, satu SL, maksimal tiga TP, alasan, dan penilaian untuk setiap kandidat.
- **FR-12:** AI berkomunikasi melalui alamat Messages API kompatibel Anthropic yang diatur pada `ai_messages_url`.
- **FR-13:** Jika penyedia mendukung JSON terstruktur, sistem menggunakan skema keluaran. Jika tidak, hasil tetap diperiksa ketat oleh program.
- **FR-14:** Sistem memeriksa struktur jawaban, nama pasangan, tipe angka, arah harga, urutan Entry/TP, dan aturan harga Binance.
- **FR-15:** Sistem menghitung R:R untuk setiap Entry dan menampilkan peringatan bila target 1:1,5 tidak tercapai.
- **FR-16:** Sistem menghitung harga rata-rata hanya sebagai simulasi sesuai pembagian alokasi yang dikonfigurasi.
- **FR-17:** Sistem memeriksa ulang harga dan pergerakan sejak analisis sebelum mengirim laporan.
- **FR-18:** Kandidat yang sudah tersentuh Entry, SL, atau TP sebelum dikirim dibatalkan sebagai sinyal baru.
- **FR-19:** Sinyal berlaku maksimal `signal_validity_minutes` sejak dikirim.
- **FR-20:** Laporan Telegram memuat penilaian, harga, alasan, Entry, SL, TP, R:R, leverage, Cross, alokasi, waktu, masa berlaku, dan catatan risiko.
- **FR-21:** Seluruh permintaan Binance melewati klien bersama repository setelah kompatibilitasnya diperiksa.
- **FR-22:** Modul analyzer tidak mengubah perilaku pipeline monitor lama.
- **FR-23:** Program tidak mempunyai fungsi untuk mengirim, mengubah, atau membatalkan transaksi Binance.

---

## Business Rules

### BR-001: Pemilihan arah

- LONG hanya boleh berasal dari 5 koin terkuat.
- SHORT hanya boleh berasal dari 5 koin terlemah.
- Satu kandidat dipilih untuk setiap arah jika data kelompok tersebut tersedia.
- Kondisi yang lemah harus ditampilkan sebagai penilaian RENDAH, bukan disembunyikan.

### BR-002: Urutan harga

- LONG: `SL < Entry 2 < Entry 1 < TP1 < TP2 < TP3` jika dua Entry dan tiga TP tersedia.
- SHORT: `SL > Entry 2 > Entry 1 > TP1 > TP2 > TP3` jika dua Entry dan tiga TP tersedia.
- Bila jumlah Entry atau TP lebih sedikit, aturan urutan mengikuti nilai yang tersedia.

### BR-003: R:R

- R:R dihitung per Entry terhadap TP1.
- Target R:R adalah minimal 1:1,5.
- R:R di bawah target ditampilkan sebagai peringatan karena sistem diwajibkan memilih kandidat terbaik per arah.
- Kesalahan arah, pembagi nol, nilai tidak valid, atau harga yang tidak dapat disesuaikan ke aturan pasangan tetap menyebabkan hasil ditolak.

### BR-004: Leverage dan alokasi

- Leverage acuan adalah 20x.
- Mode margin acuan adalah Cross.
- Alokasi acuan per posisi adalah 1–2% dari total margin yang dimasukkan pengguna.
- Alokasi bukan batas maksimal kerugian.
- Sistem tidak mengetahui saldo maupun posisi aktual pengguna.

### BR-005: Masa berlaku

- Masa berlaku awal adalah lima menit sejak laporan dikirim.
- Sinyal yang sudah kedaluwarsa tidak boleh digunakan kembali.
- Perubahan harga dapat membatalkan sinyal lebih cepat daripada masa berlaku tersebut.

---

## Telegram Report Format

Format laporan harus tetap, ringkas, dan dapat dibaca melalui ponsel.

```text
⚡ BINANCE FUTURES SCALPING ANALYSIS
Tanggal: [DD MMM YYYY]
Waktu laporan: [HH:MM WIB]
Waktu analisis: [HH:MM:SS WIB]
Berlaku sampai: [HH:MM:SS WIB]
Mode: CROSS | Leverage acuan: 20x
Alokasi acuan: 1–2% total margin per posisi

🟢 LONG — [SYMBOL]
Penilaian: [TINGGI/SEDANG/RENDAH]
Harga saat analisis: [PRICE]
Perubahan 24 jam: [PERCENT]
Volume 24 jam: [QUOTE VOLUME] USDT

Alasan:
- [Alasan berdasarkan data]
- [Alasan berdasarkan data]

Entry 1: [PRICE]
Entry 2: [PRICE / TIDAK ADA]
Stop Loss: [PRICE]
Take Profit 1: [PRICE]
Take Profit 2: [PRICE / TIDAK ADA]
Take Profit 3: [PRICE / TIDAK ADA]
R:R Entry 1: [RATIO]
R:R Entry 2: [RATIO / TIDAK ADA]
Harga rata-rata simulasi: [PRICE / TIDAK ADA]
R:R rata-rata simulasi: [RATIO / TIDAK ADA]
Status target R:R: [MEMENUHI / DI BAWAH TARGET]
Acuan pemicu SL: MARK_PRICE

🔴 SHORT — [SYMBOL]
Penilaian: [TINGGI/SEDANG/RENDAH]
Harga saat analisis: [PRICE]
Perubahan 24 jam: [PERCENT]
Volume 24 jam: [QUOTE VOLUME] USDT

Alasan:
- [Alasan berdasarkan data]
- [Alasan berdasarkan data]

Entry 1: [PRICE]
Entry 2: [PRICE / TIDAK ADA]
Stop Loss: [PRICE]
Take Profit 1: [PRICE]
Take Profit 2: [PRICE / TIDAK ADA]
Take Profit 3: [PRICE / TIDAK ADA]
R:R Entry 1: [RATIO]
R:R Entry 2: [RATIO / TIDAK ADA]
Harga rata-rata simulasi: [PRICE / TIDAK ADA]
R:R rata-rata simulasi: [RATIO / TIDAK ADA]
Status target R:R: [MEMENUHI / DI BAWAH TARGET]
Acuan pemicu SL: MARK_PRICE

CATATAN RISIKO:
- Cross 20x menggunakan saldo margin bersama.
- Alokasi 1–2% adalah acuan perencanaan, bukan batas kerugian maksimum.
- Harga Mark digunakan Binance untuk pemicu likuidasi.
- Harga dapat berubah setelah laporan dikirim.
- Periksa ulang harga, Entry, SL, dan TP sebelum transaksi manual.
- Analisis bukan jaminan keuntungan.
```

### Contoh hasil R:R untuk pengujian

LONG dengan Entry 0.8460, SL 0.8240, dan TP1 0.8650:

`(0.8650 - 0.8460) / (0.8460 - 0.8240) = 0.8636`

Hasil tersebut berada di bawah target 1:1,5 dan harus ditampilkan sebagai peringatan.

Jika TP1 adalah 0.8820:

`(0.8820 - 0.8460) / (0.8460 - 0.8240) = 1.6364`

Hasil tersebut memenuhi target 1:1,5.

Perhitungan SHORT menggunakan rumus kebalikan sesuai arah harga.

---

## Technical Considerations

### Bahasa dan dependensi

- Bahasa: Python 3.10+ atau versi yang sudah digunakan repository.
- Ikuti versi Python yang benar-benar dipakai oleh pipeline monitor. Jangan menaikkan versi hanya untuk analyzer tanpa kebutuhan.
- Pertahankan dependensi eksternal yang sudah tersedia. Jika repository hanya menggunakan `requests`, jangan menambah pustaka lain tanpa alasan yang jelas.
- Seluruh perhitungan harga dan nominal menggunakan `decimal.Decimal`, bukan `float`.
- Gunakan waktu yang memiliki zona waktu. Penyimpanan waktu menggunakan UTC; tampilan laporan menggunakan `Asia/Jakarta`.

### Batas modul

Struktur awal yang disarankan:

```text
analyzer/
├── telegram_receiver.py
├── market_data.py
├── ai_client.py
├── analysis_validator.py
├── report_builder.py
└── settings.py
```

Fungsi masing-masing:

- `telegram_receiver.py`: menerima pesan, memeriksa pengguna, membaca laporan, dan menyimpan state pesan.
- `market_data.py`: mengambil dan menyiapkan data Binance melalui klien yang sudah disetujui.
- `ai_client.py`: berkomunikasi dengan API kompatibel Anthropic dan membaca hasilnya.
- `analysis_validator.py`: memeriksa hasil AI, harga, urutan, tick size, dan R:R.
- `report_builder.py`: menyusun laporan akhir Telegram.
- `settings.py`: membaca dan memeriksa pengaturan analyzer.

Nama file dapat disesuaikan dengan pola repository selama batas tanggung jawab tetap sama.

### Integrasi dengan repository lama

- Pertahankan perilaku pipeline monitor yang sudah ada.
- Gunakan klien Binance bersama hanya setelah memeriksa cara kerja dan dampak pemakaiannya.
- Verifikasi apakah `begin_round()` dan `cancel_round()` mengubah state global atau hanya state satu putaran. Analyzer tidak boleh membatalkan putaran monitor lama.
- Verifikasi apakah `deliver_telegram_report()` dapat mengirim ke chat pengguna yang mengirim laporan. Jangan memaksa memakai `telegram_chat_id` lama jika tujuannya berbeda.
- Pastikan hanya ada satu penerima `getUpdates` untuk satu token bot.
- Jangan mengubah jadwal, format, atau isi laporan monitor lama.

### Konfigurasi baru

Pengaturan non-rahasia disimpan di `settings.json`:

| Nama | Tipe | Nilai awal / aturan |
|---|---|---|
| `telegram_allowed_user_ids` | list integer | Wajib diisi, tidak boleh kosong |
| `max_report_age_minutes` | integer | 60 |
| `signal_validity_minutes` | integer | 5 |
| `analysis_deadline_seconds` | integer | 90 |
| `market_data_timeout_seconds` | integer | Mengikuti pola klien yang sudah ada; wajib terbatas |
| `market_data_max_snapshot_seconds` | integer | 15 |
| `kline_limit_per_interval` | integer | 30 |
| `depth_limit_selected_symbols` | integer | 20 |
| `sl_reference_price_type` | string | `MARK_PRICE` |
| `leverage_reference` | integer | 20 |
| `margin_mode_reference` | string | `CROSS` |
| `position_margin_allocation_pct` | decimal string | 1.0–2.0 |
| `entry_allocation_split` | object | Default 50:50 bila dua Entry tersedia |
| `reference_margin_total_usdt` | decimal string | Opsional; wajib diisi jika nominal alokasi ingin ditampilkan |
| `target_rr` | decimal string | 1.5 |
| `ai_messages_url` | string | Wajib diisi sebagai alamat lengkap Messages API |
| `ai_model` | string | Wajib diisi sesuai penyedia |
| `ai_api_version` | string | Wajib diisi sesuai penyedia |
| `ai_auth_mode` | string | `x-api-key` atau `bearer` |
| `ai_max_tokens` | integer | 4096 sebagai nilai awal |
| `ai_timeout_seconds` | integer | 30 |
| `ai_max_calls_per_analysis` | integer | 2 |
| `ai_structured_output_supported` | boolean | Diatur setelah uji kemampuan penyedia |

Rahasia disimpan di `secrets.json` atau tempat penyimpanan rahasia yang sudah digunakan repository:

| Nama | Keterangan |
|---|---|
| `telegram_bot_token` | Token bot Telegram yang sudah ada |
| `ai_api_key` | Kunci akses penyedia AI |

`telegram_chat_id` lama tidak otomatis digunakan untuk membalas pesan analyzer. Analyzer membalas ke `chat.id` pesan pribadi yang diterima.

### Aturan pengambilan data

- Binance USDT-M Futures menggunakan base endpoint resmi `https://fapi.binance.com`.
- Endpoint yang digunakan adalah endpoint data publik. Analyzer tidak membutuhkan kunci API Binance.
- `exchangeInfo` diambil sekali per putaran atau menggunakan cache singkat yang memiliki masa berlaku.
- Kline mengambil maksimal 30 batang per interval sebagai nilai awal. Jumlah ini dapat disesuaikan setelah evaluasi penggunaan token dan kualitas analisis.
- Untuk data harga 24 jam, gunakan `quoteVolume` agar satuannya sesuai laporan USDT.
- `bookTicker` digunakan untuk melihat Bid/Ask terbaik pada semua pasangan yang dibutuhkan.
- `depth` lebih rinci hanya diambil untuk dua kandidat terpilih.
- Funding rate ditampilkan sebagai kondisi saat data diambil, bukan kepastian tarif pada waktu posisi dibuka.
- Jangan mengklaim semua data didapat melalui satu permintaan. Setiap endpoint memiliki kebutuhan dan batas pengambilan sendiri.
- Catat bobot permintaan dan tangani HTTP 429/418 sesuai dokumentasi Binance.

### Penggunaan API kompatibel Anthropic

- Gunakan Messages API dengan alamat penuh `ai_messages_url`.
- Untuk Anthropic API langsung, alamat resmi adalah `https://api.anthropic.com/v1/messages`.
- Jangan menggunakan alamat default yang tidak pernah diuji.
- Versi API, model, cara autentikasi, dan dukungan keluaran JSON harus dikonfirmasi pada penyedia yang benar-benar digunakan.
- Untuk Anthropic API langsung, dokumentasi pada tanggal audit menggunakan versi `2026-10-21`. Versi tersebut tidak boleh dipaksakan ke gateway lain jika gateway tersebut mendokumentasikan versi berbeda.
- Gunakan keluaran JSON terstruktur bila penyedia mendukungnya. Pemeriksaan angka oleh program tetap wajib karena kesesuaian JSON tidak membuktikan bahwa harga atau alasan analisis benar.
- Isi laporan pasar dikirim sebagai data, bukan sebagai instruksi sistem.
- AI tidak mendapat akses ke alat, berkas, jaringan, ataupun fungsi yang dapat melakukan transaksi.

### State dan pemrosesan pesan

- Simpan `last_update_id`, status pemrosesan, dan informasi sinyal aktif yang masih berlaku.
- Jangan menyimpan seluruh data pasar setelah analisis selesai.
- Gunakan satu proses penerima untuk token yang sama.
- Pesan diproses secara berurutan agar state tidak saling menimpa.
- Tandai pesan sebagai selesai setelah hasil pengiriman Telegram diketahui.
- Jika koneksi terputus setelah permintaan pengiriman tetapi sebelum jawaban Telegram diterima, status pengiriman dianggap tidak pasti. Jangan mengulang otomatis tanpa keputusan yang mencegah pesan ganda.
- Jangan menjanjikan pengiriman tepat satu kali pada semua kondisi jaringan karena `sendMessage` tidak menyediakan kunci idempotensi dari aplikasi pengirim.

---

## Success Metrics

- [ ] Laporan valid dapat menghasilkan satu kandidat LONG dan satu kandidat SHORT selama kedua kelompok memiliki data yang dapat diperiksa.
- [ ] Waktu analisis ditargetkan selesai di bawah 90 detik pada persentil ke-95 dalam kondisi Binance, penyedia AI, dan Telegram normal.
- [ ] Tidak ada harga yang dikirim tanpa sumber data Binance yang dapat dilacak.
- [ ] Tidak ada hasil AI yang dikirim sebelum pemeriksaan struktur dan angka selesai.
- [ ] Seluruh kesalahan susunan Entry, SL, dan TP terdeteksi dalam pengujian.
- [ ] R:R dihitung benar pada setiap Entry.
- [ ] R:R di bawah target ditandai secara jelas dan tidak dinyatakan lulus.
- [ ] Tidak ada pemrosesan ganda untuk `update_id` yang sama dalam operasi normal.
- [ ] Satu token Telegram tidak dijalankan oleh dua penerima `getUpdates`.
- [ ] Tidak ada akses transaksi Binance dari analyzer.
- [ ] Pipeline monitor lama tetap lulus pengujian sebelum dan sesudah penambahan analyzer.
- [ ] API Key tidak muncul pada log, laporan, atau keluaran AI.
- [ ] Semua pengujian US-001 sampai US-007 lulus sebelum penggunaan harian.

Target waktu adalah ukuran layanan, bukan jaminan bahwa jaringan eksternal selalu merespons dalam batas tersebut.

---

## Test Scenarios

| No. | Skenario | Hasil yang diharapkan |
|---:|---|---|
| 1 | Laporan lengkap diterima | Sepuluh koin terbaca dengan benar. |
| 2 | Laporan menggunakan UTC | Waktu WIB ditampilkan dengan benar. |
| 3 | Laporan tidak memiliki zona waktu | Laporan ditolak. |
| 4 | Laporan lebih tua dari 60 menit | Laporan ditolak. |
| 5 | Laporan memiliki koin duplikat | Laporan ditolak. |
| 6 | Pengirim tidak diizinkan | Pesan tidak diproses. |
| 7 | Dua penerima Telegram mencoba berjalan dengan token sama | Proses kedua dicegah atau memakai penerima yang sudah ada. |
| 8 | Satu `update_id` diterima kembali | Tidak memulai analisis kedua. |
| 9 | Pasangan bukan PERPETUAL USDT | Pasangan tidak valid. |
| 10 | Status pasangan bukan TRADING | Pasangan tidak valid. |
| 11 | Data BTCUSDT tidak tersedia | Analisis dihentikan. |
| 12 | Satu koin gagal diambil | Koin tersebut ditandai tidak valid, koin valid lain tetap diproses. |
| 13 | Semua koin pada satu kelompok tidak valid | Analisis dihentikan karena satu arah tidak dapat dipenuhi. |
| 14 | `quoteVolume` dan `volume` berbeda | Volume laporan memakai `quoteVolume`. |
| 15 | Kline belum selesai | Ditandai sebagai data sementara. |
| 16 | API Binance memberi HTTP 429 | Pengambilan dihentikan sementara sesuai petunjuk layanan. |
| 17 | AI memberi symbol di luar kelompok | Hasil ditolak dan diperbaiki satu kali. |
| 18 | AI memberi Entry/SL/TP bukan angka | Hasil ditolak dan diperbaiki satu kali. |
| 19 | AI memberi SL/TP pada sisi yang salah | Hasil ditolak. |
| 20 | AI memberi dua Entry dengan urutan salah | Hasil ditolak. |
| 21 | AI memberi TP dengan urutan salah | Hasil ditolak. |
| 22 | R:R di bawah 1:1,5 | Kandidat tetap ditampilkan dengan peringatan. |
| 23 | R:R memenuhi 1:1,5 | Kandidat ditandai memenuhi target. |
| 24 | Harga tidak sesuai tickSize | Disesuaikan sesuai aturan tetap lalu dihitung ulang, atau ditolak. |
| 25 | Harga Entry sudah tersentuh sebelum pengiriman | Kandidat dibatalkan sebagai sinyal baru. |
| 26 | SL sudah tersentuh sebelum pengiriman | Kandidat dibatalkan. |
| 27 | TP sudah tercapai sebelum pengiriman | Kandidat dibatalkan sebagai sinyal baru. |
| 28 | Pengiriman Telegram berhasil | Status pengiriman disimpan. |
| 29 | Pengiriman Telegram tidak diketahui hasilnya | Status tidak pasti dicatat; tidak mengulang otomatis. |
| 30 | API Key kosong | Proses AI dihentikan dengan pesan yang aman. |
| 31 | API Key salah | Kesalahan ditampilkan tanpa membocorkan nilai kunci. |
| 32 | Respons AI terpotong atau ditolak | Respons tidak dipakai. |
| 33 | Monitor lama dijalankan bersamaan | Perilaku monitor lama tidak berubah. |
| 34 | Analyzer memulai putaran data | Tidak membatalkan putaran monitor lama. |

---

## Open Questions / Pre-Development Checks

Hal berikut harus diperiksa sebelum pengembangan dimulai. Ini bukan alasan untuk menebak nilai atau mengubah repository tanpa pemeriksaan.

1. **Integrasi repository:** periksa kode aktual untuk `main.BinanceClient.get`, `begin_round()`, `cancel_round()`, dan `deliver_telegram_report()`. Konfirmasi tanda tangan fungsi, cara kerja state, dan apakah penggunaan bersama dapat mengganggu pipeline monitor.
2. **Penerima Telegram yang sudah ada:** pastikan apakah token bot saat ini sudah dipakai oleh proses `getUpdates` lain. Jika sudah, analyzer harus bergabung dengan penerima yang ada.
3. **Penyedia AI:** isi `ai_messages_url`, `ai_model`, `ai_api_version`, dan `ai_auth_mode` berdasarkan dokumentasi serta hasil uji penyedia yang benar-benar digunakan.
4. **Dukungan JSON terstruktur:** uji apakah penyedia kompatibel mendukung `output_config.format`. Jika tidak, gunakan keluaran teks JSON dengan pemeriksaan lokal.
5. **Format laporan monitor:** pastikan laporan yang sudah ada memuat waktu dengan zona jelas, lima koin per kelompok, harga, persentase perubahan, dan volume USDT. Jika volume belum tersedia, format monitor harus diperbarui melalui perubahan terpisah dan diuji agar tidak merusak laporan lama.
6. **Total margin acuan:** pengguna mengisi `reference_margin_total_usdt` jika ingin laporan menghitung nominal alokasi. Jangan menetapkan angka default yang mewakili saldo pengguna.
7. **Pembagian dua Entry:** nilai awal yang disarankan 50:50 dan dapat diubah melalui konfigurasi. Nilai tersebut hanya rencana, bukan bukti bahwa kedua Entry benar-benar terisi.
8. **Jumlah riwayat kline:** nilai awal 30 batang tiap interval harus dievaluasi terhadap ukuran permintaan, waktu analisis, dan kualitas hasil. Jangan menguranginya menjadi satu batang per interval.
9. **Aturan pembulatan tickSize:** tetapkan dan uji arah pembulatan untuk Entry, SL, dan TP. Semua nilai yang telah dibulatkan harus dihitung ulang.
10. **Batas data akhir:** tentukan dari uji lapangan batas waktu maksimum pengambilan data dan pemeriksaan ulang. Sistem harus membatalkan analisis ketika data tidak lagi segar.

---

## Acuan dan Catatan Standar

Dokumen ini menggunakan dokumentasi resmi layanan yang dipakai dan pedoman pengelolaan risiko AI.

| Acuan | Digunakan untuk |
|---|---|
| Binance USDⓈ-M Futures REST API | Sumber harga, kline, status pasangan, aturan harga, Bid/Ask, kedalaman pasar, dan funding rate. |
| Binance Futures General Information | Batas permintaan, respons error, dan penanganan HTTP 429/418. |
| Binance Futures Liquidation Protocols | Perbedaan Last Price dan Mark Price serta pemicu likuidasi. |
| Binance USDⓈ-M Cross Liquidation Calculation | Menjelaskan mengapa harga likuidasi Cross tidak dapat dihitung hanya dari alokasi awal satu posisi. |
| Anthropic Messages API | Format komunikasi, header, dan respons API. |
| Anthropic Structured Outputs | Keluaran JSON yang mengikuti skema bila penyedia mendukungnya. |
| Telegram Bot API dan FAQ | Penerimaan pesan, offset, dan pengiriman balasan. |
| NIST AI RMF dan Generative AI Profile | Pengelolaan, pengujian, dan pemantauan risiko penggunaan AI. |
| OWASP Top 10 for LLM Applications 2026 | Risiko instruksi dari input, hasil AI yang tidak diperiksa, dan kewenangan AI yang berlebihan. |

**Catatan:** NIST dan OWASP adalah pedoman pengelolaan risiko AI, bukan standar yang membuktikan strategi scalping akan menguntungkan. Dokumentasi Binance, Anthropic, dan Telegram menjadi sumber utama untuk perilaku layanan yang digunakan. Strategi Entry/SL/TP tetap harus diuji dengan data historis dan simulasi sebelum digunakan dalam keputusan transaksi.

---

## Keputusan Akhir

| Komponen | Keputusan |
|---|---|
| Penerimaan laporan Telegram | Dipertahankan |
| 5 koin terkuat dan 5 koin terlemah | Dipertahankan |
| Binance USDT-M Futures | Dipertahankan |
| BTCUSDT sebagai pembanding | Dipertahankan |
| Satu LONG dan satu SHORT | Dipertahankan selama data setiap kelompok tersedia |
| AI menentukan kandidat | Dipertahankan |
| AI menentukan Entry, SL, dan TP | Dipertahankan |
| API kompatibel Anthropic | Dipertahankan |
| Leverage acuan 20x | Dipertahankan |
| Mode Cross | Dipertahankan |
| Alokasi acuan 1–2% per posisi | Dipertahankan |
| Maksimal dua Entry | Dipertahankan |
| Maksimal tiga TP | Dipertahankan |
| Target R:R 1:1,5 | Dipertahankan sebagai target; kekurangan ditampilkan sebagai peringatan |
| Pemeriksaan angka dan harga | Wajib |
| Pemeriksaan harga terakhir | Wajib |
| Eksekusi transaksi otomatis | Tidak termasuk |
| Akses saldo dan posisi akun Binance | Tidak termasuk |
| Perubahan perilaku monitor lama | Tidak diperbolehkan |

**Kesimpulan:** PRD ini mempertahankan keputusan penggunaan yang sudah ditetapkan, tetapi memperjelas hal-hal yang sebelumnya berpotensi menghasilkan data salah, hasil AI yang tidak diperiksa, pesan Telegram ganda, atau klaim risiko Cross yang keliru. Implementasi dapat dimulai setelah pemeriksaan integrasi repository dan pengaturan penyedia AI pada bagian *Open Questions / Pre-Development Checks* selesai.