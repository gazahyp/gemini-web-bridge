<div align="center">

<img src="extension/icons/icon-128.png" alt="AI Web Bridge Icon" width="96" />

# AI Web Bridge

**Aplikasi Desktop Windows + Bridge API Lokal OpenAI-Compatible (`http://127.0.0.1:38480/v1`)**  
Gunakan akun **Google Gemini**, **ChatGPT**, dan **Claude Web** langsung dari **Hermes Agent**, **OpenBot**, CLI, atau klien OpenAI apa pun via **Microsoft Edge WebView2** maupun **Brave CDP** — lengkap dengan rotasi multi-akun, live thinking streaming, 41 tool lokal Windows, memori Obsidian, dan auto-update 1-klik.

<p>
  <a href="https://github.com/gazahyp/gemini-web-bridge/releases/latest">
    <img src="https://img.shields.io/badge/Rilis_Terbaru-v3.0.4-6d7cff?style=for-the-badge&logo=github" alt="Latest Release v3.0.4" />
  </a>
  <img src="https://img.shields.io/badge/Platform-Windows_10_%2F_11-0078D4?style=for-the-badge&logo=windows" alt="Windows 10/11" />
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/API-OpenAI_Compatible-10a37f?style=for-the-badge" alt="OpenAI Compatible" />
  <img src="https://img.shields.io/badge/Runtime-WebView2_%2F_Brave_CDP-8b5cf6?style=for-the-badge" alt="WebView2 / Brave CDP" />
</p>

<p>
  <a href="https://github.com/gazahyp/gemini-web-bridge/releases/download/v3.0.4/Gemini-Web-Bridge-Installer.exe">⬇️ Download Installer (.exe)</a> •
  <a href="https://github.com/gazahyp/gemini-web-bridge/releases/download/v3.0.4/Gemini-Web-Bridge.zip">📦 Download Portable (.zip)</a> •
  <a href="#-galeri-tampilan-aplikasi">🖼️ Screenshot</a> •
  <a href="#-tutorial-lengkap-dari-nol">📖 Tutorial Lengkap</a> •
  <a href="#-referensi-api--perintah-cli">⚙️ Referensi API & CLI</a>
</p>

<br />

<img src="docs/hero-showcase.png" alt="AI Web Bridge v3.0.4 Showcase" width="100%" />

<p>
  <a href="docs/ai-web-bridge-v3.0.4-ad.mp4">🎬 Tonton / Unduh Video Promo AI Web Bridge v3.0.4 (.mp4)</a>
</p>

</div>

---

## ✨ Fitur Utama

| Fitur | Ringkasan |
| :--- | :--- |
| **🔄 Multi-Akun & Deteksi Tier Live** | Mendukung hingga **5 akun Google** sekaligus (`/u/0/` s.d. `/u/4/`) dengan pembacaan badge tier DOM live (**`FREE` · `PLUS` · `PRO` · `ULTRA`**), rotasi otomatis berbasis kuota, serta opsi **Pin Akun (`Pakai`)**. |
| **🧠 Live Thinking & SSE Streaming** | Mengalirkan proses berpikir Gemini (`<model-thoughts>`), status bridge, dan progres pemanggilan tool secara bertahap lewat `delta.reasoning_content` & `delta.content`. |
| **🛠️ 41 Tool Lokal Windows (`gwb_*`)** | Eksekusi langsung di PC lokal: baca/tulis/edit file, PowerShell/CMD, OCR, screenshot, kontrol jendela/input/aplikasi, manajemen proses/servis, pencarian web, **Obsidian Vault**, hingga bridge **MCP**. |
| **🔋 Hemat RAM (`~99 MB` → `0 MB` Idle)** | Native **WebView2** ringan, mode **1-tab hemat RAM**, serta fitur **Tidur Otomatis (`0 MB`)** saat idle tanpa menutup server HTTP lokal. |
| **🎙️ Tanya Hermes (Teks, Suara & File)** | Kirim prompt langsung dari popup aplikasi dengan input teks (`Ctrl+Enter`), **voice note mikrofon**, maupun lampiran gambar, video, audio, PDF, dokumen, dan folder. |
| **📚 Memori Persisten & Skill Obsidian** | Menyambungkan memori jangka panjang serta skill Obsidian ke alur kerja agent lokal, lengkap dengan panel **Kelola Memori** dan pencarian note. |
| **🛡️ CrashGuard & Otak Perbaikan Otomatis** | Pemulihan otomatis ketika tab/browser keluar mendadak + pencatatan pola error agar gangguan berulang ditangani otomatis. |
| **🌐 Akses LAN Aman + QR Code** | Mode akses jaringan lokal (Wi-Fi/HP) opsional dengan **Bearer API Key** acak, **QR Code** siap scan, dan konfigurasi Windows Firewall 1-klik. |
| **🚀 Auto-Update GitHub 1-Klik** | Pengecekan pembaruan otomatis tiap 6 jam dari repo ini dan tombol **Pasang** yang menjaga `.venv`, login `webview-data`, `settings.json`, `accounts_cache.json`, `convs.json`, serta log tetap aman. |

---

## 🖼️ Galeri Tampilan Aplikasi

<table>
  <tr>
    <td width="50%" align="center" valign="top">
      <strong>1. Installer GUI & Pengelola Setup Windows</strong><br /><br />
      <img src="docs/screenshot-installer.png" alt="Installer GUI Gemini Web Bridge" width="380" /><br /><br />
      <sub>Cek status instalasi, autostart Windows, shortcut Desktop, aturan Firewall LAN, perbaikan, hingga uninstall bersih.</sub>
    </td>
    <td width="50%" align="center" valign="top">
      <strong>2. Multi-Akun, Mode Akun & Kuota Live</strong><br /><br />
      <img src="docs/screenshot-accounts.png" alt="Panel Multi-Akun Gemini Web Bridge" width="380" /><br /><br />
      <sub>Mode <b>Auto</b> (rotasi otomatis berdasar kuota & limit) atau kunci akun tertentu dengan tombol <b>Pakai</b>, <b>Tab</b>, <b>Sesi</b>, dan <b>Tes</b>.</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top">
      <strong>3. Tanya Hermes, Aktivitas & Konektivitas</strong><br /><br />
      <img src="docs/screenshot-connectivity.png" alt="Panel Tanya Hermes dan Konektivitas" width="380" /><br /><br />
      <sub>Prompt langsung dengan Mic/File, log aktivitas & tool call real-time, indikator ping Net/Gemini/Browser/Tools, serta endpoint Local & LAN.</sub>
    </td>
    <td width="50%" align="center" valign="top">
      <strong>4. Pengaturan Lengkap, Memori & Auto-Update</strong><br /><br />
      <img src="docs/screenshot-settings.png" alt="Panel Pengaturan Gemini Web Bridge" width="380" /><br /><br />
      <sub>Kontrol mode hemat RAM, suara notifikasi, 41 tool lokal, Skill Obsidian, Memori jangka panjang, Otak perbaikan otomatis, Auto-Update GitHub, dan timer idle.</sub>
    </td>
  </tr>
</table>

---

## 📖 Tutorial Lengkap (Dari Nol)

### Langkah 1 — Unduh & Pasang di Windows

#### Opsi A: Installer 1-Klik (Paling Mudah)
1. Unduh **`Gemini-Web-Bridge-Installer.exe`** dari halaman [**Releases Terbaru**](https://github.com/gazahyp/gemini-web-bridge/releases/latest).
2. Klik ganda file installer tersebut — aplikasi otomatis mengekstrak paket dan membuka jendela **Gemini Web Bridge Setup**.
3. Pilih preferensi pada toggle setup:
   - **Jalan otomatis saat Windows nyala** — langsung masuk system tray secara diam-diam saat login Windows.
   - **Shortcut di Desktop** — membuat pintasan **Gemini Web Bridge** di Desktop dan Start Menu.
   - **Izinkan akses dari HP / LAN** — menambahkan aturan Windows Firewall untuk port `38480` (meminta UAC satu kali jika diaktifkan).
   - **Jalankan setelah selesai** — langsung menyalakan server bridge dan menyinkronkan konfigurasi ke **Hermes Agent**.
4. Klik tombol **Install** (atau **Perbaiki & Update** bila sudah pernah terpasang).  
   Installer otomatis memverifikasi **Python ≥ 3.11**, membuat `.venv`, memasang dependensi dari `requirements.txt`, mengecek **Microsoft Edge WebView2 Runtime**, serta mengompilasi launcher `.exe`.

#### Opsi B: Lewat Git Clone / Paket ZIP
```powershell
git clone https://github.com/gazahyp/gemini-web-bridge.git
cd gemini-web-bridge
```
Lalu klik ganda **`Gemini Web Bridge Setup.exe`** (GUI) atau **`Setup.cmd`** (terminal otomatis).

---

### Langkah 2 — Login Akun Google Gemini & Mengatur Multi-Akun

1. Setelah aplikasi berjalan, cari ikon **Gemini Web Bridge** di pojok kanan bawah (**System Tray** Windows).
2. Klik ikon tray untuk membuka **Popup**, atau klik kanan lalu pilih **`Login / Akun Google`**.
3. Pada jendela **WebView2** (atau browser Brave jika memakai mode CDP) yang terbuka, login ke akun Google Anda di `https://gemini.google.com`.
4. **Menambah akun ke-2 s.d. ke-5 (opsional tapi disarankan):**
   - Klik **`+ Tambah`** di kartu **Mode akun** pada popup, atau login akun Google tambahan di jendela WebView2 (`/u/1/`, `/u/2/`, dst.).
   - Bridge otomatis membaca profil, avatar, dan pangkat akun (**`FREE`**, **`PLUS`**, **`PRO`**, **`ULTRA`**) dari DOM Gemini secara langsung.
5. **Memilih strategi pemakaian akun:**
   - **Mode `Auto` (Direkomendasikan):** Memilih akun dengan tier & sisa kuota terbaik secara otomatis dan langsung berpindah bila akun aktif terkena limit.
   - **Pin Akun (`Pakai`):** Klik tombol **Pakai** pada salah satu kartu akun (atau pilih di baris pill **Mode akun**) untuk mengarahkan seluruh request ke akun tersebut saja.
   - Gunakan **`Tab`** untuk membuka tab WebView2 akun tersebut, **`Sesi`** untuk melihat/reset percakapan, atau **`Tes`** untuk uji respons cepat.

---

### Langkah 3 — Menghubungkan ke Hermes Agent atau Klien Lain

#### A. Sinkronisasi Otomatis ke Hermes Agent
Saat server menyala (atau saat menekan tombol **Sinkronkan ke Hermes** pada kartu **Bridge**), `hermes_sync.py` otomatis mendeteksi direktori Hermes (`%LOCALAPPDATA%\hermes`, `%APPDATA%\hermes`, `~/.hermes`, atau `HERMES_HOME`) dan memperbarui `config.yaml` tanpa menghapus provider Anda yang lain:
- Provider rotasi otomatis: `gemini-web` → `http://127.0.0.1:38480/v1`
- Provider khusus per akun: `gemini-web-<nama>` → `http://127.0.0.1:38480/a/<nama>/v1`

#### B. Koneksi dari Python, CLI, atau Aplikasi OpenAI-Compatible Lain
Arahkan klien Anda ke Base URL lokal berikut:
- **Base URL (Rotasi Otomatis):** `http://127.0.0.1:38480/v1`
- **Base URL (Akun Spesifik):** `http://127.0.0.1:38480/a/<nama_akun>/v1`
- **API Key:** String bebas untuk akses lokal `127.0.0.1` (misal `"local-bridge"`), atau **Bearer API Key LAN** jika mengakses dari perangkat lain di jaringan Wi-Fi/LAN.

**Model ID yang tersedia (`/v1/models`):**
- `gemini-web-auto` — otomatis menyesuaikan kebutuhan prompt
- `gemini-web-hydrogen` / `gemini-web-hydrogen-medium` / `gemini-web-hydrogen-high`
- `gemini-web-neon` / `gemini-web-neon-medium` / `gemini-web-neon-high`

**Contoh Uji Cepat via PowerShell / `curl.exe`:**
```powershell
curl.exe -s http://127.0.0.1:38480/v1/chat/completions `
  -H "Content-Type: application/json" `
  -d "{\"model\":\"gemini-web-auto\",\"messages\":[{\"role\":\"user\",\"content\":\"Halo! Sebutkan 3 shortcut Windows paling berguna.\"}]}"
```

**Contoh Menggunakan `openai` SDK (Python):**
```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:38480/v1",
    api_key="local-bridge",
)

stream = client.chat.completions.create(
    model="gemini-web-auto",
    messages=[{"role": "user", "content": "Buatkan skrip Python ringkas untuk cek penggunaan disk."}],
    stream=True,
)

for chunk in stream:
    delta = chunk.choices[0].delta
    if delta.content:
        print(delta.content, end="", flush=True)
```

---

### Langkah 4 — Memakai Fitur Unggulan Sehari-Hari

1. **Tanya Hermes Langsung dari Popup**
   - Ketik pertanyaan di kolom **Tanya Hermes** lalu tekan `Ctrl+Enter` atau tombol **Kirim**.
   - Klik ikon sakelar **Mic / File** di pojok kanan kartu untuk berganti mode cepat antara **Rekam Voice Note** dan **Lampirkan File/Folder/Gambar/Video/Audio**.
2. **Mengaktifkan Akses dari HP / Perangkat Lain (LAN + QR Code)**
   - Buka panel **Konektivitas** -> klik **Aktifkan** pada baris **LAN**.
   - Salin **URL LAN** & **API Key LAN**, atau klik tombol **QR** untuk memindai konfigurasi langsung dari HP.
   - Jika koneksi dari perangkat lain terblokir Windows Firewall, jalankan sekali: `powershell -ExecutionPolicy Bypass -File setup.ps1 -Firewall`.
3. **Menghemat RAM Maksimal**
   - Biarkan toggle **Browser tersembunyi** dan **Mode hemat RAM (1 tab)** tetap menyala.
   - Atur **Tidur otomatis saat idle** (default `3 mnt` — atau tidurkan manual kapan saja dari menu klik kanan tray → **Tidurkan Worker (0 MB)**). Saat ada permintaan API baru, worker otomatis bangun kembali.
4. **Mengelola Memori Jangka Panjang & Skill Obsidian**
   - Pada bagian **Pengaturan → Integrasi & Pemeliharaan**, aktifkan **Tool lokal langsung**, **Skill Obsidian**, dan **Memori jangka panjang**.
   - Klik tombol **Kelola** di baris **Memori jangka panjang** untuk menambah catatan ke Inbox/User/Obsidian, mencari isi memori, atau meninjau catatan tersimpan.
5. **Menukar Engine Browser (WebView2 ↔ Brave CDP)**
   - Klik pill status di header kanan atas (`terhubung` / `mode tidur` / `menunggu`) untuk beralih cepat antara **Native WebView2** dan **Brave CDP**, atau melakukan restart/reconnect instan.

---

### Langkah 5 — Kontrol System Tray & Pembaruan (Auto-Update)

**Menu Klik-Kanan System Tray:**
- **Buka Popup / Sembunyikan Popup** — membuka atau menutup panel kontrol melayang (juga bisa lewat klik kiri / klik ganda ikon tray).
- **Bridge aktif** — menjeda atau mengaktifkan antrean request masuk tanpa mematikan server.
- **Mode hemat RAM (1 tab)** — membatasi tab browser agar tetap hemat memori.
- **Login / Akun Google** — menampilkan jendela browser untuk login atau berpindah akun.
- **Tidurkan Worker (0 MB) / Bangunkan Worker** — mengosongkan RAM proses browser secara instan saat tidak dipakai.
- **Cek Update / Pasang Update Baru** — mengecek rilis GitHub dan memasang update 1-klik sambil tetap mempertahankan login `webview-data`, `.venv`, dan semua pengaturan pribadi Anda.
- **Buka Folder App** / **Keluar**.

---

## ⚙️ Referensi API & Perintah CLI

### Endpoint HTTP Lokal (`127.0.0.1:38480`)
| Method & Path | Fungsi |
| :--- | :--- |
| `GET /health` | Cek kesehatan bridge, status ekstensi/worker, dan ringkasan skill. |
| `GET /status` | Status lengkap seluruh akun, tier, antrean, konektivitas, CrashGuard, Brain, dan info update. |
| `GET /v1/models` | Daftar seluruh model Gemini Web yang tersedia (format OpenAI). |
| `POST /v1/chat/completions` | Chat completions OpenAI-compatible (rotasi akun otomatis, mendukung `stream=true`). |
| `POST /a/{akun}/v1/chat/completions` | Chat completions yang diarahkan langsung ke slot/nama akun tertentu. |
| `GET /ui` | Antarmuka web popup (juga dapat diakses langsung lewat browser). |

### Perintah `setup.ps1`
```powershell
powershell -ExecutionPolicy Bypass -File setup.ps1 [opsi]
```

| Opsi | Keterangan |
| :--- | :--- |
| *(tanpa flag)* | Memasang atau memperbaiki seluruh komponen (`.venv`, paket pip, `.exe`, shortcut, autostart) lalu menyalakan aplikasi. |
| `-Check` | Mengecek kesiapan Python, WebView2, `.venv`, dan server tanpa mengubah file apa pun. |
| `-Force` | Memaksa instalasi ulang paket pip dan kompilasi ulang launcher `.exe`. |
| `-NoStart` | Menyelesaikan setup tanpa langsung menjalankan aplikasi di akhir. |
| `-NoAutostart` | Menonaktifkan/menghapus entri autostart Windows. |
| `-NoDesktopShortcut` | Melewati pembuatan (atau menghapus) shortcut Desktop. |
| `-Firewall` | Membuka akses port LAN `38480` pada Windows Firewall (meminta izin admin sekali). |
| `-Restart` | Menghentikan instance lama dan menyalakan ulang aplikasi memakai kode terbaru. |
| `-Uninstall` | Menghapus shortcut, autostart, dan entri aplikasi dari Windows (data login & `.venv` tetap aman). |
| `-Uninstall -Purge` | Menghapus instalasi beserta `.venv`, sesi login `webview-data`, cache, dan log ke Recycle Bin. |

---

## 🔒 Privasi & Keamanan Data Lokal

Semua file sensitif Anda (`webview-data/`, `brave-profile/`, `settings.json`, `accounts_cache.json`, `convs.json`, `bridge_memory.json`, `brain.json`, dan `*.log`) **dikecualikan oleh `.gitignore` dan audit `publish.ps1`**, sehingga tidak pernah ikut terunggah ke repositori maupun paket rilis.
