import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from . import components


class ComponentProfileTests(unittest.TestCase):
    def test_recipe_and_its_dependencies_follow_the_selected_os(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'components.toml').write_text('''
[[component]]
id = "Stage"
[[component]]
id = "Platform"
[[component]]
id = "Battery"
revision = "original"
dependencies = ["Stage"]
build = ["late.py"]
[component.os_overrides.darwin24]
revision = "native"
dependencies = ["Platform"]
build = ["builtin.py"]
''')
            for profile, dep, recipe, rev in [('darwin24', 'Platform', 'builtin.py', 'native'),
                                               ('darwin23', 'Stage', 'late.py', 'original')]:
                with self.subTest(profile=profile):
                    ctx = SimpleNamespace(root=root, board={'board': {'os_profile': profile},
                                                            'components': {'include': ['Battery']}})
                    dependency, battery = components.selected(ctx)
                    self.assertEqual(dependency['id'], dep)
                    self.assertEqual(battery['build'], [recipe])
                    self.assertEqual(battery['revision'], rev)
