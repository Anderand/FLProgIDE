"""Verify editor-only display names for generated projects."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


def configure(editor):
    sys.path.insert(0, str(editor))
    from project_display import project_display_name
    return project_display_name


def workspace(root, index):
    container = root / 'projects/from-flprog' / ('20261207-120000-%08x' % index)
    project = container / 'prj_12'
    project.mkdir(parents=True)
    (container / 'handoff.json').write_text('{}', encoding='utf-8')
    (project / 'prj_12.ino').write_text('void setup() {}\nvoid loop() {}\n', encoding='utf-8')
    return project


def run_tests(editor):
    display_name = configure(editor)

    class DisplayNames(unittest.TestCase):
        def setUp(self):
            scratch = tempfile.TemporaryDirectory(prefix='0100_FLProg_Names_')
            self.addCleanup(scratch.cleanup)
            self.root = Path(scratch.name)

        def test_repeat_and_manual_projects(self):
            a, b = [workspace(self.root, index) for index in (1, 2)]
            self.assertEqual(display_name(self.root, a), 'pr.01')
            self.assertEqual(display_name(self.root, b), 'pr.02')
            self.assertEqual(display_name(self.root, a), 'pr.01')
            self.assertEqual(display_name(self.root, self.root / 'MySketch'), 'MySketch')
            self.assertTrue((a / 'prj_12.ino').is_file())

        def test_concurrent_distinct_and_duplicate_imports(self):
            a, b = [workspace(self.root, index) for index in (1, 2)]
            tasks = [
                subprocess.Popen([sys.executable, '-B', __file__, str(editor), str(self.root), str(project)],
                                 stdout=subprocess.PIPE, text=True)
                for project in (a, b, a)
            ]
            try:
                labels = [worker.communicate(timeout=15)[0].strip() for worker in tasks]
                self.assertEqual([worker.returncode for worker in tasks], [0, 0, 0])
                self.assertEqual(labels[0], labels[2])
                self.assertEqual(set(labels), {'pr.01', 'pr.02'})
            finally:
                for worker in tasks:
                    if worker.poll() is None:
                        worker.kill()
                        worker.wait()

        def test_over_99(self):
            from settings_store import save_settings
            a = workspace(self.root, 1)
            save_settings(self.root / 'config/project-display-numbers.json',
                          {'20261207-110000-00000001': 99})
            self.assertEqual(display_name(self.root, a), 'pr.100')

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(DisplayNames)
    return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1


if __name__ == '__main__':
    editor = Path(sys.argv[1]).resolve()
    if len(sys.argv) > 2:
        print(configure(editor)(Path(sys.argv[2]), Path(sys.argv[3])))
    else:
        sys.exit(run_tests(editor))
