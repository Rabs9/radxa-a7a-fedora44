"""tools/board/a7a-search: SearXNG for the board's assistant. The recommended settings, the download by commit (from
a git repository made here), setup's steps and its progress for the panel, the check that it answers in JSON (against
a small HTTP server standing in for SearXNG), and the command line, with systemctl faked."""
import fcntl
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from unittest import mock

import yaml

P = Path(__file__).resolve().parent.parent
SCRIPT = P / "tools" / "board" / "a7a-search"
UNIT = P / "tools" / "board" / "systemd" / "a7a-search.service"


def load():
    loader = SourceFileLoader("a7a_search", str(SCRIPT))
    m = module_from_spec(spec_from_loader("a7a_search", loader))
    loader.exec_module(m)
    return m


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        self.m = load()
        m, data = self.m, self.tmp / "data"
        m.DATA, m.CONFIG = data, self.tmp / "config" / "settings.yml"
        m.SRC, m.VENV, m.READY = data / "searxng", data / "venv", data / "ready.json"
        m.PROGRESS, m.LOCK, m.LOG = data / "progress.json", data / "setup.lock", data / "setup.log"

    def installed(self):
        """What a finished setup leaves: the source, the venv's python and the marker."""
        m = self.m
        (m.SRC / "searx").mkdir(parents=True)
        (m.SRC / "searx" / "webapp.py").write_text("")
        (m.VENV / "bin").mkdir(parents=True)
        (m.VENV / "bin" / "python").write_text("")
        m.write_json(m.READY, {"commit": m.COMMIT, "packages": m.SERVER, "python": m.python_version()})


class Settings(Base):
    def test_the_recommended_settings(self):
        s = yaml.safe_load(self.m.settings_text("k3y"))
        self.assertEqual(s["server"]["bind_address"], "127.0.0.1")          # this board only
        self.assertEqual(s["server"]["port"], 8888)                         # where the panel looks (agent.rs)
        self.assertEqual(s["server"]["secret_key"], "k3y")
        self.assertIn("json", s["search"]["formats"])                       # SearXNG's default is html only: 403
        self.assertIs(s["server"]["limiter"], False)
        self.assertIs(s["server"]["image_proxy"], False)
        self.assertIs(s["general"]["enable_metrics"], False)
        self.assertEqual(s["search"]["safe_search"], 1)
        self.assertNotIn("contact_url", s["general"])                       # nothing of the owner's goes out
        self.assertEqual(sorted(s["use_default_settings"]["engines"]["remove"]),
                         ["bing", "bing images", "bing news", "bing videos"])
        engines = {e["name"]: e["disabled"] for e in s["engines"]}
        self.assertEqual(engines, {"brave": True, "duckduckgo": True, "duckduckgo web": False, "yahoo": False, "mwmbl": False})

    def test_written_once_private_and_the_owners_file_stays(self):
        m = self.m
        self.assertTrue(m.write_settings())
        self.assertEqual(m.CONFIG.stat().st_mode & 0o777, 0o600)             # it holds the secret key
        first = yaml.safe_load(m.CONFIG.read_text())["server"]["secret_key"]
        self.assertGreaterEqual(len(first), 40)
        m.CONFIG.write_text("# mine\n")
        self.assertFalse(m.write_settings())
        self.assertEqual(m.CONFIG.read_text(), "# mine\n")
        m.CONFIG.unlink()
        self.assertTrue(m.write_settings())
        self.assertNotEqual(yaml.safe_load(m.CONFIG.read_text())["server"]["secret_key"], first)


class Ready(Base):
    def test_the_marker_and_the_files(self):
        m = self.m
        self.assertFalse(m.ready())
        self.installed()
        self.assertTrue(m.ready())
        for changed in ({"commit": "0" * 40}, {"python": "3.9"}, {"packages": ["granian==1.0"]}):
            m.write_json(m.READY, {"commit": m.COMMIT, "packages": m.SERVER, "python": m.python_version(), **changed})
            self.assertFalse(m.ready(), changed)
        m.write_json(m.READY, {"commit": m.COMMIT, "packages": m.SERVER, "python": m.python_version()})
        (m.VENV / "bin" / "python").unlink()
        self.assertFalse(m.ready())


class Fetch(Base):
    def setUp(self):
        super().setUp()
        repo = self.tmp / "upstream"
        repo.mkdir()
        git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True)
        git("init", "-q")
        (repo / "requirements.txt").write_text("flask==3.1.3\n")
        git("add", ".")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "one")
        self.first = git("rev-parse", "HEAD").stdout.strip()
        (repo / "requirements.txt").write_text("flask==9\n")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "two")
        git("config", "uploadpack.allowAnySHA1InWant", "true")
        self.m.REPO = f"file://{repo}"
        self.m.DATA.mkdir(parents=True)

    def test_the_pinned_commit_not_the_newest(self):
        m = self.m
        m.COMMIT = self.first
        with open(m.LOG, "w") as log:
            m.fetch(log)
        self.assertEqual(m.head(m.SRC), self.first)
        self.assertEqual((m.SRC / "requirements.txt").read_text(), "flask==3.1.3\n")
        branch = subprocess.run(["git", "-C", str(m.SRC), "branch", "--show-current"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(branch, "master")                                  # SearXNG's version lookup wants it
        self.assertFalse(m.SRC.with_name("searxng.new").exists())
        with mock.patch.object(m.subprocess, "run", wraps=subprocess.run) as run, open(m.LOG, "w") as log:
            m.fetch(log)                                                     # there already: nothing fetched
        self.assertFalse(any("fetch" in c.args[0] for c in run.call_args_list))

    def test_a_commit_the_server_does_not_have(self):
        m = self.m
        m.COMMIT = "1" * 40
        with open(m.LOG, "w") as log, self.assertRaises(RuntimeError) as e:
            m.fetch(log)
        self.assertIn("downloading SearXNG failed", str(e.exception))
        self.assertFalse(m.SRC.exists())
        self.assertFalse(m.SRC.with_name("searxng.new").exists())

    def test_no_internet_in_words(self):
        m = self.m
        m.LOG.write_text("fatal: unable to access 'https://github.com/searxng/searxng.git/': Could not resolve host: github.com\n")
        said = m.failed("SearXNG", 128, "github.com")
        self.assertIn("the connection to github.com failed (fatal: unable to access", said)
        self.assertIn("Is the board on the internet?", said)
        m.LOG.write_text("ERROR: No matching distribution found for lxml==6.1.3\n")
        self.assertIn("(ERROR: No matching distribution found for lxml==6.1.3)", m.failed("SearXNG's packages", 1, "pypi.org"))
        # a retry on the way and another last error: that error is said, not only "no internet" (review)
        m.LOG.write_text("WARNING: Retrying ... Read timed out.\nERROR: No matching distribution found for lxml==6.1.3\n")
        self.assertIn("(ERROR: No matching distribution found for lxml==6.1.3)", m.failed("SearXNG's packages", 1, "pypi.org"))


class FakeSearxng(http.server.BaseHTTPRequestHandler):
    search = 200

    def do_GET(self):
        code = 200 if self.path == "/healthz" else self.search
        body = json.dumps({"results": [{"title": "Bandsintown", "url": "https://www.bandsintown.com/c/ottawa-on",
                                        "engines": ["google cse", "yahoo"]}],
                           "unresponsive_engines": [["mwmbl", "timeout"]]}).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class Answers(Base):
    def serve(self, search: int):
        handler = type("H", (FakeSearxng,), {"search": search})
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)                                       # (cleanups run last first)
        self.m.URL = f"http://127.0.0.1:{srv.server_address[1]}"

    def test_a_json_answer(self):
        self.serve(200)
        self.assertEqual(self.m.answers(wait=5), "")

    def test_json_switched_off_is_named(self):
        self.serve(403)
        why = self.m.answers(wait=5)
        self.assertIn("does not answer in JSON", why)
        self.assertIn(str(self.m.CONFIG), why)

    def test_nothing_listens(self):
        self.m.URL = "http://127.0.0.1:9"
        with mock.patch.object(self.m, "systemctl", return_value=subprocess.CompletedProcess([], 0, "failed\n", "")):
            self.assertIn("did not start", self.m.answers(wait=5))

    def test_check_names_the_engines(self):
        self.serve(200)
        with mock.patch("sys.stdout") as out:
            self.assertEqual(self.m.check("concerts in ottawa"), 0)
        said = "".join(c.args[0] for c in out.write.call_args_list)
        self.assertIn("1 results for 'concerts in ottawa'; from google cse 1, yahoo 1", said)
        self.assertIn("did not answer: mwmbl timeout", said)


class Setup(Base):
    def fakes(self, answers=""):
        m = self.m
        calls = []

        def fetch(log):
            calls.append("fetch")
            (m.SRC / "searx").mkdir(parents=True, exist_ok=True)
            (m.SRC / "searx" / "webapp.py").write_text("")

        def install(log):
            calls.append("install")
            self.assertIn("installing", m.read_json(m.PROGRESS)["step"])    # the panel's bar meanwhile
            (m.VENV / "bin").mkdir(parents=True, exist_ok=True)
            (m.VENV / "bin" / "python").write_text("")

        ok = subprocess.CompletedProcess([], 0, "", "")

        def systemctl(*args):
            calls.append(" ".join(args))
            return ok
        return calls, [mock.patch.object(m, "fetch", fetch), mock.patch.object(m, "install", install),
                       mock.patch.object(m, "systemctl", systemctl), mock.patch.object(m, "answers", return_value=answers),
                       mock.patch.object(m.shutil, "disk_usage", return_value=mock.Mock(free=10 << 30)),
                       mock.patch("sys.stdout")]

    def run_setup(self, answers=""):
        calls, patches = self.fakes(answers)
        for p in patches:
            p.start()
        try:
            return self.m.setup(), calls
        finally:
            for p in reversed(patches):
                p.stop()

    def test_first_setup_then_again(self):
        m = self.m
        code, calls = self.run_setup()
        start = ["reset-failed a7a-search.service", "enable a7a-search.service", "restart a7a-search.service"]
        self.assertEqual((code, calls), (0, ["fetch", "install"] + start))
        self.assertTrue(m.ready())
        self.assertTrue(m.CONFIG.exists())
        self.assertFalse(m.PROGRESS.exists())                               # done: no bar left
        # set up: started again and checked only. Restarted, not "enable --now": a running SearXNG would keep the
        # settings, source and venv it started with (review)
        code, calls = self.run_setup()
        self.assertEqual((code, calls), (0, start))

    def test_an_older_version_is_updated(self):
        m = self.m
        self.installed()
        m.write_json(m.READY, {"commit": "0" * 40, "packages": m.SERVER, "python": m.python_version()})
        code, calls = self.run_setup()
        self.assertEqual(code, 0)
        self.assertEqual(calls[:2], ["fetch", "install"])
        self.assertTrue(m.ready())

    def test_a_setup_waits_a_moment_for_a_status_that_looks(self):
        m = self.m
        m.DATA.mkdir(parents=True)
        held = open(m.LOCK, "a+")
        fcntl.flock(held, fcntl.LOCK_SH)                                    # what held() does, for a moment
        threading.Timer(0.3, held.close).start()
        code, _ = self.run_setup()
        self.assertEqual(code, 0)

    def test_a_failure_stays_for_the_panel(self):
        m = self.m
        code, _ = self.run_setup(answers="SearXNG did not start: journalctl --user -u a7a-search.service says why")
        self.assertEqual(code, 1)
        p = m.read_json(m.PROGRESS)
        self.assertIn("did not start", p["error"])
        with mock.patch.object(m, "systemctl", return_value=subprocess.CompletedProcess([], 0, "inactive\n", "")):
            self.assertEqual(m.status()["setup"]["error"], p["error"])     # what the panel shows, until set up again

    def test_a_full_card_is_said_before_anything(self):
        m = self.m
        calls, patches = self.fakes()
        patches[4] = mock.patch.object(m.shutil, "disk_usage", return_value=mock.Mock(free=100 << 20))
        for p in patches:
            p.start()
        try:
            self.assertEqual(m.setup(), 1)
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertEqual(calls, [])
        self.assertIn("not enough space on the card: 100 MB free", m.read_json(m.PROGRESS)["error"])

    def test_one_setup_at_a_time(self):
        m = self.m
        m.DATA.mkdir(parents=True)
        with open(m.LOCK, "a+") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with mock.patch("sys.stdout"):
                self.assertEqual(m.setup(), 1)


class Status(Base):
    def status(self):
        with mock.patch.object(self.m, "systemctl", return_value=subprocess.CompletedProcess([], 0, "active\n", "")):
            return self.m.status()

    def test_a_setup_that_was_killed(self):
        m = self.m
        m.write_json(m.PROGRESS, {"fraction": 0.4, "step": "installing", "pid": 1})
        self.assertIn("stopped before it finished", self.status()["setup"]["error"])
        with open(m.LOCK, "a+") as held:                                    # still running: its progress
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self.status()["setup"]["step"], "installing")

    def test_what_the_panel_reads(self):
        self.installed()
        s = self.status()
        self.assertEqual((s["ready"], s["running"], s["url"], s["setup"]), (True, True, "http://127.0.0.1:8888", None))

    def test_on_needs_a_setup(self):
        self.assertIn("not set up yet", self.m.on())

    def test_turn_on_clears_what_a_setup_said(self):
        m = self.m
        self.installed()
        m.write_json(m.PROGRESS, {"fraction": 0.0, "step": "", "error": "SearXNG did not start"})
        with mock.patch.object(m, "systemctl", return_value=subprocess.CompletedProcess([], 0, "", "")), mock.patch("sys.stdout"):
            self.assertEqual(m.on(), "")
        self.assertFalse(m.PROGRESS.exists())                               # the panel's button is not left saying it

    def test_a_setup_that_ended_while_status_looked(self):
        m = self.m
        m.write_json(m.PROGRESS, {"fraction": 0.95, "step": "checking that it answers", "pid": 1})

        def held(path):                                                     # the setup ends between the two looks
            m.PROGRESS.unlink()
            return False
        with mock.patch.object(m, "held", held):
            self.assertIsNone(self.status()["setup"])

    def test_an_older_version_keeps_serving(self):
        m = self.m
        self.installed()
        m.write_json(m.READY, {"commit": "0" * 40, "packages": m.SERVER, "python": m.python_version()})
        s = self.status()
        self.assertEqual((s["ready"], s["update"]), (False, True))
        with mock.patch.object(m.os, "execve") as execve, mock.patch.object(m.os, "chdir"):
            m.serve()                                                       # a package update does not end web search
        argv = execve.call_args.args[1]
        self.assertEqual(argv[1:3], ["-m", "granian"])
        self.assertIn("127.0.0.1", argv)


class CommandLine(unittest.TestCase):
    """The program itself, with HOME in a temporary directory and systemctl a fake that says what it was asked."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        bin_ = self.tmp / "bin"
        bin_.mkdir()
        (bin_ / "systemctl").write_text(f'#!/bin/sh\necho "$*" >> {self.tmp}/systemctl.log\necho inactive\n')
        (bin_ / "systemctl").chmod(0o755)
        self.env = {**os.environ, "HOME": str(self.tmp), "PATH": f"{bin_}:{os.environ['PATH']}"}

    def run_(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=self.env, timeout=60)

    def test_status_is_json(self):
        r = self.run_("status")
        s = json.loads(r.stdout)
        self.assertEqual((s["ready"], s["running"], s["setup"]), (False, False, None))
        self.assertEqual(s["settings"], str(self.tmp / ".config/a7a-search/settings.yml"))

    def test_serve_before_a_setup_exits_quietly(self):
        r = self.run_("serve")
        self.assertEqual(r.returncode, 0)                                   # the service does not start again and again
        self.assertIn("not set up yet", r.stdout)

    def test_on_before_a_setup_does_not_enable(self):
        r = self.run_("on")
        self.assertEqual(r.returncode, 1)
        self.assertFalse((self.tmp / "systemctl.log").exists())

    def test_usage(self):
        self.assertEqual(self.run_("bogus").returncode, 2)
        self.assertIn("a7a-search setup", self.run_("--help").stdout)


class Unit(unittest.TestCase):
    def test_the_service(self):
        u = UNIT.read_text()
        self.assertIn("ExecStart=/usr/local/bin/a7a-search serve", u)
        self.assertIn("Restart=on-failure", u)
        self.assertIn("WantedBy=default.target", u)


if __name__ == "__main__":
    unittest.main()
