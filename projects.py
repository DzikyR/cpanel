"""Deploy Proyek untuk LocalPanel: satu pintu untuk memasang proyek dari GitHub, ZIP, atau folder server.

Jenis proyek dikenali otomatis dari isi kodenya (detect), lalu dijalankan dengan salah satu cara:
  - service + proxy nginx (Node.js; Python & Go menyusul) -> lihat nodeapp.py, pengaturan di config "node"
  - PHP-FPM (PHP native, Laravel, CodeIgniter 3/4) -> root nginx diarahkan ke folder publik proyek
  - nginx statis (HTML, SPA hasil build)
Pengaturan disimpan di config.json bagian "projects":
  {domain: {"type", "source": git|zip|folder, "dir", "status": draft|ok, "db", "pg", "initialized", "last"}}
Fungsi di modul ini tidak menyentuh config; app.py yang menyimpan & menerapkan vhost.
"""
import base64, json, re, secrets, shutil, subprocess, threading, time, zipfile
from pathlib import Path

import gitdeploy
import nodeapp
import pgsql

BASE = Path(__file__).resolve().parent
LOGS = BASE / "deploy-logs"
PHP = "/usr/bin/php"
COMPOSER = "/usr/bin/composer"

TYPES = {
    "node": "Node.js", "spa": "SPA (React/Vue/Vite/Angular)", "static": "HTML statis", "php": "PHP native",
    "laravel": "Laravel", "ci4": "CodeIgniter 4", "ci3": "CodeIgniter 3", "python": "Python", "go": "Go",
    "custom": "Git + perintah manual",
}
PHP_TYPES = {"php", "laravel", "ci4", "ci3"}
NEEDS_NODE = {"node", "spa", "laravel"}  # versi Node.js dipilih saat konfirmasi
SERVICE_TYPES = {"node"}  # tahap 2: python, go
DEPLOYABLE = PHP_TYPES | SERVICE_TYPES | {"spa", "static"}

# kerangka server Node.js (bukan SPA): {paket: label}
NODE_SERVERS = {"next": "Next.js", "nuxt": "Nuxt", "@nestjs/core": "NestJS", "@remix-run/serve": "Remix",
                "@remix-run/node": "Remix", "@sveltejs/adapter-node": "SvelteKit", "@astrojs/node": "Astro",
                "@adonisjs/core": "AdonisJS", "express": "Express", "fastify": "Fastify", "koa": "Koa",
                "@hapi/hapi": "hapi", "hono": "Hono", "socket.io": "Socket.IO"}
SPA_TOOLS = {"@angular/core": "Angular", "react-scripts": "React (Create React App)", "@vue/cli-service": "Vue CLI",
             "astro": "Astro", "gatsby": "Gatsby", "@sveltejs/kit": "SvelteKit", "vite": "Vite", "parcel": "Parcel"}
DEV_SERVER_RE = re.compile(r"^\s*(vite|react-scripts start|ng serve|vue-cli-service serve|astro dev|gatsby develop|parcel)\b")
SPA_OUT = ("dist", "build", "out", "public")

_locks = {}


def log_path(domain):
    return LOGS / f"project-{domain}.log"


def read_log(domain):
    p = log_path(domain)
    return p.read_text(errors="replace")[-20000:] if p.exists() else ""


def is_running(domain):
    lock = _locks.get(domain)
    return bool(lock and lock.locked())


# ---------- baca berkas proyek ----------
def _json(path):
    try:
        return json.loads(Path(path).read_text(errors="replace"))
    except (OSError, ValueError):
        return {}


def _text(path):
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def _lock_version(d, package):
    """Versi paket Composer terpasang menurut composer.lock (mis. 11.9.0), atau None."""
    for p in _json(d / "composer.lock").get("packages", []):
        if p.get("name") == package:
            return p.get("version", "").lstrip("v") or None
    return None


def _short(constraint):
    """'^11.0' -> '11', '~4.5.1' -> '4.5' (untuk label)."""
    m = re.search(r"\d+(\.\d+)?", constraint or "")
    return m.group(0).removesuffix(".0") if m else None


# ---------- versi PHP ----------
def _ver(s):
    parts = [int(x) for x in re.findall(r"\d+", s)[:3]]
    return tuple(parts + [0] * (3 - len(parts)))


def _atom_ok(atom, v):
    m = re.match(r"^(\^|~|>=|<=|>|<|!=|==|=)?\s*v?([\d.*x]+)$", atom)
    if not m:
        return True  # batasan yang tidak dikenali tidak dianggap bentrok
    op, raw = m.group(1) or "", m.group(2)
    nums = [int(x) for x in re.findall(r"\d+", raw.split("*")[0].split("x")[0])]
    if not nums:
        return True
    base = tuple(nums + [0] * (3 - len(nums)))[:3]
    if op == "^":
        upper = (base[0] + 1, 0, 0) if base[0] else (0, base[1] + 1, 0)
        return base <= v < upper
    if op == "~":
        upper = (base[0] + 1, 0, 0) if len(nums) <= 2 else (base[0], base[1] + 1, 0)
        return base <= v < upper
    if op in (">=", ">", "<=", "<", "!="):
        return {">=": v >= base, ">": v > base, "<=": v <= base, "<": v < base, "!=": v != base}[op]
    # tanpa operator / wildcard: cocokkan sepanjang angka yang ditulis (8.1 = 8.1.x)
    return v[:len(nums)] == tuple(nums)


def php_allows(constraint, version):
    """Apakah batasan Composer (mis. '^7.4|^8.0', '>=8.1 <8.4') mengizinkan versi PHP ini."""
    if not constraint or not constraint.strip():
        return True
    v = _ver(version)
    for alt in re.split(r"\s*\|\|?\s*", constraint.strip()):
        # rentang tanda hubung: '8.1 - 8.5' = >=8.1 <8.6 ; '8.1 - 8.5.2' = >=8.1 <=8.5.2
        alt = re.sub(r"v?([\d.]+)\s+-\s+v?([\d.]+)", lambda m: f">={m.group(1)} " + (
            f"<={m.group(2)}" if m.group(2).count(".") >= 2 else
            f"<{'.'.join(map(str, _ver(m.group(2))[:m.group(2).count('.')] + (_ver(m.group(2))[m.group(2).count('.')] + 1,)))}"),
            alt)
        atoms = [a for a in re.split(r"[\s,]+", re.sub(r"(>=|<=|>|<|!=|==|=|\^|~)\s+", r"\1", alt)) if a]
        if all(_atom_ok(a, v) for a in atoms):
            return True
    return False


def php_blockers(app_dir, version):
    """Paket di composer.lock (non-dev) yang membatasi PHP sehingga versi server tidak diizinkan.
    [(nama, versi, batasan)]. Contoh: phpoffice/phpspreadsheet 1.30.1 meminta 'php >=7.4.0 <8.5.0'."""
    return [(p["name"], p.get("version", ""), p["require"]["php"])
            for p in _json(Path(app_dir) / "composer.lock").get("packages", [])
            if (p.get("require") or {}).get("php") and not php_allows(p["require"]["php"], version)]


# ---------- deteksi ----------
def _db_from_value(v):
    v = (v or "").strip().strip("'\"").lower()
    if v.startswith(("pgsql", "postgre", "postgres")):
        return "pgsql"
    if v.startswith(("mysql", "mariadb")):
        return "mysql"
    return None


def _env_value(text, key):
    m = re.search(rf"(?m)^\s*#?\s*{re.escape(key)}\s*=\s*(.*)$", text)
    return m.group(1).strip() if m else None


def _node(d, out):
    pkg = _json(d / "package.json")
    deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
    scripts = pkg.get("scripts") or {}
    out["evidence"].append("package.json")
    nextcfg = next((d / f for f in ("next.config.js", "next.config.mjs", "next.config.ts") if (d / f).is_file()), None)
    static_next = nextcfg and re.search(r"""output\s*:\s*['"]export['"]""", _text(nextcfg))
    kit_static = "@sveltejs/adapter-static" in deps
    server = next((p for p in NODE_SERVERS if p in deps and not (p == "@sveltejs/adapter-node" and kit_static)), None)
    if server and not static_next:
        out.update(type="node", framework=NODE_SERVERS[server], version=_short(deps[server]))
        out["evidence"].append(f"dependensi {server}")
    elif static_next or (scripts.get("build") and (any(t in deps for t in SPA_TOOLS)
                                                   or DEV_SERVER_RE.match(scripts.get("start", "")))):
        tool = "next" if static_next else next((t for t in SPA_TOOLS if t in deps), None)
        out.update(type="spa", framework="Next.js (static export)" if static_next else SPA_TOOLS.get(tool, "build statis"),
                   version=_short(deps.get(tool, "")) if tool else None)
        out["evidence"].append("skrip build" + (f" + {tool}" if tool else ""))
    elif scripts.get("start") or any((d / f).is_file() for f in (pkg.get("main") or "server.js", "server.js", "app.js", "index.js")):
        out.update(type="node", framework="Node.js")
    elif scripts.get("build"):
        out.update(type="spa", framework="build statis")
    else:
        return False
    if out["type"] == "node":
        out["db"] = nodeapp.inspect(d)["db"]
        out["start"] = node_start(d, out["framework"])
        if out["framework"] == "SvelteKit" and "@sveltejs/adapter-node" not in deps:
            out["warnings"].append("SvelteKit perlu @sveltejs/adapter-node agar bisa berjalan sebagai server Node.js.")
    if (engines := (pkg.get("engines") or {}).get("node")):
        out["node_engines"] = engines
    return True


def node_start(d, framework):
    """Perintah start yang tepat untuk kerangka Node.js tertentu."""
    scripts = (_json(d / "package.json").get("scripts") or {})
    if framework == "Nuxt" and not scripts.get("start"):
        return "node .output/server/index.mjs"
    if framework == "NestJS" and scripts.get("start:prod"):
        return "npm run start:prod"
    return nodeapp.guess_start(d)


def _php_db(d, texts):
    """Database aplikasi PHP native: dari .env.example, kode koneksi, atau dump SQL."""
    example = _text(d / ".env.example")
    for key in ("DB_CONNECTION", "DB_DRIVER", "DB_TYPE"):
        if (db := _db_from_value(_env_value(example, key))):
            return db
    code = "\n".join(texts)
    if re.search(r"pg_connect|pgsql:", code):
        return "pgsql"
    if re.search(r"mysqli|mysql:host|mysql_connect", code) or gitdeploy.find_sql_dump(d) or _env_value(example, "DB_HOST"):
        return "mysql"
    return None


def detect(app_dir, php_version="8.5"):
    """Kenali jenis proyek dari isi folder. Hasil:
    {type, framework, version, label, evidence[], db, root, fallback, deny[], warnings[], deployable, start}"""
    d = Path(app_dir)
    out = {"type": None, "framework": None, "version": None, "evidence": [], "db": None, "root": ".",
           "fallback": None, "deny": [], "warnings": [], "start": None}
    composer = _json(d / "composer.json")
    require = {**(composer.get("require") or {}), **(composer.get("require-dev") or {})}
    if (d / "artisan").is_file() and ("laravel/framework" in require or (d / "bootstrap" / "app.php").is_file()):
        out.update(type="laravel", framework="Laravel", root="public",
                   version=_lock_version(d, "laravel/framework") or _short(require.get("laravel/framework")))
        out["evidence"].append("artisan + laravel/framework")
        out["db"] = _db_from_value(_env_value(_text(d / ".env.example"), "DB_CONNECTION"))
    elif (d / "spark").is_file() or "codeigniter4/framework" in require:
        m = re.search(r"CI_VERSION\s*=\s*'([\d.]+)'", _text(d / "vendor/codeigniter4/framework/system/CodeIgniter.php")
                      or _text(d / "system/CodeIgniter.php"))
        out.update(type="ci4", framework="CodeIgniter 4", root="public",
                   version=_lock_version(d, "codeigniter4/framework") or (m.group(1) if m else None))
        out["evidence"].append("spark / codeigniter4/framework")
        env = _text(d / "env") + _text(d / ".env.example")
        conf = _text(d / "app/Config/Database.php")
        drv = _env_value(env, "database.default.DBDriver") or (re.search(r"'DBDriver'\s*=>\s*'(\w+)'", conf) or [None, None])[1]
        out["db"] = _db_from_value(drv) if (_env_value(env, "database.default.database") or "'database'" in conf) else None
    elif (d / "system/core/CodeIgniter.php").is_file() and (d / "application").is_dir():
        m = re.search(r"define\('CI_VERSION',\s*'([\d.]+)'\)", _text(d / "system/core/CodeIgniter.php"))
        out.update(type="ci3", framework="CodeIgniter 3", version=m.group(1) if m else None,
                   deny=["application", "system"])
        out["evidence"].append("system/core/CodeIgniter.php + application/")
        conf = _text(d / "application/config/database.php")
        drv = re.search(r"'dbdriver'\s*=>\s*'(\w+)'", conf)
        libs = re.search(r"\$autoload\['libraries'\]\s*=\s*(?:array\(|\[)([^)\]]*)", _text(d / "application/config/autoload.php"))
        uses_db = (libs and "database" in libs.group(1)) or gitdeploy.find_sql_dump(d) \
            or re.search(r"'database'\s*=>\s*'[^']+'", conf)
        out["db"] = (_db_from_value(drv.group(1)) or "mysql") if drv and uses_db else None
        out["warnings"].append(f"CodeIgniter 3 dibuat untuk PHP 5.6–8.x lama; di PHP {php_version} kemungkinan muncul "
                               "error/deprecated. Uji semua halaman setelah deploy.")
    elif (d / "manage.py").is_file():
        out.update(type="python", framework="Django")
        out["evidence"].append("manage.py")
    elif (d / "go.mod").is_file():
        mod = _text(d / "go.mod")
        fw = next((n for k, n in (("gin-gonic/gin", "Gin"), ("labstack/echo", "Echo"), ("gofiber/fiber", "Fiber"),
                                  ("go-chi/chi", "Chi")) if k in mod), "Go")
        m = re.search(r"(?m)^go\s+([\d.]+)", mod)
        out.update(type="go", framework=fw, version=m.group(1) if m else None)
        out["evidence"].append("go.mod")
    elif (d / "package.json").is_file() and _node(d, out):
        pass
    elif (d / "requirements.txt").is_file() or (d / "pyproject.toml").is_file():
        reqs = (_text(d / "requirements.txt") + _text(d / "pyproject.toml")).lower()
        fw = next((n for k, n in (("django", "Django"), ("fastapi", "FastAPI"), ("flask", "Flask")) if k in reqs), "Python")
        out.update(type="python", framework=fw)
        out["evidence"].append("requirements.txt / pyproject.toml")
    elif composer or list(d.glob("*.php")) or (d / "public/index.php").is_file():
        out.update(type="php", framework="PHP native")
        if not (d / "index.php").is_file() and (d / "public/index.php").is_file():
            out["root"] = "public"
        out["evidence"].append("composer.json" if composer else "berkas .php")
        out["db"] = _php_db(d, [_text(f)[:20000] for f in list(d.glob("*.php"))[:30] + list(d.glob("*/*.php"))[:60]])
    elif (root := next((r for r in (".", "public", "dist", "build", "docs", "site") if (d / r / "index.html").is_file()), None)):
        out.update(type="static", framework="HTML", root=root)
        out["evidence"].append(f"{root}/index.html" if root != "." else "index.html")

    if out["type"] in PHP_TYPES and (need := (composer.get("require") or {}).get("php")) \
            and not php_allows(need, php_version):
        out["warnings"].append(f"composer.json meminta PHP {need}, server memakai PHP {php_version}. "
                               "Aplikasi mungkin gagal berjalan.")
    if out["type"] in PHP_TYPES and (blk := php_blockers(d, php_version)):
        out["warnings"].append(
            f"composer.lock mengunci paket yang belum mendukung PHP {php_version}: "
            + ", ".join(f"{n} {v} (php {c})" for n, v, c in blk)
            + ". Saat deploy panel mencoba memperbarui paket tersebut; bila tidak ada versi yang cocok, paket dipasang "
              "dengan mengabaikan batas versi PHP-nya (ekstensi PHP tetap diperiksa). Uji fitur yang memakai paket itu "
              "setelah deploy, atau perbarui composer.lock di repo.")
    if out["type"] in ("python", "go"):
        out["warnings"].append(f"Deploy {TYPES[out['type']]} menyusul di tahap 2.")
    if out["type"] == "spa":
        out["fallback"] = "/index.html"
    out["deployable"] = out["type"] in DEPLOYABLE
    out["label"] = " ".join(x for x in (out["framework"], out["version"]) if x) if out["type"] else "Tidak dikenali"
    return out


def candidates(app_dir):
    """Subfolder (1 tingkat) yang berisi proyek yang dikenali; untuk repo monorepo (mis. backend/, frontend/)."""
    d = Path(app_dir)
    if not d.is_dir():
        return []
    out = []
    for sub in sorted(p for p in d.iterdir() if p.is_dir() and not p.name.startswith(".")
                      and p.name not in ("node_modules", "vendor")):
        det = detect(sub)
        if det["type"]:
            out.append((sub.name, det["label"]))
    return out[:10]


def plan(det, p):
    """Langkah deploy yang akan dijalankan (untuk halaman konfirmasi)."""
    t, d = det["type"], Path(p["dir"])
    has_pkg_build = bool((_json(d / "package.json").get("scripts") or {}).get("build"))
    composer = (d / "composer.json").is_file()
    dump = gitdeploy.find_sql_dump(d)
    db = {"mysql": "MySQL", "pgsql": "PostgreSQL"}.get(p.get("want_db") or det["db"])
    steps = []
    if t == "node":
        return ["npm install", "npm run build (bila ada)", "isi environment otomatis dari .env.example"
                + (f" + database {db}" if db else ""), "migrasi Prisma (bila ada)",
                f"jalankan {det.get('start') or 'npm start'} sebagai service"]
    if t == "spa":
        return ["npm install", "npm run build", "folder hasil build (dist/ build/ out/) disajikan nginx",
                "semua rute diarahkan ke index.html (SPA)"]
    if t == "static":
        return [f"sajikan {det['root']}/ langsung lewat nginx"]
    if composer:
        steps.append("composer install --no-dev")
    if db:
        steps.append(f"buat database {db}")
    steps += {"laravel": [".env dari .env.example (APP_KEY, APP_URL, database)"]
              + (["npm install + npm run build (aset Vite)"] if has_pkg_build else [])
              + ([f"import {dump.name}"] if dump and db else [])
              + ["php artisan migrate --force"] + (["php artisan db:seed (deploy pertama)"] if db and not dump else [])
              + ["php artisan storage:link", "php artisan optimize"],
              "ci4": [".env dari berkas env (baseURL, database)"] + ([f"import {dump.name}"] if dump and db else [])
              + ["php spark migrate --all (bila ada migrasi)"],
              "ci3": ["isi base_url" + (" & database.php" if db else "")] + ([f"import {dump.name}"] if dump and db else []),
              "php": ([".env dari .env.example (database)"] if (d / ".env.example").is_file() and db else [])
              + ([f"import {dump.name}"] if dump and db else [])}.get(t, [])
    steps.append(f"root nginx → {det['root'] if det['root'] != '.' else 'folder proyek'} (PHP {php_version()})")
    return steps


def php_version():
    p = subprocess.run([PHP, "-r", "echo PHP_VERSION;"], capture_output=True, text=True)
    return ".".join(p.stdout.strip().split(".")[:2]) or "8"


# ---------- sumber kode: ZIP ----------
def extract_zip(path, dest):
    """Ekstrak ZIP proyek ke dest; satu folder pembungkus di dalam ZIP dilepas. .env yang ada tidak ditimpa."""
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if not n.startswith("__MACOSX/")]
        tops = {n.split("/", 1)[0] for n in names}
        prefix = f"{tops.pop()}/" if len(tops) == 1 and all("/" in n for n in names) else ""
        count = 0
        for info in z.infolist():
            if info.filename.startswith("__MACOSX/") or not info.filename.startswith(prefix):
                continue
            rel = info.filename[len(prefix):]
            if not rel:
                continue
            target = (dest / rel).resolve()
            if target != root and root not in target.parents:
                raise RuntimeError(f"Path tidak aman di ZIP: {info.filename}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if rel == ".env" and target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            count += 1
    return count


# ---------- konfigurasi aplikasi ----------
def _set_env(text, values, sep="="):
    """Isi KEY<sep>VALUE di teks .env: baris yang ada (termasuk yang dikomentari) diganti, sisanya ditambahkan.
    Nilai yang ditulis panel (host, nama, URL, password url-safe) tanpa spasi, jadi tidak perlu tanda kutip."""
    for k, v in values.items():
        line = f"{k}{sep}{v}"
        text, n = re.subn(rf"(?m)^#?\s*{re.escape(k)}\s*=.*$", lambda _: line, text, count=1)
        if not n:
            text = text.rstrip("\n") + f"\n{line}\n"
    return text


def db_values(db, pg):
    """(driver, host, port, name, user, password) database proyek; PostgreSQL diutamakan."""
    if pg:
        return "pgsql", "127.0.0.1", "5432", pg["name"], pg["user"], pg["password"]
    if db:
        return "mysql", "127.0.0.1", "3306", db["name"], db["user"], db["password"]
    return None


def save_sql_upload(upload, dest):
    """Simpan dump SQL unggahan (.sql, .sql.gz, atau .zip berisi .sql) sebagai berkas .sql di dest. Kembalikan Path."""
    import gzip
    name = (upload.filename or "").lower()
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / f"upload-{time.strftime('%Y%m%d-%H%M%S')}.sql"
    if name.endswith(".sql"):
        upload.save(out)
    elif name.endswith(".sql.gz"):
        with gzip.open(upload.stream) as src, open(out, "wb") as f:
            shutil.copyfileobj(src, f)
    elif name.endswith(".zip"):
        with zipfile.ZipFile(upload.stream) as z:
            sqls = sorted((i for i in z.infolist() if i.filename.lower().endswith(".sql") and not i.is_dir()),
                          key=lambda i: i.file_size, reverse=True)
            if not sqls:
                raise RuntimeError("ZIP tidak berisi berkas .sql")
            with z.open(sqls[0]) as src, open(out, "wb") as f:
                shutil.copyfileobj(src, f)
    else:
        raise RuntimeError("Pilih berkas .sql, .sql.gz, atau .zip berisi .sql")
    out.chmod(0o600)
    return out


def laravel_env(d, url, db, pg):
    """.env Laravel dari .env.example. Kembalikan pesan, atau None bila .env sudah ada."""
    env = d / ".env"
    if env.exists():
        return None
    text = _text(d / ".env.example") or "APP_NAME=Laravel\n"
    values = {"APP_ENV": "production", "APP_DEBUG": "false", "APP_URL": url}
    if not re.search(r"(?m)^APP_KEY=\S", text):
        values["APP_KEY"] = "base64:" + base64.b64encode(secrets.token_bytes(32)).decode()
    if (v := db_values(db, pg)):
        values.update(DB_CONNECTION=v[0], DB_HOST=v[1], DB_PORT=v[2], DB_DATABASE=v[3], DB_USERNAME=v[4], DB_PASSWORD=v[5])
    env.write_text(_set_env(text, values))
    env.chmod(0o640)
    if _env_value(env.read_text(), "DB_CONNECTION") == "sqlite":
        (d / "database").mkdir(exist_ok=True)
        (d / "database" / "database.sqlite").touch()
        return ".env dibuat (database SQLite: database/database.sqlite)"
    return ".env dibuat dari .env.example"


def ci4_env(d, url, db, pg):
    """.env CodeIgniter 4 dari berkas 'env' bawaan. Kembalikan pesan, atau None bila .env sudah ada."""
    env = d / ".env"
    if env.exists():
        return None
    values = {"CI_ENVIRONMENT": "production", "app.baseURL": url.rstrip("/") + "/"}
    if (v := db_values(db, pg)):
        values.update({"database.default.hostname": v[1], "database.default.database": v[3],
                       "database.default.username": v[4], "database.default.password": v[5],
                       "database.default.DBDriver": "Postgre" if v[0] == "pgsql" else "MySQLi",
                       "database.default.port": v[2]})
    env.write_text(_set_env(_text(d / "env") or _text(d / ".env.example"), values, sep=" = "))
    env.chmod(0o640)
    return ".env dibuat dari berkas env"


def ci3_config(d, url, db, pg):
    """Isi base_url & koneksi database CodeIgniter 3 bila masih bawaan. Kembalikan daftar berkas yang diubah."""
    changed = []
    cfgf = d / "application/config/config.php"
    text = _text(cfgf)
    new = re.sub(r"(\$config\['base_url'\]\s*=\s*)'(|https?://localhost[^']*)';", rf"\1'{url.rstrip('/')}/';", text, count=1)
    if new != text:
        cfgf.write_text(new)
        changed.append("application/config/config.php (base_url)")
    if (v := db_values(db, pg)):
        dbf = d / "application/config/database.php"
        text = _text(dbf)
        new = text
        for key, val in (("hostname", v[1]), ("username", v[4]), ("password", v[5]), ("database", v[3]),
                         ("dbdriver", "postgre" if v[0] == "pgsql" else "mysqli")):
            new = re.sub(rf"('{key}'\s*=>\s*)'[^']*'", lambda m: f"{m.group(1)}'{val}'", new, count=1)
        if v[0] == "pgsql":
            new = re.sub(r"('port'\s*=>\s*)\d+", r"\g<1>5432", new, count=1)
        if new != text:
            dbf.write_text(new)
            changed.append("application/config/database.php")
    return changed


GENERIC_DB_KEYS = {"DB_HOST": 1, "DB_PORT": 2, "DB_NAME": 3, "DB_DATABASE": 3, "DB_USER": 4, "DB_USERNAME": 4,
                   "DB_PASS": 5, "DB_PASSWORD": 5}


def generic_env(d, db, pg):
    """.env PHP native dari .env.example: hanya kunci database yang memang ada di contoh yang diisi."""
    env, example = d / ".env", d / ".env.example"
    if env.exists() or not example.is_file() or not (v := db_values(db, pg)):
        return None
    text = example.read_text(errors="replace")
    values = {k: v[i] for k, i in GENERIC_DB_KEYS.items() if _env_value(text, k) is not None}
    if _env_value(text, "DATABASE_URL") is not None:
        values["DATABASE_URL"] = (f"{'postgresql' if v[0] == 'pgsql' else 'mysql'}://{v[4]}:{v[5]}@{v[1]}:{v[2]}/{v[3]}")
    env.write_text(_set_env(text, values))
    env.chmod(0o640)
    return ".env dibuat dari .env.example"


def write_db_config(t, d, url, db, pg):
    """Masukkan kredensial database (baru dibuat) ke konfigurasi proyek yang sudah berjalan. Kembalikan pesan atau None."""
    d, env = Path(d), Path(d) / ".env"
    v = db_values(db, pg)
    if not v:
        return None
    if t == "ci3":
        return ", ".join(ci3_config(d, url, db, pg)) or None
    if not env.exists():
        return {"laravel": laravel_env, "ci4": ci4_env}.get(t, lambda d, url, db, pg: generic_env(d, db, pg))(d, url, db, pg)
    text = env.read_text(errors="replace")
    if t == "laravel":
        text = _set_env(text, dict(DB_CONNECTION=v[0], DB_HOST=v[1], DB_PORT=v[2], DB_DATABASE=v[3],
                                   DB_USERNAME=v[4], DB_PASSWORD=v[5]))
    elif t == "ci4":
        text = _set_env(text, {"database.default.hostname": v[1], "database.default.database": v[3],
                               "database.default.username": v[4], "database.default.password": v[5],
                               "database.default.DBDriver": "Postgre" if v[0] == "pgsql" else "MySQLi",
                               "database.default.port": v[2]}, sep=" = ")
    else:
        text = _set_env(text, {k: v[i] for k, i in GENERIC_DB_KEYS.items() if _env_value(text, k) is not None})
    env.write_text(text)
    return ".env diperbarui dengan koneksi database"


def spa_out(d):
    """Folder hasil build SPA yang berisi index.html."""
    for name in SPA_OUT:
        if (d / name / "index.html").is_file():
            return name
    for sub in sorted((d / "dist").glob("*/browser")) + sorted((d / "dist").glob("*")):  # Angular: dist/<app>/browser
        if (sub / "index.html").is_file():
            return str(sub.relative_to(d))
    return None


# ---------- pipeline deploy (PHP & statis; Node.js lewat nodeapp.task) ----------
class _Run:
    """Konteks satu deploy: menjalankan perintah sebagai www-data di folder proyek dan menulis log."""

    def __init__(self, www, domain, p, ctx, log):
        self.d, self.site, self.p, self.ctx, self.log = Path(p["dir"]), www / domain, p, ctx, log
        self.db, self.pg, self.first = ctx.get("db"), ctx.get("pg"), ctx.get("first", False)
        self.result = {}
        self.env = {"PATH": f"{nodeapp.runtime_bin(ctx.get('node_version', 'system'))}:/usr/local/bin:/usr/bin:/bin",
                    "HOME": str(self.site), "COMPOSER_HOME": str(self.site / ".composer"), "COMPOSER_NO_INTERACTION": "1",
                    "npm_config_cache": str(self.site / ".npm"), "NPM_CONFIG_UPDATE_NOTIFIER": "false",
                    "NPM_CONFIG_FUND": "false", "NPM_CONFIG_AUDIT": "false", **ctx.get("env", {})}

    def note(self, msg):
        if msg:
            self.log.write(f"\n• {msg}\n")
            self.log.flush()

    def own(self):
        for path in {self.site, self.d}:
            subprocess.run(["chown", "-R", "www-data:www-data", str(path)])

    def sh(self, title, cmd, fatal=True, extra=None, timeout=1800, error=None):
        self.log.write(f"\n$ {title}\n")
        self.log.flush()
        p = subprocess.run(cmd, cwd=self.d, env=dict(self.env, **(extra or {})), user="www-data", group="www-data",
                           extra_groups=[], stdout=self.log, stderr=subprocess.STDOUT, timeout=timeout)
        if p.returncode != 0:
            if fatal:
                raise RuntimeError(f"{title} gagal (exit {p.returncode})" + (f": {error}" if error else ""))
            self.log.write(f"⚠ {title} gagal (exit {p.returncode}); deploy dilanjutkan\n")
        return p.returncode == 0

    def composer(self):
        if not ((self.d / "composer.json").is_file() and ((self.d / "composer.lock").is_file() or not (self.d / "vendor").is_dir())):
            return
        install = [COMPOSER, "install", "--no-dev", "--optimize-autoloader", "--no-progress"]
        lock, ver = self.d / "composer.lock", php_version()
        blk = php_blockers(self.d, ver) if lock.is_file() else []
        if blk:
            # composer.lock dibuat di PHP lama: paket terkunci menolak PHP server sehingga 'composer install' pasti gagal.
            self.note(f"composer.lock mengunci paket yang belum mendukung PHP {ver}:\n"
                      + "\n".join(f"    - {n} {v} meminta php {c}" for n, v, c in blk))
            saved = lock.read_bytes()
            ok = self.sh("composer update (hanya paket di atas, tetap dalam batasan composer.json)",
                         [COMPOSER, "update", *[n for n, _, _ in blk], "--with-all-dependencies", "--no-install",
                          "--no-scripts", "--no-progress"], fatal=False)
            if ok and not (left := php_blockers(self.d, ver)):
                self.note("composer.lock diperbarui; semua paket kini mendukung PHP " + ver)
            else:
                lock.write_bytes(saved)  # kembali ke versi repo; lalu pasang dengan mengabaikan batas versi PHP saja
                names = ", ".join(n for n, _, _ in blk)
                self.note(f"Tidak ada versi {names} yang cocok dengan PHP {ver} dalam batasan composer.json. "
                          "Paket dipasang dengan --ignore-platform-req=php (ekstensi PHP tetap diperiksa).\n"
                          "  ⚠ Uji fitur yang memakai paket tersebut; solusi permanen: perbarui dependensi di repo.")
                install.append("--ignore-platform-req=php")
                self.result.setdefault("warnings", []).append(f"Dipasang dengan mengabaikan batas PHP: {names}")
        self.sh("composer install", install)

    def npm_build(self, required):
        scripts = _json(self.d / "package.json").get("scripts") or {}
        if not (self.d / "package.json").is_file():
            if required:
                raise RuntimeError(f"package.json tidak ada di {self.d}")
            return
        dev = {"NODE_ENV": "development"}  # devDependencies (vite, dll.) dibutuhkan untuk build
        if not ((self.d / "package-lock.json").is_file() and self.sh("npm ci", ["npm", "ci"], fatal=False, extra=dev)):
            self.sh("npm install", ["npm", "install"], extra=dev)
        if scripts.get("build"):
            self.sh("npm run build", ["npm", "run", "build"], extra={"NODE_ENV": "production"})
        elif required:
            raise RuntimeError("package.json tidak punya skrip build")

    def import_dump(self):
        dump = gitdeploy.find_sql_dump(self.d)
        if not (self.first and dump and (self.db or self.pg)):
            return False
        self.log.write(f"\n$ import {dump.relative_to(self.d)} ke database\n")
        self.log.flush()
        if self.pg:
            pgsql.import_sql(self.pg, dump)
        else:
            gitdeploy.import_sql(self.db["name"], dump)
        self.log.write("Import selesai\n")
        return True


MIGRATE_HINT = ("migrasi gagal pada database kosong (deploy pertama). Biasanya migrasi di repo tidak lengkap: sebagian "
                "tabel dulu dibuat langsung di database lokal, bukan lewat migrasi. Solusi: ekspor database lokal (.sql), "
                "unggah di kartu Database proyek ini (centang 'kosongkan database'), lalu deploy ulang; atau perbaiki "
                "migrasinya di repo.")


def _laravel(r):
    r.composer()
    r.note(laravel_env(r.d, r.ctx["url"], r.db, r.pg) or ".env sudah ada (tidak diubah)")
    r.own()
    if (_json(r.d / "package.json").get("scripts") or {}).get("build"):
        r.npm_build(False)
    imported = r.import_dump() or r.ctx.get("imported")  # dump dari repo atau diunggah lewat panel
    artisan = [PHP, "artisan"]
    r.sh("php artisan migrate --force", artisan + ["migrate", "--force"],
         error=MIGRATE_HINT if r.first and not imported else None)
    if r.first and (r.db or r.pg) and not imported:
        r.sh("php artisan db:seed --force (deploy pertama)", artisan + ["db:seed", "--force"], fatal=False)
    if not (r.d / "public" / "storage").exists():
        r.sh("php artisan storage:link", artisan + ["storage:link"], fatal=False)
    r.sh("php artisan optimize", artisan + ["optimize"], fatal=False)


def _ci4(r):
    r.composer()
    r.note(ci4_env(r.d, r.ctx["url"], r.db, r.pg) or ".env sudah ada (tidak diubah)")
    r.own()
    imported = r.import_dump() or r.ctx.get("imported")
    if any((r.d / "app/Database/Migrations").glob("*.php")):
        r.sh("php spark migrate --all", [PHP, "spark", "migrate", "--all"],
             error=MIGRATE_HINT if r.first and not imported else None)


def _ci3(r):
    r.composer()
    for f in ci3_config(r.d, r.ctx["url"], r.db, r.pg):
        r.note(f"diisi otomatis: {f}")
    r.own()
    r.import_dump()


def _php(r):
    r.composer()
    if r.first:
        r.note(generic_env(r.d, r.db, r.pg))
    r.own()
    r.import_dump()


def _static(r):
    r.note("HTML statis: tidak ada langkah build")


def _custom(r):
    r.note("Perintah setelah deploy sudah dijalankan saat git pull (pengaturan lama)")


def _spa(r):
    r.npm_build(True)
    out = spa_out(r.d)
    if not out:
        raise RuntimeError("Folder hasil build (berisi index.html) tidak ditemukan: dist/, build/, out/")
    r.note(f"hasil build: {out}/")
    r.result.update(root=out, fallback="/index.html")


PIPELINES = {"laravel": _laravel, "ci4": _ci4, "ci3": _ci3, "php": _php, "static": _static, "spa": _spa, "custom": _custom}


def deploy(www, domain, p, ctx, on_done=None):
    """Jalankan pipeline sesuai jenis proyek di background. on_done(ok, result); SPA mengisi result["root"] (folder
    hasil build, relatif terhadap folder proyek). ctx: url, db, pg, first, node_version, env. False bila sedang berjalan."""
    lock = _locks.setdefault(domain, threading.Lock())
    if not lock.acquire(blocking=False):
        return False

    def job():
        LOGS.mkdir(exist_ok=True)
        ok, r = True, None
        with open(log_path(domain), "w") as log:
            log.write(f"Deploy {domain} — {TYPES.get(p['type'], p['type'])} — {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
                      f"Folder: {p['dir']}\n")
            try:
                if not Path(p["dir"]).is_dir():
                    raise RuntimeError(f"Folder proyek {p['dir']} tidak ada")
                r = _Run(www, domain, p, ctx, log)
                with nodeapp.build_slot(log):
                    r.own()
                    PIPELINES[p["type"]](r)
                    r.own()
                log.write("\n✅ Deploy berhasil\n")
            except Exception as e:
                ok = False
                log.write(f"\n❌ Deploy gagal: {e}\n")
        try:
            if on_done:
                on_done(ok, r.result if r else {})
        finally:
            lock.release()

    threading.Thread(target=job, daemon=True).start()
    return True
