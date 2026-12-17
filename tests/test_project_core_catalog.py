import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from board_manager import BoardManager
from project_core_settings import save_project_core


class ProjectCatalogTests(unittest.TestCase):
    def test_legacy_catalog_replaces_only_esp32_boards(self):
        class Service:
            config = 'config'
            cli = 'cli'

            def catalog(self):
                return {'config': {'directories': {'data': 'default', 'user': 'user'}},
                        'boards': [{'fqbn': 'esp32:esp32:old'}, {'fqbn': 'arduino:avr:uno'}]}

            def boards(self, configuration):
                self.configuration = configuration
                return [{'fqbn': 'esp32:esp32:legacy'}, {'fqbn': 'other:arch:board'}]

            def _with_classic(self, data, refresh):
                return data

        service = Service()
        manager = SimpleNamespace(service=service, core_version='2.0.17')
        with patch('board_manager.esp32_core_status', return_value={'available': True, 'data_root': 'legacy'}):
            data = BoardManager.project_catalog(manager)
        self.assertEqual([b['fqbn'] for b in data['boards']], ['arduino:avr:uno', 'esp32:esp32:legacy'])
        self.assertEqual(data['esp32_config']['directories']['data'], 'legacy')
        self.assertEqual(data['config']['directories']['data'], 'default')

    def test_missing_core_does_not_show_default_esp32_boards(self):
        service = SimpleNamespace(config='config', cli='cli',
            catalog=lambda: {'config': {}, 'boards': [{'fqbn': 'esp32:esp32:board'}]},
            _with_classic=lambda data, refresh: data)
        manager = SimpleNamespace(service=service, core_version='2.0.9')
        with patch('board_manager.esp32_core_status', return_value={'available': False}):
            data = BoardManager.project_catalog(manager)
        self.assertEqual(data['boards'], [])
        self.assertIsNone(data['esp32_config'])

    def test_core_change_with_non_esp32_board_reloads_catalog(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            save_project_core(project, '2.0.9')
            manager = SimpleNamespace(app=SimpleNamespace(project=project,
                config_data={'fqbn': 'arduino:avr:uno'}), core_version='3.3.11',
                service_key=('service',), reload_catalog=Mock())
            BoardManager.core_changed(manager)
            self.assertEqual(manager.core_version, '2.0.9')
            self.assertEqual(manager.catalog_key, (('service',), '2.0.9'))
            manager.reload_catalog.assert_called_once()

    def test_non_esp32_board_uses_default_configuration(self):
        manager = SimpleNamespace(catalog_data={'config': 'default', 'esp32_config': 'legacy'})
        self.assertEqual(BoardManager.board_configuration(manager, 'arduino:avr:uno'), 'default')
        self.assertEqual(BoardManager.board_configuration(manager, 'esp32:esp32:esp32'), 'legacy')
