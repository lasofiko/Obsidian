import json
from pathlib import Path
import tempfile
import unittest

from deploy_live import load_target


class ProductionTargetTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        env = self.root / ".env.live"
        env.touch(mode=0o600)
        raw, processed = self.root / "raw", self.root / "processed"
        raw.mkdir()
        processed.mkdir()
        self.target = dict(project="factscope-live", database="factscope_live",
                           volume="factscope-live_pgdata", env_file=str(env),
                           tender_input_dir=str(raw), msp_data_dir=str(processed), proxy=False)

    def load(self):
        (self.root / "target.json").write_text(json.dumps(self.target))
        return load_target(self.root)

    def test_explicit_live_target(self):
        self.assertEqual(self.load()["volume"], "factscope-live_pgdata")

    def test_demo_database_rejected(self):
        self.target["database"] = "factscope_demo"
        with self.assertRaises(ValueError):
            self.load()

    def test_verified_legacy_live_database_requires_explicit_opt_in(self):
        self.target.update(database="factscope_demo", allow_legacy_demo_database=True)
        self.assertEqual(self.load()["database"], "factscope_demo")

    def test_legacy_opt_in_cannot_select_another_volume(self):
        self.target.update(database="factscope_demo", allow_legacy_demo_database=True,
                           volume="factscope-public_pgdata")
        with self.assertRaises(ValueError):
            self.load()

    def test_legacy_opt_in_cannot_select_demo_project(self):
        self.target.update(database="factscope_demo", allow_legacy_demo_database=True,
                           project="factscope-public")
        with self.assertRaises(ValueError):
            self.load()

    def test_relative_data_path_rejected(self):
        self.target["msp_data_dir"] = "data/processed"
        with self.assertRaises(ValueError):
            self.load()

    def test_release_data_path_rejected(self):
        path = self.root / "releases" / "data"
        path.mkdir(parents=True)
        self.target["msp_data_dir"] = str(path)
        with self.assertRaises(ValueError):
            self.load()

    def test_insecure_env_file_rejected(self):
        Path(self.target["env_file"]).chmod(0o644)
        with self.assertRaises(ValueError):
            self.load()

    def test_proxy_choice_requires_boolean(self):
        self.target["proxy"] = "false"
        with self.assertRaises(ValueError):
            self.load()
