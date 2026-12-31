from __future__ import annotations

import base64
import binascii
import json
import re
import time
from typing import Any

import requests
from requests import HTTPError

from models import Task, TaskState, TorrentFile

# qBittorrent piece state codes: 0 not downloaded, 1 in progress, 2 complete.
DOWNLOADED_PIECE = 2


class TorrentManager:
    """qBittorrent adapter. Nothing outside this class talks to its API."""

    def __init__(self, base_url: str, username: str, password: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers["Referer"] = self.base_url + "/"
        self.username = username
        self.password = password

    def login(self) -> None:
        response = self.session.post(
            f"{self.base_url}/api/v2/auth/login",
            data={"username": self.username, "password": self.password},
            timeout=15,
        )
        response.raise_for_status()
        # qBittorrent 4.x answers 200 with body "Ok."; 5.x answers 204 No
        # Content. Both mean authenticated, so only an explicit 403 is a
        # rejection -- checking the body alone broke every call on 5.x.
        if response.status_code == 403:
            raise RuntimeError(
                f"qBittorrent rejected the credentials (403): {response.text}"
            )

    def _get(self, path: str, **params: Any):
        response = self.session.get(
            f"{self.base_url}{path}", params=params, timeout=15
        )
        response.raise_for_status()
        return response.json()

    def _post(self, path: str, **data: Any) -> str:
        response = self.session.post(
            f"{self.base_url}{path}", data=data, timeout=15
        )
        response.raise_for_status()
        return response.text

    def add_magnet(self, task: Task, save_path: str) -> None:
        try:
            result = self._post(
                "/api/v2/torrents/add",
                urls=task.magnet,
                savepath=save_path,
                tags=task.id,
            )
        except HTTPError as exc:
            if exc.response.status_code != 409:
                raise
            # 409: qBittorrent already has this torrent (its BT_backup lives in
            # the persistent qbit-config). Adopt it under this task's tag so
            # wait_for_hash can still find it -- otherwise the tag lookup times
            # out against a torrent tagged for an earlier task.
            hashes = self._magnet_hashes(task.magnet)
            if not hashes:
                raise RuntimeError(
                    "qBittorrent reported the magnet as already present "
                    "but its infohash could not be parsed"
                ) from exc
            existing = self._find_torrent_by_hashes(
                self._get("/api/v2/torrents/info"), hashes
            )
            if existing is None:
                raise RuntimeError(
                    "qBittorrent reported the magnet as already present "
                    "but no existing torrent matched its infohash"
                )
            # Use qBittorrent's own `hash` field: a hybrid magnet can be
            # restored under its v2 hash, while the magnet's btih is v1.
            # setTags with the wrong hash silently does nothing (204), and
            # the tag lookup then times out with no torrent_hash on the task.
            self._post(
                "/api/v2/torrents/setTags",
                hashes=existing["hash"],
                tags=task.id,
            )
            return

        # qBittorrent 4.x replies "Ok."; 5.x replies JSON carrying counts.
        if not self._add_accepted(result):
            raise RuntimeError(f"qBittorrent rejected magnet: {result}")

    @staticmethod
    def _add_accepted(result: str) -> bool:
        """Did torrents/add accept the magnet? Both API generations say yes."""
        if result.strip().lower() in {"ok.", "ok"}:
            return True
        try:
            payload = json.loads(result)
        except ValueError:
            return False
        return bool(payload.get("success_count"))

    @staticmethod
    def _infohash(magnet: str) -> str | None:
        match = re.search(r"urn:btih:([0-9a-zA-Z]+)", magnet)
        if not match:
            return None
        digest = match.group(1)
        # Base32 (32 chars) and hex (40 chars) infohashes are both legal.
        if len(digest) == 32:
            try:
                digest = base64.b32decode(digest).hex()
            except (ValueError, binascii.Error):
                return None
        return digest.lower() if len(digest) == 40 else None

    @staticmethod
    def _magnet_hashes(magnet: str) -> set[str]:
        """Every infohash a magnet carries: btih v1 (hex/base32) and btmh v2."""
        hashes: set[str] = set()
        v1 = TorrentManager._infohash(magnet)
        if v1:
            hashes.add(v1)
        for match in re.finditer(r"urn:btmh:(?:1220)?([0-9a-fA-F]{64})", magnet):
            hashes.add(match.group(1).lower())
        return hashes

    @staticmethod
    def _find_torrent_by_hashes(torrents: list[dict], hashes: set[str]):
        """Find a torrent row matching any hash from the magnet.

        qBittorrent 5 exposes ``infohash_v1``/``infohash_v2`` alongside
        ``hash``. On a hybrid torrent ``hash`` can be a 40-char prefix of the
        v2 hash, so compare both the full values and that prefix.
        """
        for torrent in torrents:
            candidates = {
                str(torrent.get(field, "")).lower()
                for field in ("hash", "infohash_v1", "infohash_v2")
            }
            candidates.discard("")
            for digest in hashes:
                if digest in candidates:
                    return torrent
                if len(digest) == 64 and digest[:40] in candidates:
                    return torrent
                if len(digest) == 40 and any(
                    len(candidate) == 64 and candidate.startswith(digest)
                    for candidate in candidates
                ):
                    return torrent
        return None

    def wait_for_hash(self, task: Task, timeout: int = 60) -> None:
        """Block until the torrent exists *and* its metadata has arrived.

        Waiting only for the hash is not enough: a magnet lists no files until
        qBittorrent has fetched metadata from peers, and file selection is
        impossible before then. Do not start the torrent stopped to "avoid
        downloading" -- qBittorrent then never fetches metadata at all. File
        priority (see select_files) is what actually limits the download.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            torrents = self._get("/api/v2/torrents/info", tag=task.id)
            if torrents:
                torrent = torrents[0]
                task.torrent_hash = torrent["hash"]
                task.name = torrent["name"]
                files = self._get(
                    "/api/v2/torrents/files", hash=task.torrent_hash
                )
                if files:
                    return
            time.sleep(1)
        if task.torrent_hash:
            raise TimeoutError(
                f"Metadata never arrived for {task.torrent_hash} -- no peers? "
                "Check the trackers and that outbound TCP/6881 is not blocked."
            )
        raise TimeoutError("Torrent did not appear in qBittorrent")

    def refresh(self, task: Task) -> None:
        if not task.torrent_hash:
            raise RuntimeError("Task has no torrent hash")
        torrents = self._get(
            "/api/v2/torrents/info", hashes=task.torrent_hash
        )
        if not torrents:
            raise RuntimeError("Torrent no longer exists")
        torrent = torrents[0]
        task.name = torrent["name"]
        task.progress = torrent["progress"]
        qbit_state = torrent.get("state", "")
        if torrent["progress"] >= 1:
            task.state = TaskState.COMPLETED
        elif qbit_state in {"pausedDL", "queuedDL"}:
            task.state = TaskState.QUEUED
        elif qbit_state in {"metaDL", "checkingDL"}:
            task.state = TaskState.METADATA
        else:
            task.state = TaskState.DOWNLOADING

        files = self._get(
            "/api/v2/torrents/files", hash=task.torrent_hash
        )
        # Piece size is a torrent-wide property; every file shares it.
        piece_size = 0
        properties = self._get(
            "/api/v2/torrents/properties", hash=task.torrent_hash
        )
        if properties:
            piece_size = int(properties.get("piece_size") or 0)

        # qBittorrent reports piece_range per file but not the byte offset,
        # so derive the offset by accumulating preceding file sizes. Files are
        # laid out in index order, so this is exact rather than a guess.
        task.files = []
        running_offset = 0
        for f in files:
            span = f.get("piece_range")
            task.files.append(
                TorrentFile(
                    index=f["index"],
                    name=f["name"].rsplit("/", 1)[-1],
                    size=f["size"],
                    progress=f["progress"],
                    priority=f["priority"],
                    path=f["name"],
                    offset=running_offset,
                    piece_size=piece_size,
                    piece_range=(int(span[0]), int(span[1]))
                    if span
                    else None,
                )
            )
            running_offset += int(f["size"])

    def select_files(self, task: Task, selected: set[int]) -> None:
        if not task.torrent_hash:
            raise RuntimeError("Task has no torrent hash")
        all_files = {f.index for f in task.files}
        invalid = selected - all_files
        if invalid:
            raise ValueError(f"Unknown file indexes: {sorted(invalid)}")

        deselected = all_files - selected
        if deselected:
            # qBittorrent 5.x renamed these: `hash` not `hashes`, and
            # `priority` not `prio`. The 4.x spelling returns 400.
            self._post(
                "/api/v2/torrents/filePrio",
                hash=task.torrent_hash,
                id="|".join(map(str, deselected)),
                priority=0,
            )
        if selected:
            self._post(
                "/api/v2/torrents/filePrio",
                hash=task.torrent_hash,
                id="|".join(map(str, selected)),
                priority=1,
            )
        task.selected_files = selected
        self._prioritize_container_index(task, selected)

    def _prioritize_container_index(
        self, task: Task, selected: set[int]
    ) -> None:
        """Make qBittorrent fetch the container index before the payload.

        An MP4 written by most tools puts ``moov`` at the *end* of the file.
        Measured on Sintel.mp4::

            ftyp   offset=0          len=32          ( 0.0%)
            free   offset=32         len=8           ( 0.0%)
            mdat   offset=40         len=128641498   (99.5%)   <- the video
                   offset=128641538  len=600214      ( 0.5%)   <- moov, last

        No demuxer can play a single frame without ``moov`` -- it carries the
        sample table -- so until those bytes arrive the player asks for the
        tail, the piece gate answers 425 rather than inventing data, and the
        browser reports a demuxer read error. That is the gate working, not
        failing, but it does mean playback cannot start early.

        ``toggleFirstLastPiecePrio`` raises the priority of the first and last
        pieces, which pulls that trailing index down first. Measured at a
        250 KB/s throttle the whole moov was present 28 seconds in, at 34.5%
        overall progress, after which Chrome reached ``canplay`` and played in
        real time.

        Only applied when a video file is selected: a subtitle has no index to
        chase, and prioritising pieces for one slows down the file the user
        actually wants to watch.

        It also enables sequential download, which is the single biggest
        lever on how much is playable early. libtorrent defaults to
        rarest-first, so complete pieces scatter: measured on Sintel, 333 of
        987 pieces were complete at 35% overall progress, spread over 217
        separate runs, and the *playable prefix* -- the unbroken run from byte
        0, which is all a player starting at the beginning can reach -- sat
        at 1-2%. With sequential download on, the prefix tracked overall
        progress directly (9.1%, 13.2%, 15.4%, 16.3% as the same download
        advanced). Same bytes on disk, an order of magnitude more of it
        reachable.

        Both are independent toggles and both must be read before being
        posted, for the same reason: posting twice turns them back off.

        Known limit: the index priority reaches the index only when the video
        sits at the end of the torrent, because "last piece" means the last
        piece of the whole torrent. For a video that is a small file in the
        middle, the trailing pieces belong to some other file and this does
        nothing -- that case needs a faststart/fMP4 asset or per-piece
        prioritisation from a lower-level engine.

        The Web API has no per-piece priority endpoint at all (checked against
        the 5.0 docs and a live 5.2.4: only ``pieceStates`` and
        ``pieceHashes`` read, plus ``toggleFirstLastPiecePrio``). So the gate
        can only wait for pieces the engine happens to be fetching; it cannot
        ask for the ones a seek needs. Closing that gap needs the
        ``LibtorrentEngine`` swap.
        """
        if not any(f.is_video for f in task.files if f.index in selected):
            return

        try:
            self._ensure_toggle(
                task, "/api/v2/torrents/toggleFirstLastPiecePrio",
                "f_l_piece_prio",
            )
            self._ensure_toggle(
                task, "/api/v2/torrents/toggleSequentialDownload", "seq_dl",
            )
        except HTTPError:
            # A missing endpoint or a rejected call must not fail file
            # selection. The worst case is the old behaviour: no playback
            # until the download completes.
            pass

    def _ensure_toggle(
        self, task: Task, endpoint: str, field: str
    ) -> None:
        """Post ``endpoint`` only if ``field`` is currently off.

        Every ``toggle*`` endpoint is a TOGGLE, not a setter, so an
        unconditional post turns an already-set option back off. Reading first
        is the only way to make these idempotent -- and getting it wrong
        silently undoes a setting an earlier call turned on, which is exactly
        the class of bug that leaves a download stalled for no visible reason.

        ``field`` is the 5.x name in ``torrents/info``. qBittorrent renamed
        these: ``first_last_prio_pieces`` became ``f_l_piece_prio`` and
        ``sequential_download`` became ``seq_dl``. Reading a 4.x name yields
        ``None``, which reads as "off" and re-posts the toggle, turning it
        back off. ``torrents/info`` also reports ``seq_dl`` as absent on some
        builds, which must read as "off" rather than raise.
        """
        entries = self._get(
            "/api/v2/torrents/info", hashes=task.torrent_hash
        )
        for entry in entries:
            if entry.get("hash") == task.torrent_hash:
                if entry.get(field):
                    return
                break
        self._post(endpoint, hashes=task.torrent_hash)

    def _first_last_prio(self, task: Task) -> bool:
        """Whether first/last piece priority is already on for this torrent.

        Retained because the index tests assert on it directly. The toggle
        itself now goes through :meth:`_ensure_toggle`.
        """
        return self._flag(task, "f_l_piece_prio")

    def sequential_download(self, task: Task) -> bool:
        """Whether the torrent is downloading in piece order.

        5.x reports this as ``seq_dl`` (4.x: ``sequential_download``), the
        same rename family as ``f_l_piece_prio``. Returns False when the
        torrent is unknown, so a caller cannot mistake "no such torrent" for
        "sequential, nothing to do".
        """
        return self._flag(task, "seq_dl")

    def _flag(self, task: Task, field: str) -> bool:
        """Read a boolean torrent flag from ``torrents/info`` by its 5.x name."""
        entries = self._get(
            "/api/v2/torrents/info", hashes=task.torrent_hash
        )
        for entry in entries:
            if entry.get("hash") == task.torrent_hash:
                return bool(entry.get(field))
        return False

    def start(self, task: Task) -> None:
        if not task.torrent_hash:
            raise RuntimeError("Task has no torrent hash")
        self._post("/api/v2/torrents/start", hashes=task.torrent_hash)

    def stop(self, task: Task) -> None:
        if task.torrent_hash:
            self._post("/api/v2/torrents/stop", hashes=task.torrent_hash)

    def piece_states(self, task: Task) -> list[int]:
        if not task.torrent_hash:
            raise RuntimeError("Task has no torrent hash")
        return self._get(
            "/api/v2/torrents/pieceStates", hash=task.torrent_hash
        )

    def first_missing_piece(
        self, task: Task, first: int, last: int
    ) -> int | None:
        """Lowest piece index in [first, last] that is not yet downloaded.

        Piece states are 0=not downloaded, 1=in progress, 2=complete, so
        anything below 2 is bytes we must not serve. Returns None when the
        whole span is complete.

        A span reaching past the end of the reported array counts as
        missing. The engine not describing a piece is not evidence that the
        piece is downloaded, and assuming otherwise would reintroduce the
        sparse-zero reads this method exists to prevent.
        """
        if last < first:
            return None
        states = self.piece_states(task)
        if not states:
            return first
        for piece in range(first, last + 1):
            if piece >= len(states) or states[piece] < DOWNLOADED_PIECE:
                return piece
        return None

    def wait_for_pieces(
        self,
        task: Task,
        first: int,
        last: int,
        timeout: float = 30.0,
        poll_interval: float = 0.25,
    ) -> int | None:
        """Block until pieces [first, last] are all downloaded.

        Returns the lowest still-missing piece index, or None when the span
        completed. The bounded timeout matters: a media player holding a
        request open forever is worse than an honest short response, so this
        never waits indefinitely.

        This is the piece-on-demand wait that PLAN.md §12 leaves open. It
        reads only engine-reported piece states, so it works whether the
        data arrived from a peer or was restored from a previous session.
        """
        deadline = time.monotonic() + timeout
        while True:
            missing = self.first_missing_piece(task, first, last)
            if missing is None:
                return None
            if time.monotonic() >= deadline:
                return missing
            time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))

    def status(self, task: Task) -> dict[str, Any] | None:
        """Raw engine info for one task, or None if the torrent is gone.

        Reporting stays behind this class so nothing else reaches the
        qBittorrent API directly (PLAN.md §9: TorrentManager owns "status").
        """
        if not task.torrent_hash:
            return None
        torrents = self._get(
            "/api/v2/torrents/info", hashes=task.torrent_hash
        )
        return torrents[0] if torrents else None

    def remove(self, task: Task, delete_files: bool = False) -> None:
        if not task.torrent_hash:
            return
        self._post(
            "/api/v2/torrents/delete",
            hashes=task.torrent_hash,
            deleteFiles=str(delete_files).lower(),
        )
