# Workers and access keys

## Untrusted workers

Use a separate worker key for each rented machine. In 0.6.19 or later, choose **Fleet → Add worker → Untrusted**. The coordinator binds trust to the key. The worker cannot declare itself trusted. Existing worker keys remain trusted. Replace any key previously exposed to an untrusted operator and review what it already had access to.

1. Isolate the host on the network before enrollment. On Tailscale, restrict tag ownership to administrators, remove any overlapping wildcard source grant and permit the dedicated tag only to the coordinator IP on its HTTPS TCP port. Add policy tests for this port and denials for SSH, Screen Sharing, other ports and other machines. Use a single-use tagged auth key. Confirm the enrolled tag separately. Review [Tailscale grants](https://tailscale.com/docs/reference/syntax/grants).
2. Give the host only its own untrusted worker key. Keep admin, agent, trusted worker, cloud storage and SSH credentials off the host. Use a dedicated non-root account. A malicious host can copy its device identity and worker key, see every assigned command and input, and alter any output. Tailnet rules do not block ordinary internet access.
3. Administrators can opt in per agent or submitter under **Access keys → Allow untrusted**. Existing permissions stay off. To stop dispatch choose **Block untrusted**. Running leases continue. To retire a worker, finish its jobs, revoke the worker key and remove the Tailscale device.
4. Keep sensitive jobs on trusted machines. Only send reviewed public inputs. Treat logs and downloads from untrusted workers as unverified. Never execute their files automatically.

Sensitivity controls placement. It does not make job history private from other Orchard readers or isolate commands from the worker account. The Restricted offline setting is separate and always requires a trusted worker.

The coordinator schedules jobs and serves the dashboard. The separate Orchard app runs commands. You can use the same Mac for both roles or connect other machines over [HTTPS](COORDINATOR.md#network-access).

## Choose a key

| Key | Permissions | Where to use it |
| --- | --- | --- |
| Viewer | Read commands, logs, measurements and output files across the fleet. | A read-only dashboard or monitoring script. |
| Agent | Read the fleet, submit commands and manage jobs submitted with the same key. | [One key per trusted agent](AGENT.md). |
| Submitter | View, submit, reprioritize, cancel and rerun any job. | A trusted developer's client or CI system. |
| Worker | Poll for work, receive assigned inputs, report progress and upload results for its active lease. | One macOS app or Linux service. Issue a separate key per worker. |
| Admin | Manage all jobs, access keys, workers, pins and the completion webhook. | The coordinator owner. |

Sign in with the admin key from **Copy key** in the coordinator app. In the dashboard, choose **Access keys** to issue a viewer, agent or submitter key. For a worker key, use **Fleet → Add worker**. Copy the new key when it appears. The coordinator stores a digest of issued keys and cannot display them again.

## Change a key role

On coordinator 0.6.28 or later, sign in as administrator, open **Access keys**, find the key by name and ID, and select **Change role**. Confirm the new role. Only Agent and Submitter keys can switch. The secret, key ID, history and untrusted dispatch permission stay the same. Clients keep using the same credentials.

- **Submitter → Agent** limits control to jobs submitted with this key, including earlier jobs. The key can still read fleet logs and results. You can now select it in **Fleet → Choose agents**.
- **Agent → Submitter** grants control over other users’ jobs. First remove the key from any worker reservations. Select another agent or choose **All agents** if you want to reopen the worker.

Running jobs and queued work continue. Historical job records keep the role at submission. If several clients share the same key, the change affects all of them and they still share job ownership.

## Choose which agents can use a worker

Open **Fleet → Choose agents** as administrator. Leave **All agents** selected for normal scheduling or reserve this worker for [specific Agent keys](COORDINATOR.md#reserve-a-worker-for-agents). Reservations govern which jobs can start on the worker. Fleet readers retain their existing access to logs, details and results.

## Connect a worker

1. Open **Orchard.app** on a trusted Mac. For a source build, follow [First run from Terminal](OPERATIONS.md#first-run-from-terminal).
2. Enter the coordinator URL and the worker key. If the dashboard uses a loopback address, switch to [network access](COORDINATOR.md#network-access) before connecting from another Mac.
3. Set the CPU and memory reservations. Enable GPU jobs on machines with the tools your code needs. Set the search path if a job depends on software outside the default path.
4. Review the trust checkbox, then click **Connect**. Leave the app open and keep the user logged in. Check **Fleet** to confirm the worker is online.

**Pause** stops taking new work after an in-flight poll. **Drain & disconnect** waits for active jobs and uploads before disconnecting. **Stop all** interrupts process groups and can discard unsent results.

## Connect a Linux worker

Use Ubuntu 24.04 with systemd, Python 3 and a trusted HTTPS connection to the coordinator. This service runs native CPU jobs under a dedicated non-root account. Jobs share that account and have network access. Only allow trusted submitters. Each job gets a fresh home and temporary directory.

1. Choose **Fleet → Add worker** (**Add Mac** on older dashboards). Download the Linux worker from your trusted coordinator or build it from source with `python3 linux/build.py`. The archive is `build/linux/Orchard-Linux.tar.gz`. Create a dedicated worker key.
2. On the worker, unpack the archive. Replace the example URL and choose CPU and whole GiB reservations that leave room for the OS. Install other tools as required by your jobs.
3. Paste the one-time worker key at the hidden prompt. The key file belongs to root. systemd passes it to the service on standard input at startup.

```bash
sudo apt-get install python3 python3-venv procps build-essential
tar -xzf Orchard-Linux.tar.gz
sudo bash orchard-linux/install.sh https://coordinator.example:6767 4 13
sudo bash -c 'umask 077; read -rsp "Worker key: " key && echo && printf "%s\n" "$key" > /etc/orchard/worker.key'
sudo systemctl enable --now orchard-worker
sudo systemctl status orchard-worker
```

Confirm the worker is online in **Fleet**. To drain before maintenance, run `sudo systemctl kill --kill-whom=main --signal=SIGUSR1 orchard-worker.service` and wait for it to become inactive. After an update, run `sudo systemctl start orchard-worker`. Reservation changes go in `/etc/orchard/worker.json`. For a combined service memory limit, configure `MemoryMax` in a systemd service override.

Untargeted native CPU jobs can run on any matching worker. Choose **Machine** or pass `--target WORKER_ID` for OS-specific builds. Linux CPU samples use the lifetime average reported by ps for live processes. The worker reads disk counters from procfs.

## Worker environment

- A job starts in a fresh directory at the archive root. A wrapper directory in the ZIP remains a subdirectory. Reference project files relative to the working directory. Write collected results under `$ORCHARD_OUTPUT`. The worker removes the scratch tree after the attempt.
- Native jobs use the command search path configured on the worker. The Python version, Homebrew tools and installed packages vary. Check for NumPy and PyTorch before relying on them. Use a pinned requirements file or a [prebuilt environment](#read-only-worker-resources) for repeatable imports. Native network access depends on the host. Restricted jobs use local Apple tools and offline Python installs.
- The worker's CPU and RAM settings are scheduling limits. They can be smaller than the physical machine. `GET /fleet` reports the configured totals and `used` reservations. Within the job, `ORCHARD_CPU` and `ORCHARD_RAM_GIB` report the job’s own reservation. On workers running 0.6.8 or newer, `ORCHARD_RAM` is an alias in whole GiB. In Python, multiply `int(os.environ["ORCHARD_RAM_GIB"])` by `1024**3` for bytes. Leave room for interpreter, setup and subprocess memory. Disk space for scratch is separate from the R2 budget. Allow for the archive, extracted data, dependencies and results at the same time.

To check a particular native worker, use its ID from `orchard-agent.pyz resources` and submit this small job. Free space and tool versions can change.

```bash
python3 orchard-agent.pyz run --target WORKER_ID 'pwd
df -h .
command -v python3
python3 --version
python3 -c "import importlib.util as u; print({m: bool(u.find_spec(m)) for m in [\"numpy\", \"torch\"]})"
command -v brew || true'
```

## Restricted offline workers

Orchard 0.6.5 adds an experimental worker mode for trusted, offline CPU jobs. The default remains native. A restricted worker runs the project’s command, Python setup and child processes under a macOS sandbox. It gives each attempt a private temporary home, temporary directory and working tree. The worker process itself still contacts the coordinator and storage for inputs, logs and results.

**Plan the account boundary first.** Restricted jobs still have the worker’s user ID. A dedicated standard macOS account or a separate VM is necessary to run them under a different identity. Use a clean account without personal data, cloud sync, private credentials, privileged groups or shared writable tools. Keep the coordinator and its keys under a different account. Open the worker from the dedicated login, confirm the account and leave that login active. Orchard never creates accounts or switches users.

1. Upgrade both apps and the agent CLI. Drain the worker before changing mode. Select **Restricted offline jobs only** in Orchard.app and review the trust prompt. Connect with the worker key.
2. Confirm **Restricted offline** in Fleet. Before polling, the worker tests that a child can write its scratch directory and cannot read an adjacent test file. If this fails, it refuses to connect. The worker uses the deprecated macOS `sandbox-exec` tool and system profile support. Compatibility can change between OS releases. Check the worker status after upgrades.
3. In **New job**, select **Require a Restricted offline worker** or use the [agent flag](AGENT.md#run-offline). Jobs wait for the requested mode, including on retries. An older native worker cannot accept a restricted job. A restricted worker refuses a native job even if assigned one.
4. Write results to `$ORCHARD_OUTPUT`. The profile permits writing within the attempt directory, reading system tools and libraries, and reading the one selected dataset. The job gets Apple developer tools from standard locations. Custom worker PATH, GPU scheduling, prebuilt Python environments and network access for commands are unavailable. Supply offline dependencies with your project.

**Use trusted code only.** This mode adds restrictions to processes running as the worker account. It provides no separate login, VM, disk quota or hard memory limit. Any submitter can still request a native job if a native worker shares the coordinator. To require restricted routing for an entire fleet, connect only restricted workers to that coordinator and check queued native jobs before switching. API keys control attribution and management. Readers retain visibility into job details and outputs across the fleet.

## Authentication and security

Submitters can run shell commands as the signed-in worker user. They can access that account's files and network. Use dedicated non-admin worker accounts, restrict access to trusted users and keep private data off worker Macs. Temporary job folders provide no isolation. CPU and memory settings are scheduling reservations.

Use the `Authorization: Bearer` header for API calls. Keep keys out of URLs, command text, project archives and job logs. See [terminal setup](QUICKSTART.md#connect-from-a-terminal) for a prompt that keeps the key out of your command history. **Remember this browser** is on by default. After a successful login, Orchard saves your access key in local storage for this exact dashboard origin (scheme, hostname and port). Refreshes and new tabs in the same browser profile reuse it. Anyone using that profile can act with your permissions, and scripts on this origin can read the key. On shared devices, uncheck the box before signing in for a tab-only session.

**Sign out** removes the saved key and signs out other tabs using it. The key itself remains valid until revoked or rotated. The dashboard forgets a remembered key when the server rejects it as invalid. A temporary outage leaves the saved login intact.

## Revoke or rotate a key

Create a replacement key, switch the client to it and revoke the old key in **Access keys**. For workers, use **Spin down** in Fleet and wait for jobs and uploads to finish first. For agent and submitter keys, **Revoke** cancels queued work and disables automatic retries. Active attempts may finish. **Revoke & stop** also requests an immediate stop. A replacement key with the same name is a separate identity. Upgrading cancels queued jobs with deleted owners. Admin and older unattributed jobs remain eligible. Revoking a worker cancels queued jobs targeted to it. A disconnected worker may continue computing until it reconnects or the command times out.

To rotate the admin key, drain the workers, stop the server, update the key in the coordinator app and start the server again. Keep a backup of the new key. Changing the admin key leaves separately issued keys valid.

## Troubleshooting

- **401 Unauthorized** means the key is missing, invalid or revoked. Confirm the URL and issue a replacement if necessary.
- **403 Forbidden** means the current role cannot perform the action. Use a submitter key to manage jobs and a worker key to connect a Mac.
- **Queued** means the scheduler is waiting. Check the reason in **Jobs** and review the worker's online status, available CPU, memory, GPU support and target.
- **Lost** means a legacy lease expired, a key was revoked during an attempt, or the returning worker no longer reported the attempt. Check for a surviving process or external side effects before retrying.

## Read-only worker resources

Orchard 0.6.4 can reuse prebuilt Python environments and datasets. This option starts empty. An operator provisions resources on each eligible Mac. There is no job API to install into the shared library.

1. Use a dedicated non-admin worker account. Only share data and software appropriate for **every trusted job** on this Mac. Any job can read files accessible to that account, even without selecting a resource.
2. For a dataset, place ordinary files under `/Library/Orchard/datasets/corpus-v1`. For Python, build a venv at its final path, for example `/Library/Orchard/environments/ml-v1`, with `python3 -m venv --copies`. Use an operator-managed base Python and pinned, reviewed packages. Build as a separate unprivileged account with the worker disconnected. Avoid editable installs, external writable imports and system site packages. Verify imports and console tools at that path.
3. Have the administrator finalize the tree. All entries and parent directories must be root-owned, readable by the worker, free of group and other write bits, and unwritable by the worker. Directories must be searchable. Use only directories and regular files. A symlink anywhere disqualifies that resource. A venv needs `pyvenv.cfg`, executable `bin/python` and executable `bin/python3`. Never run submitted installers as root.
4. Connect the worker and check **Fleet** or `orchard-agent.pyz resources`. On connection it checks up to 256 directory entries per category, advertises up to 32 valid names per category and skips trees with over 100,000 descendants each. Name versions explicitly. Use 1–64 ASCII letters, digits, dots, dashes or underscores starting with a letter or digit.
5. Keep each version identical on all participating Macs. Publish changes under a new name and reconnect after draining. The worker rechecks the resource root and Python launch files before use. It does not hash the contents or monitor edits to individual files. Retire old versions after draining and checking queued jobs and retries. Operators manage disk space and removal. R2 retention does not copy or expire local resources.

Read-only reuse protects shared files from ordinary writes. Native commands still run as the logged-in worker user and can access its home directory and network. See [agent examples](AGENT.md#reuse-a-python-environment-or-dataset).

### Protect local project data

Keep coordinator state, backups and credentials outside project roots. The [agent input review](AGENT.md#review-the-selected-inputs-offline) covers directories, ZIP and tar.gz. Names matching `ORCHARD_KEY_FILE`, `ORCHARD_DB` and `ORCHARD_STORAGE_CONFIG` are reserved when configured, including database sidecars. Project checks apply to trusted and untrusted destinations alike. Artifact collection has separate rules. Never write secrets to the output directory.
