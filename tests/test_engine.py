"""引擎回归测试：全在临时目录的假浏览器资料里跑，绝不碰真浏览器。  python3 -I tests/test_engine.py"""
import contextlib, glob, importlib.util, io, json, os, shutil, sqlite3, sys, tempfile, unittest

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.environ.get("VB_ENGINE") or os.path.join(HERE, "..", "scripts", "bookmarks_engine.py")
spec = importlib.util.spec_from_file_location("eng", ENGINE)
eng = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eng)

LEDGER = "# x\n\n## 收件箱\n\n## 常用\n\n- [A](https://a.com/)\n- [B](https://b.com/)\n"
A, B = "https://a.com/", "https://b.com/"


def url(n, u, **k):
    return {"type": "url", "name": n, "url": u, "id": "9", "guid": "g-" + n, "date_added": "13300000000000000", **k}


def fol(n, c):
    return {"type": "folder", "name": n, "children": list(c), "id": "8", "guid": "g-" + n, "date_added": "1"}


class Base(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="vbtest-")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.chrome = os.path.join(self.home, "chrome")
        self.ff = os.path.join(self.home, "ff", "Profiles", "abc.default-release")
        self.ws = os.path.join(self.home, "ws")
        os.makedirs(self.ws)
        self.specs, self.running, self.relaunched = [], set(), []
        self.can_quit = True
        eng.get_browser_specs = lambda: list(self.specs)
        eng.is_browser_running = lambda s: s["id"] in self.running
        eng.quit_browser_gracefully = self._quit
        eng.relaunch_browser = lambda s: (self.relaunched.append(s["id"]), self.running.add(s["id"]))
        eng.open_file_in_os = lambda p: None
        self.on_quit = lambda: None
        self.ledger(LEDGER)

    def _quit(self, sp):
        if self.can_quit:
            self.running.discard(sp["id"])
            self.on_quit()
        return self.can_quit

    # ---- 搭场景 ----
    def ledger(self, text):
        with open(os.path.join(self.ws, "书签.md"), "w", encoding="utf-8") as f:
            f.write(text)

    def ledger_text(self):
        with open(os.path.join(self.ws, "书签.md"), encoding="utf-8") as f:
            return f.read()

    def prof(self, name="Default", bar=(), other=(), synced=()):
        if not any(s["id"] == "chrome" for s in self.specs):
            os.makedirs(self.chrome, exist_ok=True)
            self.specs.append({"id": "chrome", "label": "Chrome", "engine": "chromium", "base_dir": self.chrome})
            self.info = {}
        d = os.path.join(self.chrome, name)
        os.makedirs(d, exist_ok=True)
        self.write(name, bar, other, synced)
        for fn, body in (("Bookmarks.bak", "chrome 自带备份"), ("Preferences", '{"x":{"y":"原样"}}')):
            with open(os.path.join(d, fn), "w", encoding="utf-8") as f:
                f.write(body)
        self.info[name] = {"name": name, "user_name": ""}
        with open(os.path.join(self.chrome, "Local State"), "w") as f:
            json.dump({"profile": {"info_cache": self.info, "last_active_profiles": ["Default"]}}, f)

    def write(self, name, bar=(), other=(), synced=()):
        with open(os.path.join(self.chrome, name, "Bookmarks"), "w", encoding="utf-8") as f:
            json.dump({"checksum": "", "version": 1, "roots": {"bookmark_bar": fol("书签栏", bar), "other": fol("其他", other), "synced": fol("手机", synced)}}, f)

    def raw(self, name="Default"):
        with open(os.path.join(self.chrome, name, "Bookmarks"), encoding="utf-8") as f:
            return json.load(f)

    def urls(self, name="Default", root=None):
        out = []

        def w(n):
            if n.get("type") == "url" and eng.DIVIDER_HOST not in n["url"]:
                out.append(n["url"])
            for c in n.get("children", []):
                w(c)

        for k, r in self.raw(name)["roots"].items():
            if root in (None, k):
                w(r)
        return out

    def firefox(self, rows):
        """rows: [(上级 guid, 类型, 标题, 网址)]"""
        os.makedirs(self.ff, exist_ok=True)
        base = os.path.join(self.home, "ff")
        with open(os.path.join(base, "profiles.ini"), "w") as f:
            f.write("[Install1]\nDefault=Profiles/abc.default-release\nLocked=1\n\n[Profile0]\nName=default-release\nIsRelative=1\nPath=Profiles/abc.default-release\nDefault=1\n")
        db = os.path.join(self.ff, "places.sqlite")
        if os.path.exists(db):
            os.remove(db)
        c = sqlite3.connect(db)
        c.executescript("""CREATE TABLE moz_bookmarks(id INTEGER PRIMARY KEY,type,fk,parent,position,title,guid,dateAdded,lastModified);
            CREATE TABLE moz_places(id INTEGER PRIMARY KEY,url); CREATE TABLE moz_keywords(keyword,place_id);""")
        ids = {"root________": 1, "menu________": 2, "toolbar_____": 3, "tags________": 4, "unfiled_____": 5, "mobile______": 6}
        for g, i in ids.items():
            c.execute("INSERT INTO moz_bookmarks VALUES(?,2,NULL,?,0,'',?,1,1)", (i, 0 if i == 1 else 1, g))
        for n, (parent, typ, title, u) in enumerate(rows):
            bid, fk = 100 + n, None
            if u:
                got = c.execute("SELECT id FROM moz_places WHERE url=?", (u,)).fetchone()
                fk = got[0] if got else c.execute("INSERT INTO moz_places(url) VALUES(?)", (u,)).lastrowid
            g = f"guid{bid:08d}"
            ids[title or g] = bid
            c.execute("INSERT INTO moz_bookmarks VALUES(?,?,?,?,?,?,?,?,?)", (bid, typ, fk, ids[parent], n, title, g, 1_600_000_000_000_000, 1_600_000_000_000_000))
        c.commit(); c.close()
        if not os.path.exists(os.path.join(self.ff, "prefs.js")):
            with open(os.path.join(self.ff, "prefs.js"), "wb") as f:
                f.write(b'user_pref("a.b", "\xff\xe9 odd");\r\n')
        if not any(s["id"] == "firefox" for s in self.specs):
            self.specs.append({"id": "firefox", "label": "Firefox", "engine": "gecko", "base_dir": base})

    def ff_started(self):
        """假装 Firefox 启动过：吃掉一次性开关。"""
        p = os.path.join(self.ff, "prefs.js")
        with open(p, "rb") as f:
            t = f.read()
        with open(p, "wb") as f:
            f.write(t.replace(b'"browser.places.importBookmarksHTML", true', b'"browser.places.importBookmarksHTML", false'))

    def ff_html(self):
        with open(os.path.join(self.ff, "bookmarks.html"), encoding="utf-8") as f:
            return f.read()

    def run_(self, f, *a, **k):
        b, code = io.StringIO(), 0
        with contextlib.redirect_stdout(b):
            try:
                f(self.ws, *a, **k)
            except SystemExit as e:
                code = e.code or 0
        self.out = b.getvalue()
        return code

    def sync(self, want=0, **k):
        code = self.run_(eng.cmd_sync, **k)
        self.assertEqual(code, want, self.out)

    def backups(self, reason="sync"):
        return sorted(glob.glob(os.path.join(self.ws, "backup", reason + "-*")))


class NothingLost(Base):
    def test_new_on_bar_stops(self):
        self.prof(bar=[url("A", A), url("新", "https://new.com/")])
        before = self.raw()
        self.sync(5)
        self.assertIn("https://new.com/", self.out)
        self.assertEqual(self.raw(), before)
        self.assertEqual(self.backups(), [])

    def test_new_on_bar_adopt(self):
        self.prof(bar=[url("新", "https://new.com/")])
        self.sync(adopt=True)
        for _ in range(3):
            self.sync()
            self.assertIn("https://new.com/", self.urls())
        self.assertIn("(https://new.com/)", self.ledger_text())

    def test_new_on_bar_drop_confirmed(self):
        self.prof(bar=[url("新", "https://new.com/")])
        self.sync(drop_unlisted=True)
        self.assertNotIn("https://new.com/", self.urls())
        self.assertTrue(self.backups())

    def test_other_and_phone_kept(self):
        self.prof(other=[fol("夹", [url("o", "https://other.com/", meta_info={"k": "v"})])], synced=[url("p", "https://phone.com/")])
        for _ in range(3):
            self.sync()
            self.assertEqual(self.urls(root="other"), ["https://other.com/"])
            self.assertEqual(self.urls(root="synced"), ["https://phone.com/"])
        self.assertEqual(self.raw()["roots"]["other"]["children"][0]["children"][0]["meta_info"], {"k": "v"})

    def test_ids_and_guids_unique(self):
        self.prof(other=[url("A", A), url("A", A), fol("常用", [url("B", B)])], synced=[url("A", A)])
        for _ in range(3):
            self.sync()
        ids, guids = [], []

        def w(n):
            ids.append(n["id"]); guids.append(n["guid"])
            for c in n.get("children", []):
                w(c)

        for r in self.raw()["roots"].values():
            w(r)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(guids), len(set(guids)))
        self.assertEqual(self.raw()["checksum"], eng.calc_chrome_checksum(self.raw()["roots"]))

    def test_dates_survive(self):
        self.prof(bar=[url("A", A)])
        self.sync()
        n = [c for c in self.raw()["roots"]["bookmark_bar"]["children"] if c["type"] == "folder" and c["name"] == "常用"][0]["children"][0]
        self.assertEqual(n["date_added"], "13300000000000000")

    def test_inbox_survives_many_syncs(self):
        self.prof(bar=[fol("收件箱", [url("刚存", "https://saved.com/")])])
        for _ in range(4):
            self.sync()
            self.assertIn("https://saved.com/", self.urls())
        self.assertEqual(self.ledger_text().count("https://saved.com/"), 1)

    def test_ledger_without_inbox(self):
        self.ledger(LEDGER.replace("## 收件箱\n\n", ""))
        self.prof(bar=[fol("收件箱", [url("刚存", "https://saved.com/")])])
        for _ in range(2):
            self.sync()
            self.assertIn("https://saved.com/", self.urls())

    def test_inbox_beats_memory(self):
        with open(os.path.join(self.ws, "历史记忆.md"), "w") as f:
            f.write("https://old.com/page")
        self.prof(bar=[fol("收件箱", [url("旧", "https://old.com/page")])])
        self.sync()
        self.assertIn("https://old.com/page", self.urls())

    def test_similar_memory_url_not_confused(self):
        with open(os.path.join(self.ws, "历史记忆.md"), "w") as f:
            f.write("[x](https://old.com/page/deep)")
        self.prof(bar=[url("短", "https://old.com/page")])
        self.sync(5)

    def test_nasty_titles_and_urls(self):
        nasty = [url("带[方]括号](x)", "https://n1.com/a(b)c"), url("两\n行", "https://n2.com/?q=a b"), url("`kw:x` — 备注", "https://n3.com/"),
                 url("", "javascript:(function(){alert('x y')})()"), url("文件", "file:///Users/x/我的 (1).html")]
        self.prof(bar=[fol("收件箱", nasty)])
        n0 = len(nasty)
        for _ in range(3):
            self.sync()
            inbox = [c for c in self.raw()["roots"]["bookmark_bar"]["children"] if c["name"] == "收件箱"][0]
            self.assertEqual(len(inbox["children"]), n0)
        self.assertEqual(eng.parse_ledger_full(os.path.join(self.ws, "书签.md"))[3], [])

    def test_saved_while_quitting(self):
        self.prof(bar=[url("A", A)])
        self.running = {"chrome"}
        self.on_quit = lambda: self.write("Default", [url("A", A), url("抢存", "https://race.com/")])
        self.sync(auto_restart=True)
        self.assertIn("https://race.com/", self.urls())
        self.assertEqual(self.relaunched, ["chrome"])


class Guards(Base):
    def test_family_profile_needs_choice(self):
        self.prof(); self.prof("Profile 1", bar=[url("家", "https://family.com/")])
        self.sync(6)
        self.assertEqual(self.urls("Profile 1"), ["https://family.com/"])
        self.sync(profiles="chrome:Default")
        self.sync()
        self.assertEqual(self.urls("Profile 1"), ["https://family.com/"])
        self.assertIn(A, self.urls())

    def test_new_profile_later_not_touched(self):
        self.prof(); self.prof("Profile 1")
        self.sync(all_profiles=True)
        self.prof("Profile 2", bar=[url("新人", "https://newbie.com/")])
        self.sync()
        self.assertEqual(self.urls("Profile 2"), ["https://newbie.com/"])

    def test_bad_profile(self):
        self.prof()
        self.sync(6, profiles="chrome:Nope")

    def test_bad_line_stops(self):
        for bad in ("- [x] 没网址\n", "[没写横杠](https://q.com/)\n", "- [少括号](https://q.com/\n", "- [缩略](https://q.com/…/x)\n", "- [缩略](https://q.com/x（已略去参数）)\n"):
            self.ledger(LEDGER + bad)
            self.prof(bar=[url("q", "https://q.com/")])
            self.sync(8)
            self.assertEqual(self.urls(), ["https://q.com/"], bad)

    def test_brackets_in_title_ok(self):
        self.ledger(LEDGER + "- [标题[带]括号](https://q.com/)\n")
        self.prof()
        self.sync()
        self.assertIn("https://q.com/", self.urls())

    def test_empty_and_shrunk(self):
        many = LEDGER + "".join(f"- [n{i}](https://n{i}.com/)\n" for i in range(20))
        self.ledger(many); self.prof(); self.sync()
        full = self.urls()
        self.ledger("# x\n"); self.sync(9)
        self.ledger(LEDGER); self.sync(9)
        self.assertEqual(self.urls(), full)
        self.sync(force=True)
        self.assertEqual(sorted(self.urls()), [A, B])

    def test_deleted_in_browser(self):
        self.prof(); self.sync()
        self.write("Default", [fol("常用", [url("A", A)])])
        self.sync(4)
        self.sync(force_restore=True)
        self.assertIn(B, self.urls())
        self.write("Default", [fol("常用", [url("A", A)])])
        self.sync(apply_prune=True)
        self.assertEqual(self.urls(), [A])
        self.assertTrue(glob.glob(os.path.join(self.ws, "backup", "ledger", "*.md")))

    def test_prune_not_resurrected_by_other_profile(self):
        self.prof(); self.prof("Profile 1"); self.sync(all_profiles=True)
        self.write("Default", [fol("常用", [url("A", A)])])
        self.sync(apply_prune=True)
        self.assertEqual((self.urls(), self.urls("Profile 1")), ([A], [A]))

    def test_deleted_in_ledger(self):
        self.prof(); self.sync()
        self.ledger(LEDGER.replace("- [B](https://b.com/)\n", ""))
        self.sync()
        self.assertEqual(self.urls(), [A])

    def test_reset_profile_not_taken_as_deletion(self):
        self.ledger(LEDGER + "".join(f"- [n{i}](https://n{i}.com/)\n" for i in range(8)))
        self.prof(); self.sync(); self.write("Default")
        self.sync()
        self.assertEqual(len(self.urls()), 10)

    def test_conflicting_flags(self):
        self.prof()
        self.sync(2, apply_prune=True, force_restore=True)

    def test_running_browser_not_written(self):
        self.prof(bar=[url("A", A)]); before = self.raw()
        self.running = {"chrome"}
        self.sync(7); self.assertEqual(self.raw(), before)
        self.can_quit = False
        self.sync(7, auto_restart=True); self.assertEqual(self.raw(), before)

    def test_backup_failure_blocks_write(self):
        self.prof(bar=[url("A", A)]); before = self.raw()
        old = eng.backup_one
        eng.backup_one = lambda *a: (_ for _ in ()).throw(RuntimeError("磁盘满"))
        self.addCleanup(setattr, eng, "backup_one", old)
        self.sync(7)
        self.assertEqual(self.raw(), before)

    def test_corrupt_bookmarks_not_overwritten(self):
        self.prof()
        p = os.path.join(self.chrome, "Default", "Bookmarks")
        with open(p, "w") as f:
            f.write('{"坏')
        code = self.run_(eng.cmd_sync)
        self.assertEqual(code, 7, self.out)
        with open(p) as f:
            self.assertEqual(f.read(), '{"坏')

    def test_crash_reopens_browser(self):
        self.prof(bar=[url("A", A)]); self.running = {"chrome"}
        old = eng.install_chromium_bookmarks
        eng.install_chromium_bookmarks = lambda *a: 1 / 0
        self.addCleanup(setattr, eng, "install_chromium_bookmarks", old)
        self.sync(7, auto_restart=True)
        self.assertEqual(self.relaunched, ["chrome"])

    def test_preferences_kept(self):
        self.prof(); self.sync()
        with open(os.path.join(self.chrome, "Default", "Preferences"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"x": {"y": "原样"}, "bookmark_bar": {"show_on_all_tabs": True}})


class BackupRestore(Base):
    def test_roundtrip(self):
        self.prof(bar=[url("A", A), fol("旧夹", [url("x", "https://x.com/")])], other=[url("o", "https://o.com/")])
        with open(os.path.join(self.chrome, "Default", "Bookmarks"), "rb") as f:
            before = f.read()
        self.sync(drop_unlisted=True)
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(self.run_(eng.cmd_restore), 0, self.out)
        with open(os.path.join(self.chrome, "Default", "Bookmarks"), "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(len(self.backups("before-restore")), 1)
        self.sync(5)  # 恢复回来的书签不会被当成已同步过而悄悄拿掉

    def test_private(self):
        self.prof(); self.sync()
        d = self.backups()[0]
        self.assertEqual(os.stat(d).st_mode & 0o777, 0o700)
        self.assertTrue(os.path.exists(os.path.join(d, ".gitignore")))

    def test_named_and_missing(self):
        self.prof(bar=[url("A", A)]); self.run_(eng.cmd_backup)
        name = os.path.basename(self.backups("manual")[0])
        self.sync()
        self.assertEqual(self.run_(eng.cmd_restore, from_backup=name), 0, self.out)
        self.assertEqual(self.urls(), [A])
        self.assertEqual(self.run_(eng.cmd_restore, from_backup="nope"), 7)

    def test_old_backups_trimmed_but_not_manual(self):
        self.prof(); self.run_(eng.cmd_backup)
        eng_keep, eng.KEEP_SYNC_BACKUPS = eng.KEEP_SYNC_BACKUPS, 3
        self.addCleanup(setattr, eng, "KEEP_SYNC_BACKUPS", eng_keep)
        for _ in range(6):
            self.sync()
        self.assertEqual(len(self.backups()), 3)
        self.assertEqual(len(self.backups("manual")), 1)


class Firefox(Base):
    T, M, U, P, G = "toolbar_____", "menu________", "unfiled_____", "mobile______", "tags________"

    def test_sync_keeps_everything_else(self):
        self.firefox([(self.T, 1, "A", A), (self.M, 1, "菜单里", "https://menu.com/"), (self.U, 2, "夹", None), ("夹", 1, "别处", "https://unf.com/?a=1&b=2"),
                      (self.G, 2, "标签甲", None), ("标签甲", 1, "", "https://unf.com/?a=1&b=2")])
        self.sync()
        h = self.ff_html()
        self.assertIn("https://menu.com/", h); self.assertIn("https://unf.com/?a=1&amp;b=2", h); self.assertIn('TAGS="标签甲"', h)
        self.assertIn('ADD_DATE="1600000000"', h)
        with open(os.path.join(self.ff, "prefs.js"), "rb") as f:
            p = f.read()
        self.assertIn(b'\xff\xe9 odd");\r\n', p)
        self.assertEqual(p.count(b"importBookmarksHTML"), 1)

    def test_pending_not_repeated_or_misread(self):
        self.firefox([(self.T, 1, "A", A)])
        self.sync(); self.sync(7)
        self.ff_started()
        self.firefox([(self.T, 1, "A", A), (self.T, 1, "B", B)])
        self.sync()

    def test_new_on_toolbar_stops(self):
        self.firefox([(self.T, 1, "新", "https://new.com/")])
        self.sync(5)
        self.assertFalse(os.path.exists(os.path.join(self.ff, "bookmarks.html")))

    def test_mobile_needs_ok(self):
        self.firefox([(self.P, 1, "手机", "https://phone.com/")])
        self.sync(7)
        self.sync(move_mobile=True)
        self.assertIn("https://phone.com/", self.ff_html())

    def test_restore(self):
        self.firefox([(self.T, 1, "老", "https://old.com/"), (self.M, 3, None, None), (self.M, 1, "菜单里", "https://menu.com/")])
        self.sync(drop_unlisted=True)
        self.assertNotIn("https://old.com/", self.ff_html())
        self.ff_started()
        self.assertEqual(self.run_(eng.cmd_restore), 0, self.out)
        self.assertIn("https://old.com/", self.ff_html()); self.assertIn("https://menu.com/", self.ff_html())


class Privacy(Base):
    SECRETS = ("me.real@example.com", "王小明", "token=abc", "sekret", "192.168.1.1", "nas.local", "病历", "9f8e7d6c5b4a39281706", "pw123", "vbtest-")

    def scene(self):
        self.prof(bar=[url("me.real@example.com 的收件箱", "https://mail.example.com/u/0?token=abc#sekret"),
                       url("文档", "https://docs.example.com/d/9f8e7d6c5b4a39281706/edit"), url("路由器", "http://192.168.1.1/admin")],
                  synced=[url("本机", "file:///Users/someone/secret.html"), url("坏", "http://[bad")])
        self.info["Default"] = {"name": "王小明", "user_name": "me.real@example.com"}
        with open(os.path.join(self.chrome, "Local State"), "w", encoding="utf-8") as f:
            json.dump({"profile": {"info_cache": self.info}}, f)
        c = sqlite3.connect(os.path.join(self.chrome, "Default", "History"))
        c.execute("CREATE TABLE urls(url,title,visit_count,last_visit_time)")
        now = int(__import__("time").time() * 1e6) + eng.WEBKIT_EPOCH_DIFF_US
        for u, t in (("https://hospital.example.com/case?id=1", "病历"), ("http://u:pw123@nas.local:5000/x", "家里 NAS"), ("http://192.168.1.1/", "路由器")):
            c.execute("INSERT INTO urls VALUES(?,?,5,?)", (u, t, now))
        c.commit(); c.close()
        self.firefox([("toolbar_____", 1, "me.real@example.com", "https://ff.example.com/?token=abc")])
        c = sqlite3.connect(os.path.join(self.ff, "places.sqlite"))
        for col in ("title", "visit_count", "last_visit_date"):
            c.execute(f"ALTER TABLE moz_places ADD COLUMN {col}")
        c.execute("CREATE TABLE moz_historyvisits(place_id,visit_type,visit_date)")
        c.execute("INSERT INTO moz_historyvisits VALUES(1,3,1600000000000000)")
        c.commit(); c.close()

    def report(self, **k):
        self.assertEqual(self.run_(eng.cmd_inspect, **k), 0, self.out)
        p = os.path.join(self.ws, "scan_report.json")
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
        with open(p, encoding="utf-8") as f:
            return f.read()

    def test_default_hides(self):
        self.scene()
        text = self.report()
        for x in self.SECRETS:
            self.assertNotIn(x, text)
        for x in self.SECRETS[:-1]:
            self.assertNotIn(x, self.out)
        for x in ("hospital.example.com", "https://mail.example.com/u/0", "ff.example.com"):
            self.assertIn(x, text)

    def test_no_history(self):
        self.scene()
        self.assertNotIn("hospital", self.report(no_history=True) + self.out)

    def test_full_urls_still_hides_email(self):
        self.scene()
        text = self.report(full_urls=True)
        self.assertIn("token=abc", text)
        self.assertNotIn("me.real", text)

    def test_email_masked_when_choosing_profile(self):
        self.scene(); self.prof("Profile 1")
        self.sync(6)
        self.assertIn("m***@example.com", self.out)
        self.assertNotIn("me.real", self.out)


class Readers(Base):
    def test_readonly_commands(self):
        self.prof(bar=[url("新", "https://new.com/")], other=[url("o", "https://o.com/")])
        before = self.raw()
        for f in (eng.cmd_diff, eng.cmd_backups, eng.cmd_backup, eng.cmd_snapshot, eng.cmd_slots):
            self.assertEqual(self.run_(f), 0, self.out)
        self.assertEqual(self.raw(), before)

    def test_snapshot_records_truth(self):
        self.prof(bar=[url("A", A)]); self.run_(eng.cmd_snapshot)
        self.sync()  # B 从没同步过，不能被当成「在浏览器里删了」
        self.assertIn(B, self.urls())


if __name__ == "__main__":
    unittest.main(verbosity=1)
