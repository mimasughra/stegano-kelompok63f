# Website Steganografi - Kelompok 6

Tugas kelompok mata kuliah Kriptografi dan Keamanan Informasi.
Dibuat oleh Fathimah Ismaili dan Ayuni Maynisa.

Website ini menyembunyikan pesan teks di dalam gambar, audio, video, atau file lain,
membacanya kembali, dan membandingkan berkas asli dengan berkas hasil.

## Isi folder

| Berkas | Kegunaan |
| --- | --- |
| `api/index.py` | Seluruh website: tampilan (HTML, CSS, JavaScript) dan proses (Python). |
| `requirements.txt` | Daftar pustaka Python yang dibutuhkan (Flask dan Pillow). |
| `vercel.json` | Pengaturan hosting di Vercel. |
| `run.bat` | Jalan pintas untuk menjalankan website di laptop (dobel klik). |
| `contoh/` | Berkas contoh untuk mencoba: gambar, audio WAV, dan video. |
| `.gitignore` | Daftar berkas yang tidak ikut diunggah ke GitHub. |

## Menjalankan di laptop

1. Buka folder ini di VS Code, lalu buka terminal (Terminal > New Terminal).
2. Pasang kebutuhan (cukup sekali):

       pip install -r requirements.txt

3. Jalankan:

       python api/index.py

4. Buka http://127.0.0.1:5000 di browser.
5. Untuk menghentikan, tekan Ctrl+C di terminal.

Atau dobel klik `run.bat`.

## Fitur

1. **Sembunyikan Pesan**: pilih berkas, tulis pesan, lalu unduh berkas hasil.
2. **Baca Pesan**: pilih berkas hasil, lalu pesan ditampilkan.
3. **Bandingkan**: pilih berkas asli dan berkas hasil, lalu lihat apa saja yang berubah
   (jenis, format, ukuran, resolusi, jumlah piksel yang berubah, PSNR, dan peta perubahan).
   Peta perubahan tersedia untuk gambar (piksel), WAV (sampel suara), dan berkas lain (data di akhir berkas).

Setiap berkas yang dilampirkan menampilkan batang pemuatan dan pratinjau.
Saat menyembunyikan dan membaca pesan, website menampilkan alur penyisipan dan alur ekstraksi, tahap demi tahap dengan bar loading.

## Metode per jenis berkas

| Jenis berkas | Metode | Format hasil |
| --- | --- | --- |
| Gambar (PNG, JPG, BMP, GIF, WEBP, TIFF) | LSB pada nilai warna piksel | PNG |
| Audio WAV | LSB pada sampel audio | WAV |
| Audio lain (MP3, OGG, M4A, FLAC) | Sisip di akhir berkas | Sama dengan aslinya |
| Video (MP4, MOV, AVI, MKV, WEBM) | Sisip di akhir berkas | Sama dengan aslinya |
| File lain (PDF, DOCX, ZIP, dan lainnya) | Sisip di akhir berkas | Sama dengan aslinya |

- **LSB (Least Significant Bit)**: bit terakhir setiap nilai warna atau sampel diganti dengan bit pesan.
  Di depan pesan ditulis tanda pengenal `STG6` dan panjang pesan (4 byte), sehingga isi pesan boleh apa saja.
  Berkas hasil versi lama (penanda `#####`) tetap bisa dibaca.
  Pada gambar, transparansi dan arah foto (EXIF) dipertahankan. Dari GIF animasi hanya gambar pertama yang disimpan.
- **Sisip di akhir berkas**: pesan ditempel setelah byte terakhir berkas, diapit penanda
  `<<STEGO-K6>>` dan `<<AKHIR-K6>>`, lalu panjang pesan (10 digit). Isi asli berkas tidak diubah.
  Pada ZIP dan dokumen Office (DOCX, XLSX, PPTX), tambahan itu dicatat sebagai komentar ZIP supaya tetap bisa dibuka di Word
  (pesan maksimal sekitar 65.000 byte).

## Batas ukuran

- Di laptop: 50 MB per berkas.
- Di Vercel: 4 MB per berkas, karena Vercel hanya menerima kiriman sekitar 4,5 MB per permintaan.
  Gambar hasil (PNG) bisa lebih besar daripada JPG aslinya, jadi pakai gambar berukuran sedang.
- Berkas hasil yang melebihi batas ditolak, karena tidak akan bisa dibaca lagi.

## Hosting di Vercel

1. Unggah isi folder ini ke repository GitHub.
2. Di vercel.com, pilih Add New > Project, lalu impor repository tersebut.
3. Framework: Other. Build Command dan Output Directory dikosongkan.
4. Klik Deploy.

Jika project Vercel sudah terhubung ke repository, cukup ganti berkasnya lalu push;
Vercel akan memperbarui website secara otomatis.
git add README.md