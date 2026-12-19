# REST API

## Versions and maintenance

GET /fleet returns coordinator_version, release (latest stable version, digest and check time if known), draining and pending_uploads. Worker entries include the last worker_version, managed_updates support and update state. Older workers can report an empty version. Poll clients must wait for worker_versions before sending those fields.

- On 0.6.29+, an admin can send `POST /releases/check` with `{}` to check GitHub immediately. This returns the same metadata as `GET /fleet` → `release` and never installs or pauses work. Concurrent checks share a request. If `checking` is true, read Fleet again for the result. A failed check returns `unavailable: true`, a safe `problem` and `failed_at`. Any prior version and `checked` timestamp refer to the last success. Updates stay disabled until discovery succeeds.
- On a managed Mac, `coordinator_update` reports `idle`, `downloading`, `draining`, `installing` or `failed`, with a target version or problem when applicable. A null value means manual upgrades. The coordinator ZIP has its own `release.coordinator_digest`.
- On a 0.6.27+ managed coordinator, admins can send `POST /coordinator/update` with `{"version":"X.Y.Z"}`, using the newer `release.version`. The optional `mode` is `live` by default or `idle` to wait for every job and upload. Older coordinators only accept the version and always wait for idle. HTTP 202 starts verification. The update request is in memory and a manual restart clears it.
- Once verified, dispatch pauses. In `draining`, `coordinator_update.handoff` counts `protected` jobs and `resumable_uploads`. Live mode waits only for `legacy` jobs without recovery or a known storage assignment, `preparing` jobs with older input handling, `stopping` jobs, other pending `uploads` including new project sources, and `transfers` registering or finalizing an upload. A transfer can also have a pending upload. Counts can overlap. At cutover the coordinator rechecks readiness under the SQLite writer lock before sealing writes.
- During restart, HTTP 503 or a disconnected wait stream means reconnect by job ID. A planned wait interruption uses error code `coordinator_restarting`. Check history before repeating a submission. After reconnect, verify `coordinator_version` and the original attempt numbers.
- Admins can send `DELETE /coordinator/update` to cancel during download or drain, or dismiss a failure. HTTP 409 indicates an unsupported installation, unavailable target or incompatible update state. Cancel before resuming dispatch.
- POST /workers/{uid}/update with `{"version":"0.6.29"}` pins the latest stable engine if newer than this worker. Only admins may queue updates. No URLs or executables are accepted. The worker must verify the release and report the running version before dispatch resumes. States are queued, draining, installing, current and failed.
- DELETE /workers/{uid}/update cancels a queued or draining update or clears a failure. It returns 409 once installation has begun.
- POST /maintenance with `{"drain":true}` stops new leases across the fleet. Running work continues. Send `{"drain":false}` to resume. This admin setting clears when the coordinator restarts.
- POST /workers/{uid}/dispatch with `{"paused":true}` spins down one worker. Send `{"paused":false}` to resume. This admin setting persists across restarts. Active jobs and uploads continue. Targeted jobs wait in the queue. A local pause, update or fleet drain can still prevent dispatch.
- Both fleet views report per-worker `dispatch_paused`, `running_jobs`, `stopping_jobs` and `awaiting_jobs`. The three counts are disjoint. Running includes setup and output delivery. An online worker with all three counts at zero has no outstanding attempts.

## Lightweight dashboard reads

In 0.6.22, `GET /fleet?compact=true` returns the same workers and counters with only `id` and `state` for each job. Omit the flag for full summaries. Fetch the visible page from `GET /jobs`. For a running job, request detail and metrics independently so console updates can continue during chart loading.

Start with `GET /jobs/{uid}/metrics?attempt=1`, then supply `after_elapsed` with the last sample’s elapsed seconds. The response contains up to `points` strictly newer samples in increasing elapsed order. Start over when the attempt changes. Omit the cursor to refresh the sampled history. A busy database can return 503 with code `database_busy`. Check history before repeating any submission.

## Project transfers and heartbeats

Starting with 0.6.21, workers send a paused first `POST /poll` to negotiate capabilities. When the coordinator advertises `deferred_bundles: true`, include that flag on subsequent polls. An inline assignment then contains `deferred_bundle: true` and an empty `bundle`. Register the lease immediately and keep polling with the active job while a separate task downloads its project.

When a 0.6.22 coordinator advertises `compact_heartbeats: true`, a worker can omit an unchanged `log` after the coordinator acknowledges it. Send a full tail after a poll failure and always include the final log. If polling stalls for eight seconds, a separate worker thread can send `POST /renew` with `{"active":{"JOB_ID":"LEASE"}}` using the same worker credential. It only extends matching live leases. The response lists `keep` IDs and `terminate` grace periods. It cannot assign new work or resurrect expired leases.

The assigned worker sends `POST /jobs/{uid}/bundle` with its worker credential and a JSON body containing the current `lease`. The response contains the original archive bytes. Verify `Content-Length` and `X-Orchard-SHA256` before unpacking. An expired, cancelled, finished or mismatched lease returns HTTP 409. R2 sources continue to use the existing download flow.

Starting in 0.6.24, a coordinator advertises `hold_lease: true` during negotiation. A compatible worker echoes the flag on subsequent polls. Only assignments returned with `job.hold_lease: true` keep their reservation across a prolonged outage. The worker must continue reporting the attempt, including during uploads and completion retries. The execution timeout still applies. Earlier assignments retain the 60-second worker watchdog and 90-second lease.

After 90 seconds without renewal a held job stays running with `awaiting_worker: true`. The same worker and lease can renew, poll or finish. A full poll from that worker omitting the overdue attempt marks it lost with `worker_attempt_missing`. A partial renewal cannot release it. A cancelled, finished or superseded attempt cannot be revived. Use a dedicated key per worker. Do not launch a second worker with the same key.

A 0.6.27 worker echoes `recover_inputs: true` on subsequent polls only after both that flag and `hold_lease` are advertised. It waits for a fresh lease handshake after a transient input transfer error, within the original timeout. Workers without this capability can still carry executing jobs through an update once the coordinator has observed a process sample or output registration. The worker refreshes upload signatures and resumes using the same attempt and object ID.

## Worker trust and job sensitivity

On 0.6.28+, an administrator can [change a submitting key’s role](ACCESS.md#change-a-key-role) in the dashboard. `GET /fleet` returns the current `role` and unchanged `key_id`. Historical `agent.role` reflects submission time. A client that loses permission to control another key’s job receives HTTP 403.

On 0.6.19+, `GET /fleet` reports `worker_trust: true`, the caller's `allow_untrusted` and a boolean `untrusted` per worker. Verify support before enrollment. Admins issue a dedicated key with `POST /keys` and `{"role":"worker","name":"external","untrusted":true}`. This property is permanent. Existing worker keys remain trusted. For agent and submit keys only, `allow_untrusted` defaults to false. Admins can change this via `POST /keys/{uid}/untrusted-access` with `{"allow_untrusted":true}` or false. Revoking permission prevents future leases and leaves active attempts alone.

`POST /jobs` accepts a strict JSON boolean `sensitive` (default true). Python supports `client.run("true", sensitive=True)`. Only a native job with `sensitive:false`, an explicit untrusted worker ID in `target` and an authorized key can run on that host. Untargeted jobs always use trusted workers. Retries inherit sensitivity and recheck route permissions. Job details, history and wait results include `sensitive` and `untrusted`. Earlier records default to sensitive.

A 422 `trusted_worker_required` means the job needs a trusted target. A 403 `untrusted_access_denied` requires a different target or an administrator's permission. A 403 `untrusted_retry_denied` requires the owner or administrator. Artifact conflicts return 422 `sensitive_artifact` or `untrusted_artifact`. Read the returned hint before resubmitting.

Send JSON to the coordinator with an `Authorization: Bearer <key>` header. Response timestamps are Unix seconds. Check [key permissions](ACCESS.md#choose-a-key) and [set your environment variables](QUICKSTART.md#connect-from-a-terminal) first.

## Fleet availability

Coordinator 0.6.18 supports `POST /workers/{uid}/gpu-reserve` with an admin key and a JSON body such as `{"cpu":6,"ram":24}`. Use the worker ID from `GET /fleet`. Both fields are required integers between zero and the last advertised CPU and host GiB totals. Success returns the saved values. Two zeros clear the reserve even if GPU support is disabled. Unknown workers return 404, a positive reserve without an advertised GPU returns 409, and invalid amounts return 422.

Each worker reports the configured `gpu_reserve` and remaining `gpu_hold`, each with `cpu` and `ram`. For CPU-only placement subtract both `used` and `gpu_hold` from each total, flooring at zero. For GPU jobs subtract only `used` and check the GPU slot. Older coordinators omit these fields. [Scheduling example](COORDINATOR.md#reserve-capacity-for-gpu-jobs).

Starting in 0.6.15, the coordinator advertises `worker_platform` in poll responses. Compatible workers then send `platform` and `arch`, such as `linux` and `x86_64`. Read them on worker entries in `GET /fleet`. Missing or empty values mean unknown. Set `target` to the worker ID if the command requires a particular OS or architecture.

On 0.6.11, worker records in `GET /fleet` include `availability`, a human-readable `availability_reason` and `seen` (last heartbeat in Unix seconds, or zero). Use the following states to interpret scheduling delays.

| Availability | Meaning |
| --- | --- |
| `pending` | Registered, awaiting the first heartbeat |
| `online` | Connected and accepting compatible work within capacity |
| `paused` | Connected, with new assignments paused |
| `draining` | Connected and finishing jobs and uploads before a planned disconnect |
| `disconnected` | Worker explicitly confirmed the end of a drain |
| `offline` | At least 20 seconds without a heartbeat and no confirmed disconnect |

`online` remains true during pause and drain. Workers send the optional `drain` field on `POST /poll` only after a response advertises `drain_status: true`. A final paused poll with `drain: "disconnected"` marks the worker disconnected immediately. The next ordinary poll restores its connected state. If a worker cannot send that last poll, the heartbeat can expire. The coordinator cannot infer the cause or promise a reconnect time. Older workers can still pause and time out.

`GET /fleet` reads the coordinator’s database. A worker can be offline or awaiting its first poll and still appear in a successful snapshot. An empty fleet is also valid. If the request returns HTTP 500, 502, 503 or 504, check the coordinator and any proxy in front of it. Compare the dashboard on the coordinator’s own machine with the remote address. If only the remote address fails, check that the proxy points to the running server and port.

The 0.6.23 Python client retries the full or compact fleet read twice after HTTP 500, 502, 503 or 504, connection failures, timeouts or incomplete reads. Delays are 0.5 and 1.5 seconds. Use `client.fleet(compact=True)` for worker discovery. The 0.6.22 dashboard uses delays of 0.35 and 0.9 seconds. A response with `Retry-After` ends these immediate retries. For custom clients, respect that header. Avoid replaying `POST /jobs` or `POST /poll` after a gateway error. The first request may already have created or leased a job. Check job history before submitting again.

## Submit a job

```bash
curl -sS "http://127.0.0.1:8787/jobs" \
  -H "Authorization: Bearer $ORCHARD_KEY" \
  -H "Content-Type: application/json" \
  -d '{"command":"echo hello","cpu":1,"ram":2,"tags":["demo"],"priority":5}'
```

Use `bundle` for a base64 ZIP or tar.gz, or `source` for a completed R2 upload. The coordinator validates it before returning an ID. Add `required` (relative file paths), `tools` (program names) and `requirements` (a relative pip file) as needed. The server stamps `agent` from the authenticated key. Filter with `GET /jobs?agent=NAME_OR_ID`.

Before reading or encoding the archive, compare its size in bytes with `GET /storage`. Since 0.6.7, `inline_archive_limit` is 12 MiB before base64 encoding and `inline_expanded_limit` is 128 MiB after extraction. Use those limits as defaults on older coordinators. When `backend` is `r2`, prefer multipart [source uploads](R2.md) up to `file_limit` and send only the ID in `source`. The [agent CLI](AGENT.md#submit-a-large-archive) does this automatically. A POST body above 19,000,000 bytes can trigger HTTP 413 while the client is still sending, which some clients report as a broken pipe.

Starting with 0.6.5, send `"restricted": true` to require an [offline CPU worker](ACCESS.md#restricted-offline-workers). Inspect worker entries in `GET /fleet` for `restricted`. Missing or false means native. Combining restricted mode with GPU or a prebuilt environment returns HTTP 422. A mode mismatch leaves the job queued with a `waiting` reason. Retries retain the requested mode. A restricted job can report `restricted_access` for permission errors and `requirements_failed` for an unsuccessful offline install.

In 0.6.4, inspect worker entries in `GET /fleet` under `keys` for `environments` and `datasets`. Set optional `environment` and `dataset` on `POST /jobs` to exact names from the same worker. Names are case-sensitive. Paths and combining `environment` with `requirements` return 422. A valid but unavailable name leaves the job queued with a `waiting` explanation. The worker sets `VIRTUAL_ENV` and PATH for the selected Python environment and exposes read-only data at `$ORCHARD_DATASET`. See [worker setup](ACCESS.md#read-only-worker-resources).

Starting with 0.6.3, R2 checks archive integrity at `POST /uploads/{oid}/complete`. A malformed source upload returns HTTP 400. The command starts at the extracted project root. Write collected files to `$ORCHARD_OUTPUT` and request `GET /jobs/{uid}/files?signed=true` to get all download links in one call.

Invalid requests return `error.code`, `error.phase`, `error.message`, `error.hint`, `error.status` and an optional `error.field`. For example, a corrupt ZIP returns HTTP 422 with `invalid_archive`. Fix the project and resubmit. No job is queued.

## Reuse inputs and adjust reservations

If `GET /storage` advertises `source_digest_lookup: true`, optionally include `reuse_sha256` in `POST /sources`. Supply the lowercase SHA-256 of the exact archive bytes with the usual size, name and kind. A response with `reused: true` returns an existing validated ID for the same key and size. Use that ID immediately as `source`. Otherwise proceed with multipart upload and completion. The lookup digest is separate from the completion checksum.

For parallel jobs, stage one archive before submitting the batch. With both storage capabilities enabled, send `kind`, `name`, `size`, `reuse_hours` (for example 24) and `reuse_sha256` together. A digest hit returns an ID without a multipart session. On a miss, finish the upload and then pass its ID as `source` in each `POST /jobs` with the same bearer key. Two simultaneous uploads can both miss because only completed, validated sources qualify.

In 0.6.14 a rejected source reference returns HTTP 409 with `error.code=source_unavailable`, `error.field=body.source` and recovery steps. Unknown IDs, expired sources and IDs belonging to other keys give the same response. No job was queued by that request. Check `GET /sources` with the original key, including subsequent pages. Reuse an available ID or stage again with a reuse window. Reusing a validated source checks required files and current size limits without waiting for an archive validator.

On 0.6.9+, queued job details, history, fleet and streaming wait updates expose `queue_position` (one-based) and `queue_size` across the whole fleet, independent of filters. Both follow the scheduler’s priority and submission order before worker matching. Jobs in retry backoff are excluded from the count and have no position. Workers skip jobs that cannot run on that worker. Use `waiting` to interpret capacity constraints.

Check `GET /storage` for `source_reuse: true`. On R2, send optional `reuse_hours` on `POST /sources` for availability across successful and cancelled jobs. Select a completed ID with `GET /sources` and submit `source` with the same key. [Reuse rules and limits](R2.md#reuse-a-source).

Queued jobs expose `waiting` on status, history and fleet views. It reports the requested reservation and currently free capacity on a matching worker when other jobs hold resources. Before the first attempt, send `POST /jobs/{uid}/resources` with any subset of `{"ram":3,"cpu":2,"timeout":14400}`. The response includes the ID, revised reservations, timeout and queue reason. A job that has already started returns 409. An agent can only change its own jobs.

An execution timeout on worker 0.6.17+ leaves the job failed with `failure.code=timeout`. The worker stops the command before collecting partial output. Collection may extend wall time past the deadline. After completion, read `files` for R2 or use `GET /jobs/{uid}/output` if `inline` is true. Validate downloaded content before using it. Explicit cancellation and lease loss can prevent collection. A wait request timeout leaves the command running.

Orchard 0.6.8 adds queued timeout edits and an optional `timeout_warning` string on submission and job detail. For jobs with uploaded inputs, the warning appears if you omit `timeout` or specify at most 300 seconds for more than 12 MiB of expanded files. Set an explicit timeout of 1–604800 seconds per attempt. The default is 3600. Download and setup count against the limit. Queue time does not. Editing the timeout recalculates the warning. CPU or RAM edits preserve it. Inside a job, `ORCHARD_CPU` is the reserved core count and `ORCHARD_RAM_GIB` and `ORCHARD_RAM` give reserved GiB on 0.6.8+ workers.

## Use an R2 result as input

With Orchard 0.6.12, look for `artifact_inputs: true` in `GET /storage` and on an eligible worker in `GET /fleet`. Find the `id` of a `kind: artifact` entry from `GET /jobs/{uid}/files?attempt=1` or omit the query for the latest attempt. Add `"input_artifact": "FILE_ID"` to `POST /jobs`. The field accepts one 32-character lowercase hexadecimal ID alongside optional `source` or `bundle`. The command gets the path in `$ORCHARD_INPUT_ARTIFACT`.

The producing job must have succeeded or failed under the same submitting key. A missing, expired, oversized or unverified file, a log, an upload or a different key results in HTTP 422 before queuing. Manual retries recheck eligibility. Status includes `artifact_info` with producer job, attempt, name, size and SHA-256. On completion, `artifact_available` describes current reuse eligibility and `project_retained` describes archive retention separately. Check `replayable` for the combined result.

Workers advertise `artifact_inputs` only after a poll reply offers it. The assigned worker posts its active lease to `/jobs/{uid}/input-artifact` to obtain a short-lived download URL for the reserved file. The route accepts no file ID. A transfer or checksum failure stops the attempt before the command starts with `artifact_input_failed`.

## Wait for results

After submitting, keep the returned ID. Any key with job read access can wait. One authenticated request stays open through queueing, execution, automatic retries and output publication.

```bash
curl -sS --fail-with-body -H "Authorization: Bearer $ORCHARD_KEY" \
  "$ORCHARD_URL/jobs/$JOB_ID/wait"
```

HTTP 200 returns the same job detail as `GET /jobs/{uid}`, including `state`, `code`, `attempts`, `failure`, the final log tail, `output` and `files`. Check `state` for succeeded, failed, cancelled or lost. HTTP 200 means the wait finished. Artifact bytes are downloaded separately. Completed jobs return immediately.

For `inline: true`, `GET /jobs/{uid}/output` returns a ZIP. For R2, use `GET /jobs/{uid}/files?signed=true` even after a failed command. The inline route returns HTTP 404 with `error.code` set to `r2_output` if R2 artifacts are available or `no_output` when nothing is available for the current attempt. Use [the agent output command](AGENT.md#download-output-after-a-job) for one ZIP with either backend.

Omit `timeout` to wait until completion. An optional `?timeout=30` bounds the wait in seconds (0–604800). HTTP 202 returns the current detail with `ended: null` when time runs out. Disconnecting or timing out leaves the job alone. Reattach with the same ID. A manual retry creates a different ID.

For long jobs behind proxies, request server-sent events. A comment keeps idle streams active about every 10 seconds.

```bash
curl -NsS -H "Authorization: Bearer $ORCHARD_KEY" \
  "$ORCHARD_URL/jobs/$JOB_ID/wait?stream=true"
```

Each `job.update` carries a JSON snapshot with state, attempt, queue reason, log tail and any active RAM warning. Use `memory_warning.id` to deduplicate. Updates can coalesce. For a complete log history use the log cursor. The last event is `job.finished` with full detail, `wait.timeout` with current detail, or `error` with the usual error envelope if access is revoked midstream. An interrupted connection without a final event is safe to reattach.

The Python client normally retries a dropped wait three times after 0.5, 1.5 and 3 seconds. Once the 0.6.24 client receives a running update with `hold_lease: true`, it keeps retrying the same wait every 10 seconds after those delays. Authentication failures and responses with `Retry-After` return directly to the caller. Reconnecting can repeat the current snapshot.

### Recover from an interrupted result read

The 0.6.22 Python SDK retries `status`, `metrics`, `log_page` and `artifacts` after connection failures, read timeouts, incomplete HTTP reads and HTTP 500, 502, 503 or 504. Wait streams also retry HTTP 500. It waits 0.5, 1.5 and 3 seconds before retrying the same GET. An HTTP response with `Retry-After` ends immediate retries. The wait stream has its own retry budget. A failed result read does not justify resubmitting a job. If a submission response is lost, check job history before issuing another POST.

For an interrupted R2 transfer, request a fresh URL for the same file ID. Resume from the number of bytes already saved and check the returned byte range, total size and SHA-256. See [R2 download recovery](R2.md#download-recovery).

## Inspect a job

Replace `JOB_ID` with the returned `id`. The first request returns state, attempts, output availability and the latest log tail. The second reads timestamped records.

```bash
export JOB_ID="JOB_ID"
curl -sS "$ORCHARD_URL/jobs/$JOB_ID" -H "Authorization: Bearer $ORCHARD_KEY"
curl -sS "$ORCHARD_URL/jobs/$JOB_ID/logs?after=0" -H "Authorization: Bearer $ORCHARD_KEY"
```

Use `records[].text` to read indexed console output. Unfiltered pages also include `chunks` as an array of plain strings. On a running job, `live_tail` contains the latest nonempty heartbeat snapshot. When you omit `after` and the index is empty or a shorter prefix of the first attempt, `tail_only: true` indicates that `chunks` contains a snapshot. Replace this text in place. Only indexed `records` advance `next`. Pass `after=0` to start indexed replay and `records_only=true` to omit the extra text array.

Job detail and lists expose `memory_warning` while a running attempt exceeds its RAM reservation. The object contains a stable event ID, job ID, attempt, sample time, RSS and reserved bytes, ratio and suggested action. It is a snapshot at warning time. For the latest sample, request `GET /jobs/{uid}/metrics?points=2`. Read `GET /jobs/{uid}/logs?warnings_only=true&after=0` to replay typed events in `records[].warning`. Resume with the numeric log cursor `next`. A log record is historical and may refer to a previous attempt. [How to respond](AGENT.md#respond-to-high-memory-use).

In 0.6.18, repeated warnings up to 5% over budget have empty `text` for five minutes after the last printed warning in the attempt. These records still carry `warning` and advance the cursor. Read `next` and `done` even when `chunks` is empty. Use `warnings_only=true` without a text query for complete event history.

Check `failure` and `attempts[].failure` for the phase, code, message and correction. Failed or lost jobs with temporary inputs expose a Unix deadline in `inputs_until`. The original key or admin can request `GET /jobs/{uid}/inputs` to fetch the inline bundle or a temporary R2 URL. [See the troubleshooting guide](AGENT.md#diagnose-a-failure).

Use the returned `next` as the next `after` value. Read until `done` is true. For examples of cancellation, retries and priority changes, see [Control execution](JOBS.md#control-execution). For file transfers, see the [R2 API](R2.md#api-overview).

## Endpoints

Select an operation to inspect parameters, request bodies and responses. Job updates from workers require the assigned lease. Use the OpenAPI schema to generate a client.

### Key rotation

Admin-only `DELETE /keys/{id}` cancels queued submissions by that key and prevents automatic retries. Active attempts may finish. Add `?cancel_active=true` to request immediate cancellation as well. Both return `{"ok":true}`. Manual reruns require a current authorized caller and eligible inputs. Removing untrusted dispatch permission alone leaves the queue intact.

### Lease deadlines and telemetry (0.6.26)

Both heartbeat routes accept at most 1,024 active entries. Cancellation requests termination on every heartbeat. Grace zero requests an immediate kill. The coordinator closes an unconfirmed stopping lease after at most the requested grace plus 30 seconds for delivery and reporting. Repeated requests can only shorten this window. Late writes return 409, revoked credentials return 401. The cancelled state releases capacity and does not prove that a remote process stopped.

Untrusted attempts, even with recovery enabled, end as lost after their timeout plus 30 minutes for final transfers. Trusted running attempts retain negotiated outage recovery. Only a full inventory can reconcile missing attempts. The coordinator clock controls deadlines and sample admission. Worker elapsed time remains the metrics cursor.

Metrics accept one sample per second with a burst of two. Retained samples and generated warning records share a 32 MiB budget per attempt and 512 MiB per worker, charged as UTF-8 payload plus 256 bytes per row. Below 256 MiB free on the database volume, optional history is skipped. GET /jobs/{id}/metrics includes truncated=true when points or alerts were omitted. Live RAM warning state and ordinary console offsets continue independently.

### Project admission

Project inputs are checked by archive content regardless of the extension. A blocked member returns `sensitive_project_path` with a relative path and remediation. Inline submissions and replay return 422. R2 multipart completion returns 400 after transfer and schedules deletion. Cached manifests are checked again. Old sources without complete manifests need full validation before admission and cannot satisfy a digest-only lookup. Browser and direct API clients should review inputs before upload. The coordinator cannot recall bytes already transferred.

### Result delivery

The lease fixes the result backend for one attempt. For R2, upload files through the signed multipart endpoints and omit `result` or send null to `POST /finish/{uid}`. For local storage, omit it or send a strict base64 ZIP (12 MiB compressed, 128 MiB expanded, 5,000 entries). Partial results from failed and timed-out jobs are accepted. Result files need safe paths and valid ZIP entries. Project credential exclusions do not apply to outputs.

A rejected inline payload leaves the lease available for a corrected completion. HTTP 422 means the backend or format was wrong, 413 means a size or budget limit was exceeded, and 409 means the lease is no longer active. On 413 or 422 a worker can retry completion without the payload. A malformed historical ZIP returns 422 on download. GET /storage includes local_result_bytes, local_result_budget_bytes and local_result_days even when R2 is active.
