"""Tests for PF_MAX_UPLOAD_RATE error handling in hook mode and CLI overrides."""

import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pirateface import config
from pirateface.cli import download as cli_download
from pirateface.client.torrent import session as torrent_session
from pirateface.fleet import qbittorrent as fleet_qbt
from pirateface.fleet import runner as fleet_runner
from pirateface.huggingface import hook


class HookAndCliUploadRateTests(unittest.TestCase):
    def test_hook_falls_back_instead_of_raising_system_exit_on_bad_env_rate(self):
        fake_mod = SimpleNamespace()
        called = []

        def orig_download(destination_path, filename, etag, force_download=False):
            called.append((destination_path, filename))
            return "hf-fallback"

        def outer(repo_id=None, repo_type=None, **kwargs):
            return fake_mod._download_to_tmp_and_move(**kwargs)

        fake_mod._download_to_tmp_and_move = orig_download
        fake_mod._hf_hub_download_to_cache_dir = outer
        fake_mod._hf_hub_download_to_local_dir = outer

        def fake_fetch(*_args, **_kwargs):
            # Reaches _get_session() just like a real swarm fetch when the repo is listed.
            torrent_session._get_session()

        with (
            tempfile.TemporaryDirectory() as d,
            mock.patch.dict(os.environ, {"PF_HF_FIRST": ""}, clear=False),
            mock.patch.object(hook.transport, "install"),
            mock.patch.object(hook, "_hide_token_nag"),
            mock.patch.object(hook.api, "pf_only", return_value=None),
            mock.patch.object(hook.torrent, "fetch_file", side_effect=fake_fetch),
            mock.patch.object(torrent_session, "_session", None),
            mock.patch.object(config, "SWARM_UPLOAD_RATE_ERROR", "PF_MAX_UPLOAD_RATE: invalid"),
            mock.patch.object(hook.ui, "from_hf") as from_hf,
        ):
            dest = str(Path(d) / "config.json")
            hook.install(fake_mod)
            result = fake_mod._hf_hub_download_to_cache_dir(
                repo_id="org/model",
                repo_type="model",
                destination_path=dest,
                filename="config.json",
                etag="abc",
            )
            self.assertEqual(result, "hf-fallback")
            self.assertEqual(called, [(dest, "config.json")])
            from_hf.assert_called_once()

    def test_cli_download_upload_rate_flag_clears_env_error(self):
        args = SimpleNamespace(no_upload=False, no_dht=False, upload_rate=5_000_000, download_rate=None)
        with (
            mock.patch.object(config, "SWARM_NO_UPLOAD", False),
            mock.patch.object(config, "SWARM_NO_DHT", False),
            mock.patch.object(config, "SWARM_UPLOAD_RATE", 0),
            mock.patch.object(config, "SWARM_DOWNLOAD_RATE", 0),
            mock.patch.object(config, "SWARM_UPLOAD_RATE_ERROR", "PF_MAX_UPLOAD_RATE: invalid"),
        ):
            cli_download._swarm_settings(config, args)
            self.assertEqual(config.SWARM_UPLOAD_RATE, 5_000_000)
            self.assertIsNone(config.SWARM_UPLOAD_RATE_ERROR)

    def test_fleet_max_up_flag_clears_env_error_and_rejects_no_upload_conflict(self):
        with tempfile.TemporaryDirectory() as d:
            args = SimpleNamespace(max_down=None, max_up=5_000_000, build=False, budget=1000, dir=d)
            with (
                mock.patch.object(config, "SWARM_NO_UPLOAD", False),
                mock.patch.object(config, "SWARM_UPLOAD_RATE", 0),
                mock.patch.object(config, "SWARM_UPLOAD_RATE_ERROR", "PF_MAX_UPLOAD_RATE: invalid"),
                mock.patch.object(fleet_runner, "_run_in", side_effect=RuntimeError("stop")),
            ):
                with self.assertRaises(RuntimeError):
                    fleet_runner.run(args)
                self.assertEqual(config.SWARM_UPLOAD_RATE, 5_000_000)
                self.assertIsNone(config.SWARM_UPLOAD_RATE_ERROR)

            with (
                mock.patch.object(config, "SWARM_NO_UPLOAD", True),
                mock.patch.object(config, "SWARM_UPLOAD_RATE", 0),
                mock.patch.object(config, "SWARM_UPLOAD_RATE_ERROR", "PF_NO_UPLOAD can't be combined"),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    fleet_runner.run(args)
                self.assertIn("PF_NO_UPLOAD", str(ctx.exception))

    def test_fleet_rejects_bad_env_rate_without_max_up_and_honors_no_upload_for_qbt(self):
        with tempfile.TemporaryDirectory() as d:
            args = SimpleNamespace(max_down=None, max_up=None, build=False, budget=1000, dir=d, client="qbittorrent")
            with (
                mock.patch.object(config, "SWARM_NO_UPLOAD", False),
                mock.patch.object(config, "SWARM_UPLOAD_RATE", 0),
                mock.patch.object(config, "SWARM_UPLOAD_RATE_ERROR", "PF_MAX_UPLOAD_RATE: invalid"),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    fleet_runner.run(args)
                self.assertIn("PF_MAX_UPLOAD_RATE", str(ctx.exception))

            with (
                mock.patch.object(config, "SWARM_NO_UPLOAD", True),
                mock.patch.object(config, "SWARM_UPLOAD_RATE", 0),
                mock.patch.object(config, "SWARM_DOWNLOAD_RATE", 0),
                mock.patch.object(fleet_qbt, "QBittorrentSession") as qbt_cls,
            ):
                fleet_runner.client_of(args, Path(d))
                qbt_cls.assert_called_once_with(Path(d), max_down=0, max_up=1)

    def test_session_init_unwinds_pump_on_interrupt_and_synchronizes_with_close(self):
        started = threading.Event()
        release = threading.Event()
        stopped = []

        def fake_start_pump(_session, _debug):
            started.set()
            release.wait(timeout=5)

        def fake_stop_pump():
            stopped.append(True)

        with (
            mock.patch.object(torrent_session, "_session", None),
            mock.patch.object(torrent_session, "_closing", False),
            mock.patch.object(torrent_session.staging, "stage_dir"),
            mock.patch.object(torrent_session.staging, "sweep"),
            mock.patch.object(torrent_session.lt, "session", return_value=SimpleNamespace()),
            mock.patch.object(torrent_session.alerts, "start_pump", side_effect=fake_start_pump),
            mock.patch.object(torrent_session.alerts, "stop_pump", side_effect=fake_stop_pump),
            mock.patch.object(config, "SWARM_UPLOAD_RATE_ERROR", None),
        ):
            init_thread = threading.Thread(target=torrent_session._get_session)
            init_thread.start()
            self.assertTrue(started.wait(timeout=5))

            close_done = threading.Event()

            def run_close():
                torrent_session.close()
                close_done.set()

            close_thread = threading.Thread(target=run_close)
            close_thread.start()
            self.assertFalse(close_done.wait(timeout=0.05))
            release.set()
            init_thread.join(timeout=5)
            close_thread.join(timeout=5)
            self.assertTrue(close_done.is_set())
            self.assertIsNone(torrent_session._session)
            self.assertEqual(len(stopped), 1)

        stopped.clear()
        with (
            mock.patch.object(torrent_session, "_session", None),
            mock.patch.object(torrent_session, "_closing", False),
            mock.patch.object(torrent_session.staging, "stage_dir"),
            mock.patch.object(torrent_session.staging, "sweep"),
            mock.patch.object(torrent_session.lt, "session", return_value=SimpleNamespace()),
            mock.patch.object(torrent_session.alerts, "start_pump", side_effect=KeyboardInterrupt),
            mock.patch.object(torrent_session.alerts, "stop_pump", side_effect=fake_stop_pump),
            mock.patch.object(config, "SWARM_UPLOAD_RATE_ERROR", None),
        ):
            with self.assertRaises(KeyboardInterrupt):
                torrent_session._get_session()
            self.assertIsNone(torrent_session._session)
            self.assertEqual(len(stopped), 1)

        with (
            mock.patch.object(torrent_session, "_session", None),
            mock.patch.object(torrent_session, "_closing", True),
            mock.patch.object(config, "SWARM_UPLOAD_RATE_ERROR", None),
            self.assertRaises(RuntimeError),
        ):
            torrent_session._get_session()


if __name__ == "__main__":
    unittest.main()
