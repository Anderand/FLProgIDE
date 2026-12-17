import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))

import build_jobs


class BuildJobsTests(unittest.TestCase):
    def test_manual_request_is_exact_even_when_memory_is_low(self):
        with mock.patch.object(build_jobs, '_positive_cpu_count', return_value=4), \
                mock.patch.object(build_jobs, '_available_memory_mib', return_value=(1, 0)):
            plan = build_jobs.plan_jobs(7)
        self.assertEqual((plan.jobs, plan.requested, plan.cpu_count), (7, 7, 4))
        self.assertEqual((plan.available_mib, plan.commit_mib), (1, 0))

    def test_zero_uses_available_memory_budget_and_cpu_cap(self):
        with mock.patch.object(build_jobs, '_positive_cpu_count', return_value=8), \
                mock.patch.object(build_jobs, '_available_memory_mib', return_value=(6000, 4000)), \
                mock.patch.object(build_jobs.os, 'name', 'nt'):
            plan = build_jobs.plan_jobs(0)
        self.assertEqual(plan.jobs, 5)  # commit headroom limits the budget
        self.assertEqual(plan.requested, 0)

    def test_zero_at_budget_and_cpu_limit(self):
        with mock.patch.object(build_jobs, '_positive_cpu_count', return_value=3), \
                mock.patch.object(build_jobs, '_available_memory_mib', return_value=(1024 + 512 * 9, 9000)), \
                mock.patch.object(build_jobs.os, 'name', 'nt'):
            plan = build_jobs.plan_jobs()
        self.assertEqual(plan.jobs, 3)

    def test_typical_available_memory_uses_more_cores(self):
        with mock.patch.object(build_jobs, '_positive_cpu_count', return_value=28), \
                mock.patch.object(build_jobs, '_available_memory_mib', return_value=(5643, 12000)), \
                mock.patch.object(build_jobs.os, 'name', 'nt'):
            self.assertEqual(build_jobs.plan_jobs().jobs, 9)

    def test_memory_budget_boundaries(self):
        for memory, expected in ((0, 1), (1024, 1), (1535, 1), (1536, 1),
                                 (2047, 1), (2048, 2), (2560, 3)):
            with self.subTest(memory=memory), \
                    mock.patch.object(build_jobs, '_positive_cpu_count', return_value=28), \
                    mock.patch.object(build_jobs, '_available_memory_mib', return_value=(memory, memory)):
                self.assertEqual(build_jobs.plan_jobs().jobs, expected)

    def test_commit_zero_still_counts_as_a_valid_metric(self):
        with mock.patch.object(build_jobs, '_positive_cpu_count', return_value=8), \
                mock.patch.object(build_jobs, '_available_memory_mib', return_value=(32000, 0)), \
                mock.patch.object(build_jobs.os, 'name', 'nt'):
            plan = build_jobs.plan_jobs()
        self.assertEqual(plan.jobs, 1)

    def test_missing_memory_falls_back_to_two_jobs_or_less(self):
        with mock.patch.object(build_jobs, '_positive_cpu_count', return_value=12), \
                mock.patch.object(build_jobs, '_available_memory_mib', return_value=(None, None)):
            plan = build_jobs.plan_jobs()
        self.assertEqual(plan.jobs, 2)
        self.assertEqual(plan.available_mib, None)

    def test_missing_memory_respects_one_cpu(self):
        with mock.patch.object(build_jobs, '_positive_cpu_count', return_value=1), \
                mock.patch.object(build_jobs, '_available_memory_mib', return_value=(None, None)):
            self.assertEqual(build_jobs.plan_jobs().jobs, 1)

    def test_process_cpu_count_is_preferred_and_host_count_is_fallback(self):
        with mock.patch.object(build_jobs.os, 'process_cpu_count', create=True, return_value=2), \
                mock.patch.object(build_jobs.os, 'cpu_count', return_value=16):
            self.assertEqual(build_jobs._positive_cpu_count(), 2)
        with mock.patch.object(build_jobs.os, 'process_cpu_count', create=True, return_value=None), \
                mock.patch.object(build_jobs.os, 'cpu_count', return_value=5):
            self.assertEqual(build_jobs._positive_cpu_count(), 5)

    def test_windows_global_memory_status_ex_values_and_api_failure(self):
        class FakeFunction:
            def __call__(self, pointer):
                status = build_jobs.ctypes.cast(
                    pointer, build_jobs.ctypes.POINTER(build_jobs._MemoryStatusEx)
                ).contents
                status.ullAvailPhys = 777 * build_jobs._MIB
                status.ullAvailPageFile = 0
                return True

        function = FakeFunction()
        class FakeKernel32:
            GlobalMemoryStatusEx = function

        with mock.patch.object(build_jobs.ctypes, 'WinDLL', return_value=FakeKernel32(), create=True):
            self.assertEqual(build_jobs._windows_memory_mib(), (777, 0))
        self.assertIs(function.restype, build_jobs.ctypes.c_int)
        with mock.patch.object(build_jobs.ctypes, 'WinDLL', side_effect=OSError, create=True):
            self.assertEqual(build_jobs._windows_memory_mib(), (None, None))

    def test_localized_summary_has_actual_jobs_cpu_and_memory(self):
        plan = build_jobs.JobPlan(3, 0, 6, 4096, 8192)
        ru = build_jobs.format_jobs(plan, 'ru')
        en = build_jobs.format_jobs(plan, 'en')
        self.assertIn('Авто · потоков 3 из 6', ru)
        self.assertIn('свободно ОЗУ 4096 МиБ', ru)
        self.assertIn('доступно для выделения 4096 МиБ', ru)
        self.assertIn('Auto · jobs 3 of 6', en)
        self.assertIn('free RAM 4096 MiB', en)
        self.assertIn('available to allocate 4096 MiB', en)
        unknown = build_jobs.format_jobs(build_jobs.JobPlan(2, 0, 4, None, None), 'en')
        self.assertIn('memory unknown', unknown)

    def test_oom_recognizes_explicit_gnu_host_memory_errors(self):
        cases = (
            'c:/toolchain/bin/cc1plus.exe: out of memory allocating 12345 bytes',
            'g++: fatal error: virtual memory exhausted: Cannot allocate memory',
            '/usr/bin/ld: cannot allocate memory',
            'gcc: error: The paging file is too small for this operation to complete',
            'arm-none-eabi-g++.exe: cc1plus: virtual memory exhausted: Cannot allocate memory',
            'xtensa-esp32-elf-gcc.exe: out of memory allocating 1024 bytes',
            'virtual memory exhausted: Cannot allocate memory',
        )
        for line in cases:
            with self.subTest(line=line):
                self.assertTrue(build_jobs.is_host_oom(line))

    def test_oom_does_not_match_target_capacity_or_source_errors(self):
        cases = (
            'region `FLASH` overflowed by 1234 bytes',
            'Sketch uses 90% of program storage space. Maximum is 100%.',
            'fatal error: expected ; before } token',
            'out of memory allocating failed in user variable',
            'ld: region RAM overflowed by 32 bytes',
            '  44 | printf("cc1plus.exe: out of memory allocating 64 bytes");',
            'sketch.ino:44:2: error: #error "cc1plus.exe: out of memory allocating 64 bytes"',
        )
        for line in cases:
            with self.subTest(line=line):
                self.assertFalse(build_jobs.is_host_oom(line))

    def test_negative_request_rejected(self):
        with self.assertRaises(ValueError):
            build_jobs.plan_jobs(-1)


if __name__ == '__main__':
    unittest.main()
