"""pf listens although another program has the port that the system picked first.

What a mistake here costs: on Windows pf then reaches no peer until it is started again, and nothing says why.
"""

import contextlib
import os
import socket
import tempfile
import time
import unittest
from unittest import mock

import libtorrent as lt

from pirateface import config
from pirateface.client import alerts
from pirateface.client.torrent import session
from tests.fleet.local_site import listening_session

OFF = dict.fromkeys(("enable_dht", "enable_lsd", "enable_upnp", "enable_natpmp"), False)


class PortsOfAnotherProgram(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "only Windows lets a program have a UDP port to itself in this way")
    def test_peers_are_reached_all_the_same(self):
        peer = listening_session(OFF | {"listen_interfaces": "127.0.0.1:0"})
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            following = probe.getsockname()[1] + 1  # Windows hands out ports in order: pf's session is next
        for port in range(following, following + 30):
            taken = self.enterContext(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            taken.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            with contextlib.suppress(OSError):  # someone else has it: just as well
                taken.bind(("0.0.0.0", port))
        self.enterContext(mock.patch.multiple(config, LISTEN="127.0.0.1:0", SWARM_NO_DHT=True))
        self.addCleanup(session.close)
        torrents = []
        for client in session._get_session(), peer:
            params = lt.add_torrent_params()
            params.info_hashes = lt.info_hash_t(lt.sha1_hash(b"a" * 20))
            params.save_path = self.enterContext(tempfile.TemporaryDirectory())
            torrents.append(client.add_torrent(params))
        deadline = time.monotonic() + 20
        while not torrents[0].status().num_peers:
            self.assertLess(time.monotonic(), deadline, "pf reached no peer")
            torrents[0].connect_peer(("127.0.0.1", peer.listen_port()), 0, 0)
            time.sleep(0.05)

    def test_a_port_that_stays_taken_is_not_tried_for_ever(self):
        real = lt.session(OFF | {"listen_interfaces": "192.0.2.1:0"})  # an address no machine has
        spy = mock.Mock(wraps=real)
        self.enterContext(mock.patch.object(alerts, "LISTEN_RETRIES", 3))
        self.addCleanup(alerts.stop_pump)
        alerts.start_pump(spy, debug=False)
        deadline = time.monotonic() + 10
        while spy.reopen_network_sockets.call_count < 3:
            self.assertLess(time.monotonic(), deadline, "never tried again")
            time.sleep(0.05)
        time.sleep(1)
        self.assertEqual(spy.reopen_network_sockets.call_count, 3)


if __name__ == "__main__":
    unittest.main()
