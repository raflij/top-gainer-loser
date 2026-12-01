# **1. Introduction**

Membangun program Python berbasis teks yang berjalan pada Windows maupun Ubuntu.

Program bertugas mengambil informasi pasar kontrak berjangka Binance menggunakan pasangan USDT, memilih lima kontrak dengan perubahan harga 24 jam tertinggi dan lima kontrak dengan perubahan harga 24 jam terendah, kemudian mengirimkan satu laporan ke Telegram setiap pergantian jam UTC.

Program hanya membaca informasi pasar.

Program tidak melakukan perdagangan, mengakses saldo, menyimpan dana, membuka posisi, atau memberikan prediksi arah harga.

### **Goals**

1. Mengirim satu laporan setiap jam berisi sepuluh kontrak: lima terkuat dan lima terlemah.
2. Menggunakan waktu resmi Binance sebagai acuan UTC.
3. Menggunakan tiga pengambilan informasi Binance dalam satu putaran normal, dengan total 42 poin beban.
4. Tidak mengirim laporan apabila data tidak lengkap atau tidak memenuhi pemeriksaan kebaruan.
5. Menjaga kunci Telegram agar tidak tercantum dalam program, catatan kegiatan, maupun berkas yang dibagikan.
6. Membatasi catatan menjadi maksimal tujuh berkas.
7. Mencegah pemeriksaan berjalan bersamaan.
8. Menjalankan kembali program setelah komputer dimulai ulang.
9. Mendukung Windows dan Ubuntu menggunakan isi program yang sama.
10. Tidak berhenti hanya karena satu putaran gagal; layanan rutin menunggu batas jam UTC berikutnya.

### **Non-Goals**

- Tidak melakukan pembelian atau penjualan.
- Tidak membuka atau menutup posisi perdagangan.
- Tidak memeriksa saldo atau informasi akun.
- Tidak mengelola dana.
- Tidak memprediksi pergerakan harga.
- Tidak menyimpan seluruh riwayat pasar.
- Tidak menggunakan penyimpanan data khusus seperti SQLite atau PostgreSQL.
- Tidak membuat tampilan web atau aplikasi.
- Tidak mengirim laporan pengganti untuk jadwal yang terlewat.
- Tidak menggunakan kunci akses akun Binance.

# **2. User Stories dan Acceptance Criteria**

## **US-001: Mengambil Waktu Resmi Binance**

**Description:** Sebagai pengelola, saya ingin program menggunakan waktu resmi Binance sebagai acuan UTC agar waktu laporan tidak dipengaruhi zona waktu komputer.

**Acceptance Criteria:**

- Program mengambil waktu melalui `GET /fapi/v1/time` sebelum setiap pemeriksaan.
- Waktu yang diterima (`serverTime`) harus berupa bilangan bulat positif dalam milidetik; nilai kosong, desimal, teks, nol, atau negatif tidak sah.
- Semua waktu laporan menggunakan UTC.
- Semua catatan kegiatan menggunakan format UTC.
- Jika pengambilan waktu gagal, pemeriksaan pasar dibatalkan.
- Program tidak membuat waktu Binance pengganti menggunakan perkiraan jam komputer.
- Program menghitung estimasi waktu Binance saat ini sebagai `serverTime` putaran ditambah selisih `time.monotonic()` sejak jawaban waktu diterima. Estimasi ini dipakai untuk jadwal dan pemeriksaan kebaruan; jam komputer tidak dipakai.
- Program menghitung jadwal berikutnya berdasarkan pergantian jam UTC pertama yang jatuh setelah estimasi tersebut. Lama tunggu dihitung dari estimasi saat ini sehingga putaran yang lambat tidak menggeser jadwal.
- Setelah menunggu, program mengambil waktu Binance yang baru. Jika waktu tersebut masih lebih awal dari batas jam yang dituju, program menunggu sisanya; pemeriksaan tidak pernah dimulai sebelum batas jam. Jika program terbangun terlambat, hanya satu pemeriksaan dijalankan tanpa laporan susulan.
- Perubahan zona waktu atau jam komputer tidak mengubah waktu yang tercetak pada laporan maupun lama tunggu yang sudah dihitung.
- Waktu acuan laporan adalah `serverTime` putaran yang dipotong sampai menit (UTC), bukan batas jam yang dituju, sehingga hasil `--once` dan keterlambatan terlihat jelas.
- Ketika pertama kali dijalankan setelah komputer dimulai ulang, program mengambil waktu Binance untuk menentukan jadwal berikutnya. Pengambilan awal ini bukan bagian dari tiga pengambilan informasi pasar setiap putaran.
- Jika pengambilan awal gagal bukan karena HTTP 429/418 (misalnya jaringan belum siap setelah komputer menyala), program mencatat kegagalan dan mengulang setiap 60 detik sampai berhasil. Hal ini diperlukan karena Windows tidak memiliki pengulangan otomatis dan program tidak boleh berhenti hanya karena jaringan belum siap. HTTP 429/418 mengikuti US-010.

**Sumber kebenaran:**

- [Binance — Check Server Time](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data): layanan `/fapi/v1/time` dan nilai `serverTime`.

- [Python — datetime](https://docs.python.org/3/library/datetime.html): pengelolaan waktu UTC.

- [Python — time](https://docs.python.org/3/library/time.html): penggunaan `time.monotonic()` untuk menghitung masa tunggu tanpa terpengaruh perubahan jam komputer.

## **US-002: Mengambil Daftar Kontrak Berjangka**

**Description:** Sebagai pengelola, saya ingin program mengambil daftar kontrak terbaru setiap pemeriksaan agar hanya kontrak yang memenuhi kriteria yang dapat masuk peringkat.

**Acceptance Criteria:**

- Program mengambil `GET /fapi/v1/exchangeInfo` setiap putaran normal.
- Hanya kontrak dengan `contractType == "PERPETUAL"` yang dipertimbangkan.
- Hanya kontrak dengan `status == "TRADING"` yang dipertimbangkan.
- Hanya kontrak dengan `quoteAsset == "USDT"` yang dipertimbangkan.
- Hanya kontrak dengan `marginAsset == "USDT"` yang dipertimbangkan.
- Kontrak dengan `baseAsset` yang tercantum dalam `excluded_assets` harus dikeluarkan.
- `excluded_assets` wajib berisi daftar yang telah ditinjau dan disetujui pemilik.
- Daftar kosong atau belum ditinjau menyebabkan program menolak memulai pemantauan rutin.
- Setiap pasangan menggunakan `symbol` sebagai nama pengenal untuk pencocokan dengan data pasar.
- Daftar kontrak yang kosong, tidak lengkap, atau tidak dapat dibaca menyebabkan pemeriksaan dibatalkan.
- Setiap kontrak yang memenuhi kriteria harus memiliki tepat satu `PRICE_FILTER` dengan `tickSize` yang dapat dibaca sebagai angka desimal hingga, positif, dan lebih besar dari nol.
- `tickSize` disimpan untuk menentukan ketelitian tampilan harga; program tidak menggunakan `pricePrecision` sebagai penggantinya.
- `symbol` yang kosong atau ganda dalam jawaban `exchangeInfo` menyebabkan pemeriksaan dibatalkan.
- Penyaringan `contractType == "PERPETUAL"` bersifat sengaja dan ketat: nilai lain, termasuk `TRADIFI_PERPETUAL`, tidak dipertimbangkan.
- Syarat `excluded_assets` tidak kosong berlaku untuk mode rutin maupun `--once`, karena keduanya menggunakan proses yang sama.

**Sumber kebenaran:**

Binance menyediakan informasi kontrak, termasuk `symbol`, `contractType`, `status`, `baseAsset`, `quoteAsset`, `marginAsset`, dan `filters` melalui `exchangeInfo`. Dokumentasi Binance juga mencantumkan `TRADIFI_PERPETUAL` sebagai jenis kontrak terpisah; program ini hanya memantau `PERPETUAL`.

## **US-003: Mengambil Seluruh Data Pasar dalam Satu Pengambilan**

**Description:** Sebagai pengelola, saya ingin program mengambil ringkasan pasar seluruh pasangan sekaligus agar jumlah pengambilan data tetap minimum.

**Acceptance Criteria:**

- Program mengambil `GET /fapi/v1/ticker/24hr` tanpa parameter `symbol`.
- Tidak boleh mengambil ringkasan harga setiap pasangan secara terpisah.
- Jawaban harus berupa daftar seluruh pasangan yang dikembalikan Binance.
- Program membaca `symbol`, `lastPrice`, `priceChangePercent`, `quoteVolume`, `openTime`, dan `closeTime`.
- Semua data harus berasal dari putaran pemeriksaan yang sama.
- Tidak boleh menggunakan data hasil pemeriksaan sebelumnya.
- Setiap pasangan yang memenuhi kriteria kontrak harus ditemukan dalam daftar ringkasan pasar.
- Jika pasangan yang seharusnya tersedia tidak ditemukan, pemeriksaan dibatalkan.
- Jika ditemukan nama pasangan ganda dalam jawaban, pemeriksaan dibatalkan.
- Jumlah normal pengambilan Binance adalah tiga, dengan perhitungan 1 + 1 + 40 = 42 poin beban.
- Angka 42 merupakan acuan berdasarkan dokumentasi yang diperiksa dan harus ditinjau kembali apabila Binance mengubah ketentuan pengambilannya.

**Sumber kebenaran:**

Dokumentasi Binance menjelaskan bahwa tanpa parameter `symbol`, seluruh ringkasan pasangan dikembalikan dalam satu daftar dan menggunakan beban 40. Pengambilan waktu dan daftar kontrak masing-masing menggunakan beban 1.

## **US-004: Menyaring Kontrak Berdasarkan Nilai Transaksi**

**Description:** Sebagai pengelola, saya ingin hanya kontrak dengan nilai transaksi yang cukup besar masuk peringkat agar kontrak yang terlalu sepi tidak mendominasi hasil.

**Acceptance Criteria:**

- `quoteVolume` harus dapat dibaca sebagai angka desimal.
- Nilai transaksi dihitung dalam USDT karena hanya pasangan dengan mata uang penilaian USDT yang diterima.
- Batas minimum adalah `20,000,000 USDT`.
- Kontrak dengan nilai transaksi kurang dari 20 juta USDT dikeluarkan.
- Kontrak dengan nilai transaksi tepat 20 juta USDT tetap diterima.
- Kontrak dengan nilai nol, negatif, kosong, atau tidak dapat dibaca dikeluarkan.
- Nilai minimum dapat diubah melalui `settings.json`.
- Program tidak menggunakan jumlah unit koin sebagai pengganti nilai transaksi.

**Sumber kebenaran:**

Binance menyediakan `quoteVolume` sebagai nilai transaksi dalam mata uang penilaian pasangan. `quoteAsset` digunakan untuk memastikan bahwa nilai tersebut dalam USDT. Ambang 20 juta merupakan keputusan program, bukan batas resmi Binance.

## **US-005: Memeriksa Kebaruan Informasi Pasar**

**Description:** Sebagai pengelola, saya ingin program menolak data yang tidak memenuhi batas kebaruan lima menit agar tidak mengirimkan informasi pasar yang sudah terlalu lama.

**Acceptance Criteria:**

- Pemeriksaan berlaku untuk pasangan kandidat peringkat, yaitu pasangan yang lolos pencocokan snapshot (US-003) serta penyaringan keabsahan dan nilai transaksi (US-004 dan US-006). Pasangan yang sudah dikeluarkan tidak membatalkan putaran.
- Program membandingkan `closeTime` dengan estimasi waktu Binance, yaitu `serverTime` putaran ditambah selisih `time.monotonic()` sampai jawaban ringkasan pasar diterima. Program tidak membandingkan dengan `serverTime` mentah dan tidak memakai jam lokal komputer.
- `openTime` dan `closeTime` wajib berupa bilangan bulat milidetik yang tidak negatif, dan `openTime` tidak boleh lebih besar dari `closeTime`. Nilai kosong atau tidak sah pada pasangan kandidat membatalkan seluruh putaran.
- Selisih `age_ms = estimasi − closeTime` harus berada pada rentang `−1.000 ≤ age_ms ≤ batas`, dengan batas = `max_data_age_minutes × 60 × 1.000` (default lima menit). Di luar rentang tersebut pemeriksaan dibatalkan.
- Toleransi 1.000 ms ke arah masa depan adalah konstanta kode, bukan pengaturan. Toleransi diperlukan karena waktu Binance diambil sebelum `exchangeInfo` dan ringkasan pasar, sehingga `closeTime` yang sah dapat sedikit lebih baru daripada `serverTime`.
- Batas lima menit dapat diubah melalui `settings.json`.
- Program mencatat selisih terkecil, terbesar, dan median pada setiap putaran agar perilaku `closeTime` yang sebenarnya dapat ditinjau saat uji langsung.
- Perhitungan kebaruan tidak boleh dianggap sebagai bukti bahwa transaksi terakhir pada setiap pasangan terjadi dalam lima menit terakhir.

**Penjelasan batas pemeriksaan:**

Binance mendefinisikan `closeTime` sebagai waktu penutupan dalam ringkasan 24 jam. Dokumentasi yang diperiksa tidak secara eksplisit mendefinisikannya sebagai waktu transaksi terakhir setiap pasangan.

Karena itu, pemeriksaan lima menit dalam PRD ini digunakan untuk memeriksa kesesuaian waktu penutupan ringkasan pasar dengan waktu Binance. Program tidak boleh mengklaim bahwa pemeriksaan tersebut membuktikan setiap harga merupakan hasil transaksi dalam lima menit terakhir.
Jika kebutuhan di kemudian hari berubah menjadi memastikan waktu transaksi terakhir secara khusus, diperlukan sumber informasi perdagangan tambahan. Kebutuhan tersebut tidak termasuk dalam rancangan tiga pengambilan ini.

**Alasan ruang lingkup kandidat dan waktu estimasi:**

- Peringkat hanya dibentuk dari pasangan kandidat, sehingga kebaruan pasangan yang tidak dipakai tidak relevan. Memeriksa seluruh kontrak, termasuk kontrak sepi, membuat satu `closeTime` lama pada kontrak yang tidak dipakai membatalkan laporan setiap jam.
- Waktu Binance diambil lebih dulu daripada ringkasan pasar. Tanpa estimasi dan toleransi, `closeTime` yang sah dan sedikit lebih baru daripada `serverTime` akan dianggap berada di masa depan dan membatalkan putaran. Estimasi menggunakan `time.monotonic()`, sejalan dengan prinsip tidak memakai jam komputer.
- Perilaku `closeTime` pada data langsung harus dikonfirmasi pada uji langsung sebelum rilis (Bagian 10, bukti 11).

## **US-006: Memeriksa Kelengkapan dan Keabsahan Data**

**Description:** Sebagai pengelola, saya ingin program memastikan informasi yang digunakan layak sebelum disusun menjadi peringkat.

**Acceptance Criteria:**

- `lastPrice`, `priceChangePercent`, `quoteVolume`, dan `closeTime` wajib tersedia.
- `lastPrice` harus lebih besar dari nol.
- `priceChangePercent` harus dapat dibaca sebagai angka.
- `quoteVolume` harus dapat dibaca sebagai angka desimal dan lebih besar dari nol.
- `openTime` dan `closeTime` pasangan kandidat harus dapat dibaca sebagai waktu milidetik; timestamp yang tidak sah membatalkan seluruh putaran sesuai US-005.
- Urutan pemeriksaan: (1) pencocokan snapshot, (2) keabsahan numerik dan nilai transaksi per pasangan, (3) timestamp dan kebaruan pasangan kandidat, (4) jumlah minimal sepuluh pasangan.
- Semua perhitungan menggunakan angka desimal dan menolak nilai non-finite.
- Jika pasangan yang memenuhi kriteria kontrak tidak ditemukan sama sekali pada data pasar, seluruh pemeriksaan dibatalkan.
- Jika nilai numerik per-pasangan (`lastPrice`, `priceChangePercent`, atau `quoteVolume`) tidak sah, pasangan tersebut dikeluarkan; kegagalan integritas snapshot atau timestamp membatalkan seluruh putaran.
- Jika setelah penyaringan tersisa kurang dari sepuluh pasangan berbeda, seluruh laporan dibatalkan.
- Alasan pembatalan wajib dicatat.
- Tidak boleh membuat laporan dari sebagian data yang tidak memenuhi pemeriksaan.

**Sumber kebenaran:**

Binance mendefinisikan seluruh informasi yang diperlukan melalui ringkasan 24 jam. Python menyediakan `Decimal` untuk mempertahankan ketelitian penghitungan desimal.

## **US-007: Menyusun Peringkat Sepuluh Kontrak**

**Description:** Sebagai pengelola, saya ingin program memilih lima perubahan harga tertinggi dan lima perubahan harga terendah dengan urutan yang tetap dan dapat diperiksa kembali.

**Acceptance Criteria:**

- Pengurutan menggunakan angka asli `priceChangePercent`.
- Pembulatan hanya diterapkan ketika menampilkan laporan.
- Lima nilai tertinggi membentuk kelompok kinerja terkuat.
- Lima nilai terendah membentuk kelompok kinerja terlemah.
- Kelompok terkuat diurutkan dari perubahan tertinggi ke terendah.
- Kelompok terlemah diurutkan dari perubahan terendah ke tertinggi.
- Jika nilainya sama, pasangan diurutkan berdasarkan nama secara alfabetis.
- Satu pasangan tidak boleh muncul lebih dari satu kali dalam keseluruhan laporan.
- Minimal sepuluh pasangan berbeda harus lolos penyaringan.
- Setiap pasangan menampilkan nama, perubahan persentase, harga terakhir, dan nilai transaksi 24 jam.
- Lima kelompok terkuat dan terlemah hanya menggambarkan posisi relatif perubahan harga, bukan prediksi arah pergerakan berikutnya.

**Sumber kebenaran:**

Binance menyediakan `priceChangePercent` sebagai sumber perubahan 24 jam dan `lastPrice` serta `quoteVolume` untuk informasi pendukung. Aturan pengurutan, jumlah peringkat, dan pemecahan nilai yang sama merupakan ketentuan program.

## **US-008: Membuat dan Mengirim Laporan Telegram**

**Description:** Sebagai pengelola, saya ingin menerima satu laporan teks yang konsisten dan mudah dibaca setiap jam.

**Acceptance Criteria:**

- Program membuat satu pesan teks untuk setiap putaran yang berhasil.
- Waktu laporan menggunakan UTC dengan format `DD NamaBulan YYYY | HH:MM UTC` dari `serverTime` putaran yang dipotong sampai menit; nama bulan memakai pemetaan tetap bahasa Indonesia, bukan locale sistem.
- Format laporan mengikuti template pesan pada bagian 7.3.
- Semua sepuluh kontrak ditampilkan.
- Setiap kontrak menampilkan seluruh informasi wajib.
- Harga ditampilkan mengikuti skala desimal dari `tickSize` Binance yang telah dinormalisasi, yaitu `max(0, -eksponen)`. Contoh: `0.00100000` menghasilkan 3 desimal, sedangkan `10.00000000` (dinormalisasi menjadi `1E+1`) menghasilkan 0 desimal.
- Perubahan harga dibulatkan dengan `ROUND_HALF_UP` dan ditampilkan dengan tanda positif/negatif serta satu angka di belakang koma. Nilai yang menjadi nol setelah pembulatan (misalnya `-0.04`) ditampilkan `0.0%` tanpa tanda.
- Nilai transaksi ditampilkan dalam USDT dengan `ROUND_HALF_UP`, koma sebagai pemisah ribuan, titik sebagai pemisah desimal, dan dua angka di belakang titik (contoh `1,234,567.90`); format tidak bergantung pada locale sistem.
- Pesan tidak melebihi 4.096 karakter.
- Pengiriman hanya boleh dilakukan setelah seluruh pemeriksaan selesai.
- Telegram harus mengembalikan jawaban berhasil sebelum pengiriman dicatat berhasil.
- Jika jawaban Telegram tidak berhasil, program mencatat alasan kegagalan.
- Jika hasil pengiriman tidak diketahui, program tidak langsung mengirim ulang.
- Pesan selalu menyertakan keterangan bahwa peringkat bukan prediksi arah harga.

**Sumber kebenaran:**

Telegram menetapkan panjang pesan `sendMessage` sebesar 1–4.096 karakter setelah pemrosesan format dan mengembalikan pesan yang berhasil dikirim.
Binance menyediakan `PRICE_FILTER` dengan `tickSize`. Dokumentasinya juga secara eksplisit menyatakan bahwa `pricePrecision` tidak boleh digunakan sebagai pengganti `tickSize`.

## **US-009: Menangani Gangguan Pengiriman Telegram**

**Description:** Sebagai pengelola, saya ingin program dapat mencoba kembali pengiriman ketika kegagalan sementara sudah dipastikan tidak menyebabkan pesan terkirim.

**Acceptance Criteria:**

- Pengulangan hanya berlaku untuk kegagalan yang diketahui terjadi sebelum pesan diterima Telegram dan untuk penolakan sementara yang dinyatakan secara jelas oleh Telegram.
- Maksimal tiga kali pengulangan setelah pengiriman pertama.
- Jeda pengulangan adalah 5, 10, dan 20 detik.
- `max_retries` dapat diubah melalui `settings.json`.
- Jika Telegram memberikan `retry_after`, waktu tunggu tersebut menjadi acuan pengulangan dan menggantikan jeda biasa.
- Waktu `retry_after` tidak boleh dipersingkat.
- Kunci pengirim tidak benar menyebabkan penghentian pengiriman tanpa pengulangan.
- Tujuan pengiriman tidak benar menyebabkan penghentian pengiriman tanpa pengulangan.
- Jika waktu tunggu habis setelah pesan dikirim dan hasil belum diketahui, status dicatat sebagai belum terkonfirmasi.
- Kegagalan dengan hasil yang tidak diketahui tidak boleh diulang otomatis.
- Program tidak boleh menganggap laporan telah diterima hanya karena proses pengiriman sudah dimulai.
- Jika waktu tunggu pengulangan (termasuk `retry_after`) akan berakhir setelah batas jam UTC berikutnya menurut estimasi waktu Binance, program tidak menunggu dan tidak mengulang; pengiriman dicatat gagal dengan alasan `retry_window_exceeded` sehingga laporan usang tidak dikirim pada jam berikutnya.

**Sumber kebenaran:**

Telegram menyediakan `retry_after` untuk menunjukkan jumlah detik yang harus ditunggu sebelum permintaan dapat diulang setelah pembatasan pengiriman.

Batas tiga kali pengulangan dan jeda 5/10/20 detik merupakan ketentuan program, bukan aturan resmi Telegram.

## **US-010: Menangani Pembatasan Pengambilan Data Binance**

**Description:** Sebagai pengelola, saya ingin program menghentikan pengambilan ketika Binance memberikan peringatan atau pemblokiran agar tidak memperburuk keadaan.

**Acceptance Criteria:**

- Program mengenali header penggunaan beban dengan pola `X-MBX-USED-WEIGHT-(intervalNum)(intervalLetter)`, misalnya `X-MBX-USED-WEIGHT-1M`; nama header tidak diasumsikan hanya `X-MBX-USED-WEIGHT`.
- Nama dan nilai header yang benar-benar diterima dicatat jika tersedia; header yang tidak ada tidak membatalkan data pasar yang valid.
- Jika Binance mengembalikan HTTP 429, seluruh pengambilan Binance untuk putaran tersebut langsung dihentikan.
- Program membaca `Retry-After` dari respons HTTP 429 jika tersedia dan dapat dibaca sebagai jumlah detik non-negatif.
- Jika `Retry-After` tidak tersedia atau tidak sah, program tidak mengarang waktu tunggu dan hanya melanjutkan pada batas jam UTC berikutnya.
- Setelah HTTP 429, pemeriksaan saat itu dibatalkan dan tidak ada permintaan Binance lain pada putaran yang sama.
- Jika `Retry-After` sah, program menyimpan `next_fetch_not_before_utc` berdasarkan waktu UTC host yang tersinkronisasi saat respons 429 diterima ditambah jumlah detik `Retry-After`. Cara ini juga berlaku jika respons 429 terjadi pada permintaan `/fapi/v1/time`.
- Di proses yang sama, sisa waktu tunggu dihitung dengan `time.monotonic()`; jadwal dan waktu laporan tetap menggunakan `serverTime` Binance.
- Jika batas waktu tunggu melewati pergantian jam, batas tersebut dilewati dan program melanjutkan pada batas jam UTC berikutnya yang tidak lebih awal dari tenggat; laporan yang terlewat tidak dibuat sebagai susulan.
- Waktu tunggu HTTP 429 tetap disimpan setelah komputer dimulai ulang. Setelah restart, program mengevaluasi tenggat UTC tersimpan sekali, lalu menggunakan penghitung waktu monotonik untuk sisa waktu tunggu. Jam UTC sistem operasi harus tersinkronisasi agar tenggat tersimpan dapat dievaluasi dengan aman.
- Jika Binance mengembalikan HTTP 418, seluruh program dihentikan dengan kode keluar 78.
- Program menyimpan `binance_418_halt=true`, `blocked_at_utc`, dan `blocked_until_utc` jika header `Retry-After` valid; `blocked_until_utc` dihitung dari waktu UTC host yang tersinkronisasi saat respons HTTP 418 diterima ditambah nilai `Retry-After`.
- `Retry-After` dari HTTP 418 menunjukkan perkiraan waktu sampai pemblokiran Binance berakhir; penanda penghentian lokal tetap aktif setelah waktu tersebut dan hanya boleh dibersihkan secara manual setelah pemeriksaan pengelola.
- Penanda tersebut harus tetap ada setelah komputer dimulai ulang.
- Pengelola harus memeriksa waktu pemblokiran dan memastikan layanan telah dapat digunakan sebelum menghapus penanda.
- Program tidak boleh mengirim pengambilan baru selama penanda penghentian masih ada.
- Setelah masa tunggu HTTP 429 berakhir, `next_fetch_not_before_utc` dikembalikan menjadi `null` dan disimpan sebelum permintaan Binance pertama berikutnya.
- Status HTTP selain 2xx, 429, dan 418 (misalnya 403 pembatasan WAF, 408, atau 5xx) diperlakukan sebagai kegagalan pengambilan: putaran dibatalkan, alasan tersamarkan dicatat, dan tidak ada pengulangan otomatis.

**Sumber kebenaran:**

Binance mendefinisikan HTTP 429 sebagai pelanggaran batas pengambilan dan HTTP 418 sebagai pemblokiran alamat IP setelah pelanggaran berulang. Durasi pemblokiran dapat dibaca dari header `Retry-After`. Informasi penggunaan beban tersedia melalui header berpola `X-MBX-USED-WEIGHT-(intervalNum)(intervalLetter)`, misalnya `X-MBX-USED-WEIGHT-1M`.

**Keputusan penting:** HTTP 418 tidak dipulihkan secara otomatis. Pemulihan dilakukan oleh pengelola setelah waktu `Retry-After` (jika tersedia) telah lewat, penyebabnya diperiksa, dan penanda pada `state.json` dibersihkan secara manual. Kebijakan penghentian lokal ini tidak berarti Binance menerapkan pemblokiran permanen.

## **US-011: Membatasi Waktu Tunggu Setiap Permintaan**

**Description:** Sebagai pengelola, saya ingin setiap permintaan memiliki batas waktu tunggu agar program tidak terhenti tanpa kepastian.

**Acceptance Criteria:**

- Semua permintaan Binance menggunakan batas waktu 15 detik.
- Semua permintaan Telegram menggunakan batas waktu 15 detik.
- Nilai 15 detik dapat diubah melalui `settings.json`.
- Kegagalan pengambilan Binance membatalkan putaran tanpa pengambilan ulang otomatis.
- Kegagalan pengiriman Telegram mengikuti aturan US-009.
- Waktu tunggu harus diterapkan pada koneksi dan penerimaan jawaban.
- Program tidak boleh menyebut 15 detik sebagai jaminan batas waktu total penyelesaian seluruh permintaan.
- Kegagalan atau pembatalan satu putaran pada mode rutin dicatat dan tidak menghentikan proses; program menunggu batas jam UTC berikutnya. Proses hanya berakhir untuk HTTP 418 (kode 78), kesalahan internal yang tidak dapat dipulihkan (kode 1), atau penghentian bersih (kode 0).

**Sumber kebenaran:**

Dokumentasi Requests menjelaskan bahwa batas waktu berhubungan dengan menunggu jawaban atau tidak adanya data yang diterima, bukan batas total waktu seluruh proses pengiriman.

## **US-012: Menjalankan Pemeriksaan Sesuai Jadwal**

**Description:** Sebagai pengelola, saya ingin program berjalan setiap pergantian jam UTC tanpa menjalankan pemeriksaan secara bersamaan.

**Acceptance Criteria:**

- Program mengikuti jadwal setiap jam UTC.
- Program tidak menghitung jadwal hanya berdasarkan waktu lokal komputer.
- Program menggunakan penghitung waktu yang tidak bergerak mundur akibat perubahan jam komputer.
- Setelah menunggu, program memeriksa kembali waktu resmi Binance sebelum memulai pemeriksaan.
- Program tidak mengejar pemeriksaan yang terlewat ketika komputer mati.
- Program hanya menjalankan satu pemeriksaan pada satu waktu.
- Kedua mode (`--once` dan rutin) harus mengambil kunci proses lintas-proses non-blocking sebelum bekerja. Gunakan fasilitas standar Python yang sesuai dengan OS; jika kunci sedang dipegang proses lain, proses baru tidak menjalankan pemeriksaan.
- Berkas kunci runtime tidak berisi rahasia dan dikecualikan dari version control.
- Kunci diambil dengan `fcntl.flock(LOCK_EX | LOCK_NB)` pada POSIX dan `msvcrt.locking(LK_NBLCK, 1)` pada Windows, dipegang selama proses hidup, dan dilepas otomatis saat proses berakhir. Jika kunci sedang dipegang, proses baru keluar dengan kode 1 tanpa menjalankan pemeriksaan.
- Penjadwalan internal program menjadi satu-satunya pengatur jadwal setiap jam.
- Tidak boleh sekaligus menggunakan penjadwalan internal dan penjadwalan berulang sistem operasi.
- Jika program dijalankan menggunakan Penjadwal Tugas Windows, gunakan `MultipleInstancesPolicy = IgnoreNew`.
- Di Ubuntu, gunakan satu layanan systemd untuk program tersebut.
- Pengelola tidak boleh menjalankan perintah pemeriksaan manual selama layanan rutin masih aktif.

**Sumber kebenaran:**

Python menyediakan penghitung waktu yang tidak terpengaruh perubahan jam sistem. Windows menyediakan pilihan `IgnoreNew` agar tugas yang sama tidak menjalankan proses tambahan ketika proses sebelumnya masih aktif.

## **US-013: Mendukung Dua Cara Menjalankan Program**

**Description:** Sebagai pengelola, saya ingin menggunakan program yang sama untuk pengujian maupun pemantauan rutin.

**Acceptance Criteria:**

- `python main.py --once` melakukan satu pemeriksaan segera lalu berhenti. Jika masih ada waktu tunggu HTTP 429 yang tersimpan, mode ini menunggu sampai batas minimum tersebut berakhir sebelum melakukan satu pemeriksaan.
- `python main.py` menjalankan pemantauan rutin.
- Kedua cara menggunakan proses pengambilan, penyaringan, pengurutan, dan pengiriman yang sama.
- Pengaturan yang digunakan berasal dari berkas yang sama.
- Hanya satu mekanisme penjadwalan yang aktif pada satu pemasangan.
- Untuk pengujian manual di komputer produksi, layanan rutin harus dihentikan terlebih dahulu.
- Cara sekali jalan tidak boleh otomatis mengirim laporan pengganti untuk jadwal yang terlewat.
- `--once` keluar dengan kode 0 hanya jika pengiriman Telegram terkonfirmasi; pemeriksaan yang dibatalkan, pengiriman yang gagal, atau hasil belum terkonfirmasi keluar dengan kode 1. Argumen lain selain `--once` ditolak dengan kode 2.

**Sumber kebenaran:** ketentuan fungsi program. Pelaksanaan pengelolaan jadwal Windows dan Ubuntu mengikuti dokumentasi masing-masing sistem operasi.

## **US-014: Menjalankan Kembali Setelah Komputer Dimulai Ulang**

**Description:** Sebagai pengelola, saya ingin program kembali aktif setelah komputer dimulai ulang tanpa memerlukan tindakan manual.

**Acceptance Criteria:**

- Windows menggunakan satu tugas Penjadwal Tugas yang berjalan ketika komputer mulai aktif.
- Tugas menggunakan `IgnoreNew`.
- Tugas menetapkan `ExecutionTimeLimit` = `PT0S` karena nilai bawaan Penjadwal Tugas menghentikan tugas setelah 72 jam, serta menetapkan `DisallowStartIfOnBatteries` dan `StopIfGoingOnBatteries` menjadi `false`.
- Tugas hanya menjalankan program rutin, bukan menjalankan jadwal pemeriksaan per jam secara terpisah.
- Ubuntu menggunakan satu layanan systemd.
- systemd menggunakan `Restart=on-failure`.
- systemd menggunakan waktu jeda `RestartSec=300` dan tidak mengulang otomatis untuk kode keluar 2 atau 78.
- systemd menggunakan `RestartPreventExitStatus=2 78` agar konfigurasi/state tidak sah dan penghentian lokal HTTP 418 tidak diputar ulang otomatis.
- systemd memiliki pembatasan jumlah pengulangan saat program gagal terus-menerus.
- Program memeriksa penanda pemblokiran yang tersimpan sebelum mengakses Binance.
- Jika penanda HTTP 418 masih ada, program langsung berhenti tanpa melakukan pengambilan data.
- Setelah komputer dimulai ulang, jadwal pertama mengikuti pergantian jam UTC berikutnya; jika jaringan belum siap, sinkronisasi waktu awal diulang sesuai US-001.
- Akun layanan harus dapat menulis di folder program karena `state.json` ditulis secara atomik dengan berkas sementara dan penggantian berkas, serta `.instance.lock` dan `logs/` dibuat di sana.
- Pemeriksaan yang sudah terlewat tidak dikirim sebagai laporan susulan.

**Sumber kebenaran:**

systemd menyediakan `Restart=on-failure`, `RestartSec`, dan `RestartPreventExitStatus` untuk mengatur kapan layanan dimulai ulang. systemd juga menyediakan pembatasan jumlah pengaktifan layanan.
Windows menyediakan pemicu saat komputer dimulai dan pengaturan perilaku proses yang sama.
**Catatan Windows:** Penjadwal Tugas tidak menyediakan pengecualian pengulangan berdasarkan kode keluar seperti pengaturan systemd di atas. Karena itu, pengulangan otomatis ketika tugas gagal tidak diaktifkan. Program tetap dapat otomatis aktif setelah komputer dimulai ulang, sementara kegagalan selama pemakaian ditangani dengan prosedur pengelola.

## **US-015: Menyimpan Catatan Kegiatan**

**Description:** Sebagai pengelola, saya ingin setiap aktivitas dan kegagalan dicatat agar proses dapat diperiksa tanpa memenuhi ruang penyimpanan.

**Acceptance Criteria:**

- Catatan disimpan dalam berkas.
- Catatan menggunakan waktu UTC.
- Berkas aktif berganti setiap tengah malam UTC.
- Maksimal enam berkas arsip dipertahankan.
- Jumlah keseluruhan tidak melebihi tujuh berkas.
- Informasi awal pemeriksaan dicatat.
- Informasi akhir pemeriksaan dicatat.
- Jumlah pasangan yang diperiksa dicatat.
- Jumlah pasangan yang lolos penyaringan dicatat.
- Sepuluh hasil peringkat dicatat.
- Keberhasilan dan kegagalan pengiriman dicatat.
- Alasan pemeriksaan dibatalkan dicatat.
- Waktu pengambilan informasi Binance dicatat.
- Kesalahan yang terjadi dicatat.
- Kunci Telegram dan informasi rahasia lainnya tidak boleh muncul dalam catatan.
- Alamat pengiriman Telegram harus disamarkan apabila memuat kunci rahasia.
- Pesan kesalahan dari pustaka tambahan harus diperiksa sebelum dicatat.
- Setiap penangan catatan, termasuk keluaran layar, dipasangi penyaring yang menyamarkan kunci pengirim, pola `bot<angka>:<kunci>`, dan seluruh `telegram_chat_id` kecuali empat karakter terakhir.
- Pencatat `urllib3` dan `requests` tidak boleh mengeluarkan tingkat DEBUG, karena tingkat tersebut dapat memuat alamat permintaan beserta kunci.

**Sumber kebenaran:**

Python menyediakan `TimedRotatingFileHandler`, penggantian catatan berdasarkan tengah malam, pengaturan waktu UTC, dan jumlah berkas arsip melalui `backupCount`.

## **US-016: Melindungi Kunci Rahasia Telegram**

**Description:** Sebagai pengelola, saya ingin kunci pengirim dan alamat tujuan Telegram disimpan secara terpisah agar tidak ikut terbuka ketika program dibagikan.

**Acceptance Criteria:**

- `secrets.json` menyimpan `telegram_bot_token` dan `telegram_chat_id`.
- `secrets.json` dibuat lokal dari `secrets.example.json` dan tidak boleh dimasukkan dalam berkas program yang dibagikan.
- `secrets.json` tidak boleh dikirim ke tempat penyimpanan kode bersama.
- Ubuntu menggunakan izin berkas `600`.
- Windows membatasi hak berkas sehingga hanya akun yang menjalankan program (hak baca) dan Administrators (kendali penuh) yang dapat mengaksesnya, misalnya dengan `icacls`.
- Akun yang menjalankan program harus memiliki hak membaca berkas rahasia.
- Kunci tidak boleh ditampilkan melalui layar perintah teks.
- Kunci tidak boleh ditulis di catatan.
- Kunci tidak boleh ikut ditampilkan dalam pesan kesalahan.
- Jika kunci diketahui pihak lain, pemilik harus menggantinya.
- Program harus tetap dapat berjalan dengan kunci baru tanpa mengubah isi `main.py`.

**Sumber kebenaran:**

OWASP menganjurkan pembatasan akses, prinsip hak minimum, pergantian kunci yang diketahui bocor, dan pelarangan pencatatan kunci rahasia dalam teks biasa.

# **3. Functional Requirements**

Seluruh persyaratan fungsi berikut wajib dipenuhi. Tidak ada persyaratan opsional dalam daftar ini.

| ID    | Persyaratan Fungsi                                           | Hasil yang Diharapkan                                          |
| ----- | ------------------------------------------------------------ | -------------------------------------------------------------- |
| FR-01 | Mengambil waktu resmi Binance.                               | Waktu resmi tersedia sebelum pemeriksaan.                      |
| FR-02 | Mengambil daftar kontrak terbaru.                            | Daftar kontrak tersedia setiap putaran.                        |
| FR-03 | Mengambil seluruh ringkasan pasar.                           | Satu pengambilan untuk semua pasangan.                         |
| FR-04 | Mempertahankan beban normal 42 poin.                         | 1 + 1 + 40.                                                    |
| FR-05 | Menyaring jenis kontrak.                                     | Hanya `PERPETUAL`.                                             |
| FR-06 | Menyaring status kontrak.                                    | Hanya `TRADING`.                                               |
| FR-07 | Menyaring mata uang penilaian.                               | Hanya `USDT`.                                                  |
| FR-08 | Menyaring mata uang jaminan.                                 | Hanya `USDT`.                                                  |
| FR-09 | Mengecualikan mata uang dasar.                               | Berdasarkan `excluded_assets`.                                 |
| FR-10 | Memeriksa nilai transaksi.                                   | Minimal 20 juta USDT, termasuk nilai tepat 20 juta.            |
| FR-11 | Memeriksa harga terakhir.                                    | Lebih besar dari nol.                                          |
| FR-12 | Memeriksa perubahan harga.                                   | Harus dapat dibaca sebagai angka.                              |
| FR-13 | Memeriksa waktu ringkasan pasangan kandidat.                 | Tidak lebih dari lima menit dari estimasi waktu Binance, dengan toleransi 1 detik ke depan. |
| FR-14 | Memeriksa kelengkapan data.                                  | Data wajib tersedia dan layak digunakan.                       |
| FR-15 | Memastikan sepuluh pasangan berbeda.                         | Tidak ada pasangan berulang.                                   |
| FR-16 | Menyusun peringkat terkuat.                                  | Lima perubahan tertinggi.                                      |
| FR-17 | Menyusun peringkat terlemah.                                 | Lima perubahan terendah.                                       |
| FR-18 | Mengurutkan nilai yang sama.                                 | Berdasarkan nama pasangan secara alfabetis.                    |
| FR-19 | Menampilkan hasil.                                           | Nama, perubahan, harga, dan nilai transaksi.                   |
| FR-20 | Memformat laporan.                                           | Mengikuti format tetap dan maksimal 4.096 karakter.            |
| FR-21 | Mengirim laporan Telegram.                                   | Satu pesan untuk setiap pemeriksaan berhasil.                  |
| FR-22 | Memeriksa jawaban Telegram.                                  | Hasil berhasil hanya jika Telegram mengonfirmasi keberhasilan. |
| FR-23 | Mengulang pengiriman yang aman.                              | Maksimal tiga kali pengulangan.                                |
| FR-24 | Menangani batas Telegram.                                    | Menghormati `retry_after`.                                     |
| FR-25 | Menangani hasil pengiriman tidak pasti.                      | Tidak mengirim ulang otomatis.                                 |
| FR-26 | Menangani pembatasan Binance.                                | Berhenti ketika menerima HTTP 429.                             |
| FR-27 | Menangani pemblokiran Binance.                               | Berhenti ketika menerima HTTP 418.                             |
| FR-28 | Menyimpan penanda pemblokiran dan waktu pemulihan.            | Status HTTP 418 dan `Retry-After` (jika ada) tetap tersimpan. |
| FR-29 | Membatasi waktu tunggu permintaan.                           | 15 detik sesuai ketentuan pustaka.                             |
| FR-30 | Menjalankan jadwal rutin.                                    | Setiap pergantian jam UTC.                                     |
| FR-31 | Mencegah laporan susulan.                                    | Jadwal yang terlewat dilewati.                                 |
| FR-32 | Mencegah proses ganda.                                       | `.instance.lock` membatasi satu proses lintas mode dan OS.     |
| FR-33 | Menyediakan dua cara menjalankan program.                    | Sekali jalan dan rutin.                                        |
| FR-34 | Menjalankan kembali setelah komputer dimulai ulang.          | Otomatis melalui fasilitas bawaan OS.                          |
| FR-35 | Menyimpan catatan.                                           | Maksimal tujuh berkas.                                         |
| FR-36 | Menjaga kunci rahasia.                                       | Tidak tercantum dalam program dan catatan.                     |
| FR-37 | Mendukung dua sistem operasi.                                | Windows dan Ubuntu.                                            |
| FR-38 | Menggunakan alamat berkas lintas sistem operasi.             | Menggunakan fasilitas berkas bawaan Python.                    |
| FR-39 | Menggunakan satu pustaka tambahan untuk komunikasi internet. | Pustaka yang sama untuk Binance dan Telegram.                  |
| FR-40 | Memastikan versi bahan pendukung.                            | Setiap versi ditetapkan dan diuji sebelum pemasangan.          |
| FR-41 | Menggunakan estimasi waktu Binance berbasis `time.monotonic()`. | Jadwal dan kebaruan tidak memakai jam komputer.               |
| FR-42 | Tidak menghentikan layanan rutin karena satu putaran gagal.  | Putaran dibatalkan, proses menunggu batas jam berikutnya.     |
| FR-43 | Mengulang sinkronisasi waktu awal.                           | Setiap 60 detik sampai berhasil (selain HTTP 429/418).        |
| FR-44 | Membatasi waktu tunggu pengulangan Telegram.                 | Tidak melewati batas jam UTC berikutnya.                      |
| FR-45 | Menyamarkan rahasia pada seluruh penangan catatan.           | Kunci dan pola `bot<angka>:<kunci>` tidak muncul.             |
| FR-46 | Menetapkan versi Python minimum.                             | Python 3.10 atau lebih baru.                                  |

**Acuan:** persyaratan pengambilan dan penyaringan mengikuti dokumentasi Binance; pengiriman mengikuti Telegram; pengaturan waktu, angka, dan catatan mengikuti Python; pengamanan kunci mengikuti OWASP; dan pengaktifan otomatis mengikuti dokumentasi Windows serta systemd.

# **4. Project Structure**

Susunan berkas dipertahankan sederhana.

```
binance-market-monitor/
│
├── main.py
├── settings.json
├── secrets.example.json
├── state.example.json
├── requirements.txt
├── .gitignore
├── README.md
├── .instance.lock       (dibuat saat runtime; tidak dibagikan)
│
├── deploy/
│   ├── binance-market-monitor.service
│   └── binance-market-monitor-task.xml
│
├── logs/                (dibuat saat runtime; tidak dibagikan)
│
└── tests/
    └── test_main.py
```

Pada pemasangan lokal, pengelola menyalin `secrets.example.json` menjadi `secrets.json` dan `state.example.json` menjadi `state.json`. Kedua berkas runtime tersebut, folder `logs/`, dan `.instance.lock` tidak boleh masuk ke arsip distribusi atau version control. Akun yang menjalankan program wajib dapat menulis di folder program, bukan hanya pada `state.json`, karena penulisan atomik membuat berkas sementara di folder yang sama dan `.instance.lock` serta `logs/` dibuat di sana.

| Berkas             | Fungsi                                                                      | Ketentuan                                      |
| ------------------ | --------------------------------------------------------------------------- | ---------------------------------------------- |
| `main.py`          | Seluruh proses pemeriksaan, penyaringan, peringkat, pengiriman, dan jadwal. | Satu program utama.                            |
| `settings.json`    | Menyimpan pengaturan program.                                               | Tidak menyimpan kunci rahasia.                 |
| `secrets.example.json` | Contoh struktur kunci Telegram dan tujuan pengiriman.                  | Hanya placeholder; aman dibagikan.             |
| `state.example.json` | Contoh struktur keadaan pembatasan Binance.                              | Nilai awal saja; aman dibagikan.                |
| `secrets.json`     | Berkas rahasia runtime hasil salinan contoh.                              | Dibuat lokal; diabaikan oleh version control.  |
| `state.json`       | Menyimpan keadaan HTTP 429/418 lintas restart.                             | Dibuat lokal; tidak menyimpan data pasar.       |
| `.instance.lock`   | Mencegah proses kedua berjalan bersamaan.                                  | Dibuat saat runtime; tidak menyimpan rahasia.  |
| `requirements.txt` | Daftar bahan tambahan yang diperlukan.                                      | Versi harus ditentukan secara tepat.           |
| `.gitignore`       | Mencegah berkas rahasia dan hasil pengoperasian ikut dibagikan.             | Wajib mencantumkan berkas rahasia dan catatan. |
| `README.md`        | Panduan pemasangan, pemulihan HTTP 418, dan daftar periksa rilis.            | Aman dibagikan; tidak memuat rahasia.          |
| `deploy/`          | Definisi layanan systemd dan tugas Windows.                                  | Hanya contoh dengan jalur yang diganti pengelola. |
| `logs/`            | Penyimpanan catatan kegiatan.                                               | Maksimal tujuh berkas.                         |
| `tests/`           | Pengujian fungsi utama.                                                     | Menggunakan fasilitas pengujian bawaan Python. |

### **Mengapa diperlukan `state.json`?**

PRD awal belum memiliki penyimpanan keadaan pemblokiran.

Tanpa berkas tersebut, terjadi masalah:

1. Program menerima HTTP 418.
2. Program berhenti.
3. Komputer dimulai ulang.
4. Penjadwal otomatis menjalankan kembali program.
5. Program kembali menghubungi Binance meskipun pemblokiran mungkin masih berlangsung.

`state.json` mencegah kejadian tersebut.

Informasi yang disimpan cukup:

| Informasi                            | Kegunaan                                                               |
| ------------------------------------ | ---------------------------------------------------------------------- |
| Status penghentian HTTP 418          | Mencegah program mengakses Binance sebelum pemulihan manual.           |
| Waktu minimum pengambilan berikutnya | Menghormati `Retry-After` HTTP 429 lintas restart.                      |
| Waktu pemblokiran mulai               | Membantu pengelola meninjau kejadian HTTP 418.                          |
| Perkiraan akhir pemblokiran           | Menyimpan `Retry-After` HTTP 418 jika header valid.                     |
| Catatan pemulihan manual              | Mencatat tindakan pemulihan yang disetujui pengelola.                   |

Tidak perlu menyimpan daftar harga, riwayat transaksi, atau data pasar di dalam berkas ini.

Struktur awal `state.example.json`:

```json
{
  "binance_418_halt": false,
  "next_fetch_not_before_utc": null,
  "blocked_at_utc": null,
  "blocked_until_utc": null,
  "manual_recovery_note": ""
}
```

Penulisan perubahan keadaan harus dilakukan secara atomik menggunakan berkas sementara dan penggantian berkas, agar proses yang terhenti saat penyimpanan tidak meninggalkan JSON parsial. Jika `state.json` hilang, tidak terbaca, atau tidak sah, program berhenti sebelum menghubungi Binance; program tidak boleh membuat ulang state secara diam-diam.

# **5. Configuration Reference**

## **5.1. `settings.json`**

| Pengaturan                | Nilai Awal     | Keterangan                                                |
| ------------------------- | -------------- | --------------------------------------------------------- |
| `check_interval_minutes`  | `60`           | Pemeriksaan setiap jam UTC.                               |
| `time_reference`          | `"utc"`        | Acuan waktu tetap.                                        |
| `min_quote_volume_usdt`   | `20000000`     | Nilai transaksi minimum.                                  |
| `request_timeout_seconds` | `15`           | Batas waktu tunggu permintaan.                            |
| `max_retries`             | `3`            | Maksimal pengulangan Telegram setelah pengiriman pertama. |
| `retry_delays_seconds`    | `[5, 10, 20]`  | Jeda pengulangan Telegram.                                |
| `max_data_age_minutes`    | `5`            | Batas pemeriksaan waktu ringkasan pasar.                  |
| `log_retention_files`     | `7`            | Satu berkas aktif dan enam arsip.                         |
| `excluded_assets`         | Daftar pemilik | Daftar mata uang dasar yang dikecualikan.                 |

**Ketentuan:**

- `top_n` dan `bottom_n` ditetapkan masing-masing lima dan tidak perlu diubah melalui pengaturan.
- Nilai berikut adalah konstanta kode, bukan pengaturan: jumlah minimal pasangan 10, batas pesan Telegram 4.096 karakter, toleransi waktu ke depan 1.000 ms, dan jeda ulang sinkronisasi awal 60 detik.
- Syarat `excluded_assets` tidak kosong berlaku untuk mode rutin dan `--once`. Berkas `settings.json` bawaan berisi daftar kosong, sehingga program sengaja menolak berjalan (kode 2) sampai pemilik mengisinya.
- Acuan waktu selalu UTC dan tidak boleh diganti menjadi zona waktu lokal.
- Jadwal pemeriksaan awal tetap 60 menit.
- Nilai batas dapat diubah hanya apabila hasil pengujian ulang menunjukkan bahwa perubahan tersebut memang diperlukan.
- `log_retention_files` harus berupa bilangan bulat dari 1 sampai 7.
- `max_retries` harus berupa bilangan bulat dari 0 sampai 3 dan jumlah elemen `retry_delays_seconds` harus sekurang-kurangnya sama dengan `max_retries`.
- Berkas pengaturan yang kosong, tidak lengkap, atau memiliki nilai yang tidak sah menyebabkan program tidak dijalankan.

## **5.2. `secrets.json`**

| Kunci                | Keterangan                 |
| -------------------- | -------------------------- |
| `telegram_bot_token` | Kunci pengirim Telegram.   |
| `telegram_chat_id`   | Tujuan pengiriman laporan. |

Kedua nilai harus tersedia sebelum program mulai menjalankan pemeriksaan. Berkas runtime `secrets.json` dibuat dengan menyalin `secrets.example.json`; placeholder wajib diganti dan ditolak oleh validator.

## **5.3. Aturan daftar pengecualian**

`excluded_assets` harus ditinjau berdasarkan daftar kontrak Binance yang tersedia saat pemasangan.

Ketentuannya:

- Pemilik harus mengidentifikasi mata uang stabil yang masuk dalam daftar kontrak USDT perpetual aktif.
- Mata uang tersebut dicatat dalam daftar pengecualian.
- Daftar harus ditinjau sebelum penggunaan pertama.
- Daftar diperbarui ketika ada mata uang stabil baru yang relevan.
- Pengembang tidak boleh menganggap daftar kosong berarti semua kontrak sudah sesuai.

Tidak ada daftar universal yang ditetapkan Binance khusus untuk kebutuhan penyaringan ini. Oleh sebab itu, daftar merupakan keputusan pemilik program, dengan daftar kontrak resmi Binance sebagai sumber pemeriksaan.

**Keputusan minimum:** pemasangan produksi tidak boleh dilanjutkan sebelum pemilik menyetujui daftar pengecualian yang tidak kosong.

# **6. Design Considerations**

### **A. Tanpa Tampilan Tambahan**

Program hanya menyediakan layar perintah teks.

Tidak perlu membuat tampilan web, menu interaktif, atau layanan tambahan.

### **B. Satu Program Utama**

Semua proses tetap berada di `main.py`, dengan fungsi yang dipisahkan berdasarkan pekerjaannya agar mudah diperiksa.

Pemisahan fungsi yang disarankan:

| Fungsi             | Pekerjaan                                       |
| ------------------ | ----------------------------------------------- |
| Mengambil waktu    | Meminta waktu resmi Binance.                    |
| Mengambil kontrak  | Mendapatkan daftar pasangan aktif.              |
| Mengambil pasar    | Mengambil seluruh ringkasan 24 jam.             |
| Memeriksa data     | Memeriksa kelengkapan, kebaruan, dan kelayakan. |
| Menyaring kontrak  | Menerapkan semua persyaratan penyaringan.       |
| Menyusun peringkat | Memilih lima terkuat dan lima terlemah.         |
| Membuat laporan    | Menyusun pesan Telegram.                        |
| Mengirim laporan   | Mengirim pesan dan membaca jawaban Telegram.    |
| Menyimpan catatan  | Mencatat proses dan kesalahan.                  |
| Mengatur jadwal    | Menunggu pemeriksaan berikutnya.                |

Tidak diperlukan pembagian menjadi banyak program atau pemasangan penyimpanan data khusus.

### **C. Tanpa Penyimpanan Data Khusus**

Seluruh data pasar hanya disimpan sementara selama satu putaran pemeriksaan.

Setelah laporan selesai, data tersebut tidak perlu disimpan.

Berkas yang dipertahankan hanya pengaturan, kunci rahasia, keadaan pengoperasian, dan catatan kegiatan.

### **D. Kompatibilitas Windows dan Ubuntu**

Program utama harus tetap sama pada kedua sistem operasi.

Ketentuannya:

- Menggunakan cara pengelolaan alamat berkas yang sesuai dengan kedua sistem operasi.
- Tidak menggunakan alamat berkas yang hanya berlaku pada satu sistem operasi.
- Tidak bergantung pada nama pengguna tertentu.
- Tidak bergantung pada zona waktu komputer.
- Pengaturan pengaktifan otomatis disesuaikan dengan fasilitas bawaan masing-masing sistem operasi.
- Bahan pendukung yang digunakan harus tersedia dan telah diuji pada kedua sistem operasi.

### **E. Pengujian Fungsi**

Gunakan fasilitas pengujian bawaan Python agar tidak menambah bahan pendukung yang tidak diperlukan.

Pengujian wajib mencakup:

- Pembacaan pengaturan.
- Pemeriksaan data pasar.
- Perhitungan nilai transaksi.
- Pengurutan peringkat.
- Pembentukan laporan.
- Penanganan pembatasan Binance.
- Penanganan hasil pengiriman Telegram yang tidak pasti.
- Pemeriksaan berkas rahasia.

### **F. Perilaku Putaran Gagal dan Penghentian Proses**

Kegagalan satu putaran tidak boleh mengakhiri layanan rutin. Jika proses berakhir setiap kali satu putaran dibatalkan, pembatasan pengaktifan systemd (`StartLimitBurst=3`) akan menghentikan layanan secara permanen, dan Windows tidak memiliki pengulangan otomatis.

| Kejadian | Mode rutin | Mode `--once` |
| -------- | ---------- | ------------- |
| Putaran dibatalkan (data tidak sah, Binance gagal, HTTP 429) | Dicatat; menunggu batas jam UTC berikutnya. | Kode 1. |
| Pengiriman Telegram gagal atau belum terkonfirmasi | Dicatat; menunggu batas jam berikutnya; tidak dikirim ulang. | Kode 1. |
| Pengiriman Telegram terkonfirmasi | Menunggu batas jam berikutnya. | Kode 0. |
| HTTP 418 | Penanda disimpan; kode 78. | Kode 78. |
| Pengaturan, rahasia, atau state tidak sah | Kode 2 sebelum menghubungi Binance. | Kode 2. |
| Kunci proses sedang dipegang proses lain | Kode 1. | Kode 1. |
| Kesalahan internal tak terduga | Dicatat dengan penyamaran; kode 1. | Kode 1. |
| SIGINT atau SIGTERM | Penghentian bersih; kode 0. | Kode 0. |

# **7. Technical Considerations**

Bagian ini menjadi panduan implementasi bagi pengembang. Nama layanan dan alamat pengambilan dipertahankan agar tidak terjadi salah pemahaman ketika program dibangun.

## **7.1. Binance**

| Kebutuhan       | Alamat Pengambilan                              | Penggunaan                       | Beban |
| --------------- | ----------------------------------------------- | -------------------------------- | ----- |
| Waktu resmi     | `https://fapi.binance.com/fapi/v1/time`         | Acuan waktu                      | 1     |
| Daftar kontrak  | `https://fapi.binance.com/fapi/v1/exchangeInfo` | Penyaringan kontrak              | 1     |
| Ringkasan pasar | `https://fapi.binance.com/fapi/v1/ticker/24hr`  | Perubahan harga seluruh pasangan | 40    |

Ketentuan:

- Tidak membutuhkan kunci akun Binance.
- Tidak menggunakan alamat pengambilan lain untuk mengambil harga setiap pasangan.
- Tidak melakukan pengambilan ulang otomatis apabila pengambilan Binance gagal.
- Membaca informasi penggunaan beban dari jawaban Binance jika tersedia.
- Semua permintaan menggunakan batas waktu tunggu yang telah ditetapkan.
- Seluruh informasi wajib berasal dari jawaban resmi Binance pada putaran yang sama.

**Sumber kebenaran:** dokumentasi resmi Binance Futures.

## **7.2. Ketelitian Angka**

Gunakan fasilitas penghitungan desimal Python untuk:

- Harga terakhir.
- Persentase perubahan.
- Nilai transaksi 24 jam.
- Perbandingan terhadap batas 20 juta USDT.
- Pengurutan peringkat.

Jangan mengubah angka menjadi angka pecahan biasa sebelum pengurutan.

Gunakan `tickSize` dari `PRICE_FILTER` untuk menentukan jumlah angka desimal ketika harga ditampilkan.

Binance secara eksplisit membedakan `pricePrecision` dan `tickSize`; `pricePrecision` tidak boleh dipakai sebagai pengganti ukuran perubahan harga.

Aturan tampilan:

- Skala harga = `max(0, -eksponen)` dari `tickSize` yang dinormalisasi dengan `Decimal.normalize()`. Contoh: `0.00100000` menjadi `0.001` (3 desimal); `10.00000000` menjadi `1E+1` (0 desimal).
- Pembulatan tampilan memakai `ROUND_HALF_UP`. Persentase memakai satu desimal dengan tanda eksplisit; hasil yang menjadi nol ditampilkan `0.0%` tanpa tanda.
- Nilai transaksi memakai `f"{nilai:,.2f}"` pada `Decimal` yang sudah dibulatkan: koma sebagai pemisah ribuan dan titik sebagai desimal, tidak bergantung pada locale.

## **7.3. Telegram**

Alamat pengiriman:

`POST https://api.telegram.org/bot<TOKEN>/sendMessage`

Ketentuan:

- Menggunakan pengiriman pesan biasa tanpa gambar atau berkas.
- Menggunakan satu tujuan Telegram yang telah ditentukan.
- Tidak mengirim pesan apabila laporan belum selesai diperiksa.
- Menggunakan batas 4.096 karakter.
- Membaca jawaban Telegram setelah pengiriman.
- Menghormati `retry_after`.
- Menyamarkan kunci pengirim dari semua catatan.

Telegram mendokumentasikan `sendMessage`, jawaban keberhasilan, dan batas panjang pesan pada Bot API.

### **Template pesan**

Waktu pada baris kedua adalah `serverTime` putaran yang dipotong sampai menit dalam UTC. Contoh berikut menunjukkan susunan pesan. Nilai di dalam tanda kurung siku diganti dengan data dari putaran yang sedang diproses.

```text
LAPORAN PASAR FUTURES BINANCE
01 Desember 2026 | 00:00 UTC

5 TERKUAT
1. [SYMBOL] | [perubahan %] | Harga: [harga] USDT | Volume 24J: [volume] USDT
2. [SYMBOL] | [perubahan %] | Harga: [harga] USDT | Volume 24J: [volume] USDT
3. [SYMBOL] | [perubahan %] | Harga: [harga] USDT | Volume 24J: [volume] USDT
4. [SYMBOL] | [perubahan %] | Harga: [harga] USDT | Volume 24J: [volume] USDT
5. [SYMBOL] | [perubahan %] | Harga: [harga] USDT | Volume 24J: [volume] USDT

5 TERLEMAH
1. [SYMBOL] | [perubahan %] | Harga: [harga] USDT | Volume 24J: [volume] USDT
2. [SYMBOL] | [perubahan %] | Harga: [harga] USDT | Volume 24J: [volume] USDT
3. [SYMBOL] | [perubahan %] | Harga: [harga] USDT | Volume 24J: [volume] USDT
4. [SYMBOL] | [perubahan %] | Harga: [harga] USDT | Volume 24J: [volume] USDT
5. [SYMBOL] | [perubahan %] | Harga: [harga] USDT | Volume 24J: [volume] USDT

Catatan: Peringkat menggambarkan perubahan harga 24 jam, bukan prediksi arah harga berikutnya.
```

Nilai dalam contoh bersifat placeholder, bukan data pasar aktual. Pesan dikirim sebagai teks biasa tanpa `parse_mode`; format harga mengikuti `tickSize` setiap kontrak dan laporan akhir tidak boleh melebihi 4.096 karakter.

## **7.4. Pustaka Komunikasi Internet**

Gunakan satu pustaka tambahan untuk seluruh komunikasi Binance dan Telegram, yaitu Requests. Baseline versi pada dokumen ini adalah `requests==2.34.2`; versi tersebut harus dipasang secara tepat melalui `requirements.txt` dan diuji pada Windows serta Ubuntu sebelum rilis.

Ketentuan:

- Program memerlukan Python 3.10 atau lebih baru karena `requests==2.34.2` menyatakan `Requires-Python >=3.10`; interpreter yang lebih lama ditolak dengan kode keluar 2.
- Tidak memasang pustaka HTTP tambahan.
- Versi pustaka harus ditentukan secara tepat.
- Versi tersebut harus diuji di Windows dan Ubuntu.
- `requirements.txt` tidak boleh mencantumkan versi yang tidak jelas.
- Permintaan harus menggunakan batas waktu tunggu.
- Pesan kesalahan harus diperiksa sebelum dicatat agar kunci Telegram tidak bocor.

Requests menjelaskan penggunaan batas waktu tunggu dan jenis kegagalan permintaan dalam dokumentasi resminya.

## **7.5. Pengelolaan Catatan**

Gunakan fasilitas pencatatan bawaan Python.

Pengaturan:

| Nilai              | Ketentuan      |
| ------------------ | -------------- |
| Penggantian berkas | Tengah malam   |
| Zona waktu         | UTC            |
| Jumlah arsip       | 6              |
| Jumlah total       | 7              |
| Penyimpanan        | Folder `logs/` |

`TimedRotatingFileHandler` menyediakan penggantian berkas berdasarkan waktu, pengaturan UTC, dan pembatasan jumlah arsip.

Setiap penangan catatan dipasangi penyaring penyamaran untuk kunci pengirim, pola `bot<angka>:<kunci>`, dan `telegram_chat_id` (hanya empat karakter terakhir yang tampil). Pencatat `urllib3` dan `requests` ditetapkan minimal `WARNING`.

Untuk memastikan waktu dalam setiap baris catatan juga menggunakan UTC, pengaturan format waktu catatan harus secara eksplisit menggunakan waktu UTC, bukan hanya mengatur waktu penggantian berkas.

## **7.6. Pengamanan Kunci Telegram**

Pengaturan hak akses:

**Ubuntu**

```
chmod 600 secrets.json
```

Berkas harus dimiliki pengguna yang menjalankan program.

**Windows**

Batasi akses berkas sehingga hanya akun yang menjalankan program (hak baca) dan Administrators (kendali penuh) yang memiliki akses. Contoh:

```
icacls secrets.json /inheritance:r /grant:r "AKUN_PENJALAN:R" "BUILTIN\Administrators:F"
```

Jika tugas dijalankan sebagai akun lain, ganti `AKUN_PENJALAN` dengan akun tersebut.

**Ketentuan tambahan:**

- Jangan mengaktifkan pencatatan seluruh isi permintaan internet.
- Jangan menyimpan alamat lengkap pengiriman Telegram ke catatan karena alamat tersebut memuat kunci pengirim.
- Jangan menampilkan isi `secrets.json` dalam pesan kesalahan.
- Pastikan berkas tidak masuk ke salinan program yang dibagikan.
- Jika kunci bocor, lakukan penggantian melalui pengelolaan bot Telegram.

**Acuan:** OWASP Secrets Management Cheat Sheet.

# **8. Windows Deployment**

Windows menggunakan Penjadwal Tugas untuk menjalankan program secara otomatis ketika komputer mulai aktif.

### **Ketentuan pemasangan**

1. Siapkan Python 3.10 atau lebih baru, buat lingkungan virtual, dan pasang bahan pendukung dari `requirements.txt`.
2. Salin program ke satu folder tetap.
3. Isi `settings.json`, termasuk `excluded_assets` yang telah ditinjau pemilik.
4. Salin `secrets.example.json` menjadi `secrets.json` dan isi kunci Telegram yang benar.
5. Salin `state.example.json` menjadi `state.json`. Pastikan akun penjalan dapat membaca dan menulis di folder program (untuk `state.json`, `.instance.lock`, dan `logs/`).
6. Batasi `secrets.json` dengan `icacls` (Bagian 7.6).
7. Uji `python main.py --once`.
8. Daftarkan satu tugas dari `deploy/binance-market-monitor-task.xml` setelah mengganti jalur dan akun, misalnya `schtasks /Create /TN "BinanceMarketMonitor" /XML deploy\binance-market-monitor-task.xml /RU AKUN_PENJALAN /RP`.
9. Jangan membuat pemicu tambahan setiap jam.
10. Jangan mengaktifkan pengulangan otomatis saat tugas gagal karena HTTP 418 harus tetap menghentikan program.
11. Program tetap menggunakan `.instance.lock` lintas-proses; `IgnoreNew` hanya melindungi beberapa instans dari tugas terjadwal yang sama.

### **Contoh definisi tugas**

```xml
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Binance Futures Market Monitor</Description>
  </RegistrationInfo>
  <Triggers>
    <BootTrigger>
      <Enabled>true</Enabled>
      <Delay>PT2M</Delay>
    </BootTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>AKUN_PENJALAN</UserId>
      <LogonType>Password</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>C:\binance-market-monitor\.venv\Scripts\python.exe</Command>
      <Arguments>C:\binance-market-monitor\main.py</Arguments>
      <WorkingDirectory>C:\binance-market-monitor</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
```

**Penjelasan pengaturan:**

| Pengaturan | Fungsi |
| ---------- | ------ |
| `BootTrigger` dengan `Delay` | Menjalankan program ketika komputer mulai; jeda dua menit memberi waktu jaringan, tanpa menggantikan pengulangan sinkronisasi awal program. |
| `MultipleInstancesPolicy=IgnoreNew` | Tidak menjalankan proses tambahan dari tugas yang sama. |
| `ExecutionTimeLimit=PT0S` | Tanpa batas waktu. Nilai bawaan Penjadwal Tugas menghentikan tugas setelah 72 jam sehingga pemantauan berhenti diam-diam. |
| `DisallowStartIfOnBatteries=false` dan `StopIfGoingOnBatteries=false` | Nilai bawaannya `true`; tanpa perubahan ini program tidak mulai atau berhenti pada komputer jinjing yang memakai baterai. |
| Tidak ada `RestartOnFailure` | HTTP 418 dan kegagalan lain ditangani pengelola; pengulangan otomatis tidak boleh melewati penanda penghentian. |
| Tidak ada pemicu waktu | Jadwal per jam dikelola oleh program. |

Penjadwal Tugas menyediakan pemicu saat komputer aktif, pengaturan beberapa proses, serta pilihan menjalankan kembali tugas setelah kegagalan. Untuk kebutuhan ini, pengulangan otomatis saat gagal tidak diaktifkan agar aturan HTTP 418 tetap dipatuhi.

### **Aturan operasional**

- Pemeriksaan setiap jam dikelola oleh program.
- Windows hanya bertugas menjalankan program ketika komputer aktif.
- Jangan menjalankan tugas kedua untuk tujuan pemeriksaan yang sama.
- Jika program berhenti akibat HTTP 418, periksa penanda pemblokiran sebelum mengaktifkannya kembali.
- Jika program gagal akibat masalah selain HTTP 418, pengelola dapat menjalankan kembali tugas setelah penyebabnya diperiksa.

# **9. Ubuntu Deployment**

Ubuntu menggunakan systemd untuk menjalankan program secara otomatis ketika komputer aktif.

### **Ketentuan pemasangan**

1. Pasang Python 3.10 atau lebih baru dan bahan pendukung dengan versi yang telah diuji (`python3 -m venv .venv` lalu `pip install -r requirements.txt`).
2. Siapkan folder program dan akun layanan, misalnya `sudo useradd --system --no-create-home binance-monitor`.
3. Isi `settings.json`, termasuk `excluded_assets` yang telah ditinjau pemilik.
4. Salin `secrets.example.json` menjadi `secrets.json` dan isi kunci Telegram; salin `state.example.json` menjadi `state.json`.
5. Batasi akses `secrets.json` dengan `chmod 600`.
6. Pastikan pengguna layanan dapat membaca dan menulis di folder program (untuk `state.json` atomik, `.instance.lock`, dan `logs/`), misalnya `sudo chown -R binance-monitor:binance-monitor /opt/binance-market-monitor`.
7. Uji `python main.py --once` sebagai pengguna layanan.
8. Salin `deploy/binance-market-monitor.service` ke `/etc/systemd/system/`.
9. Aktifkan layanan ketika komputer dimulai.
10. Jangan membuat penjadwalan kedua menggunakan Cron.

### **Contoh berkas layanan**

Berkas ini disediakan sebagai `deploy/binance-market-monitor.service`.

```
[Unit]
Description=Binance Futures Market Monitor
Wants=network-online.target
After=network-online.target

StartLimitIntervalSec=1800
StartLimitBurst=3

[Service]
Type=simple

User=binance-monitor
Group=binance-monitor

WorkingDirectory=/opt/binance-market-monitor

ExecStart=/opt/binance-market-monitor/.venv/bin/python /opt/binance-market-monitor/main.py

Restart=on-failure
RestartSec=300

RestartPreventExitStatus=2 78

[Install]
WantedBy=multi-user.target
```

**Penjelasan pengaturan:**

| Pengaturan                    | Fungsi                                                      |
| ----------------------------- | ----------------------------------------------------------- |
| `User` dan `Group`            | Menentukan akun yang menjalankan program.                   |
| `WorkingDirectory`            | Menentukan folder kerja program.                            |
| `ExecStart`                   | Menentukan perintah menjalankan program.                    |
| `Restart=on-failure`          | Menjalankan kembali program setelah kegagalan biasa.        |
| `RestartSec=300`              | Memberikan jeda lima menit sebelum menjalankan kembali.     |
| `RestartPreventExitStatus=2 78` | Mencegah restart otomatis untuk konfigurasi/state tidak sah (2) dan penghentian lokal HTTP 418 (78). |
| `StartLimitIntervalSec=1800`  | Membatasi pemeriksaan pengulangan dalam periode 30 menit.   |
| `StartLimitBurst=3`           | Maksimal tiga kali pengaktifan dalam periode tersebut.      |

systemd mendokumentasikan seluruh pengaturan tersebut, termasuk pengecualian kode keluar melalui `RestartPreventExitStatus`.

### **Kode keluar program**

Tetapkan kode berikut:

| Kode | Kondisi                                      | Tindakan                                            |
| ---- | -------------------------------------------- | --------------------------------------------------- |
| 0    | Pemeriksaan sekali jalan berhasil.           | Berhenti normal.                                    |
| 1    | Kegagalan umum yang tidak dapat dilanjutkan. | Dicatat dan dapat dijalankan kembali sesuai aturan. |
| 2    | Pengaturan atau state wajib tidak sah/tidak tersedia. | Harus diperbaiki sebelum dijalankan kembali.        |
| 78   | Binance memberikan HTTP 418.                 | Berhenti dan tidak boleh dimulai kembali otomatis.  |

Kode 78 bernilai sama dengan `EX_CONFIG` pada `sysexits.h`, tetapi di program ini dipakai sebagai penanda khusus penghentian lokal HTTP 418 (kesalahan pengaturan memakai kode 2). Pengecualian pengulangan menggunakan kode yang sama harus sudah diuji sebelum pemasangan.

Kode 1 hanya dipakai untuk kegagalan yang tidak dapat dilanjutkan, misalnya kunci proses sedang dipegang atau kesalahan internal tak terduga. Pembatalan satu putaran pada mode rutin tidak mengakhiri proses (Bagian 6.F); jika tidak, `StartLimitBurst=3` dapat menghentikan layanan secara permanen setelah tiga putaran gagal.

### **Perintah pengaktifan**

```
sudo systemctl daemon-reload

sudo systemctl enable binance-market-monitor

sudo systemctl start binance-market-monitor
```

### **Pemeriksaan layanan**

```
systemctl status binance-market-monitor
```

### **Ketentuan operasional**

- Hanya satu layanan systemd boleh aktif.
- `.instance.lock` juga mencegah dua proses dari jalur pemanggilan berbeda berjalan bersamaan.
- Jangan menjalankan pemeriksaan manual selama layanan rutin aktif.
- Setelah HTTP 418, periksa `state.json`.
- Pastikan waktu pemblokiran berakhir.
- Pastikan penyebab pembatasan telah diperiksa.
- Hapus penanda pemblokiran hanya setelah mendapatkan persetujuan pengelola.
- Jalankan kembali layanan secara manual.

**Catatan:** `network-online.target` membantu menentukan urutan pengaktifan layanan, tetapi tidak membuktikan bahwa Binance atau Telegram sudah dapat diakses melalui internet. Program tetap wajib melakukan pemeriksaan koneksi saat digunakan.

# **10. Testing dan Kriteria Penerimaan**

Seluruh pengujian berikut wajib lulus.

| No. | Pengujian                                         | Hasil yang Wajib Terpenuhi                                            |
| --- | ------------------------------------------------- | --------------------------------------------------------------------- |
| 1   | Pengambilan waktu                                 | Waktu berasal dari Binance.                                           |
| 2   | Pengubahan zona waktu Windows                     | Waktu laporan tetap UTC.                                              |
| 3   | Pengubahan zona waktu Ubuntu                      | Waktu laporan tetap UTC.                                              |
| 4   | Pengambilan daftar kontrak                        | Hanya kontrak yang memenuhi kriteria dipertimbangkan.                 |
| 5   | Pengambilan data pasar                            | Seluruh ringkasan dikembalikan dalam satu pengambilan.                |
| 6   | Penggunaan beban                                  | Tiga pengambilan normal menghasilkan 42 poin beban.                   |
| 7   | Pengambilan data gagal                            | Pemeriksaan dibatalkan tanpa pengulangan Binance.                     |
| 8   | Kontrak tidak aktif                               | Tidak masuk peringkat.                                                |
| 9   | Kontrak bukan perpetual                           | Tidak masuk peringkat.                                                |
| 10  | Pasangan bukan USDT                               | Tidak masuk peringkat.                                                |
| 11  | Mata uang dalam daftar pengecualian               | Tidak masuk peringkat.                                                |
| 12  | Nilai transaksi di bawah 20 juta                  | Tidak masuk peringkat.                                                |
| 13  | Nilai transaksi tepat 20 juta                     | Tetap masuk apabila kriteria lain terpenuhi.                          |
| 14  | Harga kosong atau nol                             | Pasangan dikeluarkan.                                                 |
| 15  | Data perubahan tidak sah                          | Pasangan dikeluarkan.                                                 |
| 16  | Data pasar hilang                                 | Pemeriksaan dibatalkan.                                               |
| 17  | Data pasar terlalu lama                           | Pemeriksaan dibatalkan.                                               |
| 18  | Pasangan kurang dari sepuluh                      | Tidak mengirim laporan.                                               |
| 19  | Peringkat lima teratas                            | Hasil sesuai lima angka tertinggi.                                    |
| 20  | Peringkat lima terbawah                           | Hasil sesuai lima angka terendah.                                     |
| 21  | Nilai perubahan sama                              | Urutan alfabetis diterapkan.                                          |
| 22  | Harga koin kecil                                  | Ketelitian harga tidak dihilangkan oleh pembulatan dua angka penting. |
| 23  | Pengiriman Telegram berhasil                      | Jawaban berhasil diterima dan dicatat.                                |
| 24  | Pengiriman Telegram gagal sebelum terkirim        | Pengulangan mengikuti aturan.                                         |
| 25  | Telegram memberikan `retry_after`                 | Program menunggu sesuai petunjuk.                                     |
| 26  | Hasil pengiriman tidak diketahui                  | Tidak ada pengulangan otomatis.                                       |
| 27  | Kunci Telegram salah                              | Tidak ada pengulangan.                                                |
| 28  | Tujuan Telegram salah                             | Tidak ada pengulangan.                                                |
| 29  | Binance memberikan HTTP 429                       | Tidak ada pengambilan berikutnya pada putaran yang sama.              |
| 30  | Binance memberikan HTTP 418                       | Program berhenti dengan kode 78.                                      |
| 31  | Penanda HTTP 418                                  | Tetap ada setelah komputer dimulai ulang.                             |
| 32  | Pengulangan pengaktifan systemd                   | Tidak terjadi setelah kode keluar 78.                                 |
| 33  | Perhitungan jadwal                                | Mengikuti jam UTC berikutnya.                                         |
| 34  | Komputer dimatikan dan dinyalakan kembali         | Program aktif pada jadwal berikutnya.                                 |
| 35  | Pemeriksaan terlewat                              | Tidak ada laporan susulan.                                            |
| 36  | Program berjalan dua kali melalui tugas yang sama | Tidak menjalankan pemeriksaan kedua.                                  |
| 37  | Catatan harian                                    | Maksimal tujuh berkas.                                                |
| 38  | Kunci rahasia                                     | Tidak ditemukan dalam catatan dan berkas program yang dibagikan.      |
| 39  | Windows                                           | Seluruh pengujian wajib lulus.                                        |
| 40  | Ubuntu                                            | Seluruh pengujian wajib lulus.                                        |
| 41  | `closeTime` sedikit lebih baru dari `serverTime` (≤ 1 detik) | Putaran tidak dibatalkan.                                          |
| 42  | `closeTime` kandidat melewati toleransi masa depan | Pemeriksaan dibatalkan.                                              |
| 43  | Kontrak sepi dengan `closeTime` usang (di luar kandidat) | Putaran tidak dibatalkan.                                     |
| 44  | Putaran dibatalkan pada mode rutin                | Proses tetap berjalan dan menunggu batas jam berikutnya.              |
| 45  | Sinkronisasi waktu awal gagal (jaringan belum siap) | Diulang setiap 60 detik sampai berhasil.                           |
| 46  | `retry_after` melewati batas jam berikutnya       | Tidak diulang; dicatat `retry_window_exceeded`.                       |
| 47  | Pencatat DEBUG `urllib3` dengan alamat Telegram   | Kunci tidak muncul di catatan.                                        |
| 48  | Python 3.10                                       | Seluruh pengujian wajib lulus.                                        |
| 49  | Definisi tugas Windows                            | `IgnoreNew`, `PT0S`, tanpa pengaturan baterai yang membatasi, tanpa `RestartOnFailure`. |
| 50  | Penghentian bersih (SIGTERM/SIGINT)               | Kode 0 dan kunci dilepas.                                             |

### **Bukti pengujian yang wajib disimpan**

Pengembang harus menyediakan bukti:

1. Hasil pengambilan data yang menunjukkan tiga pengambilan normal.
2. Perhitungan total 42 poin beban.
3. Contoh daftar kontrak sebelum dan sesudah penyaringan.
4. Hasil peringkat yang dapat dihitung ulang.
5. Laporan Telegram yang benar-benar berhasil dikirim.
6. Pengujian gangguan koneksi dan pembatasan.
7. Pengujian penghentian setelah HTTP 418.
8. Bukti penanda pemblokiran tetap ada setelah komputer dimulai ulang.
9. Bukti jumlah berkas catatan tidak melebihi tujuh.
10. Bukti program berjalan di Windows dan Ubuntu.
11. Hasil uji langsung `--once` yang mencatat selisih `closeTime` terhadap `serverTime` (terkecil, terbesar, median) dan mengonfirmasi bahwa toleransi 1 detik cukup. Jika data langsung menunjukkan selisih yang tidak sesuai, nilai toleransi atau ruang lingkup pemeriksaan ditinjau ulang sebelum rilis.
12. Bukti tugas Windows tetap berjalan lebih dari 72 jam dan layanan systemd tidak berhenti setelah beberapa putaran dibatalkan.

Data pengujian dapat disimpan sebagai contoh buatan untuk menguji penghitungan dan penyaringan. Jangan menggunakan contoh tersebut sebagai bukti bahwa pengambilan data Binance benar-benar berhasil.

# **11. Success Metrics**

Program dinyatakan berhasil memenuhi tujuan apabila:

| No. | Ukuran Keberhasilan   | Target                                                                                                            |
| --- | --------------------- | ----------------------------------------------------------------------------------------------------------------- |
| 1   | Waktu laporan         | Menggunakan UTC.                                                                                                  |
| 2   | Ketepatan jadwal      | Berjalan setiap pergantian jam UTC.                                                                               |
| 3   | Waktu pengiriman      | Target operasional ≤5 menit setelah jadwal saat layanan normal; waktu tunggu `retry_after` Telegram dan gangguan jaringan/layanan dikecualikan. |
| 4   | Kelengkapan peringkat | Tepat lima kontrak terkuat dan lima terlemah.                                                                     |
| 5   | Ketepatan hasil       | Sesuai perhitungan dari data Binance yang sama.                                                                   |
| 6   | Pengambilan Binance   | Tiga pengambilan normal, 42 poin beban.                                                                           |
| 7   | Pengambilan berulang  | Tidak ada pengambilan per pasangan atau pengulangan otomatis saat Binance gagal.                                  |
| 8   | Laporan ganda         | Tidak ada pengiriman ulang otomatis ketika hasil pengiriman belum diketahui.                                      |
| 9   | HTTP 418              | Program berhenti dan tidak berjalan otomatis kembali selama penanda pemblokiran masih ada.                        |
| 10  | Catatan kegiatan      | Maksimal tujuh berkas.                                                                                            |
| 11  | Kunci rahasia         | Tidak ditemukan dalam sumber program, catatan, dan berkas yang dibagikan.                                         |
| 12  | Kompatibilitas        | Satu isi program berjalan pada Windows dan Ubuntu.                                                                |

**Batas jaminan pengiriman:** Telegram tidak menyediakan jaminan pengiriman tepat satu kali melalui `sendMessage` untuk mengatasi keadaan ketika pesan mungkin sudah diterima tetapi jawaban tidak sampai kembali ke program. Oleh sebab itu, PRD hanya menjamin tidak ada pengulangan otomatis dalam keadaan yang belum terkonfirmasi. Program tidak boleh mengklaim jaminan mutlak bahwa penerima tidak mungkin melihat pesan ganda.

# **12. Keputusan atas Open Questions**

Seluruh pertanyaan terbuka pada PRD awal ditetapkan sebagai berikut.

| No. | Pertanyaan | Keputusan Final |
| --- | --- | --- |
| 1 | Bagaimana pemulihan HTTP 418? | Pengelola menunggu `Retry-After` jika tersedia, memeriksa status layanan, lalu membersihkan penanda secara manual. |
| 2 | Bagaimana daftar pengecualian? | Wajib diisi dan ditinjau pemilik berdasarkan kontrak yang tersedia saat pemasangan; tidak boleh kosong untuk mode rutin. |
| 3 | Apakah batas transaksi menggunakan `>=`? | Ya. Minimal 20 juta USDT termasuk nilai tepat 20 juta. |
| 4 | Bagaimana jeda pengulangan Telegram? | Maksimal tiga pengulangan dengan jeda default 5, 10, dan 20 detik; `retry_after` Telegram tidak boleh dipersingkat. |
| 5 | Bagaimana format waktu laporan? | Format bahasa Indonesia, misalnya `01 Desember 2026 \| 00:00 UTC`. |
| 6 | Bagaimana penjadwalan Windows dan Ubuntu? | Program menjalankan jadwal internal; Task Scheduler dan systemd hanya menjalankan proses rutin saat komputer aktif. |
| 7 | Bagaimana mencegah pemeriksaan ganda? | Gunakan satu proses layanan, kebijakan Task Scheduler/systemd, dan `.instance.lock` lintas-proses. |
| 8 | Apakah 15 detik merupakan batas waktu total? | Tidak. Batas Requests berlaku untuk koneksi dan menunggu data; bukan jaminan durasi total seluruh unduhan. |
| 9 | Apa yang terjadi jika Binance gagal? | Putaran dibatalkan tanpa pengambilan ulang otomatis. HTTP 429 mengikuti waktu tunggu tersimpan; HTTP 418 menghentikan program. |
| 10 | Apa yang terjadi jika hasil pengiriman Telegram tidak diketahui? | Catat sebagai belum terkonfirmasi dan jangan kirim ulang otomatis. |
| 11 | Apakah `closeTime` membuktikan transaksi terakhir berusia kurang dari lima menit? | Tidak. Pemeriksaan hanya membandingkan `closeTime` ringkasan dengan `serverTime`. |
| 12 | Apakah HTTP 418 boleh dimulai kembali setelah komputer reboot? | Tidak selama penanda lokal masih ada; pengelola harus menghapusnya secara manual setelah peninjauan. |
| 13 | Pasangan mana yang diperiksa kebaruannya? | Hanya pasangan kandidat peringkat (setelah penyaringan keabsahan dan nilai transaksi). Pasangan yang dikeluarkan tidak membatalkan putaran. |
| 14 | Terhadap apa `closeTime` dibandingkan? | Estimasi waktu Binance (`serverTime` ditambah selisih `time.monotonic()`), dengan toleransi 1 detik ke masa depan. |
| 15 | Apa waktu pada laporan? | `serverTime` putaran yang dipotong sampai menit (UTC), format `DD NamaBulan YYYY \| HH:MM UTC`. |
| 16 | Apakah kegagalan satu putaran menghentikan layanan rutin? | Tidak. Putaran dibatalkan, proses menunggu batas jam berikutnya. |
| 17 | Apa yang terjadi jika jaringan belum siap saat komputer menyala? | Sinkronisasi waktu awal diulang setiap 60 detik sampai berhasil. |
| 18 | Bagaimana dengan kontrak `TRADIFI_PERPETUAL`? | Tidak dipertimbangkan; hanya `PERPETUAL` yang dipantau. |
| 19 | Apakah `excluded_assets` kosong boleh pada `--once`? | Tidak; syarat berlaku untuk kedua mode. |

# **13. Sumber Kebenaran dan Referensi Resmi**

Seluruh pengembangan dan pengujian harus mengacu pada dokumentasi resmi berikut. Bobot endpoint dan batas API harus ditinjau ulang sebelum rilis produksi jika Binance memperbarui dokumentasinya.

| No. | Sumber | Bagian yang Digunakan |
| --- | --- | --- |
| 1 | [Binance USDⓈ-M Futures — Market Data](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data) | `/fapi/v1/time`, `/fapi/v1/exchangeInfo`, `/fapi/v1/ticker/24hr`, bobot endpoint, data ticker, dan `PRICE_FILTER`. |
| 2 | [Binance USDⓈ-M Futures — General Info](https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/general-info) | HTTP 429/418, `Retry-After`, penggunaan beban IP, dan header `X-MBX-USED-WEIGHT-*`. |
| 3 | [Telegram Bot API](https://core.telegram.org/bots/api) | `sendMessage`, respons `ok`, batas 4.096 karakter, dan `retry_after`. |
| 4 | [Python — Decimal](https://docs.python.org/3/library/decimal.html) | Representasi dan perbandingan angka desimal. |
| 5 | [Python — Datetime](https://docs.python.org/3/library/datetime.html) | Waktu UTC yang timezone-aware. |
| 6 | [Python — Time](https://docs.python.org/3/library/time.html) | `time.monotonic()` untuk menghitung waktu tunggu tanpa terpengaruh perubahan jam sistem. |
| 7 | [Python — Logging Handlers](https://docs.python.org/3/library/logging.handlers.html) | `TimedRotatingFileHandler`, penggantian tengah malam UTC, dan `backupCount`. |
| 8 | [Requests — Quickstart](https://requests.readthedocs.io/en/stable/user/quickstart/) | Timeout, respons HTTP, dan kategori kesalahan permintaan. |
| 9 | [OWASP — Secrets Management Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Secrets_Management_Cheat_Sheet.html) | Hak akses minimum, pengamanan, rotasi, dan larangan pencatatan secret. |
| 10 | [Microsoft — MultipleInstancesPolicy](https://learn.microsoft.com/en-us/windows/win32/taskschd/taskschedulerschema-multipleinstancespolicy-settingstype-element) | Pencegahan beberapa instans dari tugas Windows yang sama. |
| 11 | [systemd — Service](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html) | `Restart`, `RestartSec`, dan `RestartPreventExitStatus`. |
| 12 | [systemd — Unit](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html) | `StartLimitIntervalSec` dan `StartLimitBurst`. |
| 13 | [Microsoft — ExecutionTimeLimit](https://learn.microsoft.com/en-us/windows/win32/taskschd/taskschedulerschema-executiontimelimit-settingstype-element) | `PT0S` untuk tugas tanpa batas waktu; nilai bawaan 72 jam; pengaturan baterai pada `settingsType`. |
| 14 | [Python — fcntl](https://docs.python.org/3/library/fcntl.html) dan [msvcrt](https://docs.python.org/3/library/msvcrt.html) | Kunci berkas non-blocking pada POSIX dan Windows. |
| 15 | [Python — signal](https://docs.python.org/3/library/signal.html) | Penanganan SIGINT dan SIGTERM. |
| 16 | [PyPI — requests 2.34.2](https://pypi.org/project/requests/2.34.2/) | Versi terpasang dan syarat `Requires-Python >=3.10`. |

# **14. Ketentuan Akhir Pengembangan**

Development baseline

Dokumen ini menjadi acuan pembangunan, pengujian, dan pemasangan program.

**Batas pekerjaan:**

- Satu program utama Python.
- Dua sistem operasi: Windows dan Ubuntu.
- Dua cara menjalankan: sekali jalan dan rutin.
- Tiga pengambilan normal Binance dengan beban 42 poin.
- Satu laporan Telegram setiap jam UTC.
- Lima kontrak terkuat dan lima kontrak terlemah.
- Tidak melakukan perdagangan.
- Tidak menggunakan kunci akun Binance.
- Tidak menggunakan penyimpanan data khusus.
- Menggunakan satu pustaka tambahan untuk komunikasi internet.
- Catatan maksimal tujuh berkas.
- Kunci rahasia disimpan terpisah.
- Memiliki perlindungan terhadap pembatasan dan pemblokiran Binance.
- Memiliki pengelolaan kegagalan pengiriman Telegram.
- Memiliki penanda pemblokiran agar program tidak berjalan kembali secara otomatis setelah HTTP 418.
- Python 3.10 atau lebih baru.
- Satu kunci proses lintas-sistem operasi dan satu definisi layanan per sistem operasi, disediakan di folder `deploy/`.
- Satu `README.md` sebagai panduan pemasangan, pemulihan HTTP 418, dan daftar periksa rilis.
- Kegagalan satu putaran tidak menghentikan layanan rutin.

# **15. Catatan Revisi Audit**

Revisi ini memperbaiki PRD dan daftar tugas berdasarkan audit. Rincian temuan, alasan, dan pemetaan tugas lama ke tugas baru berada di `tasks/audit-prd-binance-futures-market-monitor.md`.

| Area | Perubahan |
| ---- | --------- |
| Kebaruan data (US-005) | Dibandingkan dengan estimasi waktu Binance dan toleransi 1 detik; hanya untuk pasangan kandidat. |
| Waktu laporan (US-001, US-008) | Didefinisikan sebagai `serverTime` dipotong menit; aturan bangun lebih awal dan terlambat. |
| Siklus hidup proses (Bagian 6.F) | Putaran gagal tidak mengakhiri proses; kode keluar dipetakan per kejadian. |
| Sinkronisasi awal (US-001) | Diulang setiap 60 detik jika jaringan belum siap. |
| Telegram (US-009) | Pengulangan tidak melewati batas jam berikutnya. |
| Pencatatan (US-015) | Penyaring penyamaran di semua penangan; DEBUG `urllib3` dilarang. |
| Penerapan (Bagian 8, 9) | `ExecutionTimeLimit=PT0S`, pengaturan baterai, izin tulis folder, berkas `deploy/` dan `README.md`. |
| Versi Python | Minimal 3.10. |
| Daftar tugas | 13 tugas dipecah menjadi 16 tugas yang lebih kecil dan berurutan sesuai ketergantungan. |
