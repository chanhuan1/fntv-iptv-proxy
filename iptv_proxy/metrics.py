from __future__ import annotations

from collections import deque
import os
from pathlib import Path
import shutil
import threading
import time
from typing import Any


def _read_text(path: str) -> str | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def _parse_proc_stat_cpu(text: str) -> tuple[int, int] | None:
    """Parse first 'cpu ...' line from /proc/stat -> (idle_ticks, total_ticks)."""
    for line in text.splitlines():
        if line.startswith("cpu "):
            parts = line.split()[1:]
            try:
                nums = [int(p) for p in parts]
            except ValueError:
                return None
            if len(nums) < 4:
                return None
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            total = sum(nums)
            return idle, total
    return None


def _parse_pid_stat_ticks(text: str) -> int | None:
    """Parse utime + stime clock ticks from /proc/<pid>/stat."""
    rparen = text.rfind(")")
    if rparen < 0:
        return None
    fields = text[rparen + 2:].split()
    # After '(comm) ', field index 11 is utime (14th overall), index 12 is stime (15th overall)
    if len(fields) < 13:
        return None
    try:
        return int(fields[11]) + int(fields[12])
    except ValueError:
        return None


def _parse_pid_rss_kb(text: str) -> int | None:
    """Parse VmRSS in KiB from /proc/<pid>/status."""
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    return int(parts[1])
                except ValueError:
                    return None
    return None


def _parse_meminfo_mb(text: str) -> tuple[float, float] | None:
    """Parse (used_mb, total_mb) from /proc/meminfo."""
    vals: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, rest = line.split(":", 1)
        if k in {"MemTotal", "MemAvailable", "MemFree", "Buffers", "Cached"}:
            parts = rest.strip().split()
            if parts:
                try:
                    vals[k] = int(parts[0])
                except ValueError:
                    pass
    total_kb = vals.get("MemTotal")
    if not total_kb or total_kb <= 0:
        return None
    avail_kb = vals.get("MemAvailable")
    if avail_kb is None:
        avail_kb = vals.get("MemFree", 0) + vals.get("Buffers", 0) + vals.get("Cached", 0)
    used_kb = max(0, total_kb - avail_kb)
    return round(used_kb / 1024.0, 1), round(total_kb / 1024.0, 1)


def _read_cgroup_mem_mb() -> tuple[float, float | None] | None:
    """Read container memory usage (and optional limit) from cgroup v2 or v1 if present."""
    # cgroup v2
    cur_raw = _read_text("/sys/fs/cgroup/memory.current")
    if cur_raw is not None:
        try:
            used_mb = round(int(cur_raw.strip()) / (1024.0 * 1024.0), 1)
            max_raw = (_read_text("/sys/fs/cgroup/memory.max") or "").strip()
            limit_mb: float | None = None
            if max_raw and max_raw != "max":
                val = int(max_raw)
                if 0 < val < (1 << 50):
                    limit_mb = round(val / (1024.0 * 1024.0), 1)
            return used_mb, limit_mb
        except ValueError:
            pass

    # cgroup v1
    cur_v1 = _read_text("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    if cur_v1 is not None:
        try:
            used_mb = round(int(cur_v1.strip()) / (1024.0 * 1024.0), 1)
            lim_v1 = (_read_text("/sys/fs/cgroup/memory/memory.limit_in_bytes") or "").strip()
            limit_mb = None
            if lim_v1:
                val = int(lim_v1)
                if 0 < val < (1 << 50):
                    limit_mb = round(val / (1024.0 * 1024.0), 1)
            return used_mb, limit_mb
        except ValueError:
            pass
    return None


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        for entry in os.scandir(path):
            try:
                if entry.is_dir(follow_symlinks=False):
                    total += _dir_size_bytes(Path(entry.path))
                else:
                    total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                pass
    except OSError:
        pass
    return total


class BandwidthMeter:
    """Thread-safe sliding-window HTTP egress throughput meter."""

    def __init__(self, window_s: float = 5.0) -> None:
        self._window_s = max(1.0, window_s)
        self._lock = threading.Lock()
        self._samples: deque[tuple[float, int]] = deque()
        self._total_bytes = 0

    def record(self, nbytes: int) -> None:
        if nbytes <= 0:
            return
        now = time.monotonic()
        cutoff = now - self._window_s
        with self._lock:
            self._total_bytes += nbytes
            self._samples.append((now, nbytes))
            while self._samples and self._samples[0][0] < cutoff:
                self._samples.popleft()

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        cutoff = now - self._window_s
        with self._lock:
            while self._samples and self._samples[0][0] < cutoff:
                self._samples.popleft()
            recent_bytes = sum(b for _, b in self._samples)
            total_bytes = self._total_bytes
        bps = (recent_bytes * 8.0) / self._window_s
        return {
            "egress_kbps": round(bps / 1000.0, 1),
            "egress_mbps": round(bps / 1_000_000.0, 2),
            "total_sent_mb": round(total_bytes / (1024.0 * 1024.0), 1),
        }


class SystemMetricsCollector:
    """Zero-dependency Linux /proc + cgroup resource monitor with per-PID CPU/RSS tracking."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clk_tck = float(os.sysconf("SC_CLK_TCK")) if hasattr(os, "sysconf") and os.name == "posix" else 100.0
        self._cpu_count = max(1, os.cpu_count() or 1)
        self._prev_sys_cpu: tuple[int, int] | None = None
        self._last_sys_cpu_pct: float | None = None
        self._prev_pid_ticks: dict[int, tuple[float, int]] = {}
        self._last_pid_cpu: dict[int, float] = {}
        # Prime baseline CPU tick counters so the very first status poll reports real CPU%
        self._sample_system_cpu()

    @staticmethod
    def sample_pid_rss_mb(pid: int) -> float | None:
        """Return VmRSS in MiB for a process ID without mutating CPU tick history."""
        if pid <= 0:
            return None
        status_txt = _read_text(f"/proc/{pid}/status")
        if status_txt is None:
            return None
        rss_kb = _parse_pid_rss_kb(status_txt)
        if rss_kb is None:
            return None
        return round(rss_kb / 1024.0, 1)

    def sample_pid(self, pid: int) -> dict[str, float | None]:
        """Return {'cpu_pct': float|None, 'mem_mb': float|None} for a process ID."""
        if pid <= 0:
            return {"cpu_pct": None, "mem_mb": None}

        mem_mb = self.sample_pid_rss_mb(pid)

        cpu_pct: float | None = None
        stat_txt = _read_text(f"/proc/{pid}/stat")
        if stat_txt is not None:
            ticks = _parse_pid_stat_ticks(stat_txt)
            if ticks is not None:
                now = time.monotonic()
                with self._lock:
                    prev = self._prev_pid_ticks.get(pid)
                    if prev is not None:
                        dt = now - prev[0]
                        dticks = ticks - prev[1]
                        if dt >= 0.15 and dticks >= 0:
                            cpu_pct = round(min(100.0 * self._cpu_count, (dticks / self._clk_tck) / dt * 100.0), 1)
                            self._last_pid_cpu[pid] = cpu_pct
                            self._prev_pid_ticks[pid] = (now, ticks)
                        else:
                            cpu_pct = self._last_pid_cpu.get(pid)
                    else:
                        self._prev_pid_ticks[pid] = (now, ticks)
                        cpu_pct = self._last_pid_cpu.get(pid)

        return {"cpu_pct": cpu_pct, "mem_mb": mem_mb}

    def prune_pids(self, live_pids: set[int]) -> None:
        with self._lock:
            for pid in list(self._prev_pid_ticks):
                if pid not in live_pids:
                    self._prev_pid_ticks.pop(pid, None)
                    self._last_pid_cpu.pop(pid, None)

    def _sample_system_cpu(self) -> float | None:
        txt = _read_text("/proc/stat")
        if txt is None:
            return None
        parsed = _parse_proc_stat_cpu(txt)
        if parsed is None:
            return None
        idle, total = parsed
        with self._lock:
            prev = self._prev_sys_cpu
            self._prev_sys_cpu = (idle, total)
            if prev is None:
                return self._last_sys_cpu_pct
            d_total = total - prev[1]
            d_idle = idle - prev[0]
            if d_total <= 0:
                return self._last_sys_cpu_pct
            pct = max(0.0, min(100.0, (1.0 - (d_idle / d_total)) * 100.0))
            self._last_sys_cpu_pct = round(pct, 1)
            return self._last_sys_cpu_pct

    def snapshot(
        self,
        *,
        hls_dir: Path,
        ffmpeg_pids: list[int],
        bandwidth: BandwidthMeter,
        ffmpeg_mem_mb: float | None = None,
    ) -> dict[str, Any]:
        sys_cpu = self._sample_system_cpu()

        # Memory: prefer container cgroup usage, fallback to host /proc/meminfo
        host_mem = _parse_meminfo_mb(_read_text("/proc/meminfo") or "")
        cg_mem = _read_cgroup_mem_mb()
        mem_used_mb: float | None = None
        mem_total_mb: float | None = None
        if cg_mem is not None:
            mem_used_mb = cg_mem[0]
            mem_total_mb = cg_mem[1] if cg_mem[1] is not None else (host_mem[1] if host_mem else None)
        elif host_mem is not None:
            mem_used_mb, mem_total_mb = host_mem

        # Proxy own RSS + ffmpeg children RSS (reuse pre-sampled ffmpeg RSS when provided)
        own_rss = self.sample_pid_rss_mb(os.getpid())
        if ffmpeg_mem_mb is not None:
            ff_rss_total = round(max(0.0, ffmpeg_mem_mb), 1)
        else:
            ff_mem_vals = [self.sample_pid_rss_mb(p) for p in ffmpeg_pids]
            ff_rss_total = round(sum(v for v in ff_mem_vals if v is not None), 1)
        proc_rss_mb: float | None = None
        if own_rss is not None:
            proc_rss_mb = round(own_rss + ff_rss_total, 1)

        # HLS tmpfs usage
        hls_used_mb = round(_dir_size_bytes(hls_dir) / (1024.0 * 1024.0), 1) if hls_dir.exists() else 0.0
        hls_total_mb: float | None = None
        try:
            if hls_dir.exists():
                du = shutil.disk_usage(hls_dir)
                hls_total_mb = round(du.total / (1024.0 * 1024.0), 1)
        except OSError:
            pass

        bw = bandwidth.snapshot()
        return {
            "cpu_pct": sys_cpu,
            "cpu_cores": self._cpu_count,
            "mem_used_mb": mem_used_mb,
            "mem_total_mb": mem_total_mb,
            "proc_rss_mb": proc_rss_mb,
            "hls_used_mb": hls_used_mb,
            "hls_total_mb": hls_total_mb,
            **bw,
        }
