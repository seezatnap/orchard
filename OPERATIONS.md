# Orchard 0.6.29

A small, self-hosted job queue for macOS and Linux workers you control. Submit a directory and a Bash command via Python, CLI, JSON API or browser. Each native worker runs the command directly on the host, so Swift, Metal, MLX, PyTorch MPS, C++ and native CPU tooling can use the hardware. Install dependencies on each eligible machine or bootstrap them in your command. There is no container image builder.

Orchard 0.6.19 adds [untrusted workers](ACCESS.md#untrusted-workers). Every job defaults to sensitive. An untrusted host can receive only an explicitly targeted non-sensitive job from an authorized key. Upgrade the coordinator before enrolling an external machine.

**Trust boundary** — Anyone with an agent key, submission key, admin key or control of the coordinator can execute arbitrary code as the worker account, including accessing that user's files and network. Use dedicated non-admin worker accounts with no sensitive data and keep the coordinator, admin key and personal accounts separate. Do not accept untrusted workloads. A fresh temporary folder, minimal environment and Keychain storage do not provide isolation.

For trusted offline CPU jobs, 0.6.5 offers [Restricted offline workers](ACCESS.md#restricted-offline-workers). The experimental sandbox restricts access to files and the network. Jobs still run under the worker’s account. Use a dedicated account for separation from your personal login.

In 0.6.18 admins can [reserve CPU and host memory for GPU jobs](COORDINATOR.md#reserve-capacity-for-gpu-jobs) on individual workers. The coordinator and CLI also space out [minor RAM warnings](JOBS.md#memory-warnings) in text logs while preserving structured events.

## Reconnecting to the fleet

When you reload with a remembered key, Orchard shows **Connecting to your fleet** while verifying access. A temporary outage keeps the saved key and retries automatically. **Retry now** starts another check and **Use another key** clears the saved login. A rejected key returns you to sign-in.

Open a job to see its last table summary immediately. Its console, attempt data and charts refresh separately from fleet history. If a read fails, check the refresh message and use **Retry details** to fetch the same job. A failed read says nothing about whether the command finished. Check the job state before resubmitting.

With coordinator and worker 0.6.24 or newer, new attempts negotiate [lease recovery](HTTP.md#project-transfers-and-heartbeats). Check for `hold_lease: true` in the job detail. If the coordinator goes offline, the worker keeps computing within the original timeout. It keeps unsent results locally while waiting to reconnect. Restore the same coordinator database, address and keys. Leave the worker running. A worker restart, host loss or explicit stop can discard unsent files.

After 90 seconds without renewal, the dashboard shows **Waiting for worker to reconnect**. The coordinator keeps the reservation and waits for that worker. A returning worker that no longer has the attempt reports this through its full inventory. Orchard marks the job lost. If the machine is permanently gone, cancel the outstanding job or revoke the key. Check for side effects before resubmitting. A disconnected worker cannot receive a stop request until it reconnects and may run until the job timeout.

## Agent access

For [large projects](AGENT.md#submit-a-large-archive), use `orchard-agent.pyz submit --bundle-file experiment.zip 'bash run.sh'`. The agent uses multipart transfer on R2. Add `--cpp src/main.cpp --syntax-check` to check C++ in a clean extract before uploading.

[Download and use the agent CLI](AGENT.md) to package ZIP or tar.gz projects, collect C++ headers, install Python requirements and diagnose failures. Workers can offer [read-only Python environments and datasets](ACCESS.md#read-only-worker-resources) for reuse across trusted jobs. Assign a separate Agent key to each trusted agent. [Watch memory overruns](AGENT.md#respond-to-high-memory-use) from a parent process or the dashboard.

Use [an R2 result as input](AGENT.md#reuse-a-result-in-another-job) with `--input-artifact FILE_ID`. The worker verifies a fresh copy for every attempt so follow-up jobs can reuse generated data without regenerating it.

## Job management

[Use the SDK, CLI and job API](JOBS.md) to search history, graph resource usage, follow timestamped logs, set priorities, schedule retries, stop jobs and configure signed completion notifications. Open **Docs** or visit `/docs` for [first steps](QUICKSTART.md), [workers and access keys](ACCESS.md), the [API reference](HTTP.md) and the full guides. **Save offline** downloads a self-contained copy.

## Mac coordinator

Open **Orchard Coordinator.app** to configure and run the dashboard directly on a Mac. Choose a port, set up local or HTTPS access, save the admin key and optional R2 credentials in Keychain, then click **Start Server** and **Open Dashboard**. The default address is `http://127.0.0.1:8787`. The packaged app includes its own runtime. The worker remains a separate app.

See the [Mac coordinator guide](COORDINATOR.md) for setup, moving an existing database and building the app. The terminal and Docker instructions below are alternative ways to host the coordinator.

## Cloudflare R2

[Connect a private bucket and verify it](R2.md) to upload projects, logs and individual artifacts directly to R2. Search the **Files** tab, pin important results or download selected files. The defaults are 100 GB per file, 250 GB per job, a 1 TB storage budget and 30 days of retention. Without R2 credentials, Orchard uses local ZIP storage.

## Upgrade from an earlier release

For a managed Mac coordinator on 0.6.27 or later, [Update in the dashboard](COORDINATOR.md#update-the-coordinator) preserves protected jobs. Existing 0.6.24 and newer workers can stay connected. Update their engines individually to 0.6.27 for input download recovery. The 0.6.25 and 0.6.26 dashboard updater requires an idle fleet. If currently on 0.6.26, you can instead use the [one-time live upgrade](#one-time-live-upgrade-from-0626). From 0.6.25 or earlier, finish jobs and uploads first because those leases lack a recorded result backend.

Use the [release page](https://github.com/seezatnap/orchard/releases) and a reviewed copy of upgrade.py from the source checkout. Run only the command for this machine. Replace 0.6.29 with the desired release. Omit --apply to download only. The updater checks each asset against GitHub's reported SHA-256. Use --sha256 with a separately trusted digest to pin a specific build.

You can stage Mac updates with --apply during an active run. The updater waits for you to quit the app and never terminates it. Keep the terminal open. For a rolling worker upgrade, drain one worker at a time while the others take new jobs. A job pinned to a draining worker waits for that worker to return.

For the first upgrade to 0.6.24, plan an idle cutover. Older assignments still use the 60-second watchdog and 90-second lease. A cold launch, storage check or Keychain prompt can exceed that window. After upgrading both sides, check `hold_lease` on each running attempt before relying on recovery. Jobs still fetching inputs can fail during an outage. Preserve the database and avoid downgrading during active work.

1. Stop submissions. Confirm the queue is empty and all work and uploads have finished. Quit the coordinator, back up the database, then update it. Confirm the dashboard, version and storage before continuing.
2. On each Mac worker, choose **Drain & disconnect**, wait for **Disconnected** and quit the app. After updating, approve any Keychain prompt, check the coordinator URL and reconnect. Use --path for a nonstandard app location.
3. The Linux command is for the supplied systemd CPU service. It waits for a graceful drain and keeps the existing configuration and key. Custom GPU supervisors should download the worker without --apply, drain, replace worker.pyz and restart their own service.
4. Confirm a new heartbeat in Fleet after each change. For a failed update, drain or stop the affected component before restoring its .before-VERSION copy. Check database compatibility before reverting a coordinator.

```bash
python3 upgrade.py coordinator 0.6.29 --apply
python3 upgrade.py mac 0.6.29 --apply
sudo python3 -I upgrade.py linux 0.6.29 --apply
python3 upgrade.py agent 0.6.29 --apply
```

### Recover Mac release checks

Some 0.6.27 and 0.6.28 Mac packages cannot find the trusted certificates needed to contact GitHub. If the version pill says **GitHub check unavailable**, a browser reload cannot fix discovery. Use the [0.6.29 release](https://github.com/seezatnap/orchard/releases/tag/v0.6.29) once on the coordinator Mac.

1. Download the release’s `upgrade.py` and verify its SHA-256 against the release. In the dashboard, cancel any pending upgrade, pause new submissions and choose **Drain fleet**. Leave workers running. Check the active database path under **Storage** in the coordinator app.
2. Run this from the download directory using the actual database path. Add `--path` with the installed app path if needed.

```sh
python3 upgrade.py coordinator 0.6.29 --apply \
  --live-database "$HOME/Library/Application Support/Orchard Coordinator/orchard.db"
```

3. If the helper reports blockers, keep the coordinator running until they clear and retry. Only when it prints **Staged**, quit just Orchard Coordinator normally. Keep the terminal and workers open. The helper rechecks leases under lock, backs up the app and SQLite database, then relaunches the coordinator. Watch for a Keychain prompt. Verify the same jobs and attempt numbers, then select **Check for updates**. The fleet pause clears at restart. If unsure about running work, wait for jobs and uploads to finish before replacing the app.

### One-time live upgrade from 0.6.26

Use this only on the Mac hosting the 0.6.26 coordinator. Use the reviewed 0.6.27 copy of `upgrade.py` once the release is published. The helper stages the verified app and checks the database twice. It never quits an app for you.

1. Check that you have enough free space for the new app and SQLite backup. In Fleet, cancel any pending dashboard update, choose **Drain fleet** to pause new assignments and pause new submissions. Leave workers running. Use the database path shown in the Mac app under **Storage**.
2. Run the command below on the coordinator Mac. Adjust the example database path and use `--path` for a nonstandard app location.

```bash
python3 upgrade.py coordinator 0.6.27 --apply \
  --live-database "$HOME/Library/Application Support/Orchard Coordinator/orchard.db"
```

3. If the check reports blockers, keep the coordinator running. Retry after those clear, or resume dispatch to postpone the upgrade. Older workers whose projects lack a process sample may need to start their command or register an output first.
4. **Only after the helper prints Staged**, quit Orchard Coordinator normally, leaving workers and the terminal open. The helper waits for the old processes to exit, locks and rechecks the database, saves the backup and relaunches the app. Check for a Keychain prompt. Confirm version 0.6.27 and the original running job IDs in Fleet. If the final check fails, the helper attempts to reopen the old app.
5. The helper cannot prevent new submissions or detect the in-memory drain flag on 0.6.26. Keep the fleet paused through the switch. Jobs still obey timeouts and cancellation deadlines. If you cannot confirm these conditions, use the idle dashboard update.

### Manual migration

Drain the workers and stop the coordinator. Back up the SQLite database and any adjacent WAL files together. Install the locked dependencies, then start the coordinator. It adds columns and an index to the existing database on startup. Existing keys, commands and results carry over. Completed jobs from 0.1 may be missing their original inputs, so reruns are disabled for those jobs. Update the coordinator first, then replace each worker with 0.6. Older workers only report rolling tails and stop immediately on cancellation. Jobs requesting retries wait for an updated worker. Copy orchard.py, memory_watch.py, projects.py and transfers.py when updating standalone clients. If you previously revoked a Mac with jobs still in its queue, look for **Target worker unavailable** and cancel those jobs.

Replace each worker with the new build to get independent uploads and graceful disconnect. The app associates its saved key with the coordinator address. Changing the address clears the key field and resets the trust checkbox. If Keychain denies access after an upgrade, issue a new worker key.

## First run from Terminal

1. On the coordinator, from this folder, use Python 3.11+ and run the following.

   ```sh
   python3 -m venv .venv
   .venv/bin/python -m pip install -r requirements.lock
   sh start.sh
   ```

   Leave it running. Open http://127.0.0.1:8787 and sign in with the value of `cat .admin` in another terminal in this folder. The script creates this local secret once. The default is accessible only on the same host. For multiple machines use the HTTPS deployment below **instead** and create keys on that coordinator.

2. Select **Add worker**, give the machine a name and copy the one-time worker key. Each worker needs its own key. For Linux, follow [Linux setup](ACCESS.md#connect-a-linux-worker). Save the key ID if you want to target it later.

3. On that Mac (macOS 13+, current Apple Command Line Tools with Python 3.9+), unpack the source, open Terminal in the Orchard folder and run `bash Install.command`. If prompted to install developer tools, finish and rerun. This builds a local ad-hoc signed SwiftUI app in ~/Applications. The source includes no notarized binary. Use `bash Install.command --package` on a Mac to create a same-architecture ZIP. A GitHub Actions workflow also builds on macOS when pushed.

4. Enter the coordinator URL and worker key. Set cores and GiB, enable GPU jobs if desired, review the trust checkbox and click **Connect**. Stay logged in. Closing the worker window leaves the worker running. Click the sprout with a stem in the menu bar to check job counts, reopen the window, open the dashboard, pause, resume or drain. The sprout above a server bar opens the coordinator menu. Reconnect manually after restarting. Set the search path to include custom tool directories. The optional sleep setting prevents idle system sleep while connected. **Pause** stops accepting new work after any in-flight poll. **Drain & disconnect** finishes active jobs and uploads, then disconnects so you can edit limits. **Stop all** interrupts active process groups and discards unsent results. Interrupted jobs may appear as lost after lease expiry.

5. In **New job** try `uname -sm`. Select a job to see its output. Under **Access keys**, choose **Submitter** for a laptop that will send commands. The default **Viewer** can read all commands, logs and output files but cannot change jobs or issue keys. Keys are shown only at creation. Revoke them there as needed. On trusted devices, **Remember this browser** saves the key for refreshes and new tabs. Use **Sign out** to remove it. See [browser access](ACCESS.md).

## Submit from a laptop

Use Python 3.9+ from this directory. Export ORCHARD_URL and ORCHARD_KEY in your shell. For example, in Bash:

```bash
export ORCHARD_URL="http://127.0.0.1:8787"
read -rsp 'Submission key: ' ORCHARD_KEY
export ORCHARD_KEY
python3 orchard.py --cpu 2 --ram 2 'echo "$ORCHARD_CPU"; uname -a'
python3 orchard.py --gpu --cpu 2 --ram 4 --name Metal --project examples/metal 'xcrun swift main.swift'
```

The second job compiles a Metal compute shader at runtime, checks 1,048,576 results and writes metal.txt to the output directory. The CLI prints the job ID and follows logs. Add `--detach` to return immediately, `--target WORKER_ID` for one machine, or `--timeout 7200` for two hours. Interrupting the CLI leaves the job running.

### Inspect and manage work

Use the **Jobs** tab to filter by state or search by name, ID, command or machine. The Jobs tab and `--history` search all jobs. The `--jobs` shortcut lists unfinished jobs and the latest 100 finished jobs. Queued jobs include a reason derived from the last worker reports, such as a paused target, missing GPU support or insufficient free capacity.

```sh
python3 orchard.py --machines
python3 orchard.py --jobs --json
python3 orchard.py --status JOB_ID
python3 orchard.py --wait JOB_ID --json
python3 orchard.py --logs JOB_ID
python3 orchard.py --download JOB_ID
python3 orchard.py --cancel JOB_ID
python3 orchard.py --retry JOB_ID --target any --detach
```

**Run again** creates a separate job with the same command, resource requests, timeout and retained inputs. Its details link back to the original. Check that earlier work has stopped and that repeating the command is safe. By default the CLI reuses the original target. Supply a new worker ID or `--target any` to change it. Revoking a worker cancels queued jobs pinned to its ID. It never silently moves them to another worker.

Commands submitted without project files can be rerun. For uploaded projects, choose **Keep project** or pass `--keep-project` when submitting. This keeps the archive indefinitely, including for subsequent copies. Otherwise failed and lost jobs keep inputs for seven days. Success and cancellation release the job’s reference. To use the same project for different jobs, [reserve an R2 source](R2.md#reuse-a-source) or [change a queued reservation](AGENT.md#check-worker-capacity). Avoid including secrets in commands, project files or logs.

The Python client supports `fleet()`, `status(job)`, `cancel(job)` and `retry(job, target=None)`. Use `target=""` to allow any eligible worker.

```python
from orchard import Client
client = Client()
job = client.run("python3 train.py", project="./experiment",
                 cpu=4, ram=8, gpu=True, name="MLX training", timeout=14400)
status = client.wait(job)
if status["output"]:
    client.download(job, job + ".zip")
print(status["state"], status["code"])
```

Commands start in a disposable working directory containing the uploaded files. Write results to the directory named by $ORCHARD_OUTPUT. The runner also sets ORCHARD_CPU, ORCHARD_RAM_GIB (also ORCHARD_RAM in GiB on 0.6.8+ workers) and ORCHARD_GPU (0 or 1). Your program selects its compute backend. A GPU reservation alone won't move CPU code onto Metal. Use absolute paths for installed environments or data. Files outside the working directory persist.

**Review uploads.** CLI project packaging skips hidden files/directories, symlinks, venv, node_modules and __pycache__. It does not apply .gitignore. Use a clean staging directory without credentials. For browser uploads put project files at the archive root. Inline storage allows 12 MiB compressed, 128 MiB expanded and 5,000 files. See [R2 limits](R2.md#limits-and-lifecycle) for larger transfers. The dashboard and API expose a rolling 32 KiB log tail. Workers poll every two seconds and the browser refreshes every three seconds while visible. The legacy wait display can skip or repeat text. Use `--logs JOB_ID` for resumable output. Save full logs in the output directory if needed.

## HTTPS deployment

On a dedicated host with Docker Compose, point a DNS name at the host and allow inbound TCP 80 and 443. In a fresh copy of this folder create a private .env once, substituting your hostname.

```sh
umask 077
printf 'DOMAIN=compute.example.com\nORCHARD_ADMIN=%s\n' "$(openssl rand -hex 32)" > .env
docker compose up -d --build
docker compose logs proxy
```

Use https://compute.example.com in the app, browser and client. Sign in with the ORCHARD_ADMIN value from .env. Caddy handles HTTPS. Only the proxy publishes ports. Workers poll outbound and require no inbound listener. Do not expose the raw HTTP server. Protect the host and backups, restrict network access where practical and monitor disk space. Use a single coordinator replica. The jobs volume stores SQLite state, hashed worker, viewer and submission keys, commands, log tails, R2 metadata and local ZIPs. Local results are readable on disk and retained indefinitely. R2 results have their own retention policy. Back up the volume consistently. Rotate the admin key by replacing the secret and recreating the service. Revoke and reissue worker or submission keys individually.

## Scheduling and failure semantics

- Highest priority fitting job per poll, oldest first on ties, selected in a SQLite write transaction. Smaller jobs can pass a blocked job. There is no starvation protection, preemption or multi-host job. CPU jobs can overlap GPU work when capacity permits. Each Mac advertises at most one GPU slot. Offline, paused or undersized machines leave work queued.
- CPU and GiB are **scheduling reservations**. The runner sets common numerical-library thread variables. There is no hard CPU affinity, RAM cutoff, GPU partitioning or prevention of Metal access from CPU jobs. Include GPU allocations in the unified-memory request. Leave headroom for the OS.
- Jobs prepare files, run and deliver results independently of the polling loop. The worker allows two simultaneous uploads. Completion reports retry with delays of 1 to 30 seconds while the job retains its reservation. R2 transfers retry individual parts. Pending uploads cannot survive a worker restart.
- Workers appear offline after 20 seconds. [Recoverable attempts](#reconnecting-to-the-fleet) retain capacity until reconciliation or explicit cancellation. Legacy attempts still expire automatically. Lost jobs never retry automatically. Opt-in retries apply to command failures. Cancellation and timeout signal the process group. Detached children, host crashes and sleep can bypass cleanup. Check the worker before retrying.
- All submitters share job visibility, downloads and cancellation. Worker keys retrieve assigned work and report progress for their leases. A compromised worker can see incoming projects and falsify results. Trust all participants.

## HTTP and testing

Send JSON with an `Authorization: Bearer KEY` header. Only administrators can manage keys.

| Request | Result |
| --- | --- |
| `GET /fleet` | Returns worker reservations, all unfinished jobs and the latest 100 finished jobs. |
| `GET /jobs/{id}` | Includes the log tail, state and any queue or cancellation reason. |
| `GET /jobs/{id}/wait` | [Wait for the result](HTTP.md#wait-for-results) in one HTTP request. Add `?stream=true` to receive progress. |
| `GET /jobs/{id}/output` | Downloads a local ZIP when available. For R2, use [file endpoints](R2.md#api-overview). |
| `POST /jobs` | Requires `command`, `cpu` and `ram` (integer GiB). Returns a new job ID. |
| `POST /jobs/{id}/cancel` | Send `{}` to force stop, or `{"grace":10}` for graceful shutdown. |
| `POST /jobs/{id}/retry` | Send `{}` to create a separate run or supply a replacement `target`. |
| `POST /keys` | Supply a name and a role of `worker`, `viewer`, `agent` or `submit`. Returns the ID and a one-time key. |
| `DELETE /keys/{id}` | Revokes a key. |

Optional job fields include `gpu` (boolean), `name`, `timeout` (seconds, default 3600, maximum 604800), `target` (worker key ID), `bundle` (base64 ZIP or tar.gz) and `keep_project` (boolean, default false).

Install the optional S3 emulator with `.venv/bin/python -m pip install -r requirements-test.lock`, then run `.venv/bin/python -m unittest -v` in this folder. Without the emulator the R2 integration tests are skipped. Tests use temporary databases and localhost coordinators. They cover legacy migration, CLI commands, role boundaries, routing, revocation, lease expiry, project retention, stalled uploads, timeouts, draining, output download and cancellation. The locked versions and hashes in `requirements.lock` are used by local setup, Docker and CI. Update them together from `requirements.txt`. The Metal example requires a physical Metal-capable Mac.

### Coordinator deadlines and observation limits

On the first 0.6.26 startup, existing stopping jobs get a bounded grace plus 30 seconds from migration. Existing untrusted running attempts use the original start time plus timeout and 30 minutes. This can close overdue leases immediately. Trusted running work keeps negotiated recovery. Check the remote process before repeating work that ended without confirmation. Pending uploads for closed attempts are marked for cleanup. See the HTTP guide for sample budgets and disk headroom. Existing observations count toward the limits until retention cleanup removes them.

### Local results and upgrading to 0.6.26

Back up SQLite and drain active jobs and uploads before this first upgrade. Queued work keeps its inputs except for cancelled submissions from deleted keys. Older active leases have no provable result backend. They can report completion without output, but cannot add inline or multipart results. A worker may report a failed delivery if it had output. Already stored files and historical inline results are preserved by default. No worker upgrade is required for ordinary completion. Refresh the agent and SDK for local project checks.

On the Mac coordinator, open Storage → Local results while stopped. Set a budget in MiB and retention in days. These controls also apply to existing local results when R2 is enabled. Older saved settings default to zero for both fields.

For a standalone coordinator, two environment variables control local output. Both default to zero. Set ORCHARD_LOCAL_RESULT_BUDGET_BYTES to a positive byte count to cap retained base64 payloads, excluding SQLite overhead, WAL, projects and logs. Existing data counts immediately. Lowering the cap does not evict files. Set ORCHARD_LOCAL_RESULT_DAYS to a positive number of days to expire outputs by job end time, including older results. Cleanup removes up to 16 per batch at startup and about once a minute. SQLite can reuse freed pages without shrinking its file. Back up important outputs before enabling expiration.
