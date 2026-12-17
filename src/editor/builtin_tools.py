"""Provide Arduino CLI's bundled utilities without a first-run download."""
import shutil
import tempfile
from pathlib import Path


BUNDLED_TOOLS = (
    ('ctags', '5.8-arduino11'),
    ('ctags', '5.8-arduino12'),
    ('dfu-discovery', '0.1.2'),
    ('mdns-discovery', '1.0.12'),
    ('mdns-discovery', '1.1.0'),
    ('serial-discovery', '1.4.3'),
    ('serial-discovery', '1.5.2'),
    ('serial-monitor', '0.15.0'),
)


def prepare_builtin_tools(root, packages_dir):
    """Copy only missing versions to the active CLI data directory.

    Stage each complete version beside its destination, then rename it so an
    interrupted copy cannot leave a partially installed tool. Existing versions
    are kept, including any newer versions installed by the customer.
    """
    bundle = Path(root) / 'tools/arduino-builtin/tools'
    if not bundle.is_dir():
        # Source-only development checkouts and earlier packages still work.
        return
    for name, version in BUNDLED_TOOLS:
        source = bundle / name / version
        target = Path(packages_dir) / 'builtin/tools' / name / version
        if target.is_dir():
            continue
        if not (source / (name + '.exe')).is_file():
            raise ValueError('В комплекте FLP2 отсутствует инструмент %s %s. '
                             'Распакуйте архив полностью.' % (name, version))
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.flp2-builtin-', dir=str(target.parent)) as temporary:
            staged = Path(temporary) / version
            shutil.copytree(str(source), str(staged))
            try:
                staged.rename(target)
            except FileExistsError:
                # Another FLP2 window may have installed the same version.
                if not target.is_dir():
                    raise
