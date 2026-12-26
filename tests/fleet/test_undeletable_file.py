"""A file Smart Seeding may not delete must not stop the downloads that follow, through the public runner._apply.

What a mistake here costs: the same eviction fails in every cycle, and the node never fetches anything again; or the
file stops counting against the budget and the node takes more disk than was pledged.
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pirateface.fleet import runner
from pirateface.fleet.plan import Plan, PlanFile, PlanModel
from pirateface.fleet.store import HeldFile, Store, file_path, occupied_bytes


class UndeletableFile(unittest.TestCase):
    def test_the_next_cycle_downloads_and_still_counts_the_file(self):
        with tempfile.TemporaryDirectory() as directory:
            fleet = Path(directory)
            held = Store(fleet)
            old = HeldFile("old.bin", "", "a" * 40, "o/old", "old", 10)
            file_path(fleet, old).parent.mkdir(parents=True)
            file_path(fleet, old).write_bytes(b"x" * 10)
            held.entries = [old]
            small, big = (
                PlanModel(f"o/{name}", key * 40, "", (PlanFile(f"{name}.bin", "", size, 0, 0),))
                for name, key, size in (("small", "b", 5), ("big", "c", 12))
            )
            plan = Plan(20, 17, (small, big), (old.infohash,))
            client = runner.Session(fleet)

            def fetching(model, files, _sharing, started):
                yield
                file_path(fleet, HeldFile(files[0].path, "", model.infohash, "", "m", 0)).parent.mkdir(parents=True)
                (fleet / model.infohash / "m" / files[0].path).write_bytes(b"y" * files[0].size_bytes)
                return "m", files

            with (
                mock.patch.object(client, "fetching", side_effect=fetching) as fetched,
                mock.patch.object(Path, "unlink", side_effect=PermissionError("denied")) as deleted,
            ):
                with self.assertRaises(PermissionError):
                    runner._apply(20, plan, fleet, held, client)
                for _ in range(2):
                    runner._apply(20, plan, fleet, held, client)
            self.assertEqual([call.args[0].repo_id for call in fetched.call_args_list], ["o/small"])
            self.assertEqual(deleted.call_count, 1)
            self.assertEqual(occupied_bytes(fleet, held.entries), 15)


if __name__ == "__main__":
    unittest.main()
