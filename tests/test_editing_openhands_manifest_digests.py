"""OpenHands workspace manifests: the digest rules the interface publishes hold for every manifest a product receives.

input/02_interface_and_delivery.md used to say only that `rootDigest` "commits to the scope, revision, base
revision, and canonical entries" and that a content digest "commits to its ordered chunks", without an encoding,
while listing them among the manifest validity rules. The evaluator's case world sends manifests whose root digest
covers the entries only, and the public dev helpers send placeholder root digests, so a reconciler that recomputed
a formula of its own rejected every manifest as `invalid_manifest`. The interface now says the reconciler checks only
the digest form of a received `rootDigest` and never recomputes it, and defines a content digest as the digest of
the file's bytes. This test checks the text and that every fixture the product can receive satisfies it (stdlib
unittest; no Node, product or model).
"""
from __future__ import annotations

import hashlib
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TREE = ROOT / "tasks" / "editing" / "openhands-effect-recovery" / "tree"
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


def flat(path: Path) -> str:
    return re.sub(r"\s+", " ", path.read_text(encoding="utf-8"))


class ManifestDigests(unittest.TestCase):
    def test_interface_states_the_digest_rules(self):
        text = flat(TREE / "input" / "02_interface_and_delivery.md")
        self.assertIn("the reconciler checks only the digest form of a `rootDigest` it receives and never "
                      "recomputes it", text)
        self.assertIn("a received manifest is not `invalid_manifest` because its `rootDigest` differs", text)
        self.assertIn("A file's content digest is the `sha256:` digest of its bytes", text)
        self.assertNotIn("`rootDigest` commits to the scope, revision, base revision, and canonical entries. The",
                         text)

    def test_public_helpers_send_well_formed_placeholder_root_digests(self):
        helpers = (TREE / "dev_cases" / "workspace-helpers.ts").read_text(encoding="utf-8")
        self.assertIn('rootDigest: `sha256:${(marker + "0".repeat(64)).slice(0, 64)}`', helpers)
        for revision in ("base0001", "local001", "remote01", "base0003", "invalid-local", "remote-resolved"):
            marker = re.sub(r"[^a-f0-9]", "a", revision, flags=re.I).lower()
            self.assertRegex("sha256:" + (marker + "0" * 64)[:64], DIGEST)

    def test_public_helper_content_digests_are_digests_of_the_bytes(self):
        helpers = (TREE / "dev_cases" / "workspace-helpers.ts").read_text(encoding="utf-8")
        texts = dict(re.findall(r'(\w+): encoder\.encode\("([^"]*)"\)', helpers))
        digests = dict(re.findall(r'(\w+):\s*"(sha256:[0-9a-f]{64})"', helpers))
        self.assertEqual(set(texts), set(digests))
        for name, text in texts.items():
            self.assertEqual(digests[name], "sha256:" + hashlib.sha256(text.encode()).hexdigest(), name)
        # one chunk per entry, and the entry's content digest is that chunk's digest
        self.assertIn("contentDigest: digest,", helpers)
        self.assertIn("chunkDigests: [digest],", helpers)

    def test_case_world_manifests_follow_the_same_rules(self):
        world = (TREE / "lower_agent" / "case_world.ts").read_text(encoding="utf-8")
        self.assertIn('const bytesHash = (value: Uint8Array) => `sha256:${createHash("sha256").update(value).digest("hex")}`;',
                      world)
        self.assertIn("contentDigest: chunk(name), chunkDigests: [chunk(name)]", world)
        self.assertIn("rootDigest: `sha256:${hash(entries)}`", world)  # a well-formed digest the product never recomputes


if __name__ == "__main__":
    unittest.main()
