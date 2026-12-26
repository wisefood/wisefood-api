"""Forward a backend's Server-Sent Events frame by frame, and end them properly.

FoodScholar's streams are passed on chunk for chunk. That is enough while the
backend finishes its own stream, but when the backend goes quiet for longer
than the read timeout, or its connection drops, the gateway's generator
raised after the 200 had gone out: the browser saw the connection cut, often
in the middle of a frame, and the server log an unhandled ASGI error.

`SseRelay` is the same passthrough, aligned on frame boundaries, for streams
whose contract says how they end (the recipe search: `done` or `error`):

* each frame goes out as soon as its blank line has arrived, never later; a
  chunk boundary inside a frame only delays that frame until its end, which is
  also the earliest moment a browser could act on it;
* it remembers the last `seq` and `search_id` it forwarded and whether a
  terminal event went out, so when the backend fails mid-stream the gateway
  can still finish the stream with one well-formed `error` frame, never
  glued onto half a frame;
* keep-alive comments are frames too and pass through untouched.

Frames are split on a blank line, `\\n\\n` (the contract) or `\\r\\n\\r\\n`.
A frame that grows past `MAX_PENDING_BYTES` without ending is not the stream
this was written for: the relay hands over what it holds and passes every
later chunk through unframed, and from then on adds nothing of its own.
"""

from __future__ import annotations

import json
from typing import Iterable, List, Optional

#: Far above the largest frame the search sends (one page of at most 100
#: cards with facets, a few hundred KB).
MAX_PENDING_BYTES = 8 * 1024 * 1024

_SEPARATORS = (b"\n\n", b"\r\n\r\n")
_LONGEST_SEPARATOR = max(len(sep) for sep in _SEPARATORS)


class SseRelay:
    def __init__(
        self,
        *,
        terminal_events: Iterable[str] = ("done", "error"),
        search_id: Optional[str] = None,
    ):
        self._terminal = frozenset(terminal_events)
        self._pending = bytearray()
        self._scan_from = 0
        #: The highest `seq` forwarded so far.
        self.seq = 0
        #: The stream's id as the backend gave it, or the fallback passed in.
        self.search_id = search_id
        #: A terminal event has been forwarded: the stream is complete.
        self.finished = False
        #: Framing was given up (an oversized frame); chunks pass through as is.
        self.unframed = False

    # ------------------------------------------------------------ forward --
    def feed(self, chunk: bytes) -> List[bytes]:
        """The complete frames `chunk` finishes, in order."""
        if not chunk:
            return []
        if self.unframed:
            return [bytes(chunk)]
        self._pending += chunk
        frames: List[bytes] = []
        while True:
            end = self._frame_end()
            if end is None:
                break
            frame = bytes(self._pending[:end])
            del self._pending[:end]
            self._scan_from = 0
            self._note(frame)
            frames.append(frame)
        if len(self._pending) > MAX_PENDING_BYTES:
            frames.append(bytes(self._pending))
            self._pending.clear()
            self.unframed = True
        return frames

    def finish(self) -> List[bytes]:
        """At a clean end of the backend's stream: a last frame that lacked
        only its blank line goes out terminated, rather than being lost."""
        if self.unframed or not bytes(self._pending).strip():
            self._pending.clear()
            return []
        frame = bytes(self._pending).rstrip(b"\r\n") + b"\n\n"
        self._pending.clear()
        self._note(frame)
        return [frame]

    # -------------------------------------------------------------- close --
    def can_end_with_error(self) -> bool:
        """Whether the gateway may still add the terminal `error` frame."""
        return not self.finished and not self.unframed

    def error_frame(self, code: str, message: str, status: int, *, retryable: bool = True) -> bytes:
        """The contract's terminal `error` frame, numbered after the last one sent.

        Whatever half frame the backend left behind was never forwarded, so
        this always starts on a frame boundary.
        """
        self._pending.clear()
        self.seq += 1
        self.finished = True
        data = {
            "seq": self.seq,
            "search_id": self.search_id,
            "code": code,
            "message": message,
            "retryable": retryable,
            "status": status,
        }
        return ("event: error\ndata: " + json.dumps(data, separators=(",", ":")) + "\n\n").encode("utf-8")

    # ----------------------------------------------------------- internal --
    def _frame_end(self) -> Optional[int]:
        best = None
        for sep in _SEPARATORS:
            at = self._pending.find(sep, self._scan_from)
            if at >= 0 and (best is None or at + len(sep) < best):
                best = at + len(sep)
        if best is None:
            # Only the tail can still turn into a separator with the next chunk.
            self._scan_from = max(0, len(self._pending) - (_LONGEST_SEPARATOR - 1))
        return best

    def _note(self, frame: bytes) -> None:
        event = "message"
        data_lines: List[str] = []
        # Split on the SSE line ends only: `splitlines()` would also cut a
        # data line at a U+2028 inside a recipe title.
        for raw in frame.decode("utf-8", errors="replace").split("\n"):
            raw = raw.rstrip("\r")
            if not raw or raw.startswith(":"):
                continue
            field, _, value = raw.partition(":")
            if value.startswith(" "):
                value = value[1:]
            if field == "event":
                event = value
            elif field == "data":
                data_lines.append(value)
        if not data_lines:
            return
        if event in self._terminal:
            self.finished = True
        try:
            data = json.loads("\n".join(data_lines))
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        seq = data.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool) and seq > self.seq:
            self.seq = seq
        search_id = data.get("search_id")
        if isinstance(search_id, str) and search_id:
            self.search_id = search_id
