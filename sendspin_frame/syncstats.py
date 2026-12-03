"""Sendspin sync numbers for the stats overlay: how far off the audio is, buffer, clock sync.

Runs in the audio process. The upstream player keeps these numbers in private attributes of
objects it doesn't expose, so we (1) swap in a subclass of `AudioPlayer` that registers itself,
(2) count the player's own "underflow" and "reanchor" log messages, and (3) watch the clock
sync filter of the connection for the network round trip. Everything is read defensively:
if an upgrade of `sendspin` renames something, the overlay shows less, the audio is untouched.
"""

from __future__ import annotations

import logging
import time
import weakref
from collections import deque
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

RECENT_S = 60.0  # "events in the last minute"


@dataclass(frozen=True)
class SyncStats:
    """Picklable snapshot, sent to the screen process."""

    state: str | None  # player state: PLAYING, WAITING_FOR_START, ... None = no stream
    sync_error_ms: float | None  # + = we play behind the group, - = ahead
    buffer_s: float | None  # audio queued in the player
    correction_pct: float | None  # + = speeding up (dropping samples), - = slowing down
    clock_ms: float | None  # uncertainty of the clock sync with the server (1 sigma)
    rtt_ms: float | None  # network round trip of the last clock sync message
    rtt_max_ms: float | None  # worst round trip in the last minute
    decode_queue: int | None  # chunks waiting for the decode thread
    underruns: int
    underruns_recent: int
    reanchors: int
    reanchors_recent: int

    def lines(self) -> list[str]:
        if self.state is None:
            first = "Sendspin: no audio stream"
        elif self.state != "PLAYING":
            first = f"Sendspin: {self.state.lower().replace('_', ' ')}"
        else:
            parts = []
            if self.sync_error_ms is not None:
                parts.append(f"Sync {self.sync_error_ms:+.1f} ms")
            if self.correction_pct:
                parts.append(f"speed {self.correction_pct:+.2f}%")
            if self.buffer_s is not None:
                parts.append(f"buffer {self.buffer_s:.1f} s")
            first = "   ".join(parts) or "Sendspin: playing"
        net = []
        if self.clock_ms is not None:
            net.append(f"clock ±{self.clock_ms:.1f} ms")
        if self.rtt_ms is not None:
            rtt = f"ping {self.rtt_ms:.0f} ms"
            if self.rtt_max_ms is not None and self.rtt_max_ms > self.rtt_ms * 1.5:
                rtt += f" (max {self.rtt_max_ms:.0f})"
            net.append(rtt)
        events = [
            f"underruns {self.underruns}"
            + (f" ({self.underruns_recent}/min)" if self.underruns_recent else ""),
            f"resyncs {self.reanchors}"
            + (f" ({self.reanchors_recent}/min)" if self.reanchors_recent else ""),
        ]
        if self.decode_queue:
            events.append(f"queue {self.decode_queue}")
        return [first, "   ".join(net) or "clock not synced", "   ".join(events)]


class _Events:
    def __init__(self) -> None:
        self.total = 0
        self._times: deque[float] = deque()

    def add(self) -> None:
        self.total += 1
        self._times.append(time.monotonic())

    def recent(self) -> int:
        cutoff = time.monotonic() - RECENT_S
        while self._times and self._times[0] < cutoff:
            self._times.popleft()
        return len(self._times)


class _LogCounter(logging.Filter):
    """Counts the player's own warnings; never hides a message."""

    def __init__(self, tracker: SyncTracker) -> None:
        super().__init__()
        self.tracker = tracker

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.msg if isinstance(record.msg, str) else ""
        if msg.startswith("Audio underflow"):
            self.tracker.underruns.add()
        elif msg.startswith("Sync error") and "reanchor" in msg:
            self.tracker.reanchors.add()
        return True


class SyncTracker:
    def __init__(self) -> None:
        self._player: Any = None  # weakref to the live AudioPlayer
        self._filter_ref: Any = None  # weakref to the clock filter we wrapped
        self._rtts: deque[tuple[float, float]] = deque()
        self.underruns = _Events()
        self.reanchors = _Events()

    def install(self) -> None:
        try:
            from sendspin import audio_connector
        except ImportError:
            logger.warning("Sync stats unavailable: sendspin.audio_connector not found")
            return
        base = audio_connector.AudioPlayer
        tracker = self

        class TrackedAudioPlayer(base):  # type: ignore[misc, valid-type]
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                tracker._player = weakref.ref(self)

        audio_connector.AudioPlayer = TrackedAudioPlayer
        logging.getLogger(base.__module__).addFilter(_LogCounter(self))

    def _watch_clock(self, client: Any) -> Any:
        """The clock filter of the current connection; wraps its update() to see the RTT."""
        conn = getattr(client, "_admitted_connection", None)
        tf = getattr(conn, "_time_filter", None)
        if tf is None:
            return None
        if self._filter_ref is None or self._filter_ref() is not tf:
            original = tf.update
            rtts = self._rtts

            def update(measurement: int, max_error: int, time_added: int) -> None:
                # max_error is the one-way network delay of this measurement, in µs.
                rtts.append((time.monotonic(), 2 * max_error / 1000))
                original(measurement, max_error, time_added)

            tf.update = update
            self._filter_ref = weakref.ref(tf)
            self._rtts.clear()
        return tf

    def snapshot(self, client: Any, audio_handler: Any) -> SyncStats:
        player = self._player() if self._player else None
        state = sync = buf = corr = None
        if player is not None and getattr(player, "_format", None) is not None:
            st = getattr(player, "_playback_state", None)
            state = getattr(st, "name", None)
            err = getattr(player, "_sync_error_filtered_us", None)
            sync = err / 1000 if err is not None else None
            queued = getattr(player, "_queued_duration_us", None)
            buf = queued / 1_000_000 if queued is not None else None
            drop = getattr(player, "_drop_every_n_frames", 0) or 0
            ins = getattr(player, "_insert_every_n_frames", 0) or 0
            corr = 100 / drop if drop else (-100 / ins if ins else 0.0)

        clock = rtt = rtt_max = None
        try:
            tf = self._watch_clock(client) if client is not None else None
            if tf is not None and tf.is_synchronized:
                clock = tf.error / 1000
        except Exception:  # noqa: BLE001
            tf = None
        cutoff = time.monotonic() - RECENT_S
        while self._rtts and self._rtts[0][0] < cutoff:
            self._rtts.popleft()
        if self._rtts:
            rtt = self._rtts[-1][1]
            rtt_max = max(r for _, r in self._rtts)

        qsize = None
        worker = getattr(audio_handler, "_audio_worker", None)
        q = getattr(worker, "_queue", None)
        if q is not None:
            try:
                qsize = q.qsize()
            except (NotImplementedError, AttributeError):
                pass

        return SyncStats(
            state=state, sync_error_ms=sync, buffer_s=buf, correction_pct=corr,
            clock_ms=clock, rtt_ms=rtt, rtt_max_ms=rtt_max, decode_queue=qsize,
            underruns=self.underruns.total, underruns_recent=self.underruns.recent(),
            reanchors=self.reanchors.total, reanchors_recent=self.reanchors.recent(),
        )


tracker = SyncTracker()
