# Agent CLI and troubleshooting

## Choose a trusted or untrusted worker

On 0.6.19+, omit the flag or use `--sensitive` for trusted placement. Use `resources --json` to check `worker_trust`, your `allow_untrusted` permission and each worker's `untrusted` status. Even non-sensitive jobs with no target stay on trusted workers. Only administrators and individually enabled keys may use external hosts. Admins may use `issue --allow-untrusted` for a new agent.

```bash
python3 orchard-agent.pyz submit --sensitive 'python3 --version'
python3 orchard-agent.pyz run --no-sensitive --target WORKER_ID --gpu 'nvidia-smi -L'
```

Review the whole project and command before opting out. The operator can retain inputs and falsify outputs. Verify any result independently. For a rejected target, choose a trusted machine or ask the administrator to review your key. Retries preserve sensitivity. If the coordinator rejects an unknown field, upgrade it before using external machines.

[Download orchard-agent.pyz](/orchard-agent.pyz) from the coordinator. Run it with Python 3.9 or newer. There are no client packages to install. You can also use `python3 orchard_agent.py` from the source directory. Upgrade both Mac apps to 0.6 before using the new options.

## Check worker availability

Run `python3 orchard-agent.pyz resources --json` to see workers and their IDs. A replacement key gives the worker a new ID. Omit `--target` for automatic scheduling, or use the current ID to select a worker. For OS-specific commands, check the worker’s `platform` and `arch` and pass `--target WORKER_ID`. Older workers may omit these fields. An untargeted native CPU job can land on Linux or macOS.

Check [worker availability](HTTP.md#fleet-availability) and `availability_reason`. A worker with `dispatch_paused: true` finishes current work and remains connected. Pinned jobs wait for an administrator to resume it. A draining worker disconnects after finishing. The separate counts `running_jobs`, `stopping_jobs` and `awaiting_jobs` include all outstanding attempts.

When the 0.6.24 CLI sees `hold_lease: true` during a wait, it continues reconnecting to that job through a coordinator outage. A `job.waiting` message on stderr reports the interruption. Leave the worker running. If the client exits, reattach with `orchard-agent wait JOB_ID`. Avoid duplicate submissions.

The 0.6.23 agent requests a compact [fleet snapshot](HTTP.md#fleet-availability) and retries HTTP 500, 502, 503 and 504 or interrupted reads up to twice. If the gateway still fails without a structured Orchard error, look for `error.code=fleet_unavailable` and `error.status`. Check the coordinator and proxy before retrying. A failed fleet read alone cannot establish that a worker is offline. Compare `coordinator_version` and each `worker_version` to check installed versions. The `release` field reports what is available. Both the coordinator and worker need 0.6.22 or newer for [independent lease renewal](HTTP.md#project-transfers-and-heartbeats). A fleet read never renews a job lease.

When a 0.6.27 coordinator installs a verified upgrade, the wait stream can report `coordinator_restarting`. The 0.6.27 CLI and SDK reconnect to the same ID, including queued jobs that receive this signal. During the restart, results can stay temporarily on the worker. If your submission lost its response, check job history before submitting again. Never restart a worker to recover an in-flight result.

## Give each agent an identity

In **Access keys**, choose **Agent**, enter a distinct name and save the one-time key outside your project. Agents can read fleet jobs, commands, logs and output files. They can submit work and control only their own jobs. All jobs run under the worker account. Only give access to trusted agents. Keep admin and storage credentials away from agents and their jobs.

Alternatively, run this once from an administrator terminal with the admin credential set in `ORCHARD_KEY`. The new file is private (0600) and cannot overwrite an existing path.

```bash
export ORCHARD_URL="http://127.0.0.1:8787"
python3 orchard-agent.pyz issue compiler-01 --out "$HOME/.orchard-compiler-01.key"
```

Give that agent only its own file. In its environment, set the address and key path. A command-line `--key-file PATH` before the action overrides `ORCHARD_KEY_FILE`, which overrides `ORCHARD_KEY`.

```bash
export ORCHARD_URL="http://127.0.0.1:8787"
export ORCHARD_KEY_FILE="$HOME/.orchard-compiler-01.key"
python3 orchard-agent.pyz run 'echo "$ORCHARD_JOB_ID"' --json
python3 orchard-agent.pyz jobs --agent compiler-01
```

Use the admin terminal to run `python3 orchard-agent.pyz revoke KEY_ID`. Revocation blocks future requests, cancels queued submissions including delayed retries, and preserves attribution. Active attempts can finish once. Use `revoke KEY_ID --cancel-active` for emergency rotation to request an immediate stop as well. Jobs using the same key will share one identity. Older jobs may have no attribution.

## Check a project before uploading

`check` works offline and never queues a job. Use `--out PATH` to inspect the exact archive. Directory packaging skips hidden files, symlinks, node_modules, venv and __pycache__. It does not apply .gitignore. Prefer a clean staging directory or a short list of explicit inputs. Review existing archives for secrets yourself.

```bash
python3 orchard-agent.pyz check --project . --include src --include Makefile --require src/main.cpp --out /tmp/input.zip
python3 orchard-agent.pyz submit --project /tmp/input.zip --tool make 'make'
```

ZIP and tar.gz are detected from the bytes. Put files at the archive root. Orchard preserves subdirectories, including any wrapper directory. Use regular files and directories, without links, duplicate paths, encryption or absolute paths. ZIP supports stored and deflated entries. Inline projects allow 12 MiB compressed, 128 MiB expanded and 5,000 entries. The coordinator enforces its [R2 limits](R2.md#limits-and-lifecycle) on submission. A local check cannot predict the server budget.

## Submit a large archive

Use the Orchard 0.6.7 or newer agent with `--bundle-file` for an existing archive or `--project` for a directory or archive. On an R2 coordinator, both options upload directly in parts and send the source ID in the job request. Local storage rejects archives over 12 MiB before opening them. The offline `check` command works with larger archives too.

```bash
python3 orchard-agent.pyz submit --bundle-file experiment.zip --ram 3 'bash run.sh' --json
```

If a different client reports a broken pipe while sending a large job, check job history before resubmitting. Check whether that client puts the entire file in `bundle`. Switch to the command above or use the client's multipart uploader and pass the returned ID as `--source`. A server can reject the request before a client finishes writing its body.

During an R2 multipart upload the Orchard agent retries a broken PUT for that part with the same bytes, part number and checksum. It requests a fresh signed URL for each attempt. Avoid wrapping the entire submission in a network retry loop, which could create duplicate jobs.

## Upload a project once

With Orchard 0.6.9 on both ends, the agent checks the SHA-256 of your archive against validated, available sources owned by your key. An exact match skips the upload. Look for `reused: true` on `upload-source --json`. Use the same ID directly with `--source` to skip local packaging and hashing too. Changing a file or a ZIP timestamp can change the digest. For jobs sharing data but changing code, use a [worker dataset](#reuse-a-python-environment-or-dataset).

With an R2 coordinator running 0.6.6 or newer, stage one immutable ZIP or tar.gz and use its ID for several jobs under the same key. The CLI can package a directory as well. `upload-source` reserves the upload for 24 hours by default. Use `--reuse-hours` to choose 1–168 hours from the start of the upload.

```bash
python3 orchard-agent.pyz upload-source --project experiment.zip --json
python3 orchard-agent.pyz sources --json
python3 orchard-agent.pyz submit --source SOURCE_ID --ram 4 --require train.py 'python3 train.py --smoke'
python3 orchard-agent.pyz run --source SOURCE_ID --ram 5 'python3 train.py' --json
```

The 0.6.17 agent prints `reuse_until_utc` and the Unix timestamp `reuse_until` for the actual window. An exact match can keep a later deadline than the requested `reuse_hours`. To extend a window, run `upload-source` again with the same archive and key. Merely passing `--source` to another job does not reset the clock. Third-party wrappers must send `reuse_hours` and opt in to `reuse_sha256` to get the same behavior.

Use the returned `id` in place of `SOURCE_ID`. In **New job**, check the 24-hour reuse option on a new upload or select a recent source from your key. Use `--source` in place of `--project`. Every attempt extracts its own copy. A changed command, reservation or list of required files can use the same bytes. To change the archive contents, upload a new version. For code changes on top of a large corpus, use a [read-only worker dataset](ACCESS.md#read-only-worker-resources) and upload only the code.

Ordinary R2 submissions also allow reuse while a job is active or its inputs are retained. If you plan to cancel a job or reuse a successful run, stage it with `upload-source` first. A job’s `replayable` flag controls `retry`. The [source list](R2.md#reuse-a-source) determines whether you can submit a different command with that ID.

### Parallel jobs from one archive

Stage the archive once before starting the jobs. Each `submit` returns immediately, so both jobs can run together when capacity allows. Use the same key throughout.

```bash
python3 orchard-agent.pyz upload-source --project sweep.zip --reuse-hours 24 --json
python3 orchard-agent.pyz submit --source SOURCE_ID --cpu 2 --ram 3 'python3 sweep.py --arm a'
python3 orchard-agent.pyz submit --source SOURCE_ID --cpu 2 --ram 3 'python3 sweep.py --arm b'
```

Replace both occurrences of `SOURCE_ID` with the same returned `id`. Two simultaneous first uploads can both miss the digest lookup before either upload finishes. Staging once avoids that race.

**HTTP 409 on a source** means the ID is unavailable to this key. Check `python3 orchard-agent.pyz sources --json` with the uploading key. An ordinary upload can be released as soon as the last job succeeds or is cancelled. If the ID is gone, stage the archive again with a reuse window. Submit only the jobs that were rejected. If the response was lost, check job history first.

## Reuse a result in another job

With the 0.6.12 agent, coordinator and worker, save a generated trace under `$ORCHARD_OUTPUT` once. Wait for the producing job to finish. List its R2 files, then pass the chosen artifact's `id` to the follow-up job using the same key.

```bash
python3 orchard-agent.pyz files PRODUCER_JOB_ID --attempt 1 --json
python3 orchard-agent.pyz run --source SOURCE_ID --input-artifact FILE_ID --timeout 7200 'python3 audit.py "$ORCHARD_INPUT_ARTIFACT"'
```

Use the `kind: artifact` entry for the desired file and attempt. Omit `--attempt` for the latest attempt. The 32-character file ID selects the exact output even if a later attempt used the same name. In the dashboard, use **Copy file ID** on an R2 result and paste it into **New job → R2 input artifact**. Logs and project uploads have different purposes. Use `--source` for staged code or `--project` for a new project. Both are optional.

Each attempt downloads one file directly from R2 and checks its size and SHA-256 before setup. Read it at `$ORCHARD_INPUT_ARTIFACT`. Budget time and scratch space for the download. The trace never needs to pass back through your laptop. Check `resources --json` for `artifact_inputs: true` if the job waits.

Use a retained result from a succeeded or failed job submitted with this key. A failed attempt can leave partial results, so check their meaning before use. An accepted job keeps the file available through its automatic retries. A later manual rerun requires the file to still be retained. Ask the operator to pin important results before expiry. Keeping a project only retains the code archive.

## Set the job timeout

Starting with worker 0.6.17, a command that reaches its deadline stops and the worker tries to save files already in `$ORCHARD_OUTPUT`. The job stays failed with `failure.code=timeout`, even when downloads work. Allow time for uploads before the final result. Check `files JOB_ID --json` for R2 or use `output JOB_ID partial.zip` with either backend. Check file completeness before using a checkpoint. For reliable checkpoints, write temporary data outside the output directory and rename completed files into it on the same filesystem.

Orchard allows 3,600 seconds per attempt by default. Project download, unpacking and dependency setup count toward that hour. Queue time is separate. Other clients can supply a shorter value such as 300 seconds. Check `timeout` in job status and set it explicitly for long jobs.

```bash
python3 orchard-agent.pyz submit --source SOURCE_ID --timeout 14400 'bash train.sh' --json
python3 orchard-agent.pyz resize JOB_ID --timeout 16000 --json
```

The 0.6.8 agent warns before submission if a project uses the default timeout. It also warns for limits of 300 seconds or less when the project expands past 12 MiB or a staged ID has unknown size. With `--json`, the `job.timeout_warning` event goes to stderr and can precede `job.submitted`. Parse events by name. The `submit` result includes `timeout` and any `timeout_warning` on stdout. The warning leaves the limit unchanged.

On a 0.6.8 or newer coordinator, use `resize` or **Change reservation** to adjust a queued job before its first dispatch. The same ID, inputs and queue position are preserved. After dispatch the time limit is fixed. A timeout on a [wait request](HTTP.md) only limits how long that request stays open.

## Check worker capacity

On 0.6.18 use `resources --json` to inspect `gpu_reserve` and `gpu_hold`. A GPU worker may keep some CPU and host RAM free even while its GPU is idle. For CPU-only jobs subtract both `used` and `gpu_hold` from the advertised CPU and RAM. If your request exceeds the remaining capacity even on an idle machine, choose another target or reduce the workload. Use `--gpu` only for jobs that need the GPU.

Check `queue_position` and `queue_size` alongside `waiting`. For example, position 2 of 5 means one job is checked first. The scheduler scans by descending priority and then submission order. Each worker skips jobs it cannot run, so a smaller job may start earlier. Jobs in retry backoff have no position until their delay ends. The dashboard and `job.waiting` events show the same rank.

**RAM is a scheduling reservation.** The worker leaves the job running if measured usage exceeds `--ram`. [Monitor memory warnings](#respond-to-high-memory-use) and reduce the working set or resubmit with sufficient RAM.

Read `waiting` in `status JOB_ID --json`. A Mac may have 16 GiB installed but offer only 8 GiB for jobs. If another job has reserved 5 GiB, a request for 4 GiB waits because only 3 GiB remain. These numbers reflect reservations, independent of measured usage. If the job genuinely fits, use **Change reservation** in job details or update the queued job in place before its first attempt.

```bash
python3 orchard-agent.pyz resize JOB_ID --ram 3 --cpu 2
```

This preserves the ID, inputs and queue position. If the job already started, check its status before taking further action. In scripts, size work from `ORCHARD_CPU` and `ORCHARD_RAM_GIB` (also `ORCHARD_RAM` on 0.6.8+ workers). Host tools report the whole machine. See [the worker environment](ACCESS.md#worker-environment) for tools, disk space and working directories.

### Timing work on a shared worker

A CPU reservation does not pin a job to specific cores. For small performance differences, interleave baseline and candidate runs in the same job, repeat them, and record input sizes, thread counts and worker ID. Compare the spread across repetitions before drawing conclusions. A monotonic timer measures elapsed time, including time spent waiting. Record process CPU time or work counters alongside elapsed time. Allow timeout headroom for other jobs on the worker.

## Collect C++ headers

Pass each translation unit with `--cpp`. Orchard runs the local compiler with `-MM` and packages the source and transitive project headers. Repeat `-I`, `-D` and set `--std` to match the build. Add runtime data and build scripts with `--include`. The actual build command still needs its own flags. Generate any required headers before scanning. System libraries, host-specific headers and toolchains must be available on the worker.

```bash
python3 orchard-agent.pyz check --project . --cpp src/main.cpp -Isrc -Iinclude --std c++17 --out /tmp/build.zip
python3 orchard-agent.pyz run --project /tmp/build.zip --tool c++ 'c++ -std=c++17 -Isrc -Iinclude src/main.cpp -o app && ./app'
```

For an existing archive, `--cpp` runs the dependency scan in a fresh temporary extract. Add `--syntax-check` to check each translation unit with `c++ -fsyntax-only` before uploading. For directory projects this flag checks a fresh extract of the finished ZIP. Repeat `--cpp` for each source with matching compiler flags. Use only trusted projects since this invokes your local compiler. Allow disk space for the expanded project and 1 GiB of headroom.

```bash
python3 orchard-agent.pyz check --bundle-file /tmp/build.zip --cpp src/main.cpp -Isrc -Iinclude --syntax-check --json
```

The same flags work on `submit`, `run` and `upload-source`. A missing header yields `dependency_scan` and a syntax error yields `syntax_check`. Correct the archive before retrying. A successful check covers local preprocessing and syntax. Linking, execution and worker toolchain differences still need a real build.

## Install Python dependencies

```bash
python3 orchard-agent.pyz run --project . --include train.py --requirements requirements.txt --require train.py 'python train.py' --json
```

The worker checks each `--tool` on PATH, creates a temporary Python environment per attempt and runs pip against the specified requirements file before the command. Include any local packages, nested requirement files or data explicitly when selecting a subset. Pin versions for repeatability. Installation needs Python with venv and access to the packages. Setup counts toward the timeout. Running an installer can execute package code.

## Run offline

With both Mac apps and the CLI on 0.6.5+, use a [restricted worker](ACCESS.md#restricted-offline-workers) for trusted CPU jobs that only need the supplied project and local Apple tools.

```bash
python3 orchard-agent.pyz resources --json
python3 orchard-agent.pyz run --restricted 'test "$ORCHARD_RESTRICTED" = 1 && echo ready > "$ORCHARD_OUTPUT/check.txt"' --json
```

Choose a worker reporting `restricted: true` or let Orchard match one. Omit `--gpu` and `--environment`. To install offline, include compatible wheels for all packages with `--include wheels`, add `--find-links ./wheels` to your requirements file and pass `--requirements requirements.txt`. The worker runs pip with `--no-index`. Use `--dataset NAME` for an advertised read-only dataset.

If the job waits, check the target, mode and resource names. A `restricted_access` failure indicates a permission error. Check the console and move inputs into the project or selected dataset. Commands cannot fetch files over the network. The worker still transfers logs and results. The sandbox uses the same macOS account and is intended only for trusted code.

## Reuse a Python environment or dataset

With both apps on 0.6.4 or newer, list [operator-provisioned resources](ACCESS.md#read-only-worker-resources). Choose names offered together on one worker. In the dashboard use **New job → Dependencies**.

```bash
python3 orchard-agent.pyz resources --json
python3 orchard-agent.pyz run --environment ml-v1 --dataset corpus-v1 --project . --include train.py 'python train.py --data "$ORCHARD_DATASET"' --json
```

Only the selected project files are uploaded. The worker puts the prebuilt venv first on PATH, sets `VIRTUAL_ENV`, disables user site packages and Python bytecode writes, and skips pip setup. Use `--requirements` instead for a fresh installation. Either option works with `--dataset`. Read from `$ORCHARD_DATASET` and write results to `$ORCHARD_OUTPUT`. Keep data out of the uploaded project by selecting only the files you need.

Jobs wait for a matching worker. Check `waiting` for missing names or capacity and cancel and resubmit to correct a typo. Retries keep the requested names. If a selected resource disappears before launch, the worker reports a preparation failure with code `resource_unavailable`.

## Wait for results

Use `run` to submit and wait, or attach to a job started elsewhere. The following command writes one final JSON object to stdout, including the file list, and sends progress and memory warnings to stderr.

```bash
python3 orchard-agent.pyz wait JOB_ID --json
```

When piping output to a JSON parser, pass `--json` and keep stderr separate. `run` writes the submitted ID to stderr immediately and emits the JSON result to stdout after completion. Use `submit --json` for an immediate ID on stdout. A disconnected wait can be resumed with that ID. Check job history before repeating a submission if no response arrived.

The 0.6.11 agent reconnects a dropped wait up to three times. If the connection stays down, resume with `python3 orchard-agent.pyz wait JOB_ID --json` after connectivity returns. Reconnecting leaves the job and its timeout unchanged.

`watch` is an alias for `wait`. On 0.6.2 or later these commands share a single authenticated [HTTP stream](HTTP.md#wait-for-results) through automatic retries. Older coordinators fall back to polling. If the connection drops, use the same ID to reattach without repeating the job. Closing the CLI leaves the job running.

## Download output after a job

```bash
python3 orchard-agent.pyz output JOB_ID results.zip --json
```

This saves the latest attempt’s available artifacts, including partial results published by a failed job. Choose a new path in an existing directory. Existing files are preserved. For R2 the CLI verifies available SHA-256 checksums and assembles the ZIP locally. The separate console log stays out of the ZIP. Check `status JOB_ID --json` for the execution outcome. A successful download only confirms that the files were retrieved.

### If a result download stalls

The 0.6.13 agent retries a dropped job status or file list request up to three times. For R2 files up to 1 MiB, a 60-second socket timeout prompts a fresh link. Larger files have a 90-second socket timeout. Up to five attempts per file include the first request. If the fourth file stalls, Orchard resumes that file and keeps the first three in the temporary ZIP.

If the transfer still fails, check `error.code` for `artifact_download_failed` and use `id` and `file_id` to identify the job and file. Run `files JOB_ID --json` to check retention. Retry `output JOB_ID results.zip` with the same job ID. A new command rebuilds the ZIP from scratch. A failed download leaves the destination untouched. The job does not need to run again.

## Respond to high memory use

Use `run` when submitting, or attach to an existing job from a separate terminal. Watching is read-only and works with a viewer key.

```bash
python3 orchard-agent.pyz watch JOB_ID --json
```

Read stderr while the command is running. With `--json`, each progress event is a separate JSON line on stderr and stdout contains one final result. Filter for `event == "job.warning"` and `code == "memory_overrun"`. The first sampled overrun produces a warning, followed by one about every 60 seconds while RSS stays above the reservation. Recovery clears the active warning. A later crossing or new attempt starts a new sequence.

The 0.6.18 CLI prints the first text warning immediately. For small overruns such as 22.05 GiB on a 22 GiB reservation, it waits five minutes between text warnings, including brief dips below budget. Events over 5% above budget print as usual. A new attempt resets the timer. Keep `--json` enabled for automated monitoring at the original cadence.

The event includes `id`, `job_id`, `attempt`, `time` (Unix seconds), `elapsed` (seconds in the attempt), `rss_bytes`, `reserved_bytes`, `ratio`, `message`, `action` and `hint`. Deduplicate by event ID. A reservation of 3 GiB is 3,221,225,472 bytes. A reading of 6.89 GB corresponds to about 6.42 GiB, or 2.14 times that reservation. RSS sums resident memory across the process group, which can count shared pages multiple times.

Orchard leaves the job running. Before acting on a warning, check that the same attempt is still running and over budget. Use `cancel JOB_ID` with an authorized key, confirm the process has stopped, and submit a new job with smaller batches, fewer parallel tasks or a more accurate reservation. An unchanged retry reuses the original settings. Reuse an available source ID or include the project again for a new submission.

On a 0.5 or 0.6.0 coordinator, `run` and `watch` calculate warnings locally from available worker metrics while attached. The 0.6.1 coordinator also records warnings when no one is watching. Open **Browse logs** or use [the API](HTTP.md#inspect-a-job) to retrieve those records. The worker's raw console archive contains program output only.

## Diagnose a failure

`submit` returns immediately. `run` waits and prints the ID to stderr for recovery after a disconnect. Use `--json` for one result on stdout. Exit 2 signals a request or client error. Exit 1 signals an unsuccessful job. Inspect `error` on rejected submissions, `failure` on jobs and `attempts[].failure` on retries. Each diagnosis gives a phase, code, message and suggested fix. For commands with no recognizable error, Orchard reports the exit status and preserves available console output.

| Phase | Next step |
| --- | --- |
| Preparation | Correct the indicated request field, archive layout, missing tool or Python requirement. Rejected submissions have no job ID. |
| Execution | Inspect compiler or program output. For a missing header, verify the file is in the archive and the command passes its parent include directory. |
| Infrastructure | Check the worker lease, scratch space, upload size and R2 connectivity. Verify side effects before repeating work. |

```bash
python3 orchard-agent.pyz status JOB_ID --json
python3 orchard-agent.pyz logs JOB_ID
python3 orchard-agent.pyz inputs JOB_ID /tmp/original.archive
python3 orchard-agent.pyz check --project /tmp/original.archive --require src/main.cpp
```

Orchard retains failed and lost job inputs for seven days. The original key or an administrator can download them from job details. `retry JOB_ID` repeats the original command and inputs. To correct a project or command, submit a new job. Successful and cancelled jobs release their input reference unless you requested `--keep-project`, which retains it indefinitely. A reusable R2 source can outlive that reference. Outputs have their own retention policy. Already discarded inputs cannot be recovered.

### Review the selected inputs offline

Run `python3 orchard-agent.pyz check --project . --include src --include training.db --json` and inspect `project.paths` before submitting. The list includes requirements and discovered C++ files when those options are used. Repeat the same selection on submission. A clean subset can coexist with private files outside it.

The agent and SDK skip hidden entries and symlinks when walking directories. Explicit selections and prebuilt archives are checked too. Orchard refuses likely key files, SSH identities, configured key and state filenames, the coordinator database, journals and backups. A `sensitive_project_path` error identifies the relative path. Remove it, narrow the selection or rebuild the archive. Filename checks cannot detect every secret. Review file contents yourself. Orchard does not use `.gitignore` as a security policy.
