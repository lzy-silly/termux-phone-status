"""
采集设备状态（Android / Termux 优先，其他平台自动降级）。

设计要点：
  * 采集放在独立线程，按固定间隔刷新一份内存快照；HTTP 请求只读快照。
  * 每个指标单独 try/except，任何一项失败都不影响其余指标，失败原因写进 errors。
  * 所有可能不存在的文件、命令都做了探测和回退，不假设自己跑在 Android 上。
"""

from __future__ import annotations

import glob
import json
import math
import os
import random
import shutil
import socket
import subprocess
import threading
import time
from array import array
from collections import deque

# ---------------------------------------------------------------- 读取小工具


def _read_text(path: str):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fp:
            return fp.read().strip()
    except OSError:
        return None


def _read_int(path: str):
    text = _read_text(path)
    if text is None:
        return None
    try:
        return int(text.split()[0])
    except (ValueError, IndexError):
        return None


def _termux_json(command: str, timeout: float = 6.0):
    """调用 termux-xxx 命令并解析 JSON。命令不存在、超时、返回非 0 都返回 None。"""
    try:
        proc = subprocess.run(
            [command], capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------- 电量


_battery_dir = None
_battery_scanned = False


def _find_battery_dir():
    """在 /sys/class/power_supply 下找真正表示电池的那个节点。"""
    global _battery_dir, _battery_scanned
    if _battery_scanned:
        return _battery_dir
    _battery_scanned = True
    for path in sorted(glob.glob("/sys/class/power_supply/*")):
        kind = (_read_text(os.path.join(path, "type")) or "").lower()
        name = (_read_text(os.path.join(path, "name")) or os.path.basename(path)).lower()
        if kind == "battery" or "batt" in name:
            _battery_dir = path
            break
    return _battery_dir


def _scale_temp(raw):
    """sysfs 的电池温度单位不统一：有的十分之一度，有的千分之一度。"""
    if raw is None:
        return None
    value = raw / 1000.0 if abs(raw) > 1000 else raw / 10.0
    if value <= 0 or value > 120:
        return None
    return round(value, 1)


def read_battery():
    info = {
        "percent": None,
        "status": None,
        "plugged": False,
        "temperature_c": None,
        "current_ma": None,
        "voltage_v": None,
        "health": None,
        "source": None,
    }

    path = _find_battery_dir()
    if path:
        percent = _read_int(os.path.join(path, "capacity"))
        status = (_read_text(os.path.join(path, "status")) or "").upper() or None
        temp_raw = _read_int(os.path.join(path, "temp"))
        if temp_raw is None:
            temp_raw = _read_int(os.path.join(path, "temp_now"))
        current_raw = _read_int(os.path.join(path, "current_now"))
        voltage_raw = _read_int(os.path.join(path, "voltage_now"))

        if percent is not None:
            info["percent"] = percent
            info["status"] = status
            info["source"] = "sysfs"
        if temp_raw is not None:
            info["temperature_c"] = _scale_temp(temp_raw)
        if current_raw is not None:
            info["current_ma"] = round(abs(current_raw) / 1000.0)
        if voltage_raw is not None:
            volts = voltage_raw / 1_000_000.0 if voltage_raw > 100_000 else voltage_raw / 1000.0
            if 2.5 <= volts <= 6.0:
                info["voltage_v"] = round(volts, 2)

    # sysfs 拿不到关键数据时，退回 Termux:API
    if info["percent"] is None or info["temperature_c"] is None:
        api = _termux_json("termux-battery-status")
        if isinstance(api, dict) and api.get("percentage") is not None:
            info["percent"] = api.get("percentage")
            info["source"] = "termux-api"
            if api.get("temperature") is not None:
                info["temperature_c"] = round(float(api["temperature"]), 1)
            if api.get("current") is not None:
                info["current_ma"] = round(abs(float(api["current"])))
            if not info["status"] and api.get("status"):
                info["status"] = str(api["status"]).upper()
            if api.get("health"):
                info["health"] = str(api["health"]).upper()
            plugged = str(api.get("plugged") or "").upper()
            if plugged and plugged != "UNPLUGGED":
                info["plugged"] = True

    status = info["status"] or ""
    if "CHARG" in status or status == "FULL":
        info["plugged"] = True
    if info["percent"] is not None and not status:
        info["status"] = "UNKNOWN"

    return info


# ---------------------------------------------------------------- 内存


def read_memory():
    text = _read_text("/proc/meminfo")
    if not text:
        return None

    values = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            values[key.strip()] = int(parts[0]) * 1024

    total = values.get("MemTotal")
    if not total:
        return None

    available = values.get("MemAvailable")
    if available is None:
        available = (
            values.get("MemFree", 0)
            + values.get("Buffers", 0)
            + values.get("Cached", 0)
        )

    swap_total = values.get("SwapTotal", 0)
    swap_free = values.get("SwapFree", 0)

    used = max(total - available, 0)
    return {
        "total": total,
        "available": available,
        "used": used,
        "percent": round(used / total * 100, 1) if total else None,
        "swap_total": swap_total,
        "swap_used": max(swap_total - swap_free, 0),
        "swap_percent": round((swap_total - swap_free) / swap_total * 100, 1)
        if swap_total
        else None,
    }


# ---------------------------------------------------------------- 存储


_LABELS = {
    "/data/data/com.termux": "手机存储",
    "/storage/emulated/0": "内部存储",
    "/": "根分区",
}


def read_storage():
    volumes = []
    seen = set()
    for path in ("/data/data/com.termux", "/storage/emulated/0", "/"):
        try:
            usage = shutil.disk_usage(path)
        except (OSError, AttributeError):
            continue
        if not usage.total:
            continue
        # 同一分区的多个路径只保留第一个，避免页面上出现重复数字
        key = (usage.total, usage.free)
        if key in seen:
            continue
        seen.add(key)
        volumes.append(
            {
                "path": path,
                "label": _LABELS.get(path, path),
                "total": usage.total,
                "used": usage.used,
                "free": usage.free,
                "percent": round(usage.used / usage.total * 100, 1),
            }
        )
    if not volumes:
        return None
    return {"volumes": volumes, "primary": volumes[0]}


# ---------------------------------------------------------------- CPU


class CpuSampler:
    """两次采样求差才能得到占用率，所以需要保留上一次的累计值。"""

    def __init__(self):
        self._prev = {}
        self.sample()  # 预热，避免第一次请求没有基线

    def _read_stat(self):
        text = _read_text("/proc/stat")
        if not text:
            return {}
        rows = {}
        for line in text.splitlines():
            if not line.startswith("cpu"):
                continue
            parts = line.split()
            try:
                nums = [int(x) for x in parts[1:]]
            except ValueError:
                continue
            if len(nums) < 4:
                continue
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            total = sum(nums)
            rows[parts[0]] = (total, idle)
        return rows

    def sample(self):
        current = self._read_stat()
        if not current:
            return None

        def usage(name):
            now = current.get(name)
            prev = self._prev.get(name)
            if not now or not prev:
                return None
            d_total = now[0] - prev[0]
            d_idle = now[1] - prev[1]
            if d_total <= 0:
                return None
            return round(max(0.0, min(100.0, (1 - d_idle / d_total) * 100)), 1)

        overall = usage("cpu")
        cores = []
        for name in current:
            if name == "cpu":
                continue
            value = usage(name)
            if value is not None:
                cores.append(value)

        self._prev = current

        load = [None, None, None]
        load_text = _read_text("/proc/loadavg")
        if load_text:
            try:
                parts = load_text.split()
                load = [float(parts[i]) for i in range(3)]
            except (ValueError, IndexError):
                pass

        freq_mhz = None
        for path in glob.glob("/sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq"):
            value = _read_int(path)
            if value:
                mhz = round(value / 1000)
                freq_mhz = max(freq_mhz or 0, mhz)

        return {
            "percent": overall,
            "cores": cores,
            "count": len(cores) or (os.cpu_count() or None),
            "load": load,
            "freq_mhz": freq_mhz,
        }


# ---------------------------------------------------------------- 温度


def read_thermal():
    best = {}
    for zone in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        raw = _read_int(os.path.join(zone, "temp"))
        if raw is None:
            continue
        value = raw / 1000.0 if abs(raw) > 1000 else float(raw)
        if value <= 0 or value > 150:
            continue
        name = _read_text(os.path.join(zone, "type")) or os.path.basename(zone)
        best[name] = max(best.get(name, 0.0), round(value, 1))
    if not best:
        return None
    zones = [{"name": k, "temp": v} for k, v in best.items()]
    zones.sort(key=lambda item: item["temp"], reverse=True)
    return {"max": zones[0]["temp"], "zones": zones[:6]}


# ---------------------------------------------------------------- 网络 / 设备


def _primary_ip():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def read_device():
    model = brand = android = None
    model = _getprop("ro.product.model")
    brand = _getprop("ro.product.brand")
    android = _getprop("ro.build.version.release")
    return {
        "model": model or socket.gethostname(),
        "brand": brand,
        "android": android,
        "hostname": socket.gethostname(),
    }


def _getprop(name):
    """Termux 的 PATH 里不一定有 getprop，直接试绝对路径。"""
    for command in ("getprop", "/system/bin/getprop"):
        try:
            proc = subprocess.run([command, name], capture_output=True, text=True, timeout=4)
        except (OSError, subprocess.SubprocessError):
            continue
        value = proc.stdout.strip()
        if value:
            return value
    return None


def read_uptime():
    text = _read_text("/proc/uptime")
    if not text:
        return None
    try:
        return int(float(text.split()[0]))
    except (ValueError, IndexError):
        return None


def read_service():
    """服务自身占用，方便判断这个监控进程有没有吃内存。"""
    info = {"pid": os.getpid(), "rss": None}
    text = _read_text("/proc/self/status")
    if text:
        for line in text.splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    info["rss"] = int(parts[1]) * 1024
                break
    return info


# ---------------------------------------------------------------- 历史曲线

# 名称 -> (时间跨度秒, 返回点数上限)
RANGES = {
    "1h": (3600, 300),
    "6h": (6 * 3600, 360),
    "12h": (12 * 3600, 360),
    "1d": (86400, 400),
    "3d": (3 * 86400, 400),
    "7d": (7 * 86400, 400),
}
DEFAULT_RANGE = "1d"
METRIC_KEYS = ("battery", "memory", "thermal", "cpu")


class _Ring:
    """定长环形缓冲，按列存 array('f')。

    一天 1 分钟一个点约 1440 条，7 天也就一万条；用元组列表要几 MB，
    这里四个指标加起来只有一百多 KB，手机上这点差别很重要。
    """

    def __init__(self, capacity, keys):
        self.capacity = max(int(capacity), 8)
        self.keys = tuple(keys)
        self._ts = array("d", [0.0]) * self.capacity
        self._cols = {key: array("f", [0.0]) * self.capacity for key in self.keys}
        self._head = 0
        self._count = 0

    def __len__(self):
        return self._count

    def append(self, ts, values):
        index = self._head
        self._ts[index] = ts
        for key in self.keys:
            value = values.get(key)
            self._cols[key][index] = float("nan") if value is None else float(value)
        self._head = (index + 1) % self.capacity
        if self._count < self.capacity:
            self._count += 1

    def rows(self, since):
        start = (self._head - self._count) % self.capacity
        out = []
        for step in range(self._count):
            index = (start + step) % self.capacity
            ts = self._ts[index]
            if ts < since:
                continue
            out.append((ts, {key: self._cols[key][index] for key in self.keys}))
        return out


def _downsample(rows, max_points):
    """按等宽分箱取均值，比隔点抽样更能保住形态。"""
    if len(rows) <= max_points:
        return rows
    step = len(rows) / float(max_points)
    out = []
    for bucket in range(max_points):
        low = int(bucket * step)
        high = int((bucket + 1) * step)
        if high <= low:
            high = low + 1
        chunk = rows[low:high]
        if not chunk:
            continue
        averaged = {}
        for key in chunk[0][1]:
            values = [item[1][key] for item in chunk if item[1][key] == item[1][key]]
            averaged[key] = sum(values) / len(values) if values else float("nan")
        out.append((sum(item[0] for item in chunk) / len(chunk), averaged))
    return out


class MetricHistory:
    """两级存储：最近一小时保留原始采样，更早的压成分钟均值。

    请求 1 小时用原始点（细节够），6 小时以上用分钟点（内存小、够用）。
    落盘成追加写的 JSONL，重启后曲线不会从零开始。
    """

    def __init__(
        self,
        keys=METRIC_KEYS,
        raw_span=3600,
        interval=2.0,
        bucket_seconds=60,
        days=7,
        persist_path=None,
    ):
        self.keys = tuple(keys)
        self.interval = max(float(interval), 0.5)
        self.bucket_seconds = int(bucket_seconds)
        self.days = int(days)
        self.raw = _Ring(int(raw_span / self.interval) + 8, self.keys)
        self.bucket = _Ring(int(self.days * 86400 / self.bucket_seconds) + 8, self.keys)
        self.persist_path = persist_path
        self._acc = {key: [] for key in self.keys}
        self._acc_start = None
        self._writes = 0
        self._lock = threading.Lock()
        if persist_path:
            self._load()

    # ---- 写入

    def add(self, ts, values):
        with self._lock:
            self.raw.append(ts, values)
            slot = int(ts // self.bucket_seconds) * self.bucket_seconds
            if self._acc_start is None:
                self._acc_start = slot
            elif slot != self._acc_start:
                self._flush()
                self._acc_start = slot
            for key in self.keys:
                value = values.get(key)
                if value is not None:
                    self._acc[key].append(float(value))

    def _flush(self):
        if self._acc_start is None:
            return
        averaged = {}
        for key in self.keys:
            values = self._acc[key]
            averaged[key] = round(sum(values) / len(values), 1) if values else None
            values.clear()
        stamp = self._acc_start + self.bucket_seconds / 2.0
        self.bucket.append(stamp, averaged)
        self._persist(stamp, averaged)

    def close(self):
        with self._lock:
            self._flush()

    # ---- 查询

    def query(self, name=DEFAULT_RANGE, now=None):
        if name not in RANGES:
            name = DEFAULT_RANGE
        span, max_points = RANGES[name]
        now = now or time.time()
        since = now - span

        with self._lock:
            raw_rows = self.raw.rows(since)
            if raw_rows:
                # 原始点更细，只取比它更早的分钟点，避免两段重叠
                older = [r for r in self.bucket.rows(since) if r[0] < raw_rows[0][0]]
                rows = older + raw_rows
            else:
                rows = self.bucket.rows(since)
            rows = _downsample(rows, max_points)

        payload = {
            "range": name,
            "from": int(since),
            "to": int(now),
            "interval": self.bucket_seconds,
            "ts": [int(item[0]) for item in rows],
        }
        for key in self.keys:
            column = []
            for _, values in rows:
                value = values.get(key)
                column.append(None if value is None or value != value else round(value, 1))
            payload[key] = column
        return payload

    # ---- 落盘

    def _persist(self, ts, values):
        if not self.persist_path:
            return
        row = {"t": int(ts)}
        for key in self.keys:
            row[key] = values.get(key)
        try:
            with open(self.persist_path, "a", encoding="utf-8") as fp:
                fp.write(json.dumps(row, separators=(",", ":")) + "\n")
            self._writes += 1
            if self._writes % 2000 == 0:
                self._compact()
        except OSError:
            pass  # 存不下就算了，绝不影响采集

    def _load(self):
        cutoff = time.time() - self.days * 86400
        try:
            if not os.path.isfile(self.persist_path):
                return
            with open(self.persist_path, "r", encoding="utf-8") as fp:
                for line in fp:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                        ts = float(row["t"])
                    except (ValueError, TypeError, KeyError):
                        continue  # 断电写坏的最后一行
                    if ts < cutoff:
                        continue
                    values = {}
                    for key in self.keys:
                        value = row.get(key)
                        values[key] = value if isinstance(value, (int, float)) else None
                    self.bucket.append(ts, values)
        except OSError:
            return
        self._compact()

    def _compact(self):
        """重写成只保留有效窗口，避免文件无限增长。"""
        if not self.persist_path:
            return
        cutoff = time.time() - self.days * 86400
        try:
            rows = self.bucket.rows(cutoff)
            temp_path = self.persist_path + ".tmp"
            with open(temp_path, "w", encoding="utf-8") as fp:
                for ts, values in rows:
                    row = {"t": int(ts)}
                    for key in self.keys:
                        row[key] = values.get(key)
                    fp.write(json.dumps(row, separators=(",", ":")) + "\n")
            os.replace(temp_path, self.persist_path)
        except OSError:
            pass


# ---------------------------------------------------------------- 采集器


class Collector:
    def __init__(
        self,
        interval: float = 2.0,
        history: int = 90,
        history_days: int = 7,
        persist_path=None,
    ):
        self.interval = interval
        self.recent = deque(maxlen=history)
        self.hist = MetricHistory(
            METRIC_KEYS, interval=interval, days=history_days, persist_path=persist_path
        )
        self._lock = threading.Lock()
        self._snapshot = {}
        self._stop = threading.Event()
        self._thread = None
        self._cpu = CpuSampler()
        self._device = None
        self._ssid = None
        self._ssid_at = 0.0
        self._ssid_cooldown = 0.0

    # ---- 对外接口

    def start(self):
        self._thread = threading.Thread(target=self._loop, name="collector", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        self.hist.close()

    def snapshot(self):
        with self._lock:
            data = dict(self._snapshot)
            data["history"] = list(self.recent)
        data["interval"] = self.interval
        return data

    def query_history(self, name=DEFAULT_RANGE):
        return self.hist.query(name)

    # ---- 内部

    def _loop(self):
        while not self._stop.is_set():
            started = time.time()
            try:
                snap = self.collect()
            except Exception as exc:  # 兜底，绝不让采集线程死掉
                snap = {"ts": time.time(), "errors": ["采集异常: %s" % exc]}
            metrics = {
                "battery": (snap.get("battery") or {}).get("percent"),
                "memory": (snap.get("memory") or {}).get("percent"),
                "thermal": (snap.get("thermal") or {}).get("max"),
                "cpu": (snap.get("cpu") or {}).get("percent"),
            }
            stamp = snap.get("ts", time.time())
            with self._lock:
                self._snapshot = snap
                self.recent.append(
                    {"t": int(stamp), "cpu": metrics["cpu"], "mem": metrics["memory"]}
                )
            try:
                self.hist.add(stamp, metrics)
            except Exception:
                pass  # 历史写坏了也不能让采集线程退出
            self._stop.wait(max(0.2, self.interval - (time.time() - started)))

    def collect(self):
        errors = []

        def safe(name, func, *args):
            try:
                return func(*args)
            except Exception as exc:
                errors.append("%s: %s" % (name, exc))
                return None

        if self._device is None:
            self._device = safe("device", read_device) or {}

        result = {
            "ts": time.time(),
            "device": self._device,
            "battery": safe("battery", read_battery),
            "memory": safe("memory", read_memory),
            "storage": safe("storage", read_storage),
            "cpu": safe("cpu", self._cpu.sample),
            "thermal": safe("thermal", read_thermal),
            "network": self._read_network(errors),
            "uptime_s": safe("uptime", read_uptime),
            "service": safe("service", read_service),
            "errors": errors,
        }

        # 电池温度兜底：sysfs 读不到时用温区最大值顶一下
        battery = result.get("battery")
        thermal = result.get("thermal")
        if battery and battery.get("temperature_c") is None and thermal:
            battery["temperature_c"] = thermal["max"]
        if battery is not None and battery.get("percent") is None:
            errors.append("电量: 未读到数据，请确认已安装 termux-api 包与 Termux:API 应用")

        return result

    def _read_network(self, errors):
        info = {"ip": _primary_ip(), "hostname": socket.gethostname(), "ssid": self._ssid}
        now = time.time()
        # WiFi 名称 60 秒刷新一次即可，而且它依赖定位权限，失败后不要每轮重试
        if now - self._ssid_at > 60 and now >= self._ssid_cooldown:
            api = _termux_json("termux-wifi-connectioninfo", timeout=4)
            self._ssid_at = now
            if isinstance(api, dict) and api.get("ssid"):
                self._ssid = api["ssid"]
                info["ssid"] = self._ssid
            else:
                self._ssid_cooldown = now + 300
        return info


# ---------------------------------------------------------------- 演示模式


class DemoCollector:
    """--demo 用：给桌面浏览器预览界面，数据是编出来的。"""

    def __init__(self, interval: float = 2.0):
        self.interval = interval
        self.recent = deque(maxlen=90)
        self._lock = threading.Lock()
        now = int(time.time())
        for i in range(60):
            cpu = 40 + 22 * math.sin(i / 6.0) + random.uniform(-3, 3)
            mem = 62 + 8 * math.sin(i / 11.0)
            self.recent.append(
                {"t": now - (60 - i) * 2, "cpu": round(cpu, 1), "mem": round(mem, 1)}
            )

    def start(self):
        pass

    def stop(self):
        pass

    def query_history(self, name=DEFAULT_RANGE):
        """编一条形态合理的曲线，方便在电脑上看时间段切换的效果。"""
        if name not in RANGES:
            name = DEFAULT_RANGE
        span, max_points = RANGES[name]
        now = time.time()
        count = min(max_points, 240)
        step = span / float(count)
        columns = {key: [] for key in METRIC_KEYS}
        stamps = []
        for index in range(count):
            ts = now - span + index * step
            # 电量做成 16 小时一个充放电循环，长区间才有起伏
            cycle = 16.0
            phase = ((ts - now) / 3600.0 + 8.0) % cycle
            battery = 100 - phase / cycle * 88 - 0.6 * math.sin(ts / 900.0)
            memory = 60 + 9 * math.sin(ts / 9000.0) + 3 * math.sin(ts / 1700.0)
            thermal = 34 + 5 * math.sin(ts / 5400.0 + 1.2) + 1.5 * math.sin(ts / 900.0)
            cpu = 42 + 20 * math.sin(ts / 1800.0) + 7 * math.sin(ts / 240.0)
            columns["battery"].append(round(max(1.0, min(100.0, battery)), 1))
            columns["memory"].append(round(max(5.0, min(98.0, memory)), 1))
            columns["thermal"].append(round(max(20.0, min(70.0, thermal)), 1))
            columns["cpu"].append(round(max(1.0, min(100.0, cpu)), 1))
            stamps.append(int(ts))
        payload = {
            "range": name,
            "from": int(now - span),
            "to": int(now),
            "interval": 60,
            "ts": stamps,
        }
        payload.update(columns)
        return payload

    def snapshot(self):
        t = time.time()
        phase = t / 9.0
        cpu = max(2.0, min(99.0, 42 + 24 * math.sin(phase) + random.uniform(-3, 3)))
        mem = max(10.0, min(95.0, 61 + 7 * math.sin(t / 21.0)))
        total_mem = 8 * 1024 ** 3
        used_mem = int(total_mem * mem / 100)
        storage_total = 128 * 1024 ** 3
        storage_used = 91.4 * 1024 ** 3
        zones = [
            {"name": "cpu-0-0", "temp": round(46 + 6 * math.sin(phase / 2), 1)},
            {"name": "cpu-1-0", "temp": round(48 + 6 * math.sin(phase / 2), 1)},
            {"name": "gpu", "temp": round(43 + 4 * math.sin(phase / 3), 1)},
            {"name": "battery", "temp": 31.4},
        ]
        zones.sort(key=lambda z: z["temp"], reverse=True)
        snap = {
            "ts": t,
            "device": {
                "model": "Pixel 7",
                "brand": "google",
                "android": "14",
                "hostname": "localhost",
            },
            "battery": {
                "percent": 78,
                "status": "DISCHARGING",
                "plugged": False,
                "temperature_c": 31.4,
                "current_ma": 412,
                "voltage_v": 3.98,
                "health": "GOOD",
                "source": "demo",
            },
            "memory": {
                "total": total_mem,
                "available": total_mem - used_mem,
                "used": used_mem,
                "percent": round(mem, 1),
                "swap_total": 2 * 1024 ** 3,
                "swap_used": int(2 * 1024 ** 3 * 0.34),
                "swap_percent": 34.0,
            },
            "storage": {
                "volumes": [
                    {
                        "path": "/data/data/com.termux",
                        "label": "手机存储",
                        "total": storage_total,
                        "used": int(storage_used),
                        "free": int(storage_total - storage_used),
                        "percent": round(storage_used / storage_total * 100, 1),
                    }
                ],
                "primary": {
                    "path": "/data/data/com.termux",
                    "label": "手机存储",
                    "total": storage_total,
                    "used": int(storage_used),
                    "free": int(storage_total - storage_used),
                    "percent": round(storage_used / storage_total * 100, 1),
                },
            },
            "cpu": {
                "percent": round(cpu, 1),
                "cores": [round(cpu + random.uniform(-12, 12), 1) for _ in range(8)],
                "count": 8,
                "load": [1.82, 1.54, 1.31],
                "freq_mhz": 2210,
            },
            "thermal": {"max": zones[0]["temp"], "zones": zones},
            "network": {"ip": "192.168.1.23", "hostname": "localhost", "ssid": "Home-5G"},
            "uptime_s": 3 * 86400 + 7 * 3600 + 1240,
            "service": {"pid": os.getpid(), "rss": 24 * 1024 ** 2},
            "errors": [],
        }
        # 只在跨过一个采样间隔时追加，避免每次请求都塞一个点
        with self._lock:
            if not self.recent or t - self.recent[-1]["t"] >= self.interval * 0.9:
                self.recent.append(
                    {"t": int(t), "cpu": round(cpu, 1), "mem": round(mem, 1)}
                )
            snap["history"] = list(self.recent)
        snap["interval"] = self.interval
        return snap
