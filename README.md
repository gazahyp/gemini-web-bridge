# Gemini Web Bridge

Desktop app + local OpenAI-compatible bridge (`http://127.0.0.1:38480`) untuk menggunakan akun Google Gemini Web langsung dari agent/CLI lokal (seperti Hermes Agent) via Microsoft Edge WebView2 atau Brave CDP.

## Fitur Utama

- **Multi-Akun & Rotasi Otomatis**: Mendukung banyak akun Google sekaligus, pindah otomatis jika kena limit, dan bisa dikunci ke akun tertentu lewat UI popup.
- **Mode Hemat RAM (Native WebView2)**: Idle ~99 MB RAM dan otomatis tidur (`0 MB`) setelah beberapa menit tidak aktif.
- **Gambar, Audio, & File**: Mendukung lampiran input gambar/audio/dokumen serta ekstraksi gambar hasil generate Gemini (`MEDIA:`).
- **Auto-Update Otomatis (GitHub)**: Cek pembaruan latar belakang otomatis, notifikasi tray & banner popup, serta tombol **Update** 1-klik yang mengunduh rilis terbaru tanpa menimpa login atau konfigurasi Anda.
- **CrashGuard & Akses LAN Opsional**: Pemulihan otomatis saat keluar mendadak + dukungan endpoint LAN aman dengan API Key & QR Code.

## Instalasi Cepat (Windows)

1. Unduh atau clone repo ini:
   ```powershell
   git clone https://github.com/gazahyp/gemini-web-bridge.git
   cd gemini-web-bridge
   ```
2. Klik ganda **`Gemini Web Bridge Setup.exe`** (atau **`Setup.cmd`** / `powershell -ExecutionPolicy Bypass -File setup.ps1`).
3. Installer otomatis memeriksa Python ≥ 3.11, membuat `.venv`, memasang dependensi, memeriksa WebView2 Runtime, membuat shortcut, dan menjalankan **Gemini Web Bridge** di system tray.
4. Klik ikon tray -> **Login Akun** untuk masuk ke satu atau beberapa akun Google Gemini Anda.

## Perintah Setup Lainnya

- `setup.ps1 -Check` — cek kesiapan environment tanpa mengubah file.
- `setup.ps1 -Restart` — restart aplikasi dengan kode terbaru.
- `setup.ps1 -Firewall` — buka akses port LAN di Windows Firewall (meminta izin admin sekali).
- `setup.ps1 -Uninstall` — hapus shortcut, autostart, dan aplikasi (login WebView2 & pengaturan tetap aman).
- `setup.ps1 -Uninstall -Purge` — hapus total termasuk data login dan `.venv` ke Recycle Bin.

## Auto-Update

Secara default **Cek update otomatis** aktif:
- Aplikasi mengecek commit/versi terbaru dari `gazahyp/gemini-web-bridge` setiap 6 jam.
- Jika ada versi baru, banner **Update tersedia** muncul di popup beserta notifikasi tray.
- Klik **Update** / **Pasang** untuk mengunduh arsip dari GitHub, memverifikasi keutuhan zip, menjaga folder data pribadi (`.venv`, `webview-data`, `settings.json`, `accounts_cache.json`, `convs.json`, log), lalu merestart aplikasi otomatis.
