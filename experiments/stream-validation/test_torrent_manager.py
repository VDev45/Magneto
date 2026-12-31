import unittest

import requests

from models import Task
from torrent_manager import TorrentManager

HEX = "08ada5a7a6183aae1e09d831df6748d566095a10"
# base32 of the same infohash, the other legal form in a magnet URI
BASE32 = "BCW2LJ5GDA5K4HQJ3AY56Z2I2VTASWQQ"


class InfohashTests(unittest.TestCase):
    """_infohash backs the 409 re-tag path, so it must parse both encodings
    and refuse garbage rather than send it to qBittorrent."""

    def test_hex(self):
        self.assertEqual(
            TorrentManager._infohash(f"magnet:?xt=urn:btih:{HEX}&dn=x"), HEX
        )

    def test_base32_decodes_to_the_same_hex(self):
        self.assertEqual(
            TorrentManager._infohash(f"magnet:?xt=urn:btih:{BASE32}"), HEX
        )

    def test_uppercase_hex_is_normalised(self):
        self.assertEqual(
            TorrentManager._infohash(f"magnet:?xt=urn:btih:{HEX.upper()}"), HEX
        )

    def test_rejects_non_magnet(self):
        self.assertIsNone(TorrentManager._infohash("not-a-magnet"))

    def test_rejects_wrong_length_digest(self):
        self.assertIsNone(TorrentManager._infohash("magnet:?xt=urn:btih:garbage"))


class Qbittorrent5ResponseTests(unittest.TestCase):
    """4.x returns "Ok."; 5.x returns JSON / 204. add_magnet must accept both
    and only reject when the payload genuinely reports no success."""

    def test_accepts_legacy_ok(self):
        self.assertTrue(TorrentManager._add_accepted("Ok."))
        self.assertTrue(TorrentManager._add_accepted("Ok"))

    def test_accepts_5x_json(self):
        self.assertTrue(
            TorrentManager._add_accepted(
                '{"added_torrent_ids":["08ada5a7"],"failure_count":0,'
                '"pending_count":0,"success_count":1}'
            )
        )

    def test_rejects_zero_success(self):
        self.assertFalse(
            TorrentManager._add_accepted('{"added_torrent_ids":[],"success_count":0}')
        )

    def test_rejects_unparseable(self):
        self.assertFalse(
            TorrentManager._add_accepted("<html>502 Bad Gateway</html>")
        )

    def test_rejects_empty_body(self):
        self.assertFalse(TorrentManager._add_accepted(""))


class DuplicateTorrentAdoptionTests(unittest.TestCase):
    """A restored hybrid torrent is keyed by v2 hash, not the magnet's btih."""

    V2 = "a7acc067bf3cf452e9e72c622ed1d3752c159710d804ceba4ebb6c6c6a05462c"
    CURRENT_HASH = V2[:40]

    def _duplicate_manager(self, torrents):
        manager = TorrentManager("http://qbit", "admin", "pw")
        calls = []

        def fake_post(path, **data):
            calls.append((path, data))
            if path.endswith("/torrents/add"):
                response = requests.Response()
                response.status_code = 409
                raise requests.HTTPError("409 Conflict", response=response)
            return ""

        manager._post = fake_post
        manager._get = lambda path, **params: torrents
        return manager, calls

    def test_retags_duplicate_by_qbittorrents_current_hash(self):
        torrents = [
            {
                "hash": self.CURRENT_HASH,
                "infohash_v1": HEX,
                "infohash_v2": self.V2,
            }
        ]
        manager, calls = self._duplicate_manager(torrents)
        magnet = (
            f"magnet:?xt=urn:btih:{HEX}&xt=urn:btmh:1220{self.V2}"
        )
        manager.add_magnet(Task(id="task-1", magnet=magnet), "/downloads")

        self.assertEqual(
            calls[-1],
            (
                "/api/v2/torrents/setTags",
                {"hashes": self.CURRENT_HASH, "tags": "task-1"},
            ),
        )

    def test_retags_duplicate_by_v1_hash_when_that_is_current(self):
        torrents = [
            {
                "hash": HEX,
                "infohash_v1": HEX,
                "infohash_v2": self.V2,
            }
        ]
        manager, calls = self._duplicate_manager(torrents)
        magnet = f"magnet:?xt=urn:btih:{HEX}"
        manager.add_magnet(Task(id="task-2", magnet=magnet), "/downloads")

        self.assertEqual(calls[-1][1]["hashes"], HEX)

    def test_duplicate_that_cannot_be_matched_raises_clear_error(self):
        manager, calls = self._duplicate_manager([])
        with self.assertRaisesRegex(RuntimeError, "already present"):
            manager.add_magnet(
                Task(id="task-3", magnet=f"magnet:?xt=urn:btih:{HEX}"),
                "/downloads",
            )
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()