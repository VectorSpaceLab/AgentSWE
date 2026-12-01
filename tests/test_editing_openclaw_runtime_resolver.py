"""OpenClaw's runtime resolver runs the pinned pnpm with the pinned node beside it.

The environment's `bin/pnpm` is a `#!/usr/bin/env node` script. The resolver asked it for `--version` with the
caller's PATH, and the Candidate build worker runs with PATH=/usr/bin:/bin, so on a host without a node there the
resolver failed before any case ran (and elsewhere it ran pnpm on whatever host node it found). The version probe now
puts the executable's own directory first on PATH. A fake runtime reproduces it (stdlib unittest, POSIX).
"""
from __future__ import annotations

import importlib.util
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
RESOLVER = ROOT / "tasks" / "editing" / "openclaw-channel-handoff" / "tree" / "lower_agent" / "runtime_resolver.py"


def load_resolver():
    spec = importlib.util.spec_from_file_location("openclaw_runtime_resolver_test", RESOLVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


resolver = load_resolver()


def executable(path: Path, text: str):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@unittest.skipIf(os.name != "posix", "shebang resolution is POSIX")
class OpenClawRuntimeResolver(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.runtime = base / "runtime"
        (self.runtime / "bin").mkdir(parents=True)
        (self.runtime / "baseline" / "worktree" / "node_modules").mkdir(parents=True)
        (self.runtime / "baseline" / "worktree" / "dist").mkdir(parents=True)
        # the pinned node: answers --version itself and runs a script argument by printing pnpm's version
        executable(self.runtime / "bin" / "node",
                   '#!/bin/sh\nif [ "$1" = --version ]; then echo v24.15.0; else echo 11.15.1; fi\n')
        executable(self.runtime / "bin" / "pnpm", "#!/usr/bin/env node\n")
        self.product = base / "product"
        self.product.mkdir()
        (self.product / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")

    def test_pinned_pnpm_resolves_without_a_node_on_the_callers_path(self):
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
            result = resolver.resolve(self.runtime, self.product)
            self.assertEqual(os.environ["PATH"], "/usr/bin:/bin")  # the caller's environment is not changed
        self.assertEqual((result["node_version"], result["pnpm_version"]), ("v24.15.0", "11.15.1"))

    def test_pinned_node_wins_over_a_host_node(self):
        host = self.runtime.parent / "host-bin"
        host.mkdir()
        executable(host / "node", "#!/bin/sh\necho host-node\n")
        with mock.patch.dict(os.environ, {"PATH": f"{host}:/usr/bin:/bin"}):
            result = resolver.resolve(self.runtime, self.product)
        self.assertEqual(result["pnpm_version"], "11.15.1")


if __name__ == "__main__":
    unittest.main()
