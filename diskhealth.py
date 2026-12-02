"""
WinResMon「ドライブ」タブ：ドライブの健康状態と最適化（デフラグ / TRIM）の状況

  - 物理ディスク一覧・種類（SSD/HDD）・接続方式・健康状態 … Windows のストレージ管理（CIM, MSFT_PhysicalDisk）
  - 信頼性カウンター（摩耗・温度・使用時間・エラー）       … MSFT_StorageReliabilityCounter（管理者）
  - NVMe SSD の SMART / Health ログ                      … IOCTL_STORAGE_QUERY_PROPERTY（管理者）
  - SATA SSD / HDD の SMART 属性                         … SMART_RCV_DRIVE_DATA（管理者）
  - ボリューム・TRIM 設定・最適化の履歴とスケジュール      … CIM / レジストリ / イベントログ / タスク スケジューラ
  - 断片化の分析（ボタンで実行）                          … Win32_Volume.DefragAnalysis（管理者）

読み取りだけで、ドライブへの書き込みや最適化の実行はしない。
"""
import ctypes
import json
import re
import struct
import subprocess
import sys
import threading
import time

IS_WIN = sys.platform == "win32"
CREATE_NO_WINDOW = 0x08000000

MEDIA_TYPES = {3: "HDD", 4: "SSD", 5: "SCM"}
BUS_TYPES = {1: "SCSI", 2: "ATAPI", 3: "ATA", 4: "IEEE 1394", 5: "SSA", 6: "Fibre Channel", 7: "USB", 8: "RAID",
             9: "iSCSI", 10: "SAS", 11: "SATA", 12: "SD", 13: "MMC", 14: "仮想", 15: "仮想ファイル",
             16: "記憶域スペース", 17: "NVMe", 18: "SCM", 19: "UFS"}
HEALTH = {0: "良好", 1: "警告", 2: "異常", 5: "不明"}

# PowerShell は環境によって列挙値を数値ではなく名前（"SSD"・"NVMe"・"Healthy" など）で返すので、数値に揃える
_MEDIA_BY_NAME = {"unspecified": 0, "hdd": 3, "ssd": 4, "scm": 5}
_BUS_BY_NAME = {"unknown": 0, "scsi": 1, "atapi": 2, "ata": 3, "1394": 4, "ieee 1394": 4, "ssa": 5, "fibre channel": 6,
                "usb": 7, "raid": 8, "iscsi": 9, "sas": 10, "sata": 11, "sd": 12, "mmc": 13, "virtual": 14,
                "file backed virtual": 15, "filebackedvirtual": 15, "storage spaces": 16, "spaces": 16, "nvme": 17,
                "scm": 18, "ufs": 19}
_HEALTH_BY_NAME = {"healthy": 0, "warning": 1, "unhealthy": 2, "unknown": 5}


def _enum(v, by_name):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str):
        t = v.strip()
        if t.isdigit():
            return int(t)
        return by_name.get(t.lower())
    return None


# ---------------------------------------------------------------------------
# PowerShell（CIM・イベントログ・タスク）
# ---------------------------------------------------------------------------
_PS_COLLECT = r"""
$ErrorActionPreference = 'SilentlyContinue'
$out = [ordered]@{ disks = New-Object System.Collections.ArrayList; volumes = New-Object System.Collections.ArrayList;
                   events = New-Object System.Collections.ArrayList; task = $null; errors = New-Object System.Collections.ArrayList }

$parts = @(Get-Partition | Where-Object { $_.DriveLetter })
foreach ($d in @(Get-CimInstance -Namespace root/Microsoft/Windows/Storage -ClassName MSFT_PhysicalDisk)) {
  $rel = $null
  try {
    $rc = Get-CimAssociatedInstance -InputObject $d -ResultClassName MSFT_StorageReliabilityCounter -ErrorAction Stop
    if ($rc) {
      $rel = [ordered]@{ Wear = $rc.Wear; Temperature = $rc.Temperature; TemperatureMax = $rc.TemperatureMax;
        PowerOnHours = $rc.PowerOnHours; ReadErrorsTotal = $rc.ReadErrorsTotal; WriteErrorsTotal = $rc.WriteErrorsTotal;
        ReadErrorsUncorrected = $rc.ReadErrorsUncorrected; WriteErrorsUncorrected = $rc.WriteErrorsUncorrected;
        StartStopCycleCount = $rc.StartStopCycleCount; LoadUnloadCycleCount = $rc.LoadUnloadCycleCount }
    }
  } catch { [void]$out.errors.Add("reliability $($d.DeviceId): $($_.Exception.Message)") }
  $letters = @($parts | Where-Object { "$($_.DiskNumber)" -eq "$($d.DeviceId)" } | ForEach-Object { "$($_.DriveLetter)" })
  [void]$out.disks.Add([ordered]@{ DeviceId = "$($d.DeviceId)"; FriendlyName = $d.FriendlyName; Model = $d.Model;
    SerialNumber = "$($d.SerialNumber)".Trim(); FirmwareVersion = $d.FirmwareVersion; MediaType = $d.MediaType;
    BusType = $d.BusType; SpindleSpeed = $d.SpindleSpeed; Size = $d.Size; HealthStatus = $d.HealthStatus;
    OperationalStatus = @($d.OperationalStatus); Letters = $letters; Reliability = $rel })
}

foreach ($v in @(Get-Volume | Where-Object { $_.DriveLetter })) {
  $disk = @($parts | Where-Object { "$($_.DriveLetter)" -eq "$($v.DriveLetter)" } | Select-Object -First 1)
  [void]$out.volumes.Add([ordered]@{ Letter = "$($v.DriveLetter)"; Label = $v.FileSystemLabel; FileSystem = $v.FileSystem;
    Size = $v.Size; Free = $v.SizeRemaining; HealthStatus = "$($v.HealthStatus)"; DriveType = "$($v.DriveType)";
    DiskNumber = if ($disk) { "$($disk[0].DiskNumber)" } else { $null } })
}

# 最適化（デフラグ / TRIM）の実行履歴：アプリケーション ログの Microsoft-Windows-Defrag
foreach ($e in @(Get-WinEvent -FilterHashtable @{ LogName = 'Application'; ProviderName = 'Microsoft-Windows-Defrag' } -MaxEvents 300)) {
  [void]$out.events.Add([ordered]@{ Time = $e.TimeCreated.ToString('o'); Id = $e.Id; Message = $e.Message })
}

$t = Get-ScheduledTask -TaskPath '\Microsoft\Windows\Defrag\' -TaskName 'ScheduledDefrag'
if ($t) {
  $i = $t | Get-ScheduledTaskInfo
  $out.task = [ordered]@{ State = "$($t.State)"; LastRunTime = if ($i.LastRunTime) { $i.LastRunTime.ToString('o') } else { $null };
    NextRunTime = if ($i.NextRunTime) { $i.NextRunTime.ToString('o') } else { $null }; LastTaskResult = $i.LastTaskResult }
}

[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
[Console]::Out.Write(($out | ConvertTo-Json -Depth 6 -Compress))
"""

_PS_ANALYZE = r"""
$ErrorActionPreference = 'Stop'
$v = Get-CimInstance Win32_Volume -Filter "DriveLetter='__L__:'"
$r = Invoke-CimMethod -InputObject $v -MethodName DefragAnalysis
$a = $r.DefragAnalysis
$o = [ordered]@{ ReturnValue = $r.ReturnValue; DefragRecommended = $r.DefragRecommended;
  TotalPercentFragmentation = $a.TotalPercentFragmentation; FilePercentFragmentation = $a.FilePercentFragmentation;
  FreeSpacePercentFragmentation = $a.FreeSpacePercentFragmentation; TotalFragmentedFiles = $a.TotalFragmentedFiles;
  TotalExcessFragments = $a.TotalExcessFragments; TotalFiles = $a.TotalFiles }
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
[Console]::Out.Write(($o | ConvertTo-Json -Compress))
"""


def run_ps(script, timeout=120):
    """PowerShell を実行して JSON を返す"""
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-Command", script], capture_output=True, timeout=timeout,
                       creationflags=CREATE_NO_WINDOW if IS_WIN else 0)
    text = r.stdout.decode("utf-8", "replace").strip()
    if not text:
        raise RuntimeError((r.stderr.decode("utf-8", "replace") or f"PowerShell exit {r.returncode}").strip()[:500])
    return json.loads(text)


def _list(v):
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


# ---------------------------------------------------------------------------
# SMART（DeviceIoControl）
# ---------------------------------------------------------------------------
IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400
SMART_RCV_DRIVE_DATA = 0x0007C088
StorageAdapterProtocolSpecificProperty = 49
StorageDeviceProtocolSpecificProperty = 50
ProtocolTypeNvme = 3
NVMeDataTypeLogPage = 2
NVME_LOG_PAGE_HEALTH_INFO = 2

GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000
FILE_SHARE_READ, FILE_SHARE_WRITE = 1, 2
OPEN_EXISTING = 3
INVALID_HANDLE = ctypes.c_void_p(-1).value


def _open_drive(n):
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                                ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    for access in (GENERIC_READ | GENERIC_WRITE, 0):
        h = k32.CreateFileW(rf"\\.\PhysicalDrive{n}", access, FILE_SHARE_READ | FILE_SHARE_WRITE, None,
                            OPEN_EXISTING, 0, None)
        if h and h != INVALID_HANDLE:
            return k32, h
    raise OSError(ctypes.get_last_error(), "ドライブを開けません（管理者権限が必要です）")


def _ioctl(k32, h, code, inbuf, outsize):
    k32.DeviceIoControl.restype = ctypes.c_int
    k32.DeviceIoControl.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                                    ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
    buf = ctypes.create_string_buffer(inbuf, max(len(inbuf), outsize))
    ret = ctypes.c_uint32(0)
    if not k32.DeviceIoControl(h, code, buf, len(inbuf), buf, max(len(inbuf), outsize), ctypes.byref(ret), None):
        raise OSError(ctypes.get_last_error(), "DeviceIoControl failed")
    return buf.raw[:ret.value]


def read_nvme_health(n):
    """NVMe の SMART / Health Information ログ（512 バイト）を読む"""
    k32, h = _open_drive(n)
    try:
        last = None
        for prop in (StorageAdapterProtocolSpecificProperty, StorageDeviceProtocolSpecificProperty):
            # STORAGE_PROPERTY_QUERY { PropertyId, QueryType, STORAGE_PROTOCOL_SPECIFIC_DATA(40 bytes) } + 512
            psd = struct.pack("<10I", ProtocolTypeNvme, NVMeDataTypeLogPage, NVME_LOG_PAGE_HEALTH_INFO, 0,
                              40, 512, 0, 0, 0, 0)
            inbuf = struct.pack("<II", prop, 0) + psd + b"\0" * 512
            try:
                out = _ioctl(k32, h, IOCTL_STORAGE_QUERY_PROPERTY, inbuf, len(inbuf))
            except OSError as e:
                last = e
                continue
            # 出力は STORAGE_PROTOCOL_DATA_DESCRIPTOR { Version, Size, STORAGE_PROTOCOL_SPECIFIC_DATA }
            off, length = struct.unpack_from("<II", out, 8 + 16)
            data = out[8 + off: 8 + off + length]
            if len(data) >= 512:
                return parse_nvme_health(data)
            last = OSError(0, "short log")
        raise last or OSError(0, "NVMe log not available")
    finally:
        k32.CloseHandle(ctypes.c_void_p(h))


def _u128(b, off):
    lo, hi = struct.unpack_from("<QQ", b, off)
    return lo | (hi << 64)


def parse_nvme_health(b):
    temp_k = struct.unpack_from("<H", b, 1)[0]
    sensors = [t - 273 for t in struct.unpack_from("<8H", b, 200) if t]
    used = b[5]
    return {
        "kind": "nvme",
        "critical_warning": b[0],
        "temperature": temp_k - 273 if temp_k else None,
        "temperature_sensors": sensors,
        "available_spare": b[3],
        "available_spare_threshold": b[4],
        "percentage_used": used,
        "life_left": max(0, 100 - used),
        "data_read_bytes": _u128(b, 32) * 512000,     # 単位は 1000 × 512 バイト
        "data_written_bytes": _u128(b, 48) * 512000,
        "power_cycles": _u128(b, 112),
        "power_on_hours": _u128(b, 128),
        "unsafe_shutdowns": _u128(b, 144),
        "media_errors": _u128(b, 160),
        "error_log_entries": _u128(b, 176),
        "warning_temp_minutes": struct.unpack_from("<I", b, 192)[0],
        "critical_temp_minutes": struct.unpack_from("<I", b, 196)[0],
    }


def read_ata_smart(n):
    """SATA / ATA の SMART 属性を読む（READ ATTRIBUTES）"""
    k32, h = _open_drive(n)
    try:
        # SENDCMDINPARAMS（pack 1）: cBufferSize, IDEREGS(8), bDriveNumber, bReserved[3], dwReserved[4], bBuffer[1]
        regs = bytes([0xD0, 1, 1, 0x4F, 0xC2, 0xA0 | ((n & 1) << 4), 0xB0, 0])
        inbuf = struct.pack("<I", 512) + regs + bytes([n & 0xFF, 0, 0, 0]) + b"\0" * 16 + b"\0"
        out = _ioctl(k32, h, SMART_RCV_DRIVE_DATA, inbuf, 16 + 512)
        if len(out) < 16 + 362:
            raise OSError(0, "SMART data too short")
        return parse_ata_smart(out[16:16 + 512])
    finally:
        k32.CloseHandle(ctypes.c_void_p(h))


ATA_NAMES = {
    1: "読み取りエラー率", 5: "代替処理済みセクタ", 9: "使用時間", 12: "電源投入回数",
    169: "残り寿命", 173: "ウェアレベリング", 177: "ウェアレベリング", 194: "温度", 196: "代替処理イベント",
    197: "代替処理保留中セクタ", 198: "回復不能セクタ", 199: "UDMA CRC エラー", 202: "残り寿命",
    231: "SSD 残り寿命", 232: "予備領域", 233: "メディア消耗度", 241: "総書き込み量", 242: "総読み込み量",
}
# 残り寿命（正規化値 = 残り %）として使う属性。上から優先
LIFE_ATTRS = (231, 169, 233, 202, 177, 173)


def parse_ata_smart(data):
    attrs = {}
    for i in range(30):
        off = 2 + i * 12
        aid = data[off]
        if aid == 0:
            continue
        raw = int.from_bytes(data[off + 5: off + 11], "little")
        attrs[aid] = {"id": aid, "name": ATA_NAMES.get(aid, f"属性 {aid}"), "current": data[off + 3],
                      "worst": data[off + 4], "raw": raw}
    res = {"kind": "ata", "attributes": sorted(attrs.values(), key=lambda a: a["id"])}
    for aid in LIFE_ATTRS:
        a = attrs.get(aid)
        if a and 0 < a["current"] <= 100:
            res["life_left"] = a["current"]
            res["life_attr"] = aid
            break
    if 194 in attrs:
        t = attrs[194]["raw"] & 0xFF
        if 0 < t < 120:
            res["temperature"] = t
    if 9 in attrs:
        res["power_on_hours"] = attrs[9]["raw"] & 0xFFFFFFFF
    if 12 in attrs:
        res["power_cycles"] = attrs[12]["raw"] & 0xFFFFFFFF
    for aid, key in ((5, "reallocated"), (197, "pending"), (198, "uncorrectable"), (199, "crc_errors")):
        if aid in attrs:
            res[key] = attrs[aid]["raw"] & 0xFFFFFFFF
    if 241 in attrs:
        res["lbas_written"] = attrs[241]["raw"]  # メーカーによって単位が違う（目安）
    return res


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------
def assess(disk):
    """ドライブ全体の状態を「良好 / 注意 / 警告 / 不明」と理由で返す"""
    level, reasons = 0, []

    def bump(lv, why):
        nonlocal level
        level = max(level, lv)
        reasons.append(why)

    hs = disk.get("health_status")
    if hs == 1:
        bump(2, "Windows が「警告」と判定しています")
    elif hs == 2:
        bump(3, "Windows が「異常」と判定しています")

    s = disk.get("smart") or {}
    life = disk.get("life_left")
    if life is not None:
        if life <= 5:
            bump(3, f"残り寿命が {life}% です")
        elif life <= 20:
            bump(2, f"残り寿命が {life}% です")
    if s.get("kind") == "nvme":
        cw = s.get("critical_warning") or 0
        if cw:
            names = [n for bit, n in ((1, "予備領域の不足"), (2, "温度"), (4, "信頼性の低下"),
                                      (8, "読み取り専用モード"), (16, "揮発性メモリのバックアップ")) if cw & bit]
            bump(3, "NVMe の重大な警告：" + "、".join(names))
        if s.get("available_spare_threshold") and s.get("available_spare", 100) < s["available_spare_threshold"]:
            bump(3, "予備領域がしきい値を下回っています")
        if s.get("media_errors"):
            bump(2, f"メディアエラーが {s['media_errors']} 回記録されています")
    if s.get("kind") == "ata":
        for key, label in (("reallocated", "代替処理済みセクタ"), ("pending", "代替処理保留中セクタ"),
                           ("uncorrectable", "回復不能セクタ")):
            if s.get(key):
                bump(2, f"{label}が {s[key]} 個あります")
    # 温度の目安：NVMe は 70℃台でも正常範囲のことが多い（ドライブ自身の温度警告は critical_warning で見る）
    temp = disk.get("temperature")
    limit = 80 if s.get("kind") == "nvme" else 55 if disk.get("media") == "HDD" else 70
    if temp is not None and temp >= limit:
        bump(2, f"温度が高めです（{temp}℃、目安 {limit}℃ 未満）")

    if level == 0 and hs not in (0,) and life is None:
        return "不明", reasons or ["健康状態を取得できませんでした"]
    return ["良好", "良好", "注意", "警告"][level], reasons


# ---------------------------------------------------------------------------
# 本体
# ---------------------------------------------------------------------------
_DRIVE_RE = re.compile(r"\(([A-Za-z]):\)")


class DriveHealth:
    CACHE_SEC = 30

    def __init__(self, admin):
        self.admin = admin
        self.lock = threading.Lock()
        self._cache = None
        self._cache_t = 0
        self._analysis = {}   # letter -> {"state": running/done/error, ...}

    def get(self, refresh=False):
        with self.lock:
            if not refresh and self._cache and time.time() - self._cache_t < self.CACHE_SEC:
                return self._cache
            data = self.collect()
            self._cache, self._cache_t = data, time.time()
            return data

    def collect(self):
        res = {"admin": self.admin, "time": time.time(), "disks": [], "volumes": [], "task": None,
               "trim": trim_status(), "errors": [], "supported": IS_WIN}
        if not IS_WIN:
            res["errors"].append("Windows 以外では取得できません")
            return res
        try:
            raw = run_ps(_PS_COLLECT)
        except Exception as e:
            res["errors"].append(f"ドライブ情報を取得できませんでした: {e}")
            return res
        res["errors"] += [str(x) for x in _list(raw.get("errors"))][:5]
        last_opt = last_optimizations(_list(raw.get("events")))
        res["task"] = raw.get("task")

        for d in _list(raw.get("disks")):
            res["disks"].append(self._disk(d))
        disk_by_no = {d["number"]: d for d in res["disks"]}
        for v in _list(raw.get("volumes")):
            letter = (v.get("Letter") or "").upper()
            disk = disk_by_no.get(v.get("DiskNumber"))
            media = disk["media"] if disk else None
            res["volumes"].append({
                "letter": letter, "label": v.get("Label") or "", "fs": v.get("FileSystem") or "",
                "size": v.get("Size") or 0, "free": v.get("Free") or 0, "drive_type": v.get("DriveType"),
                "disk": v.get("DiskNumber"), "media": media,
                "last_optimized": last_opt.get(letter),
                "analysis": self._analysis.get(letter),
            })
        res["volumes"].sort(key=lambda v: v["letter"])
        return res

    def _disk(self, d):
        num = str(d.get("DeviceId"))
        media = MEDIA_TYPES.get(_enum(d.get("MediaType"), _MEDIA_BY_NAME), "不明")
        bus_no = _enum(d.get("BusType"), _BUS_BY_NAME)
        bus = BUS_TYPES.get(bus_no, str(d.get("BusType") or "不明"))
        health_no = _enum(d.get("HealthStatus"), _HEALTH_BY_NAME)
        rel = d.get("Reliability") or None
        disk = {"number": num, "name": (d.get("FriendlyName") or d.get("Model") or f"Disk {num}").strip(),
                "model": d.get("Model"), "serial": d.get("SerialNumber"), "firmware": d.get("FirmwareVersion"),
                "media": media, "bus": bus, "size": d.get("Size") or 0, "rpm": d.get("SpindleSpeed"),
                "health_status": health_no, "health_text": HEALTH.get(health_no, "不明"),
                "letters": sorted(_list(d.get("Letters"))), "reliability": rel, "smart": None, "smart_error": None}

        if self.admin:
            try:
                if bus_no == 17:
                    disk["smart"] = read_nvme_health(int(num))
                elif bus_no in (3, 11, 7) or (bus_no == 8 and media != "不明"):
                    disk["smart"] = read_ata_smart(int(num))
            except Exception as e:
                disk["smart_error"] = str(e)[:200]
                if bus_no == 7:
                    disk["smart_error"] = "USB 接続のドライブは SMART を取得できないことがあります"

        s = disk["smart"] or {}
        life = s.get("life_left")
        if life is None and rel and rel.get("Wear") is not None and media == "SSD":
            w = rel.get("Wear")
            if isinstance(w, (int, float)) and 0 <= w <= 100 and not (w == 0 and not rel.get("PowerOnHours")):
                life = 100 - int(w)
        disk["life_left"] = life if media != "HDD" else None
        disk["temperature"] = s.get("temperature") if s.get("temperature") is not None else (rel or {}).get("Temperature") or None
        disk["power_on_hours"] = s.get("power_on_hours") if s.get("power_on_hours") is not None else (rel or {}).get("PowerOnHours")
        disk["verdict"], disk["reasons"] = assess(disk)
        return disk

    # ----- 断片化の分析（時間がかかるのでバックグラウンド） -----
    def analyze(self, letter):
        letter = (letter or "").upper()[:1]
        if not letter.isalpha():
            raise ValueError("ドライブ文字が不正です")
        if not self.admin:
            raise PermissionError("断片化の分析には管理者権限が必要です")
        cur = self._analysis.get(letter)
        if cur and cur.get("state") == "running":
            return cur
        st = self._analysis[letter] = {"state": "running", "started": time.time()}
        threading.Thread(target=self._analyze, args=(letter, st), daemon=True).start()
        return st

    def _analyze(self, letter, st):
        try:
            r = run_ps(_PS_ANALYZE.replace("__L__", letter), timeout=1800)
            if r.get("ReturnValue") not in (0, None):
                raise RuntimeError(f"分析に失敗しました（コード {r.get('ReturnValue')}）")
            st.update(state="done", result=r, finished=time.time())
        except Exception as e:
            st.update(state="error", error=str(e)[:300], finished=time.time())

    def analysis_status(self):
        return self._analysis


def trim_status():
    """TRIM（NTFS の DisableDeleteNotification）。0 = 有効"""
    if not IS_WIN:
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as k:
            v, _ = winreg.QueryValueEx(k, "DisableDeleteNotification")
            return {"enabled": int(v) == 0, "value": int(v)}
    except OSError:
        return {"enabled": True, "value": None}  # 値がなければ既定（有効）


def last_optimizations(events):
    """イベントログから、ドライブごとに最後に最適化（デフラグ / TRIM）した日時と内容を取り出す"""
    last = {}
    for e in events:
        msg = e.get("Message") or ""
        m = _DRIVE_RE.search(msg)
        if not m or e.get("Id") != 258:
            continue
        letter = m.group(1).upper()
        t = e.get("Time")
        if letter not in last or (t and t > last[letter]["time"]):
            low = msg.lower()
            kind = ("retrim" if ("retrim" in low or "トリム" in msg or "trim" in low)
                    else "defrag" if ("defrag" in low or "デフラグ" in msg) else "other")
            last[letter] = {"time": t, "message": msg.strip(), "kind": kind}
    return last
