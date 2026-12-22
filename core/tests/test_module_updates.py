"""Offline deployment tests. No real network, systemctl, or customer data."""
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

import deploy
from core import module_updates as u


def archive(name, files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for path, data in files.items():
            z.writestr(f"{name}/{path}", data)
    return out.getvalue()


class ModuleUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.name = "holdboost_module"
        self.path = self.root / "modules" / self.name
        self.path.mkdir(parents=True)
        self.repo = u.SOURCES[self.name]
        self.write("__init__.py", 'VERSION = "old"\n')
        self.write("old.py", "x = 1")
        self.write("module_settings/config.json", '{"api_key":"never-leak"}')
        self.write("module_data/deals.json", '{"deal":"paid"}')
        self.payload = archive(self.name, {"__init__.py": 'VERSION = "new"\n', "new.py": "x = 2"})
        self.manifest = {"schema": 1, "module": self.name, "version": "1.1.0",
                         "sha256": hashlib.sha256(self.payload).hexdigest()}
        self.api = deploy
        for key, value in (("active", Mock(return_value=True)), ("run", Mock(return_value="123")), ("healthy", Mock())):
            patcher = patch.object(deploy, key, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.runtime = patch.object(u, "runtime_ok", Mock())
        self.runtime.start(); self.addCleanup(self.runtime.stop)
        self.fetch = patch.object(u, "fetch_manifest", side_effect=lambda *a: (
            "a"*40, Path("mock"), json.dumps(self.manifest).encode()))
        self.fetch = self.fetch.start(); self.addCleanup(patch.stopall)
        self.blob = patch.object(u, "read_blob", side_effect=lambda *a: self.payload).start()
        self.state = u.state_dir(self.root, self.name)
        self.core_previous = {"files": [f"modules/{self.name}/__init__.py", f"modules/{self.name}/old.py"]}

    def write(self, name, data):
        p = self.path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(data)

    def update(self):
        u.update_one(self.root, self.name, self.api, True, self.core_previous)

    def assert_private(self):
        self.assertIn("never-leak", (self.path/"module_settings/config.json").read_text())
        self.assertEqual((self.path/"module_data/deals.json").read_text(), '{"deal":"paid"}')

    def test_opt_in_required(self):
        self.update()
        self.fetch.assert_not_called()
        self.api.run.assert_not_called()

    def test_enable_and_atomic_update(self):
        u.set_preference(self.root,self.name,"on")
        self.update()
        self.assertEqual((self.path/"new.py").read_text(),"x = 2")
        self.assertFalse((self.path/"old.py").exists())
        self.assert_private()
        self.assertEqual(u.status(self.root,self.name)["installed"],"1.1.0")
        self.assertFalse((self.state/"transaction.json").exists())
        self.api.run.assert_any_call("systemctl","stop",deploy.SERVICE)
        self.api.run.reset_mock()
        self.update()
        self.api.run.assert_not_called()

    def test_no_restart_if_byte_identical(self):
        self.payload = archive(self.name, {"__init__.py": 'VERSION = "old"\n', "old.py": "x = 1"})
        self.manifest["sha256"]=hashlib.sha256(self.payload).hexdigest()
        u.set_preference(self.root,self.name,"on");self.update()
        self.api.run.assert_not_called()
        self.assertEqual(u.status(self.root,self.name)["installed"],"1.1.0")

    def test_checked_only_when_off(self):
        u.set_preference(self.root,self.name,"check");self.update()
        self.assertEqual(u.status(self.root,self.name)["latest"],"1.1.0")
        self.blob.assert_not_called()
        self.fetch.reset_mock();self.update();self.fetch.assert_not_called()

    def test_manual_install_when_off(self):
        u.set_preference(self.root,self.name,"install");self.update()
        self.assertTrue((self.path/"new.py").exists())
        self.assertFalse(u.preferences(self.root,self.name)["enabled"])

    def test_delete_not_restored(self):
        u.set_preference(self.root,self.name,"on")
        self.path.rename(self.root/"archived")
        self.update()
        self.fetch.assert_not_called()
        self.assertFalse(self.path.exists())
        self.assertTrue(u.external_path(self.root,f"modules/{self.name}/__init__.py"))

    def test_rollback_on_failed_health(self):
        u.set_preference(self.root,self.name,"on")
        self.api.healthy.side_effect=ValueError("startup failed")
        self.update()
        self.assertEqual((self.path/"__init__.py").read_text(),'VERSION = "old"\n')
        self.assertTrue((self.path/"old.py").exists())
        self.assertFalse((self.path/"new.py").exists())
        self.assert_private()
        self.assertEqual(u.read(self.state/"failed.json")["commit"],self.manifest["sha256"])
        self.api.run.reset_mock();self.update();self.api.run.assert_not_called()

    def test_mismatch_digest_no_write(self):
        self.manifest["sha256"]="b"*64
        u.set_preference(self.root,self.name,"on");self.update()
        self.api.run.assert_not_called()
        self.assertIn("Контрольная сумма",u.status(self.root,self.name)["message"])

    def test_dependency_changes_blocked(self):
        self.payload=archive(self.name,{"__init__.py":"pass","requirements.txt":"new==1"})
        self.manifest["sha256"]=hashlib.sha256(self.payload).hexdigest()
        u.set_preference(self.root,self.name,"on");self.update()
        self.api.run.assert_not_called()
        self.assertIn("зависимости",u.status(self.root,self.name)["message"])

    def test_disabled_module_persisted(self):
        self.assertTrue(u.enabled_on_start(self.root,self.name))
        u.save_enabled(self.root,self.name,False)
        self.assertFalse(u.enabled_on_start(self.root,self.name))
        u.set_preference(self.root,self.name,"on");self.update()
        self.assertFalse(u.enabled_on_start(self.root,self.name))

    def test_bad_archive_paths(self):
        for relative in ("../escape.py", "module_settings/config.json", ".env",
                         "module_data/history.json", "bad\\name.py"):
            with self.subTest(relative=relative):
                blob=archive(self.name,{"__init__.py":"pass",relative:"bad"})
                with tempfile.TemporaryDirectory() as d:
                    with self.assertRaises(ValueError):
                        u.unpack(blob,self.name,Path(d),hashlib.sha256(blob).hexdigest())

    def test_malformed_manifest_and_version(self):
        for bad in ({"schema":True},{"version":"1.0.0-rc"},{"module":"different"},{"sha256":"1"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                u.validate_manifest(json.dumps({**self.manifest,**bad}),self.name)

    def test_downgrade_and_changed_archive_same_version_rejected(self):
        u.set_preference(self.root,self.name,"on");self.update()
        self.api.run.reset_mock()
        self.manifest["version"]="1.0.0";self.update()
        self.api.run.assert_not_called()
        self.manifest["version"]="1.1.0";self.manifest["sha256"]="b"*64;self.update()
        self.api.run.assert_not_called()

    def test_other_modules_unaffected(self):
        extra=self.root/"modules"/"other";extra.mkdir()
        (extra/"__init__.py").write_text("pass")
        self.assertFalse(u.external_path(self.root,"modules/other/__init__.py"))
        with self.assertRaises(ValueError):u.set_preference(self.root,"other","on")
        (extra/"module_update_source.json").write_text('{"repository":"evil/other"}')
        self.assertIsNone(u.source_for(self.root,"other"))
        (extra/"module_update_source.json").write_text('{"repository":"vort1xxx/other"}')
        self.assertEqual(u.source_for(self.root,"other"),"vort1xxx/other")
        u.set_preference(self.root,"other","on")
        (extra/"module_update_source.json").write_text('{"repository":"vort1xxx/other-replaced"}')
        self.fetch.reset_mock()
        u.update_one(self.root,"other",self.api,True)
        self.fetch.assert_not_called()

    def test_stopped_bot_does_not_update(self):
        self.api.active.return_value=False
        u.set_preference(self.root,self.name,"on");self.update()
        self.api.run.assert_not_called()
        self.assertFalse((self.path/"new.py").exists())

    def test_external_path_excludes_bundled_even_if_removed(self):
        self.path.rename(self.root/"old_removed")
        self.assertTrue(u.external_path(self.root,"modules/holdboost_module/__init__.py"))
        self.assertTrue(u.external_path(self.root,"modules/twofa_module/meta.py"))
        self.assertFalse(u.external_path(self.root,"core/handlers.py"))

    def test_no_preference_on_removed_module(self):
        self.path.rename(self.root/"old_removed")
        with self.assertRaises(ValueError):
            u.set_preference(self.root,self.name,"on")

    def test_ui_module_page_has_individual_toggle(self):
        import uuid
        from types import SimpleNamespace
        from tgbot.templates import module_page
        m = SimpleNamespace(uuid=uuid.uuid4(), _dir_name=self.name, enabled=True,
                            meta=SimpleNamespace(name="holdboost", version="0.1", description="test"))
        with patch.object(u, "ROOT", self.root), patch.object(module_page, "get_module_by_uuid", return_value=m):
            rows = module_page.module_page_kb(m.uuid).inline_keyboard
            actions = [b.callback_data for row in rows for b in row]
            self.assertIn(f"modupd:on:{m.uuid}", actions)
            self.assertIn(f"modupd:install:{m.uuid}", actions)
            self.assertIn(f"moddelete:{m.uuid}", actions)
            self.assertTrue(all(len(a.encode()) <= 64 for a in actions))
            u.set_preference(self.root,self.name,"on")
            actions = [b.callback_data for row in module_page.module_page_kb(m.uuid).inline_keyboard for b in row]
            self.assertIn(f"modupd:off:{m.uuid}", actions)
            self.assertIn(self.repo, module_page.module_page_text(m.uuid))

    def test_runtime_requires_loaded_module_in_correct_pid(self):
        path = self.root / "bot_data/module_runtime.json"
        u.write(path, {"pid":123, "loaded":[self.name]})
        # The instance patch of runtime_ok is deliberately bypassed for direct validation.
        self.runtime.stop()
        u.runtime_ok(self.root, self.api, self.name)
        u.write(path, {"pid":123, "loaded":[]})
        with self.assertRaises(ValueError):
            u.runtime_ok(self.root,self.api,self.name)
