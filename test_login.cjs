/* Run with node --test test_login.cjs. Exercise the dashboard's sign-in handlers
   using isolated documents with one shared storage area and a fake /fleet. */
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const source = require("node:fs").readFileSync(__dirname + "/ui.js", "utf8");
const key = "orchard.accessKey.v1";
async function tab(storage, status = 200) {
  const elements = {};
  const events = {};
  const calls = [];
  const delays = [];
  const element = id => elements[id] ??= {
    hidden: true, checked: true, value: "", classList: {remove(){}, add(){}, toggle(){}}
  };
  let reloads = 0;
  const context = vm.createContext({
    localStorage: {
      getItem: k => storage.get(k),
      setItem: (k, v) => storage.set(k, v),
      removeItem: k => storage.delete(k),
    },
    window: {addEventListener(name, callback) {events[name] = callback;}},
    document: {getElementById: element, addEventListener(name, fn){(events['document:'+name]??=[]).push(fn);}},
    location: {hash:"#docs", reload(){reloads++;}},
    OrchardDocs: {open(){}},
    setInterval(){},
    setTimeout(fn, ms) { delays.push(ms); fn(); },
    fetch: async (path, options) => {
      calls.push([path,options.headers.Authorization]);
      const code = Array.isArray(status) ? status.shift() : status;
      return {ok: code === 200, status:code, headers: new Map(), json: async () => {
        if (code >= 500) throw Error("empty gateway response");
        return {admin:true};
      }};
    },
  });
  vm.runInContext(source, context);
  await new Promise(resolve=>setImmediate(resolve));
  return {calls, delays, element, events, context, get reloads(){return reloads;},
    async login(remember = true) {
      element("secret").value = " example ";
      element("remember").checked = remember;
      await element("login").onsubmit({preventDefault(){}});
    }};
}
test("worker agent selection is admin-only and requires an explicit choice to reopen", async () => {
  const {context, element} = await tab(new Map());
  const k = {role:"worker", id:"abc", name:"GPU", agent_ids:[], agent_reserved:false, agent_allowed:true};
  const fleet = {admin:true,keys:[k,{role:"agent",name:"A <B>",id:"a"},{role:"submit",name:"other",id:"b"}]};
  assert.match(context.agentAccess(k,fleet), /All agents.*Choose agents/);
  assert.equal(context.agentAccess(k,{admin:false}), "");
  Object.assign(k,{agent_ids:["a"],agent_allowed:false,agent_reserved:true});
  assert.match(context.agentAccess(k,fleet), /A &lt;B&gt;/);
  assert.equal(context.agentAccess(k,{admin:false}), "<small>Reserved for other agents</small>");
  vm.runInContext('data = '+JSON.stringify(fleet),context);
  assert.match(context.targets(), /value="abc" disabled .*Reserved for other agents/);
  assert.throws(() => context.confirmHost("abc",true,false),/reserved for other agents/);
  element("modal").showModal = () => {};
  element("modal").close = () => {};
  element("allAgents").checked = false;
  element("agentChoices").querySelectorAll = () => [];
  const calls = [];
  context.api = async (path,body) => calls.push([path,JSON.parse(JSON.stringify(body))]);
  context.refresh = () => {};
  await element("nodes").onclick({target:{dataset:{agents:"abc"}}});
  assert.match(element("body").innerHTML, /checkbox" value="a" checked/);
  assert.doesNotMatch(element("body").innerHTML, /value="b"/);
  const form = element("agentAccess");
  assert.equal(element("saveAgents").disabled,true);
  await form.onsubmit({preventDefault(){}});
  assert.deepEqual(calls,[]);
  element("allAgents").checked = true;
  form.onchange();
  await form.onsubmit({preventDefault(){}});
  assert.deepEqual(calls,[["/dashboard/workers/abc/agents",{previous:["a"],agent_ids:[]}]]);
});
test("worker dispatch shows counts and only admins can pause and resume one worker", async () => {
  const {context, element} = await tab(new Map());
  const k = {role:"worker",id:"abc",name:"mac",running_jobs:2,stopping_jobs:1,dispatch_paused:false};
  assert.equal(context.workerDispatch({},true),"");
  assert.match(context.workerDispatch(k,false), /2 jobs running · 1 stopping/);
  assert.doesNotMatch(context.workerDispatch(k,false), /button/);
  assert.match(context.workerDispatch(k,true), /Spin down/);
  vm.runInContext('data = {admin:true,keys:['+JSON.stringify(k)+']}', context);
  const calls = [];
  context.api = async (path,body) => {calls.push([path,body.paused]);};
  context.refresh = async () => {};
  context.confirm = () => true;
  for (const action of ["pause", "resume"]) {
    await element("nodes").onclick({target:{dataset:{dispatch:"abc",action}}});
  }
  assert.deepEqual(calls,[["/workers/abc/dispatch",true],["/workers/abc/dispatch",false]]);
  Object.assign(k,{dispatch_paused:true,running_jobs:0,stopping_jobs:0});
  assert.match(context.workerDispatch(k,true), /0 jobs running.*Resume.*No active jobs/);
  k.awaiting_jobs = 1;
  assert.doesNotMatch(context.workerDispatch(k,true), /No active jobs/);
  const help = element("drainHelp");
  help.onfocus();
  assert.equal(element("drainTip").hidden,false);
  help.onblur();
  assert.equal(element("drainTip").hidden,true);
});
test("GPU reserve controls are admin-only and send integer host budgets", async () => {
  const {context, element} = await tab(new Map());
  const k = {id:"abc", name:"gpu", gpu:true, cpu:24, ram:52};
  assert.equal(context.reserveCard(k,true), "");
  k.gpu_reserve = {cpu:0, ram:0};
  assert.equal(context.reserveCard(k,false), "");
  assert.match(context.reserveCard(k,true), /Set GPU reserve/);
  k.gpu_reserve = {cpu:6, ram:24};
  assert.match(context.reserveCard(k,false), /6 CPU · 24 GiB/);
  assert.doesNotMatch(context.reserveCard(k,false), /button/);
  assert.match(context.reserveCard({...k,gpu:false},true), /inactive/);
  let posted;
  context.api = async (path, body) => {posted = [path,body];};
  context.refresh = () => {};
  element("modal").open = true;
  element("modal").close = () => {element("modal").open = false;};
  context.editReserve(k);
  assert.match(element("body").innerHTML, /max="52" value="24"/);
  element("reserveCpu").value = "4";
  element("reserveRam").value = "18";
  await element("gpuReserve").onsubmit({preventDefault(){}});
  assert.deepEqual(JSON.parse(JSON.stringify(posted)), ["/workers/abc/gpu-reserve",{cpu:4,ram:18}]);
  assert.equal(element("modal").open,false);
});
test("worker cards use explicit drain status and fall back for older coordinators", async () => {
  const {context} = await tab(new Map());
  const node = {seen:10,online:true,paused:true};
  assert.equal(context.workerState({...node,availability:"draining"}),"draining");
  assert.equal(context.workerState({...node,online:false,availability:"disconnected"}),"disconnected");
  assert.equal(context.workerState(node),"paused");
  assert.equal(context.workerState({...node,online:false}),"offline");
  assert.equal(context.workerState({seen:0}),"pending");
});
test("worker resource selectors handle duplicates, old workers and escaped names", async () => {
  const {context} = await tab(new Map());
  vm.runInContext(`data = { keys: [
    {role:"worker"},
    {role:"worker", environments:["ml-v1"], datasets:["corpus-v1"]},
    {role:"worker", environments:["ml-v1","<unknown>"]},
    {role:"agent", datasets:["ignored"]}
  ] }`, context);
  const picker = context.resourcePicker("environment", "Python");
  assert.equal(picker.split("ml-v1").length, 2);
  assert.match(picker, /&lt;unknown&gt;/);
  assert.doesNotMatch(picker, /corpus-v1/);
  const data = context.resourcePicker("dataset", "Data");
  assert.match(data, /corpus-v1/);
  assert.doesNotMatch(data, /ignored/);
});
test("successful login survives reload and signs out across tabs", async () => {
  const storage = new Map();
  const first = await tab(storage);
  await first.login();
  assert.equal(storage.get(key), "example");
  assert.equal(first.element("secret").value, "");
  const second = await tab(storage);
  assert.deepEqual(second.calls, [["/fleet?compact=true","Bearer example"]]);
  assert.equal(second.element("panel").hidden, false);
  first.element("logout").onclick();
  assert.equal(storage.size, 0);
  second.events.storage({key});
  assert.equal(second.reloads, 1);
  assert.equal((await tab(storage)).calls.length, 0);
});
test("opt-out, invalid login, and blocked storage", async () => {
  const storage = new Map();
  await (await tab(storage)).login(false);
  assert.equal(storage.size, 0);
  await (await tab(storage,401)).login();
  assert.equal(storage.size, 0);
  const blocked = await tab({get(){throw Error("denied")}});
  await blocked.login(false);
  assert.equal(blocked.element("panel").hidden, false);
});
test("outage retains saved login and revocation removes it", async () => {
  const storage = new Map([[key,"saved"]]);
  const outage = await tab(storage,503);
  assert.equal(outage.calls.length,3);
  assert.match(outage.element("loginError").textContent, /GET \/fleet returned HTTP 503/);
  assert.equal(storage.get(key),"saved");
  const rejected = await tab(storage,401);
  assert.match(rejected.element("loginError").textContent, /Invalid or revoked/);
  assert.equal(storage.size,0);
});

test("fleet reconnects through two gateway failures and never retries submissions", async () => {
  const storage = new Map([[key,"saved"]]);
  const recovered = await tab(storage,[502,504,200,503]);
  assert.deepEqual(recovered.delays,[350,900]);
  assert.deepEqual(recovered.calls,Array(3).fill(["/fleet?compact=true","Bearer saved"]));
  assert.equal(recovered.element("panel").hidden,false);
  await assert.rejects(recovered.context.api("/jobs",{command:"true"}),/503/);
  assert.equal(recovered.calls.length,4);
  const denied = await tab(storage,[502,401]);
  assert.equal(denied.calls.length,2);
  assert.equal(storage.size,0);
});

test("restricted submission clears incompatible native options", async () => {
  const {context, element} = await tab(new Map());
  element("modal").open = true;
  vm.runInContext("data = {keys: []}", context);
  context.newJob();
  assert.match(element("body").innerHTML, /id="restricted"/);
  element("device").value = "GPU";
  element("environment").value = "ml-v1";
  element("restricted").checked = true;
  element("restricted").onchange();
  assert.equal(element("device").value, "CPU");
  assert.equal(element("device").disabled, true);
  assert.equal(element("environment").value, "");
  assert.equal(element("environment").disabled, true);
  assert.equal(element("requirements").disabled, false);
  element("restricted").checked = false;
  element("restricted").onchange();
  assert.equal(element("device").disabled, false);
  assert.equal(element("environment").disabled, false);
});

test("queue position accompanies the reason and is absent during backoff", async () => {
  const {context} = await tab(new Map());
  assert.equal(context.queueMessage({queue_position:2,queue_size:4,waiting:"Waiting for RAM"}), "Queue 2 of 4 · Waiting for RAM");
  assert.equal(context.queueMessage({queue_size:4,waiting:"Retry in 30s"}), "Retry in 30s");
});

test("timeout reminder follows the project and queued edits only send changed values", async () => {
  const {context, element} = await tab(new Map());
  element("modal").open = true;
  vm.runInContext('data = {keys: [], storage:{backend:"local"}}', context);
  context.newJob();
  assert.match(element("body").innerHTML, /id="timeoutHint"/);
  element("time").value = "3600";
  element("file").files = [{size:128}];
  element("file").onchange();
  assert.equal(element("timeoutHint").hidden, false);
  element("time").value = "14400";
  element("time").oninput();
  assert.equal(element("timeoutHint").hidden, true);
  element("time").value = "300";
  element("file").files = [{size:419000000}];
  element("file").onchange();
  assert.match(element("timeoutHint").textContent, /300 seconds/);
  element("file").files = [];
  element("file").onchange();
  assert.equal(element("timeoutHint").hidden, true);
  vm.runInContext('refresh = () => {}; inspect = () => {}', context);
  context.openJob("example");
  assert.match(element("body").innerHTML, /id="editTimeout"/);
  for (const name of ["editCpu","editRam","editTimeout"]) {
    element(name).value = element(name).defaultValue = "2";
  }
  element("editTimeout").value = "14400";
  let request;
  context.fetch = async (path, options) => {
    request = [path, JSON.parse(options.body)];
    return {ok:true, json:async () => ({})};
  };
  await element("resizeForm").onsubmit({preventDefault(){}});
  assert.deepEqual(request, ["/jobs/example/resources", {timeout:14400}]);
});

test("new job offers reusable sources for the signed-in key only on R2", async () => {
  const {context, element} = await tab(new Map());
  element("modal").open = true;
  vm.runInContext('data = {keys: [], storage:{backend:"local"}}', context);
  context.newJob();
  assert.doesNotMatch(element("body").innerHTML, /id="sourceId"/);
  const id = "a".repeat(32);
  const requests = [];
  context.fetch = async (path, options) => {
    requests.push([path, options.body && JSON.parse(options.body)]);
    return {ok:true, json:async () => ({sources:[{id,name:"<project>.zip",size:100,created:1000,reuse_until:3000},
      {id:"b".repeat(32),name:"other.zip",size:200,created:1000,reuse_until:1500}]})};
  };
  element("mySources").isConnected = true;
  vm.runInContext('data.now=2000; data.storage = {backend:"r2", source_reuse:true, file_limit:100000}', context);
  context.newJob();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(element("mySources").innerHTML, /&lt;project&gt;.zip.*Reuse window until/);
  assert.match(element("mySources").innerHTML, /other.zip.*No active reuse window/);
  element("file").files = [];
  element("sourceId").value = id;
  element("sourceId").oninput();
  assert.equal(element("file").disabled, true);
  assert.equal(element("retain").hidden, false);
  vm.runInContext('openJob = () => {}', context);
  await element("submit").onsubmit({preventDefault(){}, submitter:{isConnected:true}});
  assert.equal(requests[1][0], "/jobs");
  assert.equal(requests[1][1].source, id);
  assert.equal(requests[1][1].bundle, undefined);
});

test("R2 jobs can reference one exact output file alongside the project", async () => {
  const {context, element} = await tab(new Map());
  element("modal").open = true;
  vm.runInContext('data = {keys: [], storage:{backend:"r2"}}', context);
  context.newJob();
  assert.doesNotMatch(element("body").innerHTML, /id="artifactId"/);
  vm.runInContext('data.storage.artifact_inputs = true', context);
  context.newJob();
  assert.match(element("body").innerHTML, /ORCHARD_INPUT_ARTIFACT/);
  const id = "a".repeat(32);
  const file = {id, name:"trace", attempt:1, kind:"artifact", size:100};
  assert.match(context.fileRow(file, "job"), new RegExp('data-file-id="' + id + '"'));
  assert.doesNotMatch(context.fileRow({...file,kind:"log"}, "job"), /data-file-id/);
  element("file").files = [];
  element("time").value = "300";
  element("artifactId").value = id;
  element("artifactId").oninput();
  assert.equal(element("timeoutHint").hidden, false);
  let body;
  context.fetch = async (_, options) => {
    body = JSON.parse(options.body);
    return {ok:true, json:async () => ({id:"follow"})};
  };
  vm.runInContext('openJob = () => {}', context);
  await element("submit").onsubmit({preventDefault(){},submitter:{isConnected:true}});
  assert.equal(body.input_artifact, id);
  assert.equal(body.source, undefined);
});

test("small R2 uploads reuse an identical archive and skip multipart on a hit", async () => {
  const {context} = await tab(new Map());
  const {webcrypto, createHash} = require("node:crypto");
  context.crypto = webcrypto;
  vm.runInContext('data = {storage:{backend:"r2",source_digest_lookup:true}}', context);
  const bytes = Buffer.alloc(5600000, 13);
  const digest = createHash("sha256").update(bytes).digest("hex");
  const archive = new Blob([bytes]);
  const button = {isConnected:true};
  const calls = [];
  let reused = true;
  context.fetch = async (path, options) => {
    if (options.method === "PUT") {
      calls.push([path, options.body.size]);
      return {ok:true,headers:new Map([["ETag", "verified"]])};
    }
    calls.push([path,JSON.parse(options.body)]);
    const body = path === "/sources"
      ? {id:"shared",reused,part_size:16777216}
      : {url:"https://example.invalid/signed"};
    return {ok:true,json:async()=>body};
  };
  assert.equal(await context.uploadSource(archive,button,true),"shared");
  assert.deepEqual(calls,[["/sources",{
    name:"project.zip",size:bytes.length,kind:"source",reuse_sha256:digest,reuse_hours:24,
  }]]);
  reused = false;
  calls.length = 0;
  assert.equal(await context.uploadSource(archive,button,false),"shared");
  assert.equal(calls[0][1].reuse_sha256,digest);
  assert.equal(calls[0][1].reuse_hours,undefined);
  assert.deepEqual(calls[2],["https://example.invalid/signed",bytes.length]);
  assert.deepEqual(calls[3],["/uploads/shared/complete",{parts:["verified"],sha256:digest}]);
});

test("large archives, legacy servers and browsers without Web Crypto keep streaming", async () => {
  const {context} = await tab(new Map());
  const calls = [];
  context.fetch = async (path, options) => {
    if (options.method === "PUT") return {ok:true,headers:new Map([["ETag","ok"]])};
    calls.push([path,JSON.parse(options.body)]);
    return {ok:true,json:async()=>({id:"new",part_size:16777216,url:"https://example.invalid/part"})};
  };
  for (const [size, lookup, crypto] of [[12582913,true,true],[20,false,true],[20,true,false]]) {
    context.crypto = crypto ? require("node:crypto").webcrypto : undefined;
    vm.runInContext('data = {storage:{source_digest_lookup:'+lookup+'}}', context);
    calls.length = 0;
    await context.uploadSource({
      size, slice(){return new Blob(["chunk"]);}, arrayBuffer(){throw Error("whole file read");}
    },{isConnected:true},false);
    assert.equal(calls[0][1].reuse_sha256,undefined);
    assert.deepEqual(calls[2],["/uploads/new/complete",{parts:["ok"]}]);
  }
});

test("mixed fleet enrollment and machine targets support older workers", async () => {
  const {context, element} = await tab(new Map());
  vm.runInContext(`data = { linux_download:true, keys:[
    {role:"worker", name:"build", platform:"linux", arch:"x86_64"},
    {role:"worker", name:"mini", platform:"macos", arch:"arm64"},
    {role:"worker", name:"legacy"}
  ] }`, context);
  element("modal").open = true;
  element("add").onclick();
  assert.equal(element("title").textContent, "Add worker");
  assert.match(element("body").innerHTML, /orchard-linux.tar.gz/);
  assert.match(element("body").innerHTML, /#docs\/access\/connect-a-linux-worker/);
  const html = context.targets("");
  assert.match(html, /Any eligible worker/);
  assert.match(html, /build · Linux x86_64/);
  assert.match(html, /mini · macOS arm64/);
  assert.doesNotMatch(html, /legacy ·|undefined ·/);
  const host = "node · Linux x86_64";
  assert.equal(context.workerHost({host, platform:"linux", arch:"x86_64"}), host);
});

test("untrusted machines need deliberate permission and a public job", async () => {
  const {context} = await tab(new Map());
  vm.runInContext('data = {worker_trust:true,allow_untrusted:false,keys:[{id:"r",role:"worker",name:"remote",untrusted:true}]}', context);
  assert.match(context.targets(""), /Any trusted worker/);
  assert.match(context.targets(""), /value="r" disabled/);
  assert.throws(()=>context.confirmHost("r",false,false), /trusted worker/);
  vm.runInContext("data.allow_untrusted = true",context);
  assert.throws(()=>context.confirmHost("r",true,false), /trusted worker/);
  assert.throws(()=>context.confirmHost("r",false,true), /trusted worker/);
  context.confirm = () => false;
  assert.equal(context.confirmHost("r",false,false),false);
});

test("version pills and admin actions distinguish stable releases and old workers", async () => {
  const {context} = await tab(new Map());
  const fleet = {admin:true, release:{version:"0.6.20"}};
  const k = {id:"demo",seen:1,worker_version:"0.6.9",managed_updates:true};
  const render = () => context.workerRelease(k, fleet);
  assert.match(render(), /v0\.6\.9/);
  assert.match(render(), /Queue update/);
  assert.doesNotMatch(context.workerRelease(k,{...fleet,admin:false}), /button/);
  k.update = {state:"draining", version:"0.6.20"};
  assert.match(render(), /Cancel update/);
  k.update.state = "installing";
  assert.doesNotMatch(render(), /button/);
  k.update = null;
  k.worker_version = "0.6.20";
  assert.doesNotMatch(render(), /Queue update/);
  k.worker_version = "";
  assert.match(render(), /Manual update required/);
  k.worker_version = "<script>";
  assert.doesNotMatch(render(), /<script>/);
});

test("saved-key reload hides login through timeouts and recovers without re-entry", async () => {
  const storage = new Map([[key,"saved"]]);
  const t = await tab(storage,[500,500,500,200]);
  assert.equal(t.element("login").hidden,true);
  assert.equal(t.element("connecting").hidden,false);
  assert.match(t.element("connectionNote").textContent,/Retrying automatically/);
  assert.equal(storage.get(key),"saved");
  await t.element("connectAgain").onclick();
  assert.equal(t.element("panel").hidden,false);
  assert.equal(t.element("welcome").hidden,true);
  assert.equal(t.calls.length,4);
  const denied = await tab(storage,401);
  assert.equal(denied.element("login").hidden,false);
  assert.equal(denied.element("connecting").hidden,true);
  assert.equal(storage.size,0);
});

test("job read retries 500 while writes and permanent denials are not replayed", async () => {
  const t = await tab(new Map(),[500,503,200,500,403]);
  await t.context.api("/jobs/abc");
  assert.deepEqual(t.delays,[350,900]);
  await assert.rejects(t.context.api("/jobs/abc/cancel",{grace:0}),/500/);
  await assert.rejects(t.context.api("/jobs/abc"),/permissions/);
  assert.equal(t.calls.length,5);
});

test("job opens from the table without a fleet fetch and renders before metrics", async () => {
  const {context,element}=await tab(new Map());
  vm.runInContext('data={now:12,keys:[],role:"admin"};visibleJobs=[{id:"abc",name:"Cached",state:"running"}]',context);
  element("modal").open=true;
  element("attempt").dataset={};
  element("memoryWarning").dataset={};
  element("changePriority").dataset={};
  element("processes").querySelector=()=>({});
  const job={id:"abc",name:"Live",state:"running",created:1,started:1,ended:null,code:null,
    command:"echo hello",attempt:1,attempts:[],tags:[],log:"hello",cpu:1,ram:2};
  const paths=[];
  let release;
  context.api=async path=>{
    paths.push(path);
    if(path.includes("metrics"))return new Promise(resolve=>{release=resolve});
    return job;
  };
  context.openJob("abc");
  assert.equal(element("title").textContent,"Cached");
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(paths,["/jobs/abc/metrics?attempt=0","/jobs/abc"]);
  assert.equal(element("title").textContent,"Live");
  assert.equal(element("log").textContent,"hello");
  job.log="still live";
  const next = context.inspect("abc", true);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(element("log").textContent,"still live");
  assert.deepEqual(paths,["/jobs/abc/metrics?attempt=0","/jobs/abc","/jobs/abc"]);
  release({attempt:1,samples:[{elapsed:1,cpu:5,rss:23}],processes:[]});
  await next;
  assert.match(element("charts").innerHTML,/CPU/);
  context.api=async path=>{
    paths.push(path);
    if(path.includes("metrics"))throw Error("metrics timeout");
    return {...job,log:"updated"};
  };
  await context.inspect("abc");
  assert.match(paths.at(-2),/after_elapsed=1/);
  assert.equal(element("log").textContent,"updated");
  assert.match(element("detailNote").textContent,/Metrics unavailable/);
  context.api=async ()=>{throw Error("HTTP 500")};
  await context.inspect("abc");
  assert.equal(element("log").textContent,"updated");
  assert.equal(element("reloadJob").hidden,false);
  assert.match(element("detailNote").textContent,/HTTP 500/);
});

test("admin release checks show progress, failure, recovery and available updates without installing", async () => {
  const {context, element} = await tab(new Map());
  const button = element("checkUpdates"), feedback = element("releaseFeedback");
  const fleet = {coordinator_version:"1.0.0", coordinator_update:{state:"idle"}, release:{}};
  context.fleet = fleet;
  vm.runInContext("data=fleet;refresh=async()=>{}",context);
  context.renderVersion();
  assert.equal(button.hidden,true);
  fleet.admin = true;
  context.renderVersion();
  assert.equal(button.hidden,false);
  let done;
  const calls=[];
  context.api = path => { calls.push(path); return new Promise(resolve=>{done=resolve;}); };
  const first=button.onclick();
  await button.onclick();
  assert.equal(button.disabled,true);
  assert.match(feedback.textContent,/Checking GitHub/);
  done({unavailable:true,problem:"Check certificates.",version:"2.0.0"});
  await first;
  assert.equal(button.disabled,false);
  assert.match(feedback.textContent,/Check certificates/);
  assert.equal(element("updateCoordinator").hidden,true);
  const again=button.onclick();
  done({version:"1.0.0",checked:1234});
  await again;
  assert.match(feedback.textContent,/up to date.*Checked/);
  const last=button.onclick();
  done({version:"2.0.0",checked:1244,coordinator_digest:"a".repeat(64)});
  await last;
  assert.match(feedback.textContent,/v2.0.0 is available/);
  assert.equal(element("updateCoordinator").hidden,false);
  assert.deepEqual(calls,Array(3).fill("/releases/check"));
  fleet.coordinator_update.state = "draining";
  fleet.jobs = [];
  context.renderVersion();
  assert.equal(button.hidden,true);
  assert.equal(feedback.hidden,true);
});
test("coordinator updates require a managed admin and a newer verified asset", async () => {
  const {context, element} = await tab(new Map());
  const release = {version:"2.0.0", coordinator_digest:"a".repeat(64)};
  const fleet = {admin:true, coordinator_version:"1.0.0", coordinator_update:{state:"idle"}, release};
  const update = element("updateCoordinator"), cancel = element("cancelCoordinator");
  function render(changes = {}) {
    vm.runInContext("data = " + JSON.stringify({...fleet, ...changes}), context);
    context.renderVersion();
  }
  for (const changes of [{admin:false}, {coordinator_update:null}, {coordinator_version:"2.0.0"},
    {release:{...release,unavailable:true}}, {release:{version:"2.0.0"}}]) {
    render(changes);
    assert.equal(update.hidden,true);
  }
  render();
  assert.equal(update.hidden,false);
  assert.match(element("updateTarget").textContent,/v2.0.0/);
  const calls = [];
  context.confirm = () => false;
  context.api = async (path,body,method) => {
    calls.push([path,body?.version,method]);
    return {state:"downloading",version:"2.0.0"};
  };
  context.refresh = async () => {};
  await update.onclick();
  assert.deepEqual(calls,[]);
  context.confirm = () => true;
  await Promise.all([update.onclick(),update.onclick()]);
  assert.deepEqual(calls,[["/coordinator/update","2.0.0","POST"]]);
  render({coordinator_update:{state:"draining",version:"2.0.0"},jobs:[{state:"stopping"}],pending_uploads:2});
  assert.equal(cancel.hidden,false);
  assert.equal(update.hidden,true);
  assert.match(element("coordinatorProgress").textContent,/1 active · 2 pending uploads/);
  const handoff = {protected:12,resumable_uploads:2,legacy:0,preparing:0,uploads:0,stopping:0,transfers:0};
  const live = {state:"draining", version:"2.0.0", mode:"live", handoff};
  render({coordinator_update:live});
  assert.match(element("coordinatorProgress").textContent,/12 protected · 2 resumable uploads.*keep running/);
  Object.assign(handoff, {legacy:1,preparing:2,uploads:3,stopping:4,transfers:5});
  render({coordinator_update:live});
  assert.match(element("coordinatorProgress").textContent,/Waiting for 1 without.*4 stopping.*2 preparing.*3 uploads.*5 upload requests/);
  await cancel.onclick();
  assert.deepEqual(calls[1],["/coordinator/update",undefined,"DELETE"]);
  render({coordinator_update:{state:"installing",version:"2.0.0"}});
  assert.equal(cancel.hidden,true);
  render({coordinator_version:"2.0.0"});
  assert.match(element("coordinatorProgress").textContent,/updated to v2.0.0/);
});

test("only administrators can switch Agent and Submitter roles after confirmation", async () => {
  const {context,element,events} = await tab(new Map());
  const key = {id:"abc", name:"Test", role:"submit", allow_untrusted:true};
  const fleet = {admin:true,role_changes:true,keys:[key,{id:"w",name:"GPU",role:"worker",agent_ids:[]}]};
  context.fleet = fleet;
  vm.runInContext("data=fleet; refresh=async()=>{}",context);
  element("modal").open = true;
  context.keys(false);
  assert.match(element("body").innerHTML,/data-change-role="abc" data-previous="submit">Change role/);
  assert.equal(context.roleButton({role:"viewer"}),"");
  assert.equal(context.roleButton({role:"worker"}),"");
  fleet.admin = false;
  assert.equal(context.roleButton(key),"");
  fleet.admin = true;
  const badge = {};
  const button = {dataset:{changeRole:"abc",previous:"submit"},isConnected:true,
    parentElement:{querySelector:()=>badge},
    closest(selector){return selector.includes("[data-change-role]") ? this : null;}};
  const click = () => Promise.all(events["document:click"].map(fn=>fn({target:button})));
  const calls = [];
  context.api = async (path,body) => {
    calls.push([path,body.previous,body.role]);
    key.role = body.role;
    return {role:body.role};
  };
  let message = "";
  context.confirm = text => {message=text;return false;};
  await click();
  assert.match(message,/to Agent.*only manage.*Untrusted access stays enabled/s);
  assert.equal(calls.length,0);
  context.confirm = text => {message=text;return true;};
  await click();
  assert.equal(badge.textContent,"agent");
  fleet.keys[1].agent_ids = ["abc"];
  await assert.rejects(click(), /Choose agents.*GPU/);
  fleet.keys[1].agent_ids = [];
  await click();
  assert.match(message,/to Submitter.*other agents/s);
  assert.deepEqual(calls,[["/dashboard/keys/abc/role","submit","agent"],["/dashboard/keys/abc/role","agent","submit"]]);
  assert.equal(badge.textContent,"submit");
  key.role = "agent";
  await assert.rejects(click(), /Reopen Access keys/);
});
test("key rotation distinguishes normal revocation and emergency stop",async()=>{
  const {element,context,events}=await tab(new Map());
  vm.runInContext('data={keys:[{id:"abc",role:"agent",name:"build"}]};refresh=()=>{}',context);
  element("modal").open=true;
  element("modal").close=()=>{};
  const requests=[];
  context.fetch=async(path,opts)=>{
    requests.push([path,opts.method]);
    return {ok:true,json:async()=>({ok:true})};
  };
  let accepted=false;
  context.confirm=message=>{
    assert.match(message,/cancel queued jobs and prevent retries/);
    assert.match(message,/lets active attempts finish/);
    assert.match(message,/immediate termination/);
    return accepted;
  };
  const revoke=stop=>Promise.all(events["document:click"].map(fn=>fn({
    target:{dataset:{revoke:"abc",stop},closest(selector){return selector.includes("[data-revoke]") ? this : null;}}
  })));
  await revoke("yes");
  assert.equal(requests.length,0);
  accepted=true;
  await revoke();
  await revoke("yes");
  assert.deepEqual(requests,[["/keys/abc","DELETE"],["/keys/abc?cancel_active=true","DELETE"]]);
});

test("metrics truncation stays visible even with an empty history",async()=>{
  const {element,context}=await tab(new Map());
  element("processes").querySelector=()=>({});
  context.measurements({samples:[],processes:[],truncated:true},{});
  assert.match(element("charts").innerHTML,/omitted/);
});
