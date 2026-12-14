"""tools/board/llm/a7a-llm: the context the model server starts with, from the Assistant's settings (a7a-panel's
assistant.json) unless A7A_LLM_CTX says otherwise."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "board" / "llm" / "a7a-llm"


class ContextTest(unittest.TestCase):
    def context(self, settings=None, **env):
        with tempfile.TemporaryDirectory() as d:
            if settings is not None:
                f = Path(d) / "a7a-panel" / "assistant.json"
                f.parent.mkdir()
                f.write_text(settings if isinstance(settings, str) else json.dumps(settings))
            r = subprocess.run(["bash", str(SCRIPT), "status"], capture_output=True, text=True, timeout=30,
                               env=dict(os.environ, XDG_CONFIG_HOME=d, XDG_RUNTIME_DIR=d, **env))
        line = next(l for l in r.stdout.splitlines() if l.startswith("context: "))
        return int(line.split()[1])

    def test_the_settings_choose_it(self):
        self.assertEqual(self.context(), 8192)                       # no settings: as before
        self.assertEqual(self.context({"context": 16384}), 16384)
        self.assertEqual(self.context({"context": 4096}), 4096)

    def test_odd_settings_mean_the_default(self):
        for odd in ({"context": 12345}, {"context": "16384"}, {"context": 16384.0}, {"context": True}, {}, [16384], "{broken"):
            self.assertEqual(self.context(odd), 8192, odd)

    def test_the_environment_wins(self):
        self.assertEqual(self.context({"context": 16384}, A7A_LLM_CTX="2048"), 2048)

    def test_the_memory_check_counts_a_larger_context(self):
        text = SCRIPT.read_text()
        self.assertIn("REST=$(( 700 + (CTX > 8192 ? (CTX - 8192) * KVKB / 1000 : 0) ))", text)
        self.assertIn('if [ "$FROM_FILE" = yes ]; then NEED=$REST; else NEED=$(( MSZ + REST )); fi', text)
        self.assertIn("case $KV in q8_0) KVKB=78 ;; f32) KVKB=294 ;; *) KVKB=147 ;; esac", text)
        self.assertEqual((16384 - 8192) * 147 // 1000, 1204)         # about 1.2 GB more for 16384 at f16
        self.assertEqual((16384 - 8192) * 78 // 1000, 638)           # about 0.6 GB at q8_0 (the default)


class KvCacheTest(unittest.TestCase):
    """The conversation's memory in 8-bit by default (measured 45-58 % faster writing at 700-1400 tokens, 2026-12-07),
    with flash attention on, which a quantized V cache needs."""

    def run_(self, script, *args, **env):
        # (not an A7A_LLM_KV of the shell that runs the tests: one exported to try f16 would fail them, review)
        base = {k: v for k, v in os.environ.items() if k != "A7A_LLM_KV"}
        with tempfile.TemporaryDirectory() as d:
            return subprocess.run(["bash", "-c", script, "_", *args], capture_output=True, text=True, timeout=30,
                                  env=dict(base, XDG_CONFIG_HOME=d, XDG_RUNTIME_DIR=d, **env)).stdout

    def kv(self, **env):
        out = self.run_(f'bash "{SCRIPT}" status', **env)
        return next(l for l in out.splitlines() if l.startswith("kv cache: ")).split()[2]

    def test_eight_bit_unless_asked(self):
        self.assertEqual(self.kv(), "q8_0")
        self.assertEqual(self.kv(A7A_LLM_KV="f16"), "f16")

    def fa(self, help_text, **env):
        with tempfile.TemporaryDirectory() as b:
            server = Path(b) / "llama-server"
            server.write_text(f"#!/bin/sh\necho '{help_text}'\n")
            server.chmod(0o755)
            out = self.run_(f'source "{SCRIPT}" > /dev/null 2>&1; BIN="$1"; fa_for llama-server; echo "FA=${{FA[*]}}"', b, **env)
        return next(l for l in out.splitlines() if l.startswith("FA="))[3:]

    def test_flash_attention_for_each_build(self):
        new = "-fa, --flash-attn [on|off|auto]   set Flash Attention use"
        self.assertEqual(self.fa(new), "--flash-attn on")                       # 8-bit needs it: on, not auto
        self.assertEqual(self.fa(new, A7A_LLM_KV="f16"), "--flash-attn auto")   # as before
        self.assertEqual(self.fa("-fa, --flash-attn   enable Flash Attention"), "--flash-attn")   # Fedora's b6153: bare

    def test_the_server_gets_it(self):
        text = SCRIPT.read_text()
        server = text[text.index('nohup "$BIN/llama-server"'):text.index("> /tmp/a7a-llm.log")]   # its line only
        self.assertIn('"${FA[@]}" -ctk "$KV" -ctv "$KV"', server)
        cli = next(l for l in text.splitlines() if l.lstrip().startswith('"$BIN/llama-cli"'))
        self.assertNotIn("-cnv", cli)                                # b10816's llama-cli refuses it (review)


class FromFileTest(unittest.TestCase):
    """A model too big to copy into memory beside the desktop runs from its file (--no-repack): Ling-mini-2.0, 9.4 GB,
    wedged the board twice when repacked (2026-08-13) and ran with 9.9 GB to spare from its file (2026-12-07)."""

    def decide(self, *numbers, **env):
        base = {k: v for k, v in os.environ.items() if k != "A7A_LLM_FROM_FILE"}
        with tempfile.TemporaryDirectory() as d:
            r = subprocess.run(["bash", "-c", f'source "{SCRIPT}" > /dev/null 2>&1; runs_from_file "$@"', "_", *map(str, numbers)],
                               capture_output=True, text=True, timeout=30, env=dict(base, XDG_CONFIG_HOME=d, XDG_RUNTIME_DIR=d, **env))
        return r.stdout.strip()

    def test_what_fits_is_copied_and_what_does_not_runs_from_its_file(self):
        # model MB, available MB, KV cache and server MB, headroom MB (the board 2026-12-07, the Assistant's server off)
        self.assertEqual(self.decide(2265, 10000, 700, 2000), "no")        # Qwen3-4B: copied (repacked, faster prompts)
        self.assertEqual(self.decide(9001, 10000, 700, 2000), "yes")       # Ling-mini-2.0: from its file
        self.assertEqual(self.decide(7300, 10000, 700, 2000), "no")        # exactly the headroom left: copied
        self.assertEqual(self.decide(7301, 10000, 700, 2000), "yes")
        self.assertEqual(self.decide(2265, 10000, 700, 2000, A7A_LLM_FROM_FILE="1"), "yes")
        self.assertEqual(self.decide(9001, 10000, 700, 2000, A7A_LLM_FROM_FILE="0"), "no")

    def test_the_server_and_chat_get_it(self):
        text = SCRIPT.read_text()
        server = text[text.index('nohup "$BIN/llama-server"'):text.index("> /tmp/a7a-llm.log")]
        self.assertIn('"${REPACK[@]}"', server)
        self.assertEqual(text.count("REPACK=(--no-repack)"), 2)            # serve's and chat's (review)
        cli = next(l for l in text.splitlines() if l.lstrip().startswith('"$BIN/llama-cli"'))
        self.assertIn('"${REPACK[@]}"', cli)

    def plan(self, model_mb, avail, **env):
        """memory_plan for a (sparse) model file of model_mb MB with `avail` MB available."""
        base = {k: v for k, v in os.environ.items() if not k.startswith("A7A_LLM_")}
        with tempfile.TemporaryDirectory() as d:
            m = Path(d) / "m.gguf"
            with open(m, "wb") as f:
                f.truncate(model_mb * 1048576)
            r = subprocess.run(["bash", "-c", f'source "{SCRIPT}" > /dev/null 2>&1; memory_plan "$1" "$2"; '
                                'echo "$FROM_FILE $REFUSE $NEED $MIN_HEADROOM"', "_", str(m), str(avail)],
                               capture_output=True, text=True, timeout=30, env=dict(base, XDG_CONFIG_HOME=d, XDG_RUNTIME_DIR=d, **env))
        return r.stdout.split()

    def test_the_plan_and_when_it_refuses(self):
        # [from its file, refused, MB counted, slack] at 8192 tokens, 8-bit KV (700 MB beside the model)
        self.assertEqual(self.plan(2265, 10000), ["no", "no", "2965", "2000"])      # Qwen3-4B: copied
        self.assertEqual(self.plan(9000, 10000), ["yes", "no", "700", "2000"])      # Ling: from its file
        self.assertEqual(self.plan(9000, 9699), ["yes", "yes", "700", "2000"])      # Ling, less than it + 700: refused
        self.assertEqual(self.plan(9000, 9700), ["yes", "no", "700", "2000"])
        self.assertEqual(self.plan(2265, 4000), ["yes", "no", "700", "2000"])       # Qwen with little room: from its file
        self.assertEqual(self.plan(2265, 2600), ["yes", "yes", "700", "2000"])      # and with too little: refused
        # slack that is not a number is the default, not none (review: "2G" copied a 9 GB model)
        self.assertEqual(self.plan(9000, 10000, A7A_LLM_MIN_HEADROOM="2G"), ["yes", "no", "700", "2000"])

    def test_bench_still_measures_a_model_that_fits(self):
        with tempfile.TemporaryDirectory() as d:
            model = Path(d) / "small.gguf"
            model.write_bytes(b"GGUF")
            for name, body in (("llama-bench", f"touch {d}/bench-ran"), ("sudo", "exit 0")):
                f = Path(d) / name
                f.write_text(f"#!/bin/sh\n{body}\n")
                f.chmod(0o755)
            env = {k: v for k, v in os.environ.items() if not k.startswith("A7A_LLM_")}
            r = subprocess.run(["bash", str(SCRIPT), "bench", str(model)], capture_output=True, text=True, timeout=30,
                               env=dict(env, XDG_CONFIG_HOME=d, XDG_RUNTIME_DIR=d, A7A_LLM_BIN=d, A7A_LLM_FROM_FILE="0",
                                        PATH=f"{d}:{env['PATH']}"))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertTrue((Path(d) / "bench-ran").exists())

    def test_bench_refuses_a_model_it_would_copy(self):
        with tempfile.TemporaryDirectory() as d:
            model = Path(d) / "big.gguf"
            model.write_bytes(b"GGUF")
            bench = Path(d) / "llama-bench"
            bench.write_text(f"#!/bin/sh\ntouch {d}/bench-ran\n")
            bench.chmod(0o755)
            env = {k: v for k, v in os.environ.items() if k != "A7A_LLM_FROM_FILE"}
            r = subprocess.run(["bash", str(SCRIPT), "bench", str(model)], capture_output=True, text=True, timeout=30,
                               env=dict(env, XDG_CONFIG_HOME=d, XDG_RUNTIME_DIR=d, A7A_LLM_BIN=d, A7A_LLM_FROM_FILE="1"))
            self.assertEqual(r.returncode, 1)
            self.assertIn("too big to copy into memory", r.stdout)
            self.assertFalse((Path(d) / "bench-ran").exists())                 # never copied it in


if __name__ == "__main__":
    unittest.main()


class GetTest(unittest.TestCase):
    """`a7a-llm get` on a first run (2026-11-24): no internet, a cut download, a small card. curl and df are faked;
    the panel shows the last line of what it printed (stdout, then stderr), so that line says what happened."""
    SIZE = 2375773280

    # curl's stand-in: writes $WRITE (printf) to the -o file, says $SAY on stderr, exits $RC
    CURL = 'o=""; while [ $# -gt 0 ]; do [ "$1" = -o ] && { shift; o=$1; }; shift; done\n' \
           '[ -n "$WRITE" ] && printf "$WRITE" >> "$o"; [ -n "$SAY" ] && echo "$SAY" >&2; exit ${RC:-0}'

    def get(self, curl="exit 0", free=10 << 30, part=None, **env):
        """Runs it; the lines it printed (stdout, then stderr, as the panel joins them), and what is left in the
        models folder (name: first bytes)."""
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            b = d / "bin"
            b.mkdir()
            (b / "curl").write_text(f"#!/bin/bash\n{curl}\n")
            (b / "df").write_text(f"#!/bin/bash\necho '      Avail'\necho {free}\n")
            for f in b.iterdir():
                f.chmod(0o755)
            models = d / "models"
            if part is not None:
                models.mkdir()
                (models / "Qwen3-4B-Instruct-2507-Q4_0.gguf.part").write_bytes(part)
            r = subprocess.run(["bash", str(SCRIPT), "get"], capture_output=True, text=True, timeout=30,
                               env=dict(os.environ, PATH=f"{b}:{os.environ['PATH']}", A7A_LLM_MODELS=str(models),
                                        XDG_CONFIG_HOME=str(d), XDG_RUNTIME_DIR=str(d), **env))
            left = {f.name: f.read_bytes()[:8] for f in models.iterdir() if not f.name.endswith(".lock")} if models.exists() else {}
            argf = d / "curl-args"
            self.args = argf.read_text() if argf.exists() else ""
        return r, [l for l in (r.stdout + r.stderr).splitlines() if l.strip()], left

    def test_no_progress_bar_without_a_terminal(self):
        # the panel runs it with its output captured: curl's bar there is tens of thousands of carriage-returned states
        # in one line, which filled the Voice tab and froze the panel (2026-11-24); it shows the progress itself
        r, lines, _ = self.get('echo "curl $*" > "$A7A_LLM_MODELS/../curl-args"; exit 6')
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("--progress-bar", self.args)
        self.assertIn("-sS", self.args)

    def test_after_curl_recovered_the_last_line_is_still_ours(self):
        # curl retried (its warning on stderr) and exited 0 with a short file: the panel shows our line, not curl's
        # (review 2026-11-24)
        r, lines, left = self.get(self.CURL, WRITE="GGUF1234", RC="0",
                                  SAY="Warning: Problem : HTTP error. Will retry in 1 second. 5 retries left.")
        self.assertEqual(r.returncode, 1)
        self.assertIn("the download is incomplete", lines[-1])
        self.assertEqual(left, {"Qwen3-4B-Instruct-2507-Q4_0.gguf.part": b"GGUF1234"})     # kept for the next run

    def test_a_login_page_instead_of_the_model_is_not_kept(self):
        # a cafe's network: curl -fL follows it to its login page and saves that, exit 0 (review 2026-11-24: the
        # next run resumed after the page and threw the whole 2.4 GB away at the checksum)
        r, lines, left = self.get(self.CURL, WRITE="<html>Log in</html>", RC="0")
        self.assertEqual(r.returncode, 1)
        self.assertRegex(lines[-1], r"not the model.*login page")
        self.assertEqual(left, {})
        # a page kept by an older run goes before the next download, which starts from nothing
        r, lines, left = self.get(self.CURL, WRITE="GGUF", RC="0", part=b"<html>Log in</html>")
        self.assertEqual(left, {"Qwen3-4B-Instruct-2507-Q4_0.gguf.part": b"GGUF"})

    def test_no_connection_says_so(self):
        for code, said in ((6, "curl: (6) Could not resolve host: huggingface.co"),
                           (7, "curl: (7) Failed to connect to huggingface.co port 443 after 3 ms: Could not connect"),
                           (28, "curl: (28) Connection timed out after 30001 milliseconds")):
            with self.subTest(code=code):
                r, lines, _ = self.get(f'echo "{said}" >&2; exit {code}')
                self.assertEqual(r.returncode, 1)
                self.assertRegex(lines[-1], r"no connection to huggingface\.co.*internet.*carries on where it stopped")

    def test_a_cut_download_says_the_next_try_carries_on(self):
        r, lines, _ = self.get('echo "curl: (56) Recv failure: Connection reset by peer" >&2; exit 56')
        self.assertEqual(r.returncode, 1)
        self.assertRegex(lines[-1], r"the download stopped \(curl 56\).*carries on where it stopped")

    def test_too_little_room_names_what_it_asks_for(self):
        # the model fits, the 500 MB kept spare does not: the message gives the figure it checks against
        free = self.SIZE + 100_000_000
        r, lines, _ = self.get(free=free)
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"{free // 1048576} MB free", lines[-1])
        self.assertIn(f"needs {(self.SIZE + 500_000_000) // 1048576} MB", lines[-1])
