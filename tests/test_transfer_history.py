import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))

from flprog_transfer import tree_fingerprint
from transfer_history import scan_transfer_history, verify_transfer_copy


class TransferHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / 'work-root'
        self.container = self.root / 'projects' / 'from-flprog'
        self.container.mkdir(parents=True)

    def tearDown(self):
        self.temporary.cleanup()

    def make_copy(self, workspace_name, project_name, accepted, modified=False, created=None):
        workspace = self.container / workspace_name
        project = workspace / project_name
        project.mkdir(parents=True)
        sketch = project / (project_name + '.ino')
        sketch.write_text('void setup() {}\n', encoding='utf-8')
        original_files = tree_fingerprint(project)
        record = {'project': str(sketch), 'accepted': accepted,
                  'created_at_ns': created or time.time_ns(), 'files': original_files}
        (workspace / 'handoff.json').write_text(json.dumps(record), encoding='utf-8')
        if modified:
            sketch.write_text('void setup() { int changed = 1; }\n', encoding='utf-8')
        return sketch, workspace

    def test_lists_accepted_unconfirmed_and_user_modified_copies(self):
        self.make_copy('20261212-101010-abcdef01', 'prj_1', True, created=100)
        self.make_copy('20261212-101020-abcdef02', 'prj_2', False, created=200)
        self.make_copy('20261212-101030-abcdef03', 'prj_3', True, modified=True, created=300)

        rows = scan_transfer_history(self.root)
        self.assertEqual({row['name']: row['status'] for row in rows}, {
            'prj_1': 'Принят', 'prj_2': 'Не подтверждён', 'prj_3': 'Изменён пользователем'})
        self.assertEqual([row['name'] for row in rows], ['prj_3', 'prj_2', 'prj_1'])

    def test_open_verification_rechecks_copy_without_writing(self):
        sketch, workspace = self.make_copy('20261212-101010-abcdef01', 'prj_7', False)
        before = sketch.read_bytes()
        result = verify_transfer_copy(self.root, sketch)
        self.assertEqual(result['project'], str(sketch.resolve()))
        self.assertEqual(result['status'], 'Не подтверждён')
        self.assertEqual(sketch.read_bytes(), before)
        self.assertTrue((workspace / 'handoff.json').is_file())

    def test_rejects_outside_path_and_wrong_primary_name(self):
        sketch, _workspace = self.make_copy('20261212-101010-abcdef01', 'prj_8', True)
        outside = self.root / 'projects' / 'other' / 'other.ino'
        outside.parent.mkdir()
        outside.write_text('void setup() {}\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            verify_transfer_copy(self.root, outside)
        wrong = sketch.with_name('other.ino')
        wrong.write_text('void setup() {}\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            verify_transfer_copy(self.root, wrong)

    def test_skips_unowned_or_invalid_workspace_and_does_not_visit_sibling_projects(self):
        self.make_copy('20261212-101010-abcdef01', 'prj_9', True)
        unrelated = self.root / 'projects' / 'user-project'
        unrelated.mkdir()
        (unrelated / 'private.ino').write_text('private', encoding='utf-8')
        (self.container / 'arbitrary-folder').mkdir()
        self.assertEqual([row['name'] for row in scan_transfer_history(self.root)], ['prj_9'])
        self.assertEqual((unrelated / 'private.ino').read_text(encoding='utf-8'), 'private')


if __name__ == '__main__':
    unittest.main()
