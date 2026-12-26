"""pf seed --budget says which files each model line is about. Run as a user runs it, against a local site."""

import threading
import unittest

from tests.fleet.local_site import LocalSite

ESCAPE = "\x1b[2J"


class ModelLines(unittest.TestCase):
    def lines(self, site, count):
        """pf's output until it named the files of this many models."""
        pf = site.pf_seed()
        timer = threading.Timer(40, pf.kill)
        timer.start()
        lines, named = [], 0
        with pf:
            for line in pf.stdout:
                lines.append(line.decode().rstrip("\r\n"))
                named += lines[-1].startswith("swarm ")
                if named == count:
                    break
            pf.kill()
        timer.cancel()
        self.assertEqual(named, count, "\n".join(lines))
        return lines

    def test_a_model_line_names_its_files(self):
        shards = {f"model-{n}.safetensors": bytes([n]) * 20_000 for n in range(1, 6)}
        site = LocalSite(
            self,
            {"org/one": shards, "org/three": shards, "org/many": shards},
            {
                "org/one": ["model-4.safetensors"],
                "org/three": ["model-1.safetensors", "model-3.safetensors", "model-5.safetensors"],
            },
        )
        lines = self.lines(site, 3)
        for expected in (
            "swarm   org/one  1 file, 20.0 kB: model-4.safetensors",
            "swarm   org/three  3 files, 60.0 kB: model-1.safetensors, model-3.safetensors, model-5.safetensors",
            (
                "swarm   org/many  5 files, 0.1 MB: model-1.safetensors, model-2.safetensors, model-3.safetensors"
                " and 2 more"
            ),
        ):
            self.assertIn(expected, lines)

    def test_the_plan_cannot_send_escape_sequences_to_the_terminal(self):
        repo_id = f"org/{ESCAPE}"
        site = LocalSite(self, {repo_id: {"a.bin": b"a" * 1000, "b.bin": b"b"}}, {repo_id: ["a.bin", f"{ESCAPE}gone"]})
        shown = "\n".join(self.lines(site, 1))
        self.assertNotIn("\x1b", shown)
        self.assertIn("'org/\\x1b[2J'  1 file, 1.0 kB: a.bin", shown)
        self.assertIn("\\x1b[2Jgone", shown)
