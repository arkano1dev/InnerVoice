import unittest
from unittest.mock import patch

import gpu_resource_guard as guard


class GPUResourceGuardTests(unittest.TestCase):
    def test_admits_when_apu_has_sufficient_host_memory(self):
        stats = {"host_available_mb": 12000, "container_available_mb": 1500,
                 "gpu_used_mb": None, "gpu_total_mb": None}
        self.assertTrue(guard.check_gpu_admission(stats))

    def test_denies_when_host_memory_is_unknown(self):
        stats = {"host_available_mb": None, "container_available_mb": 4096,
                 "gpu_used_mb": None, "gpu_total_mb": None}
        self.assertFalse(guard.check_gpu_admission(stats))

    def test_denies_when_host_memory_is_below_reserve(self):
        stats = {"host_available_mb": 7000, "container_available_mb": 4096,
                 "gpu_used_mb": None, "gpu_total_mb": None}
        self.assertFalse(guard.check_gpu_admission(stats))

    def test_denies_when_container_headroom_is_low(self):
        stats = {"host_available_mb": 12000, "container_available_mb": 200,
                 "gpu_used_mb": None, "gpu_total_mb": None}
        self.assertFalse(guard.check_gpu_admission(stats))

    def test_denies_when_cgroup_headroom_is_unknown(self):
        stats = {"host_available_mb": 12000, "container_available_mb": None,
                 "gpu_used_mb": None, "gpu_total_mb": None}
        self.assertFalse(guard.check_gpu_admission(stats))

    def test_denies_when_global_rocm_memory_is_low(self):
        stats = {"host_available_mb": 12000, "container_available_mb": 2048,
                 "gpu_used_mb": 7000, "gpu_total_mb": 8192}
        self.assertFalse(guard.check_gpu_admission(stats))

    def test_admits_when_rocm_reports_sufficient_global_memory(self):
        stats = {"host_available_mb": 12000, "container_available_mb": 2048,
                 "gpu_used_mb": 1024, "gpu_total_mb": 8192}
        self.assertTrue(guard.check_gpu_admission(stats))

    @patch.object(guard, "get_vram_stats", return_value=(None, None))
    def test_resource_snapshot_uses_host_and_cgroup_when_rocm_stats_missing(self, _):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as root:
            Path(root, "memory.max").write_text(str(4 * 1024**3))
            Path(root, "memory.current").write_text(str(1024**3))
            meminfo = Path(root, "meminfo")
            meminfo.write_text("MemTotal: 16384000 kB\nMemAvailable: 12288000 kB\n")
            stats = guard.get_resource_stats(str(meminfo), root + "/")
        self.assertEqual(stats["host_available_mb"], 12000)
        self.assertEqual(stats["container_available_mb"], 3072)
        self.assertIsNone(stats["gpu_total_mb"])


if __name__ == "__main__":
    unittest.main()
