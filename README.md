# Orchard

**One queue for the machines you already have.** Send a build to your Linux box, run a Metal experiment on a Mac, or let a coding agent queue a batch of jobs while you close your laptop. Come back to the logs, resource graphs and files in one self-hosted dashboard.

[Download Orchard](https://github.com/seezatnap/orchard/releases/latest) · [Quick start](QUICKSTART.md) · [Agent CLI](AGENT.md) · [Python SDK](JOBS.md) · [HTTP API](HTTP.md) · [Upgrades](#upgrades)

![Orchard dashboard showing a Mac rendering previews, a Linux server building a release and a GPU workstation training a classifier](docs/fleet.png)

## From a command to a result

Run a single coordinator on a Mac or server. Workers connect outbound, pick up jobs that fit their available resources and return results. The dashboard, CLI and Python SDK all use the same API.

| What you want to do | How Orchard handles it |
| --- | --- |
| **Use a particular machine** | Choose a worker by ID or let the scheduler match CPU, memory and GPU requests. Reserve CPU and host memory for GPU work. |
| **Hand work to an agent** | Issue a named key per agent. Package a directory, check C++ includes, install Python dependencies and get structured failure details. |
| **Check a long run** | Follow logs, inspect the process tree, track memory against the reservation, or wait for a result in one HTTP request. |
| **Pick up tomorrow** | Reattach by job ID, download output, or rerun with retained inputs. Keep ZIPs locally or put large projects and individual files in a private Cloudflare R2 bucket. |

## First job on a Mac

1. **Start the coordinator.** Download [Orchard Coordinator](https://github.com/seezatnap/orchard/releases/latest/download/Orchard-Coordinator-Mac.zip). Open the app, generate an admin key, choose **Start Server** and open the dashboard. The default is [localhost on port 8787](http://127.0.0.1:8787).
2. **Connect a worker.** Choose **Fleet → Add worker**. Enter the address and one-time worker key in [Orchard for Mac](https://github.com/seezatnap/orchard/releases/latest/download/Orchard-Mac.zip). Set your limits, review the shell access warning and click **Connect**.
3. **Choose New job** and run the command below. Open the job to see which machine ran it and download the result.

```bash
uname -sm | tee "$ORCHARD_OUTPUT/machine.txt"
```

The Mac downloads target Apple silicon and macOS 13+. They are ad-hoc signed and macOS may block them. You can [build the apps from source](OPERATIONS.md#first-run-from-terminal). The Mac worker needs Python 3.9+ and Apple Command Line Tools.

**Other setups** · [Linux CPU worker](ACCESS.md#connect-a-linux-worker) · [Terminal coordinator](OPERATIONS.md#first-run-from-terminal) · [Docker and HTTPS](OPERATIONS.md#https-deployment) · [Private R2 storage](R2.md)

## Close the terminal. Keep the job.

Download the [standalone agent CLI](https://github.com/seezatnap/orchard/releases/latest/download/orchard-agent.pyz). Create an **Agent** key in **Access keys**. In Bash, use a hidden prompt so the key stays out of your shell history.

```bash
export ORCHARD_URL=http://127.0.0.1:8787
read -rsp 'Agent key: ' ORCHARD_KEY && echo
export ORCHARD_KEY

python3 orchard-agent.pyz resources
python3 orchard-agent.pyz submit 'uname -sm > "$ORCHARD_OUTPUT/machine.txt"'
```

Save the returned job ID. From a source checkout with the same environment, you can reconnect in a separate Python process.

```python
from orchard import Job

job = Job.from_id("YOUR_JOB_ID")
result = job.wait()
print(result["state"], result["code"])
if result["output"]:
    job.download("results.zip")
```

For larger runs, [upload a project once](AGENT.md), [reuse an artifact](AGENT.md#reuse-a-result-in-another-job) or [stream progress over HTTP](HTTP.md#wait-for-results). The dashboard’s **Docs** tab includes the guides, API schema and an offline download.

## What to trust

**Native jobs run shell commands as the worker account.** Use dedicated non-admin accounts, trusted submitters and a private network with HTTPS between machines. Agent keys can read fleet logs and results. CPU and memory requests reserve capacity. They do not enforce hard limits.

Jobs are sensitive by default. An [untrusted worker](ACCESS.md#untrusted-workers) only receives a job if an authorized submitter explicitly selects it and marks the job non-sensitive. Its operator can read every input and falsify outputs. Keep secrets and private code off those hosts.

## Upgrades

**Access keys** · Admins can [switch between Submitter and Agent](ACCESS.md#change-a-key-role) without rotating credentials or stopping jobs.

**Worker reservations** · In the admin dashboard, choose **Fleet → Choose agents** on a worker. Leave it open to all agents or [reserve it for selected Agent keys](COORDINATOR.md#reserve-a-worker-for-agents). Running jobs continue.

**From Fleet** · Version pills show the coordinator and worker engines. Orchard checks GitHub hourly. Admins can also choose **Check for updates** beside the version without pausing jobs. On [Mac coordinators](COORDINATOR.md#update-the-coordinator) running 0.6.27 or later, **Update** backs up and restarts the coordinator while protected jobs keep running. Choose **Queue update** to switch a worker after jobs and uploads finish. Use **Spin down** on one machine to keep it online without taking new jobs, or **Drain fleet** to pause assignments across the fleet. See [first upgrade options](OPERATIONS.md#upgrade-from-an-earlier-release) for earlier versions.

**From a terminal** · Pick a [release](https://github.com/seezatnap/orchard/releases) and use the [updater](upgrade.py) from a reviewed checkout. Without `--apply` it downloads and verifies a single asset in the current directory. Workers need no GitHub credentials.

```bash
python3 upgrade.py agent 0.6.29
```

For an existing installation, [follow the upgrade checklist](OPERATIONS.md#upgrade-from-an-earlier-release). Upgrade the coordinator first, then drain and upgrade one worker at a time. Keep the previous apps and a database backup until you’ve confirmed the fleet is online.

[Operations and testing](OPERATIONS.md) · [Worker permissions](ACCESS.md) · [Coordinator setup](COORDINATOR.md) · [Publishing a release](RELEASING.md)
