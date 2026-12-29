from flask import Flask, request, jsonify, Response
from PIL import Image, ImageChops, ImageDraw, ImageOps
from urllib.parse import quote
import base64
import io
import json
import math
import os
import wave
import zlib

app = Flask(__name__)

# Vercel hanya menerima kiriman sekitar 4,5 MB per permintaan.
# Saat dijalankan di laptop (python api/index.py) batasnya dilonggarkan.
DI_VERCEL = bool(os.environ.get("VERCEL"))
BATAS_MB = 4 if DI_VERCEL else 50
app.config["MAX_CONTENT_LENGTH"] = (BATAS_MB + 1) * 1024 * 1024

TANDA_LSB = b"STG6"               # tanda pengenal di depan pesan untuk metode LSB, diikuti panjang pesan (4 byte)
KEPALA_LSB = len(TANDA_LSB) + 4   # ukuran tanda pengenal + panjang pesan, dalam byte
TANDA_AKHIR = b"#####"            # penanda akhir format lama, hanya dipakai untuk membaca berkas hasil versi lama
EOF_AWAL = b"<<STEGO-K6>>"        # penanda awal pesan untuk metode sisip akhir berkas
EOF_AKHIR = b"<<AKHIR-K6>>"       # penanda akhir pesan untuk metode sisip akhir berkas
EOF_ANGKA = 10                    # setelah penanda akhir ditulis panjang pesan, 10 digit


# ====================== ALAT BANTU ======================

def ukuran_teks(n):
    """Mengubah jumlah byte menjadi tulisan yang mudah dibaca."""
    if n < 1024:
        return f"{n} byte"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB".replace(".", ",")
    return f"{n / (1024 * 1024):.2f} MB".replace(".", ",")


def angka(n):
    """Angka dengan pemisah ribuan gaya Indonesia: 1234567 -> 1.234.567"""
    return f"{n:,}".replace(",", ".")


def ke_bit(data):
    """bytes -> rangkaian '0' dan '1'."""
    return "".join(format(b, "08b") for b in data)


def kenali_jenis(nama, data):
    """Mengenali jenis berkas dari isi awalnya (magic number), lalu dari ekstensi.
    Mengembalikan (kategori, nama_format). kategori: gambar | audio-wav | audio | video | file
    """
    kepala = data[:16]
    eks = os.path.splitext(nama or "")[1].lower()

    if kepala.startswith(b"\x89PNG"):
        return "gambar", "PNG"
    if kepala.startswith(b"\xff\xd8\xff"):
        return "gambar", "JPEG"
    if kepala.startswith((b"GIF87a", b"GIF89a")):
        return "gambar", "GIF"
    if kepala.startswith(b"BM"):
        return "gambar", "BMP"
    if kepala.startswith((b"II*\x00", b"MM\x00*")):
        return "gambar", "TIFF"
    if kepala[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "gambar", "WEBP"
    if kepala[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio-wav", "WAV"
    if kepala[:4] == b"RIFF" and data[8:12] == b"AVI ":
        return "video", "AVI"
    if data[4:8] == b"ftyp":
        if eks in (".m4a", ".aac"):
            return "audio", "M4A"
        return "video", "MOV" if eks == ".mov" else "MP4"
    if kepala.startswith(b"\x1a\x45\xdf\xa3"):
        return "video", "WEBM" if eks == ".webm" else "MKV"
    if kepala.startswith(b"ID3") or kepala[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio", "MP3"
    if kepala.startswith(b"OggS"):
        return "audio", "OGG"
    if kepala.startswith(b"fLaC"):
        return "audio", "FLAC"
    if kepala.startswith(b"%PDF"):
        return "file", "PDF"
    if kepala.startswith(b"PK\x03\x04"):
        nama_zip = {".docx": "DOCX", ".xlsx": "XLSX", ".pptx": "PPTX"}
        return "file", nama_zip.get(eks, "ZIP")

    gambar = (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff", ".webp")
    video = (".mp4", ".mov", ".avi", ".mkv", ".webm", ".3gp")
    audio = (".mp3", ".ogg", ".flac", ".m4a", ".aac")
    if eks in gambar:
        return "gambar", eks[1:].upper()
    if eks in video:
        return "video", eks[1:].upper()
    if eks == ".wav":
        return "audio-wav", "WAV"
    if eks in audio:
        return "audio", eks[1:].upper()
    return "file", (eks[1:].upper() if eks else "tidak dikenal")


NAMA_KATEGORI = {"gambar": "Gambar", "audio-wav": "Audio", "audio": "Audio",
                 "video": "Video", "file": "File"}


def kemas_lsb(nilai):
    """Mengambil bit terakhir dari setiap byte lalu mengemasnya 8 bit menjadi 1 byte.
    Memakai Pillow supaya cepat untuk berkas besar."""
    n = len(nilai) - (len(nilai) % 8)
    if n == 0:
        return b""
    baris = Image.frombytes("L", (n, 1), bytes(nilai[:n]))
    baris = baris.point(lambda v: 255 if v & 1 else 0)
    return baris.convert("1", dither=Image.Dither.NONE).tobytes()


def cari_pesan_lsb(nilai):
    """Membaca LSB sepotong demi sepotong sampai penanda akhir ditemukan.
    Mengembalikan bytes pesan, atau None jika tidak ada penanda."""
    potong = 8 * 262144            # 2 juta nilai per potong
    hasil = bytearray()
    for mulai in range(0, len(nilai), potong):
        sebelum = max(0, len(hasil) - len(TANDA_AKHIR))
        hasil += kemas_lsb(nilai[mulai:mulai + potong])
        letak = hasil.find(TANDA_AKHIR, sebelum)
        if letak != -1:
            return bytes(hasil[:letak])
    return None


def baca_lsb(nilai):
    """Membaca pesan dari LSB. Mengembalikan (bytes pesan atau None, apakah format lama)."""
    kepala = kemas_lsb(nilai[:KEPALA_LSB * 8])
    if len(kepala) == KEPALA_LSB and kepala.startswith(TANDA_LSB):
        panjang = int.from_bytes(kepala[len(TANDA_LSB):], "big")
        mulai, akhir = KEPALA_LSB * 8, (KEPALA_LSB + panjang) * 8
        if 0 < panjang and akhir <= len(nilai):
            blok = 8 * 262144
            return b"".join(kemas_lsb(nilai[i:min(i + blok, akhir)]) for i in range(mulai, akhir, blok)), False
    return cari_pesan_lsb(nilai), True


def langkah_baca_lsb(pesan, lama):
    if lama:
        return langkah("Mencari penanda akhir",
                       "Berkas ini dibuat dengan versi lama website. Pembacaan berhenti saat penanda ##### ditemukan.",
                       [["Penanda ditemukan pada", f"byte ke-{angka(len(pesan))}"],
                        ["Panjang pesan", f"{angka(len(pesan))} byte"]])
    return langkah("Membaca tanda pengenal dan panjang pesan",
                   f"{KEPALA_LSB} byte pertama berisi tanda pengenal {TANDA_LSB.decode()} dan panjang pesan. "
                   "Program lalu mengambil byte berikutnya tepat sebanyak panjang itu.",
                   [["Tanda pengenal", TANDA_LSB.decode()], ["Panjang pesan", f"{angka(len(pesan))} byte"]])


def buka_gambar(data):
    """Membuka gambar supaya tampil sama seperti aslinya: diputar sesuai tag EXIF
    dan transparansinya dipertahankan. Hasilnya selalu mode RGB atau RGBA."""
    img = Image.open(io.BytesIO(data))
    info = {"mode": img.mode, "format": img.format, "bingkai": getattr(img, "n_frames", 1),
            "diputar": img.getexif().get(0x0112, 1) not in (0, 1),
            # profil warna ikut disimpan supaya warnanya tidak bergeser
            "profil": img.info.get("icc_profile") if img.mode in ("RGB", "RGBA", "P") else None}
    img = ImageOps.exif_transpose(img)
    if img.mode.startswith("I;16"):       # abu-abu 16 bit diperkecil ke 8 bit
        img = img.convert("I").point(lambda v: v * (1 / 257)).convert("L")
    transparan = img.mode in ("RGBA", "LA", "PA", "RGBa", "La") or "transparency" in img.info
    return img.convert("RGBA" if transparan else "RGB"), info


def periksa_kapasitas(ukuran_pesan, kapasitas_bit, benda):
    muat = kapasitas_bit // 8 - KEPALA_LSB
    if muat < 1:
        raise ValueError(f"{benda.capitalize()} ini terlalu kecil untuk menyimpan pesan. Gunakan {benda} yang lebih besar.")
    if ukuran_pesan > muat:
        raise ValueError(f"Pesan terlalu panjang untuk {benda} ini. Kapasitas {benda} {angka(muat)} byte, "
                         f"sedangkan pesan {angka(ukuran_pesan)} byte.")


def langkah(judul, isi, rincian=None, tabel=None):
    data = {"judul": judul, "isi": isi}
    if rincian:
        data["rincian"] = rincian
    if tabel:
        data["tabel"] = tabel
    return data


def contoh_biner(pesan):
    """Tabel contoh: tiga karakter pertama pesan beserta bentuk binernya."""
    baris = []
    for huruf in pesan[:3]:
        kode = huruf.encode("utf-8")
        baris.append([huruf if huruf.strip() else "(spasi)", " ".join(str(b) for b in kode),
                      " ".join(format(b, "08b") for b in kode)])
    return {"kepala": ["Karakter", "Kode (desimal)", "Biner"], "baris": baris}


# ====================== MENYEMBUNYIKAN ======================

def sisipkan_bit(nilai, bits, lompat=1):
    """Menulis rangkaian bit ke LSB nilai[0], nilai[lompat], nilai[2*lompat], ...
    Mengembalikan (contoh 8 nilai pertama, jumlah nilai yang benar-benar berubah)."""
    contoh = []
    berubah = 0
    for i, bit in enumerate(bits):
        p = i * lompat
        lama = nilai[p]
        baru = (lama & 0b11111110) | (1 if bit == "1" else 0)
        if baru != lama:
            berubah += 1
            nilai[p] = baru
        if i < 8:
            contoh.append([str(lama), bit, str(baru)])
    return contoh, berubah


def tabel_sisip(contoh, satuan):
    return {"kepala": [f"{satuan} asli", "Bit pesan", f"{satuan} baru"], "baris": contoh,
            "sorot": [i for i, b in enumerate(contoh) if b[0] != b[2]]}


def sembunyi_lsb_gambar(data, pesan, fmt):
    img, info = buka_gambar(data)
    lebar, tinggi = img.size
    nilai = bytearray(img.convert("RGB").tobytes())      # pesan hanya disisipkan di merah, hijau, biru

    isi = pesan.encode("utf-8")
    kapasitas = len(nilai)
    periksa_kapasitas(len(isi), kapasitas, "gambar")
    bits = ke_bit(TANDA_LSB + len(isi).to_bytes(4, "big") + isi)
    L = [
        langkah("Membaca gambar",
                "Gambar dibuka dan setiap piksel diurai menjadi tiga nilai warna: merah, hijau, dan biru.",
                [["Format", fmt], ["Resolusi", f"{lebar} × {tinggi} piksel"], ["Mode warna", info["mode"]],
                 ["Jumlah nilai warna", angka(kapasitas)], ["Metode", "LSB pada nilai warna piksel"]]),
        langkah("Mengubah pesan menjadi biner",
                "Setiap karakter diubah menjadi kode UTF-8, lalu ditulis sebagai 8 bit.",
                [["Jumlah karakter", angka(len(pesan))],
                 ["Ukuran pesan", f"{angka(len(pesan.encode('utf-8')))} byte"]],
                contoh_biner(pesan)),
        langkah("Menambahkan tanda pengenal dan panjang pesan",
                "Di depan pesan ditulis tanda pengenal (4 byte) dan panjang pesan (4 byte), supaya saat dibaca program tahu berapa byte yang harus diambil.",
                [["Tanda pengenal", TANDA_LSB.decode()], ["Panjang pesan", f"{angka(len(isi))} byte"],
                 ["Total bit yang disisipkan", angka(len(bits))]]),
    ]
    if info["diputar"]:
        L[0]["rincian"].append(["Arah foto", "diputar sesuai tag EXIF"])
    if img.mode == "RGBA":
        L[0]["rincian"].append(["Transparansi", "dipertahankan, tidak ikut diubah"])
    if info["bingkai"] > 1:
        L[0]["peringatan"] = (f"Berkas {fmt} ini berisi {angka(info['bingkai'])} gambar (animasi atau beberapa halaman). "
                              "Hasilnya hanya gambar pertama dan tidak bergerak.")
    L.append(langkah("Memeriksa kapasitas",
                     "Setiap nilai warna menampung 1 bit, jadi kapasitas gambar sama dengan jumlah nilai warnanya.",
                     [["Kapasitas", f"{angka(kapasitas)} bit"], ["Terpakai", f"{angka(len(bits))} bit"],
                      ["Persentase terpakai", f"{len(bits) / kapasitas * 100:.3f}%".replace(".", ",")]]))

    contoh, berubah = sisipkan_bit(nilai, bits)
    L.append(langkah("Menyisipkan bit ke LSB",
                     "Bit terakhir setiap nilai warna diganti dengan satu bit pesan. Nilai hanya berubah jika bit terakhirnya berbeda dengan bit pesan.",
                     [["Nilai yang ditulisi", angka(len(bits))], ["Nilai yang benar-benar berubah", angka(berubah)]],
                     tabel_sisip(contoh, "Nilai")))

    keluar = io.BytesIO()
    baru = Image.frombytes("RGB", (lebar, tinggi), bytes(nilai))
    if img.mode == "RGBA":
        baru.putalpha(img.getchannel("A"))
    baru.save(keluar, "PNG", icc_profile=info["profil"])
    hasil = keluar.getvalue()
    L.append(langkah("Menyimpan sebagai PNG",
                     "Hasil disimpan dalam format PNG karena PNG bersifat lossless: nilai piksel disimpan persis, sehingga bit pesan tidak rusak.",
                     [["Format hasil", "PNG"], ["Ukuran asli", ukuran_teks(len(data))],
                      ["Ukuran hasil", ukuran_teks(len(hasil))]]))
    return hasil, ".png", "image/png", "LSB pada piksel gambar", L


def sembunyi_lsb_wav(data, pesan):
    with wave.open(io.BytesIO(data), "rb") as w:
        par = w.getparams()
        bingkai = bytearray(w.readframes(par.nframes))
    lebar = par.sampwidth
    jumlah_sampel = len(bingkai) // lebar
    durasi = par.nframes / par.framerate if par.framerate else 0

    isi = pesan.encode("utf-8")
    periksa_kapasitas(len(isi), jumlah_sampel, "audio")
    bits = ke_bit(TANDA_LSB + len(isi).to_bytes(4, "big") + isi)
    L = [
        langkah("Membaca audio",
                "Berkas WAV dibuka dan diurai menjadi sampel suara. Setiap sampel adalah satu angka yang menyatakan tinggi gelombang.",
                [["Format", "WAV (PCM)"], ["Kanal", str(par.nchannels)], ["Sample rate", f"{angka(par.framerate)} Hz"],
                 ["Kedalaman bit", f"{lebar * 8} bit"], ["Durasi", f"{durasi:.2f} detik".replace(".", ",")],
                 ["Jumlah sampel", angka(jumlah_sampel)], ["Metode", "LSB pada sampel audio"]]),
        langkah("Mengubah pesan menjadi biner",
                "Setiap karakter diubah menjadi kode UTF-8, lalu ditulis sebagai 8 bit.",
                [["Jumlah karakter", angka(len(pesan))],
                 ["Ukuran pesan", f"{angka(len(pesan.encode('utf-8')))} byte"]],
                contoh_biner(pesan)),
        langkah("Menambahkan tanda pengenal dan panjang pesan",
                "Di depan pesan ditulis tanda pengenal (4 byte) dan panjang pesan (4 byte), supaya saat dibaca program tahu berapa byte yang harus diambil.",
                [["Tanda pengenal", TANDA_LSB.decode()], ["Panjang pesan", f"{angka(len(isi))} byte"],
                 ["Total bit yang disisipkan", angka(len(bits))]]),
    ]
    L.append(langkah("Memeriksa kapasitas",
                     "Setiap sampel menampung 1 bit, jadi kapasitas audio sama dengan jumlah sampelnya.",
                     [["Kapasitas", f"{angka(jumlah_sampel)} bit"], ["Terpakai", f"{angka(len(bits))} bit"],
                      ["Persentase terpakai", f"{len(bits) / jumlah_sampel * 100:.3f}%".replace(".", ",")]]))

    # pada WAV, byte pertama tiap sampel adalah byte paling rendah (little-endian)
    contoh, berubah = sisipkan_bit(bingkai, bits, lompat=lebar)
    L.append(langkah("Menyisipkan bit ke LSB",
                     "Bit terakhir setiap sampel diganti dengan satu bit pesan. Perubahannya terlalu kecil untuk terdengar.",
                     [["Sampel yang ditulisi", angka(len(bits))], ["Sampel yang benar-benar berubah", angka(berubah)]],
                     tabel_sisip(contoh, "Byte rendah sampel")))

    keluar = io.BytesIO()
    with wave.open(keluar, "wb") as w:
        w.setparams(par)
        w.writeframes(bytes(bingkai))
    hasil = keluar.getvalue()
    L.append(langkah("Menyimpan sebagai WAV",
                     "Hasil disimpan sebagai WAV tanpa kompresi, sehingga nilai sampel tidak berubah lagi dan bit pesan tetap utuh.",
                     [["Format hasil", "WAV"], ["Ukuran asli", ukuran_teks(len(data))],
                      ["Ukuran hasil", ukuran_teks(len(hasil))]]))
    return hasil, ".wav", "audio/wav", "LSB pada sampel audio", L


def letak_komentar_zip(data):
    """Posisi angka panjang komentar (2 byte) di ujung berkas ZIP/DOCX/XLSX/PPTX, atau None."""
    if not data.startswith(b"PK\x03\x04"):
        return None
    awal = data.rfind(b"PK\x05\x06")
    if awal == -1 or awal + 22 > len(data):
        return None
    if awal + 22 + int.from_bytes(data[awal + 20:awal + 22], "little") != len(data):
        return None
    return awal + 20


def tempel_di_akhir(data, muatan):
    """Menempel data di akhir berkas. Pada ZIP dan dokumen Office, tambahan itu dicatat sebagai
    komentar ZIP. Tanpa catatan ini Word menganggap berkasnya rusak."""
    letak = letak_komentar_zip(data)
    if letak is None:
        return data + muatan
    panjang = int.from_bytes(data[letak:letak + 2], "little") + len(muatan)
    if panjang > 65535:
        raise ValueError("Pesan terlalu panjang untuk jenis berkas ini. Berkas ZIP dan dokumen Office hanya bisa menampung pesan sekitar 65.000 byte.")
    return data[:letak] + panjang.to_bytes(2, "little") + data[letak + 2:] + muatan


def sembunyi_akhir_berkas(data, pesan, nama, kategori, fmt, alasan):
    isi = pesan.encode("utf-8")
    muatan = EOF_AWAL + isi + EOF_AKHIR + str(len(isi)).zfill(EOF_ANGKA).encode()
    hasil = tempel_di_akhir(data, muatan)
    diubah = sum(x != y for x, y in zip(data[-65557:], hasil[max(0, len(data) - 65557):len(data)]))
    eks = os.path.splitext(nama)[1] or ""
    L = [
        langkah("Membaca berkas",
                alasan,
                [["Jenis", NAMA_KATEGORI[kategori]], ["Format", fmt], ["Ukuran", ukuran_teks(len(data))],
                 ["Metode", "Sisip di akhir berkas (EOF)"]]),
        langkah("Mengubah pesan menjadi byte",
                "Setiap karakter diubah menjadi kode UTF-8.",
                [["Jumlah karakter", angka(len(pesan))], ["Ukuran pesan", f"{angka(len(isi))} byte"]],
                contoh_biner(pesan)),
        langkah("Membungkus pesan dengan penanda",
                "Pesan diapit penanda awal dan penanda akhir, lalu panjang pesan ditulis paling belakang, supaya program bisa menemukannya kembali dengan tepat.",
                [["Penanda awal", EOF_AWAL.decode()], ["Penanda akhir", EOF_AKHIR.decode()],
                 ["Panjang pesan", f"{angka(len(isi))} byte"],
                 ["Total data yang ditambahkan", f"{angka(len(muatan))} byte"]]),
        langkah("Menempelkan di akhir berkas",
                "Data ditulis setelah byte terakhir berkas asli. Aplikasi pemutar atau pembuka berkas berhenti membaca di akhir data aslinya, jadi tambahan ini diabaikan dan berkas tetap bisa dibuka normal.",
                [["Posisi mulai", f"byte ke-{angka(len(data))}"], ["Isi asli yang diubah",
                                                                    f"{diubah} byte (catatan panjang komentar ZIP)" if diubah else "0 byte"]]),
        langkah("Menyimpan hasil",
                "Berkas disimpan dengan format yang sama dengan aslinya.",
                [["Format hasil", fmt], ["Ukuran asli", ukuran_teks(len(data))],
                 ["Ukuran hasil", ukuran_teks(len(hasil))]]),
    ]
    return hasil, eks, "application/octet-stream", "Sisip di akhir berkas (EOF)", L


def sembunyikan(data, nama, pesan):
    kategori, fmt = kenali_jenis(nama, data)
    if kategori == "gambar":
        try:
            hasil = sembunyi_lsb_gambar(data, pesan, fmt)
        except ValueError:
            raise
        except Exception:
            raise ValueError("Gambar tidak bisa dibuka. Pastikan berkasnya tidak rusak.")
    elif kategori == "audio-wav":
        try:
            hasil = sembunyi_lsb_wav(data, pesan)
        except ValueError:
            raise
        except Exception:
            hasil = sembunyi_akhir_berkas(
                data, pesan, nama, "audio", fmt,
                "Berkas WAV ini tidak memakai format PCM biasa, sehingga sampelnya tidak bisa diubah langsung. Pesan disisipkan di akhir berkas.")
    else:
        alasan = {
            "audio": f"Audio {fmt} menyimpan suara dalam bentuk terkompresi. Jika bit-nya diubah, suaranya rusak, sehingga pesan disisipkan di akhir berkas.",
            "video": f"Video {fmt} menyimpan gambar dalam bentuk terkompresi. Jika bit-nya diubah, videonya rusak, sehingga pesan disisipkan di akhir berkas.",
            "file": "Isi berkas ini punya struktur yang tidak boleh diubah, sehingga pesan disisipkan di akhir berkas.",
        }[kategori]
        hasil = sembunyi_akhir_berkas(data, pesan, nama, kategori, fmt, alasan)
    return (kategori,) + hasil


# ====================== MEMBACA ======================

def tabel_baca(nilai_awal, satuan):
    """Tabel contoh: 8 nilai pertama, LSB-nya, dan karakter yang terbentuk."""
    bit = [str(v & 1) for v in nilai_awal[:8]]
    kode = int("".join(bit), 2) if len(bit) == 8 else 0
    huruf = chr(kode) if 32 <= kode < 127 else "(bukan huruf biasa)"
    return {"kepala": [satuan, "Bit terakhir"], "baris": [[str(v), b] for v, b in zip(nilai_awal[:8], bit)]}, \
        "".join(bit), kode, huruf


def baca_akhir_berkas(data):
    # format sekarang: panjang pesan ada di ujung berkas, jadi isi pesan boleh apa saja
    ekor = data[-EOF_ANGKA:]
    if len(ekor) == EOF_ANGKA and ekor.isdigit():
        akhir = len(data) - EOF_ANGKA - len(EOF_AKHIR)
        awal = akhir - int(ekor) - len(EOF_AWAL)
        if awal >= 0 and data.startswith(EOF_AKHIR, akhir) and data.startswith(EOF_AWAL, awal):
            return awal, data[awal + len(EOF_AWAL):akhir]

    # format lama: hanya diapit dua penanda
    awal = data.rfind(EOF_AWAL)
    if awal == -1:
        return None
    akhir = data.find(EOF_AKHIR, awal)
    if akhir == -1:
        return None
    return awal, data[awal + len(EOF_AWAL):akhir]


def baca(data, nama):
    kategori, fmt = kenali_jenis(nama, data)
    L = []
    pesan = None
    metode = None

    if kategori == "gambar":
        try:
            img = Image.open(io.BytesIO(data))
            lebar, tinggi = img.size
            nilai = img.convert("RGB").tobytes()
        except Exception:
            raise ValueError("Gambar tidak bisa dibuka. Pastikan berkasnya tidak rusak.")
        L.append(langkah("Membaca gambar",
                         "Gambar dibuka dan diurai menjadi nilai warna merah, hijau, dan biru.",
                         [["Format", fmt], ["Resolusi", f"{lebar} × {tinggi} piksel"],
                          ["Jumlah nilai warna", angka(len(nilai))]]))
        tabel, bit, kode, huruf = tabel_baca(nilai, "Nilai warna")
        L.append(langkah("Mengambil bit terakhir (LSB)",
                         "Bit terakhir dari setiap nilai warna dikumpulkan secara berurutan.", None, tabel))
        L.append(langkah("Menggabungkan per 8 bit",
                         "Setiap 8 bit digabung menjadi 1 byte, lalu diubah kembali menjadi karakter.",
                         [["8 bit pertama", bit], ["Nilai desimal", str(kode)], ["Karakter", huruf]]))
        mentah, lama = baca_lsb(nilai)
        if mentah is not None:
            pesan = mentah
            metode = "LSB pada piksel gambar"
            L.append(langkah_baca_lsb(mentah, lama))

    elif kategori == "audio-wav":
        try:
            with wave.open(io.BytesIO(data), "rb") as w:
                par = w.getparams()
                bingkai = w.readframes(par.nframes)
            rendah = bingkai[0::par.sampwidth]
            L.append(langkah("Membaca audio",
                             "Berkas WAV dibuka dan diurai menjadi sampel suara.",
                             [["Format", "WAV (PCM)"], ["Kanal", str(par.nchannels)],
                              ["Sample rate", f"{angka(par.framerate)} Hz"], ["Jumlah sampel", angka(len(rendah))]]))
            tabel, bit, kode, huruf = tabel_baca(rendah, "Byte rendah sampel")
            L.append(langkah("Mengambil bit terakhir (LSB)",
                             "Bit terakhir dari setiap sampel dikumpulkan secara berurutan.", None, tabel))
            L.append(langkah("Menggabungkan per 8 bit",
                             "Setiap 8 bit digabung menjadi 1 byte, lalu diubah kembali menjadi karakter.",
                             [["8 bit pertama", bit], ["Nilai desimal", str(kode)], ["Karakter", huruf]]))
            mentah, lama = baca_lsb(rendah)
            if mentah is not None:
                pesan = mentah
                metode = "LSB pada sampel audio"
                L.append(langkah_baca_lsb(mentah, lama))
        except (wave.Error, EOFError):
            L.append(langkah("Membaca audio",
                             "Berkas WAV ini tidak memakai format PCM biasa, sehingga pencarian dilakukan di akhir berkas.",
                             [["Format", fmt], ["Ukuran", ukuran_teks(len(data))]]))
    else:
        L.append(langkah("Membaca berkas",
                         "Berkas jenis ini tidak memakai metode LSB, sehingga pesan dicari di akhir berkas.",
                         [["Jenis", NAMA_KATEGORI[kategori]], ["Format", fmt], ["Ukuran", ukuran_teks(len(data))]]))

    if pesan is None:
        temuan = baca_akhir_berkas(data)
        L.append(langkah("Mencari penanda di akhir berkas",
                         f"Program mencari penanda {EOF_AWAL.decode()} dan {EOF_AKHIR.decode()} dari bagian belakang berkas.",
                         [["Penanda", "ditemukan" if temuan else "tidak ditemukan"]]))
        if temuan:
            awal, isi = temuan
            pesan = isi
            metode = "Sisip di akhir berkas (EOF)"
            L.append(langkah("Mengambil isi di antara dua penanda",
                             "Byte di antara penanda awal dan penanda akhir diubah kembali menjadi karakter.",
                             [["Posisi penanda awal", f"byte ke-{angka(awal)}"],
                              ["Panjang pesan", f"{angka(len(isi))} byte"]]))

    if pesan is None:
        L.append(langkah("Hasil", "Tidak ada penanda pesan di berkas ini, jadi berkas ini tidak berisi pesan tersembunyi.", None))
        return {"ditemukan": False, "langkah": L, "jenis": NAMA_KATEGORI[kategori], "format": fmt}

    teks = pesan.decode("utf-8", errors="replace")
    L.append(langkah("Pesan berhasil dibaca",
                     "Rangkaian byte diubah kembali menjadi teks dengan aturan UTF-8.",
                     [["Jumlah karakter", angka(len(teks))], ["Metode yang dipakai", metode]]))
    return {"ditemukan": True, "pesan": teks, "metode": metode, "langkah": L,
            "jenis": NAMA_KATEGORI[kategori], "format": fmt}


# ====================== MEMBANDINGKAN ======================

def ke_data_url(img):
    wadah = io.BytesIO()
    img.save(wadah, "PNG")
    return "data:image/png;base64," + base64.b64encode(wadah.getvalue()).decode()


def gambar_kotak(potong):
    """Menggambar deretan nilai sebagai kotak, 40 per baris. Warna tua = berubah."""
    kolom, sel, jarak = 40, 14, 1
    baris = (len(potong) + kolom - 1) // kolom
    gambar = Image.new("RGB", (kolom * sel + jarak, baris * sel + jarak), "#FFFFFF")
    kuas = ImageDraw.Draw(gambar)
    for i, v in enumerate(potong):
        x, y = (i % kolom) * sel + jarak, (i // kolom) * sel + jarak
        kuas.rectangle((x, y, x + sel - jarak - 1, y + sel - jarak - 1), fill="#C2255C" if v else "#FFE1EA")
    return gambar


def buat_peta(gabung, kotak):
    """Membuat dua gambar dari topeng perubahan:
    - letak: seluruh gambar diperkecil, daerah yang berubah diberi kotak
    - besar: potongan daerah yang berubah, diperbesar supaya tiap piksel terlihat"""
    lebar, tinggi = gabung.size
    topeng = gabung.point(lambda v: 255 if v else 0)

    skala = min(1.0, 420 / max(lebar, tinggi))
    kecil = topeng
    if skala < 1.0:
        ukuran = (max(1, round(lebar * skala)), max(1, round(tinggi * skala)))
        kecil = topeng.resize(ukuran, Image.Resampling.BOX).point(lambda v: 255 if v else 0)
    letak = ImageOps.colorize(kecil, black="#FFE9F0", white="#C2255C")
    gambar = ImageDraw.Draw(letak)
    x0, y0, x1, y1 = [round(v * skala) for v in kotak]
    gambar.rectangle((max(0, x0 - 3), max(0, y0 - 3), min(letak.width - 1, x1 + 3), min(letak.height - 1, y1 + 3)),
                     outline="#C2255C", width=2)

    # potongan yang diperbesar: 200 piksel pertama mulai dari piksel pertama yang berubah,
    # dibaca berurutan dari kiri ke kanan, lalu digambar 40 kotak per baris
    px0, py0 = kotak[0], kotak[1]
    isi = topeng.tobytes()
    mulai = py0 * lebar + px0
    potong = isi[mulai:mulai + 200]
    return {"letak": ke_data_url(letak), "besar": ke_data_url(gambar_kotak(potong)), "lebar": False,
            "alt_letak": "Letak piksel yang berubah pada gambar",
            "ket_letak": "Letak perubahan pada seluruh gambar. Daerah yang berubah ditandai kotak.",
            "alt_besar": "Piksel yang berubah, diperbesar",
            "ket_besar": f"Diperbesar: {len(potong)} piksel berurutan mulai dari piksel ke-{px0 + 1} pada baris ke-{py0 + 1}, "
                         "dibaca dari kiri ke kanan. Satu kotak adalah satu piksel. "
                         "Warna tua berarti berubah, warna muda berarti tetap."}


def buat_peta_wav(fa, fb, par):
    """Peta perubahan untuk WAV: 200 sampel mulai dari sampel pertama yang berubah."""
    sw = par.sampwidth
    jumlah = len(fa) // sw
    awal = next(i for i, (x, y) in enumerate(zip(fa, fb)) if x != y) // sw
    potong = [fa[i * sw:(i + 1) * sw] != fb[i * sw:(i + 1) * sw] for i in range(awal, min(jumlah, awal + 200))]
    return {"letak": None, "besar": ke_data_url(gambar_kotak(potong)), "lebar": True,
            "alt_besar": "Sampel yang berubah, diperbesar",
            "ket_besar": f"Diperbesar: {len(potong)} sampel berurutan mulai dari sampel ke-{angka(awal + 1)}, "
                         "dibaca dari kiri ke kanan. Satu kotak adalah satu sampel. "
                         "Warna tua berarti berubah, warna muda berarti tetap."}


def buat_peta_akhir(panjang_asli, panjang_tambahan):
    """Peta perubahan untuk metode sisip akhir berkas:
    - letak: satu batang yang mewakili seluruh berkas, data tambahan di ujung kanan
    - besar: byte di sekitar batas antara isi asli dan data tambahan"""
    lebar, tinggi = 860, 60
    sebenarnya = lebar * panjang_tambahan / (panjang_asli + panjang_tambahan)
    ujung = max(8, round(sebenarnya))
    letak = Image.new("RGB", (lebar, tinggi), "#FFD3E0")
    ImageDraw.Draw(letak).rectangle((lebar - ujung, 0, lebar - 1, tinggi - 1), fill="#C2255C")

    sebelum = min(40, panjang_asli)
    sesudah = min(160, panjang_tambahan)
    ket = ("Seluruh isi berkas, dari byte pertama (kiri) sampai byte terakhir (kanan). "
           "Warna muda adalah isi asli yang tetap utuh, warna tua di ujung kanan adalah data tambahan.")
    if sebenarnya < 8:
        ket += " Bagian warna tua digambar lebih lebar dari ukuran sebenarnya supaya terlihat."
    return {"letak": ke_data_url(letak), "besar": ke_data_url(gambar_kotak([False] * sebelum + [True] * sesudah)),
            "lebar": True,
            "alt_letak": "Letak data tambahan di akhir berkas",
            "ket_letak": ket,
            "alt_besar": "Byte di sekitar akhir berkas asli, diperbesar",
            "ket_besar": f"Diperbesar: {sebelum} byte terakhir isi asli (warna muda), lalu {sesudah} byte "
                         f"{'pertama ' if sesudah < panjang_tambahan else ''}data tambahan (warna tua). Satu kotak adalah satu byte."}


def bandingkan(data_a, nama_a, data_b, nama_b, gambar_b=None):
    """gambar_b diisi jika berkas hasil terlalu besar untuk ikut dikirim. Isinya:
    format, mode, ukuran berkas (byte), resolusi, dan img (None jika resolusinya berbeda)."""
    kat_a, fmt_a = kenali_jenis(nama_a, data_a)
    if gambar_b:
        kat_b, fmt_b, panjang_b = "gambar", gambar_b["format"], gambar_b["panjang"]
    else:
        kat_b, fmt_b = kenali_jenis(nama_b, data_b)
        panjang_b = len(data_b)

    prop = []

    def tambah(nama, a, b, catatan=""):
        prop.append({"nama": nama, "asli": a, "hasil": b, "berubah": a != b, "catatan": catatan})

    ringkasan = []
    kesimpulan = []
    peta = None

    tambah("Nama berkas", nama_a, nama_b)
    tambah("Jenis berkas", NAMA_KATEGORI[kat_a], NAMA_KATEGORI[kat_b])
    tambah("Format", fmt_a, fmt_b)
    selisih = panjang_b - len(data_a)
    tanda = "+" if selisih > 0 else ("−" if selisih < 0 else "")
    tambah("Ukuran berkas", ukuran_teks(len(data_a)), ukuran_teks(panjang_b),
           f"{tanda}{ukuran_teks(abs(selisih))}" if selisih else "")
    prop[-1]["berubah"] = selisih != 0     # pakai ukuran byte sebenarnya, bukan teks yang dibulatkan

    identik = not gambar_b and data_a == data_b
    ditambah_di_akhir = not gambar_b and (not identik) and len(data_b) > len(data_a) and data_b.startswith(data_a)
    komentar_zip = False
    if not gambar_b and not identik and not ditambah_di_akhir and len(data_b) > len(data_a):
        # ZIP dan dokumen Office: sama persis kecuali 2 byte pencatat panjang komentar
        letak = letak_komentar_zip(data_a)
        if letak is not None and data_b[:letak] == data_a[:letak] and data_b[letak + 2:len(data_a)] == data_a[letak + 2:]:
            ditambah_di_akhir = komentar_zip = True

    if identik:
        ringkasan.append({"label": "Hasil perbandingan", "nilai": "Identik", "ket": "tidak ada satu byte pun yang berbeda"})
        kesimpulan.append("Kedua berkas identik. Tidak ada pesan yang disisipkan, atau berkas yang dibandingkan adalah berkas yang sama.")

    # ---------- dua-duanya gambar ----------
    elif kat_a == "gambar" and kat_b == "gambar":
        try:
            img_a, info_a = buka_gambar(data_a)
            uk_a, mode_a = img_a.size, info_a["mode"]
            if gambar_b:
                img_b, uk_b, mode_b = gambar_b["img"], gambar_b["resolusi"], gambar_b["mode"]
            else:
                img_b, info_b = buka_gambar(data_b)
                uk_b, mode_b = img_b.size, info_b["mode"]
        except Exception:
            raise ValueError("Salah satu gambar tidak bisa dibuka.")
        tambah("Resolusi", f"{uk_a[0]} × {uk_a[1]} piksel", f"{uk_b[0]} × {uk_b[1]} piksel")
        tambah("Jumlah piksel", angka(uk_a[0] * uk_a[1]), angka(uk_b[0] * uk_b[1]))
        tambah("Mode warna", mode_a, mode_b)

        if fmt_a != fmt_b:
            kesimpulan.append(f"Format berubah dari {fmt_a} menjadi {fmt_b}. Hasil steganografi LSB disimpan sebagai PNG karena PNG lossless, sehingga bit pesan tidak rusak.")
        if uk_a == uk_b:
            # transparansi dibandingkan terpisah, karena perhitungan di bawah hanya melihat warna
            alfa_a = img_a.convert("RGBA").getchannel("A")
            alfa_b = img_b.convert("RGBA").getchannel("A")
            if img_a.mode == "RGBA" or img_b.mode == "RGBA":
                alfa_beda = uk_a[0] * uk_a[1] - ImageChops.difference(alfa_a, alfa_b).histogram()[0]
                prop.append({"nama": "Transparansi", "asli": "ada" if img_a.mode == "RGBA" else "tidak ada",
                             "hasil": "ada" if img_b.mode == "RGBA" else "tidak ada",
                             "berubah": alfa_beda > 0, "catatan": ""})
                if alfa_beda:
                    ringkasan.append({"label": "Transparansi yang berubah", "nilai": angka(alfa_beda),
                                      "ket": f"dari {angka(uk_a[0] * uk_a[1])} piksel"})
                    kesimpulan.append(f"Transparansi berubah pada {angka(alfa_beda)} piksel, jadi tampilan kedua gambar bisa terlihat berbeda walaupun nilai PSNR-nya tinggi. PSNR hanya menghitung warna merah, hijau, dan biru.")
            kesimpulan.append(f"Resolusi tidak berubah ({uk_a[0]} × {uk_a[1]} piksel). Penyisipan pesan tidak menambah atau mengurangi piksel.")
            a = img_a.convert("RGB")
            b = img_b.convert("RGB")
            beda = ImageChops.difference(a, b)
            hist = beda.histogram()
            total = uk_a[0] * uk_a[1] * 3
            per_kanal = [uk_a[0] * uk_a[1] - hist[k * 256] for k in range(3)]
            nilai_berubah = sum(per_kanal)
            maks = max((i % 256 for i, c in enumerate(hist) if c), default=0)
            jumlah_kuadrat = sum(c * (i % 256) ** 2 for i, c in enumerate(hist))
            mse = jumlah_kuadrat / total
            r, g, bb = beda.split()
            gabung = ImageChops.lighter(ImageChops.lighter(r, g), bb)
            piksel_berubah = uk_a[0] * uk_a[1] - gabung.histogram()[0]
            kotak = gabung.getbbox()

            persen = nilai_berubah / total * 100
            ringkasan.append({"label": "Piksel yang berubah", "nilai": angka(piksel_berubah),
                              "ket": f"dari {angka(uk_a[0] * uk_a[1])} piksel"})
            ringkasan.append({"label": "Nilai warna yang berubah", "nilai": angka(nilai_berubah),
                              "ket": f"{persen:.4f}% dari seluruh nilai".replace(".", ",")})
            ringkasan.append({"label": "Perubahan terbesar", "nilai": f"{maks} tingkat",
                              "ket": "dari 255 tingkat warna"})
            if mse == 0:
                ringkasan.append({"label": "PSNR", "nilai": "tak hingga", "ket": "piksel sama persis"})
            else:
                psnr = 10 * math.log10(255 * 255 / mse)
                ringkasan.append({"label": "PSNR", "nilai": f"{psnr:.2f} dB".replace(".", ","),
                                  "ket": "makin tinggi, makin mirip"})

            if nilai_berubah == 0:
                kesimpulan.append("Nilai piksel kedua gambar sama persis. Perbedaan berkas hanya ada pada cara penyimpanannya (format atau data tambahan), bukan pada gambarnya.")
            else:
                kesimpulan.append(f"Hanya {angka(nilai_berubah)} dari {angka(total)} nilai warna yang berubah: "
                                  f"{angka(per_kanal[0])} nilai merah, {angka(per_kanal[1])} nilai hijau, dan {angka(per_kanal[2])} nilai biru.")
                if maks <= 1:
                    kesimpulan.append("Perubahan terbesar hanya 1 tingkat warna. Ini menunjukkan bahwa yang diubah hanya bit terakhir (LSB), sesuai cara kerja metode LSB.")
                else:
                    kesimpulan.append(f"Perubahan terbesar mencapai {maks} tingkat warna. Ini lebih besar daripada perubahan LSB (1 tingkat), jadi kemungkinan gambar asli berformat lossy seperti JPEG, atau gambar sudah diolah dengan cara lain.")
                if kotak:
                    letak = (f"baris piksel ke-{kotak[1] + 1}" if kotak[3] - kotak[1] == 1
                             else f"baris piksel ke-{kotak[1] + 1} sampai ke-{kotak[3]}")
                    kesimpulan.append(f"Perubahan hanya terjadi pada {letak} dari {uk_a[1]} baris, karena pesan disisipkan berurutan mulai dari piksel pertama di kiri atas.")
                if mse and 10 * math.log10(255 * 255 / mse) >= 40:
                    kesimpulan.append("Nilai PSNR di atas 40 dB umumnya berarti perbedaan kedua gambar tidak dapat dilihat mata.")

                # peta perubahan: letak perubahan pada gambar + potongan yang diperbesar
                peta = buat_peta(gabung, kotak)
        else:
            kesimpulan.append("Resolusi kedua gambar berbeda, sehingga piksel tidak bisa dibandingkan satu per satu. Steganografi LSB tidak mengubah resolusi, jadi kemungkinan kedua gambar ini bukan pasangan asli dan hasil.")

    # ---------- dua-duanya WAV ----------
    elif kat_a == "audio-wav" and kat_b == "audio-wav" and not ditambah_di_akhir:
        try:
            with wave.open(io.BytesIO(data_a), "rb") as w:
                pa = w.getparams()
                fa = w.readframes(pa.nframes)
            with wave.open(io.BytesIO(data_b), "rb") as w:
                pb = w.getparams()
                fb = w.readframes(pb.nframes)
        except Exception:
            raise ValueError("Salah satu berkas WAV tidak bisa dibuka.")
        tambah("Kanal", str(pa.nchannels), str(pb.nchannels))
        tambah("Sample rate", f"{angka(pa.framerate)} Hz", f"{angka(pb.framerate)} Hz")
        tambah("Kedalaman bit", f"{pa.sampwidth * 8} bit", f"{pb.sampwidth * 8} bit")
        tambah("Durasi", f"{pa.nframes / pa.framerate:.2f} detik".replace(".", ","),
               f"{pb.nframes / pb.framerate:.2f} detik".replace(".", ","))
        tambah("Jumlah sampel", angka(len(fa) // pa.sampwidth), angka(len(fb) // pb.sampwidth))
        if pa[:3] == pb[:3] and len(fa) == len(fb):
            sw = pa.sampwidth
            rendah_beda = sum(1 for x, y in zip(fa[0::sw], fb[0::sw]) if x != y)
            byte_beda = sum(1 for x, y in zip(fa, fb) if x != y)
            hanya_lsb = all((x ^ y) <= 1 for x, y in zip(fa[0::sw], fb[0::sw]) if x != y) and byte_beda == rendah_beda
            jumlah = len(fa) // sw
            ringkasan.append({"label": "Sampel yang berubah", "nilai": angka(rendah_beda), "ket": f"dari {angka(jumlah)} sampel"})
            ringkasan.append({"label": "Persentase berubah", "nilai": f"{rendah_beda / jumlah * 100:.4f}%".replace(".", ","), "ket": "dari seluruh sampel"})
            ringkasan.append({"label": "Perubahan terbesar", "nilai": "1 tingkat" if hanya_lsb else "lebih dari 1", "ket": f"dari {angka(2 ** (sw * 8))} tingkat"})
            kesimpulan.append("Durasi, sample rate, dan jumlah kanal tidak berubah. Penyisipan pesan tidak menambah atau mengurangi sampel.")
            kesimpulan.append(f"Hanya {angka(rendah_beda)} dari {angka(jumlah)} sampel yang berubah.")
            if hanya_lsb and rendah_beda:
                kesimpulan.append("Setiap sampel yang berubah hanya bergeser 1 tingkat. Ini menunjukkan bahwa yang diubah hanya bit terakhir (LSB), dan perubahan sekecil itu tidak terdengar.")
            if fa != fb:
                peta = buat_peta_wav(fa, fb, pa)
        else:
            kesimpulan.append("Pengaturan kedua audio berbeda, sehingga sampel tidak bisa dibandingkan satu per satu.")

    # ---------- jenis lain / campuran ----------
    if not identik and not (kat_a == "gambar" and kat_b == "gambar"):
        if ditambah_di_akhir:
            tambahan = data_b[len(data_a):]
            ada_penanda = tambahan.startswith(EOF_AWAL)
            ringkasan.append({"label": "Isi asli yang berubah", "nilai": "2 byte" if komentar_zip else "0 byte",
                              "ket": "hanya catatan panjang komentar ZIP" if komentar_zip else "isi asli tetap utuh"})
            ringkasan.append({"label": "Data yang ditambahkan", "nilai": f"{angka(len(tambahan))} byte", "ket": "di akhir berkas"})
            ringkasan.append({"label": "Posisi tambahan", "nilai": f"byte ke-{angka(len(data_a))}", "ket": "setelah byte terakhir berkas asli"})
            tambah("Penanda pesan di akhir berkas", "tidak ada", "ada" if ada_penanda else "tidak ada")
            peta = buat_peta_akhir(len(data_a), len(tambahan))
            if komentar_zip:
                kesimpulan.append("Isi dokumen tidak berubah. Yang berubah hanya 2 byte pencatat panjang komentar ZIP, supaya data tambahan dianggap komentar dan berkas tetap bisa dibuka.")
            else:
                kesimpulan.append(f"Seluruh {angka(len(data_a))} byte isi asli tidak berubah sama sekali.")
            kesimpulan.append(f"Ada {angka(len(tambahan))} byte data yang ditambahkan setelah akhir berkas asli. Inilah tempat pesan disimpan pada metode sisip akhir berkas.")
            kesimpulan.append("Karena isi aslinya utuh, berkas tetap bisa dibuka seperti biasa. Kelemahannya, ukuran berkas bertambah, sehingga perubahan lebih mudah diketahui daripada metode LSB.")
        elif not (kat_a == "audio-wav" and kat_b == "audio-wav"):
            n = min(len(data_a), len(data_b))
            beda = sum(1 for x, y in zip(data_a, data_b) if x != y)
            ringkasan.append({"label": "Byte yang berbeda", "nilai": angka(beda), "ket": f"dari {angka(n)} byte yang dibandingkan"})
            if len(data_a) != len(data_b):
                ringkasan.append({"label": "Selisih ukuran", "nilai": ukuran_teks(abs(selisih)), "ket": "panjang berkas berbeda"})
            kesimpulan.append("Kedua berkas berbeda di banyak tempat dan bukan hanya di bagian akhir, jadi kemungkinan keduanya bukan pasangan asli dan hasil.")

    return {"properti": prop, "ringkasan": ringkasan, "kesimpulan": kesimpulan, "peta": peta,
            "identik": identik}


# ====================== ALAMAT (ROUTE) ======================

def ambil_berkas(kunci):
    berkas = request.files.get(kunci)
    if berkas is None or berkas.filename == "":
        return None, None
    return berkas.filename, berkas.read()


def buka_kompresi(kiriman, n):
    """Membuka data zlib yang panjang aslinya harus tepat n byte."""
    data = zlib.decompressobj().decompress(kiriman, n + 1)
    if len(data) != n:
        raise ValueError
    return data


def gambar_dari_selisih(data_a):
    """Untuk gambar besar: menyusun ulang piksel gambar hasil dari piksel gambar asli
    + selisih pikselnya (XOR, dikompres zlib)."""
    try:
        gambar_a, _ = buka_gambar(data_a)
    except Exception:
        raise ValueError("Salah satu gambar tidak bisa dibuka.")
    try:
        f = request.form
        ukuran = (int(f["lebar"]), int(f["tinggi"]))
        hasil = {"format": f["format"][:20], "mode": f["mode"][:20], "panjang": int(f["panjang_hasil"]),
                 "resolusi": ukuran, "img": None}
        if ukuran == gambar_a.size:
            mode = "RGBA" if f["kanal"] == "4" else "RGB"
            piksel_a = gambar_a.convert(mode).tobytes()
            _, kiriman = ambil_berkas("selisih_piksel")
            n = len(piksel_a)
            selisih = buka_kompresi(kiriman, n)
            piksel_b = (int.from_bytes(piksel_a, "big") ^ int.from_bytes(selisih, "big")).to_bytes(n, "big")
            hasil["img"] = Image.frombytes(mode, ukuran, piksel_b)
        return hasil
    except (KeyError, ValueError, TypeError, zlib.error):
        raise ValueError("Data gambar hasil tidak lengkap. Coba bandingkan sekali lagi.")


def susun_dari_selisih(data_a):
    """Menyusun ulang berkas hasil dari berkas asli + selisihnya (XOR, dikompres zlib)."""
    _, kiriman = ambil_berkas("selisih")
    batas = BATAS_MB * 1024 * 1024
    try:
        panjang = int(request.form.get("panjang_hasil", ""))
        if not 0 < panjang <= batas or len(data_a) > batas:
            raise ValueError
        n = max(len(data_a), panjang)
        selisih = buka_kompresi(kiriman, n)
    except (ValueError, TypeError, zlib.error):
        raise ValueError("Data berkas hasil tidak lengkap. Coba bandingkan sekali lagi.")
    a = int.from_bytes(data_a.ljust(n, b"\0"), "big")
    return (a ^ int.from_bytes(selisih, "big")).to_bytes(n, "big")[:panjang]


@app.route("/")
def beranda():
    return HALAMAN.replace("__BATAS_MB__", str(BATAS_MB))


@app.route("/api/sembunyikan", methods=["POST"])
def api_sembunyikan():
    try:
        nama, data = ambil_berkas("berkas")
        if nama is None:
            nama, data = ambil_berkas("gambar")      # nama lama, tetap diterima
        # formulir web mengubah Enter menjadi \r\n, dikembalikan supaya jumlah karakternya sama
        pesan = request.form.get("pesan", "").replace("\r\n", "\n")
        if nama is None:
            return jsonify({"error": "Belum ada berkas yang dipilih."}), 400
        if not pesan.strip():
            return jsonify({"error": "Pesan tidak boleh kosong."}), 400

        kategori, hasil, eks, mime, metode, L = sembunyikan(data, nama, pesan)

        # hasil yang melebihi batas tidak akan bisa dibaca atau dibandingkan lagi, jadi ditolak sejak awal
        if len(hasil) > BATAS_MB * 1024 * 1024:
            return jsonify({"error": f"Berkas hasil berukuran {ukuran_teks(len(hasil))} ({angka(len(hasil))} byte), melebihi batas {BATAS_MB} MB, sehingga nanti tidak bisa dibaca lagi. "
                                     "Gunakan berkas yang lebih kecil. Untuk gambar, hasil PNG bisa jauh lebih besar daripada JPG aslinya."}), 413

        nama_hasil = os.path.splitext(nama)[0] + "_stego" + eks
        info = {"langkah": L, "metode": metode, "jenis": NAMA_KATEGORI[kategori],
                "peringatan": [x["peringatan"] for x in L if "peringatan" in x]}
        jawab = Response(hasil, mimetype=mime)
        jawab.headers["X-Proses"] = base64.b64encode(json.dumps(info, ensure_ascii=False).encode("utf-8")).decode()
        jawab.headers["X-Nama-Hasil"] = quote(nama_hasil)
        return jawab
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Terjadi kesalahan: {e}"}), 500


@app.route("/api/baca", methods=["POST"])
def api_baca():
    try:
        nama, data = ambil_berkas("berkas")
        if nama is None:
            nama, data = ambil_berkas("gambar")
        if nama is None:
            return jsonify({"error": "Belum ada berkas yang dipilih."}), 400
        return jsonify(baca(data, nama))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Terjadi kesalahan: {e}"}), 500


@app.route("/api/piksel", methods=["POST"])
def api_piksel():
    """Mengubah gambar apa pun menjadi PNG RGB/RGBA biasa, supaya browser bisa
    menghitung selisih piksel untuk gambar yang terlalu besar dikirim berdua."""
    nama, data = ambil_berkas("berkas")
    if nama is None:
        return jsonify({"error": "Belum ada berkas yang dipilih."}), 400
    try:
        img, info = buka_gambar(data)
        keluar = io.BytesIO()
        img.save(keluar, "PNG")
    except Exception:
        return jsonify({"error": "Salah satu gambar tidak bisa dibuka."}), 400
    if keluar.tell() > (BATAS_MB + 0.3) * 1024 * 1024:
        return jsonify({"error": "Gambar ini terlalu besar untuk dibandingkan. Gunakan gambar dengan resolusi lebih kecil."}), 413
    jawab = Response(keluar.getvalue(), mimetype="image/png")
    jawab.headers["X-Format"] = kenali_jenis(nama, data)[1]
    jawab.headers["X-Mode"] = info["mode"]
    return jawab


@app.route("/api/bandingkan", methods=["POST"])
def api_bandingkan():
    try:
        nama_a, data_a = ambil_berkas("asli")
        if nama_a is not None and "lebar" in request.form:
            gambar_b = gambar_dari_selisih(data_a)
            return jsonify(bandingkan(data_a, nama_a, None, request.form.get("nama_hasil") or "hasil", gambar_b))
        if nama_a is not None and "selisih" in request.files:
            nama_b, data_b = request.form.get("nama_hasil") or "hasil", susun_dari_selisih(data_a)
        else:
            nama_b, data_b = ambil_berkas("hasil")
        if nama_a is None or nama_b is None:
            return jsonify({"error": "Pilih dua berkas: berkas asli dan berkas hasil."}), 400
        return jsonify(bandingkan(data_a, nama_a, data_b, nama_b))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Terjadi kesalahan: {e}"}), 500


@app.errorhandler(413)
def terlalu_besar(_):
    return jsonify({"error": f"Berkas terlalu besar. Batas ukuran adalah {BATAS_MB} MB."}), 413


# ====================== HALAMAN WEB ======================

HALAMAN = r'''<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Steganografi Kelompok 6 - Sembunyikan Pesan Kamu</title>
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }

  :root {
    --pink: #FF8FB1;
    --pink-tua: #F06595;
    --pink-tombol: #D6336C;   /* cukup gelap untuk teks putih (kontras 4,6:1) */
    --pink-gelap: #C2255C;
    --pink-muda: #FFE3EC;
    --pink-pucat: #FFF5F8;
    --garis: #FFC2D4;
    --teks: #3A2230;
    --teks-redup: #7B5266;
    --putih: #ffffff;
    --hijau: #2B8A3E;
    --bayang: 0 6px 20px rgba(240, 101, 149, 0.15);
  }

  body {
    font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
    background: #FFDCE4;
    min-height: 100vh;
    padding: 24px 16px 48px;
    color: var(--teks);
    line-height: 1.5;
  }

  .wadah { max-width: 980px; margin: 0 auto; }

  header { text-align: center; margin-bottom: 22px; }
  header h1 { font-size: 2.1em; color: var(--pink-gelap); letter-spacing: -0.5px; }
  header p { color: var(--teks-redup); margin-top: 4px; }

  /* ---------- tab ---------- */
  .tab-baris { display: flex; gap: 8px; justify-content: center; flex-wrap: wrap; margin-bottom: 18px; }
  .tab {
    border: 2px solid var(--pink); background: var(--putih); color: var(--pink-gelap);
    font: inherit; font-weight: 700; padding: 10px 22px; border-radius: 999px; cursor: pointer;
    transition: background .15s, color .15s;
  }
  .tab:hover { background: var(--pink-muda); }
  .tab[aria-selected="true"] { background: var(--pink-tombol); border-color: var(--pink-tombol); color: var(--putih); }
  .tab:focus-visible, button:focus-visible, a:focus-visible, textarea:focus-visible {
    outline: 3px solid var(--pink-gelap); outline-offset: 2px;
  }

  .panel { display: none; }
  .panel.aktif { display: block; }

  .kartu {
    background: var(--putih); border-radius: 20px; padding: 26px; box-shadow: var(--bayang); margin-bottom: 18px;
  }
  .kartu h2 { color: var(--pink-gelap); font-size: 1.35em; margin-bottom: 4px; }
  .kartu > .ket { color: var(--teks-redup); margin-bottom: 18px; }

  .judul-langkah { font-weight: 700; color: var(--pink-gelap); margin: 18px 0 8px; }
  .judul-langkah:first-of-type { margin-top: 0; }

  /* ---------- pemilih berkas ---------- */
  .pemilih input[type=file] { position: absolute; width: 1px; height: 1px; opacity: 0; pointer-events: none; }
  .zona {
    display: block; border: 2px dashed var(--pink); border-radius: 16px; background: var(--pink-pucat);
    padding: 22px 16px; text-align: center; cursor: pointer; transition: background .15s, border-color .15s;
  }
  .zona:hover, .zona.seret { background: var(--pink-muda); border-color: var(--pink-tua); }
  .pemilih input[type=file]:focus-visible + .zona { outline: 3px solid var(--pink-gelap); outline-offset: 2px; }
  .zona strong { display: block; color: var(--pink-gelap); font-size: 1.05em; }
  .zona span { color: var(--teks-redup); font-size: .9em; }

  .muat { display: none; margin-top: 12px; }
  .muat.aktif { display: block; }
  .muat .teks-muat { font-size: .9em; color: var(--teks-redup); margin-bottom: 6px; display: flex; justify-content: space-between; }
  .batang { height: 10px; background: var(--pink-muda); border-radius: 999px; overflow: hidden; }
  .batang i { display: block; height: 100%; width: 0%; background: linear-gradient(90deg, var(--pink), var(--pink-tua)); border-radius: 999px; transition: width .25s ease; }

  .pratinjau { display: none; margin-top: 12px; border: 1px solid var(--garis); border-radius: 16px; overflow: hidden; background: var(--pink-pucat); }
  .pratinjau.aktif { display: block; }
  .pratinjau .media { display: flex; align-items: center; justify-content: center; background: #fff; min-height: 90px; padding: 10px; }
  .pratinjau img, .pratinjau video { max-width: 100%; max-height: 260px; border-radius: 10px; display: block; }
  .pratinjau audio { width: 100%; }
  .ikon-file {
    width: 78px; height: 96px; border-radius: 10px; background: var(--pink-muda); border: 2px solid var(--garis);
    display: flex; align-items: flex-end; justify-content: center; padding-bottom: 12px;
    font-weight: 800; color: var(--pink-gelap); font-size: .85em; letter-spacing: .5px;
  }
  .info-berkas { padding: 10px 14px; display: flex; flex-wrap: wrap; gap: 6px 8px; align-items: center; }
  .info-berkas .nama { font-weight: 700; flex: 1 1 100%; word-break: break-all; }
  .cip { font-size: .8em; background: var(--putih); border: 1px solid var(--garis); color: var(--teks-redup); padding: 2px 10px; border-radius: 999px; }
  .cip b { color: var(--pink-gelap); font-weight: 700; }

  /* ---------- isian & tombol ---------- */
  textarea {
    width: 100%; padding: 12px 14px; border: 2px solid var(--garis); border-radius: 14px; font: inherit;
    resize: vertical; color: var(--teks); background: var(--putih);
  }
  textarea:focus { border-color: var(--pink-tua); outline: none; }
  .hitung { font-size: .85em; color: var(--teks-redup); margin-top: 4px; }

  .tombol-baris { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 18px; }
  .tombol {
    font: inherit; font-weight: 700; border-radius: 999px; padding: 11px 22px; cursor: pointer; text-decoration: none;
    border: 2px solid var(--pink); display: inline-flex; align-items: center; justify-content: center; transition: background .15s, transform .1s;
  }
  .tombol.utama { background: var(--pink-tombol); border-color: var(--pink-tombol); color: var(--putih); }
  .tombol.utama:hover { background: var(--pink-gelap); border-color: var(--pink-gelap); }
  .tombol.kedua { background: var(--putih); color: var(--pink-gelap); }
  .tombol.kedua:hover { background: var(--pink-muda); }
  .tombol:active { transform: translateY(1px); }
  .tombol:disabled, .tombol:disabled:hover { background: var(--pink-muda); border-color: var(--garis); color: var(--teks-redup); cursor: not-allowed; }

  .status { display: none; margin-top: 14px; padding: 12px 14px; border-radius: 12px; font-weight: 600; }
  .status.aktif { display: block; }
  .status.galat { background: #FFE3E3; color: #C92A2A; }
  .status.info { background: var(--pink-muda); color: var(--pink-gelap); }
  .status.peringatan { background: #FFF3D6; color: #7A4B00; }
  .status.sukses { background: #E6F4EA; color: var(--hijau); }

  /* ---------- alur proses ---------- */
  .alur { display: none; margin-top: 20px; border-top: 1px solid var(--garis); padding-top: 18px; }
  .alur.aktif { display: block; }
  .alur h3 { color: var(--pink-gelap); font-size: 1.1em; margin-bottom: 12px; }
  .tahap { position: relative; padding: 0 0 16px 46px; opacity: 0; transform: translateY(6px); transition: opacity .3s, transform .3s; }
  .tahap.tampil { opacity: 1; transform: none; }
  .tahap::before { content: ""; position: absolute; left: 15px; top: 32px; bottom: 0; width: 2px; background: var(--garis); }
  .tahap:last-child::before { display: none; }
  .tahap .bulat {
    position: absolute; left: 0; top: 0; width: 32px; height: 32px; border-radius: 50%;
    background: var(--putih); border: 2px solid var(--pink); color: var(--pink-gelap); font-weight: 800;
    display: flex; align-items: center; justify-content: center; font-size: .9em;
  }
  .tahap.jalan .bulat { border-color: var(--pink-muda); border-top-color: var(--pink-tua); animation: putar .8s linear infinite; color: transparent; }
  .tahap.selesai .bulat { background: var(--pink-tombol); border-color: var(--pink-tombol); color: var(--putih); }
  @keyframes putar { to { transform: rotate(360deg); } }
  .tahap h4 { font-size: 1em; color: var(--teks); padding-top: 4px; }
  .tahap p { color: var(--teks-redup); font-size: .93em; margin-top: 2px; }
  .rincian { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 6px 14px; margin-top: 8px; background: var(--pink-pucat); border-radius: 12px; padding: 10px 12px; }
  .rincian div { font-size: .88em; }
  .rincian dt { color: var(--teks-redup); }
  .rincian dd { font-weight: 700; word-break: break-word; }

  .gulung { overflow-x: auto; margin-top: 8px; }
  table { border-collapse: collapse; width: 100%; font-size: .9em; }
  th, td { border: 1px solid var(--garis); padding: 6px 10px; text-align: left; }
  th { background: var(--pink-muda); color: var(--pink-gelap); }
  td.mono, .mono { font-family: Consolas, 'Courier New', monospace; }
  tr.sorot td { background: var(--pink-tombol); color: var(--putih); font-weight: 700; }

  /* ---------- hasil ---------- */
  .hasil { display: none; margin-top: 20px; border-top: 1px solid var(--garis); padding-top: 18px; }
  .hasil.aktif { display: block; }
  .hasil h3 { color: var(--pink-gelap); font-size: 1.1em; margin-bottom: 12px; }
  .dua-kolom { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
  .dua-kolom .label { font-weight: 700; color: var(--pink-gelap); margin-bottom: 6px; }
  .hasil .dua-kolom .pratinjau { margin-top: 0; }
  .catatan { color: var(--teks-redup); font-size: .92em; margin-top: 10px; }

  .kotak-pesan {
    background: var(--pink-pucat); border: 2px solid var(--garis); border-radius: 14px; padding: 14px 16px;
    white-space: pre-wrap; word-break: break-word; font-size: 1.05em;
  }

  .ringkas { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 12px; margin-bottom: 16px; }
  .ringkas .kotak { background: var(--pink-pucat); border: 1px solid var(--garis); border-radius: 14px; padding: 12px 14px; }
  .ringkas .l { font-size: .82em; color: var(--teks-redup); }
  .ringkas .n { font-size: 1.35em; font-weight: 800; color: var(--pink-gelap); line-height: 1.25; word-break: break-word; }
  .ringkas .k { font-size: .82em; color: var(--teks-redup); }

  .lencana { font-size: .78em; font-weight: 700; padding: 2px 10px; border-radius: 999px; white-space: nowrap; }
  .lencana.ubah { background: var(--pink-tombol); color: var(--putih); }
  .lencana.tetap { background: #E6F4EA; color: var(--hijau); }

  .kesimpulan { margin-top: 16px; }
  .kesimpulan ul { padding-left: 20px; }
  .kesimpulan li { margin-bottom: 6px; }

  .peta { margin-top: 16px; }
  .peta-dua { display: grid; grid-template-columns: minmax(0, 300px) minmax(0, 1fr); gap: 16px; align-items: start; }
  .peta-dua.lebar { grid-template-columns: minmax(0, 1fr); }
  .peta-dua.lebar img { image-rendering: auto; }
  .peta figure { margin: 0; }
  .peta img { max-width: 100%; border: 1px solid var(--garis); border-radius: 10px; display: block; image-rendering: pixelated; }
  .peta figcaption { margin-top: 6px; }

  details.metode { background: var(--putih); border-radius: 16px; padding: 14px 18px; box-shadow: var(--bayang); }
  details.metode summary { cursor: pointer; font-weight: 700; color: var(--pink-gelap); }
  details.metode .gulung { margin-top: 12px; }

  footer { text-align: center; color: var(--teks-redup); font-size: .9em; margin-top: 28px; }

  @media (max-width: 640px) {
    .dua-kolom, .peta-dua { grid-template-columns: 1fr; }
    .kartu { padding: 18px; }
    header h1 { font-size: 1.7em; }
    .tab-baris { flex-wrap: nowrap; gap: 6px; }
    .tab { flex: 1 1 0; min-width: 0; padding: 8px 4px; font-size: .84em; line-height: 1.25; border-radius: 16px; }
  }
  @media (prefers-reduced-motion: reduce) {
    * { transition: none !important; animation-duration: 0.01s !important; }
  }
</style>
</head>
<body>
<div class="wadah">
  <header>
    <h1>Steganografi</h1>
    <p>Sembunyikan pesan rahasia kamu di dalam gambar, audio, video, atau file lain</p>
  </header>

  <div class="tab-baris" role="tablist" aria-label="Fitur">
    <button class="tab" role="tab" id="tab-sembunyi" aria-controls="panel-sembunyi" aria-selected="true">Sembunyikan Pesan</button>
    <button class="tab" role="tab" id="tab-baca" aria-controls="panel-baca" aria-selected="false">Baca Pesan</button>
    <button class="tab" role="tab" id="tab-banding" aria-controls="panel-banding" aria-selected="false">Bandingkan</button>
  </div>

  <!-- ================= SEMBUNYIKAN ================= -->
  <section class="panel aktif" id="panel-sembunyi" role="tabpanel" aria-labelledby="tab-sembunyi">
    <div class="kartu">
      <h2>Sembunyikan Pesan</h2>
      <p class="ket">Simpan pesan rahasia ke dalam sebuah berkas tanpa terlihat.</p>

      <div class="judul-langkah">Langkah 1 · Pilih berkas</div>
      <div class="pemilih" id="pilih-sembunyi"></div>

      <div class="judul-langkah"><label for="pesan">Langkah 2 · Tulis pesan rahasia</label></div>
      <textarea id="pesan" rows="5" placeholder="Ketik pesan kamu di sini..."></textarea>
      <div class="hitung" id="hitung">0 karakter</div>

      <div class="tombol-baris">
        <button class="tombol utama" id="btn-sembunyi" disabled>Sembunyikan Pesan</button>
        <button class="tombol kedua" id="btn-bersih-sembunyi">Bersihkan</button>
      </div>
      <div class="status" id="status-sembunyi" role="status"></div>

      <div class="alur" id="alur-sembunyi" aria-live="polite"></div>
      <div class="hasil" id="hasil-sembunyi"></div>
    </div>
  </section>

  <!-- ================= BACA ================= -->
  <section class="panel" id="panel-baca" role="tabpanel" aria-labelledby="tab-baca">
    <div class="kartu">
      <h2>Baca Pesan</h2>
      <p class="ket">Ambil kembali pesan rahasia dari berkas yang sudah berisi pesan.</p>

      <div class="judul-langkah">Langkah 1 · Pilih berkas yang berisi pesan</div>
      <div class="pemilih" id="pilih-baca"></div>

      <div class="tombol-baris">
        <button class="tombol utama" id="btn-baca" disabled>Baca Pesan</button>
        <button class="tombol kedua" id="btn-bersih-baca">Bersihkan</button>
      </div>
      <div class="status" id="status-baca" role="status"></div>

      <div class="alur" id="alur-baca" aria-live="polite"></div>
      <div class="hasil" id="hasil-baca"></div>
    </div>
  </section>

  <!-- ================= BANDINGKAN ================= -->
  <section class="panel" id="panel-banding" role="tabpanel" aria-labelledby="tab-banding">
    <div class="kartu">
      <h2>Bandingkan</h2>
      <p class="ket">Bandingkan berkas asli dengan berkas hasil, lalu lihat apa saja yang berubah.</p>

      <div class="dua-kolom">
        <div>
          <div class="judul-langkah">Berkas asli</div>
          <div class="pemilih" id="pilih-asli"></div>
        </div>
        <div>
          <div class="judul-langkah">Berkas hasil (berisi pesan)</div>
          <div class="pemilih" id="pilih-hasil"></div>
        </div>
      </div>

      <div class="tombol-baris">
        <button class="tombol utama" id="btn-banding" disabled>Bandingkan</button>
        <button class="tombol kedua" id="btn-bersih-banding">Bersihkan</button>
      </div>
      <div class="status" id="status-banding" role="status"></div>

      <div class="alur" id="alur-banding" aria-live="polite"></div>
      <div class="hasil" id="hasil-banding"></div>
    </div>
  </section>

  <details class="metode" open>
    <summary>Jenis berkas yang didukung dan metode yang dipakai</summary>
    <div class="gulung">
      <table>
        <thead><tr><th>Jenis berkas</th><th>Metode</th><th>Format hasil</th></tr></thead>
        <tbody>
          <tr><td>Gambar (PNG, JPG, BMP, GIF, WEBP, TIFF)</td><td>LSB pada nilai warna piksel</td><td>PNG</td></tr>
          <tr><td>Audio WAV</td><td>LSB pada sampel audio</td><td>WAV</td></tr>
          <tr><td>Audio lain (MP3, OGG, M4A, FLAC)</td><td>Sisip di akhir berkas</td><td>Sama dengan aslinya</td></tr>
          <tr><td>Video (MP4, MOV, AVI, MKV, WEBM)</td><td>Sisip di akhir berkas</td><td>Sama dengan aslinya</td></tr>
          <tr><td>File lain (PDF, DOCX, ZIP, dan lainnya)</td><td>Sisip di akhir berkas</td><td>Sama dengan aslinya</td></tr>
        </tbody>
      </table>
    </div>
    <p class="catatan">Ukuran berkas paling besar __BATAS_MB__ MB.</p>
  </details>

  <footer>Made by Fathimah Ismaili dan Ayuni Maynisa</footer>
</div>

<script>
(function () {
  "use strict";

  const BATAS_MB = __BATAS_MB__;
  const TANPA_GERAK = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const JEDA_TAHAP = TANPA_GERAK ? 0 : 650;

  // ---------- alat bantu ----------
  const $ = (id) => document.getElementById(id);

  function buat(tag, kelas, teks) {
    const e = document.createElement(tag);
    if (kelas) e.className = kelas;
    if (teks !== undefined && teks !== null) e.textContent = teks;
    return e;
  }

  function ukuranTeks(n) {
    if (n < 1024) return n + " byte";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1).replace(".", ",") + " KB";
    return (n / 1024 / 1024).toFixed(2).replace(".", ",") + " MB";
  }

  // Kalau hanya lewat sedikit, "4,00 MB melebihi 4 MB" membingungkan, jadi tulis lebihnya.
  function ukuranLebih(n) {
    const lebih = n - BATAS_MB * 1024 * 1024;
    return lebih < 10240 ? BATAS_MB + " MB lebih " + lebih.toLocaleString("id-ID") + " byte" : ukuranTeks(n);
  }

  function durasiTeks(detik) {
    if (!isFinite(detik)) return null;
    const m = Math.floor(detik / 60), d = Math.round(detik % 60);
    return m + ":" + String(d).padStart(2, "0");
  }

  function tunggu(ms) { return new Promise((ok) => setTimeout(ok, ms)); }

  function ekstensi(nama) {
    const i = nama.lastIndexOf(".");
    return i > 0 ? nama.slice(i + 1).toLowerCase() : "";
  }

  function jenisBerkas(file) {
    const t = file.type || "";
    const e = ekstensi(file.name);
    if (t.startsWith("image/") || ["png", "jpg", "jpeg", "bmp", "gif", "webp", "tif", "tiff"].includes(e)) return "gambar";
    if (t.startsWith("video/") || ["mp4", "mov", "avi", "mkv", "webm", "3gp"].includes(e)) return "video";
    if (t.startsWith("audio/") || ["wav", "mp3", "ogg", "flac", "m4a", "aac"].includes(e)) return "audio";
    return "file";
  }
  const NAMA_JENIS = { gambar: "Gambar", video: "Video", audio: "Audio", file: "File" };

  function aturStatus(el, teks, jenis) {
    if (!teks) { el.className = "status"; el.textContent = ""; return; }
    el.textContent = teks;
    el.className = "status aktif " + (jenis || "info");
  }

  // ---------- pratinjau berkas ----------
  // Mengisi sebuah wadah .pratinjau dengan tampilan berkas dan keterangannya.
  function isiPratinjau(wadah, file) {
    if (wadah._url) { URL.revokeObjectURL(wadah._url); wadah._url = null; }
    wadah.textContent = "";
    if (!file) { wadah.classList.remove("aktif"); return; }

    const jenis = jenisBerkas(file);
    const url = URL.createObjectURL(file);
    wadah._url = url;

    const media = buat("div", "media");
    const info = buat("div", "info-berkas");
    info.appendChild(buat("div", "nama", file.name));

    const cip = (label, nilai) => {
      const c = buat("span", "cip");
      c.appendChild(buat("b", null, label + ": "));
      c.appendChild(document.createTextNode(nilai));
      info.appendChild(c);
      return c;
    };
    cip("Jenis", NAMA_JENIS[jenis]);
    cip("Format", (ekstensi(file.name) || "?").toUpperCase());
    cip("Ukuran", ukuranTeks(file.size));

    const gagal = () => {
      media.textContent = "";
      media.appendChild(buat("div", "ikon-file", (ekstensi(file.name) || "FILE").toUpperCase().slice(0, 5)));
    };

    if (jenis === "gambar") {
      const img = buat("img");
      img.alt = "Pratinjau " + file.name;
      img.onload = () => cip("Resolusi", img.naturalWidth + " × " + img.naturalHeight + " piksel");
      img.onerror = gagal;
      img.src = url;
      media.appendChild(img);
    } else if (jenis === "video") {
      const v = buat("video");
      v.controls = true; v.preload = "metadata";
      v.onloadedmetadata = () => {
        if (v.videoWidth) cip("Resolusi", v.videoWidth + " × " + v.videoHeight + " piksel");
        const d = durasiTeks(v.duration); if (d) cip("Durasi", d);
      };
      v.onerror = gagal;
      v.src = url;
      media.appendChild(v);
    } else if (jenis === "audio") {
      const a = buat("audio");
      a.controls = true; a.preload = "metadata";
      a.onloadedmetadata = () => { const d = durasiTeks(a.duration); if (d) cip("Durasi", d); };
      a.onerror = gagal;
      a.src = url;
      media.appendChild(a);
    } else {
      gagal();
    }

    wadah.appendChild(media);
    wadah.appendChild(info);
    wadah.classList.add("aktif");
  }

  // ---------- pemilih berkas (zona pilih + loading + pratinjau) ----------
  let nomorPemilih = 0;
  function buatPemilih(akar, opsi) {
    const id = "berkas-" + (++nomorPemilih);
    const input = buat("input"); input.type = "file"; input.id = id;
    const zona = buat("label", "zona"); zona.htmlFor = id;
    zona.appendChild(buat("strong", null, opsi.judul || "Klik untuk memilih berkas"));
    zona.appendChild(buat("span", null, "atau seret berkas ke sini · gambar, audio, video, atau file lain · maks. " + BATAS_MB + " MB"));

    const muat = buat("div", "muat");
    const teksMuat = buat("div", "teks-muat");
    const tKiri = buat("span", null, "Memuat berkas...");
    const tKanan = buat("span", null, "0%");
    teksMuat.appendChild(tKiri); teksMuat.appendChild(tKanan);
    const batang = buat("div", "batang"); const isi = buat("i"); batang.appendChild(isi);
    batang.setAttribute("role", "progressbar"); batang.setAttribute("aria-valuemin", "0"); batang.setAttribute("aria-valuemax", "100");
    muat.appendChild(teksMuat); muat.appendChild(batang);

    const galat = buat("div", "status");
    const pratinjau = buat("div", "pratinjau");

    akar.appendChild(input); akar.appendChild(zona); akar.appendChild(muat); akar.appendChild(galat); akar.appendChild(pratinjau);

    const keadaan = { file: null };
    let giliran = 0;

    function persen(p) {
      const n = Math.max(0, Math.min(100, Math.round(p)));
      isi.style.width = n + "%"; tKanan.textContent = n + "%"; batang.setAttribute("aria-valuenow", String(n));
    }

    // Membaca berkas sambil menampilkan kemajuan, lalu menampilkan pratinjau.
    async function pasang(file, tanpaMuat) {
      const ini = ++giliran;
      aturStatus(galat, "");
      muat.classList.remove("aktif");      // batang milik berkas sebelumnya, kalau masih berjalan
      if (!file) { keadaan.file = null; isiPratinjau(pratinjau, null); opsi.saatBerubah && opsi.saatBerubah(null); return; }

      if (file.size > BATAS_MB * 1024 * 1024) {
        keadaan.file = null; isiPratinjau(pratinjau, null); input.value = "";
        aturStatus(galat, "Berkas \"" + file.name + "\" berukuran " + ukuranLebih(file.size) + ", melebihi batas " + BATAS_MB + " MB.", "galat");
        opsi.saatBerubah && opsi.saatBerubah(null);
        return;
      }
      if (file.size === 0) {
        keadaan.file = null; isiPratinjau(pratinjau, null); input.value = "";
        aturStatus(galat, "Berkas \"" + file.name + "\" kosong.", "galat");
        opsi.saatBerubah && opsi.saatBerubah(null);
        return;
      }

      keadaan.file = null; opsi.saatBerubah && opsi.saatBerubah(null);
      isiPratinjau(pratinjau, null);

      if (!tanpaMuat) {
        tKiri.textContent = "Memuat " + file.name + "...";
        persen(0); muat.classList.add("aktif");
        const baca = new Promise((ok, tolak) => {
          const fr = new FileReader();
          fr.onprogress = (e) => { if (e.lengthComputable && ini === giliran) persen(e.loaded / e.total * 92); };
          fr.onload = () => ok(); fr.onerror = () => tolak(fr.error);
          fr.readAsArrayBuffer(file);
        });
        try {
          await Promise.all([baca, tunggu(TANPA_GERAK ? 0 : 450)]);
        } catch (e) {
          if (ini !== giliran) return;
          muat.classList.remove("aktif");
          aturStatus(galat, "Berkas tidak bisa dibaca. Coba pilih ulang.", "galat");
          return;
        }
        if (ini !== giliran) return;
        persen(100); tKiri.textContent = "Selesai dimuat";
        await tunggu(TANPA_GERAK ? 0 : 300);
        if (ini !== giliran) return;
        muat.classList.remove("aktif");
      }

      keadaan.file = file;
      isiPratinjau(pratinjau, file);
      opsi.saatBerubah && opsi.saatBerubah(file);
    }

    input.addEventListener("change", () => { if (input.files[0]) pasang(input.files[0]); });
    ["dragenter", "dragover"].forEach((n) => zona.addEventListener(n, (e) => { e.preventDefault(); zona.classList.add("seret"); }));
    ["dragleave", "drop"].forEach((n) => zona.addEventListener(n, (e) => { e.preventDefault(); zona.classList.remove("seret"); }));
    zona.addEventListener("drop", (e) => { const f = e.dataTransfer.files[0]; if (f) { input.value = ""; pasang(f); } });

    return {
      get file() { return keadaan.file; },
      pasang: (f, tanpaMuat) => pasang(f, tanpaMuat),
      kosongkan: () => { input.value = ""; pasang(null); },
    };
  }

  // ---------- alur proses ----------
  function mulaiAlur(wadah, judul) {
    wadah.textContent = "";
    wadah.appendChild(buat("h3", null, judul));
    wadah.classList.add("aktif");
    const tunggal = buat("div", "tahap jalan tampil");
    tunggal.appendChild(buat("div", "bulat", ""));
    tunggal.appendChild(buat("h4", null, "Mengirim berkas ke server"));
    tunggal.appendChild(buat("p", null, "Berkas sedang dikirim dan diproses..."));
    wadah.appendChild(tunggal);
    return tunggal;
  }

  function elemenTahap(nomor, data) {
    const t = buat("div", "tahap jalan");
    t.appendChild(buat("div", "bulat", String(nomor)));
    t.appendChild(buat("h4", null, data.judul));
    t.appendChild(buat("p", null, data.isi));

    if (data.rincian && data.rincian.length) {
      const dl = buat("dl", "rincian");
      data.rincian.forEach(([k, v]) => {
        const d = buat("div");
        d.appendChild(buat("dt", null, k));
        d.appendChild(buat("dd", null, v));
        dl.appendChild(d);
      });
      t.appendChild(dl);
    }
    if (data.tabel) {
      const g = buat("div", "gulung");
      const tb = buat("table");
      const kepala = buat("tr");
      data.tabel.kepala.forEach((k) => kepala.appendChild(buat("th", null, k)));
      const thead = buat("thead"); thead.appendChild(kepala); tb.appendChild(thead);
      const tbody = buat("tbody");
      data.tabel.baris.forEach((b, i) => {
        const tr = buat("tr", (data.tabel.sorot || []).includes(i) ? "sorot" : "");
        b.forEach((sel) => tr.appendChild(buat("td", "mono", sel)));
        tbody.appendChild(tr);
      });
      tb.appendChild(tbody); g.appendChild(tb); t.appendChild(g);
    }
    return t;
  }

  // Menampilkan tahap satu per satu, seolah proses sedang berjalan.
  async function jalankanAlur(wadah, tunggal, langkah, giliranSah) {
    tunggal.classList.remove("jalan"); tunggal.classList.add("selesai");
    tunggal.querySelector(".bulat").textContent = "✓";
    tunggal.querySelector("p").textContent = "Berkas diterima server.";
    for (let i = 0; i < langkah.length; i++) {
      if (!giliranSah()) return false;
      const t = elemenTahap(i + 1, langkah[i]);
      wadah.appendChild(t);
      await tunggu(20);
      t.classList.add("tampil");
      if (JEDA_TAHAP) t.scrollIntoView({ block: "nearest", behavior: "smooth" });
      await tunggu(JEDA_TAHAP);
      t.classList.remove("jalan"); t.classList.add("selesai");
    }
    return giliranSah();
  }

  async function bacaGalat(r) {
    try { const j = await r.json(); if (j && j.error) return j.error; } catch (e) { /* bukan JSON */ }
    if (r.status === 413) return "Berkas terlalu besar untuk server. Batas ukuran adalah " + BATAS_MB + " MB.";
    return "Server gagal memproses berkas (kode " + r.status + ").";
  }

  // ---------- tab ----------
  const tabs = ["sembunyi", "baca", "banding"];
  function bukaTab(nama) {
    tabs.forEach((n) => {
      $("tab-" + n).setAttribute("aria-selected", n === nama ? "true" : "false");
      $("panel-" + n).classList.toggle("aktif", n === nama);
    });
    window.scrollTo({ top: 0, behavior: TANPA_GERAK ? "auto" : "smooth" });
  }
  tabs.forEach((n) => $("tab-" + n).addEventListener("click", () => bukaTab(n)));

  // ================= SEMBUNYIKAN =================
  let giliranSembunyi = 0;
  const pesan = $("pesan");
  const pSembunyi = buatPemilih($("pilih-sembunyi"), { saatBerubah: () => { bersihkanKeluaranSembunyi(); perbaruiTombolSembunyi(); } });

  function perbaruiTombolSembunyi() {
    $("btn-sembunyi").disabled = !(pSembunyi.file && pesan.value.trim());
  }
  pesan.addEventListener("input", () => {
    $("hitung").textContent = Array.from(pesan.value).length + " karakter";
    bersihkanKeluaranSembunyi();         // hasil lama tidak cocok lagi dengan pesan yang baru
    perbaruiTombolSembunyi();
  });

  function bersihkanKeluaranSembunyi() {
    giliranSembunyi++;
    aturStatus($("status-sembunyi"), "");
    $("alur-sembunyi").className = "alur"; $("alur-sembunyi").textContent = "";
    const h = $("hasil-sembunyi");
    h.querySelectorAll(".pratinjau").forEach((p) => isiPratinjau(p, null));
    if (h._url) { URL.revokeObjectURL(h._url); h._url = null; }
    h.className = "hasil"; h.textContent = "";
  }

  $("btn-bersih-sembunyi").addEventListener("click", () => {
    bersihkanKeluaranSembunyi();
    pSembunyi.kosongkan(); pesan.value = ""; $("hitung").textContent = "0 karakter";
    perbaruiTombolSembunyi();
  });

  $("btn-sembunyi").addEventListener("click", async () => {
    const file = pSembunyi.file;
    if (!file || !pesan.value.trim()) return;
    bersihkanKeluaranSembunyi();
    const ini = giliranSembunyi;
    const sah = () => ini === giliranSembunyi;
    const tombol = $("btn-sembunyi"); tombol.disabled = true;
    const tunggal = mulaiAlur($("alur-sembunyi"), "Alur proses menyembunyikan pesan");

    try {
      const fd = new FormData(); fd.append("berkas", file); fd.append("pesan", pesan.value);
      const r = await fetch("/api/sembunyikan", { method: "POST", body: fd });
      if (!sah()) return;
      if (!r.ok) throw new Error(await bacaGalat(r));

      const mentah = atob(r.headers.get("X-Proses") || "");
      const info = JSON.parse(new TextDecoder().decode(Uint8Array.from(mentah, (c) => c.charCodeAt(0))));
      const nama = decodeURIComponent(r.headers.get("X-Nama-Hasil") || "hasil");
      const blob = await r.blob();
      const tipe = blob.type && blob.type !== "application/octet-stream" ? blob.type : file.type;
      const hasil = new File([blob], nama, { type: tipe });

      if (!(await jalankanAlur($("alur-sembunyi"), tunggal, info.langkah, sah))) return;
      tampilkanHasilSembunyi(file, hasil, info);
    } catch (e) {
      if (!sah()) return;
      $("alur-sembunyi").className = "alur"; $("alur-sembunyi").textContent = "";
      aturStatus($("status-sembunyi"), e.message || "Gagal menghubungi server.", "galat");
    } finally {
      if (sah()) perbaruiTombolSembunyi();
    }
  });

  function tampilkanHasilSembunyi(asli, hasil, info) {
    const h = $("hasil-sembunyi");
    h.textContent = "";
    h.appendChild(buat("h3", null, "Pesan berhasil disembunyikan"));
    (info.peringatan || []).forEach((t) => {
      const w = buat("div"); aturStatus(w, "Perhatian: " + t, "peringatan");
      w.style.margin = "0 0 14px"; h.appendChild(w);
    });

    const dua = buat("div", "dua-kolom");
    [["Berkas asli", asli], ["Berkas hasil (berisi pesan)", hasil]].forEach(([label, f]) => {
      const kol = buat("div");
      kol.appendChild(buat("div", "label", label));
      const p = buat("div", "pratinjau");
      kol.appendChild(p); dua.appendChild(kol);
      isiPratinjau(p, f);
    });
    h.appendChild(dua);
    h.appendChild(buat("p", "catatan", "Metode: " + info.metode + ". Kedua berkas terlihat atau terdengar sama, tetapi berkas hasil sudah berisi pesan."));

    const baris = buat("div", "tombol-baris");
    const unduh = buat("a", "tombol utama", "Unduh berkas hasil");
    const url = URL.createObjectURL(hasil); h._url = url;
    unduh.href = url; unduh.download = hasil.name;
    const bBanding = buat("button", "tombol kedua", "Bandingkan dengan aslinya");
    bBanding.addEventListener("click", () => {
      bersihkanKeluaranBanding();
      pAsli.pasang(asli, true); pHasil.pasang(hasil, true);
      bukaTab("banding");
    });
    const bBaca = buat("button", "tombol kedua", "Baca pesan dari berkas hasil");
    bBaca.addEventListener("click", () => {
      bersihkanKeluaranBaca();
      pBaca.pasang(hasil, true);
      bukaTab("baca");
    });
    baris.appendChild(unduh); baris.appendChild(bBanding); baris.appendChild(bBaca);
    h.appendChild(baris);
    h.classList.add("aktif");
    if (JEDA_TAHAP) h.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  // ================= BACA =================
  let giliranBaca = 0;
  const pBaca = buatPemilih($("pilih-baca"), { saatBerubah: (f) => { bersihkanKeluaranBaca(); $("btn-baca").disabled = !f; } });

  function bersihkanKeluaranBaca() {
    giliranBaca++;
    aturStatus($("status-baca"), "");
    $("alur-baca").className = "alur"; $("alur-baca").textContent = "";
    $("hasil-baca").className = "hasil"; $("hasil-baca").textContent = "";
  }
  $("btn-bersih-baca").addEventListener("click", () => { bersihkanKeluaranBaca(); pBaca.kosongkan(); });

  $("btn-baca").addEventListener("click", async () => {
    const file = pBaca.file; if (!file) return;
    bersihkanKeluaranBaca();
    const ini = giliranBaca; const sah = () => ini === giliranBaca;
    $("btn-baca").disabled = true;
    const tunggal = mulaiAlur($("alur-baca"), "Alur proses membaca pesan");
    try {
      const fd = new FormData(); fd.append("berkas", file);
      const r = await fetch("/api/baca", { method: "POST", body: fd });
      if (!sah()) return;
      if (!r.ok) throw new Error(await bacaGalat(r));
      const data = await r.json();
      if (!(await jalankanAlur($("alur-baca"), tunggal, data.langkah, sah))) return;

      const h = $("hasil-baca"); h.textContent = "";
      if (data.ditemukan) {
        h.appendChild(buat("h3", null, "Pesan yang ditemukan"));
        const kotak = buat("div", "kotak-pesan", data.pesan);
        h.appendChild(kotak);
        h.appendChild(buat("p", "catatan", "Metode: " + data.metode + "."));
        const baris = buat("div", "tombol-baris");
        const salin = buat("button", "tombol kedua", "Salin pesan");
        salin.addEventListener("click", async () => {
          try { await navigator.clipboard.writeText(data.pesan); salin.textContent = "Tersalin"; }
          catch (e) { salin.textContent = "Tidak bisa menyalin"; }
          setTimeout(() => { salin.textContent = "Salin pesan"; }, 1500);
        });
        baris.appendChild(salin); h.appendChild(baris);
      } else {
        h.appendChild(buat("h3", null, "Tidak ada pesan"));
        h.appendChild(buat("p", null, "Berkas ini tidak berisi pesan tersembunyi. Pastikan yang dipilih adalah berkas hasil, bukan berkas aslinya."));
      }
      h.classList.add("aktif");
      if (JEDA_TAHAP) h.scrollIntoView({ block: "nearest", behavior: "smooth" });
    } catch (e) {
      if (!sah()) return;
      $("alur-baca").className = "alur"; $("alur-baca").textContent = "";
      aturStatus($("status-baca"), e.message || "Gagal menghubungi server.", "galat");
    } finally {
      if (sah()) $("btn-baca").disabled = !pBaca.file;
    }
  });

  // ================= BANDINGKAN =================
  let giliranBanding = 0;
  const perbaruiTombolBanding = () => { bersihkanKeluaranBanding(); $("btn-banding").disabled = !(pAsli.file && pHasil.file); };
  const pAsli = buatPemilih($("pilih-asli"), { judul: "Pilih berkas asli", saatBerubah: perbaruiTombolBanding });
  const pHasil = buatPemilih($("pilih-hasil"), { judul: "Pilih berkas hasil", saatBerubah: perbaruiTombolBanding });

  function bersihkanKeluaranBanding() {
    giliranBanding++;
    aturStatus($("status-banding"), "");
    $("alur-banding").className = "alur"; $("alur-banding").textContent = "";
    $("hasil-banding").className = "hasil"; $("hasil-banding").textContent = "";
  }
  $("btn-bersih-banding").addEventListener("click", () => { bersihkanKeluaranBanding(); pAsli.kosongkan(); pHasil.kosongkan(); });

  // Selisih dua berkas (XOR per byte) yang dikompres. Berkas stego hampir sama
  // dengan aslinya, jadi selisihnya hampir semua nol dan ukurannya sangat kecil.
  async function buatSelisih(a, b) {
    if (!window.CompressionStream) return null;
    const x = new Uint8Array(await a.arrayBuffer()), y = new Uint8Array(await b.arrayBuffer());
    const d = new Uint8Array(Math.max(x.length, y.length));
    for (let i = 0; i < d.length; i++) d[i] = x[i] ^ y[i];   // di luar panjang berkas dihitung 0
    return kompres(d);
  }
  const alirkan = (blob, alat) => new Response(blob.stream().pipeThrough(alat));
  const kompres = (data) => alirkan(new Blob([data]), new CompressionStream("deflate")).blob();

  // Mengurai PNG 8 bit RGB/RGBA menjadi nilai piksel yang persis. Canvas tidak dipakai karena
  // bisa menggeser nilai warna. Mengembalikan null untuk PNG jenis lain.
  async function uraiPng(blob) {
    const u = new Uint8Array(await blob.arrayBuffer());
    const dv = new DataView(u.buffer);
    if (u.length < 33 || dv.getUint32(0) !== 0x89504E47) return null;
    const lebar = dv.getUint32(16), tinggi = dv.getUint32(20), kanal = u[25] === 2 ? 3 : u[25] === 6 ? 4 : 0;
    if (u[24] !== 8 || !kanal || u[28] !== 0) return null;
    const idat = [];
    for (let p = 8; p + 12 <= u.length;) {
      const n = dv.getUint32(p), jenis = String.fromCharCode(...u.subarray(p + 4, p + 8));
      if (jenis === "tRNS" || jenis === "eXIf") return null;     // perlu diolah server dulu
      if (jenis === "IDAT") idat.push(u.subarray(p + 8, p + 8 + n));
      if (jenis === "IEND") break;
      p += n + 12;
    }
    const m = new Uint8Array(await alirkan(new Blob(idat), new DecompressionStream("deflate")).arrayBuffer());
    const baris = lebar * kanal;
    if (m.length !== (baris + 1) * tinggi) return null;
    const x = new Uint8Array(baris * tinggi);
    for (let y = 0; y < tinggi; y++) {
      const saring = m[y * (baris + 1)], dari = y * (baris + 1) + 1, ke = y * baris;
      for (let i = 0; i < baris; i++) {
        const kiri = i >= kanal ? x[ke + i - kanal] : 0;
        const atas = y ? x[ke + i - baris] : 0;
        let t = 0;
        if (saring === 1) t = kiri;
        else if (saring === 2) t = atas;
        else if (saring === 3) t = (kiri + atas) >> 1;
        else if (saring === 4) {
          const sudut = y && i >= kanal ? x[ke + i - baris - kanal] : 0;
          const pa = Math.abs(atas - sudut), pb = Math.abs(kiri - sudut), pc = Math.abs(kiri + atas - 2 * sudut);
          t = pa <= pb && pa <= pc ? kiri : pb <= pc ? atas : sudut;
        }
        x[ke + i] = m[dari + i] + t;
      }
    }
    return { lebar, tinggi, kanal, piksel: x, format: "PNG", mode: kanal === 4 ? "RGBA" : "RGB" };
  }

  async function ambilPiksel(file) {
    const langsung = await uraiPng(file).catch(() => null);
    if (langsung) return langsung;
    const fd = new FormData(); fd.append("berkas", file);
    const r = await fetch("/api/piksel", { method: "POST", body: fd });
    if (!r.ok) throw new Error(await bacaGalat(r));
    const g = await uraiPng(await r.blob());
    if (!g) throw new Error("Gambar tidak bisa dibandingkan.");
    g.format = r.headers.get("X-Format"); g.mode = r.headers.get("X-Mode");
    return g;
  }

  function jadiRgba(g) {
    if (g.kanal === 4) return g.piksel;
    const y = new Uint8Array(g.lebar * g.tinggi * 4);
    for (let i = 0, j = 0; j < y.length; i += 3, j += 4) {
      y[j] = g.piksel[i]; y[j + 1] = g.piksel[i + 1]; y[j + 2] = g.piksel[i + 2]; y[j + 3] = 255;
    }
    return y;
  }

  // Dua gambar yang terlalu besar dikirim berdua: kirim gambar asli + selisih pikselnya.
  async function isiSelisihGambar(fd, a, b) {
    const ga = await ambilPiksel(a), gb = await ambilPiksel(b);
    fd.append("nama_hasil", b.name); fd.append("panjang_hasil", b.size);
    fd.append("format", gb.format); fd.append("mode", gb.mode);
    fd.append("lebar", gb.lebar); fd.append("tinggi", gb.tinggi);
    if (ga.lebar !== gb.lebar || ga.tinggi !== gb.tinggi) return;   // resolusi beda, piksel tidak dibandingkan
    const kanal = Math.max(ga.kanal, gb.kanal);
    const x = kanal === 4 ? jadiRgba(ga) : ga.piksel, y = kanal === 4 ? jadiRgba(gb) : gb.piksel;
    const d = new Uint8Array(x.length);
    for (let i = 0; i < d.length; i++) d[i] = x[i] ^ y[i];
    const selisih = await kompres(d);
    if (!muatSekaliKirim(a.size + selisih.size)) {
      throw new Error("Isi kedua gambar berbeda jauh, jadi kemungkinan bukan pasangan berkas asli dan hasil. Ukurannya juga terlalu besar untuk dikirim bersamaan.");
    }
    fd.append("kanal", kanal); fd.append("selisih_piksel", selisih, "selisih.bin");
  }

  const muatSekaliKirim = (n) => n <= (BATAS_MB + 0.3) * 1024 * 1024;

  $("btn-banding").addEventListener("click", async () => {
    const a = pAsli.file, b = pHasil.file; if (!a || !b) return;
    bersihkanKeluaranBanding();
    const ini = giliranBanding; const sah = () => ini === giliranBanding;

    $("btn-banding").disabled = true;
    const tunggal = mulaiAlur($("alur-banding"), "Membandingkan kedua berkas");
    tunggal.querySelector("h4").textContent = "Mengirim dan menganalisis berkas";
    tunggal.querySelector("p").textContent = "Kedua berkas sedang dibandingkan...";
    try {
      const fd = new FormData(); fd.append("asli", a);
      if (a.size + b.size <= BATAS_MB * 1024 * 1024) {
        fd.append("hasil", b);
      } else {
        // Terlalu besar untuk sekali kirim: kirim berkas asli + selisihnya saja.
        const selisih = await buatSelisih(a, b);
        if (!sah()) return;
        if (selisih && muatSekaliKirim(a.size + selisih.size)) {
          fd.append("selisih", selisih, "selisih.bin");
          fd.append("nama_hasil", b.name); fd.append("panjang_hasil", b.size);
        } else if (selisih && window.DecompressionStream && jenisBerkas(a) === "gambar" && jenisBerkas(b) === "gambar") {
          await isiSelisihGambar(fd, a, b);
          if (!sah()) return;
        } else {
          throw new Error("Ukuran kedua berkas jika dijumlah " + ukuranTeks(a.size + b.size) + ", melebihi batas " + BATAS_MB + " MB untuk sekali kirim. Gunakan berkas yang lebih kecil.");
        }
      }
      const r = await fetch("/api/bandingkan", { method: "POST", body: fd });
      if (!sah()) return;
      if (!r.ok) throw new Error(await bacaGalat(r));
      const data = await r.json();
      await tunggu(TANPA_GERAK ? 0 : 400);
      if (!sah()) return;
      $("alur-banding").className = "alur"; $("alur-banding").textContent = "";
      tampilkanHasilBanding(data);
    } catch (e) {
      if (!sah()) return;
      $("alur-banding").className = "alur"; $("alur-banding").textContent = "";
      aturStatus($("status-banding"), e.message || "Gagal menghubungi server.", "galat");
    } finally {
      if (sah()) $("btn-banding").disabled = !(pAsli.file && pHasil.file);
    }
  });

  function tampilkanHasilBanding(data) {
    const h = $("hasil-banding"); h.textContent = "";
    h.appendChild(buat("h3", null, "Hasil analisis"));

    if (data.ringkasan && data.ringkasan.length) {
      const r = buat("div", "ringkas");
      data.ringkasan.forEach((x) => {
        const k = buat("div", "kotak");
        k.appendChild(buat("div", "l", x.label));
        k.appendChild(buat("div", "n", x.nilai));
        k.appendChild(buat("div", "k", x.ket));
        r.appendChild(k);
      });
      h.appendChild(r);
    }

    const g = buat("div", "gulung");
    const tb = buat("table");
    const kepala = buat("tr");
    ["Properti", "Berkas asli", "Berkas hasil", "Status"].forEach((k) => kepala.appendChild(buat("th", null, k)));
    const thead = buat("thead"); thead.appendChild(kepala); tb.appendChild(thead);
    const tbody = buat("tbody");
    data.properti.forEach((p) => {
      const tr = buat("tr");
      tr.appendChild(buat("td", null, p.nama));
      tr.appendChild(buat("td", null, p.asli));
      const sel = buat("td", null, p.hasil);
      if (p.catatan) { sel.appendChild(document.createTextNode(" ")); sel.appendChild(buat("span", "cip", p.catatan)); }
      tr.appendChild(sel);
      const st = buat("td");
      st.appendChild(buat("span", "lencana " + (p.berubah ? "ubah" : "tetap"), p.berubah ? "Berubah" : "Tetap"));
      tr.appendChild(st);
      tbody.appendChild(tr);
    });
    tb.appendChild(tbody); g.appendChild(tb); h.appendChild(g);

    if (data.kesimpulan && data.kesimpulan.length) {
      const k = buat("div", "kesimpulan");
      k.appendChild(buat("div", "judul-langkah", "Kesimpulan"));
      const ul = buat("ul");
      data.kesimpulan.forEach((t) => ul.appendChild(buat("li", null, t)));
      k.appendChild(ul); h.appendChild(k);
    }

    if (data.peta) {
      const p = buat("div", "peta");
      p.appendChild(buat("div", "judul-langkah", "Peta perubahan"));
      const dua = buat("div", "peta-dua" + (data.peta.lebar ? " lebar" : ""));
      if (data.peta.letak) {
        const kiri = buat("figure");
        const img = buat("img"); img.src = data.peta.letak; img.alt = data.peta.alt_letak;
        kiri.appendChild(img);
        kiri.appendChild(buat("figcaption", "catatan", data.peta.ket_letak));
        dua.appendChild(kiri);
      }
      const kanan = buat("figure");
      const img2 = buat("img"); img2.src = data.peta.besar; img2.alt = data.peta.alt_besar;
      kanan.appendChild(img2);
      kanan.appendChild(buat("figcaption", "catatan", data.peta.ket_besar));
      dua.appendChild(kanan);
      p.appendChild(dua);
      h.appendChild(p);
    }

    h.classList.add("aktif");
    if (JEDA_TAHAP) h.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }
})();
</script>
</body>
</html>
'''


if __name__ == "__main__":
    app.run(debug=True)
