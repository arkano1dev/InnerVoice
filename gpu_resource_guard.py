"""Conservative ROCm admission checks for discrete GPUs and shared-memory APUs."""
import logging
import re
import subprocess

logger = logging.getLogger(__name__)


def get_vram_stats():
    """Return global ROCm memory usage, or (None, None) when unavailable."""
    try:
        result = subprocess.run(
            ["rocm-smi", "--showmemuse"], capture_output=True, text=True,
            timeout=5, check=False,
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                match = re.search(r"(\d+)\s*MiB\s*/\s*(\d+)\s*MiB", line, re.I)
                if match:
                    return int(match.group(1)), int(match.group(2))
    except (OSError, subprocess.SubprocessError) as error:
        logger.debug("Global ROCm memory query unavailable: %s", error)
    return None, None


def get_resource_stats(meminfo_path="/proc/meminfo", cgroup_root="/sys/fs/cgroup/"):
    """Read host RAM, container memory headroom and global ROCm memory."""
    stats = {"host_available_mb": None, "container_available_mb": None,
             "gpu_used_mb": None, "gpu_total_mb": None}
    try:
        with open(meminfo_path, encoding="ascii") as stream:
            for line in stream:
                if line.startswith("MemAvailable:"):
                    stats["host_available_mb"] = int(line.split()[1]) // 1024
                    break
    except (OSError, ValueError, IndexError):
        pass
    try:
        with open(cgroup_root + "memory.max", encoding="ascii") as stream:
            limit = stream.read().strip()
        with open(cgroup_root + "memory.current", encoding="ascii") as stream:
            current = int(stream.read().strip())
        if limit != "max":
            stats["container_available_mb"] = max(0, (int(limit) - current) // (1024 * 1024))
    except (OSError, ValueError):
        pass
    stats["gpu_used_mb"], stats["gpu_total_mb"] = get_vram_stats()
    return stats


def check_gpu_admission(stats, min_host_available_mb=8192,
                        min_cgroup_available_mb=512, min_rocm_free_mb=1536, shared_gpu_memory=False):
    """Fail closed on unknown host RAM; use host RAM for APUs with shared graphics memory."""
    host_free = stats.get("host_available_mb")
    if host_free is None:
        logger.error("GPU admission denied: host MemAvailable could not be read")
        return False
    if host_free < min_host_available_mb:
        logger.warning("GPU admission denied: host available RAM %s MiB < %s MiB",
                       host_free, min_host_available_mb)
        return False
    container_free = stats.get("container_available_mb")
    if container_free is None:
        logger.error("GPU admission denied: cgroup memory headroom could not be measured")
        return False
    if container_free < min_cgroup_available_mb:
        logger.warning("GPU admission denied: container headroom %s MiB < %s MiB",
                       container_free, min_cgroup_available_mb)
        return False
    used, total = stats.get("gpu_used_mb"), stats.get("gpu_total_mb")
    # Radeon 780M is an APU iGPU: its graphics allocation comes from host RAM,
    # and rocm-smi's dedicated VRAM counter is not a valid UMA admission signal.
    if not shared_gpu_memory and used is not None and total is not None and total - used < min_rocm_free_mb:
        logger.warning("GPU admission denied: ROCm free memory %s MiB < %s MiB",
                       total - used, min_rocm_free_mb)
        return False
    if shared_gpu_memory:
        logger.info("Shared GPU memory profile: using host/cgroup RAM as the graphics-memory guard")
    elif used is None or total is None:
        logger.info("ROCm global VRAM stats unavailable; using shared host/cgroup RAM guard")
    return True
