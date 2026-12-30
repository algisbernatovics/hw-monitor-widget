#!/usr/bin/env python3
"""Write hardware stats JSON for hw-monitor-widget GNOME extension."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

CONFIG_PATH = Path.home() / ".config" / "hw-monitor-widget" / "settings.json"
CACHE_DIR = Path.home() / ".cache" / "hw-monitor-widget"
STATS_PATH = CACHE_DIR / "stats.json"
STATE_CPU = Path("/run/user") / str(os.getuid()) / "hw-monitor-widget-cpu.json"
STATE_NET = Path("/run/user") / str(os.getuid()) / "hw-monitor-widget-net.json"

# Set while systemd-logind is preparing for sleep. Cleared after resume.
SLEEPING = threading.Event()

GPU_QUERY_FIELDS = (
    "index",
    "utilization.gpu",
    "memory.used",
    "memory.total",
    "temperature.gpu",
    "fan.speed",
    "power.draw",
)


def run_cmd(cmd: list[str], timeout: float = 4.0) -> str:
    try:
        return subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=timeout, text=True).strip()
    except (subprocess.SubprocessError, OSError):
        return ""


class SleepWatcher(threading.Thread):
    """Pause GPU sampling around logind suspend/resume via PrepareForSleep."""

    def __init__(self) -> None:
        super().__init__(daemon=True, name="logind-sleep-watcher")
        self._stop = threading.Event()
        self.proc: subprocess.Popen[str] | None = None

    def run(self) -> None:
        try:
            self.proc = subprocess.Popen(
                [
                    "dbus-monitor",
                    "--system",
                    "type='signal',interface='org.freedesktop.login1.Manager',member='PrepareForSleep'",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        except OSError:
            return
        if self.proc.stdout is None:
            return
        for line in self.proc.stdout:
            if self._stop.is_set():
                break
            if "boolean true" in line:
                SLEEPING.set()
            elif "boolean false" in line:
                SLEEPING.clear()

    def stop(self) -> None:
        self._stop.set()
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()


def first_net_interface() -> str:
    """First non-loopback interface that is up, otherwise the first other interface."""
    root = Path("/sys/class/net")
    fallback = ""
    if not root.is_dir():
        return "lo"
    for iface in sorted(path.name for path in root.iterdir()):
        if iface == "lo":
            continue
        if not fallback:
            fallback = iface
        oper = root / iface / "operstate"
        try:
            if oper.read_text(encoding="utf-8").strip() == "up":
                return iface
        except OSError:
            continue
    return fallback or "lo"


def load_cfg() -> dict:
    defaults = {
        "net_interface": "",
        "mounts": [
            {"path": "/", "label": "OS"},
        ],
        "refresh_seconds": 2,
    }
    if CONFIG_PATH.exists():
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        defaults.update(data)
    iface = str(defaults.get("net_interface") or "").strip()
    if iface in ("", "auto"):
        defaults["net_interface"] = first_net_interface()
    return defaults


def cpu_percent(prev: tuple[int, int] | None) -> tuple[float, tuple[int, int]]:
    parts = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
    idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
    total = sum(parts)
    if prev is None:
        return 0.0, (idle, total)
    pi, pt = prev
    didle, dtotal = idle - pi, total - pt
    if dtotal <= 0:
        return 0.0, (idle, total)
    return max(0.0, min(100.0, (1.0 - didle / dtotal) * 100.0)), (idle, total)


def mem() -> tuple[str, float]:
    info = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        k, _, v = line.partition(":")
        info[k] = int(v.strip().split()[0])
    used = info["MemTotal"] - info.get("MemAvailable", info.get("MemFree", 0))
    total = info["MemTotal"]
    return f"{used / (1024**2):.1f}G / {total / (1024**2):.1f}G", used / total * 100 if total else 0


def sensors() -> dict:
    raw = run_cmd(["sensors"], timeout=4)
    pkg, fan, nvme = "N/A", "N/A", "N/A"
    for line in raw.splitlines():
        if "Package id 0" in line:
            m = re.search(r"\+(\d+\.?\d*)", line)
            pkg = f"{m.group(1)}°C" if m else "N/A"
        elif re.search(r"rpm", line, re.I) and fan == "N/A":
            for p in line.split():
                if p.isdigit():
                    fan = f"{p}RPM"
                    break
        elif "Composite" in line and nvme == "N/A":
            m = re.search(r"\+(\d+\.?\d*)", line)
            nvme = f"+{m.group(1)}°C" if m else nvme
    return {"cpu_temp": pkg, "cpu_fan": fan, "nvme_temp": nvme}


def cpu_freq() -> str:
    mhz = 0.0
    for line in Path("/proc/cpuinfo").read_text().splitlines():
        if line.lower().startswith("cpu mhz"):
            mhz = max(mhz, float(line.split(":")[1].strip()))
    return f"{mhz / 1000:.2f}GHz" if mhz else "N/A"


def gpu_rows() -> dict[int, list[str]]:
    """One nvidia-smi call for all GPUs; returns rows keyed by GPU index."""
    raw = run_cmd(
        [
            "nvidia-smi",
            f"--query-gpu={','.join(GPU_QUERY_FIELDS)}",
            "--format=csv,noheader,nounits",
        ],
        timeout=2.0,
    )
    rows: dict[int, list[str]] = {}
    for line in raw.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < len(GPU_QUERY_FIELDS):
            continue
        try:
            idx = int(parts[0])
        except ValueError:
            continue
        rows[idx] = parts[1:]
    return rows


def parse_float(value: str, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def nvidia_gpus(cfg: dict) -> tuple[bool, list[dict]]:
    rows = gpu_rows()
    if not rows:
        return False, []
    titles = cfg.get("gpu_titles") or ["GPU 0"]
    if not isinstance(titles, list) or not titles:
        titles = ["GPU 0"]
    gpus = []
    for idx, title in enumerate(titles):
        name = str(title).replace("GPU ", "", 1) if str(title).startswith("GPU ") else str(title)
        row = rows.get(idx)
        if row is None:
            gpus.append(
                {
                    "name": name,
                    "load": 0.0,
                    "vram": "0/0 MiB",
                    "vram_pct": 0.0,
                    "temp": "N/A",
                    "fan": "N/A",
                    "power": "N/A",
                }
            )
            continue
        util, used, total, temp, fan, power = row
        used_mb = parse_float(used)
        total_mb = parse_float(total)
        vram_pct = round((used_mb / total_mb) * 100) if total_mb else 0.0
        gpus.append(
            {
                "name": name,
                "load": parse_float(util),
                "vram": f"{int(used_mb)}/{int(total_mb)} MiB",
                "vram_pct": float(vram_pct),
                "temp": temp or "N/A",
                "fan": fan or "N/A",
                "power": power or "N/A",
            }
        )
    return True, gpus


def disk(mount: str) -> tuple[str, float]:
    try:
        st = os.statvfs(mount)
    except OSError:
        return "N/A", 0.0
    total, free = st.f_frsize * st.f_blocks, st.f_frsize * st.f_bavail
    used = total - free
    if total <= 0:
        return "N/A", 0.0
    units = ["B", "K", "M", "G", "T"]

    def hum(n: float) -> str:
        i = 0
        while n >= 1024 and i < 4:
            n /= 1024
            i += 1
        return f"{n:.1f}{units[i]}"

    return f"{hum(used)} / {hum(total)}", used / total * 100


def collect_once(cfg: dict) -> dict:
    prev = None
    if STATE_CPU.exists():
        try:
            prev = tuple(json.loads(STATE_CPU.read_text())["cpu"])
        except (json.JSONDecodeError, KeyError, TypeError):
            prev = None

    cpu, cpu_state = cpu_percent(prev)
    STATE_CPU.write_text(json.dumps({"cpu": list(cpu_state), "ts": time.time()}))

    mem_txt, mem_pct = mem()
    sens = sensors()
    gpu_ok, gpus = nvidia_gpus(cfg)

    mounts_out = []
    for entry in cfg["mounts"]:
        if isinstance(entry, str):
            path, label = entry, entry
        else:
            path = entry["path"]
            label = entry.get("label", path)
        txt, pct = disk(path)
        mounts_out.append({"label": label, "path": path, "text": txt, "pct": pct})

    iface = cfg["net_interface"]
    rx = tx = 0
    rxp = Path(f"/sys/class/net/{iface}/statistics/rx_bytes")
    txp = Path(f"/sys/class/net/{iface}/statistics/tx_bytes")
    if rxp.exists() and txp.exists():
        rx, tx = int(rxp.read_text()), int(txp.read_text())

    down = up = 0.0
    now = time.time()
    if STATE_NET.exists():
        try:
            ns = json.loads(STATE_NET.read_text())
            dt = max(now - ns["ts"], 0.001)
            down = max(0, (rx - ns["rx"]) / dt)
            up = max(0, (tx - ns["tx"]) / dt)
        except (json.JSONDecodeError, KeyError):
            pass
    STATE_NET.write_text(json.dumps({"rx": rx, "tx": tx, "ts": now}))

    return {
        "ts": now,
        "cpu_pct": cpu,
        "mem_text": mem_txt,
        "mem_pct": mem_pct,
        "cpu_freq": cpu_freq(),
        **sens,
        "gpu_ok": gpu_ok,
        "gpus": gpus,
        "mounts": mounts_out,
        "net_down_bps": down,
        "net_up_bps": up,
    }


def main() -> int:
    cfg = load_cfg()
    interval = max(1, int(cfg.get("refresh_seconds", 2)))
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATS_PATH.with_suffix(".json.tmp")

    watcher = SleepWatcher()
    watcher.start()

    def shutdown(_signum, _frame):
        watcher.stop()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    while True:
        if not SLEEPING.is_set():
            try:
                payload = collect_once(cfg)
                tmp.write_text(json.dumps(payload), encoding="utf-8")
                tmp.replace(STATS_PATH)
            except Exception as exc:  # noqa: BLE001 — keep daemon alive
                print(f"hw-monitor-widget collect error: {exc}", file=sys.stderr)
        # Sleep in short slices so PrepareForSleep(true) pauses sampling immediately.
        deadline = time.monotonic() + interval
        while time.monotonic() < deadline:
            if SLEEPING.is_set():
                break
            time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))


if __name__ == "__main__":
    raise SystemExit(main())
