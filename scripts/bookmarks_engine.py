#!/usr/bin/env python3
"""visual-bookmarks 跨平台多浏览器书签诊断、编译与双向同步引擎（零第三方依赖，支持 Windows / macOS / Linux）。

支持浏览器：Mozilla Firefox、Google Chrome、Microsoft Edge、Brave（自动适配单浏览器或多账号多资料矩阵）。

子命令：
    python bookmarks_engine.py inspect  --dir <工作目录>          # 体检：备份原书签 + 看存量书签和常去的域名（不改浏览器，报告默认去隐私）
    python bookmarks_engine.py build    --dir <工作目录> [--open] # 从 书签.md 编译 1:1 悬停预览页 预览.html
    python bookmarks_engine.py diff     --dir <工作目录>          # 浏览器开着也能跑：扫描各端「新增收藏」与「右键删除」
    python bookmarks_engine.py prune    --dir <工作目录>          # 把浏览器里右键删除的书签从 书签.md 剔除
    python bookmarks_engine.py sync     --dir <工作目录> [--restart] [--profiles chrome:Default,...]
    python bookmarks_engine.py backup   --dir <工作目录>          # 立刻备份一次（浏览器开着也行）
    python bookmarks_engine.py backups  --dir <工作目录>          # 列出所有备份
    python bookmarks_engine.py restore  --dir <工作目录> [--from 备份名] [--restart]   # 一键恢复（默认恢复最近一次同步前）
    python bookmarks_engine.py snapshot --dir <工作目录>          # 记录当前已对齐基线
    python bookmarks_engine.py slots    --dir <工作目录>          # 列出空的「待补版图卡槽」
    python bookmarks_engine.py check    --dir <工作目录>          # 巡检外网书签连通性

sync 的安全约定：任何一条书签要消失，都必须先有人点头；拿不准就停下来，一个浏览器都不写。
    退出码 4  浏览器里删过、底账还在        → --prune（跟着删）或 --restore（恢复回去）
    退出码 5  顶栏上有底账没收的书签        → --adopt（收进底账收件箱）或 --drop-unlisted（确认不要）
    退出码 6  有多个浏览器资料，没说写哪个  → --profiles 或 --all-profiles（选一次就记住）
    退出码 7  有浏览器没写成（没关掉、没法备份等）
    退出码 8  书签.md 有认不出的行          → 改好再来
    退出码 9  底账是空的，或比上次少了一半多 → 确认无误加 --force
"""
import argparse
import base64
import concurrent.futures
import configparser
import datetime
import glob
import hashlib
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import Counter
from contextlib import closing

# 确保 Windows 中文系统下控制台输出 UTF-8（Emoji 与制表符不报 gbk 编码错误）
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

WEBKIT_EPOCH_DIFF_US = 11644473600 * 1_000_000

TRANSPARENT_ICON = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAEElEQVR42mNgGAWjYBSMglEwCgYAdAAAE4n6rQAAAABJRU5ErkJggg=="
)

CHROME_BAR_GUID = "0bc5d13f-2cba-5d74-951f-3f233fe6c908"
CHROME_OTHER_GUID = "82b081ec-3dd3-529c-8475-ab6c344590dd"
CHROME_SYNCED_GUID = "4cf2e351-0e85-532b-bb37-df045d8f8d0f"

# 常见喧宾夺主的噪音 URL 模式（提取历史真实高频需求时折叠）
NOISE_HOST_PATTERNS = (
    "accounts.google.",
    "login.microsoftonline.com",
    "login.live.com",
    "auth.openai.com",
    "appleid.apple.com",
    "passport.",
)
SEARCH_URL_PATTERNS = (
    "google.com/search?",
    "bing.com/search?",
    "baidu.com/s?",
    "baidu.com/baidu?",
    "duckduckgo.com/?q=",
    "sogou.com/web?",
    "so.com/s?",
)


INBOX_NAMES = {"inbox", "收件箱", "暂存", "待整理"}
DIVIDER_HOST = "separator.mayastudios.com"
KEEP_SYNC_BACKUPS = 30


def atomic_write_text(path: str, text: str, errors: str = "strict"):
    """先写临时文件再替换，中途断电也不会留下半个文件。"""
    tmp = f"{path}.vbtmp"
    with open(tmp, "w", encoding="utf-8", errors=errors, newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    if os.path.exists(path):
        try:
            shutil.copymode(path, tmp)
        except OSError:
            pass
    os.replace(tmp, path)


def read_json(path: str):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def now_local():
    return datetime.datetime.now().astimezone()


def fmt_webkit_ts(val) -> str:
    if not val:
        return "-"
    try:
        us = int(val)
        if us <= 0:
            return "-"
        ts = (us - WEBKIT_EPOCH_DIFF_US) / 1_000_000
        if ts <= 0 or ts > 4102444800:
            return "-"
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "-"


def fmt_moz_ts(val) -> str:
    if not val:
        return "-"
    try:
        ts = int(val) / 1_000_000
        if ts <= 0 or ts > 4102444800:
            return "-"
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "-"


def open_file_in_os(filepath: str):
    filepath = os.path.abspath(filepath)
    if IS_WIN:
        os.startfile(filepath)  # type: ignore[attr-defined]
    elif IS_MAC:
        subprocess.run(["open", filepath], check=False)
    else:
        subprocess.run(["xdg-open", filepath], check=False)


# =====================================================================
# 一、跨平台浏览器与多资料自动探测 (Windows / macOS / Linux)
# =====================================================================

def get_browser_specs():
    home = os.path.expanduser("~")
    specs = []
    if IS_WIN:
        local_app = os.environ.get("LOCALAPPDATA", os.path.join(home, "AppData", "Local"))
        roaming_app = os.environ.get("APPDATA", os.path.join(home, "AppData", "Roaming"))
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")

        # Firefox（兼容常规安装包与 Windows 应用商店版）
        ff_bases = [os.path.join(roaming_app, "Mozilla", "Firefox")]
        ff_bases.extend(
            glob.glob(os.path.join(local_app, "Packages", "Mozilla.Firefox_*", "LocalCache", "Roaming", "Mozilla", "Firefox"))
        )
        for fb in ff_bases:
            if os.path.exists(os.path.join(fb, "profiles.ini")):
                specs.append({
                    "id": "firefox",
                    "label": "Mozilla Firefox",
                    "engine": "gecko",
                    "base_dir": fb,
                    "win_exe": "firefox.exe",
                    "win_candidates": [
                        os.path.join(pf, "Mozilla Firefox", "firefox.exe"),
                        os.path.join(pf86, "Mozilla Firefox", "firefox.exe"),
                        os.path.join(local_app, "Mozilla Firefox", "firefox.exe"),
                    ],
                })
                break

        chromium_defs = [
            ("chrome", "Google Chrome", os.path.join(local_app, "Google", "Chrome", "User Data"), "chrome.exe", [
                os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(local_app, "Google", "Chrome", "Application", "chrome.exe"),
            ]),
            ("edge", "Microsoft Edge", os.path.join(local_app, "Microsoft", "Edge", "User Data"), "msedge.exe", [
                os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
                os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
            ]),
            ("brave", "Brave Browser", os.path.join(local_app, "BraveSoftware", "Brave-Browser", "User Data"), "brave.exe", [
                os.path.join(pf, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
                os.path.join(local_app, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
            ]),
        ]
        for bid, label, bdir, exe, cands in chromium_defs:
            if os.path.exists(os.path.join(bdir, "Local State")):
                specs.append({
                    "id": bid,
                    "label": label,
                    "engine": "chromium",
                    "base_dir": bdir,
                    "win_exe": exe,
                    "win_candidates": cands,
                })

    elif IS_MAC:
        app_sup = os.path.join(home, "Library", "Application Support")
        ff_base = os.path.join(app_sup, "Firefox")
        if os.path.exists(os.path.join(ff_base, "profiles.ini")):
            specs.append({
                "id": "firefox",
                "label": "Mozilla Firefox",
                "engine": "gecko",
                "base_dir": ff_base,
                "mac_app": "Firefox",
                "mac_proc": "Firefox.app/Contents/MacOS/firefox",
            })
        mac_chromium = [
            ("chrome", "Google Chrome", os.path.join(app_sup, "Google", "Chrome"), "Google Chrome", "Google Chrome.app/Contents/MacOS/Google Chrome"),
            ("edge", "Microsoft Edge", os.path.join(app_sup, "Microsoft Edge"), "Microsoft Edge", "Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            ("brave", "Brave Browser", os.path.join(app_sup, "BraveSoftware", "Brave-Browser"), "Brave Browser", "Brave Browser.app/Contents/MacOS/Brave Browser"),
        ]
        for bid, label, bdir, mapp, mproc in mac_chromium:
            if os.path.exists(os.path.join(bdir, "Local State")):
                specs.append({
                    "id": bid,
                    "label": label,
                    "engine": "chromium",
                    "base_dir": bdir,
                    "mac_app": mapp,
                    "mac_proc": mproc,
                })

    else:
        # Linux
        for fb in [os.path.join(home, ".mozilla", "firefox"), os.path.join(home, "snap", "firefox", "common", ".mozilla", "firefox")]:
            if os.path.exists(os.path.join(fb, "profiles.ini")):
                specs.append({
                    "id": "firefox",
                    "label": "Mozilla Firefox",
                    "engine": "gecko",
                    "base_dir": fb,
                    "linux_bin": "firefox",
                    "linux_procs": ["firefox", "firefox-bin", "firefox-esr"],
                })
                break
        linux_chromium = [
            ("chrome", "Google Chrome", os.path.join(home, ".config", "google-chrome"), "google-chrome", ["chrome", "google-chrome"]),
            ("edge", "Microsoft Edge", os.path.join(home, ".config", "microsoft-edge"), "microsoft-edge", ["msedge", "microsoft-edge"]),
            ("brave", "Brave Browser", os.path.join(home, ".config", "BraveSoftware", "Brave-Browser"), "brave-browser", ["brave", "brave-browser"]),
        ]
        for bid, label, bdir, lbin, procs in linux_chromium:
            if os.path.exists(os.path.join(bdir, "Local State")):
                specs.append({
                    "id": bid,
                    "label": label,
                    "engine": "chromium",
                    "base_dir": bdir,
                    "linux_bin": lbin,
                    "linux_procs": procs,
                })
    return specs


def discover_firefox_profiles(ff_base: str):
    ini_path = os.path.join(ff_base, "profiles.ini")
    if not os.path.exists(ini_path):
        return []
    cp = configparser.ConfigParser()
    cp.read(ini_path, encoding="utf-8")

    install_defaults = set()
    for sec in cp.sections():
        if sec.startswith("Install") and cp.has_option(sec, "Default"):
            install_defaults.add(cp.get(sec, "Default"))

    profiles = []
    for sec in cp.sections():
        if not sec.startswith("Profile"):
            continue
        raw_p = cp.get(sec, "Path", fallback="")
        if not raw_p:
            continue
        is_rel = cp.get(sec, "IsRelative", fallback="1") == "1"
        full_p = os.path.normpath(os.path.join(ff_base, raw_p)) if is_rel else os.path.normpath(raw_p)
        if not os.path.exists(os.path.join(full_p, "places.sqlite")):
            continue
        is_def = (raw_p in install_defaults) or (cp.get(sec, "Default", fallback="0") == "1")
        profiles.append({
            "dir": os.path.basename(full_p),
            "path": full_p,
            "name": cp.get(sec, "Name", fallback=os.path.basename(full_p)),
            "is_default": is_def,
        })

    # 若存在 Install 指定的默认配置，只取活跃主配置（或全部有数据且近期修改过的配置）
    if any(p["is_default"] for p in profiles):
        # 把默认排最前
        profiles.sort(key=lambda p: (0 if p["is_default"] else 1))
    return profiles


def discover_chromium_profiles(base_dir: str):
    ls_path = os.path.join(base_dir, "Local State")
    if not os.path.exists(ls_path):
        return []
    with open(ls_path, "r", encoding="utf-8") as f:
        ls = json.load(f)
    pmeta = ls.get("profile", {})
    icache = pmeta.get("info_cache", {})
    active_set = set(pmeta.get("last_active_profiles", []))

    cand_dirs = []
    for d in os.listdir(base_dir):
        if d == "Default" or d.startswith("Profile "):
            if os.path.isdir(os.path.join(base_dir, d)):
                cand_dirs.append(d)
    cand_dirs.sort(key=lambda x: (0 if x == "Default" else int(x.split(" ")[1]) if len(x.split(" ")) > 1 and x.split(" ")[1].isdigit() else 999))

    out = []
    for pd in cand_dirs:
        ic = icache.get(pd, {})
        out.append({
            "dir": pd,
            "path": os.path.join(base_dir, pd),
            "name": ic.get("name", pd),
            "email": ic.get("user_name", ""),
            "is_open": pd in active_set,
        })
    return out


# =====================================================================
# 二、进程存活检查与跨平台温和关闭 / 重启
# =====================================================================

def is_browser_running(spec: dict) -> bool:
    if IS_WIN:
        exe = spec["win_exe"]
        res = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {exe}", "/NH"],
            capture_output=True,
            text=True,
            errors="ignore",
        )
        return exe.lower() in res.stdout.lower()
    elif IS_MAC:
        res = subprocess.run(["pgrep", "-if", spec["mac_proc"]], capture_output=True)
        return res.returncode == 0
    else:
        # 进程名和启动命令不一样（google-chrome 跑起来叫 chrome），逐个认
        return any(
            subprocess.run(["pgrep", "-x", n], capture_output=True).returncode == 0
            for n in spec["linux_procs"]
        )


def find_win_exe_path(spec: dict) -> str:
    for c in spec.get("win_candidates", []):
        if os.path.exists(c):
            return c
    w = shutil.which(spec["win_exe"])
    return w or spec["win_exe"]


def quit_browser_gracefully(spec: dict) -> bool:
    if not is_browser_running(spec):
        return True
    print(f"正在温和请求 {spec['label']} 退出...")
    if IS_WIN:
        # 不带 /F 发送 WM_CLOSE，让浏览器正常保存标签会话退出
        subprocess.run(["taskkill", "/IM", spec["win_exe"]], capture_output=True)
    elif IS_MAC:
        subprocess.run(["osascript", "-e", f'tell application "{spec["mac_app"]}" to quit'], check=False)
    else:
        for n in spec["linux_procs"]:
            subprocess.run(["pkill", "-TERM", "-x", n], check=False)

    for _ in range(50):
        if not is_browser_running(spec):
            time.sleep(0.8)  # 留出磁盘文件刷写落盘缓冲
            return True
        time.sleep(0.2)
    return not is_browser_running(spec)


def relaunch_browser(spec: dict):
    print(f"正在重新拉起 {spec['label']}...")
    if IS_WIN:
        exe_p = find_win_exe_path(spec)
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP，防止随终端会话退出被连带关闭
        subprocess.Popen(
            [exe_p],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=0x00000008 | 0x00000200,
        )
    elif IS_MAC:
        subprocess.run(["open", "-a", spec["mac_app"]], check=False)
    else:
        subprocess.Popen(
            [spec["linux_bin"]],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


# =====================================================================
# 三、无锁体检与主人行为画像 (inspect)
# =====================================================================

def is_noise_history_url(url: str) -> bool:
    if not url.startswith(("http://", "https://", "file://")):
        return True
    low = url.lower()
    if any(p in low for p in SEARCH_URL_PATTERNS):
        return True
    host = urllib.parse.urlparse(low).netloc
    if any(h in host for h in NOISE_HOST_PATTERNS):
        return True
    return False


def inspect_firefox_profile(prof: dict):
    db_src = os.path.join(prof["path"], "places.sqlite")
    with tempfile.TemporaryDirectory() as td:
        tmp_db = os.path.join(td, "places.sqlite")
        shutil.copy2(db_src, tmp_db)
        for ext in ("-wal", "-shm"):
            if os.path.exists(db_src + ext):
                shutil.copy2(db_src + ext, tmp_db + ext)

        conn = sqlite3.connect(tmp_db)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        rows = cur.execute("""
            SELECT b.id, b.type, b.fk, b.parent, b.position, b.title AS b_title,
                   b.dateAdded, b.guid, p.url, p.title AS p_title, p.visit_count, p.last_visit_date
            FROM moz_bookmarks b
            LEFT JOIN moz_places p ON b.fk = p.id
            ORDER BY b.parent, b.position
        """).fetchall()

        by_id = {r["id"]: dict(r) for r in rows}
        tags_id = next((r["id"] for r in rows if r["guid"] == "tags________"), -1)
        tag_folders = {r["id"] for r in rows if r["parent"] == tags_id}

        def get_path(pid):
            parts, c = [], pid
            while c and c in by_id and c not in (0, 1):
                parts.append(by_id[c]["b_title"] or by_id[c]["guid"])
                c = by_id[c]["parent"]
            return " / ".join(reversed(parts))

        all_bms = []
        folder_counts = Counter()
        zero_visit = 0
        url_counter = Counter()

        for r in rows:
            if r["type"] != 1 or r["parent"] in tag_folders:
                continue
            u = r["url"] or ""
            if u.startswith("place:"):
                continue
            fp = get_path(r["parent"])
            folder_counts[fp] += 1
            vc = r["visit_count"] or 0
            if vc == 0:
                zero_visit += 1
            url_counter[u] += 1
            all_bms.append({
                "folder": fp,
                "title": r["b_title"] or r["p_title"] or "",
                "url": u,
                "visits": vc,
                "last_visit": fmt_moz_ts(r["last_visit_date"]),
                "added": fmt_moz_ts(r["dateAdded"]),
            })

        # 提取书签直点记录 (visit_type = 3)
        bm_clicks = cur.execute("""
            SELECT p.url, p.title, COUNT(*) AS clicks, MAX(hv.visit_date) AS last_dt
            FROM moz_historyvisits hv
            JOIN moz_places p ON hv.place_id = p.id
            WHERE hv.visit_type = 3
            GROUP BY p.id
            ORDER BY clicks DESC
            LIMIT 25
        """).fetchall()

        # 提取近期高频浏览域名与具体目标页
        cutoff_us = int((time.time() - 90 * 86400) * 1_000_000)
        hist_rows = cur.execute("""
            SELECT url, title, visit_count, last_visit_date
            FROM moz_places
            WHERE visit_count > 0 AND (last_visit_date IS NULL OR last_visit_date >= ?)
            ORDER BY visit_count DESC
            LIMIT 500
        """, (cutoff_us,)).fetchall()
        conn.close()

    dom_counter = Counter()
    top_pages = []
    for hr in hist_rows:
        u = hr["url"] or ""
        if is_noise_history_url(u):
            continue
        host = urllib.parse.urlparse(u).netloc.lower() or "local-file"
        dom_counter[host] += hr["visit_count"]
        if len(top_pages) < 30:
            top_pages.append({
                "visits": hr["visit_count"],
                "last_visit": fmt_moz_ts(hr["last_visit_date"]),
                "title": (hr["title"] or "")[:70],
                "url": u[:140],
            })

    # 区分疑似批量导入的大导航包（单目录超过 40 条且 90% 未访问，或含假分割线）与用户真实自建书签
    bloat_folders = {
        fp for fp, cnt in folder_counts.items()
        if cnt >= 25 and sum(1 for b in all_bms if b["folder"] == fp and b["visits"] > 0) / max(1, cnt) < 0.1
    }
    real_bms = [b for b in all_bms if "separator.mayastudios.com" not in b["url"]]
    user_bms = [b for b in real_bms if b["folder"] not in bloat_folders]

    dups = sum(c - 1 for c in url_counter.values() if c > 1)
    return {
        "profile_dir": prof["dir"],
        "profile_name": prof["name"],
        "is_default": prof["is_default"],
        "total_bookmarks": len(real_bms),
        "divider_count": len(all_bms) - len(real_bms),
        "zero_visit_bookmarks": zero_visit,
        "duplicate_extra_count": dups,
        "suspected_bloat_bookmarks": len(real_bms) - len(user_bms),
        "user_curated_candidates": user_bms[:120],
        "bookmark_direct_clicks": [
            {"clicks": r["clicks"], "last": fmt_moz_ts(r["last_dt"]), "title": (r["title"] or "")[:60], "url": r["url"][:120]}
            for r in bm_clicks
        ],
        "top_domains_90d": [{"domain": d, "visits": c} for d, c in dom_counter.most_common(20)],
        "top_pages_90d": top_pages,
    }


def inspect_chromium_profile(prof: dict):
    all_bms = []
    folder_counts = Counter()

    for bname in ("Bookmarks", "AccountBookmarks"):
        bf = os.path.join(prof["path"], bname)
        if not os.path.exists(bf):
            continue
        try:
            data = read_json(bf)
        except Exception:
            continue

        def walk(node, path_parts):
            ntype = node.get("type")
            if ntype == "url":
                u = node.get("url", "")
                fp = " / ".join(path_parts)
                folder_counts[fp] += 1
                all_bms.append({
                    "source_file": bname,
                    "folder": fp,
                    "title": node.get("name", ""),
                    "url": u,
                    "added": fmt_webkit_ts(node.get("date_added")),
                    "last_used": fmt_webkit_ts(node.get("date_last_used")),
                })
            elif ntype == "folder":
                for ch in node.get("children", []):
                    walk(ch, path_parts + [node.get("name", "")])

        for rk, rv in data.get("roots", {}).items():
            if isinstance(rv, dict):
                for ch in rv.get("children", []):
                    walk(ch, [rk])

    # 读取 History
    hist_path = os.path.join(prof["path"], "History")
    dom_counter = Counter()
    top_pages = []
    recent_pages = []
    if os.path.exists(hist_path):
        with tempfile.TemporaryDirectory() as td:
            tmp_h = os.path.join(td, "History")
            try:
                shutil.copy2(hist_path, tmp_h)
                for ext in ("-wal", "-shm", "-journal"):
                    if os.path.exists(hist_path + ext):
                        shutil.copy2(hist_path + ext, tmp_h + ext)
                conn = sqlite3.connect(tmp_h)
                conn.row_factory = sqlite3.Row
                cur = conn.cursor()
                cutoff_wk = int((time.time() - 90 * 86400) * 1_000_000) + WEBKIT_EPOCH_DIFF_US
                hrows = cur.execute("""
                    SELECT url, title, visit_count, last_visit_time
                    FROM urls
                    WHERE visit_count > 0 AND last_visit_time >= ?
                    ORDER BY visit_count DESC, last_visit_time DESC
                    LIMIT 400
                """, (cutoff_wk,)).fetchall()
                for hr in hrows:
                    u = hr["url"] or ""
                    if is_noise_history_url(u):
                        continue
                    host = urllib.parse.urlparse(u).netloc.lower() or "local-file"
                    dom_counter[host] += hr["visit_count"]
                    if len(top_pages) < 25:
                        top_pages.append({
                            "visits": hr["visit_count"],
                            "last_visit": fmt_webkit_ts(hr["last_visit_time"]),
                            "title": (hr["title"] or "")[:70],
                            "url": u[:140],
                        })

                rrows = cur.execute("""
                    SELECT url, title, visit_count, last_visit_time
                    FROM urls
                    ORDER BY last_visit_time DESC
                    LIMIT 60
                """).fetchall()
                for rr in rrows:
                    u = rr["url"] or ""
                    if is_noise_history_url(u):
                        continue
                    if len(recent_pages) < 15:
                        recent_pages.append({
                            "last_visit": fmt_webkit_ts(rr["last_visit_time"]),
                            "visits": rr["visit_count"],
                            "title": (rr["title"] or "")[:70],
                            "url": u[:140],
                        })
                conn.close()
            except Exception:
                pass

    bloat_folders = {
        fp for fp, cnt in folder_counts.items()
        if cnt >= 25 and sum(1 for b in all_bms if b["folder"] == fp and b["last_used"] != "-") / max(1, cnt) < 0.1
    }
    real_bms = [
        b for b in all_bms
        if "separator.mayastudios.com" not in b["url"] and not b["url"].startswith("javascript:")
    ]
    user_bms = [b for b in real_bms if b["folder"] not in bloat_folders]

    return {
        "profile_dir": prof["dir"],
        "profile_name": prof["name"],
        "email": prof["email"],
        "is_open": prof["is_open"],
        "total_bookmarks": len(real_bms),
        "divider_count": len(all_bms) - len(real_bms),
        "suspected_bloat_bookmarks": len(real_bms) - len(user_bms),
        "user_curated_candidates": user_bms[:120],
        "top_domains_90d": [{"domain": d, "visits": c} for d, c in dom_counter.most_common(20)],
        "top_pages_90d": top_pages,
        "recent_active_pages": recent_pages,
    }


EMAIL_RE = re.compile(r"([\w.+-])[\w.+-]*(@|%40)([\w-]+(?:\.[\w-]+)+)")


def mask_emails(text: str) -> str:
    return EMAIL_RE.sub(r"\1***\2\3", text or "")


def public_domain(netloc: str) -> str:
    """域名照写（去掉账号和端口）；路由器、公司内网、本机这类地址不写出来。"""
    host = netloc.rsplit("@", 1)[-1]
    host = re.sub(r":\d*$", "", host).strip("[]").lower()
    if host == "local-file":
        return "（本机文件）"
    if "." not in host or ":" in host or re.fullmatch(r"[\d.]+", host) or host.endswith((".local", ".lan", ".home", ".internal", ".localhost", ".home.arpa")):
        return "（内网地址）"
    return host


def short_url(url: str) -> str:
    """网址去掉 ? 和 # 后面的部分，路径里像编号、令牌的长串换成 …。"""
    try:
        u = urllib.parse.urlsplit(url)
        host = public_domain(u.netloc)
    except ValueError:
        return "（网址格式异常）"
    if u.scheme not in ("http", "https"):
        return "（本机文件）" if u.scheme == "file" else f"（{u.scheme or '其他'} 链接）"
    if host.startswith("（"):
        return host
    path = "/".join("…" if len(x) >= 16 and re.search(r"\d", x) else x for x in u.path.split("/"))
    return f"{u.scheme}://{host}{path}" + ("（已略去参数）" if u.query or u.fragment else "")


def strip_private(prof_rep: dict, full_urls: bool, no_history: bool) -> dict:
    """体检报告是要给 AI 读的，默认只留够用的：不写是谁，浏览历史只到域名，书签网址去掉参数。"""
    r = {k: v for k, v in prof_rep.items() if k not in ("email", "profile_name")}
    doms = Counter()
    for d in r["top_domains_90d"]:
        doms[public_domain(d["domain"])] += d["visits"]
    r["top_domains_90d"] = [{"domain": d, "visits": c} for d, c in doms.most_common()]
    if not full_urls:
        r["user_curated_candidates"] = [dict(b, url=short_url(b["url"])) for b in r["user_curated_candidates"]]
        for k in ("top_pages_90d", "recent_active_pages"):
            r.pop(k, None)
        if "bookmark_direct_clicks" in r:
            clicks = Counter()
            for b in r["bookmark_direct_clicks"]:
                clicks[public_domain(urllib.parse.urlsplit(b["url"]).netloc or "local-file")] += b["clicks"]
            r["bookmark_direct_clicks"] = [{"domain": d, "clicks": c} for d, c in clicks.most_common()]
    if no_history:
        for k in ("top_domains_90d", "top_pages_90d", "recent_active_pages", "bookmark_direct_clicks"):
            r.pop(k, None)
    return r


def cmd_inspect(ws_dir: str, full_urls: bool = False, no_history: bool = False):
    os.makedirs(ws_dir, exist_ok=True)
    specs = get_browser_specs()
    bkp_dir, bkp_failed = backup_targets(ws_dir, all_targets(specs), "initial")
    report = {
        "inspected_at": now_local().strftime("%Y-%m-%d %H:%M:%S"),
        "platform": sys.platform,
        "backup": os.path.basename(bkp_dir) if bkp_dir else "",
        "privacy": "含完整网址" if full_urls else "已隐去：资料名、邮箱、具体访问页面、网址参数",
        "browsers": [],
    }

    print(f"=== 跨平台浏览器全端侦测与行为画像 ({sys.platform}) ===")
    if not specs:
        print("未在标准路径探测到 Firefox / Chrome / Edge / Brave。")
        return

    for sp in specs:
        running = is_browser_running(sp)
        b_entry = {
            "id": sp["id"],
            "label": sp["label"],
            "engine": sp["engine"],
            "is_running": running,
            "profiles": [],
        }
        if sp["engine"] == "gecko":
            profs = discover_firefox_profiles(sp["base_dir"])
            for p in profs:
                p_rep = inspect_firefox_profile(p)
                b_entry["profiles"].append(strip_private(p_rep, full_urls, no_history))
        else:
            profs = discover_chromium_profiles(sp["base_dir"])
            for p in profs:
                p_rep = inspect_chromium_profile(p)
                b_entry["profiles"].append(strip_private(p_rep, full_urls, no_history))

        report["browsers"].append(b_entry)
        print(f"\n▶ {sp['label']} [{'运行中' if running else '未运行'}] — 共 {len(b_entry['profiles'])} 个用户资料:")
        for pr in b_entry["profiles"]:
            top3 = ", ".join(f"{x['domain']}({x['visits']})" for x in pr.get("top_domains_90d", [])[:5]) or ("没读" if no_history else "无近期记录")
            print(
                f"  • [{pr['profile_dir']}]: 存量书签={pr['total_bookmarks']} "
                f"(疑似预置/冗余包={pr['suspected_bloat_bookmarks']}, 有效候选={len(pr['user_curated_candidates'])}) | "
                f"近期高频域名: {top3}"
            )

    out_json = os.path.join(ws_dir, "scan_report.json")
    if os.path.exists(out_json):
        os.remove(out_json)
    atomic_write_text(out_json, mask_emails(json.dumps(report, ensure_ascii=False, indent=2)))
    os.chmod(out_json, 0o600)
    if bkp_dir:
        print(f"\n✓ 原始书签已备份至: {bkp_dir}（可用 restore --from {os.path.basename(bkp_dir)} 恢复）")
    for pkey, why in bkp_failed.items():
        print(f"❌ {pkey} 没备份成: {why}")
    print(f"✓ 体检报告已写入: {out_json}（{report['privacy']}；用完请删掉）")


# =====================================================================
# 四、Markdown 底账解析与双端编译 (build)
# =====================================================================

def visual_units(text: str) -> int:
    total = 0
    for ch in text:
        eaw = unicodedata.east_asian_width(ch)
        if eaw in ("W", "F") or ord(ch) > 0x2600:
            total += 2
        else:
            total += 1
    return total


def format_divider(label: str, target_units: int = 24) -> str:
    u = visual_units(label)
    rem = max(4, target_units - u)
    total_dashes = max(2, round(rem / 2))
    left = total_dashes // 2
    right = total_dashes - left
    return f"{'─' * left}{label}{'─' * right}"


def make_ff_guid(seed: str) -> str:
    if seed == "folder:inbox":
        return "InboxDropBox"
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)[:12].decode("ascii")


def make_chrome_guid(seed: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"https://visual-bookmarks.local/{seed}"))


BM_RE = re.compile(
    r"^-\s+\[(.+?)\]\((.+?)\)(?=\s+`kw:|\s+(?:—|--)\s|\s*$)(?:\s+`kw:([^`]+)`)?(?:\s+(?:—|--)\s+(.+))?$"
)
TOP_BM_RE = re.compile(
    r"^##\s+\[(.+?)\]\((.+?)\)(?=\s+`kw:|\s+(?:—|--)\s|\s*$)(?:\s+`kw:([^`]+)`)?(?:\s+(?:—|--)\s+(.+))?$"
)


def parse_ledger(md_path: str):
    items, slots, warnings, errors = parse_ledger_full(md_path)
    return items, slots, errors + warnings


def parse_ledger_full(md_path: str):
    """errors 里的每一行都意味着「照这样同步会少一条书签」，sync 遇到就停。"""
    if not os.path.exists(md_path):
        print(f"❌ 未找到书签底账文件: {md_path}")
        sys.exit(1)
    with open(md_path, "r", encoding="utf-8") as f:
        lines = f.readlines()

    toolbar_items = []
    cur_top = None
    cur_sub = None
    started = False
    warnings, errors = [], []

    for lineno, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("## "):
            started = True
            cur_sub = None
            if line == "## |":
                cur_top = None
                toolbar_items.append({"kind": "separator", "line": lineno})
                continue
            m_top = TOP_BM_RE.match(line)
            if m_top:
                cur_top = None
                title, url, kw, note = m_top.groups()
                toolbar_items.append({
                    "kind": "bookmark",
                    "title": title.strip(),
                    "url": url.strip(),
                    "kw": (kw or "").strip(),
                    "note": (note or "").strip(),
                    "line": lineno,
                })
                continue
            folder_name = line[3:].strip()
            cur_top = {"kind": "folder", "title": folder_name, "items": [], "line": lineno}
            toolbar_items.append(cur_top)
        elif not started:
            continue
        elif line.startswith("### "):
            if cur_top is None:
                errors.append(f"第 {lineno} 行: 三级标题缺少所属一级目录: {line}")
                continue
            cur_sub = {"kind": "folder", "title": line[4:].strip(), "items": [], "line": lineno}
            cur_top["items"].append(cur_sub)
        elif line.startswith("#### "):
            errors.append(f"第 {lineno} 行: 违反「最多三层」视觉铁律: {line}")
        elif line.startswith("> "):
            target = cur_sub if cur_sub is not None else cur_top
            if target is None:
                continue
            label = line[2:].strip()
            target["items"].append({
                "kind": "divider",
                "label": label,
                "rendered": format_divider(label),
                "line": lineno,
            })
        elif line.startswith("- "):
            m = BM_RE.match(line)
            if not m:
                errors.append(f"第 {lineno} 行: 书签语法无法解析: {line}")
                continue
            target = cur_sub if cur_sub is not None else cur_top
            if target is None:
                errors.append(f"第 {lineno} 行: 书签未归属任何目录: {line}")
                continue
            title, url, kw, note = m.groups()
            if "（已略去参数）" in url or "/…" in url:
                errors.append(f"第 {lineno} 行: 这是体检报告里的缩略网址，打不开，要换成原网址: {line}")
                continue
            target["items"].append({
                "kind": "bookmark",
                "title": title.strip(),
                "url": url.strip(),
                "kw": (kw or "").strip(),
                "note": (note or "").strip(),
                "line": lineno,
            })
        elif "](" in line:
            errors.append(f"第 {lineno} 行: 看着像书签但认不出（书签要以「- 」开头）: {line}")

    slots = []
    inbox_names = INBOX_NAMES

    def inspect_folder(folder, path_str):
        items = folder["items"]
        if len(items) > 20:
            warnings.append(f"目录 [{path_str}] 含 {len(items)} 项（超过单屏 20 项上限，建议拆分子菜单）")
        for idx, it in enumerate(items):
            if it["kind"] == "folder":
                inspect_folder(it, f"{path_str} / {it['title']}")
            elif it["kind"] == "divider":
                has_bm = False
                for nxt in items[idx + 1 :]:
                    if nxt["kind"] in ("divider", "folder"):
                        break
                    if nxt["kind"] == "bookmark":
                        has_bm = True
                        break
                it["is_empty_slot"] = (not has_bm) and (folder["title"].lower() not in inbox_names)
                if it["is_empty_slot"]:
                    slots.append({"folder_path": path_str, "slot_name": it["label"], "line": it["line"]})

    for top in toolbar_items:
        if top["kind"] == "folder":
            inspect_folder(top, top["title"])

    return toolbar_items, slots, warnings, errors


def calc_chrome_checksum(roots: dict) -> str:
    md5 = hashlib.md5()

    def walk(node):
        md5.update(str(node["id"]).encode("ascii"))
        md5.update(node.get("name", "").encode("utf-16-le"))
        if node["type"] == "url":
            md5.update(b"url")
            md5.update(node.get("url", "").encode("ascii", errors="ignore"))
        elif node["type"] == "folder":
            md5.update(b"folder")
            for ch in node.get("children", []):
                walk(ch)

    for k in ("bookmark_bar", "other", "synced"):
        if k in roots:
            walk(roots[k])
    return md5.hexdigest()


def build_chrome_bookmarks_json(toolbar_items, existing=None):
    """existing 是这个资料现有的 Bookmarks。顶栏按底账重排，「其他书签」和「移动设备书签」原样留着。"""
    old_roots = (existing or {}).get("roots", {})
    old_dates = {}

    def remember(node):
        if node.get("type") == "url":
            old_dates.setdefault(node.get("url", ""), {
                k: node[k] for k in ("date_added", "date_last_used", "meta_info") if k in node
            })
        for ch in node.get("children", []):
            remember(ch)

    for rv in old_roots.values():
        if isinstance(rv, dict):
            remember(rv)
    webkit_now = str(int(time.time() * 1_000_000) + WEBKIT_EPOCH_DIFF_US)
    next_id = [4]
    used_guids = {CHROME_BAR_GUID, CHROME_OTHER_GUID, CHROME_SYNCED_GUID}

    def uniq_guid(g):
        if not g or g in used_guids:
            g = str(uuid.uuid4())
        used_guids.add(g)
        return g

    def keep_nodes(root_key):
        """原样搬过来，只换内部编号（编号全文件不能重复）。"""
        def clone(node):
            n = dict(node)
            n["id"] = alloc_id()
            n["guid"] = uniq_guid(n.get("guid"))
            if "children" in n:
                n["children"] = [clone(c) for c in n["children"]]
            return n

        root = old_roots.get(root_key)
        return [clone(c) for c in root.get("children", [])] if isinstance(root, dict) else []

    def alloc_id():
        nid = str(next_id[0])
        next_id[0] += 1
        return nid

    def convert_items(items, path_prefix):
        out = []
        for idx, it in enumerate(items):
            if it["kind"] == "separator":
                out.append({
                    "date_added": webkit_now,
                    "date_last_used": "0",
                    "guid": uniq_guid(make_chrome_guid(f"vsep:{path_prefix}:{idx}")),
                    "id": alloc_id(),
                    "name": "丨",
                    "type": "url",
                    "url": "https://separator.mayastudios.com/index.php?t=vert",
                })
            elif it["kind"] == "divider":
                slug = urllib.parse.quote(f"{path_prefix}-{it['label']}")
                out.append({
                    "date_added": webkit_now,
                    "date_last_used": "0",
                    "guid": uniq_guid(make_chrome_guid(f"div:{path_prefix}:{it['label']}")),
                    "id": alloc_id(),
                    "name": it["rendered"],
                    "type": "url",
                    "url": f"https://separator.mayastudios.com/index.php?t=horz#{slug}",
                })
            elif it["kind"] == "bookmark":
                out.append({
                    "date_added": webkit_now,
                    "date_last_used": "0",
                    "guid": uniq_guid(make_chrome_guid(f"bm:{path_prefix}:{it['url']}")),
                    "id": alloc_id(),
                    "name": it["title"],
                    "type": "url",
                    "url": it["url"],
                    **old_dates.get(it["url"], {}),
                })
            elif it["kind"] == "folder":
                sub_path = f"{path_prefix}/{it['title']}" if path_prefix else it["title"]
                children = convert_items(it["items"], sub_path)
                out.append({
                    "children": children,
                    "date_added": webkit_now,
                    "date_last_used": "0",
                    "date_modified": webkit_now,
                    "guid": uniq_guid(make_chrome_guid(f"folder:{sub_path}")),
                    "id": alloc_id(),
                    "name": it["title"],
                    "type": "folder",
                })
        return out

    roots = {
        "bookmark_bar": {
            "children": convert_items(toolbar_items, ""),
            "date_added": webkit_now,
            "date_last_used": "0",
            "date_modified": webkit_now,
            "guid": CHROME_BAR_GUID,
            "id": "1",
            "name": "书签栏",
            "type": "folder",
        },
        "other": {
            "children": keep_nodes("other"),
            "date_added": webkit_now,
            "date_last_used": "0",
            "date_modified": "0",
            "guid": CHROME_OTHER_GUID,
            "id": "2",
            "name": "其他书签",
            "type": "folder",
        },
        "synced": {
            "children": keep_nodes("synced"),
            "date_added": webkit_now,
            "date_last_used": "0",
            "date_modified": "0",
            "guid": CHROME_SYNCED_GUID,
            "id": "3",
            "name": "移动设备书签",
            "type": "folder",
        },
    }
    return {"checksum": calc_chrome_checksum(roots), "roots": roots, "version": 1}


def build_firefox_restore_json(toolbar_items):
    now_us = int(time.time() * 1_000_000)
    next_id = [100]

    def alloc_id():
        nid = next_id[0]
        next_id[0] += 1
        return nid

    def convert_items(items, path_prefix):
        out = []
        for idx, it in enumerate(items):
            if it["kind"] == "separator":
                out.append({
                    "guid": make_ff_guid(f"sep:{path_prefix}:{idx}"),
                    "title": "",
                    "index": idx,
                    "dateAdded": now_us,
                    "lastModified": now_us,
                    "id": alloc_id(),
                    "typeCode": 3,
                    "type": "text/x-moz-place-separator",
                })
            elif it["kind"] == "divider":
                slug = urllib.parse.quote(f"{path_prefix}-{it['label']}")
                out.append({
                    "guid": make_ff_guid(f"div:{path_prefix}:{it['label']}"),
                    "title": it["rendered"],
                    "index": idx,
                    "dateAdded": now_us,
                    "lastModified": now_us,
                    "id": alloc_id(),
                    "typeCode": 1,
                    "iconUri": TRANSPARENT_ICON,
                    "type": "text/x-moz-place",
                    "uri": f"https://separator.mayastudios.com/index.php?t=horz#{slug}",
                })
            elif it["kind"] == "bookmark":
                node = {
                    "guid": make_ff_guid(f"bm:{path_prefix}:{it['url']}"),
                    "title": it["title"],
                    "index": idx,
                    "dateAdded": now_us,
                    "lastModified": now_us,
                    "id": alloc_id(),
                    "typeCode": 1,
                    "type": "text/x-moz-place",
                    "uri": it["url"],
                }
                if it["kw"]:
                    node["keyword"] = it["kw"]
                out.append(node)
            elif it["kind"] == "folder":
                sub_path = f"{path_prefix}/{it['title']}" if path_prefix else it["title"]
                out.append({
                    "guid": make_ff_guid(f"folder:{sub_path}"),
                    "title": it["title"],
                    "index": idx,
                    "dateAdded": now_us,
                    "lastModified": now_us,
                    "id": alloc_id(),
                    "typeCode": 2,
                    "type": "text/x-moz-place-container",
                    "children": convert_items(it["items"], sub_path),
                })
        return out

    return {
        "guid": "root________",
        "title": "",
        "index": 0,
        "dateAdded": now_us,
        "lastModified": now_us,
        "id": 1,
        "typeCode": 2,
        "type": "text/x-moz-place-container",
        "root": "placesRoot",
        "children": [
            {
                "guid": "menu________",
                "title": "menu",
                "index": 0,
                "dateAdded": now_us,
                "lastModified": now_us,
                "id": 2,
                "typeCode": 2,
                "type": "text/x-moz-place-container",
                "root": "bookmarksMenuFolder",
                "children": [],
            },
            {
                "guid": "toolbar_____",
                "title": "toolbar",
                "index": 1,
                "dateAdded": now_us,
                "lastModified": now_us,
                "id": 3,
                "typeCode": 2,
                "type": "text/x-moz-place-container",
                "root": "toolbarFolder",
                "children": convert_items(toolbar_items, ""),
            },
            {
                "guid": "unfiled_____",
                "title": "unfiled",
                "index": 3,
                "dateAdded": now_us,
                "lastModified": now_us,
                "id": 5,
                "typeCode": 2,
                "type": "text/x-moz-place-container",
                "root": "unfiledBookmarksFolder",
                "children": [],
            },
            {
                "guid": "mobile______",
                "title": "mobile",
                "index": 4,
                "dateAdded": now_us,
                "lastModified": now_us,
                "id": 6,
                "typeCode": 2,
                "type": "text/x-moz-place-container",
                "root": "mobileFolder",
                "children": [],
            },
        ],
    }


def html_bookmark_line(pad, url, title, meta=None, kw="", icon=""):
    meta = meta or {}
    attrs = f' ADD_DATE="{meta.get("added") or int(time.time())}"'
    if meta.get("modified"):
        attrs += f' LAST_MODIFIED="{meta["modified"]}"'
    kw = kw or meta.get("keyword", "")
    if kw:
        attrs += f' SHORTCUTURL="{html.escape(kw)}"'
    if meta.get("tags"):
        attrs += f' TAGS="{html.escape(meta["tags"])}"'
    if icon:
        attrs += f' ICON="{icon}"'
    return f'{pad}<DT><A HREF="{html.escape(url)}"{attrs}>{html.escape(title)}</A>'


def raw_tree_to_html(nodes, indent):
    """把从 Firefox 读出来的原始书签树原样写成 HTML。"""
    pad, out = "    " * indent, []
    for n in nodes:
        if n["kind"] == "separator":
            out.append(f"{pad}<HR>")
        elif n["kind"] == "url":
            out.append(html_bookmark_line(pad, n["url"], n["title"], n))
        else:
            out.append(f'{pad}<DT><H3 ADD_DATE="{n["added"]}" LAST_MODIFIED="{n["modified"]}">{html.escape(n["title"])}</H3>')
            out.append(f"{pad}<DL><p>")
            out.extend(raw_tree_to_html(n["children"], indent + 1))
            out.append(f"{pad}</DL><p>")
    return out


def netscape_document(toolbar_lines, tree=None):
    now_s = int(time.time())
    tree = tree or {}
    lines = [
        "<!DOCTYPE NETSCAPE-Bookmark-file-1>",
        '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">',
        "<TITLE>Bookmarks</TITLE>",
        "<H1>Bookmarks Menu</H1>",
        "<DL><p>",
    ]
    lines.extend(raw_tree_to_html(tree.get("menu", []), 1))
    lines.append(f'    <DT><H3 ADD_DATE="{now_s}" LAST_MODIFIED="{now_s}" PERSONAL_TOOLBAR_FOLDER="true">书签工具栏</H3>')
    lines.append("    <DL><p>")
    lines.extend(toolbar_lines)
    lines.append("    </DL><p>")
    unfiled = list(tree.get("unfiled", []))
    if tree.get("mobile"):
        unfiled.append({"kind": "folder", "title": "手机书签", "added": now_s, "modified": now_s, "children": tree["mobile"]})
    if unfiled:
        lines.append(f'    <DT><H3 ADD_DATE="{now_s}" LAST_MODIFIED="{now_s}" UNFILED_BOOKMARKS_FOLDER="true">其他书签</H3>')
        lines.append("    <DL><p>")
        lines.extend(raw_tree_to_html(unfiled, 2))
        lines.append("    </DL><p>")
    lines.extend(["</DL><p>", ""])
    return "\n".join(lines)


def build_netscape_html(toolbar_items, tree=None) -> str:
    """tree 是 Firefox 现有的书签树：工具栏按底账重排，书签菜单和其他书签原样保留。"""
    metas = {}

    def remember(nodes):
        for n in nodes:
            if n["kind"] == "url":
                metas.setdefault(n["url"], n)
            elif n["kind"] == "folder":
                remember(n["children"])

    for nodes in (tree or {}).values():
        remember(nodes)
    now_s = int(time.time())
    lines = []

    def walk(items, indent, prefix):
        pad = "    " * indent
        for it in items:
            if it["kind"] == "separator":
                lines.append(f"{pad}<HR>")
            elif it["kind"] == "divider":
                slug = urllib.parse.quote(f"{prefix}-{it['label']}")
                lines.append(html_bookmark_line(pad, f"https://{DIVIDER_HOST}/index.php?t=horz#{slug}", it["rendered"], icon=TRANSPARENT_ICON))
            elif it["kind"] == "bookmark":
                lines.append(html_bookmark_line(pad, it["url"], it["title"], metas.get(it["url"]), kw=it["kw"]))
            elif it["kind"] == "folder":
                sub_p = f"{prefix}/{it['title']}" if prefix else it["title"]
                lines.append(f'{pad}<DT><H3 ADD_DATE="{now_s}" LAST_MODIFIED="{now_s}">{html.escape(it["title"])}</H3>')
                lines.append(f"{pad}<DL><p>")
                walk(it["items"], indent + 1, sub_p)
                lines.append(f"{pad}</DL><p>")

    walk(toolbar_items, 2, "")
    return netscape_document(lines, tree)


def count_bookmarks(toolbar_items):
    bm_cnt, folder_cnt, div_cnt = 0, 0, 0

    def walk(items):
        nonlocal bm_cnt, folder_cnt, div_cnt
        for it in items:
            if it["kind"] == "bookmark":
                bm_cnt += 1
            elif it["kind"] == "divider":
                div_cnt += 1
            elif it["kind"] == "folder":
                folder_cnt += 1
                walk(it["items"])

    walk(toolbar_items)
    return bm_cnt, folder_cnt, div_cnt


def build_preview_html(toolbar_items, slots) -> str:
    bm_cnt, folder_cnt, div_cnt = count_bookmarks(toolbar_items)
    now_str = now_local().strftime("%Y-%m-%d %H:%M")
    inbox_names = INBOX_NAMES

    def render_popup_items(items):
        parts = []
        for it in items:
            if it["kind"] == "divider":
                slot_badge = '<span class="slot-pill">待补卡槽</span>' if it.get("is_empty_slot") else ""
                parts.append(f'<div class="pop-div"><span>{html.escape(it["rendered"])}</span>{slot_badge}</div>')
            elif it["kind"] == "bookmark":
                host = urllib.parse.urlparse(it["url"]).hostname or ""
                letter = html.escape(host.replace("www.", "")[:1].upper() or "◈")
                icon_html = f'<span class="fav-fallback">{letter}</span>'
                title_attr = f' title="{html.escape(it["note"])}"' if it["note"] else ""
                kw_html = f'<kbd class="kw-tag">{html.escape(it["kw"])}</kbd>' if it["kw"] else ""
                parts.append(
                    f'<a class="pop-bm" href="{html.escape(it["url"])}" target="_blank" rel="noopener"{title_attr}>'
                    f'{icon_html}<span class="pop-title">{html.escape(it["title"])}</span>{kw_html}</a>'
                )
            elif it["kind"] == "folder":
                sub_html = render_popup_items(it["items"])
                parts.append(
                    f'<div class="pop-sub">'
                    f'<div class="pop-sub-row"><span>📁</span>'
                    f'<span class="pop-title">{html.escape(it["title"])}</span><span class="chev">›</span></div>'
                    f'<div class="pop-flyout">{sub_html}</div></div>'
                )
        return "".join(parts) or '<div class="pop-empty">（空目录）</div>'

    bar_nodes = []
    for it in toolbar_items:
        if it["kind"] == "separator":
            bar_nodes.append('<span class="tb-sep"></span>')
        elif it["kind"] == "bookmark":
            bar_nodes.append(
                f'<a class="tb-btn" href="{html.escape(it["url"])}" target="_blank" rel="noopener">📊 {html.escape(it["title"])}</a>'
            )
        elif it["kind"] == "folder":
            bar_nodes.append(
                f'<div class="tb-folder">'
                f'<button class="tb-btn" type="button">📁 {html.escape(it["title"])}</button>'
                f'<div class="pop-menu">{render_popup_items(it["items"])}</div></div>'
            )

    cards_html = []
    for top in toolbar_items:
        if top["kind"] != "folder" or top["title"].lower() in inbox_names:
            continue
        sections_html, notes_rows = [], []

        def render_card_group(group_title, items):
            rows = []
            for it in items:
                if it["kind"] == "divider":
                    pill = ' <span class="slot-pill">待补卡槽</span>' if it.get("is_empty_slot") else ""
                    rows.append(f'<div class="c-div">{html.escape(it["rendered"])}{pill}</div>')
                elif it["kind"] == "bookmark":
                    kw = f' <kbd class="kw-tag">{html.escape(it["kw"])}</kbd>' if it["kw"] else ""
                    rows.append(
                        f'<div class="c-bm"><a href="{html.escape(it["url"])}" target="_blank" rel="noopener">'
                        f'{html.escape(it["title"])}</a>{kw}</div>'
                    )
                    if it["note"]:
                        notes_rows.append(f'<li><strong>{html.escape(it["title"])}</strong>：{html.escape(it["note"])}</li>')
            head = f'<div class="c-subhead">📁 {html.escape(group_title)}</div>' if group_title else ""
            return f'<div class="c-group">{head}{"".join(rows)}</div>'

        if any(x["kind"] == "folder" for x in top["items"]):
            direct = [x for x in top["items"] if x["kind"] != "folder"]
            if direct:
                sections_html.append(render_card_group("", direct))
            for sub in top["items"]:
                if sub["kind"] == "folder":
                    sections_html.append(render_card_group(sub["title"], sub["items"]))
        else:
            sections_html.append(render_card_group("", top["items"]))

        details_block = (
            f'<details class="c-details"><summary>底账备注（{len(notes_rows)}）</summary><ul>{"".join(notes_rows)}</ul></details>'
            if notes_rows else ""
        )
        cards_html.append(
            f'<section class="card"><div class="card-hd"><span class="card-title">📁 {html.escape(top["title"])}</span></div>'
            f'<div class="card-body">{"".join(sections_html)}</div>{details_block}</section>'
        )

    slots_badges = (
        "".join(f'<span class="slot-chip">{html.escape(s["folder_path"])} → <strong>{html.escape(s["slot_name"])}</strong></span>' for s in slots)
        if slots else '<span class="muted">当前无空卡槽</span>'
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>可视化书签顶栏预览</title>
<style>
:root {{
  --bg: #f8f7f4; --card: #ffffff; --text: #1f2328; --muted: #656d76;
  --border: #e5e2dc; --hover: #efede8; --accent: #3b5ccc;
  --pill-amber-bg: #fff4db; --pill-amber-fg: #9a6700;
  --pop-shadow: 0 10px 28px rgba(15, 23, 42, 0.14), 0 2px 6px rgba(15, 23, 42, 0.08);
}}
[data-bg="pure"] {{ --bg: #f7f8fa; --card: #ffffff; --border: #e4e7ec; --hover: #f0f2f5; }}
[data-bg="sage"] {{ --bg: #f2f5f1; --card: #fbfcfa; --border: #dce3da; --hover: #e7ede5; }}
@media (prefers-color-scheme: dark) {{
  :root, [data-bg="pure"], [data-bg="sage"] {{
    --bg: #181c20; --card: #1c2127; --text: #e6edf3; --muted: #8b949e;
    --border: #2d333b; --hover: #262c34; --accent: #79a6ff;
    --pill-amber-bg: #3b2e12; --pill-amber-fg: #f0b742;
    --pop-shadow: 0 12px 32px rgba(0, 0, 0, 0.55);
  }}
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0; padding: 24px 28px 48px; background: var(--bg); color: var(--text);
  font: 14px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", "PingFang SC", sans-serif;
}}
.wrap {{ max-width: 1200px; margin: 0 auto; }}
.topbar {{ display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 16px; flex-wrap: wrap; }}
.topbar h1 {{ font-size: 18px; margin: 0; font-weight: 600; }}
.meta {{ color: var(--muted); font-size: 12.5px; }}
.bg-switch {{ display: inline-flex; border: 1px solid var(--border); border-radius: 7px; overflow: hidden; background: var(--card); }}
.bg-switch button {{ border: 0; background: transparent; color: var(--muted); padding: 4px 10px; font-size: 12px; cursor: pointer; }}
.bg-switch button.active {{ background: var(--hover); color: var(--text); font-weight: 600; }}
.sim-box {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 10px 14px; margin-bottom: 14px; }}
.sim-bar {{ display: flex; align-items: center; gap: 4px; flex-wrap: wrap; }}
.tb-sep {{ width: 1px; height: 16px; background: var(--border); margin: 0 6px; }}
.tb-folder {{ position: relative; }}
.tb-btn {{ display: inline-flex; align-items: center; gap: 5px; border: 0; background: transparent; color: var(--text); font-size: 13px; padding: 5px 9px; border-radius: 6px; cursor: pointer; text-decoration: none; }}
.tb-btn:hover, .tb-folder:hover > .tb-btn {{ background: var(--hover); }}
.pop-menu, .pop-flyout {{ display: none; position: absolute; min-width: 220px; max-width: 285px; background: var(--card); border: 1px solid var(--border); border-radius: 9px; padding: 6px; box-shadow: var(--pop-shadow); z-index: 50; }}
.pop-menu {{ top: 100%; left: 0; padding-top: 6px; }}
.tb-folder::after {{ content: ""; position: absolute; left: 0; right: 0; top: 100%; height: 6px; }}
.tb-folder:hover > .pop-menu {{ display: block; }}
.pop-sub {{ position: relative; }}
.pop-sub-row {{ display: flex; align-items: center; gap: 7px; padding: 5px 9px; border-radius: 6px; font-size: 13px; cursor: default; }}
.pop-sub:hover > .pop-sub-row {{ background: var(--hover); }}
.pop-flyout {{ top: -6px; left: calc(100% + 2px); }}
.pop-sub::after {{ content: ""; position: absolute; top: 0; bottom: 0; left: 100%; width: 6px; }}
.pop-sub:hover > .pop-flyout {{ display: block; }}
.chev {{ margin-left: auto; color: var(--muted); font-size: 14px; }}
.pop-div {{ display: flex; align-items: center; justify-content: center; gap: 6px; padding: 4px 8px 2px; color: var(--muted); font-size: 12px; user-select: none; white-space: nowrap; }}
.pop-bm {{ display: flex; align-items: center; gap: 8px; padding: 5px 9px; border-radius: 6px; color: var(--text); text-decoration: none; font-size: 13px; }}
.pop-bm:hover {{ background: var(--hover); }}
.pop-title {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; }}
.fav-fallback {{ width: 15px; height: 15px; border-radius: 3px; background: var(--hover); color: var(--muted); font-size: 10px; font-weight: 600; display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0; }}
.pop-empty {{ padding: 6px 10px; color: var(--muted); font-size: 12px; }}
.slot-strip {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 9px 14px; margin-bottom: 18px; font-size: 12.5px; flex-wrap: wrap; }}
.slot-chip {{ display: inline-block; background: var(--pill-amber-bg); color: var(--pill-amber-fg); padding: 2px 9px; border-radius: 999px; font-size: 12px; margin-left: 6px; }}
.slot-pill {{ background: var(--pill-amber-bg); color: var(--pill-amber-fg); padding: 0 6px; border-radius: 999px; font-size: 11px; }}
.kw-tag {{ background: var(--hover); color: var(--muted); border: 1px solid var(--border); border-radius: 4px; padding: 0 5px; font: 11px/1.4 ui-monospace, Consolas, monospace; }}
.grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(275px, 1fr)); gap: 14px; align-items: start; }}
.card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 13px 15px; }}
.card-hd {{ display: flex; justify-content: space-between; align-items: center; padding-bottom: 8px; margin-bottom: 8px; border-bottom: 1px solid var(--border); }}
.card-title {{ font-weight: 600; font-size: 14.5px; }}
.c-group + .c-group {{ margin-top: 10px; padding-top: 8px; border-top: 1px dashed var(--border); }}
.c-subhead {{ font-weight: 600; font-size: 13px; margin-bottom: 4px; }}
.c-div {{ color: var(--muted); font-size: 11.5px; text-align: center; margin: 5px 0 3px; }}
.c-bm {{ font-size: 13px; padding: 2.5px 0; display: flex; align-items: center; justify-content: space-between; gap: 6px; }}
.c-bm a {{ color: var(--text); text-decoration: none; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
.c-bm a:hover {{ color: var(--accent); text-decoration: underline; }}
.c-details {{ margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--border); font-size: 12px; color: var(--muted); }}
.c-details summary {{ cursor: pointer; user-select: none; }}
.c-details ul {{ margin: 6px 0 0; padding-left: 16px; }}
.muted {{ color: var(--muted); }}
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div>
      <h1>可视化书签顶栏预览</h1>
      <div class="meta">{bm_cnt} 条现役精选 · {folder_cnt} 个目录 · {div_cnt} 条等宽区块线 · 编译于 {now_str}</div>
    </div>
    <div class="bg-switch" id="bgSwitch">
      <button type="button" data-val="warm" class="active">暖白</button>
      <button type="button" data-val="pure">静白</button>
      <button type="button" data-val="sage">灰绿</button>
    </div>
  </div>
  <div class="sim-box"><div class="sim-bar">{"".join(bar_nodes)}</div></div>
  <div class="slot-strip"><div>待补版图卡槽：{slots_badges}</div></div>
  <div class="grid">{"".join(cards_html)}</div>
</div>
<script>
(function() {{
  const key = "vb-board-bg";
  const apply = (v) => {{
    if (v === "warm") document.documentElement.removeAttribute("data-bg");
    else document.documentElement.setAttribute("data-bg", v);
    document.querySelectorAll("#bgSwitch button").forEach(b => b.classList.toggle("active", b.dataset.val === v));
  }};
  apply(localStorage.getItem(key) || "warm");
  document.getElementById("bgSwitch").addEventListener("click", (e) => {{
    const btn = e.target.closest("button[data-val]");
    if (!btn) return;
    localStorage.setItem(key, btn.dataset.val);
    apply(btn.dataset.val);
  }});
}})();
</script>
</body>
</html>
"""


def cmd_build(ws_dir: str, open_browser: bool = False):
    md_path = os.path.join(ws_dir, "书签.md")
    toolbar_items, slots, warnings = parse_ledger(md_path)
    build_dir = os.path.join(ws_dir, "build")
    os.makedirs(build_dir, exist_ok=True)

    ff_path = os.path.join(build_dir, "Firefox-书签恢复包.json")
    ch_path = os.path.join(build_dir, "Chromium-Bookmarks.json")
    ht_path = os.path.join(build_dir, "书签-通用导入版.html")
    pv_path = os.path.join(ws_dir, "预览.html")

    with open(ff_path, "w", encoding="utf-8") as f:
        json.dump(build_firefox_restore_json(toolbar_items), f, ensure_ascii=False, indent=2)
    ch_data = build_chrome_bookmarks_json(toolbar_items)
    with open(ch_path, "w", encoding="utf-8") as f:
        json.dump(ch_data, f, ensure_ascii=False, indent=3)
    with open(ht_path, "w", encoding="utf-8") as f:
        f.write(build_netscape_html(toolbar_items))
    with open(pv_path, "w", encoding="utf-8") as f:
        f.write(build_preview_html(toolbar_items, slots))

    bm_cnt, folder_cnt, div_cnt = count_bookmarks(toolbar_items)
    print(f"✓ 已编译: {bm_cnt} 条书签 · {folder_cnt} 个目录 · {div_cnt} 条等宽区块线")
    print(f"  - 预览看板: {pv_path}")
    print(f"  - Chromium: {ch_path} (checksum={ch_data['checksum']})")
    print(f"  - Firefox : {ff_path}")
    for w in warnings:
        print(f"  ⚠️ {w}")
    if open_browser:
        open_file_in_os(pv_path)


# =====================================================================
# 五、备份与恢复
# =====================================================================

CHROMIUM_BACKUP_FILES = (
    "Bookmarks", "Bookmarks.bak", "AccountBookmarks",
    "EncryptedBookmarks", "EncryptedBookmarks.bak", "EncryptedBookmarks2", "EncryptedBookmarks2.bak",
    "BookmarkMergedSurfaceOrdering",
)
# 写入新书签前要清掉的旧缓存，不清 Chrome 140+ 会拿它把书签回滚（清之前都已备份）
CHROMIUM_STALE_FILES = tuple(f for f in CHROMIUM_BACKUP_FILES if f not in ("Bookmarks", "AccountBookmarks"))
FIREFOX_ROOTS = {"menu": "menu________", "toolbar": "toolbar_____", "unfiled": "unfiled_____", "mobile": "mobile______"}


def all_targets(specs):
    """本机所有能写的资料：[(spec, prof, pkey), ...]。"""
    out = []
    for sp in specs:
        if sp["engine"] == "gecko":
            profs = discover_firefox_profiles(sp["base_dir"])
            profs = [p for p in profs if p["is_default"]] or profs
        else:
            profs = discover_chromium_profiles(sp["base_dir"])
        out.extend((sp, p, f"{sp['id']}:{p['dir']}") for p in profs)
    return out


def target_label(sp: dict, prof: dict) -> str:
    if sp["engine"] == "gecko":
        return f"{sp['label']} - {mask_emails(prof['name'])}"
    return f"{sp['label']} - {prof['dir']} ({mask_emails(prof['name'])}{' / ' + mask_emails(prof['email']) if prof['email'] else ''})"


def read_firefox_tree(profile_path: str) -> dict:
    """无锁读出 Firefox 整棵书签树：{"toolbar": [...], "menu": [...], "unfiled": [...], "mobile": [...]}。"""
    db_src = os.path.join(profile_path, "places.sqlite")
    with tempfile.TemporaryDirectory() as td:
        tmp_db = os.path.join(td, "places.sqlite")
        shutil.copy2(db_src, tmp_db)
        for ext in ("-wal", "-shm"):
            if os.path.exists(db_src + ext):
                shutil.copy2(db_src + ext, tmp_db + ext)
        with closing(sqlite3.connect(tmp_db)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("""
                SELECT b.id, b.type, b.fk, b.parent, b.title, b.guid, b.dateAdded, b.lastModified, p.url
                FROM moz_bookmarks b LEFT JOIN moz_places p ON b.fk = p.id
                ORDER BY b.parent, b.position
            """).fetchall()
            keywords = dict(conn.execute(
                "SELECT p.url, k.keyword FROM moz_keywords k JOIN moz_places p ON p.id = k.place_id"
            ).fetchall())

    kids = {}
    for r in rows:
        kids.setdefault(r["parent"], []).append(r)
    id_by_guid = {r["guid"]: r["id"] for r in rows}
    tags = {}
    for folder in kids.get(id_by_guid.get("tags________"), []):
        for r in kids.get(folder["id"], []):
            tags.setdefault(r["fk"], []).append(folder["title"] or "")

    def convert(parent_id):
        out = []
        for r in kids.get(parent_id, []):
            node = {
                "title": r["title"] or "", "guid": r["guid"],
                "added_us": r["dateAdded"] or 0, "modified_us": r["lastModified"] or 0,
                "added": (r["dateAdded"] or 0) // 1_000_000, "modified": (r["lastModified"] or 0) // 1_000_000,
            }
            if r["type"] == 1 and r["url"]:
                node.update(kind="url", url=r["url"], tags=",".join(tags.get(r["fk"], [])), keyword=keywords.get(r["url"], ""))
            elif r["type"] == 2:
                node.update(kind="folder", children=convert(r["id"]))
            elif r["type"] == 3:
                node.update(kind="separator")
            else:
                continue
            out.append(node)
        return out

    return {name: convert(id_by_guid.get(guid, -1)) for name, guid in FIREFOX_ROOTS.items()}


def firefox_tree_to_native_json(tree: dict) -> dict:
    """Firefox 自己的备份格式：书签管理器 → 导入和备份 → 恢复 → 选择文件，就能用。"""
    next_id = [100]

    def convert(nodes):
        out = []
        for idx, n in enumerate(nodes):
            next_id[0] += 1
            d = {"guid": n["guid"], "title": n["title"], "index": idx, "dateAdded": n["added_us"], "lastModified": n["modified_us"], "id": next_id[0]}
            if n["kind"] == "folder":
                d.update(typeCode=2, type="text/x-moz-place-container", children=convert(n["children"]))
            elif n["kind"] == "separator":
                d.update(typeCode=3, type="text/x-moz-place-separator")
            else:
                d.update(typeCode=1, type="text/x-moz-place", uri=n["url"])
                if n["tags"]:
                    d["tags"] = n["tags"]
                if n["keyword"]:
                    d["keyword"] = n["keyword"]
            out.append(d)
        return out

    names = {"menu": "bookmarksMenuFolder", "toolbar": "toolbarFolder", "unfiled": "unfiledBookmarksFolder", "mobile": "mobileFolder"}
    now_us = int(time.time() * 1_000_000)
    roots = [
        {"guid": FIREFOX_ROOTS[k], "title": k, "index": i, "dateAdded": now_us, "lastModified": now_us, "id": i + 2,
         "typeCode": 2, "type": "text/x-moz-place-container", "root": names[k], "children": convert(tree[k])}
        for i, k in enumerate(("menu", "toolbar", "unfiled", "mobile"))
    ]
    return {"guid": "root________", "title": "", "index": 0, "dateAdded": now_us, "lastModified": now_us, "id": 1,
            "typeCode": 2, "type": "text/x-moz-place-container", "root": "placesRoot", "children": roots}


def backup_one(sp: dict, prof: dict, pkey: str, out_dir: str) -> dict:
    """备份一个资料，备份完立刻读回来验一遍；任何一步不对就抛错。"""
    safe = re.sub(r'[\\/:*?"<>|\s]+', "_", pkey)
    item = {"pkey": pkey, "label": target_label(sp, prof), "engine": sp["engine"], "files": {}}
    if sp["engine"] == "gecko":
        tree = read_firefox_tree(prof["path"])
        native, page = f"{safe}.firefox.json", f"{safe}.html"
        atomic_write_text(os.path.join(out_dir, native), json.dumps(firefox_tree_to_native_json(tree), ensure_ascii=False))
        atomic_write_text(os.path.join(out_dir, page), netscape_document(raw_tree_to_html(tree["toolbar"], 2), tree))
        read_json(os.path.join(out_dir, native))
        item["files"] = {"native": native, "html": page}
        return item
    present = [f for f in CHROMIUM_BACKUP_FILES if os.path.exists(os.path.join(prof["path"], f))]
    if "Bookmarks" not in present and any(f.startswith("Encrypted") for f in present):
        raise RuntimeError("这个资料只有加密书签，读不出来，不敢动")
    for f in present:
        dst = f"{safe}.{f}"
        shutil.copy2(os.path.join(prof["path"], f), os.path.join(out_dir, dst))
        item["files"][f] = dst
    if "Bookmarks" in item["files"]:
        read_json(os.path.join(out_dir, item["files"]["Bookmarks"]))
    return item


def backup_targets(ws_dir: str, targets, reason: str):
    """返回 (备份文件夹, {没备份成的资料: 原因})。"""
    if not targets:
        return None, {}
    root = os.path.join(ws_dir, "backup")
    base = os.path.join(root, f"{reason}-{now_local().strftime('%Y%m%d-%H%M%S')}")
    out_dir, n = base, 1
    while os.path.exists(out_dir):
        n += 1
        out_dir = f"{base}-{n}"
    os.makedirs(out_dir)
    os.chmod(out_dir, 0o700)
    atomic_write_text(os.path.join(out_dir, ".gitignore"), "*\n")  # 备份是私人内容，不进 git
    items, failed = [], {}
    for sp, prof, pkey in targets:
        try:
            items.append(backup_one(sp, prof, pkey, out_dir))
        except Exception as e:
            failed[pkey] = str(e)
    md = os.path.join(ws_dir, "书签.md")
    if os.path.exists(md):
        shutil.copy2(md, os.path.join(out_dir, "书签.md"))
    atomic_write_text(
        os.path.join(out_dir, "manifest.json"),
        json.dumps({"created": now_local().isoformat(), "reason": reason, "items": items}, ensure_ascii=False, indent=2),
    )
    if reason in ("sync", "before-restore"):
        mine = sorted(d for d in os.listdir(root) if re.match(rf"{reason}-\d{{8}}-\d{{6}}", d))
        for old in mine[:-KEEP_SYNC_BACKUPS]:
            shutil.rmtree(os.path.join(root, old), ignore_errors=True)
    return out_dir, failed


def backup_ledger(ws_dir: str):
    """改 书签.md 之前先留一份。"""
    d = os.path.join(ws_dir, "backup", "ledger")
    os.makedirs(d, exist_ok=True)
    shutil.copy2(os.path.join(ws_dir, "书签.md"), os.path.join(d, f"书签-{now_local().strftime('%Y%m%d-%H%M%S-%f')}.md"))
    for old in sorted(os.listdir(d))[:-KEEP_SYNC_BACKUPS]:
        os.remove(os.path.join(d, old))


def list_backups(ws_dir: str):
    root, out = os.path.join(ws_dir, "backup"), []
    if os.path.isdir(root):
        for name in os.listdir(root):
            mf = os.path.join(root, name, "manifest.json")
            if os.path.exists(mf):
                try:
                    out.append((name, read_json(mf)))
                except Exception:
                    pass
    out.sort(key=lambda x: x[1].get("created", ""))
    return out


def cmd_backup(ws_dir: str):
    out_dir, failed = backup_targets(ws_dir, all_targets(get_browser_specs()), "manual")
    print(f"✓ 已备份到: {out_dir}" if out_dir else "没找到能备份的浏览器。")
    for pkey, why in failed.items():
        print(f"❌ {pkey} 没备份成: {why}")
    if failed:
        sys.exit(7)


def cmd_backups(ws_dir: str):
    found = list_backups(ws_dir)
    if not found:
        print("还没有备份。")
    for name, mf in found:
        print(f"  {name}  （{len(mf['items'])} 个资料: {', '.join(i['pkey'] for i in mf['items'])}）")


def firefox_import_pending(profile_path: str) -> bool:
    """上次写入的书签还没生效（写完之后 Firefox 没打开过）。"""
    pj = os.path.join(profile_path, "prefs.js")
    if not os.path.exists(pj):
        return False
    with open(pj, "r", encoding="utf-8", errors="replace") as f:
        return bool(re.search(r'user_pref\("browser\.places\.importBookmarksHTML",\s*true\)', f.read()))


def install_firefox_html(profile_path: str, html_text: str):
    """放好 bookmarks.html 并打开一次性开关，Firefox 下次启动时整体替换。"""
    atomic_write_text(os.path.join(profile_path, "bookmarks.html"), html_text)
    pj, txt = os.path.join(profile_path, "prefs.js"), ""
    if os.path.exists(pj):
        with open(pj, "r", encoding="utf-8", errors="surrogateescape", newline="") as f:
            txt = f.read()
    txt = re.sub(r'user_pref\("browser\.places\.importBookmarksHTML",\s*(?:true|false)\);\r?\n?', "", txt)
    txt = re.sub(r'user_pref\("browser\.toolbars\.bookmarks\.visibility",\s*"[^"]*"\);\r?\n?', "", txt)
    if txt and not txt.endswith("\n"):
        txt += "\n"
    txt += 'user_pref("browser.places.importBookmarksHTML", true);\nuser_pref("browser.toolbars.bookmarks.visibility", "always");\n'
    atomic_write_text(pj, txt, errors="surrogateescape")


def install_chromium_bookmarks(profile_path: str, text: str):
    json.loads(text)
    atomic_write_text(os.path.join(profile_path, "Bookmarks"), text)
    for stale in CHROMIUM_STALE_FILES:
        p = os.path.join(profile_path, stale)
        if os.path.exists(p):
            os.remove(p)


class BrowsersClosed:
    """with 里的浏览器是关着的；离开时（包括中途出错）把关掉的都重新打开。"""

    def __init__(self, specs, auto_restart: bool):
        self.specs, self.auto_restart, self.asked, self.refused = specs, auto_restart, [], {}

    def __enter__(self):
        for sp in self.specs:
            if not is_browser_running(sp):
                continue
            if not self.auto_restart:
                self.refused[sp["id"]] = f"{sp['label']} 正在运行，先关掉它，或加 --restart 自动重启"
                continue
            self.asked.append(sp)
            if not quit_browser_gracefully(sp):
                self.refused[sp["id"]] = f"{sp['label']} 没能完全退出（可能有没保存的弹窗）"
        return self

    def __exit__(self, *exc):
        for sp in self.asked:
            if not is_browser_running(sp):
                relaunch_browser(sp)
        return False


def uniq_specs(targets):
    seen = {}
    for sp, _, _ in targets:
        seen.setdefault(sp["id"], sp)
    return list(seen.values())


def filter_specs(filter_browsers):
    specs = get_browser_specs()
    if filter_browsers:
        wanted = {x.strip().lower() for x in filter_browsers.split(",") if x.strip()}
        specs = [s for s in specs if s["id"] in wanted]
    return specs


def cmd_restore(ws_dir: str, from_backup=None, auto_restart=False, filter_browsers=None, profiles=None, move_mobile=False):
    found = list_backups(ws_dir)
    if from_backup:
        pick = [x for x in found if x[0] == os.path.basename(from_backup.rstrip("/\\"))]
    else:
        pick = [x for x in found if x[1].get("reason") == "sync"][-1:]
    if not pick:
        print("❌ 没找到要恢复的备份。现有备份：")
        cmd_backups(ws_dir)
        sys.exit(7)
    name, mf = pick[0]
    src_dir = os.path.join(ws_dir, "backup", name)
    by_key = {i["pkey"]: i for i in mf["items"] if i["files"]}
    targets = [t for t in all_targets(filter_specs(filter_browsers)) if t[2] in by_key]
    if profiles:
        wanted = {x.strip() for x in profiles.split(",") if x.strip()}
        targets = [t for t in targets if t[2] in wanted]
    if not targets:
        print("❌ 备份里没有对得上本机的资料。")
        sys.exit(7)

    print(f"从备份 {name} 恢复 {len(targets)} 个资料...")
    done, skipped = [], {}
    with BrowsersClosed(uniq_specs(targets), auto_restart) as closed:
        ready = []
        for t in targets:
            if t[0]["id"] in closed.refused:
                skipped[t[2]] = closed.refused[t[0]["id"]]
            else:
                ready.append(t)
        cur_dir, failed = backup_targets(ws_dir, ready, "before-restore")
        skipped.update(failed)
        for sp, prof, pkey in ready:
            if pkey in skipped:
                continue
            files = by_key[pkey]["files"]
            try:
                if sp["engine"] == "gecko":
                    if read_firefox_tree(prof["path"])["mobile"] and not move_mobile:
                        raise RuntimeError(f"这里有手机书签，自动恢复会把它们挪位置；同意就加 --move-mobile，或在 Firefox 书签管理器里手动恢复 {os.path.join(src_dir, files['native'])}")
                    with open(os.path.join(src_dir, files["html"]), "r", encoding="utf-8") as f:
                        install_firefox_html(prof["path"], f.read())
                else:
                    with open(os.path.join(src_dir, files["Bookmarks"]), "r", encoding="utf-8") as f:
                        install_chromium_bookmarks(prof["path"], f.read())
                done.append(pkey)
                print(f"  ✓ 已恢复 {target_label(sp, prof)}")
            except Exception as e:
                skipped[pkey] = str(e)
        if done:
            # 快照作废，免得下次把「恢复回来的差异」误当成你删的
            state = load_sync_state(ws_dir)
            for k in done:
                state["profiles"].pop(k, None)
            write_sync_state(ws_dir, state)
    if cur_dir:
        print(f"恢复前的样子也存了一份: {os.path.basename(cur_dir)}")
    print(f"书签.md 没动（备份里那份在 {os.path.join(src_dir, '书签.md')}）；下次 sync 仍会按 书签.md 重排。")
    report_skipped(skipped)


def report_skipped(skipped: dict):
    for pkey, why in skipped.items():
        print(f"❌ {pkey} 没写: {why}")
    if skipped:
        sys.exit(7)


# =====================================================================
# 六、全端双向对比 (diff / prune) 与同步 (sync)
# =====================================================================

def norm_sync_url(url: str) -> str:
    """统一归一化 URL（保留 #锚点、消除中文百分号编码差异与末尾斜杠差异），用于三方快照精确比对。"""
    u = urllib.parse.unquote(url.strip())
    if "#" in u:
        base, frag = u.split("#", 1)
        base = base.rstrip("/")
        return f"{base}#{frag}" if frag else base
    return u.rstrip("/")


def collect_ledger_urls(toolbar_items):
    urls = {}

    def walk(items, path):
        for it in items:
            if it["kind"] == "bookmark":
                urls[it["url"]] = (path, it["title"], it.get("line", 0))
            elif it["kind"] == "folder":
                sub = f"{path} / {it['title']}" if path else it["title"]
                walk(it["items"], sub)

    walk(toolbar_items, "")
    return urls


def sync_state_path(ws_dir: str) -> str:
    return os.path.join(ws_dir, "build", ".last_synced.json")


def load_sync_state(ws_dir: str) -> dict:
    sp = sync_state_path(ws_dir)
    if os.path.exists(sp):
        try:
            with open(sp, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("profiles"), dict):
                return data
        except Exception:
            pass
    return {"updated_at": "", "profiles": {}}


def write_sync_state(ws_dir: str, state: dict):
    out_p = sync_state_path(ws_dir)
    os.makedirs(os.path.dirname(out_p), exist_ok=True)
    atomic_write_text(out_p, json.dumps(state, ensure_ascii=False, indent=2))


def save_sync_state(ws_dir: str, profile_urls_map: dict):
    state = load_sync_state(ws_dir)
    state["updated_at"] = now_local().strftime("%Y-%m-%d %H:%M:%S")
    for pkey, urls in profile_urls_map.items():
        state["profiles"][pkey] = sorted({norm_sync_url(u) for u in urls if u})
    write_sync_state(ws_dir, state)


def norm_ledger(ledger_urls: dict) -> set:
    return {norm_sync_url(u) for u in ledger_urls}


def load_memory_urls(ws_dir: str) -> set:
    """历史记忆里归档过的网址（整条比对，不做「包含」判断，免得误伤相近网址）。"""
    out = set()
    for fn in ("历史记忆.md", "历史地层与演进记忆.md"):
        p = os.path.join(ws_dir, fn)
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                out.update(norm_sync_url(u) for u in re.findall(r"https?://[^\s)\]>\"'`|]+", f.read()))
    return out


def targets_path(ws_dir: str) -> str:
    return os.path.join(ws_dir, "build", ".sync_targets.json")


def saved_targets(ws_dir: str):
    try:
        data = read_json(targets_path(ws_dir))
        return [x for x in data if isinstance(x, str)] if isinstance(data, list) else None
    except Exception:
        return None


def resolve_targets(ws_dir: str, specs, profiles=None, all_profiles=False):
    """决定这次写哪些资料。一台电脑有好几个资料时必须选过一次，免得把家人的书签也换掉。"""
    known = all_targets(specs)
    keys = [k for _, _, k in known]

    def listing():
        for sp, prof, k in known:
            print(f"    {k}   {target_label(sp, prof)}")

    if profiles or all_profiles:
        want = [x.strip() for x in profiles.split(",") if x.strip()] if profiles else keys
        bad = [k for k in want if k not in keys]
        if bad or not want:
            print(f"❌ 没有这个资料: {', '.join(bad) or '（空）'}。本机有：")
            listing()
            sys.exit(6)
        os.makedirs(os.path.dirname(targets_path(ws_dir)), exist_ok=True)
        atomic_write_text(targets_path(ws_dir), json.dumps(want, ensure_ascii=False, indent=2))
        return [t for t in known if t[2] in want]

    saved = saved_targets(ws_dir)
    if saved:
        picked = [t for t in known if t[2] in saved]
        extra = [k for k in keys if k not in saved]
        if extra:
            print(f"ℹ️ 没纳入同步的资料: {', '.join(extra)}（要加就用 --profiles 重新选）")
        if picked:
            return picked

    per_browser = Counter(sp["id"] for sp, _, _ in known)
    if any(c > 1 for c in per_browser.values()):
        print("✋ 这台电脑有好几个浏览器资料，同步会把选中的资料都换成同一套书签。先选要管哪些：")
        listing()
        print("  用 --profiles 写上要管的（逗号分隔），或用 --all-profiles 全管。选一次就记住。")
        sys.exit(6)
    return known


def scan_live(targets):
    """读出各资料现有的书签。inbox / bar 是顶栏上的（同步会重排）；outside 是别处的（同步不碰）。"""
    results = []
    for sp, prof, pkey in targets:
        lp = {"pkey": pkey, "label": target_label(sp, prof), "inbox": [], "bar": [], "outside": [],
              "all_norm": set(), "readable": False, "pending": False}
        results.append(lp)

        def put(where, folders, title, url):
            if not url or url.startswith("place:") or DIVIDER_HOST in url:
                return
            lp["all_norm"].add(norm_sync_url(url))
            if any(x.lower() in INBOX_NAMES for x in folders):
                where = "inbox" if where == "bar" else where
            lp[where].append((" / ".join(folders), title or url, url))

        try:
            if sp["engine"] == "gecko":
                lp["pending"] = firefox_import_pending(prof["path"])

                def walk_ff(nodes, where, folders):
                    for n in nodes:
                        if n["kind"] == "url":
                            put(where, folders, n["title"], n["url"])
                        elif n["kind"] == "folder":
                            walk_ff(n["children"], where, folders + [n["title"]])

                for root, nodes in read_firefox_tree(prof["path"]).items():
                    walk_ff(nodes, "bar" if root == "toolbar" else "outside", [])
                lp["readable"] = True
            else:
                def walk_c(node, where, folders):
                    if node.get("type") == "url":
                        put(where, folders, node.get("name", ""), node.get("url", ""))
                    for ch in node.get("children", []):
                        walk_c(ch, where, folders + ([node.get("name", "")] if node.get("type") == "folder" else []))

                for bname in ("Bookmarks", "AccountBookmarks"):
                    bf = os.path.join(prof["path"], bname)
                    if not os.path.exists(bf):
                        continue
                    for rk, rv in read_json(bf).get("roots", {}).items():
                        if isinstance(rv, dict):
                            for ch in rv.get("children", []):
                                walk_c(ch, "bar" if (bname, rk) == ("Bookmarks", "bookmark_bar") else "outside", [])
                    if bname == "Bookmarks":
                        lp["readable"] = True
        except Exception as e:
            lp["readable"] = False
            lp["error"] = str(e)
    return results


def detect_browser_deletions(ledger_urls: dict, sync_state: dict, live) -> dict:
    """底账里还有、上次同步过、现在浏览器里没了的，就是在浏览器里删掉的。"""
    by_norm = {norm_sync_url(u): {"raw_url": u, "path": i[0], "title": i[1], "line": i[2]} for u, i in ledger_urls.items()}
    deleted = {}
    for lp in live:
        prev = set(sync_state.get("profiles", {}).get(lp["pkey"], []))
        # 没同步过 / 读不出来 / 上次写的还没生效，都不能拿来判断删没删
        if not prev or not lp["readable"] or lp["pending"]:
            continue
        if len(prev) >= 5 and len(lp["all_norm"] & prev) < len(prev) / 2:
            lp["reset"] = True  # 一下少了一大半，更像被重置，不当成一条条删的
            continue
        for nu, meta in by_norm.items():
            if nu in prev and nu not in lp["all_norm"]:
                deleted.setdefault(nu, dict(meta, deleted_in=[]))["deleted_in"].append(lp["label"])
    return deleted


def sort_out(live, ledger_urls: dict, memory: set, sync_state: dict):
    """挑出底账还没收的：(收件箱里的, 顶栏别处的)，各是 [(来源, 文件夹, 标题, 网址)]，已去重。"""
    ledger = norm_ledger(ledger_urls)
    inbox_new, bar_new, seen = [], [], set()
    for lp in live:
        if lp["pending"]:
            continue
        prev = set(sync_state.get("profiles", {}).get(lp["pkey"], []))
        for kind, bucket in (("inbox", inbox_new), ("bar", bar_new)):
            for folder, title, url in lp[kind]:
                nu = norm_sync_url(url)
                if nu in ledger or nu in seen or nu in prev:  # 在 prev 而不在底账 = 你从底账删的
                    continue
                if kind == "bar" and nu in memory:            # 已归档进历史记忆，退出顶栏是应该的
                    continue
                seen.add(nu)
                bucket.append((lp["label"], folder, title, url))
    return inbox_new, bar_new


def ledger_line(title: str, url: str) -> str:
    """写成底账认得的一行，并确认读回来还是同一个网址。"""
    title = re.sub(r"\s+", " ", title).strip().replace("](", "] (") or url
    for u in (url, url.replace(" ", "%20").replace("\n", "%0A").replace("(", "%28").replace(")", "%29")):
        line = f"- [{title}]({u})"
        m = BM_RE.match(line)
        if "\n" not in line and m and m.group(2) == u and m.group(1) == title:
            return line
    raise RuntimeError(f"这条书签写不进 书签.md，请手动处理: {title} -> {url}")


def adopt_into_ledger(ws_dir: str, entries):
    """把 [(标题, 网址)] 收进 书签.md 的收件箱；没有收件箱就建一个。"""
    if not entries:
        return
    new = [ledger_line(t, u) for t, u in entries]
    md = os.path.join(ws_dir, "书签.md")
    with open(md, "r", encoding="utf-8") as f:
        lines = f.read().splitlines()
    tops = [i for i, l in enumerate(lines) if l.strip().startswith("## ")]
    at = next((i for i in tops if lines[i].strip()[3:].strip().lower() in INBOX_NAMES), None)
    if at is None:
        first = tops[0] if tops else len(lines)
        lines[first:first] = ["## 收件箱", "", "## |", ""]
        at = first
    end = next((i for i in range(at + 1, len(lines)) if lines[i].strip().startswith(("## ", "### "))), len(lines))
    while end > at + 1 and not lines[end - 1].strip():
        end -= 1
    lines[end:end] = ([""] if end == at + 1 else []) + new
    backup_ledger(ws_dir)
    atomic_write_text(md, "\n".join(lines) + "\n")


def prune_ledger_file(ws_dir: str, norm_urls_to_remove: set) -> list:
    """从 书签.md 剔除这些网址，返回 [(标题, 网址, 行号)]。"""
    md = os.path.join(ws_dir, "书签.md")
    with open(md, "r", encoding="utf-8") as f:
        raw_lines = f.readlines()
    kept, removed = [], []
    for idx, raw in enumerate(raw_lines, 1):
        m = BM_RE.match(raw.strip()) or TOP_BM_RE.match(raw.strip())
        if m and norm_sync_url(m.group(2).strip()) in norm_urls_to_remove:
            removed.append((m.group(1).strip(), m.group(2).strip(), idx))
        else:
            kept.append(raw)
    if removed:
        backup_ledger(ws_dir)
        atomic_write_text(md, "".join(kept))
    return removed


def print_removed(removed, deleted_map):
    print(f"🗑️ 已从 书签.md 剔除 {len(removed)} 条在浏览器里删掉的书签：")
    for title, url, lineno in removed:
        print(f"  - 第 {lineno} 行: [{title}]({url})  （删除于: {', '.join(deleted_map[norm_sync_url(url)]['deleted_in'])}）")


def watched_targets(ws_dir: str):
    """diff / prune / snapshot 用：选过就只看选中的，没选过就全看（这几个命令不写浏览器）。"""
    ts, saved = all_targets(get_browser_specs()), saved_targets(ws_dir)
    return [t for t in ts if t[2] in saved] if saved else ts


def cmd_prune(ws_dir: str):
    ledger_urls = collect_ledger_urls(parse_ledger(os.path.join(ws_dir, "书签.md"))[0])
    deleted = detect_browser_deletions(ledger_urls, load_sync_state(ws_dir), scan_live(watched_targets(ws_dir)))
    if not deleted:
        print("✓ 没发现在浏览器里删掉的书签，书签.md 不用改。")
        return []
    removed = prune_ledger_file(ws_dir, set(deleted))
    print_removed(removed, deleted)
    cmd_build(ws_dir, open_browser=False)
    return removed


def cmd_snapshot(ws_dir: str):
    ledger = norm_ledger(collect_ledger_urls(parse_ledger(os.path.join(ws_dir, "书签.md"))[0]))
    updates = {lp["pkey"]: ledger & lp["all_norm"] for lp in scan_live(watched_targets(ws_dir)) if lp["readable"] and not lp["pending"]}
    save_sync_state(ws_dir, updates)
    print(f"✓ 已为 {len(updates)} 个浏览器资料记录基线: {sync_state_path(ws_dir)}")


def cmd_diff(ws_dir: str):
    ledger_urls = collect_ledger_urls(parse_ledger(os.path.join(ws_dir, "书签.md"))[0])
    memory, state = load_memory_urls(ws_dir), load_sync_state(ws_dir)
    ledger = norm_ledger(ledger_urls)
    live = scan_live(watched_targets(ws_dir))

    print("=== 全浏览器实时对比 ⇄ 书签.md ===")
    deleted = detect_browser_deletions(ledger_urls, state, live)
    if deleted:
        print(f"\n🗑️ [浏览器里已删] 共 {len(deleted)} 条（`sync --prune` 全端跟着删，`sync --restore` 补回去）：")
        for m in deleted.values():
            print(f"  - {m['path']} / {m['title']} -> {m['raw_url']}  (书签.md 第 {m['line']} 行 | 删除于: {', '.join(m['deleted_in'])})")

    for lp in live:
        if not lp["readable"]:
            print(f"\n[{lp['label']}]: 读不出书签 {lp.get('error', '')}")
            continue
        if lp["pending"]:
            print(f"\n[{lp['label']}]: 上次写入的还没生效，打开一次这个浏览器再看")
            continue
        ib, bar = sort_out([lp], ledger_urls, memory, state)
        prev = set(state["profiles"].get(lp["pkey"], []))
        wait = {norm_sync_url(u) for _, _, u in lp["bar"] + lp["inbox"]} & prev - ledger
        out_new = [x for x in lp["outside"] if norm_sync_url(x[2]) not in ledger | memory]
        here = sum(1 for m in deleted.values() if lp["label"] in m["deleted_in"])
        print(f"\n[{lp['label']}]: inbox={len(ib)} 条 | 其他未入账={len(bar)} 条 | 本端已删={here} 条 | 待同步清理={len(wait)} 条")
        if lp.get("reset"):
            print("  ⚠️ 比上次同步少了一大半，像被重置过，没当成你删的")
        for _, _, t, u in ib:
            print(f"  📥 [收件箱] {t} -> {u}")
        for _, fp, t, u in bar[:20]:
            print(f"  ➕ [{fp or '顶栏'}] {t} -> {u}")
        if len(bar) > 20:
            print(f"  ……另有 {len(bar) - 20} 条")
        if out_new:
            print(f"  🗂 顶栏之外（其他书签、手机书签等）还有 {len(out_new)} 条没入账，同步不会动它们：")
            for fp, t, u in out_new[:5]:
                print(f"     {t} -> {u}")


def preflight(ws_dir, targets, opts, dropped: set, first: bool):
    """写浏览器前的检查。有任何书签会在没人点头的情况下消失，就停下。返回 (底账条目, 底账网址)。"""
    md = os.path.join(ws_dir, "书签.md")
    items, _, _, errors = parse_ledger_full(md)
    if errors:
        print("✋ 书签.md 有认不出的行，照这样同步会少书签，先改好：")
        for e in errors:
            print(f"  {e}")
        sys.exit(8)
    ledger_urls, state = collect_ledger_urls(items), load_sync_state(ws_dir)
    live = scan_live(targets)

    if not opts["force"]:
        if not ledger_urls:
            print("✋ 书签.md 里一条书签都没有，同步会清空顶栏。确认要这样就加 --force。")
            sys.exit(9)
        for lp in live:
            prev = set(state["profiles"].get(lp["pkey"], []))
            if len(prev) >= 10 and len(prev & norm_ledger(ledger_urls)) < len(prev) / 2:
                print(f"✋ 书签.md 比上次同步少了一半多（{len(prev)} 条里只剩 {len(prev & norm_ledger(ledger_urls))} 条）。确认要这样就加 --force。")
                sys.exit(9)

    deleted = detect_browser_deletions(ledger_urls, state, live)
    for lp in live:
        if lp.get("reset") and first:
            print(f"⚠️ {lp['label']} 比上次同步少了一大半，像被重置过，会按 书签.md 补回去。")
    if deleted:
        if opts["prune"]:
            print_removed(prune_ledger_file(ws_dir, set(deleted)), deleted)
        elif opts["restore"]:
            if first:
                print(f"↩️ 会按 书签.md 把浏览器里删掉的 {len(deleted)} 条补回去。")
        else:
            print(f"✋ 有 {len(deleted)} 条书签在浏览器里删了，但 书签.md 里还有：")
            for m in deleted.values():
                print(f"  🗑️ [{m['path']} / {m['title']}] -> {m['raw_url']}  (删除于: {', '.join(m['deleted_in'])})")
            print("  跟着全端删掉就加 --prune；误删了要补回去就加 --restore。")
            sys.exit(4)

    if deleted and opts["prune"]:
        items, _, _, _ = parse_ledger_full(md)
        ledger_urls = collect_ledger_urls(items)

    inbox_new, bar_new = sort_out(live, ledger_urls, load_memory_urls(ws_dir), state)
    adopt = list(inbox_new)
    if opts["prune"]:
        # 刚决定删的，别又从另一个窗口捡回来
        adopt = [x for x in adopt if norm_sync_url(x[3]) not in deleted]
        bar_new = [x for x in bar_new if norm_sync_url(x[3]) not in deleted]
    if opts["adopt"] or not first:
        adopt += [x for x in bar_new if norm_sync_url(x[3]) not in dropped]
    elif opts["drop_unlisted"]:
        dropped.update(norm_sync_url(x[3]) for x in bar_new)
    elif bar_new:
        print(f"✋ 顶栏上有 {len(bar_new)} 条书签不在 书签.md 里，同步会把它们拿掉：")
        for label, fp, t, u in bar_new[:30]:
            print(f"  ➕ [{label} · {fp or '顶栏'}] {t} -> {u}")
        if len(bar_new) > 30:
            print(f"  ……另有 {len(bar_new) - 30} 条，用 diff 看")
        print("  要留就加 --adopt（收进 书签.md 的收件箱）；确认不要就加 --drop-unlisted（备份里仍找得回）。")
        sys.exit(5)
    if adopt:
        adopt_into_ledger(ws_dir, [(t, u) for _, _, t, u in adopt])
        print(f"📥 已把 {len(adopt)} 条新收藏收进 书签.md 的收件箱。")
        items, _, _, errors = parse_ledger_full(md)
        if errors:
            raise RuntimeError(f"收进底账后出现认不出的行: {errors}")
        ledger_urls = collect_ledger_urls(items)
    return items, ledger_urls


def cmd_sync(ws_dir: str, auto_restart=False, filter_browsers=None, apply_prune=False, force_restore=False, adopt=False,
             drop_unlisted=False, profiles=None, all_profiles=False, force=False, move_mobile=False):
    if apply_prune and force_restore or adopt and drop_unlisted:
        print("❌ --prune 和 --restore、--adopt 和 --drop-unlisted 都只能选一个。")
        sys.exit(2)
    targets = resolve_targets(ws_dir, filter_specs(filter_browsers), profiles, all_profiles)
    if not targets:
        print("未匹配到需要同步的目标浏览器。")
        return
    opts = {"prune": apply_prune, "restore": force_restore, "adopt": adopt, "drop_unlisted": drop_unlisted, "force": force}
    dropped, skipped, state_updates, backup_dir = set(), {}, {}, None

    preflight(ws_dir, targets, opts, dropped, first=True)
    with BrowsersClosed(uniq_specs(targets), auto_restart) as closed:
        ready = []
        for t in targets:
            sp, prof, pkey = t
            if sp["id"] in closed.refused:
                skipped[pkey] = closed.refused[sp["id"]]
            elif sp["engine"] == "gecko" and firefox_import_pending(prof["path"]):
                skipped[pkey] = "上次写入的还没生效，先打开一次 Firefox 再同步"
            elif sp["engine"] == "gecko" and read_firefox_tree(prof["path"])["mobile"] and not move_mobile:
                skipped[pkey] = "这里有手机书签，同步会把它们挪进「其他书签/手机书签」；同意就加 --move-mobile"
            else:
                ready.append(t)
        if ready:
            # 浏览器关掉时可能又写了新东西，关好之后再查一遍，最后才动手
            items, ledger_urls = preflight(ws_dir, ready, opts, dropped, first=False)
            backup_dir, failed = backup_targets(ws_dir, ready, "sync")
            for sp, prof, pkey in ready:
                if pkey in failed:
                    skipped[pkey] = f"没备份成，不敢写: {failed[pkey]}"
                    continue
                try:
                    if sp["engine"] == "gecko":
                        tree = read_firefox_tree(prof["path"])
                        install_firefox_html(prof["path"], build_netscape_html(items, tree))
                    else:
                        bf = os.path.join(prof["path"], "Bookmarks")
                        payload = build_chrome_bookmarks_json(items, read_json(bf) if os.path.exists(bf) else None)
                        install_chromium_bookmarks(prof["path"], json.dumps(payload, ensure_ascii=False, indent=3))
                        show_chromium_bar(prof["path"])
                    state_updates[pkey] = list(ledger_urls)
                    print(f"  ✓ 已同步 {target_label(sp, prof)}")
                except Exception as e:
                    skipped[pkey] = str(e)
            if state_updates:
                save_sync_state(ws_dir, state_updates)
            cmd_build(ws_dir, open_browser=False)
    if backup_dir:
        print(f"💾 同步前的书签已备份: {os.path.basename(backup_dir)}（后悔就跑 restore）")
    report_skipped(skipped)


def show_chromium_bar(profile_path: str):
    """让书签栏常驻显示；本来就是就不碰这个文件。"""
    pf = os.path.join(profile_path, "Preferences")
    try:
        prefs = read_json(pf)
        bar = prefs.setdefault("bookmark_bar", {})
        if bar.get("show_on_all_tabs") is True:
            return
        bar["show_on_all_tabs"] = True
        atomic_write_text(pf, json.dumps(prefs, ensure_ascii=False, separators=(",", ":")))
    except (OSError, ValueError):
        pass


def cmd_slots(ws_dir: str):
    _, slots, _ = parse_ledger(os.path.join(ws_dir, "书签.md"))
    if not slots:
        print("当前没有待补齐的空版图卡槽。")
        return
    print(f"共 {len(slots)} 个待补版图卡槽：")
    for s in slots:
        print(f"  - [{s['folder_path']}] > {s['slot_name']}  (第 {s['line']} 行)")


def cmd_check(ws_dir: str):
    toolbar_items, _, _ = parse_ledger(os.path.join(ws_dir, "书签.md"))
    ledger_urls = collect_ledger_urls(toolbar_items)
    targets = [
        (u, info)
        for u, info in ledger_urls.items()
        if u.startswith(("http://", "https://"))
        and not u.startswith(("http://192.168.", "http://10.", "http://127.", "http://localhost"))
    ]

    def probe(item):
        url, (fp, title, *_) = item
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 Chrome/142.0"})
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                return (resp.status, url, fp, title, "")
        except urllib.error.HTTPError as e:
            return (e.code, url, fp, title, str(e.reason))
        except Exception as e:
            return (0, url, fp, title, str(e))

    print(f"正在并发巡检 {len(targets)} 条外网书签...")
    bad = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for code, url, fp, title, err in ex.map(probe, targets):
            if code == 0 or code >= 400:
                bad.append((code, fp, title, url, err))
    if not bad:
        print("✓ 全部外网书签响应正常。")
    else:
        for code, fp, title, url, err in bad:
            print(f"  - [HTTP {code if code else 'ERR'}] {fp} / {title} -> {url} ({err[:50]})")


def main():
    parser = argparse.ArgumentParser(description="跨浏览器可视化书签引擎", formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    parser.add_argument("cmd", choices=["inspect", "build", "sync", "diff", "prune", "backup", "backups", "restore", "snapshot", "slots", "check"], help="要执行的子命令")
    parser.add_argument("--dir", default=".", help="书签工作目录（存放 书签.md、backup/、预览.html）")
    parser.add_argument("--open", action="store_true", help="编译后打开 预览.html")
    parser.add_argument("--full-urls", action="store_true", help="inspect：报告里写完整网址和具体访问页面（先征得电脑主人同意）")
    parser.add_argument("--no-history", action="store_true", help="inspect：完全不看浏览历史，只看书签")
    parser.add_argument("--restart", action="store_true", help="自动温和关闭并重新拉起正在运行的浏览器")
    parser.add_argument("--prune", action="store_true", help="sync：浏览器里右键删掉的，底账和各端跟着删")
    parser.add_argument("--restore", action="store_true", help="sync：浏览器里误删的，按 书签.md 补回去（整体恢复备份请用 restore 命令）")
    parser.add_argument("--adopt", action="store_true", help="sync：把顶栏上底账没收的书签收进 书签.md 的收件箱")
    parser.add_argument("--drop-unlisted", action="store_true", help="sync：确认不要顶栏上底账没收的书签（备份里仍有）")
    parser.add_argument("--profiles", default=None, help="只管这几个资料，逗号分隔，如 chrome:Default,firefox:abc.default-release（选一次就记住）")
    parser.add_argument("--all-profiles", action="store_true", help="管全部资料（共用电脑上会把家人的也换成同一套）")
    parser.add_argument("--browsers", default=None, help="本次只处理哪些浏览器，逗号分隔，如 firefox,chrome,edge")
    parser.add_argument("--move-mobile", action="store_true", help="sync/restore：同意把 Firefox 的手机书签挪进「其他书签/手机书签」")
    parser.add_argument("--from", dest="from_backup", default=None, help="restore：备份文件夹名，默认最近一次同步前")
    parser.add_argument("--force", action="store_true", help="sync：底账为空或大幅变少时仍然同步")
    args = parser.parse_args()

    ws = os.path.abspath(args.dir)
    if args.cmd == "inspect":
        cmd_inspect(ws, full_urls=args.full_urls, no_history=args.no_history)
    elif args.cmd == "build":
        cmd_build(ws, open_browser=args.open)
    elif args.cmd == "sync":
        cmd_sync(
            ws, auto_restart=args.restart, filter_browsers=args.browsers, apply_prune=args.prune,
            force_restore=args.restore, adopt=args.adopt, drop_unlisted=args.drop_unlisted,
            profiles=args.profiles, all_profiles=args.all_profiles, force=args.force, move_mobile=args.move_mobile,
        )
    elif args.cmd == "diff":
        cmd_diff(ws)
    elif args.cmd == "prune":
        cmd_prune(ws)
    elif args.cmd == "backup":
        cmd_backup(ws)
    elif args.cmd == "backups":
        cmd_backups(ws)
    elif args.cmd == "restore":
        cmd_restore(ws, from_backup=args.from_backup, auto_restart=args.restart, filter_browsers=args.browsers, profiles=args.profiles, move_mobile=args.move_mobile)
    elif args.cmd == "snapshot":
        cmd_snapshot(ws)
    elif args.cmd == "slots":
        cmd_slots(ws)
    elif args.cmd == "check":
        cmd_check(ws)


if __name__ == "__main__":
    main()
