"""Uji deteksi & konfigurasi Deploy Proyek. Jalankan: python3 -m unittest discover -s tests"""
import json, sys, tempfile, unittest, zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import projects  # noqa: E402
import nodeapp  # noqa: E402


def make(files):
    """Folder proyek sementara dari {path: isi}; isi dict ditulis sebagai JSON."""
    d = Path(tempfile.mkdtemp())
    for rel, content in files.items():
        f = d / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(content) if isinstance(content, dict) else content)
    return d


LARAVEL = {"artisan": "<?php", "bootstrap/app.php": "<?php",
           "composer.json": {"require": {"php": "^8.2", "laravel/framework": "^11.0"}},
           "composer.lock": {"packages": [{"name": "laravel/framework", "version": "v11.9.2"}]},
           ".env.example": "APP_NAME=Laravel\nAPP_KEY=\nAPP_URL=http://localhost\nDB_CONNECTION=mysql\n# DB_HOST=127.0.0.1\nDB_DATABASE=laravel\n"}
CI4 = {"spark": "<?php", "composer.json": {"require": {"php": "^8.1", "codeigniter4/framework": "^4.5"}},
       "env": "# CI_ENVIRONMENT = production\n# app.baseURL = ''\n# database.default.hostname = localhost\n"
              "# database.default.database = ci4\n# database.default.username = root\n# database.default.password = root\n"
              "# database.default.DBDriver = MySQLi\n# database.default.port = 3306\n"}
CI3 = {"index.php": "<?php", "system/core/CodeIgniter.php": "<?php define('CI_VERSION', '3.1.13');",
       "application/config/config.php": "<?php\n$config['base_url'] = '';\n",
       "application/config/autoload.php": "<?php\n$autoload['libraries'] = array('database', 'session');\n",
       "application/config/database.php": "<?php\n$db['default'] = array(\n\t'hostname' => 'localhost',\n"
                                           "\t'username' => '',\n\t'password' => '',\n\t'database' => '',\n\t'dbdriver' => 'mysqli',\n);\n"}
DB = {"name": "site_db", "user": "site_user", "password": "s3cret"}


class Detect(unittest.TestCase):
    def test_laravel(self):
        det = projects.detect(make(LARAVEL))
        self.assertEqual((det["type"], det["version"], det["root"], det["db"]), ("laravel", "11.9.2", "public", "mysql"))
        self.assertEqual(det["label"], "Laravel 11.9.2")
        self.assertTrue(det["deployable"])

    def test_laravel_old_php_warns(self):
        files = dict(LARAVEL, **{"composer.json": {"require": {"php": "^7.3|^8.0 <8.2", "laravel/framework": "^8.0"}}})
        det = projects.detect(make(files), php_version="8.5")
        self.assertTrue(any("PHP" in w for w in det["warnings"]), det["warnings"])

    def test_lock_package_blocks_php(self):
        # kasus penjadwalan: composer.json mengizinkan PHP 8.5, tetapi paket di composer.lock tidak
        lock = {"packages": [{"name": "laravel/framework", "version": "v11.47.0", "require": {"php": "^8.2"}},
                             {"name": "nette/utils", "version": "v4.1.1", "require": {"php": "8.2 - 8.5"}},
                             {"name": "phpoffice/phpspreadsheet", "version": "1.30.1", "require": {"php": ">=7.4.0 <8.5.0"}}]}
        d = make(dict(LARAVEL, **{"composer.lock": lock}))
        self.assertEqual(projects.php_blockers(d, "8.5"), [("phpoffice/phpspreadsheet", "1.30.1", ">=7.4.0 <8.5.0")])
        self.assertEqual(projects.php_blockers(d, "8.4"), [])
        self.assertTrue(any("phpspreadsheet" in w for w in projects.detect(d, php_version="8.5")["warnings"]))

    def test_php_hyphen_range(self):
        self.assertTrue(projects.php_allows("8.1 - 8.5", "8.5"))
        self.assertFalse(projects.php_allows("8.1 - 8.4", "8.5"))
        self.assertFalse(projects.php_allows("8.1 - 8.5.2", "8.5.4"))

    def test_ci4(self):
        det = projects.detect(make(CI4))
        self.assertEqual((det["type"], det["root"], det["db"]), ("ci4", "public", "mysql"))

    def test_ci3(self):
        det = projects.detect(make(CI3))
        self.assertEqual((det["type"], det["version"], det["db"]), ("ci3", "3.1.13", "mysql"))
        self.assertEqual(det["deny"], ["application", "system"])
        self.assertTrue(det["warnings"])

    def test_ci3_without_database(self):
        files = dict(CI3, **{"application/config/autoload.php": "<?php\n$autoload['libraries'] = array('session');\n"})
        self.assertIsNone(projects.detect(make(files))["db"])

    def test_next_is_node_server(self):
        det = projects.detect(make({"package.json": {"scripts": {"build": "next build", "start": "next start"},
                                                     "dependencies": {"next": "15.1.0", "pg": "^8"}}}))
        self.assertEqual((det["type"], det["framework"], det["db"], det["start"]), ("node", "Next.js", "pgsql", "npm start"))

    def test_next_static_export_is_spa(self):
        det = projects.detect(make({"package.json": {"scripts": {"build": "next build"}, "dependencies": {"next": "15"}},
                                    "next.config.mjs": "export default { output: 'export' }"}))
        self.assertEqual((det["type"], det["fallback"]), ("spa", "/index.html"))

    def test_nuxt_start(self):
        det = projects.detect(make({"package.json": {"scripts": {"build": "nuxt build"}, "dependencies": {"nuxt": "^3"}}}))
        self.assertEqual(det["start"], "node .output/server/index.mjs")

    def test_vite_react_is_spa(self):
        det = projects.detect(make({"package.json": {"scripts": {"dev": "vite", "build": "vite build"},
                                                     "dependencies": {"react": "^18"}, "devDependencies": {"vite": "^5"}}}))
        self.assertEqual((det["type"], det["framework"]), ("spa", "Vite"))

    def test_express(self):
        det = projects.detect(make({"package.json": {"scripts": {"start": "node server.js"}, "dependencies": {"express": "^4"}},
                                    "server.js": ""}))
        self.assertEqual((det["type"], det["framework"]), ("node", "Express"))

    def test_php_native(self):
        det = projects.detect(make({"index.php": "<?php $c = new mysqli('localhost','u','p','db');"}))
        self.assertEqual((det["type"], det["root"], det["db"]), ("php", ".", "mysql"))

    def test_php_native_public_dir(self):
        det = projects.detect(make({"composer.json": {"require": {}}, "public/index.php": "<?php echo 1;"}))
        self.assertEqual((det["type"], det["root"], det["db"]), ("php", "public", None))

    def test_static(self):
        self.assertEqual(projects.detect(make({"docs/index.html": "<h1>hi</h1>"}))["root"], "docs")

    def test_python_and_go_not_yet_deployable(self):
        py = projects.detect(make({"requirements.txt": "Flask==3.0\n", "app.py": ""}))
        go = projects.detect(make({"go.mod": "module x\n\ngo 1.22\n\nrequire github.com/gin-gonic/gin v1.10.0\n"}))
        self.assertEqual((py["type"], py["framework"], py["deployable"]), ("python", "Flask", False))
        self.assertEqual((go["type"], go["framework"], go["version"], go["deployable"]), ("go", "Gin", "1.22", False))

    def test_node_repo_with_requirements_txt_is_node(self):
        det = projects.detect(make({"package.json": {"scripts": {"start": "node index.js"}}, "index.js": "",
                                    "requirements.txt": "requests\n"}))
        self.assertEqual(det["type"], "node")

    def test_unknown_and_monorepo_candidates(self):
        d = make({"README.md": "x", "backend/artisan": "<?php", "backend/composer.json": {"require": {"laravel/framework": "^11"}},
                  "frontend/package.json": {"scripts": {"build": "vite build"}, "devDependencies": {"vite": "5"}}})
        self.assertIsNone(projects.detect(d)["type"])
        self.assertEqual([c[0] for c in projects.candidates(d)], ["backend", "frontend"])


class PhpVersion(unittest.TestCase):
    def test_constraints(self):
        cases = [("^8.2", True), ("^7.4", False), ("^7.4|^8.0", True), (">=8.1 <8.4", False), (">=8.1", True),
                 ("~8.1.0", False), ("~8.1", True), ("8.1.*", False), ("^8.0 || ^9.0", True), ("", True), (">= 7.2", True)]
        for constraint, ok in cases:
            self.assertEqual(projects.php_allows(constraint, "8.5"), ok, constraint)


class ConfigWriters(unittest.TestCase):
    def test_laravel_env(self):
        d = make(LARAVEL)
        projects.laravel_env(d, "https://app.test", DB, None)
        env = (d / ".env").read_text()
        for line in ("APP_ENV=production", "APP_DEBUG=false", "APP_URL=https://app.test", "DB_CONNECTION=mysql",
                     "DB_HOST=127.0.0.1", "DB_DATABASE=site_db", "DB_USERNAME=site_user", "DB_PASSWORD=s3cret"):
            self.assertIn(line + "\n", env)
        self.assertRegex(env, r"(?m)^APP_KEY=base64:\S{40,}$")
        self.assertIsNone(projects.laravel_env(d, "https://x", DB, None), "existing .env must not be overwritten")

    def test_laravel_env_postgres(self):
        d = make(LARAVEL)
        projects.laravel_env(d, "https://app.test", None, DB)
        env = (d / ".env").read_text()
        self.assertIn("DB_CONNECTION=pgsql\n", env)
        self.assertIn("DB_PORT=5432\n", env)

    def test_laravel_env_sqlite(self):
        d = make(dict(LARAVEL, **{".env.example": "APP_KEY=\nDB_CONNECTION=sqlite\n"}))
        projects.laravel_env(d, "https://app.test", None, None)
        self.assertTrue((d / "database/database.sqlite").is_file())

    def test_ci4_env(self):
        d = make(CI4)
        projects.ci4_env(d, "https://ci.test", DB, None)
        env = (d / ".env").read_text()
        for line in ("CI_ENVIRONMENT = production", "app.baseURL = https://ci.test/",
                     "database.default.database = site_db", "database.default.DBDriver = MySQLi",
                     "database.default.port = 3306"):
            self.assertIn(line + "\n", env)

    def test_ci3_config_is_idempotent(self):
        d = make(CI3)
        self.assertEqual(len(projects.ci3_config(d, "https://ci3.test", DB, None)), 2)
        conf = (d / "application/config/database.php").read_text()
        self.assertIn("'database' => 'site_db'", conf)
        self.assertIn("'password' => 's3cret'", conf)
        self.assertIn("$config['base_url'] = 'https://ci3.test/';", (d / "application/config/config.php").read_text())
        self.assertEqual(projects.ci3_config(d, "https://ci3.test", DB, None), [])

    def test_write_db_config_updates_existing_env(self):
        d = make(LARAVEL)
        projects.laravel_env(d, "https://app.test", None, None)
        msg = projects.write_db_config("laravel", d, "https://app.test", None, DB)
        env = (d / ".env").read_text()
        self.assertTrue(msg)
        self.assertIn("DB_CONNECTION=pgsql\n", env)
        self.assertIn("DB_DATABASE=site_db\n", env)
        self.assertEqual(env.count("APP_KEY="), 1)

    def test_generic_env_only_known_keys(self):
        d = make({"index.php": "", ".env.example": "DB_HOST=localhost\nDB_NAME=app\nDB_PASS=\nOTHER=1\n"})
        projects.generic_env(d, DB, None)
        env = (d / ".env").read_text()
        self.assertIn("DB_NAME=site_db\n", env)
        self.assertIn("DB_PASS=s3cret\n", env)
        self.assertNotIn("DB_USERNAME", env)
        self.assertIn("OTHER=1\n", env)


class Zip(unittest.TestCase):
    def _zip(self, entries):
        path = Path(tempfile.mkdtemp()) / "p.zip"
        with zipfile.ZipFile(path, "w") as z:
            for name, data in entries.items():
                z.writestr(name, data)
        return path

    def test_strips_single_wrapper_folder(self):
        dest = Path(tempfile.mkdtemp()) / "repo"
        projects.extract_zip(self._zip({"myapp-main/index.php": "x", "myapp-main/src/a.php": "y"}), dest)
        self.assertTrue((dest / "index.php").is_file() and (dest / "src/a.php").is_file())

    def test_keeps_existing_env(self):
        dest = Path(tempfile.mkdtemp())
        (dest / ".env").write_text("KEEP=1")
        projects.extract_zip(self._zip({".env": "NEW=1", "index.php": ""}), dest)
        self.assertEqual((dest / ".env").read_text(), "KEEP=1")

    def test_rejects_zip_slip(self):
        with self.assertRaises(RuntimeError):
            projects.extract_zip(self._zip({"../evil.php": "x", "a/b.php": "y"}), Path(tempfile.mkdtemp()))




class NodeDeployOrder(unittest.TestCase):
    def test_migrate_and_seed_before_build(self):
        self.assertEqual(nodeapp.deploy_steps(("install", "build"), True, True), ["install", "migrate", "seed", "build"])
        self.assertEqual(nodeapp.deploy_steps(("install", "build"), True, False), ["install", "migrate", "build"])
        self.assertEqual(nodeapp.deploy_steps(("install", "build")), ["install", "build"])
        self.assertEqual(nodeapp.deploy_steps(["install"], True), ["install", "migrate"])
        self.assertEqual(nodeapp.deploy_steps(["build"], True), ["migrate", "build"])

    def test_build_hint(self):
        prisma = "Invalid `prisma.contentText.findMany()` invocation:\n\nThe table `public.content_texts` does not exist in the current database.\n  code: 'P2021'"
        self.assertIn("Tabel database belum ada", nodeapp.build_hint(prisma))
        self.assertIn("Tabel database belum ada", nodeapp.build_hint('error: relation "users" does not exist'))
        self.assertIn("terhubung ke database", nodeapp.build_hint("P1001: Can't reach database server at `x`"))
        self.assertIsNone(nodeapp.build_hint("Type error: Property 'x' does not exist on type 'Y'"))

if __name__ == "__main__":
    unittest.main()
