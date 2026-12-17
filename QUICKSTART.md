# Run your first job

Orchard sends a command to a worker in your fleet. You can close the browser, return later and find the job in **Jobs**.

For Ubuntu, follow [Linux setup](ACCESS.md#connect-a-linux-worker). For commands requiring a particular OS, select that worker in **Machine**.

## Connect a Mac

In **Fleet**, choose **Add worker**. Give the worker a name and paste its one-time key into the Orchard worker app. Enter the coordinator address shown below and click **Connect**.

```text
http://127.0.0.1:8787
```

If the address uses localhost or a loopback IP, it works on this Mac only. To connect another Mac, [enable HTTPS](COORDINATOR.md#network-access) and open the dashboard at its network address. See [worker setup and access keys](ACCESS.md) for permissions.

## Submit a command

Choose **New job**, leave the defaults in place and paste this into **Bash command**. Select **Queue job**.

```bash
echo "Hello from $(hostname)"
echo "Job $ORCHARD_JOB_ID" > "$ORCHARD_OUTPUT/result.txt"
```

Open **Jobs** and select the job. If it stays queued, look for the reason beside its state. Expand **Processes** on longer jobs or use **Browse logs** to search output. When the job succeeds, download the ZIP or select `result.txt` under **R2 files**.

## Connect from a terminal

You can use the REST API with curl alone. Ask an admin for a **Submitter** key. In Bash, the following command prompts for it without saving it in shell history.

```bash
export ORCHARD_URL="http://127.0.0.1:8787"
read -rsp 'Submission key: ' ORCHARD_KEY
echo
export ORCHARD_KEY
curl -sS "$ORCHARD_URL/fleet" -H "Authorization: Bearer $ORCHARD_KEY"
```

Use the same environment for [Python](JOBS.md#start-a-job-and-reattach), [async Python](JOBS.md#async-python-and-errors) and the [CLI](JOBS.md#cli). For a list of HTTP requests, see the [API reference](HTTP.md).

## Keep a copy

**Save offline** downloads a single HTML file with the guides, examples and API schema. It contains the coordinator address used in the examples. Keys, credential settings and job data are excluded. Open it in a browser to search without a network connection. Running commands still requires a reachable coordinator.
