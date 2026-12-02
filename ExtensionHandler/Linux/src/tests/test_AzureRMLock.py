import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

SOURCE_DIR = Path(__file__).resolve().parents[1]
TIMEOUT = 15
RUN_HANDLER = r"""
import fcntl
import os
import sys
from pathlib import Path

import AzureRM

os.chdir(sys.argv[1])
sys.argv = ["AzureRM.py", sys.argv[2]]
AzureRM.pre_validation_checks = lambda: None
AzureRM.waagent.Log = AzureRM.waagent.Error = AzureRM.waagent.LoggerInit = AzureRM.Util.LoggerInit = lambda *_: None

if sys.argv[1] != "-enable":
    flock = fcntl.flock

    def notify_before_wait(lock, flags):
        if not flags & fcntl.LOCK_NB:
            print("waiting for handler lock", flush=True)
        flock(lock, flags)

    fcntl.flock = notify_before_wait

def download(url, target):
    script = 'case "$1" in hold) read -r ;; fail) exit 7 ;; esac\nexit 0\n'
    Path(target).write_text(script if url.endswith("/enableagent.sh") else "test archive")

def launch_bootstrap(*args, **kwargs):
    process = popen(*args, **kwargs)
    print(os.getpid(), process.pid, flush=True)
    return process

popen = AzureRM.subprocess.Popen
AzureRM.subprocess.Popen = launch_bootstrap
AzureRM.Util.url_retrieve = download
AzureRM.main()
"""


@unittest.skipUnless(sys.platform.startswith("linux"), "uses the Linux handler and real process signals")
class TestAzureRMLock(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "handler-1"
        for folder in ("config", "log", "status"):
            (self.root / folder).mkdir(parents=True)
        (self.root / "HandlerEnvironment.json").write_text(
            json.dumps(
                [
                    {
                        "name": "handler",
                        "version": "1",
                        "handlerEnvironment": {
                            "configFolder": str(self.root / "config"),
                            "logFolder": str(self.root / "log"),
                            "statusFolder": str(self.root / "status"),
                            "heartbeatFile": str(self.root / "heartbeat"),
                        },
                    }
                ]
            )
        )
        self.lock = self.root / ".agent.azurerm.lock"

    def settings(self, sequence, action):
        path = self.root / "config" / ("{}.settings".format(sequence))
        public = {
            "isPipelinesAgent": True,
            "agentDownloadUrl": "https://example.invalid/agent.tar.gz",
            "agentFolder": str(self.root / "agent"),
            "enableScriptDownloadUrl": "https://example.invalid/enableagent.sh",
            "enableScriptParameters": action,
        }
        path.write_text(json.dumps({"runtimeSettings": [{"handlerSettings": {"publicSettings": public, "protectedSettings": "test"}}]}))
        return path

    def status(self, sequence=7):
        return self.root / "status" / ("{}.status".format(sequence))

    def start_handler(self, operation="-enable"):
        return subprocess.Popen(
            [sys.executable, "-c", RUN_HANDLER, str(self.root), operation],
            cwd=SOURCE_DIR,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

    def run_enable(self):
        with self.start_handler() as process:
            output, _ = process.communicate(timeout=TIMEOUT)
            self.assertEqual(process.returncode, 0, output)

    def wait_for_worker_output(self, process):
        self.assertTrue(select.select([process.stdout], [], [], TIMEOUT)[0], "worker did not write or close stdout")

    @contextmanager
    def hold_enable(self):
        self.settings(7, "hold")
        with self.start_handler() as process:
            try:
                self.assertEqual(process.wait(timeout=TIMEOUT), 0)
                self.wait_for_worker_output(process)
                worker, bootstrap = map(int, process.stdout.readline().split())
                yield process, worker, bootstrap
            finally:
                process.stdin.close()
                self.wait_for_worker_output(process)
                self.assertEqual(process.stdout.read(1), b"")

    def test_busy_enable_does_not_change_settings_or_status_after_launcher_exits(self):
        with self.hold_enable():
            for sequence in (7, 8):
                with self.subTest(sequence=sequence):
                    settings = self.settings(sequence, "complete")
                    before = settings.read_bytes(), self.status().read_bytes()
                    self.run_enable()
                    self.assertEqual((settings.read_bytes(), self.status().read_bytes()), before)
            self.assertFalse(self.status(8).exists())
        self.assertEqual(json.loads(self.status().read_text())[0]["status"]["status"], "success")

    def test_other_operations_wait_for_enable_before_parsing_settings(self):
        for operation in ("-disable", "-update", "-uninstall"):
            with self.subTest(operation=operation), self.hold_enable() as (enable, _, _):
                settings = self.settings(7, "complete")
                before = settings.read_bytes(), self.status().read_bytes()
                with self.start_handler(operation) as process:
                    try:
                        self.wait_for_worker_output(process)
                        self.assertEqual(process.stdout.readline(), b"waiting for handler lock\n")
                        self.assertEqual((settings.read_bytes(), self.status().read_bytes()), before)
                    finally:
                        enable.stdin.close()
                    output, _ = process.communicate(timeout=TIMEOUT)
                    self.assertEqual(process.returncode, 0, output)
                self.assertEqual(json.loads(self.status().read_text())[0]["status"]["status"], "success")
                self.assertEqual(json.loads(settings.read_text())["runtimeSettings"][0]["handlerSettings"]["protectedSettings"], "")

    def test_retry_after_bootstrap_error_reuses_the_lock_file(self):
        self.settings(7, "fail")
        self.run_enable()
        self.assertEqual(json.loads(self.status().read_text())[0]["status"]["status"], "error")
        self.assertTrue(self.lock.is_file())

        self.settings(7, "complete")
        self.run_enable()
        self.assertEqual(json.loads(self.status().read_text())[0]["status"]["status"], "success")

    def test_retry_after_signal_can_acquire_the_lock_even_with_bootstrap_alive(self):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(signal=sig), self.hold_enable() as (process, worker, bootstrap):
                self.assertTrue(self.lock.is_file())
                os.kill(worker, sig)
                self.wait_for_worker_output(process)
                self.assertEqual(process.stdout.read(1), b"")
                os.kill(bootstrap, 0)
                self.assertEqual(json.loads(self.status().read_text())[0]["status"]["status"], "transitioning")

                self.settings(7, "complete")
                self.run_enable()
                self.assertEqual(json.loads(self.status().read_text())[0]["status"]["status"], "success")
