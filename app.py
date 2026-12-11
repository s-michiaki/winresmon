"""
WinResMon - Windows リソースモニター
  - CPU / メモリ / ネットワーク / ディスクI/O のリアルタイム表示
  - ディレクトリごとのストレージ容量スキャン（スナップショット保存・過去時点の表示・比較）
  - 通信：どのアプリがどこと通信しているか（接続一覧・記録・国別マップ。netmon.py）
  - ドライブ：SSD の残り寿命・SMART・健康状態、最適化（デフラグ / TRIM）の状況（diskhealth.py）

依存: psutil（必須）, pywebview（専用ウィンドウ表示。無ければブラウザで開く）
起動: python app.py            → 専用ウィンドウで開く
      python app.py --browser  → 既定のブラウザで開く
      python app.py --selftest → 動作確認だけして終了（終了コード 0 = 正常）
"""
import json
import os
import platform
import socket
import sys
import tempfile
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

APP_NAME = "WinResMon"
APP_VERSION = "1.0.0"
FROZEN = getattr(sys, "frozen", False)  # PyInstaller でビルドされた exe として動いているか

# 同梱ファイル（index.html / static）の場所：exe の場合は展開先、スクリプトの場合はこのフォルダ
RES_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
INDEX_HTML = RES_DIR / "index.html"
STATIC_DIR = RES_DIR / "static"
NETDATA_DIR = RES_DIR / "netdata"   # GeoIP データベース


def _agent_exe():
    """通信量・DNS 名を取る補助プログラム（ETW）。exe では同梱版、開発時は netagent/publish の出力を使う"""
    if os.environ.get("WINRESMON_NETAGENT"):
        return Path(os.environ["WINRESMON_NETAGENT"])
    for p in (RES_DIR / "netagent" / "WinResMonNetAgent.exe",
              Path(__file__).resolve().parent / "netagent" / "publish" / "WinResMonNetAgent.exe"):
        if p.is_file():
            return p
    return None


def _data_dir():
    """スナップショット等の保存先。インストール先（Program Files 等）は書き込めないため分ける"""
    if os.environ.get("WINRESMON_DATA"):
        return Path(os.environ["WINRESMON_DATA"])
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / APP_NAME
    if not FROZEN:
        return Path(__file__).resolve().parent
    return Path.home() / f".{APP_NAME.lower()}"


DATA_DIR = _data_dir()
SNAP_DIR = DATA_DIR / "snapshots"
SNAP_DIR.mkdir(parents=True, exist_ok=True)

# ウィンドウアプリ（--windowed）では標準出力が無いので、ログファイルへ振り向ける
if sys.stdout is None or sys.stderr is None:
    _log = open(DATA_DIR / "winresmon.log", "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or _log
    sys.stderr = sys.stderr or _log

try:
    import psutil
except ImportError:
    print("psutil が必要です: pip install psutil")
    sys.exit(1)

from gpu import GpuMonitor
import fileops
import netmon
import diskhealth
import secrets

# 画面（index.html）にだけ埋め込む合言葉。他のサイトから localhost へ勝手に
# 削除やスキャンを依頼されないよう、POST ではこれが一致しないと拒否する
API_TOKEN = secrets.token_urlsafe(24)

HOST = "127.0.0.1"
PORT = int(os.environ.get("WINRESMON_PORT", "8765"))

MAX_CHILDREN = 60  # 1ノードあたり保持する子要素の上限（残りは「その他」にまとめる）


# ---------------------------------------------------------------------------
# リアルタイム統計（1秒ごとにバックグラウンドで採取）
# ---------------------------------------------------------------------------
class StatsCollector:
    def __init__(self, interval=1.0):
        self.interval = interval
        self.lock = threading.Lock()
        self.latest = {}
        self._prev_net = psutil.net_io_counters(pernic=True)
        self._prev_disk = psutil.disk_io_counters()
        self._prev_t = time.time()
        psutil.cpu_percent(percpu=True)  # 初回呼び出しは0を返すため空打ち
        try:
            self.gpu = GpuMonitor()
        except Exception as e:
            print("GPU monitor disabled:", e)
            self.gpu = None
        self._pname = {}
        t = threading.Thread(target=self._loop, daemon=True)
        t.start()

    def _loop(self):
        while True:
            time.sleep(self.interval)
            try:
                self._sample()
            except Exception as e:  # 採取失敗でスレッドを止めない
                print("stats error:", e)

    def _sample(self):
        now = time.time()
        dt = max(now - self._prev_t, 1e-6)

        per_cpu = psutil.cpu_percent(percpu=True)
        freq = psutil.cpu_freq()
        vm = psutil.virtual_memory()
        sm = psutil.swap_memory()

        net = psutil.net_io_counters(pernic=True)
        nics = []
        tot_up = tot_down = 0.0
        stats = psutil.net_if_stats()
        for name, c in net.items():
            p = self._prev_net.get(name)
            if not p:
                continue
            up = max(c.bytes_sent - p.bytes_sent, 0) / dt
            down = max(c.bytes_recv - p.bytes_recv, 0) / dt
            st = stats.get(name)
            if st and not st.isup:
                continue
            if "loopback" in name.lower():
                continue
            nics.append({"name": name, "up": up, "down": down})
            tot_up += up
            tot_down += down
        self._prev_net = net

        disk_io = psutil.disk_io_counters()
        read_bps = write_bps = 0.0
        if disk_io and self._prev_disk:
            read_bps = max(disk_io.read_bytes - self._prev_disk.read_bytes, 0) / dt
            write_bps = max(disk_io.write_bytes - self._prev_disk.write_bytes, 0) / dt
        self._prev_disk = disk_io
        self._prev_t = now

        # 上位プロセス（CPU / メモリ）
        procs = []
        for p in psutil.process_iter(["pid", "name", "cpu_percent", "memory_info"]):
            try:
                info = p.info
                procs.append({
                    "pid": info["pid"],
                    "name": info["name"] or "?",
                    "cpu": (info["cpu_percent"] or 0.0) / max(psutil.cpu_count() or 1, 1),
                    "mem": info["memory_info"].rss if info["memory_info"] else 0,
                })
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        top_cpu = sorted(procs, key=lambda x: x["cpu"], reverse=True)[:8]
        top_mem = sorted(procs, key=lambda x: x["mem"], reverse=True)[:8]

        # GPU
        names = {p["pid"]: p["name"] for p in procs}
        gpus, gpu_procs = [], []
        if self.gpu:
            try:
                gpus, gpu_procs = self.gpu.sample(lambda pid: names.get(pid, str(pid)))
            except Exception as e:
                print("gpu sample error:", e)

        data = {
            "time": now,
            "cpu": {
                "total": sum(per_cpu) / len(per_cpu) if per_cpu else 0,
                "per_core": per_cpu,
                "freq_mhz": freq.current if freq else None,
            },
            "memory": {
                "total": vm.total, "used": vm.used, "available": vm.available,
                "percent": vm.percent,
                "swap_total": sm.total, "swap_used": sm.used, "swap_percent": sm.percent,
            },
            "network": {"up": tot_up, "down": tot_down, "nics": nics},
            "disk_io": {"read": read_bps, "write": write_bps},
            "top_cpu": top_cpu,
            "top_mem": top_mem,
            "gpus": gpus,
            "gpu_procs": gpu_procs,
            "proc_count": len(procs),
        }
        with self.lock:
            self.latest = data

    def get(self):
        with self.lock:
            return dict(self.latest)


def is_admin():
    """Windows: 管理者権限で動いているか。Windows 以外は root かどうか"""
    if sys.platform == "win32":
        try:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    return hasattr(os, "geteuid") and os.geteuid() == 0


def relaunch_elevated():
    """UAC の確認を出して、管理者権限で自分自身を起動し直す。成功したら True"""
    if sys.platform != "win32":
        return False
    import ctypes
    import subprocess
    args = [a for a in sys.argv[1:] if a != "--elevate"]
    if FROZEN:
        exe, params = sys.executable, subprocess.list2cmdline(args)
    else:
        exe, params = sys.executable, subprocess.list2cmdline([os.path.abspath(__file__)] + args)
    # 戻り値が 32 より大きければ起動成功（UAC でキャンセルされると 5 などが返る）
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
    return rc > 32


def system_info():
    boot = datetime.fromtimestamp(psutil.boot_time())
    return {
        "hostname": platform.node(),
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        "cores_logical": psutil.cpu_count(),
        "cores_physical": psutil.cpu_count(logical=False),
        "boot_time": boot.strftime("%Y-%m-%d %H:%M:%S"),
        "platform": sys.platform,
        "app_version": APP_VERSION,
        "is_admin": is_admin(),
        "can_elevate": sys.platform == "win32" and not is_admin(),
        "data_dir": str(DATA_DIR),
    }


def list_drives():
    drives = []
    for p in psutil.disk_partitions(all=False):
        if "cdrom" in p.opts or not p.fstype:
            continue
        try:
            u = psutil.disk_usage(p.mountpoint)
        except (PermissionError, OSError):
            continue
        drives.append({
            "mount": p.mountpoint, "fstype": p.fstype,
            "total": u.total, "used": u.used, "free": u.free, "percent": u.percent,
        })
    return drives


# ---------------------------------------------------------------------------
# ディレクトリ容量スキャン
# ---------------------------------------------------------------------------
def _is_link(entry):
    try:
        if entry.is_symlink():
            return True
        # Windows のジャンクション（例: C:\Documents and Settings）を辿らない
        if hasattr(os.path, "isjunction") and os.path.isjunction(entry.path):
            return True
    except OSError:
        return True
    return False


class Scanner:
    def __init__(self):
        self.lock = threading.Lock()
        self.state = {"running": False}
        self._cancel = False

    def status(self):
        with self.lock:
            return dict(self.state)

    def cancel(self):
        self._cancel = True

    def start(self, root, depth, note=""):
        with self.lock:
            if self.state.get("running"):
                return False, "スキャン実行中です"
            if not os.path.isdir(root):
                return False, f"フォルダが見つかりません: {root}"
            self._cancel = False
            self.state = {
                "running": True, "root": root, "files": 0, "dirs": 0,
                "bytes": 0, "errors": 0, "current": root, "started": time.time(),
            }
        threading.Thread(target=self._run, args=(root, depth, note), daemon=True).start()
        return True, "started"

    def _walk(self, path, level, max_depth):
        """path 以下の合計サイズを返し、max_depth までのツリーを構築する"""
        node = {"name": os.path.basename(path.rstrip("\\/")) or path, "path": path,
                "size": 0, "files": 0, "children": []}
        file_bytes = 0
        file_count = 0
        try:
            with os.scandir(path) as it:
                entries = list(it)
        except (PermissionError, FileNotFoundError, OSError):
            with self.lock:
                self.state["errors"] += 1
            node["denied"] = True
            return node

        with self.lock:
            self.state["current"] = path
            self.state["dirs"] += 1

        for e in entries:
            if self._cancel:
                break
            try:
                if _is_link(e):
                    continue
                if e.is_dir(follow_symlinks=False):
                    child = self._walk(e.path, level + 1, max_depth)
                    node["size"] += child["size"]
                    node["files"] += child["files"]
                    if level < max_depth:
                        node["children"].append(child)
                else:
                    sz = e.stat(follow_symlinks=False).st_size
                    file_bytes += sz
                    file_count += 1
            except (PermissionError, FileNotFoundError, OSError):
                with self.lock:
                    self.state["errors"] += 1

        node["size"] += file_bytes
        node["files"] += file_count
        with self.lock:
            self.state["files"] += file_count
            self.state["bytes"] += file_bytes

        if level < max_depth:
            if file_bytes > 0:
                node["children"].append({"name": "(このフォルダ直下のファイル)", "path": path,
                                         "size": file_bytes, "files": file_count, "is_files": True})
            node["children"].sort(key=lambda c: c["size"], reverse=True)
            if len(node["children"]) > MAX_CHILDREN:
                rest = node["children"][MAX_CHILDREN:]
                node["children"] = node["children"][:MAX_CHILDREN]
                node["children"].append({"name": f"(その他 {len(rest)} 件)", "path": path,
                                         "size": sum(c["size"] for c in rest),
                                         "files": sum(c["files"] for c in rest), "is_other": True})
        if not node["children"]:
            node.pop("children")
        return node

    def _run(self, root, depth, note):
        t0 = time.time()
        try:
            tree = self._walk(root, 0, depth)
            cancelled = self._cancel
            ts = datetime.now()
            snap_id = ts.strftime("%Y%m%d_%H%M%S")
            disk = None
            try:
                u = psutil.disk_usage(root)
                disk = {"total": u.total, "used": u.used, "free": u.free}
            except OSError:
                pass
            snap = {
                "id": snap_id, "root": root, "depth": depth, "note": note,
                "created": ts.strftime("%Y-%m-%d %H:%M:%S"),
                "duration_sec": round(time.time() - t0, 1),
                "cancelled": cancelled, "disk": disk,
                "errors": self.state["errors"], "tree": tree,
            }
            (SNAP_DIR / f"{snap_id}.json").write_text(
                json.dumps(snap, ensure_ascii=False), encoding="utf-8")
            with self.lock:
                self.state.update({"running": False, "done": True, "snapshot": snap_id,
                                   "cancelled": cancelled})
        except Exception as ex:
            with self.lock:
                self.state.update({"running": False, "error": str(ex)})


def list_snapshots():
    out = []
    for f in sorted(SNAP_DIR.glob("*.json"), reverse=True):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            out.append({"id": d["id"], "root": d["root"], "created": d["created"],
                        "size": d["tree"]["size"], "files": d["tree"]["files"],
                        "note": d.get("note", ""), "cancelled": d.get("cancelled", False),
                        "depth": d.get("depth")})
        except Exception:
            continue
    return out


def load_snapshot(snap_id):
    safe = "".join(ch for ch in snap_id if ch.isalnum() or ch == "_")
    f = SNAP_DIR / f"{safe}.json"
    if not f.exists():
        return None
    return json.loads(f.read_text(encoding="utf-8"))


def delete_snapshot(snap_id):
    safe = "".join(ch for ch in snap_id if ch.isalnum() or ch == "_")
    f = SNAP_DIR / f"{safe}.json"
    if f.exists():
        f.unlink()
        return True
    return False


# ---------------------------------------------------------------------------
# HTTP サーバー
# ---------------------------------------------------------------------------
collector = None
scanner = Scanner()
net = None  # netmon.NetMonitor
diskmon = None  # diskhealth.DriveHealth


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # アクセスログは出さない

    def _host_ok(self):
        """DNS リバインディング対策：Host ヘッダーが自分自身の場合だけ応答する"""
        port = self.server.server_address[1]
        return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def _token_ok(self):
        return secrets.compare_digest(self.headers.get("X-WRM-Token", ""), API_TOKEN)

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        p = u.path
        if not self._host_ok():
            return self._json({"error": "forbidden"}, 403)
        if p in ("/", "/index.html"):
            body = INDEX_HTML.read_bytes().replace(b"__WRM_TOKEN__", API_TOKEN.encode())
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif p.startswith("/static/"):
            name = os.path.basename(p)  # サブパスは許可しない
            f = STATIC_DIR / name
            if not f.is_file():
                return self._json({"error": "not found"}, 404)
            body = f.read_bytes()
            ctype = {".js": "application/javascript", ".css": "text/css", ".json": "application/json"}.get(f.suffix, "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(body)
        elif p == "/api/stats":
            self._json(collector.get())
        elif p == "/api/system":
            self._json(system_info())
        elif p == "/api/drives":
            self._json(list_drives())
        elif p == "/api/scan/status":
            self._json(scanner.status())
        elif p == "/api/snapshots":
            self._json(list_snapshots())
        elif p == "/api/snapshot":
            d = load_snapshot(q.get("id", [""])[0])
            self._json(d if d else {"error": "not found"}, 200 if d else 404)
        elif p == "/api/diskhealth":
            # シリアル番号などを含むので、画面に埋め込んだ合言葉がある場合だけ返す
            if not self._token_ok():
                return self._json({"error": "forbidden"}, 403)
            d = dict(diskmon.get(refresh=q.get("refresh", ["0"])[0] == "1"))
            d["analysis"] = diskmon.analysis_status()
            self._json(d)
        elif p.startswith("/api/net"):
            # 通信先はプライバシーに関わるので、画面に埋め込んだ合言葉がある場合だけ返す
            if not self._token_ok():
                return self._json({"error": "forbidden"}, 403)
            if p == "/api/net":
                self._json(net.snapshot())
            elif p == "/api/net/countries":
                self._json(net.countries(q.get("metric", ["bytes"])[0], q.get("local", ["0"])[0] == "1"))
            elif p == "/api/net/country":
                self._json(net.country_ips(q.get("iso", [""])[0]))
            elif p == "/api/net/targets":
                self._json(net.target_candidates())
            else:
                self._json({"error": "not found"}, 404)
        elif p == "/api/files":
            if not self._token_ok():
                return self._json({"error": "forbidden"}, 403)
            path = q.get("path", [""])[0]
            if not os.path.isdir(path):
                return self._json({"error": f"フォルダが見つかりません: {path}"}, 404)
            try:
                self._json(fileops.list_files(path))
            except OSError as e:
                self._json({"error": f"読み取れませんでした: {e}"}, 400)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        if not (self._host_ok() and self._token_ok()):
            return self._json({"error": "forbidden"}, 403)
        length = int(self.headers.get("Content-Length", 0) or 0)
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            data = {}
        if u.path == "/api/scan":
            root = data.get("path", "").strip()
            depth = max(1, min(int(data.get("depth", 4)), 8))
            ok, msg = scanner.start(root, depth, data.get("note", ""))
            self._json({"ok": ok, "message": msg}, 200 if ok else 400)
        elif u.path == "/api/scan/cancel":
            scanner.cancel()
            self._json({"ok": True})
        elif u.path == "/api/elevate":
            ok = relaunch_elevated()
            self._json({"ok": ok, "message": "" if ok else "管理者として起動できませんでした（キャンセルされたか、権限がありません）"})
            if ok:
                # 新しいウィンドウが立ち上がるので、こちらは少し待って終了
                threading.Timer(0.8, lambda: os._exit(0)).start()
        elif u.path == "/api/delete":
            paths = [x for x in data.get("paths", []) if isinstance(x, str)]
            mode = "permanent" if data.get("mode") == "permanent" else "recycle"
            keep = [str(DATA_DIR), str(RES_DIR)] if FROZEN else [str(DATA_DIR)]
            res = fileops.delete_paths(paths, mode, extra_keep=keep)
            self._json({"ok": all(r["ok"] for r in res), "mode": mode, "results": res})
        elif u.path == "/api/reveal":
            path = data.get("path", "")
            ok = os.path.lexists(path) and fileops.reveal(path)
            self._json({"ok": bool(ok)})
        elif u.path == "/api/snapshot/delete":
            self._json({"ok": delete_snapshot(data.get("id", ""))})
        elif u.path == "/api/diskhealth/analyze":
            try:
                self._json({"ok": True, "status": diskmon.analyze(data.get("letter", ""))})
            except (ValueError, PermissionError) as e:
                self._json({"ok": False, "message": str(e)}, 400)
        elif u.path == "/api/diskhealth/optimizer":
            # Windows の「ドライブの最適化」を開く（実行はユーザーがそこで行う）
            try:
                import subprocess
                subprocess.Popen(["dfrgui.exe"])
                self._json({"ok": True})
            except OSError as e:
                self._json({"ok": False, "message": str(e)}, 400)
        elif u.path == "/api/net/options":
            if "reverse" in data:
                net.reverse_enabled = bool(data.get("reverse"))
            if "geoip_auto" in data:
                net.set_geoip_auto(data.get("geoip_auto"))
            self._json({"ok": True, "settings": net.settings})
        elif u.path == "/api/net/targets":
            self._json({"ok": True, "settings": net.save_settings(data.get("record_all", True), data.get("targets", []))})
        elif u.path == "/api/net/record/start":
            ok, msg = net.record_start(data.get("record_all"), data.get("targets"))
            self._json({"ok": ok, "message": msg, "status": net.recorder.status()}, 200 if ok else 400)
        elif u.path == "/api/net/record/stop":
            self._json({"ok": True, "status": net.record_stop()})
        elif u.path == "/api/net/record/save":
            try:
                path, n = net.record_save(data.get("format", "csv"))
                self._json({"ok": True, "path": path, "count": n})
            except OSError as e:
                self._json({"ok": False, "message": f"保存できませんでした: {e}"}, 400)
        elif u.path == "/api/net/countries/reset":
            net.stats.reset()
            self._json({"ok": True})
        elif u.path == "/api/net/geoip/update":
            try:
                self._json({"ok": True, "message": net.geo.update()})
            except Exception as e:
                self._json({"ok": False, "message": str(e)}, 400)
        else:
            self._json({"error": "not found"}, 404)


def _make_server():
    """既定ポートが使用中（多重起動など）なら空いているポートを自動で使う"""
    try:
        return ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError:
        return ThreadingHTTPServer((HOST, 0), Handler)


def selftest():
    """インストーラー作成時の自動確認用。統計採取・スキャン・HTTP応答を一通り試す"""
    import urllib.request
    import urllib.parse
    import urllib.error
    global collector, net, diskmon
    result = {"ok": False, "steps": []}
    try:
        collector = StatsCollector(0.5)
        server = _make_server()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://{HOST}:{server.server_address[1]}"
        time.sleep(2)

        def get(path):
            with urllib.request.urlopen(base + path, timeout=10) as r:
                return r.status, r.read()

        st, body = get("/api/stats")
        stats = json.loads(body)
        assert st == 200 and "cpu" in stats and "memory" in stats, "stats"
        result["steps"].append(f"stats ok cpu={stats['cpu']['total']:.1f}% mem={stats['memory']['percent']}%")

        gstats = stats.get("gpus", [])
        result["steps"].append(f"gpu ok: {len(gstats)} adapter(s) {[g['name'] for g in gstats]}")
        result["gpu_debug"] = GpuMonitor().debug()

        st, body = get("/")
        assert st == 200 and b"WinResMon" in body, "index"
        st, body = get("/static/echarts.min.js")
        assert st == 200 and len(body) > 100000, "echarts"
        result["steps"].append("index/static ok")

        drives = json.loads(get("/api/drives")[1])
        assert drives, "drives"
        result["steps"].append(f"drives ok {[d['mount'] for d in drives]}")

        tmp = Path(tempfile.mkdtemp(prefix="wrm_selftest_"))
        (tmp / "a").mkdir()
        (tmp / "a" / "f.bin").write_bytes(b"x" * 5000)
        (tmp / "g.txt").write_bytes(b"y" * 1000)
        ok, msg = scanner.start(str(tmp), 3, "selftest")
        assert ok, msg
        for _ in range(100):
            if not scanner.status().get("running"):
                break
            time.sleep(0.1)
        s = scanner.status()
        snap = load_snapshot(s["snapshot"])
        assert snap["tree"]["size"] == 6000, f"scan size {snap['tree']['size']}"
        delete_snapshot(s["snapshot"])
        result["steps"].append("scan ok")

        # --- 削除まわり ---
        def post(path, body, token=True, host=None):
            req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
            if token:
                req.add_header("X-WRM-Token", API_TOKEN)
            if host:
                req.add_header("Host", host)
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, {}

        victim = tmp / "a" / "f.bin"
        st, _ = post("/api/delete", {"paths": [str(victim)], "mode": "permanent"}, token=False)
        assert st == 403 and victim.exists(), "delete without token must be refused"
        st, _ = post("/api/delete", {"paths": [str(victim)], "mode": "permanent"}, host="evil.example:80")
        assert st == 403 and victim.exists(), "delete with foreign Host must be refused"
        result["steps"].append("forged requests refused")

        req = urllib.request.Request(base + "/api/files?path=" + urllib.parse.quote(str(tmp / "a")),
                                     headers={"X-WRM-Token": API_TOKEN})
        with urllib.request.urlopen(req, timeout=10) as r:
            fl = json.loads(r.read())
        assert fl["total"] == 1 and fl["files"][0]["size"] == 5000, f"files {fl}"
        result["steps"].append("file list ok")

        st, r = post("/api/delete", {"paths": [str(victim)], "mode": "permanent"})
        assert st == 200 and r["ok"] and not victim.exists(), f"permanent delete {r}"
        sub = tmp / "trashme"
        sub.mkdir()
        (sub / "x.txt").write_text("x")
        st, r = post("/api/delete", {"paths": [str(sub)], "mode": "recycle"})
        assert st == 200 and r["ok"] and not sub.exists(), f"recycle {r}"
        result["steps"].append("delete ok (permanent + recycle)")

        must_refuse = [os.path.abspath(os.sep), str(Path.home()), str(Path.home().parent), str(DATA_DIR)]
        if sys.platform == "win32":
            must_refuse += [os.environ.get("SystemRoot", r"C:\Windows"),
                            os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32"),
                            os.environ.get("ProgramFiles", r"C:\Program Files"),
                            os.environ.get("LOCALAPPDATA", ""), os.environ.get("APPDATA", "")]
        else:
            must_refuse += ["/usr", "/etc/hosts"]
        for pth in must_refuse:
            if pth and os.path.lexists(pth):
                ok, why = fileops.check_deletable(pth, extra_keep=[str(DATA_DIR)])
                assert not ok, f"protected path was deletable: {pth}"
        okp, why = fileops.check_deletable(str(tmp / "a"))
        assert okp, f"normal folder should be deletable: {why}"
        result["steps"].append(f"protection ok ({len(must_refuse)} paths)")

        # --- 通信タブ ---
        admin = is_admin()
        net = netmon.NetMonitor(DATA_DIR, NETDATA_DIR, agent_exe=_agent_exe(), admin=admin, interval=0.5)

        def gett(path):
            req = urllib.request.Request(base + path, headers={"X-WRM-Token": API_TOKEN})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())

        try:
            urllib.request.urlopen(base + "/api/net", timeout=10)
            raise AssertionError("/api/net without token must be refused")
        except urllib.error.HTTPError as e:
            assert e.code == 403, f"/api/net without token: {e.code}"

        def make_traffic():
            for url in ("https://www.example.org/", "https://github.com/"):
                try:
                    urllib.request.urlopen(url, timeout=15).read()
                except Exception as e:
                    result["steps"].append(f"(fetch {url} failed: {e})")

        me = psutil.Process().name()
        hold = socket.create_connection(("www.example.org", 443), timeout=15)  # 接続を 1 本開いたままにする
        try:
            if admin:
                assert net.agent.ready.wait(20), "agent did not become ready"
                st_a = net.agent.state
                assert st_a["traffic"] and st_a["dns"], f"agent state {st_a}"
                result["steps"].append(f"net agent ready {st_a}")

            # 記録：自分のプロセスだけを対象にする
            st, r = post("/api/net/record/start", {"record_all": False, "targets": [me]})
            assert st == 200 and r["ok"], f"record start {r}"
            time.sleep(1.2)
            make_traffic()
            time.sleep(2.0)
            snap = gett("/api/net")
            mine = [x for x in snap["rows"] if x["pid"] == os.getpid() and x["proto"] == "TCP" and x["raddr"]]
            assert mine, "own TCP connection not found in /api/net"
            result["steps"].append(f"net table ok rows={len(snap['rows'])} procs={len(snap['procs'])} mine={len(mine)}")

            if admin:
                got = 0
                for _ in range(20):
                    snap = gett("/api/net")
                    got = sum(p["sent"] + p["recv"] for p in snap["procs"] if p["pid"] == os.getpid())
                    if got > 0:
                        break
                    make_traffic()
                    time.sleep(0.5)
                assert got > 0, "ETW traffic for own process not seen"
                for _ in range(20):
                    if net.agent.dns:
                        break
                    time.sleep(0.5)
                assert net.agent.dns, "no DNS names from ETW"
                hosts = sorted({x["host"] for x in snap["rows"] if x["host"]})[:4]
                result["steps"].append(f"net etw ok own_bytes={got} dns={len(net.agent.dns)} hosts={hosts}")
            else:
                result["steps"].append("net etw skipped (not admin)")

            # 自動保存：記録中に途中経過が書かれ、停止時にも書かれる
            ap = net.autosave()
            assert ap and Path(ap).is_file() and Path(ap).parent.name == "autosave", f"autosave {ap}"
            st, r = post("/api/net/record/stop", {})
            assert st == 200 and r["status"]["count"] > 0, f"record stop {r}"
            assert r["status"]["autosaved"] and Path(r["status"]["autosave_path"]).is_file(), f"autosave on stop {r}"
            auto_path = Path(r["status"]["autosave_path"])
            st, rc = post("/api/net/record/save", {"format": "csv"})
            st2, rj = post("/api/net/record/save", {"format": "json"})
            assert rc["ok"] and rj["ok"], f"record save {rc} {rj}"
            csv_text = Path(rc["path"]).read_text(encoding="utf-8-sig")
            assert csv_text.startswith("プロセス名,") and me in csv_text, "csv content"
            assert csv_text.splitlines()[0].endswith(",サービス"), "csv services column"
            assert not auto_path.exists(), "autosave file should be removed after manual save"
            doc = json.loads(Path(rj["path"]).read_text(encoding="utf-8"))
            assert doc["targets"] == [me.lower()] and doc["destinations"], "json content"
            assert all(d["process"].lower() == me.lower() for d in doc["destinations"]), "target filter"
            assert all("services" in d for d in doc["destinations"]), "json services"
            result["steps"].append(f"net record ok ({rc['count']} destinations, autosave ok)")

            # 対象外のプロセスだけを選んだ場合は何も記録されない
            post("/api/net/record/start", {"record_all": False, "targets": ["no-such-process.exe"]})
            make_traffic()
            time.sleep(1.5)
            st, r = post("/api/net/record/stop", {})
            assert r["status"]["count"] == 0, f"non-target recorded {r}"
            post("/api/net/targets", {"record_all": True, "targets": []})
            result["steps"].append("net record target filter ok")
        finally:
            hold.close()

        iso_us, iso_lan = net.geo.lookup("8.8.8.8")[0], net.geo.lookup("192.168.0.1")[0]
        assert iso_us == "US" and iso_lan == "LAN", f"geoip {iso_us} {iso_lan} {net.geo.error}"
        world = json.loads(get("/static/world.json")[1])
        assert len(world["features"]) > 150, "world.json"
        c = gett("/api/net/countries?metric=connections")
        assert c["rows"] and c["top"], f"countries {c}"
        ips = gett("/api/net/country?iso=" + c["top"]["iso"])
        assert ips, "country ips"
        tg = gett("/api/net/targets")
        assert any(i["name"].lower() == me.lower() for i in tg["items"]), "targets list"

        # サービス名：svchost.exe の PID にサービスが付く
        net.services.refresh()
        assert net.services.error is None, f"services {net.services.error}"
        svc_pids = [p.pid for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() == "svchost.exe"]
        named = [pid for pid in svc_pids if net.services.get(pid)]
        assert named, f"no services for svchost pids {svc_pids[:5]}"
        snap = gett("/api/net")
        assert all("svc" in x for x in snap["rows"]) and all("svc" in x for x in snap["procs"]), "svc field"
        shown = sorted({n for x in snap["procs"] for n, _ in x["svc"]})[:6]
        result["steps"].append(f"net services ok svchost={len(named)}/{len(svc_pids)} shown={shown}")

        # GeoIP 自動更新の設定（既定はオフ。ここでは設定の保存だけ確認し、ダウンロードはしない）
        assert net.settings["geoip_auto"] is False, "geoip_auto default must be off"
        old_try = net.settings["geoip_last_try"]
        net.settings["geoip_last_try"] = time.time()  # 直近に試したことにして実際の更新を抑止
        st, r = post("/api/net/options", {"geoip_auto": True})
        assert r["settings"]["geoip_auto"] is True and net.reverse_enabled is False, f"options {r}"
        assert json.loads(net.settings_path.read_text(encoding="utf-8"))["geoip_auto"] is True, "settings file"
        post("/api/net/options", {"geoip_auto": False})
        net.settings["geoip_last_try"] = old_try
        c2 = gett("/api/net/countries")
        assert c2["db"]["auto"] is False and c2["db"]["age_days"] is not None, f"db info {c2['db']}"
        result["steps"].append(f"net geoip auto setting ok (db age {c2['db']['age_days']} days)")
        result["steps"].append(f"net geo ok db={c['db']['build']} top={c['top']['iso']}/{c['top']['name']} countries={len(c['rows'])}")
        net.close()

        # --- ドライブ ---
        diskmon = diskhealth.DriveHealth(admin)
        try:
            urllib.request.urlopen(base + "/api/diskhealth", timeout=10)
            raise AssertionError("/api/diskhealth without token must be refused")
        except urllib.error.HTTPError as e:
            assert e.code == 403, f"/api/diskhealth without token: {e.code}"
        dv = gett("/api/diskhealth?refresh=1")
        assert dv["disks"], f"no disks {dv['errors']}"
        assert any(v["letter"] == "C" for v in dv["volumes"]), f"no C: volume {dv['volumes']}"
        for d in dv["disks"]:
            result["steps"].append(
                f"drive {d['number']}: {d['name']} {d['media']}/{d['bus']} {d['size'] // 10**9}GB health={d['health_text']} "
                f"verdict={d['verdict']} life={d['life_left']} temp={d['temperature']} poh={d['power_on_hours']} "
                f"rel={'yes' if d['reliability'] else 'no'} smart={(d['smart'] or {}).get('kind')} smart_err={d['smart_error']}")
        assert any(d["health_text"] != "不明" and not d["bus"].startswith("不明") for d in dv["disks"]), "disk enums not parsed"
        cvol = next(v for v in dv["volumes"] if v["letter"] == "C")
        result["steps"].append(f"drives ok volumes={[v['letter'] for v in dv['volumes']]} trim={dv['trim']} "
                               f"task={dv['task']} lastopt(C)={cvol['last_optimized']} errors={dv['errors']}")
        assert dv["task"] is not None, "ScheduledDefrag task not found"
        if admin:
            st, r = post("/api/diskhealth/analyze", {"letter": "C"})
            assert st == 200 and r["ok"], f"analyze start {r}"
            t0 = time.time()
            while time.time() - t0 < 900:
                a = gett("/api/diskhealth")["analysis"].get("C", {})
                if a.get("state") != "running":
                    break
                time.sleep(3)
            assert a.get("state") == "done", f"analyze C: {a}"
            ra = a["result"]
            result["steps"].append(f"defrag analysis C: total={ra['TotalPercentFragmentation']}% "
                                   f"file={ra['FilePercentFragmentation']}% recommended={ra['DefragRecommended']} "
                                   f"({time.time() - t0:.0f}s)")
        import shutil as _sh
        _sh.rmtree(tmp, ignore_errors=True)
        result["ok"] = True
    except Exception as e:
        import traceback
        result["error"] = f"{e}\n{traceback.format_exc()}"
    out = os.environ.get("WINRESMON_SELFTEST_OUT")
    if out:
        Path(out).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


def main():
    global collector, net, diskmon
    if "--selftest" in sys.argv:
        sys.exit(selftest())

    # スタートメニュー「管理者として起動」から呼ばれたとき
    if "--elevate" in sys.argv and not is_admin():
        if relaunch_elevated():
            return
        print("管理者として起動できなかったため、通常権限で起動します")

    collector = StatsCollector(1.0)
    net = netmon.NetMonitor(DATA_DIR, NETDATA_DIR, agent_exe=_agent_exe(), admin=is_admin())
    diskmon = diskhealth.DriveHealth(is_admin())
    server = _make_server()
    url = f"http://{HOST}:{server.server_address[1]}/"
    print(f"{APP_NAME} {APP_VERSION} 起動: {url}  データ: {DATA_DIR}")

    use_window = "--browser" not in sys.argv and "--no-browser" not in sys.argv
    webview = None
    if use_window:
        try:
            import webview  # pywebview
        except Exception as e:
            print("pywebview が使えないためブラウザで開きます:", e)

    if webview:
        # サーバーは裏で動かし、ウィンドウを閉じたらアプリ終了
        threading.Thread(target=server.serve_forever, daemon=True).start()
        webview.create_window(f"{APP_NAME} - リソースモニター", url,
                              width=1400, height=900, min_size=(900, 600))
        try:
            webview.start()
        finally:
            net.shutdown()  # 記録中なら自動保存してから終了
        return

    if "--no-browser" not in sys.argv:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("終了します")
    finally:
        net.shutdown()


if __name__ == "__main__":
    main()
