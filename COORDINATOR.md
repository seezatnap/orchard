# Orchard Coordinator for Mac

## Rolling updates

In 0.6.20, the pill next to Orchard shows the running coordinator. Each machine shows its last reported worker engine. A blank report means an older worker or a pending first heartbeat. These versions come from workers, so they cannot prove what an untrusted host is running.

The coordinator checks [GitHub Releases](https://github.com/seezatnap/orchard/releases) at startup and hourly over HTTPS. Only public release metadata is requested. No keys, job data or fleet identifiers are sent. The pill links to Releases and shows a newer stable version when available. Network failures leave dispatch running. For terminal and Docker deployments set ORCHARD_CHECK_UPDATES=0 to skip automatic discovery.

On 0.6.29 and later, sign in as admin and choose **Check for updates** beside the version. On small screens or when an update is available, use the circular arrow. The result shows the latest stable version and check time, or explains why discovery failed. Checking never installs anything. Automatic discovery retries failures after five minutes. Choose **Update** separately to install.

If a Mac on 0.6.27 or 0.6.28 shows **GitHub check unavailable**, use the [one-time recovery steps](OPERATIONS.md#recover-mac-release-checks) to install 0.6.29.

**Update a worker** · Install 0.6.20 or newer once on each machine. When a newer compatible release is available, administrators can choose **Queue update** in Fleet. The coordinator holds new assignments for that machine, renews running leases and waits for jobs and uploads to finish. Other machines keep working. A queued or draining request can be cancelled. Once installation starts, wait for a fresh version report. If verification fails, check connectivity to GitHub and retry. Clear the failure to resume the old worker.

This updates the Python job engine under the existing worker account. The local launcher, Keychain, account, GPU settings and service stay in place. The coordinator stores the selected version and digest. After a worker restart the launcher may need to fetch the pinned engine again. Worker downloads use GitHub's public release metadata and check the pinned SHA-256 independently. Restricted workers and root processes cannot switch engines. Set ORCHARD_WORKER_UPDATES=0 in the worker process environment to disable managed updates. Use the [manual updater](OPERATIONS.md#upgrade-from-an-earlier-release) for app or service changes.

**Spin down one worker** · In Fleet, select **Spin down** on a machine. It stays connected and finishes jobs and uploads. Its card shows how many jobs are running, stopping or awaiting reconnection. Wait for all three counts to reach zero before removing it. Check the queue first because revoking a key cancels jobs pinned to that worker. Choose **Resume** to allow assignments again. This setting survives a restart and works with older workers.

**Drain fleet** pauses new assignments across all machines. Agents can still submit jobs. Running work and uploads continue. **Resume dispatch** or a coordinator restart clears the fleet pause. Machines you spun down individually stay paused.

### Update the coordinator

**Starting with a coordinator already on 0.6.27**, the dashboard can restart it during protected jobs. The updater in 0.6.25 and 0.6.26 still waits for the entire fleet to become idle. For the first move from 0.6.26, see the [one-time live upgrade](OPERATIONS.md#one-time-live-upgrade-from-0626). Standalone Python and Docker servers use manual upgrades.

1. As an admin, choose **Update** beside the version and confirm. Leave the workers running. Keep **Orchard Coordinator.app** in a writable folder on Apple silicon, with the database outside the app.
2. Dispatch continues during download and verification of the GitHub release, SHA-256, app identity, version and ad-hoc code signature. This trusts the GitHub release publisher.
3. Orchard pauses new assignments. The banner counts protected jobs and resumable worker uploads separately from any blockers. A job can keep running if its worker negotiated lease recovery and its result backend is recorded. Orchard waits for older workers to finish fetching inputs, incompatible jobs to finish, stop requests to resolve and non-resumable uploads to clear. A source upload abandoned by a client can delay restart until cleanup. **Cancel update** removes the update pause before installation. Independent pauses remain in effect.
4. When safe, the coordinator briefly goes offline to back up SQLite, replace the app and relaunch. Workers continue executing commands and hold results locally during the outage. Running attempts retain their worker, lease, reservation, storage backend and attempt number. Submissions accepted before the restart stay queued. While the server is down, new requests may fail. Check job history before resubmitting.
5. Check the top bar for the new version. Workers reconnect and dispatch resumes, except on machines spun down individually. If the dashboard takes time to reconnect, check the Mac for Keychain prompts and startup errors. Database size, disk speed and prompts affect downtime.

Keep the original worker processes and storage configuration in place. Normal command timeouts, untrusted worker deadlines and cancellation still apply. Worker crashes can lose unsent results. Use the [idle option](HTTP.md#versions-and-maintenance) if a future release requires all work to finish before migration.

The previous app stays alongside the new one with a `.before-VERSION` suffix. The private SQLite snapshot is beside the database with a `.before-VERSION-` suffix and a random identifier. Keep both until you verify the upgrade. If macOS rejects the launch command, Orchard restores the previous app. If the new app opens but cannot start its server, check its Activity tab and Keychain access on the Mac before considering a manual restore.

## Enroll external workers

Upgrade the coordinator to 0.6.19 before creating any [untrusted worker key](ACCESS.md#untrusted-workers). Wait for every worker to finish and check queued jobs and transfers before restarting. Back up the coordinator database and retain the previous app. Verify the new version and `worker_trust` in the fleet response before enrolling the external host. Only intentionally enabled agent and submit keys can opt into untrusted dispatch. Administrators can always opt in.

The coordinator hosts the web dashboard, job scheduler and API in a single Mac app. The separate Orchard worker runs jobs. You can run both apps on one machine or use a dedicated coordinator.

The packaged build includes the Python runtime, dependencies and dashboard. It requires macOS 13 or later on the matching architecture. The local release is ad-hoc signed and has no notarization.

## First launch

1. Open **Orchard Coordinator.app** from the release folder or unzip **Orchard-Coordinator-Mac.zip** and move the app to Applications.
2. In **Server**, keep **This Mac only** for a local installation and choose a port. The default address is `http://127.0.0.1:8787`. If another service uses the port, choose a different one.
3. Orchard generates an admin key on first launch. You can paste a previous admin key instead. Keep a private backup of your key. **Save** stores the settings in the macOS login Keychain. **Start Server** also saves them.
4. In **Storage**, keep the default database or choose an existing Orchard database. Choose local ZIPs or [configure R2](#cloudflare-r2).
5. Click **Start Server**, wait for **Running**, click **Copy key**, then **Open Dashboard**. Paste the key into the dashboard. The key is never part of the URL. Copying it places it on your system clipboard.
6. Use **Add worker** in the dashboard to issue a worker key. On Ubuntu, follow [Linux setup](ACCESS.md#connect-a-linux-worker). On macOS, connect the separate worker app with the displayed address and its own worker key. For other machines, see [Network access](#network-access).

The **Activity** tab shows recent server events, connected workers and running and queued job counts. Use the sprout above a server bar in the menu bar to check fleet counts, bring the coordinator back or open the dashboard. The sprout with a stem controls the worker. Closing the window leaves the coordinator running. **Stop Server** or quitting the app closes the listener. Stop the server to edit its settings. **Restart** relaunches the same configuration.

**Start server when this app opens** applies to subsequent app launches. The app does not install a system service. Keep the user logged in. The optional sleep setting suppresses idle system sleep during service. A closed laptop lid, power loss or logout can still interrupt work. Drain workers before a long shutdown to avoid lost jobs.

## Job controls

Use **Jobs** for full history, filters, resource graphs and timestamped logs. Admins can configure signed completion notifications in **Jobs → Webhook**. See [Job management](JOBS.md) for access, retention and API examples. Upgrade both the coordinator and the worker app to 0.5 to enable all controls.

## Reserve a worker for agents

In the admin dashboard, open **Fleet → Choose agents** on the machine. **All agents** is the default for existing and new workers. Choose **Selected agents only**, check one or more Agent keys and select **Save access**. Use **Access keys** to create Agent keys first. Restore **All agents** to release the worker.

Only checked keys can start jobs there, including retries. This excludes administrator and submitter jobs. Unpinned jobs can still run on other eligible workers. Orchard rejects new requests targeting a reserved worker without access and explains why. Already queued jobs pinned to it wait for access. Running attempts and uploads continue. Spin down, worker trust and GPU capacity rules still apply.

Selections persist across restarts and follow key IDs. Replacing a key with another of the same name does not transfer access. If you revoke the last selected key, the worker stays reserved until you change the selection. Only the admin dashboard provides this control. A coordinator older than 0.6.27 cannot enforce reservations.

## Reserve capacity for GPU jobs

In coordinator 0.6.18, sign in as an admin and choose **Fleet → Set GPU reserve** on a GPU worker. Enter CPU cores and host memory in GiB, then choose **Save reserve**. The coordinator stores these settings per worker ID across restarts. Existing workers need no software change. Both values default to zero. To disable a reserve, choose **Edit GPU reserve** and set both values to zero.

For example, on a worker offering 24 CPU cores and 52 GiB, a reserve of 6 cores and 24 GiB leaves at most 18 cores and 28 GiB for CPU-only jobs. A GPU job requesting 4 cores and 18 GiB fits even when those CPU-only slots are full. It consumes part of the reserve. GPU jobs may also use additional free capacity. The reserve applies even with an empty GPU queue, so an oversized CPU-only job pinned to this worker can wait indefinitely.

Changes affect future dispatches. Running jobs continue, so you may need to wait for capacity to free up. Disabling GPU work suspends the reserve. Reducing worker capacity caps the effective reserve until capacity increases. These scheduling limits do not enforce RAM usage or reserve video memory.

## Network access

For other devices, select **Network · HTTPS**. Enter a DNS hostname or IPv4 address without the port, supply the matching PEM certificate chain and private key, and enter the passphrase if needed. Choose the listening port separately. Use a certificate trusted by all clients, including the workers. Orchard reads the files at startup and keeps their paths in Keychain. Leave them in place and restart after certificate renewal.

This mode listens on all IPv4 interfaces on the selected port. Configure DNS and the Mac firewall for your deployment. Share only the displayed HTTPS address and issue separate worker, viewer and submission keys. You can instead keep the coordinator on loopback behind a separately managed HTTPS proxy on the same Mac.

Submission and admin keys allow shell commands to run with the worker account's permissions. Use dedicated worker accounts. Protect the coordinator's account, Keychain, databases and backups. Review [the trust boundary](OPERATIONS.md) before connecting other machines.

## Cloudflare R2

In **Storage**, select **Cloudflare R2**, then enter the account ID, private bucket name, access key ID and secret access key. Choose the same bucket as any existing R2-backed database. **Test Connection** uploads, checks and deletes a temporary 32-byte object. It leaves the server stopped. The advanced endpoint and signing region fields are optional for a standard R2 account.

Choose **Copy CORS policy** after setting your dashboard hostname and port. Paste the policy into the bucket's CORS settings in Cloudflare to enable browser uploads. If you use a separate reverse proxy, replace the origin in that policy with the actual browser origin. The app does not create buckets, provision credentials or change bucket settings.

Scroll to **Storage limits** to customize maximum file size, maximum job output, total tracked storage and retention. Shorter retention also applies to previously uploaded, unpinned results. Review [R2 setup, lifecycle and downloads](R2.md).

## Existing installations and backups

The app uses `~/Library/Application Support/Orchard Coordinator/orchard.db` by default. It does not import files from the source folder on its own. To reuse an earlier coordinator, drain workers, stop the original server and back up the database with any adjacent SQLite WAL files. Choose **Storage → Existing…** and select the existing `orchard.db`. The app opens it in place and applies schema updates. **Folder…** uses a file named `orchard.db` in the chosen folder. Keep SQLite on a local filesystem.

Enter the previous admin key if you want to preserve admin access. Worker and submission keys are tied to the database. Enter any R2 settings separately. The app does not read `.admin`, `.env` or `.env.r2` from the terminal setup. Only one server should use a given database. The coordinator app takes an exclusive lock against other app instances. The command-line and Docker deployments remain independent.

## Build and test

From the source root on macOS with Apple Command Line Tools and Python 3.12 installed, run the following. Building downloads locked dependencies into a dedicated virtual environment.

```sh
PYTHON=python3.12 bash "Build Coordinator.command"
```

The build creates `build/coordinator/Orchard Coordinator.app` and `Orchard-Coordinator-Mac.zip`. The helper is bundled with PyInstaller. The build uses the host CPU architecture. For Swift-only development after a full build, pass `--reuse-engine`. Rebuild the engine whenever the server, storage, dependencies or web assets change.

Run packaged-server checks from a development environment with the test dependencies installed. They start temporary listeners, including a short-lived HTTPS listener, and use temporary SQLite databases and an S3 emulator.

```sh
.venv/bin/python -m pip install -r requirements.lock -r requirements-test.lock
.venv/bin/python coordinator/test_engine.py "build/coordinator/Orchard Coordinator.app/Contents/MacOS/orchard-server" -v
```
