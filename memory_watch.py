"""Shared RAM reservation warnings for the server and pre-0.6.1 coordinators."""

GIB = 1024**3
INTERVAL = 60
TEXT_INTERVAL = 300


def show_text(event, last):
    """Keep minute-level machine events, but quiet small fluctuations in text."""
    return (
        not last
        or last["attempt"] != event["attempt"]
        or event["rss_bytes"] * 100 > event["reserved_bytes"] * 105
        or event["elapsed"] >= last["elapsed"] + TEXT_INTERVAL
    )


def observe(
    job_id, attempt, ram, rss, elapsed, timestamp, previous=None, *, server_time=False
):
    """Use coordinator time for new servers and elapsed for legacy clients."""
    reserved = ram * GIB
    if rss <= reserved:
        return None
    if (
        previous
        and previous["attempt"] == attempt
        and (
            timestamp < previous["time"] + INTERVAL
            if server_time
            else elapsed < previous["elapsed"] + INTERVAL
        )
    ):
        return previous
    ratio = rss / reserved
    return {
        "event": "job.warning",
        "code": "memory_overrun",
        "id": f"{job_id}:{attempt}:memory:{elapsed}",
        "job_id": job_id,
        "attempt": attempt,
        "time": timestamp,
        "elapsed": elapsed,
        "rss_bytes": rss,
        "reserved_bytes": reserved,
        "ratio": round(ratio, 4),
        "message": f"Memory over reservation. Process group RSS {rss / GIB:.2f} GiB of {ram} GiB ({ratio:.2f}×).",
        "action": "cancel_and_resubmit",
        "hint": "Stop this job, confirm it has stopped, then submit a new job with smaller batches or less parallelism. Retrying unchanged may repeat the overrun.",
    }


def describe(event):
    return f"[Orchard warning · {event['code']} · {event['job_id']} · attempt {event['attempt']}] {event['message']} {event['hint']}"


def legacy(job, metrics, previous):
    """Derive an event from an older coordinator's most recent observation."""
    if metrics["attempt"] != job["attempt"] or not metrics["samples"]:
        return None
    sample = metrics["samples"][-1]
    return observe(
        job["id"],
        job["attempt"],
        job["ram"],
        sample["rss"],
        sample["elapsed"],
        sample["time"],
        previous,
    )


def print_warning(event):
    import sys

    print(describe(event), file=sys.stderr, flush=True)


class Listener:
    """Deliver an active warning once even when status is polled frequently."""

    def __init__(self, callback):
        self.callback = callback
        self.previous = None
        self.last_text = None

    def update(self, job):
        event = job.get("memory_warning")
        if (
            event
            and self.callback
            and (not self.previous or self.previous["id"] != event["id"])
        ):
            if self.callback is not print_warning:
                self.callback(event)
            elif show_text(event, self.last_text):
                self.callback(event)
                self.last_text = event
        self.previous = event
