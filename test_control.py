import asyncio
import hashlib
import hmac
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.request import Request, urlopen

from orchard import AsyncClient, Client, Job, OrchardError
from test_orchard import Coordinator
from worker import serve


class Controls(Coordinator):
    def dashboard_post(self, path, payload, client=None, site="same-origin"):
        headers = {
            "Authorization": "Bearer " + self.admin.key,
            "Sec-Fetch-Site": "same-origin",
        }
        with urlopen(
            Request(self.url + "/fleet?compact=true", headers=headers)
        ) as response:
            headers["Cookie"] = response.headers["Set-Cookie"].split(";")[0]
        headers.update(
            {
                "Content-Type": "application/json",
                "Sec-Fetch-Site": site,
                "Authorization": "Bearer " + (client or self.admin).key,
            }
        )
        with urlopen(
            Request(self.url + path, json.dumps(payload).encode(), headers)
        ) as response:
            return json.load(response)

    def choose_agents(self, worker, ids, previous=(), client=None, site="same-origin"):
        result = self.dashboard_post(
            f"/dashboard/workers/{worker}/agents",
            {"previous": previous, "agent_ids": ids},
            client,
            site,
        )
        self.assertEqual(result, {"ok": True})

    def test_change_role_preserves_key_and_jobs(self):
        key = self.user.fleet()["key_id"]
        path = f"/dashboard/keys/{key}/role"
        self.admin.call(f"/keys/{key}/untrusted-access", {"allow_untrusted": True})
        running = self.user.run("true")
        lease = self.worker.call(
            "/poll", {"host": "mini", "cpu": 2, "ram": 4, "active": {}}
        )["job"]["lease"]
        own = self.user.run("true")
        other = self.admin.run("true")
        self.user.priority(other, 1)
        self.assertEqual(
            self.dashboard_post(path, {"previous": "submit", "role": "agent"}),
            {"role": "agent"},
        )
        snapshot = self.user.fleet()
        self.assertEqual(
            (snapshot["key_id"], snapshot["role"], snapshot["allow_untrusted"]),
            (key, "agent", True),
        )
        self.assertIn(
            running, self.worker.call("/renew", {"active": {running: lease}})["keep"]
        )
        self.worker.call("/finish/" + running, {"lease": lease, "log": "", "code": 0})
        self.assertEqual(self.user.status(running)["state"], "succeeded")
        self.user.resize(own, cpu=2)
        self.user.priority(own, 4)
        self.rejected(403, self.user.cancel, other)
        self.rejected(403, self.user.priority, other, 3)
        self.rejected(403, self.user.resize, other, ram=3)
        self.admin.cancel(other)
        self.rejected(403, self.user.retry, other)
        self.restart()
        self.assertEqual(self.user.fleet()["role"], "agent")
        self.user.cancel(own)
        rerun = self.user.retry(own)
        self.assertEqual(self.user.status(rerun)["agent"]["id"], key)
        self.dashboard_post(path, {"previous": "agent", "role": "submit"})
        self.user.retry(other)
        self.assertEqual(self.user.fleet()["role"], "submit")

    def test_change_role_admin_and_reservation_guards(self):
        key = self.user.fleet()["key_id"]
        path = f"/dashboard/keys/{key}/role"
        edit = {"previous": "submit", "role": "agent"}
        self.assertTrue(self.admin.fleet(compact=True)["role_changes"])
        self.assertFalse(self.user.fleet()["role_changes"])
        self.rejected(403, self.admin.call, path, edit)
        self.rejected(403, self.dashboard_post, path, edit, site="cross-site")
        for client in (
            self.user,
            self.issue("agent"),
            self.issue("viewer"),
            self.worker,
        ):
            self.rejected(403, self.dashboard_post, path, edit, client=client)
        for role in ("worker", "viewer", "admin", "untrusted_worker"):
            self.rejected(422, self.dashboard_post, path, dict(edit, role=role))
        for k in self.admin.fleet()["keys"]:
            if k["role"] in ("worker", "viewer"):
                self.rejected(
                    404, self.dashboard_post, f"/dashboard/keys/{k['id']}/role", edit
                )
        self.dashboard_post(path, edit)
        self.rejected(409, self.dashboard_post, path, edit)
        worker = self.admin.fleet()["keys"][0]["id"]
        self.choose_agents(worker, [key])
        promote = {"previous": "agent", "role": "submit"}
        self.rejected(409, self.dashboard_post, path, promote)
        self.assertEqual(self.user.fleet()["role"], "agent")
        self.user.run("true", target=worker)
        self.choose_agents(worker, [], [key])
        self.dashboard_post(path, promote)
        self.rejected(422, self.choose_agents, worker, [key])
        self.admin.call("/keys/" + key, method="DELETE")
        self.rejected(404, self.dashboard_post, path, edit)

    def test_dashboard_agent_settings(self):
        node = self.admin.fleet()["keys"][0]
        self.assertFalse(node["agent_reserved"])
        worker = node["id"]
        a = self.issue("agent")
        aid = a.fleet()["key_id"]
        path = f"/dashboard/workers/{worker}/agents"
        self.assertFalse(
            any("/dashboard/" in p for p in self.admin.call("/openapi.json")["paths"])
        )
        self.rejected(403, self.admin.call, path, {"previous": [], "agent_ids": [aid]})
        self.rejected(403, self.choose_agents, worker, [aid], site="cross-site")
        for key in (self.user, a, self.worker, self.issue("viewer")):
            self.rejected(403, self.choose_agents, worker, [aid], client=key)
        self.rejected(404, self.choose_agents, aid, [aid])
        self.choose_agents(worker, [aid])
        self.rejected(409, self.choose_agents, worker, [])
        for other in (worker, aid, "admin", "missing", self.user.fleet()["key_id"]):
            self.rejected(422, self.choose_agents, worker, [aid, other], [aid])
        self.restart()
        for client, allowed in ((self.admin, False), (a, True), (self.user, False)):
            for compact in (True, False):
                k = client.fleet(compact=compact)["keys"][0]
                self.assertTrue(k["agent_reserved"])
                self.assertEqual(k["agent_allowed"], allowed)
                self.assertEqual(
                    k.get("agent_ids"), [aid] if client == self.admin else None
                )
        self.admin.call("/keys/" + aid, method="DELETE")
        replacement = self.issue("agent")
        self.rejected(403, replacement.run, "true", target=worker)
        self.rejected(422, self.choose_agents, worker, [aid], [aid])
        self.choose_agents(worker, [], [aid])
        replacement.run("true", target=worker)

    def test_agent_dispatch(self):
        p = {"host": "cpu", "cpu": 8, "ram": 16, "active": {}, "observations": True}
        target = self.admin.fleet()["keys"][0]["id"]
        a, b, c = [self.issue("agent") for _ in range(3)]
        ids = [client.fleet()["key_id"] for client in (a, b)]
        running = c.run("true", target=target, retries=1, backoff=1)
        lease = self.worker.call("/poll", p)["job"]["lease"]
        pinned = c.run("true", target=target, priority=2)
        free = c.run("true")
        self.choose_agents(target, ids)
        self.assertIn(
            running, self.worker.call("/renew", {"active": {running: lease}})["keep"]
        )
        for job in (pinned, free):
            self.assertIn("Reserved for other agents", c.status(job)["waiting"])
        for client in (self.admin, c, self.user):
            self.rejected(403, client.run, "true", target=target)
        self.worker.call(
            "/finish/" + running,
            {"code": 1, "log": "", "command_failed": True, "lease": lease},
        )
        self.set_clock(int(time.time()) + 10)
        self.assertIn("Reserved for other agents", c.status(running)["waiting"])
        for client, destination in ((a, ""), (b, target)):
            job = client.run("true", target=destination)
            assignment = self.worker.call("/poll", p)["job"]
            self.assertEqual(assignment["id"], job)
            self.worker.call(
                "/finish/" + job, {"code": 0, "log": "", "lease": assignment["lease"]}
            )
            self.rejected(403, self.admin.retry, job, target=target)
        self.assertIsNone(self.worker.call("/poll", p)["job"])
        self.assertEqual(self.issue("worker").call("/poll", p)["job"]["id"], free)
        self.choose_agents(target, [], ids)
        self.assertEqual(self.worker.call("/poll", p)["job"]["id"], pinned)

    def test_agent_selection_preserves_trust(self):
        external = self.admin.call(
            "/keys", {"role": "worker", "untrusted": True, "name": "external"}
        )["id"]
        agent = self.issue("agent")
        self.choose_agents(external, [agent.fleet()["key_id"]])
        self.rejected(422, agent.run, "true", target=external)
        self.rejected(403, agent.run, "true", target=external, sensitive=False)

    def test_revocation_blocks_future_starts(self):
        target = self.admin.fleet()["keys"][0]["id"]
        remote = self.admin.call(
            "/keys", {"role": "worker", "name": "outside", "untrusted": True}
        )
        p = {"host": "ci", "cpu": 4, "ram": 8, "observations": True, "active": {}}
        for role in ("agent", "submit"):
            key = self.admin.call(
                "/keys", {"role": role, "name": "same", "allow_untrusted": True}
            )
            owner = Client(self.url, key["key"])
            path = "/keys/" + key["id"]
            run = owner.run("true", retries=1)
            lease = self.worker.call("/poll", p)["job"]["lease"]
            delayed = owner.run("true", retries=1, backoff=300)
            other = self.worker.call("/poll", p)["job"]
            fail = {"code": 1, "log": "", "command_failed": True}
            self.worker.call("/finish/" + delayed, dict(fail, lease=other["lease"]))
            waiting = [
                delayed,
                owner.run("true"),
                owner.run("true", target=target),
                owner.run("true", target=remote["id"], sensitive=False),
            ]
            same = self.admin.call("/keys", {"role": role, "name": "same"})
            good = Client(self.url, same["key"]).run("true")
            updates = self.admin.wait_updates(waiting[1])
            self.assertEqual(next(updates)["state"], "queued")
            self.assertEqual(self.admin.call(path, method="DELETE"), {"ok": True})
            self.assertEqual([x["state"] for x in updates if x["ended"]], ["cancelled"])
            self.assertEqual(len(self.admin.status(waiting[1])["attempts"]), 1)
            self.rejected(401, owner.fleet)
            for uid in waiting:
                j = self.admin.status(uid)
                self.assertEqual(j["state"], "cancelled")
                self.assertIn("revoked", j["reason"])
                self.assertEqual(j["agent"]["id"], key["id"])
            self.assertIsNone(Client(self.url, remote["key"]).call("/poll", p)["job"])
            self.worker.call("/finish/" + run, dict(fail, lease=lease))
            self.assertEqual(self.admin.status(run)["state"], "failed")
            self.assertEqual(self.worker.call("/poll", p)["job"]["id"], good)
            self.admin.call(
                "/keys/" + same["id"] + "?cancel_active=true", method="DELETE"
            )
            self.assertEqual(self.admin.status(good)["state"], "stopping")
            self.assertEqual(self.admin.status(good)["grace"], 0)

    def test_untrusted_outer_deadline(self):
        t = int(time.time()) + 1
        self.set_clock(t)
        k = self.admin.call(
            "/keys", {"role": "worker", "name": "remote", "untrusted": True}
        )
        client = Client(self.url, k["key"])
        uid = self.admin.run("true", timeout=60, target=k["id"], sensitive=False)
        p = {"cpu": 2, "ram": 4, "active": {}, "host": "remote", "hold_lease": True}
        lease = client.call("/poll", p)["job"]["lease"]
        self.set_clock(t + 60 + 1799)
        p["active"][uid] = {"lease": lease}
        self.assertIn(uid, client.call("/poll", p)["keep"])
        self.set_clock(t + 60 + 1800)
        self.assertFalse(client.call("/renew", {"active": {uid: lease}})["keep"])
        self.assertEqual(self.admin.status(uid)["state"], "lost")

    def test_untrusted_worker_routing(self):
        issue = self.admin.call(
            "/keys", {"role": "worker", "name": "external", "untrusted": True}
        )
        w = Client(self.url, issue["key"])
        target = issue["id"]
        poll = {"host": "mini", "cpu": 4, "ram": 8, "active": {}}
        self.rejected(403, w.fleet)
        self.rejected(403, w.run, "true")
        self.rejected(422, w.call, "/poll", dict(poll, untrusted=False))
        self.rejected(422, self.admin.run, "true", target=target)
        self.rejected(422, self.admin.run, "true", target=target, sensitive=True)
        self.rejected(
            422, self.admin.run, "true", target=target, sensitive=False, restricted=True
        )
        self.rejected(
            422,
            self.admin.call,
            "/jobs",
            {"command": "true", "sensitive": "false", "target": target},
        )
        self.rejected(403, self.user.run, "true", target=target, sensitive=False)
        default = self.user.submit("private")
        self.assertTrue(default.status()["sensitive"])
        self.admin.run("public", sensitive=False)
        self.assertIsNone(w.call("/poll", poll)["job"])
        secret = self.worker.call("/poll", poll)["job"]
        self.assertEqual(secret["id"], default.id)
        self.rejected(403, w.status, default.id)
        self.rejected(
            409,
            w.call,
            "/finish/" + default.id,
            {"lease": secret["lease"], "log": "", "code": 0},
        )
        self.worker.call(
            "/finish/" + default.id, {"lease": secret["lease"], "log": "", "code": 0}
        )
        self.rejected(422, self.admin.retry, default.id, target=target)
        self.rejected(
            422,
            self.admin.call,
            "/jobs/" + default.id + "/retry",
            {"sensitive": False, "target": target},
        )
        self.assertTrue(
            next(k for k in self.user.fleet()["keys"] if k["id"] == target)["untrusted"]
        )

    def test_untrusted_permission_is_rechecked_before_lease(self):
        issue = self.admin.call(
            "/keys", {"role": "worker", "name": "remote", "untrusted": True}
        )
        w = Client(self.url, issue["key"])
        key = self.admin.call(
            "/keys", {"role": "agent", "name": "agent", "allow_untrusted": True}
        )
        agent = Client(self.url, key["key"])
        target = issue["id"]
        path = "/keys/" + key["id"] + "/untrusted-access"
        poll = {"host": "remote", "cpu": 4, "ram": 8, "active": {}}
        self.rejected(403, agent.call, path, {"allow_untrusted": True})
        self.assertTrue(agent.fleet()["allow_untrusted"])
        job = agent.submit("true", target=target, sensitive=False, tags=["private"])
        self.admin.call(path, {"allow_untrusted": False})
        self.assertIsNone(w.call("/poll", poll)["job"])
        self.assertIsNone(self.worker.call("/poll", poll)["job"])
        self.assertTrue(job.status()["waiting"])
        self.admin.call(path, {"allow_untrusted": True})
        task = w.call("/poll", poll)["job"]
        self.assertEqual(task["id"], job.id)
        for field in ("agent", "tags", "input_owner", "name", "priority"):
            self.assertNotIn(field, task)
        self.admin.call(path, {"allow_untrusted": False})
        w.call(
            "/finish/" + job.id,
            {"lease": task["lease"], "log": "\x1b[31mhello", "code": 0},
        )
        self.assertNotIn("\x1b", job.status()["log"])
        self.assertTrue(job.status()["untrusted"])
        self.assertFalse(job.status()["sensitive"])
        self.rejected(403, agent.retry, job.id)
        submitter = self.admin.call(
            "/keys", {"role": "submit", "name": "other", "allow_untrusted": True}
        )
        self.rejected(
            403, Client(self.url, submitter["key"]).retry, job.id, target=target
        )
        self.assertFalse(agent.status(agent.retry(job.id, target=""))["untrusted"])
        self.admin.call("/keys/" + key["id"], method="DELETE")
        self.rejected(401, agent.fleet)

    def test_gpu_reserve_protects_idle_slot_and_counts_active_gpu_once(self):
        poll = {"host": "gpu", "cpu": 24, "ram": 52, "gpu": True, "active": {}}
        self.worker.call("/poll", poll)
        worker = self.user.fleet()["keys"][0]
        path = f"/workers/{worker['id']}/gpu-reserve"
        reserve = {"cpu": 6, "ram": 24}
        self.assertEqual(worker["gpu_reserve"], {"cpu": 0, "ram": 0})
        for client in (
            self.user,
            self.worker,
            self.issue("agent"),
            self.issue("viewer"),
        ):
            self.rejected(403, client.call, path, reserve)
        for bad in (
            {"cpu": 25, "ram": 0},
            {"cpu": 6, "ram": 53},
            {"cpu": -1, "ram": 0},
            {"cpu": True, "ram": 0},
        ):
            self.rejected(422, self.admin.call, path, bad)
        self.assertEqual(self.admin.call(path, reserve), reserve)
        large = self.user.submit(
            "true", cpu=19, ram=43, priority=100, target=worker["id"]
        )
        self.assertIsNone(self.worker.call("/poll", poll)["job"])
        reason = large.status()["waiting"]
        self.assertIn("28 of 52 GiB free for CPU-only jobs", reason)
        self.assertIn("6 CPU reserved for GPU jobs", reason)
        self.assertEqual(self.user.jobs()["jobs"][0]["waiting"], reason)
        gpu = self.user.submit("true", gpu=True, cpu=4, ram=18)
        task = self.worker.call("/poll", poll)["job"]
        self.assertEqual(task["id"], gpu.id)
        state = self.user.fleet()["keys"][0]
        self.assertEqual(state["gpu_reserve"], reserve)
        self.assertEqual(state["gpu_hold"], {"cpu": 2, "ram": 6})
        self.assertEqual(state["used"], {"cpu": 4, "ram": 18, "gpu": 1})
        large.resize(cpu=18, ram=29)
        self.assertIsNone(self.worker.call("/poll", poll)["job"])
        large.resize(cpu=19, ram=28)
        self.assertIsNone(self.worker.call("/poll", poll)["job"])
        large.resize(cpu=18, ram=28)
        self.assertEqual(self.worker.call("/poll", poll)["job"]["id"], large.id)
        self.worker.call(
            "/finish/" + gpu.id, {"lease": task["lease"], "code": 0, "log": ""}
        )
        overflow = self.user.run("true", cpu=1, ram=1)
        self.assertIsNone(self.worker.call("/poll", poll)["job"])
        self.admin.call(path, {"cpu": 0, "ram": 0})
        self.assertEqual(self.worker.call("/poll", poll)["job"]["id"], overflow)

    def test_gpu_reserve_tracks_worker_changes_without_preemption(self):
        p = {"host": "gpu", "cpu": 8, "ram": 16, "active": {}}
        uid = self.user.fleet()["keys"][0]["id"]
        path = f"/workers/{uid}/gpu-reserve"
        reserve = {"cpu": 6, "ram": 12}
        self.rejected(409, self.admin.call, path, reserve)
        self.rejected(404, self.admin.call, "/workers/missing/gpu-reserve", reserve)
        task = self.user.submit("true", cpu=6, ram=12)
        self.worker.call("/poll", dict(p, gpu=True))
        self.admin.call(path, reserve)
        extra = self.user.submit("true", cpu=2, ram=4)
        self.assertIsNone(self.worker.call("/poll", dict(p, gpu=True))["job"])
        self.assertEqual(task.status()["state"], "running")
        self.assertEqual(self.worker.call("/poll", p)["job"]["id"], extra.id)
        node = self.user.fleet()["keys"][0]
        self.assertEqual(node["gpu_hold"], {"cpu": 0, "ram": 0})
        self.assertEqual(node["gpu_reserve"], reserve)
        self.worker.call("/poll", dict(p, gpu=True, cpu=4, ram=8))
        self.assertEqual(self.user.fleet()["keys"][0]["gpu_hold"], {"cpu": 4, "ram": 8})

    def test_global_queue_position_follows_dispatch_scan(self):
        first = self.user.submit("echo first", cpu=7, tags=["large"])
        next_job = self.user.submit("echo second", tags=["small"])
        other = self.user.submit("echo third", priority=4, retries=1, backoff=120)
        page = self.user.jobs(tag="small", limit=1)["jobs"][0]
        self.assertEqual((page["queue_position"], page["queue_size"]), (3, 3))
        fleet = {j["id"]: j for j in self.user.fleet()["jobs"]}
        self.assertEqual(fleet[first.id]["queue_position"], 2)
        self.assertEqual(other.status()["queue_position"], 1)
        first.priority(10)
        policy = {
            "host": "mini",
            "cpu": 6,
            "ram": 8,
            "active": {},
            "observations": True,
        }
        task = self.worker.call("/poll", policy)["job"]
        # The highest priority job cannot fit, so the next compatible job starts.
        self.assertEqual(task["id"], other.id)
        self.assertNotIn("queue_position", other.status())
        self.worker.call(
            "/finish/" + other.id,
            {"lease": task["lease"], "code": 1, "log": "", "command_failed": True},
        )
        delayed = other.status()
        self.assertIn("Retry in", delayed["waiting"])
        self.assertNotIn("queue_position", delayed)
        self.assertEqual(delayed["queue_size"], 2)
        self.assertEqual(next_job.status()["queue_position"], 2)
        first.cancel()
        self.assertEqual(next_job.status()["queue_position"], 1)
        self.assertEqual(self.worker.call("/poll", policy)["job"]["id"], next_job.id)

    def test_capacity_and_resize_before_dispatch(self):
        first = self.user.run("true", ram=5, cpu=2)
        p = {"host": "mini", "cpu": 6, "ram": 8, "active": {}}
        self.assertEqual(self.worker.call("/poll", p)["job"]["id"], first)
        agent = self.issue("agent")
        pending = agent.submit("true", ram=4, cpu=4)
        self.assertIsNone(self.worker.call("/poll", p)["job"])
        reason = pending.status()["waiting"]
        self.assertIn("4 GiB requested, 3 of 8 GiB free", reason)
        self.assertEqual(agent.jobs()["jobs"][0]["waiting"], reason)
        self.assertEqual(agent.fleet()["jobs"][0]["waiting"], reason)
        self.rejected(403, self.issue("agent").resize, pending.id, ram=3)
        self.rejected(403, self.issue("viewer").resize, pending.id, ram=3)
        self.rejected(422, pending.resize, ram=0)
        self.rejected(422, pending.resize)
        self.assertIn("5 CPU requested", pending.resize(cpu=5)["waiting"])
        self.assertEqual(
            pending.resize(ram=3, cpu=4)["waiting"], "Waiting for next poll"
        )
        j = self.worker.call("/poll", p)["job"]
        self.assertEqual((j["id"], j["cpu"], j["ram"]), (pending.id, 4, 3))
        self.rejected(409, pending.resize, cpu=1)

    def test_live_chunks_keep_cursor_and_filters(self):
        uid = self.user.run("echo")
        p = {"host": "mini", "cpu": 1, "ram": 2, "active": {}}
        lease = self.worker.call("/poll", p)["job"]["lease"]
        p["active"][uid] = {"lease": lease, "log": "Downloading project"}
        self.worker.call("/poll", p)
        page = self.user.log_page(uid)
        self.assertEqual(page["chunks"], ["Downloading project"])
        self.assertTrue(page["tail_only"])
        self.assertEqual(page["records"], [])
        self.assertEqual(page["next"], 0)
        self.assertEqual(self.user.log_page(uid, after=page["next"])["chunks"], [])
        self.assertNotIn("chunks", self.user.log_page(uid, records_only=True))
        self.assertNotIn("chunks", self.user.log_page(uid, q="foo"))
        self.assertNotIn("chunks", self.user.log_page(uid, warnings_only=True))
        self.worker.call(
            f"/jobs/{uid}/logs",
            {
                "lease": lease,
                "offset": 0,
                "records": [{"time": time.time(), "text": "actual output"}],
            },
        )
        page = self.user.log_page(uid)
        self.assertFalse(page["tail_only"])
        self.assertEqual(page["chunks"], ["actual output"])
        self.assertEqual(self.user.log_page(uid, after=page["next"])["chunks"], [])

    def start_worker(self):
        stop = threading.Event()
        policy = {
            "cpu": 2,
            "ram": 4,
            "gpu": False,
            "host": "Test",
            "path": "/bin:/usr/bin",
        }
        thread = threading.Thread(
            target=serve, args=(policy, self.worker, stop, threading.Event(), 0.25)
        )
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(stop.set)

    def until(self, fn, timeout=12):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = fn()
            if result:
                return result
            time.sleep(0.12)
        self.fail("Timed out waiting for coordinator")

    def test_retries_logs_async(self):
        job = self.user.submit(
            'echo "try $ORCHARD_ATTEMPT"; if [ "$ORCHARD_ATTEMPT" = 1 ]; then exit 3; fi; python3 -c "print(12345678*0+1);print(50000*chr(65))"; echo end',
            retries=1,
            backoff=1,
            tags=["train"],
        )
        self.start_worker()
        self.until(lambda: job.status()["ended"])
        status = job.status()
        self.assertEqual(status["state"], "succeeded", status["log"][-100:])
        self.assertEqual(status["attempts"][0]["failure"]["phase"], "execution")
        self.assertEqual([a["code"] for a in status["attempts"]], [3, 0])
        self.assertGreaterEqual(status["started"] - status["attempts"][0]["ended"], 1)
        first = self.user.log_page(job.id, limit=1)
        self.assertTrue(first["more"])
        rest = list(job.logs(after=first["next"]))
        self.assertGreater(len("".join(r["text"] for r in rest)), 50000)
        self.assertEqual(next(iter(job.logs(q="try 1")))["attempt"], 1)
        self.assertEqual(list(job.logs(after=rest[-1]["id"])), [])

        async def check():
            client = AsyncClient(self.url, self.user.key)
            handle = client.job(job.id)
            self.assertEqual((await handle.wait())["state"], "succeeded")
            self.assertEqual(
                [r async for r in handle.logs(after=first["next"], follow=True)], rest
            )
            self.assertEqual(await handle.artifacts(), [])
            self.assertEqual((await client.jobs(tag="train"))["total"], 1)
            copy = await handle.retry()
            await copy.kill()

        asyncio.run(check())

    def test_grace_and_metrics(self):
        self.start_worker()
        job = self.user.submit(
            'echo private > "$ORCHARD_OUTPUT/checkpoint"; '
            "trap 'echo checkpoint; exit 0' TERM; echo ready; while true; do sleep 1; done"
        )
        self.until(lambda: job.processes())
        self.assertGreater(job.metrics()["samples"][-1]["rss"], 0)
        # The metrics poll can finish before the journal's first batch.
        self.until(lambda: list(job.logs(q="ready")))
        job.terminate(5)
        self.until(lambda: job.status()["ended"])
        self.assertEqual(job.status()["state"], "cancelled")
        self.assertIn("checkpoint", job.status()["log"])
        self.assertFalse(job.status()["output"])
        self.assertTrue(job.metrics()["samples"])
        hard = self.user.submit("trap '' TERM; echo ready; sleep 40", retries=2)
        self.until(lambda: "ready" in hard.status()["log"])
        hard.terminate(30)
        self.until(lambda: hard.status()["state"] == "stopping")
        hard.kill()
        self.until(lambda: hard.status()["ended"], 5)
        self.assertEqual(hard.status()["state"], "cancelled")
        self.assertEqual(hard.status()["attempt"], 1)

    def test_priority_history_errors(self):
        viewer = self.issue("viewer")
        first = self.user.submit("echo low", tags=["abc"])
        second = self.user.submit("echo high", tags=["abcd"])
        second.priority(70)
        self.assertEqual(self.user.jobs(tag="abc")["total"], 1)
        self.assertEqual(self.user.jobs(q="HIGH")["jobs"][0]["id"], second.id)
        self.assertEqual(self.user.jobs(limit=1, offset=1)["jobs"][0]["id"], first.id)
        take = self.worker.call(
            "/poll", {"cpu": 2, "ram": 4, "host": "Mac", "active": {}}
        )["job"]
        self.assertEqual(take["id"], second.id)
        self.rejected(409, second.priority, 1)
        self.rejected(403, viewer.priority, first.id, 1)
        self.rejected(403, viewer.webhook)
        with self.assertRaises(OrchardError) as err:
            viewer.status("missing")
        self.assertEqual(err.exception.kind, "not_found")
        err.exception.close()
        self.rejected(422, self.user.run, "echo", tags=["<bad>"])
        self.assertEqual(Job.from_id(second.id, viewer).status()["priority"], 70)
        path = f"/jobs/{second.id}/logs"
        batch = {
            "offset": 0,
            "lease": take["lease"],
            "records": [{"time": time.time(), "text": "sample"}],
        }
        self.rejected(409, self.issue("worker").call, path, batch)
        for _ in range(2):
            self.worker.call(path, batch)
        self.assertEqual(len(list(second.logs())), 1)
        self.assertIn("security", viewer.call("/openapi.json")["paths"]["/jobs"]["get"])

    def test_history_beyond_fleet_and_stream_resume(self):
        oldest = self.user.submit("echo oldest", tags=["archive"])
        oldest.cancel()
        for _ in range(101):
            self.user.submit("true").cancel()
        self.assertNotIn(oldest.id, [j["id"] for j in self.user.fleet()["jobs"]])
        self.assertEqual(
            self.user.jobs(state="finished", offset=100)["jobs"][-1]["id"], oldest.id
        )
        self.assertEqual(self.user.jobs(q="oldest", tag="archive")["total"], 1)
        job = self.user.submit("echo beginning; sleep 2; echo ending")
        self.start_worker()
        stream = job.logs(follow=True)
        first = next(stream)
        self.assertEqual(first["text"], "beginning\n")
        self.assertIsNone(job.status()["ended"])
        stream.close()
        self.assertEqual(
            [r["text"] for r in job.logs(follow=True, after=first["id"])], ["ending\n"]
        )

    def test_signed_webhook(self):
        received = []

        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                received.append((body, self.headers))
                self.send_response(500 if len(received) == 1 else 204)
                self.end_headers()

        endpoint = HTTPServer(("127.0.0.1", 0), Receiver)
        self.addCleanup(endpoint.server_close)
        self.addCleanup(endpoint.shutdown)
        threading.Thread(target=endpoint.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{endpoint.server_port}/events"
        secret = os.urandom(24).hex()
        self.rejected(403, self.user.configure_webhook, url, secret)
        self.rejected(422, self.admin.configure_webhook, "http://example.com", secret)
        self.admin.configure_webhook(url, secret)
        job = self.user.submit("echo")
        job.kill()
        self.until(lambda: len(received) == 2)
        body, headers = received[1]
        stamp = headers["Orchard-Timestamp"]
        uid = headers["Orchard-Event-Id"]
        expected = hmac.new(
            secret.encode(), f"{stamp}.{uid}.".encode() + body, hashlib.sha256
        ).hexdigest()
        self.assertEqual(headers["Orchard-Signature"], "sha256=" + expected)
        self.assertEqual(received[0][1]["Orchard-Event-Id"], uid)
        self.assertEqual(json.loads(body)["id"], job.id)
        self.until(
            lambda: self.admin.webhook()["deliveries"][0]["status"] == "delivered"
        )
        self.admin.disable_webhook()
        self.assertIsNone(self.admin.webhook()["url"])
