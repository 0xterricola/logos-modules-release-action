"""Exercise the actual inline workflow scripts with disposable local release assets."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest


WORKFLOW = (Path(__file__).resolve().parents[1] / ".github/workflows/rebuild-index.yml").read_text()


def script_for(name):
    step = WORKFLOW.split(f"      - name: {name}\n", 1)[1].split("\n      - name:", 1)[0]
    body = step.split("          set -euo pipefail\n", 1)[1]
    lines = []
    for line in body.splitlines():
        if line and not line.startswith(" " * 10):
            break
        lines.append(line)
    return "set -euo pipefail\n" + textwrap.dedent("\n".join(lines)) + "\n"


class TestIndexWorkflow(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.prev = self.path / "_prev"
        self.prev.mkdir()
        self.index = {"schemaVersion": 2, "repositoryName": "demo", "generatedAt": "old",
                      "packages": [{"name": "wallet", "versions": [{"sha256": "old-hash", "urls": ["old-url"]}]}]}
        self.remote = self.path / "remote"
        self.remote.mkdir()
        self.env = dict(os.environ, GITHUB_OUTPUT=str(self.path / "output"), REPO="example/catalog",
                        PATH=f"{self.path}:{os.environ['PATH']}", FAKE_REMOTE=str(self.remote))
        # Fake the public release service. All uploads are non-clobber.
        gh = self.path / "gh"
        gh.write_text('''#!/usr/bin/env python3
import json, os, pathlib, shutil, sys
args=sys.argv[1:]; remote=pathlib.Path(os.environ['FAKE_REMOTE'])
with open(remote/'calls', 'a') as f: f.write(json.dumps(args)+'\\n')
if args[0]=='api':
    fault=os.environ.get('API_ERROR')
    if fault:
        print('gh: simulated error (HTTP '+fault+')', file=sys.stderr); sys.exit(1)
    if '--paginate' in args:
        if os.environ.get('ASSET_ERROR'): sys.exit(1)
        print(json.dumps([[{'name':p.name} for p in remote.iterdir() if p.name!='calls']]))
    else: print(json.dumps({'id':123, 'assets':[]}))
    sys.exit(0)
if args[:2]==['release','download']:
    if os.environ.get('DOWNLOAD_ERROR'): sys.exit(1)
    pattern=args[args.index('--pattern')+1]; dest=pathlib.Path(args[args.index('--dir')+1]); dest.mkdir(exist_ok=True)
    files=list(remote.glob(pattern))
    if not files: sys.exit(1)
    for fg in files: shutil.copyfile(fg,dest/fg.name)
    sys.exit(0)
if args[:2]==['release','upload']:
    assert '--clobber' not in args
    fg=pathlib.Path(args[-1]); dst=remote/fg.name
    if dst.exists() or os.environ.get('UPLOAD_ERROR'): sys.exit(1)
    shutil.copyfile(fg,dst); sys.exit(0)
sys.exit(2)
''')
        gh.chmod(0o755)

    def write(self, path, index):
        path.write_text(json.dumps(index, indent=2))

    def stage(self, candidate, previous=True):
        if previous:
            self.write(self.prev / "index.json", self.index)
            (self.prev / "index.valid").touch()
        self.write(self.path / "index.json", candidate)
        self.run_step("Stage changed index and icons")
        return dict(line.split("=", 1) for line in (self.path / "output").read_text().splitlines())

    def run_step(self, name, ok=True, **overrides):
        proc = subprocess.run(["bash", "-c", script_for(name)], cwd=self.path,
                              env=dict(self.env, **overrides), capture_output=True, text=True)
        self.assertEqual(proc.returncode == 0, ok, proc.stdout + proc.stderr)
        return proc

    def calls(self):
        f = self.remote / "calls"
        return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []

    def test_timestamp_only_is_noop(self):
        (self.prev / "icon.png").write_bytes(b"same")
        (self.path / "icon.png").write_bytes(b"same")
        candidate = dict(reversed(list(dict(self.index, generatedAt="new").items())))
        self.assertEqual(self.stage(candidate), {"index_changed": "false", "staged_icons": "0"})
        self.assertEqual((self.path / "index.json").read_bytes(), (self.prev / "index.json").read_bytes())

    def test_real_change_publishes(self):
        candidate = json.loads(json.dumps(self.index))
        candidate["packages"][0]["versions"][0]["sha256"] = "new-hash"
        self.assertEqual(self.stage(candidate)["index_changed"], "true")
        self.assertEqual(json.loads((self.path / "index.json").read_text()), candidate)

    def test_unpublish_publishes(self):
        self.assertEqual(self.stage(dict(self.index, packages=[]))["index_changed"], "true")

    def test_missing_icon_without_index_replacement(self):
        (self.path / "icon.png").write_bytes(b"new")
        self.assertEqual(self.stage(dict(self.index, generatedAt="new")), {"index_changed": "false", "staged_icons": "1"})
        self.assertEqual((self.path / "_upload/icon.png").read_bytes(), b"new")

    def test_new_catalog_publishes(self):
        self.assertEqual(self.stage(self.index, previous=False)["index_changed"], "true")

    def test_existing_release_backup(self):
        self.write(self.remote / "index.json", self.index)
        (self.remote / "icon.png").write_bytes(b"icon")
        self.run_step("Download the previous index")
        self.assertTrue((self.prev / "index.valid").exists())
        self.assertEqual((self.prev / "icon.png").read_bytes(), b"icon")

    def test_missing_index_release(self):
        self.run_step("Download the previous index", API_ERROR="404")
        self.assertFalse((self.prev / "index.valid").exists())

    def test_metadata_error_fails_closed(self):
        self.run_step("Download the previous index", ok=False, API_ERROR="503")

    def test_asset_listing_error_fails_closed(self):
        self.run_step("Download the previous index", ok=False, ASSET_ERROR="1")

    def test_backup_download_error_fails_closed(self):
        self.write(self.remote / "index.json", self.index)
        self.run_step("Download the previous index", ok=False, DOWNLOAD_ERROR="1")
        self.assertFalse((self.prev / "index.valid").exists())

    def test_invalid_previous_index_not_reused(self):
        (self.remote / "index.json").write_text("this is not JSON")
        self.run_step("Download the previous index")
        self.assertFalse((self.prev / "index.valid").exists())

    def prepare_recovery(self):
        self.write(self.prev / "index.json", self.index)
        (self.prev / "index.valid").touch()
        self.write(self.path / "index.json", dict(self.index, packages=[]))

    def test_restore_missing_index_and_fail_run(self):
        self.prepare_recovery()
        proc = self.run_step("Recover previous index after failed replacement", ok=False)
        self.assertIn("restored and verified", proc.stdout)
        self.assertEqual((self.remote / "index.json").read_bytes(), (self.prev / "index.json").read_bytes())
        self.assertEqual(sum(c[:2] == ["release", "upload"] for c in self.calls()), 1)

    def test_surviving_new_index_is_not_overwritten(self):
        self.prepare_recovery()
        (self.remote / "index.json").write_bytes((self.path / "index.json").read_bytes())
        self.run_step("Recover previous index after failed replacement", ok=False)
        self.assertEqual((self.remote / "index.json").read_bytes(), (self.path / "index.json").read_bytes())
        self.assertFalse(any(c[:2] == ["release", "upload"] for c in self.calls()))

    def test_unknown_existing_index_is_not_overwritten(self):
        self.prepare_recovery()
        (self.remote / "index.json").write_bytes(b"other")
        self.run_step("Recover previous index after failed replacement", ok=False)
        self.assertEqual((self.remote / "index.json").read_bytes(), b"other")
        self.assertFalse(any(c[:2] == ["release", "upload"] for c in self.calls()))

    def test_recovery_upload_failure_is_visible(self):
        self.prepare_recovery()
        proc = self.run_step("Recover previous index after failed replacement", ok=False, UPLOAD_ERROR="1")
        self.assertIn("unable to restore", proc.stdout)
        self.assertFalse((self.remote / "index.json").exists())

    def test_no_backup_does_not_upload(self):
        self.run_step("Recover previous index after failed replacement", ok=False)
        self.assertEqual(self.calls(), [])

    def test_workflow_gates(self):
        self.assertRegex(WORKFLOW, r'(?m)^  cancel-in-progress: false$')
        self.assertIn("if: steps.stage.outputs.index_changed == 'true'", WORKFLOW)
        self.assertLess(WORKFLOW.index("- name: Publish changed icon assets"), WORKFLOW.index("- name: Replace the `index` release asset"))
        self.assertIn("github.event_name != 'schedule' && inputs.full_rebuild != true", WORKFLOW)
        self.assertIn('!cancelled() && steps.publish-index.outcome', WORKFLOW)


if __name__ == "__main__":
    unittest.main()
