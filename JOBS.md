# Orchard 0.6 job management

## Sensitive jobs

**Sensitive** starts checked in 0.6.19. Orchard keeps sensitive, restricted and automatically scheduled jobs on trusted hosts. To use an untrusted host, review the command and every input, clear Sensitive, select that exact machine and confirm. Your access key must allow this. The host can keep copies and falsify results. Verify logs and output files independently. A rerun preserves sensitivity. Submit a fresh reviewed job to change it. See [worker trust](ACCESS.md#untrusted-workers).

Use **Docs → REST API** for the [HTTP reference](HTTP.md). The machine-readable schema is at `/openapi.json`. The public guides contain no fleet data. API calls require an Orchard bearer key.

To require a [Restricted offline worker](ACCESS.md#restricted-offline-workers), use `client.run("echo ready", restricted=True)` or `python3 orchard.py --restricted 'echo ready'`. The dashboard and agent CLI also support this mode. A CPU job submitted without the flag still requires a native worker.

For automated clients see the [agent CLI](AGENT.md). The SDK accepts a directory or archive as `project`, a list of paths as `required`, worker programs as `tools` and a project-relative pip file as `requirements`. To reuse [prebuilt resources](AGENT.md#reuse-a-python-environment-or-dataset), pass `environment="ml-v1"` or `dataset="corpus-v1"` or both to `Client.run`. Omit `requirements` when selecting an environment. The worker starts each attempt in a new workspace.

Stage a large R2 archive once with `client.upload_source("project.zip")` and pass the returned ID to `client.submit("python3 main.py", source=source_id)`. See [reuse windows and storage](R2.md#reuse-a-source).

## Start a job and reattach

Use Python 3.9 or later with `orchard.py`, `memory_watch.py`, `projects.py` and `transfers.py` together on your import path. Set `ORCHARD_URL` and `ORCHARD_KEY` using the [client setup instructions](QUICKSTART.md#connect-from-a-terminal). Use a submitter key for job management or a viewer key for inspection. All submitters share control over all jobs.

```python
from orchard import Client, Job

client = Client()
job = client.submit(
    'echo "attempt $ORCHARD_ATTEMPT"; sleep 10; echo done > "$ORCHARD_OUTPUT/result"',
    name="Smoke test", tags=["example", "daily"], priority=10,
    retries=2, backoff=5, cpu=1, ram=2,
)
print(job.id, flush=True)
```

Save the ID. Closing the submitting process leaves the job running. In a new session with the same coordinator URL and a valid key, use the saved ID.

In 0.6.11 both sync and async waits [reconnect automatically](HTTP.md#wait-for-results) up to three times on temporary network failures. The client retains the log tail and RAM warning IDs during reconnects. If you consume `wait_updates` directly, allow for repeated snapshots.

```python
from orchard import Job

job = Job.from_id("YOUR_JOB_ID")
print(job.status())               # includes attempts, latest log tail and files
print(job.processes())            # latest sampled processes, including after exit
print(job.metrics(points=120))    # samples for the current or final attempt
for record in job.logs(follow=True):
    print(record["text"], end="", flush=True)
    cursor = record["id"]        # persist after processing
print(job.artifacts())            # current attempt's R2 files
if job.status()["output"]:
    job.download("results.zip")
```

Pass `after=cursor` to resume reading, `q="epoch"` to match text or `attempt=1` to narrow results. The default reads all attempts to date. Each record contains an integer ID, attempt number, worker Unix timestamp and a chunk of merged stdout and stderr. A chunk may contain multiple lines or a partial line. Text matching uses SQLite's ASCII case folding within each chunk. The SDK polls once per second while following. The REST equivalent is `GET /jobs/{id}/logs?after=0&limit=100`. Use the returned `next` for the next request, drain pages while `more` is true and stop at `done`. For filtered requests, `next` may also advance over nonmatching data. Keep a separate cursor per query.

## Pass an output to a follow-up job

With Orchard 0.6.12 and R2, submit both jobs with the same key. Once the producer has succeeded or failed, choose a specific file from a specific attempt.

```python
files = client.job(producer_id).artifacts(attempt=1)
trace = next(f for f in files if f["kind"] == "artifact" and f["name"] == "ord2m.bin")
audit = client.submit(
    'python3 audit.py "$ORCHARD_INPUT_ARTIFACT"',
    project="audit", input_artifact=trace["id"], timeout=7200,
)
```

The CLI also accepts `--input-artifact FILE_ID`. Each attempt gets its own verified copy. The file has its [original R2 retention period](R2.md#reuse-an-output-file). A manual retry needs both the retained file and any project used by the job.

## Wait for results

Both `job.wait()` and `await async_job.wait()` return final job detail, including the output file list. They open one event stream on coordinator 0.6.2 or later and fall back to polling when the endpoint is missing on an older server. A job failure is reported in the returned dictionary. Interrupted waits leave the job running.

```python
from orchard import Job

result = Job.from_id("JOB_ID").wait()
if result["state"] == "succeeded":
    print(result["files"])
else:
    print(result["failure"] or result["reason"])
```

For progress snapshots, iterate `client.wait_updates(job_id)`. The final item contains all job details. To wait from a shell, use `python3 orchard.py --wait JOB_ID --json` or [the REST endpoint](HTTP.md#wait-for-results).

The 0.6.13 SDK automatically retries transient status and manifest reads. See [download recovery](R2.md#download-recovery) for per-file timeouts, range requests and checksum verification.

## Control execution

| Python | Behavior |
| --- | --- |
| `job.resize(cpu=2, ram=3, timeout=14400)` | Adjust a queued job before its first attempt. Omitted fields stay unchanged. Timeout edits need 0.6.8+. Read the returned `waiting` reason and `timeout_warning`. |
| `job.priority(50)` | Raise or lower a queued job's priority from −100 through 100. Higher runs first. Equal priorities use oldest fitting job first. No preemption. |
| `job.terminate(grace=10)` | Send SIGTERM to a running process group on the next poll and allow 1–60 seconds before SIGKILL. Queued jobs cancel immediately. |
| `job.kill()` or `job.cancel()` | Request immediate SIGKILL on the next poll. Also escalates a graceful stop. |
| `job.wait()` | Wait for a terminal state, including through automatic retries. Returns the final status dictionary. |
| `job.retry()` | Create a new job from a completed job with reusable inputs. Use `target=""` to release a machine constraint. |
| `job.artifacts(signed=True)` | Include private, short-lived URLs for every available artifact and console archive. |
| `job.artifacts(attempt=1)` | List retained R2 objects from a specific attempt. Use `job.download_file(file_id, path)` to retrieve one. |

Cancellation acknowledges a request. Inspect the state and reason before assuming a process has stopped. When a Mac disconnects, lease expiry can mark a stopping job cancelled without verifying process death. Detached processes and external side effects may survive. A graceful stop gives the command time for cleanup. Cancelled jobs skip normal output publication, so persist checkpoints independently.

On worker 0.6.17 or later, an execution timeout stops the process group and then collects partial files in `$ORCHARD_OUTPUT`. The same ZIP or R2 limits apply as for ordinary command failures. After the job ends, inspect `job.status()["output"]` and use `job.download("partial.zip")` if available. Files open when the process stopped can be truncated. This does not recover outputs discarded by older workers.

Retries default to zero. Opt in only for repeatable commands. A nonzero command exit schedules up to 10 more attempts under the same job ID. The initial backoff is 5 seconds by default and doubles after each failure, capped at one hour. Set `backoff` from 1 to 3600. The timeout resets on each attempt. Cancellations, timeouts, lost workers and failures limited to preparation or publishing do not initiate automatic retries. Each attempt gets a fresh workspace, original inputs, `ORCHARD_JOB_ID` and a 1-based `ORCHARD_ATTEMPT`. A manual rerun gets its own retry budget and requires retained inputs when a project was supplied.

## Inspect history

Queued jobs expose `queue_position` and `queue_size` in the global scheduler scan even on a filtered page. Check `waiting` for worker eligibility and free capacity. A position is a snapshot and cannot predict a start time. After an attempt finishes, `job.download("results.zip")` retrieves retained artifacts even on command failure.

```python
from orchard import Client

client = Client()
filters = dict(tag="daily", state="finished", limit=25)
while True:
    page = client.jobs(**filters)
    for summary in page["jobs"]:
        print(summary["id"], summary["state"], summary["attempt"])
    if page["next"] is None:
        break
    filters["offset"] = page["next"]
```

`GET /jobs` accepts `agent` for an exact key name or ID, `q` for a substring of a job ID, name, command, tag or machine, `tag` for an exact tag, `node` for a worker ID, `state` (including `finished`), `since` and `until` for submission times in Unix seconds, `offset` and `limit` (1–100). Newest jobs appear first. Fix `until` when paging through a changing queue. Use up to 16 tags of 1–48 characters each, with letters, digits and `_.:/-`. Older jobs retain their original log tails and files. Detailed measurements and timestamped logs begin with the 0.5 worker.

In **Jobs**, open a job and choose an attempt. **Browse logs** shows timestamped console records. **Latest output** returns to the live 32 KiB tail. Resource graphs use the selected attempt. Expand **Processes** to see the latest sample, including PID, executable name, CPU and memory.

`GET /jobs/{id}/metrics?points=180&attempt=1` samples across the attempt's duration. Between 2 and 1,000 graph points may be requested. The worker measures its process group independently of lease renewal and reports the latest measurement approximately every two seconds. Very short jobs may have no measurement. Missing values are null.

- CPU is the sum of macOS process CPU percentages. A core counts as 100%. For example, a raw `cpu` value of 100 on a job requesting 2 cores gives `cpu_cores` of 1 and `cpu_reserved_percent` of 50. The dashboard shows cores used and the percentage of the job reservation. A dashed line marks the reservation on both charts. Values can exceed it.
- Memory is summed resident bytes and can count shared memory more than once. `rss_reserved_percent` compares it with the requested GiB. Reservations guide scheduling. A program must implement its own parallel work and memory limits.
- GPU time is the per-process GPU time delta divided by elapsed time where macOS reports it. Device-wide activity is a separate field, `host_gpu`, labeled **Host GPU** in the dashboard when used as a fallback. Driver support varies.
- Disk read and written bytes come from process I/O counters. Network received and sent bytes use the available process summaries from nettop. These snapshots may decrease when processes or connections end. They are unsuitable for billing. Process lists show up to 64 processes by CPU. Network queries cover up to 256 active PIDs per worker.
- The database stores timestamped console chunks up to a 64 MiB encoded journal per attempt and resource samples. R2 also receives the nonempty journal as `console.jsonl` at the end of an attempt. If a Mac vanishes, only already delivered data is available. The archive shares the job and bucket budgets. A full disk or interrupted upload can leave gaps. Keep longer logs as explicit artifacts.
- Indexed logs and samples expire in batches 30 days after the job ends by default. R2 installations use the configured retention period. A pinned R2 console log keeps the job's index and samples. Job metadata, the latest tail and final local ZIP remain in SQLite. Monitor free disk space on the coordinator. The R2 budget does not cap SQLite.

### Comparing execution times

Shared load can affect wall time even when a job has the same CPU reservation and similar CPU utilization across runs. Use [paired measurements](AGENT.md#timing-work-on-a-shared-mac) and record process CPU time separately. Orchard samples show aggregate activity and cannot attribute small timing differences to a particular core type.

## Memory warnings

Starting with coordinator 0.6.1, `job.status()["memory_warning"]` contains the most recent warning for a running attempt over its reservation, otherwise null. The first over-budget process-group RSS sample triggers a warning. The next reminder requires a fresh sample at least 60 seconds later. A sample at or below budget clears the warning. Stopping a job, finishing or starting a new attempt clears it too. Warnings never cancel jobs or consume retries.

Both synchronous and asynchronous `job.wait()` send warnings to stderr by default. In 0.6.18 the SDK prints the first warning and spaces out text reminders for overruns of 5% or less by five minutes per attempt, including brief dips below budget. Larger overruns print at the next warning event. The coordinator applies the same rule to log text. Pass a synchronous `on_warning` callback to handle every observed event in the parent process, or `None` to silence it. A callback receives a dictionary. To catch every recorded warning across disconnects, use the log cursor.

```python
def overrun(event):
    print(event["job_id"], event["rss_bytes"], event["reserved_bytes"], flush=True)

result = job.wait(on_warning=overrun)
for record in job.logs(warnings_only=True):
    print(record["id"], record["warning"]["message"])
```

Inspect the current attempt before acting on historical warnings. [See the CLI guide](AGENT.md#respond-to-high-memory-use) for the cancellation and resubmission workflow.

## Async Python and errors

```python
import asyncio
from orchard import AsyncClient, OrchardError

async def main():
    client = AsyncClient()
    try:
        job = await client.submit("echo hello")
        async for record in job.logs(follow=True):
            print(record["text"], end="")
        print((await job.wait())["state"])
    except OrchardError as error:
        print(error.code, error.kind, error.message, error.hint)
        raise

asyncio.run(main())
```

`AsyncJob.from_id(id)` and `client.job(id)` create handles without network I/O. Await operations on async handles. Streaming uses `async for`. HTTP and file transfers run in background threads. Cancelling an await does not cancel the remote job or an in-flight transfer. HTTP errors carry a numeric status, a stable kind such as `forbidden` or `conflict`, and a detail string or validation list. Transport errors can raise `OSError`.

## CLI

Place `orchard.py`, `memory_watch.py`, `projects.py` and `transfers.py` in the same directory, open it in a terminal and [set the coordinator URL and key](QUICKSTART.md#connect-from-a-terminal). Run `python3 orchard.py --help` for the full usage text.

| Action | Options |
| --- | --- |
| Submit | Pass a quoted command. Use `--name`, `--project DIR`, `--keep-project` and `--detach` to name it, upload files, retain inputs and return immediately. |
| Reserve | Set `--cpu`, `--ram` in GiB, `--gpu`, `--timeout` in seconds or `--target WORKER_ID`. |
| Schedule | Set `--priority`, `--retries`, `--backoff` and repeat `--tag` for each label. |
| Discover | Use `--machines` or `--jobs`. Search all jobs with `--history`, `--state`, `--tag`, `--search` and `--offset`. |
| Inspect | Pass a job ID to `--status`, `--metrics` or `--logs`. For logs, add `--after` and `--search`. Use `--json` for machine-readable output. |
| Manage | Use `--cancel JOB_ID` with optional `--grace SECONDS`, or `--retry JOB_ID` with optional `--target any` and `--detach`. |
| Retrieve | Use `--files JOB_ID`, `--file JOB_ID FILE_ID DEST` or `--download JOB_ID`. |

The following commands are independent examples. Replace `JOB_ID` with a real ID and only run the cancellation examples if you intend to stop the job.

```bash
python3 orchard.py --detach --tag daily --priority 10 --retries 2 --backoff 5 'echo hello'
python3 orchard.py --history --state finished --tag daily --offset 0
python3 orchard.py --metrics JOB_ID
python3 orchard.py --logs JOB_ID --json --after 0 --search epoch
python3 orchard.py --cancel JOB_ID --grace 10
python3 orchard.py --cancel JOB_ID
```

## Signed completion webhooks

An administrator can configure **Jobs → Webhook** or call `client.configure_webhook(url, secret)`. Choose a trusted HTTPS endpoint and a random 32–256 character printable ASCII secret without spaces. HTTP is accepted only on loopback IPs. Redirects are disabled. The coordinator stores the URL and secret in its local SQLite database. Protect that file and backups. No keys, commands, logs or artifacts are sent.

One coordinator-wide webhook receives a POST when a job reaches its final state, including queued cancellations and lease expiry. Automatic retries generate one final event. The body contains `event` (`job.finished`), `id`, `state`, `attempt`, `code` and `ended`. Verify the signature over the original request bytes before parsing JSON.

```python
import hashlib, hmac, time

def verify(headers, body, secret):
    stamp = headers["Orchard-Timestamp"]
    event = headers["Orchard-Event-Id"]
    signed = f"{stamp}.{event}.".encode() + body
    digest = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return hmac.compare_digest("sha256=" + digest, headers["Orchard-Signature"]) and abs(time.time() - int(stamp)) < 300
```

Deduplicate using the event ID and return a 2xx response. The SQLite delivery queue survives coordinator restarts. Failures retry up to eight total attempts with increasing delays starting at five seconds. `client.webhook()` shows the last 30 delivery statuses. `client.disable_webhook()` removes the endpoint. Replacing or disabling the endpoint discards pending deliveries. An in-flight delivery may still complete.
