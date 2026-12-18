"""Bounded, timestamped JSON Lines spool, independent of the heartbeat and pipe reader."""

import codecs
import http.client
import json
import threading
import time
import urllib.error


class Journal:
    def __init__(self, path, client, job, reconnect=None):
        self.path = path
        self.client = client
        self.job = job
        self.reconnect = reconnect
        self.offset = 0
        self.size = 0
        self.truncated = False
        self.complete = threading.Event()
        self.thread = threading.Thread(target=self.send, daemon=True)
        self.output = path.open("wb")
        self.decode = codecs.getincrementaldecoder("utf-8")("replace")
        self.thread.start()

    def append(self, chunk):
        if self.truncated:
            return
        text = self.decode.decode(chunk, final=not chunk)
        if not text:
            return
        line = (
            json.dumps({"time": time.time(), "text": text}, ensure_ascii=False).encode()
            + b"\n"
        )
        if self.size + len(line) > 64 * 1024**2 - 256:
            self.truncated = True
            line = (
                json.dumps(
                    {
                        "time": time.time(),
                        "text": "\n[Orchard log truncated at 64 MiB]\n",
                    }
                ).encode()
                + b"\n"
            )
        try:
            self.output.write(line)
            self.output.flush()
            self.size += len(line)
        except OSError:
            self.truncated = True

    def close(self):
        self.output.close()
        self.complete.set()
        self.thread.join(timeout=None if self.reconnect else 15)
        return self.offset == self.size and not self.truncated

    def send(self):
        index = failures = 0
        with self.path.open("rb") as source:
            while True:
                if self.offset >= self.size:
                    if self.complete.is_set() and self.offset >= self.size:
                        return
                    self.complete.wait(0.4)
                    continue
                source.seek(self.offset)
                lines = []
                ends = []
                while (
                    len(lines) < 256
                    and source.tell() < self.size
                    and source.tell() - self.offset < 512 * 1024
                ):
                    lines.append(json.loads(source.readline()))
                    ends.append(source.tell())
                try:
                    response = self.client.call(
                        "/jobs/" + self.job["id"] + "/logs",
                        {"lease": self.job["lease"], "offset": index, "records": lines},
                    )
                    # The previous request may have committed before its reply
                    # was lost. This retry may also contain newer log records.
                    # Advance only over the acknowledged prefix.
                    count = response["offset"] - index
                    if not 0 < count <= len(lines):
                        return
                    index = response["offset"]
                    self.offset = ends[count - 1]
                    failures = 0
                except (OSError, ValueError, http.client.HTTPException) as exc:
                    if isinstance(exc, urllib.error.HTTPError):
                        exc.close()
                        if exc.code in (401, 403, 409, 413, 422):
                            return
                    failures += 1
                    if self.complete.is_set() and failures >= 3:
                        return
                    if self.reconnect and not self.reconnect():
                        return
                    time.sleep(min(3, failures))
