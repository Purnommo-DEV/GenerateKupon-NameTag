# Generate Kupon & Name Tag

Aplikasi Flask lokal untuk konversi Excel ke TXT, pengelolaan desain Source,
pengaturan posisi teks, Generate PNG, serta Export PNG dan PDF siap cetak.
Data dapat berasal dari Manual/Legacy atau snapshot read-only E-Masjid.
Environment Local dan Production dipilih terpisah; data Manual bukan fallback API.

## Instalasi Windows

Gunakan **Python 3.12** sebagai baseline environment existing. Source memakai fitur
Python 3.9+ (union dictionary), tetapi dukungan seluruh versi/dependency belum
disertifikasi. `requirements.txt` berisi dependency langsung, **belum version-locked**.
Windows menyediakan fallback font `C:\Windows\Fonts\arialbd.ttf`; font utama
aplikasi adalah `SourceSansPro_Bold.ttf`. Browser modern diperlukan untuk dialog
dan streaming progress.

Jalankan dari folder project melalui PowerShell:

```powershell
cd D:\Pur\Product\GenerateKupon-NameTag
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env_example .env
```

Perintah salin hanya untuk setup baru: **jangan menimpa `.env` existing**.
Jika aktivasi PowerShell dibatasi, gunakan executable venv langsung:
`.\.venv\Scripts\python.exe -m pip install -r requirements.txt`.
Dependency Excel: `openpyxl` untuk `.xlsx`, `xlrd` untuk `.xls`.
Dokumentasi perintah instalasi bukan laporan bahwa instalasi telah dijalankan.
Installer lama `install_script.py` menunjuk `app_v6.3.py` dan bukan entry point saat ini.

## Environment dan token

Edit `.env` secara privat berdasarkan `.env_example`. Generate membaca hanya tujuh
key integrasi berikut dari file tersebut; process environment memiliki prioritas.
Parser bukan dotenv penuh: gunakan `KEY=value`, tanpa `export` atau komentar inline.

| Key | Fungsi/default |
|---|---|
| `EMASJID_BASE_URL` | Local; default `http://localhost:8000` |
| `EMASJID_INTEGRATION_TOKEN` | Token Local |
| `EMASJID_LOCAL_BASE_URL` | Override URL Local opsional |
| `EMASJID_LOCAL_INTEGRATION_TOKEN` | Override token Local opsional |
| `EMASJID_PRODUCTION_BASE_URL` | Production; default `https://raudhotuljannah.org` |
| `EMASJID_PRODUCTION_INTEGRATION_TOKEN` | Token Production, tanpa fallback Local |
| `EMASJID_PRODUCTION_AUTH_TRANSPORT` | `custom` atau `bearer`; default kode `bearer`, contoh memakai `custom` |

Tidak ada key `.env` Generate untuk port, direktori data atau diagnostic E-Masjid.
Jangan mendefinisikan override Local dengan placeholder jika ingin memakai token umum.

Buat token 64 karakter hexadecimal pada terminal privat perangkat tepercaya:

```powershell
python -c "import secrets; print(secrets.token_hex(32))"
```

Perintah menampilkan secret: jangan jalankan dalam terminal yang direkam/dibagikan.
Token Local dan Production sebaiknya berbeda. Untuk setiap environment, token
Generate harus identik dengan `SANTUNAN_INTEGRATION_TOKEN` pada E-Masjid terkait.
Jangan salin token ke repository, chat, screenshot, URL, frontend atau log.
Placeholder pada contoh bukan credential valid.

Local selalu memakai `Authorization: Bearer`. Production memakai
`X-Santunan-Integration-Token` bila transport `custom`; client tidak mengirim dua
credential sekaligus dan menolak redirect. Server E-Masjid harus mendukung header
custom tersebut. Jika kedua header ada, keduanya harus valid. Token query URL
tidak didukung. Production wajib HTTPS.

## Menjalankan dan menghentikan

```powershell
python app.py
```

Tanpa aktivasi venv: `.\.venv\Scripts\python.exe app.py`.
Buka **http://localhost:5001**. `app.py` menjalankan Flask debug pada port 5001;
server ini untuk penggunaan lokal, bukan server publik Production.
Hentikan normal dengan **Ctrl+C** di terminal yang menjalankannya. Setelah mengedit
`.env`, hentikan dan jalankan ulang normal; perubahan file belum tentu memperbarui
process environment. Jangan mematikan paksa proses pengguna lain.

E-Masjid Local perlu sudah aktif pada localhost:8000 untuk koneksi Local.
Setup/migration/deployment E-Masjid berada di project terpisah dan bukan dilakukan
oleh aplikasi Generate.

## Struktur utama

```text
app.py                    Flask, rendering, konversi, pipeline Manual/Export
index.html                UI, editor drag, progress, ringkasan completion
emasjid_integration.py    HTTP client, katalog, snapshot dan mapping
participant_data.py       Adapter peserta dan provenance
emasjid_generation.py     Generate E-Masjid dan publikasi batch
emasjid_export.py         Export E-Masjid dan validasi paket
operation_summary.py      Ringkasan dari hasil publikasi
SourceSansPro_Bold.ttf     Font utama
Program/Sample/           Master PNG bawaan
Program/Sources/          Folder desain, TXT Manual, metadata dan output runtime
Program/Integration/      Snapshot/mapping per scope instance
uploads/, outputs/        File kerja konversi
Export/                   Paket PNG/PDF dan manifest runtime
settings.json             Pengaturan runtime; dibuat/default melalui aplikasi
.env                      Credential lokal, tidak di-track
```

Snapshot dan output E-Masjid dipisahkan menurut instance URL dan periode;
environment dipilih per browser. Identitas instance masih berbasis URL, bukan UUID
database: setelah restore/ganti database pada URL sama, putuskan integrasi dan
review ulang pairing/mapping. Jangan menyalin cache Local menjadi Production.
Folder/runtime existing tidak disertakan dalam Git; simpan backup privat sendiri.

## Alur E-Masjid

1. Jalankan server; pilih Local atau Production di Sources.
2. **Test Connection**, lalu pilih periode aktual dari API.
3. **Sinkronisasi** snapshot peserta. Periksa complete, konflik dan revision.
4. Pilih Source resmi, lalu konfirmasi **Buat Folder Source**/folder terpilih
   atau review mapping ke folder existing. Identitas memakai External Source ID
   dan instance, bukan kesamaan nama. Tidak membuat TXT untuk E-Masjid.
5. **Kelola Template**: pilih mode Tag, Sample valid atau Upload Custom PNG.
   Desain boleh disiapkan dari katalog sebelum snapshot disinkronisasi.
   Simpan parsial diperbolehkan; jenis belum diatur tetap belum lengkap.
   Memilih Custom tanpa file tetap ditolak untuk jenis itu saja.
6. Atur nama peserta, nomor dan Nama Source melalui Default/Source Override,
   Universal/Gender dan editor drag. Simpan settings sebelum Generate.
   Nama Kupon rata kiri; nama dan nomor TAG memakai X sebagai titik tengah.
   Bantuan bounding box editor tidak dicetak pada hasil final.
7. Jalankan preflight Generate, review overwrite, lalu Generate PNG.
8. Export & Cetak: pilih Source dan output, jalankan preflight, konfirmasi
   overwrite bila diperlukan, lalu publikasikan PNG gabungan/PDF siap cetak.
9. Progress berasal dari backend; 100% setelah publikasi terkonfirmasi.
   Modal ringkasan memakai hasil terpublikasi, peserta unik dan halaman PDF aktual.
   Ringkasan tetap tersedia pada halaman sesudah modal ditutup.

Manual/Legacy menggunakan sumber TXT lokal dan parser existing; konversi Excel
tersedia di halaman Konversi. Kelola Source, template, settings, Generate dan
Export mengikuti konteks Manual. Laporan PDF data Manual berbeda dari PDF cetak
Kupon/Tag; laporan tanpa PNG tidak dihitung sebagai output gambar.

Sample mapping:

| File | Jenis |
|---|---|
| `k_dhuafa.png` | KuponDhuafa |
| `k_yatim.png` | KuponYatim |
| `tag_dhuafa.png` | TagDhuafa |
| `tag_yatim.png` | TagYatim |
| `tag_yatim_dhuafa.png` | TagDhuafaYatim |

Judul kedua Sample kupon saat staging sudah sesuai nama filenya. Proteksi tetap
memblokir fingerprint gambar salah yang pernah ditemukan; jangan menghapus aturan
itu agar aset lama lolos. Koreksi desain secara manual atau gunakan custom yang
benar bila diperlukan, lalu muat ulang katalog. Semua master masih memuat tanggal
8 Maret 2026 dan perlu review sebelum dipakai untuk periode lain.

## Troubleshooting

| Kondisi | Pemeriksaan/tindakan |
|---|---|
| 401 / `INVALID_TOKEN` | Pastikan environment dan key token benar, nilai sesuai E-Masjid aktif, backend Generate direstart normal. Jangan berasumsi header diterima hanya karena token sama. |
| 503 / `NOT_CONFIGURED` | Periksa URL/token environment terpilih; token minimal 32 karakter dan karakter printable tanpa spasi. Token Production tidak memakai fallback Local. |
| Remote 503 | Periksa code respons E-Masjid, token/config aktif dan schema prerequisite. Jangan migration/backfill ulang otomatis. |
| Authorization hilang di hosting | Gunakan diagnostic privat E-Masjid untuk membuktikan header hilang. Setelah middleware custom terdeploy manual, pilih `EMASJID_PRODUCTION_AUTH_TRANSPORT=custom`, lalu restart Generate. |
| Snapshot STALE | Periksa koneksi, pilih instance/periode benar, sinkronisasi dan review perubahan peserta/mapping. Jangan pakai cache lama sebagai pengganti. |
| Template belum lengkap | Lengkapi jenis aktif melalui Kelola Template; simpan parsial tidak berarti siap Generate. Sample salah/rusak tetap ditolak. |
| `PROVENANCE_CHANGED` | Baca alasan per jenis: data, template, settings, font atau renderer. Regenerate hanya output terdampak setelah review; jangan edit signature/manifest agar lolos. |
| `RENDERER_CHANGED` TAG | Perubahan border/anchor nomor TAG memerlukan Generate ulang TAG terkait. Perubahan ini tidak mengubah signature Kupon. |
| Export BLOCKED | Periksa PNG hilang/stale, checksum, manifest, collision, snapshot dan kelengkapan. Perbaiki penyebab; jangan bypass preflight. |
| Export gagal saat publikasi | Baca tahap, kode errno/winerror dan traceback terminal backend. Periksa permission, ruang disk, perubahan input atau backup recovery. Jangan hapus manifest/backup pemulihan. |
| PDF terkunci Windows | Tutup viewer/editor atau aplikasi yang mengunci paket output; ulangi preflight Export. PNG valid tidak perlu Generate ulang hanya karena PDF terkunci. |
| Progress berhenti/stream terputus | Hasil belum terkonfirmasi; periksa output/manifest dan status sebelum mengulang. Job progress belum persisten untuk dilanjutkan setelah refresh. |

Kegagalan callback progress/modal tidak boleh membatalkan transaksi yang berhasil.
Locking, overwrite, checksum, provenance, atomic publication dan rollback tetap
digunakan. Pesan 99% sendiri tidak membuktikan kegagalan rendering atau publikasi.

### Diagnostic autentikasi sementara (pada E-Masjid)

Ini konfigurasi **E-Masjid**, bukan key yang dibaca Generate. Setelah middleware
dan `config/santunan_integration.php` diagnostic tersedia pada release aktif,
operator boleh mengaktifkan sementara secara manual:

```dotenv
SANTUNAN_INTEGRATION_DIAGNOSTICS=true
```

Gunakan Admin Clear Cache existing, lalu satu Test Connection. Periksa privat
`storage/logs/laravel.log` melalui File Manager (channel `single`, level `info`
harus diizinkan). Cari `santunan_integration_auth_diagnostic`: keberadaan header
Bearer/custom, panjang token, hasil hash_equals, cache aktif/custom path dan
correlation ID. Nilai token/header tidak dicatat. Header hilang dan mismatch
token berbeda diagnosis; cache custom path dapat berbeda dari bootstrap/cache.

Sesudah selesai, set flag `false`, Clear Cache, dan bersihkan hanya entri
diagnostic sesuai retensi. Jangan membuat endpoint debug publik, menggunakan
token URL, atau menonaktifkan autentikasi. Tombol Clear Cache existing tidak
memeriksa hasil setiap Artisan command; sukses UI bukan bukti cache aktif bersih.

## Git dan batas verifikasi

`.env`, data peserta, settings/mapping/snapshot runtime, outputs, manifest, log,
venv, cache dan artefak QA tidak untuk repository. Source dan master Sample/font
yang diperlukan disertakan secara selektif. `.env_example` dapat di-track.
Jangan memakai `git add .` pada workspace berisi data peserta.

Perubahan progress/modal terbaru belum diuji secara fungsional sesuai instruksi
pemilik. Dokumentasi bukan klaim koneksi Production atau pipeline terbaru sudah
lulus acceptance; lakukan pengujian manual dengan data dan approval yang sesuai.
