# LocalPanel

Panel hosting sederhana ala cPanel untuk server Ubuntu/Debian: **Nginx + PHP-FPM + MariaDB + PostgreSQL + Node.js**, dikelola lewat web (Flask), dengan integrasi **Cloudflare Tunnel**.

## Fitur
- **Website**: buat/hapus vhost, domain dipilih dari domain aktif di Cloudflare (subdomain + domain), publikasi otomatis lewat Cloudflare Tunnel (cek bentrok DNS sebelum dibuat).
- **Deploy Proyek**: satu menu untuk memasang proyek dari GitHub (publik / privat dengan deploy key, webhook auto-deploy), unggah ZIP, atau folder server. Jenis proyek dikenali otomatis (Laravel, CodeIgniter 3/4, PHP native, Node.js, SPA React/Vue/Vite/Angular, HTML statis), dikonfirmasi pengguna, lalu dijalankan pipeline-nya: composer/npm, `.env` & database otomatis, migrasi, impor `database/*.sql`, folder publik nginx. Antrean build tunggal, queue worker & scheduler Laravel. Bila `composer.lock` mengunci paket yang belum mendukung versi PHP server, panel mencoba memperbarui paket itu dulu, lalu bila perlu memasangnya dengan `--ignore-platform-req=php` (peringatan tampil di log). Dump SQL dari database lokal bisa diunggah di kartu Database proyek (.sql/.sql.gz/.zip, dicadangkan & bisa dikosongkan dulu) untuk aplikasi yang migrasinya tidak lengkap.
- **Aplikasi (installer sekali klik)**: WordPress, OJS, Moodle, Joomla, Drupal, SLiMS, Laravel, phpMyAdmin — versi resmi terbaru, database & akun admin dibuat otomatis.
- **Node.js** (bagian Deploy Proyek): service systemd + reverse proxy nginx (WebSocket), pilihan versi Node (sistem atau 18/20/22/24 resmi), environment, database otomatis, npm install/build/skrip, log.
- **Backup & Restore**: satu berkas `.tar.gz` per website (file + database + pengaturan panel), jadwal harian/mingguan, restore ke server lain atau domain lain (konfigurasi & URL disesuaikan otomatis).
- **Database**: MariaDB/MySQL dan PostgreSQL (buat/hapus database & user; aplikasi Node.js bisa langsung dibuatkan database PostgreSQL dengan `DATABASE_URL` otomatis; ikut backup & restore).
- **Email**: mail server per domain (Postfix + Dovecot): kotak surat dengan kuota, forwarder & catch-all, webmail Roundcube (menu Aplikasi). Email masuk lewat Cloudflare Email Routing + Email Worker (tanpa membuka port), email keluar lewat relay Brevo; MX/SPF/DMARC/DKIM ditulis otomatis ke DNS Cloudflare. Aplikasi di server bisa kirim email lewat `127.0.0.1:587`. Ikut backup & restore.
- File Manager, Services, Logs.

## Instalasi di server baru
Ubuntu 24.04/26.04 atau Debian 12+, sebagai root:

```bash
git clone https://github.com/DzikyR/cpanel.git /opt/localpanel
cd /opt/localpanel
bash install.sh --tunnel-token TOKEN_TUNNEL_CLOUDFLARE
```

Token tunnel: Cloudflare **Zero Trust → Networks → Tunnels → Create tunnel** (Cloudflared), salin token dari perintah instalasinya. Tanpa `--tunnel-token`, website hanya bisa diakses di jaringan lokal (bisa ditambahkan nanti dengan menjalankan ulang installer).

Di akhir instalasi ditampilkan alamat panel (port **2083**) dan password admin acak. Setelah login:
1. **Ganti Password**.
2. Menu **Cloudflare** → masukkan API token (izin: *Zone:Read, DNS:Edit, Cloudflare Tunnel:Edit*; untuk menu Email tambah *Workers Scripts:Edit, Email Routing Rules:Edit, Zone Settings:Edit*) agar domain muncul otomatis.

Opsi lain: `--port 8443`, `--no-node`. Installer aman dijalankan ulang.

## Pindah server
1. Server lama: menu **Backup** → *Backup sekarang* → unduh berkas `.tar.gz` (atau salin dari `/var/backups/localpanel/<domain>/`).
2. Server baru: pasang LocalPanel → menu **Backup** → *Restore* → unggah berkas (lebih dari 100 MB: salin ke `/var/backups/localpanel/<domain>/` lalu pilih dari daftar).

## Update panel
```bash
cd /opt/localpanel && git pull && systemctl restart localpanel
```

## Struktur
| Berkas | Isi |
|---|---|
| `app.py` | aplikasi web (route & halaman) |
| `apps.py` | resep installer aplikasi |
| `backup.py` | backup/restore (juga dipanggil cron: `backup.py auto`) |
| `gitdeploy.py` | deploy dari Git |
| `projects.py` | Deploy Proyek: deteksi jenis proyek & pipeline deploy |
| `nodeapp.py` | aplikasi Node.js (versi Node, service, proxy) |
| `cloudflare.py` | API Cloudflare (tunnel & DNS) |
| `pgsql.py` | database PostgreSQL (buat, hapus, dump, import) |
| `mailsrv.py` | mail server (Postfix + Dovecot, kotak surat, forwarder) |
| `brevo.py` | relay email keluar Brevo (autentikasi domain) |
| `deploy/` | konfigurasi server yang dipasang `install.sh` |

`config.json` (password admin, token Cloudflare, kredensial database) dan `keys/` dibuat per server dan **tidak** disimpan di repo.
