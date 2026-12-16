"use strict";
/* XEQM Node Panel front end. Layout and wording follow the Mockup 6 template; data comes from the back end API. */
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => "&#" + c.charCodeAt(0) + ";");
const pad = n => String(n).padStart(2, "0"), sn = n => "sn" + pad(n), SLOTS = Array.from({length: 12}, (_, i) => i + 1);
const short = w => w && w.length > 18 ? w.slice(0, 8) + "…" + w.slice(-6) : (w || "");

let S = null;                 // last /api/status
let CFG = null;               // last /api/config
let cur = 0, timer = null, job = null, poll = null, restorePick = {to: ""};

async function api(path, body) {
  const opt = body === undefined ? {} : {method: "POST", headers: {"Content-Type": "application/json", "X-XEQM-Panel": "1"}, body: JSON.stringify(body)};
  const r = await fetch(path, opt);
  if (r.status === 401) { location.replace("/"); return new Promise(() => {}); }   // logged out or session ended: show the login box
  let j = {};
  try { j = await r.json(); } catch { j = {error: `The panel answered ${r.status}.`}; }
  if (!r.ok || j.error) throw new Error(j.error || `The panel answered ${r.status}.`);
  return j;
}
function toast(msg) { const t = $("toast"), d = $("dlg"); (d.open ? d : document.body).append(t); t.textContent = msg; t.hidden = false; clearTimeout(toast.t); toast.t = setTimeout(() => t.hidden = true, 3500); }

/* ---------------------------------------------------------------- status of one slot */
function slot(n) { return S ? S.slots[n - 1] : {n, container: "none"}; }
function pill(x) {
  if (x.container === "none") {
    /* A node can only start once master is synced, so say so on every slot that is waiting. */
    if (S && S.master_ready && !S.master_ready[0] && !x.chain_ok) { const ps = parkedSync(S.keeper);
      return ["wait", ps.pct !== null && !ps.synced ? `Waiting for master ${ps.pct}%` : "Waiting for master"]; }
    return x.keys ? ["warn", "Keys, not started"] : ["idle", "Empty"];
  }
  if (x.container !== "running") return ["warn", "Stopped"];
  if (!x.rpc) return x.busy ? ["warn", "Busy, slow to answer"] : ["bad", "Not answering"];
  const sl = x.status_line || "";
  if (!syncState(x)[2]) return null;   // registration is only known once the node is synced; the sync pill says why
  if (/decomm/i.test(sl)) return ["bad", "Decommissioned"];
  if (/not registered/i.test(sl)) return ["idle", "Not registered"];
  if (/awaiting|waiting|contrib/i.test(sl)) return ["warn", "Awaiting stake"];
  return ["good", "Working"];
}
/* Is a running node synced? Four checks: it has peers; it is within 2 blocks of the height its peers report;
   it is within 2 blocks of master (a second node on this server, so the two check each other); and when it is at
   master's height, its top block is the same one (not stuck on a fork). Returns [class, text, synced, why]. */
function syncState(x) {
  if (x.container !== "running" || !x.rpc) return null;
  const h = x.height || 0, t = x.target_height || 0, k = S && S.keeper;
  if (!x.peers) return ["bad", "Not synced · no peers", false, "The node is not connected to any other node, so it cannot get new blocks."];
  if (t && h < t - 2) return ["bad", `Syncing ${Math.floor(h * 100 / t)}%`, false, `Height ${num(h)} of ${num(t)} reported by its peers.`];
  if (!x.synced) return ["bad", "Not synced", false, `Height ${num(h)}: ${x.sync_why || "not known yet"}.`];
  const mh = k && k.state === "running" && k.synced ? k.height : 0;
  if (mh && h < mh - 2) return ["bad", `Not synced · ${num(mh - h)} behind master`, false, `Height ${num(h)}, master is at ${num(mh)}.`];
  if (mh && h === mh && x.top_hash && k.top_hash && x.top_hash !== k.top_hash) return ["bad", "Not synced · other chain than master", false, "Same height as master but a different top block: the node may be on a fork. Sync with master fixes it."];
  return ["good", "Synced", true, mh ? `Height ${num(h)}, the same as its peers and master.` : `Height ${num(h)}, the same as its peers. Master is not available right now (stopped, starting or syncing), so it is not compared.`];
}
/* The pills of a node box: sync (running nodes) and status. */
function pills(x) {
  const s = syncState(x), p = pill(x), r = srPill(x);
  return `<span class="pills">${s ? `<span class="pill ${s[0]}" title="${esc(s[3])}">${s[1]}</span>` : ""}${p ? `<span class="pill ${p[0]}">${p[1]}</span>` : ""}${r}</span>`;
}
/* Session Router: a node counts as connected when it heard from its relay recently (get_info last_session_router_ping). */
const srOn = () => !!(S && S.session_router && S.session_router.on);
const srConnected = x => srOn() && x.container === "running" && x.sr_ping != null && x.sr_ping < S.session_router.fresh;
function srPill(x) {
  if (!srOn() || x.container !== "running") return "";
  return srConnected(x) ? `<span class="pill good" title="Session Router relay connected (last ping ${x.sr_ping} s ago)">SR</span>`
    : `<span class="pill warn" title="${x.sr === "running" ? "Relay running, waiting for its first ping to the node" : "No relay yet: it starts within a minute"}">SR waiting</span>`;
}
const used = x => x.container !== "none" || x.keys || x.data;
const RULES = {
  empty: x => x.container === "none" ? "" : "already has a container",
  exists: x => x.container !== "none" ? "" : "has no container",
  running: x => x.container === "running" ? "" : "is not running",
  stopped: x => x.container === "none" ? "has no container" : x.container === "running" ? "is running, stop it first" : "",
  purgeable: x => x.container !== "none" ? "still has a container, remove it first" : x.data ? "" : "has no data",
};

/* Block height line for a node box. */
const num = v => Number(v).toLocaleString("en-US");
const ago = s => s < 90 ? `${s} s ago` : s < 5400 ? `${Math.round(s / 60)} min ago` : `${Math.round(s / 3600)} h ago`;
function heightLine(x) {
  if (x.container !== "running") return "";
  if (x.rpc) return `Height ${num(x.height)}${x.target_height > x.height ? ` of ${num(x.target_height)}` : ""}`;
  if (x.last_height != null) return `Height ${num(x.last_height)}${x.last_target > x.last_height ? ` of ${num(x.last_target)}` : ""} (${ago(x.last_age)})`;
  return "Height not known yet";
}
const days = s => s >= 86400 ? `${Math.floor(s / 86400)} day${s >= 172800 ? "s" : ""}` : s >= 3600 ? `${Math.floor(s / 3600)} h` : `${Math.max(1, Math.floor(s / 60))} min`;
const hl = x => { const h = heightLine(x) || (x.container !== "none" && x.container !== "running" && x.stopped_for ? `Stopped ${days(x.stopped_for)} ago, about ${num(Math.floor(x.stopped_for / 60))} blocks behind` : "");
  return (h ? `<span class="small muted">${h}</span>` : "") + (x.container !== "none" && x.image_current === false ? `<span class="small err">Older image, see Settings &gt; Node image</span>` : ""); };

/* ---------------------------------------------------------------- topics */
/* A node topic shows 12 cards and an "All" button. Rules match the back end, which checks again. */
const T = [
  {tab: "Set up", h: "Set up this server", p: "The server is installed. Add your details, then fill the node slots.", page: "setup"},
  {tab: "New node", h: "New node", p: "Creates a node's container and starts it. A new node makes its own keys; a slot with restored keys starts with those.", action: "create", rule: "empty", all: "Initialize all",
    ask: x => x.restored ? `This slot has keys restored from a backup (${short(x.pubkey)}). Start it only if this node is stopped on its old server.`
      : x.keys ? `Creates ${sn(x.n)} again and starts it with its own keys (${short(x.pubkey)}) and data.`
      : `Creates ${sn(x.n)} on ports ${x.ports.p2p}, ${x.ports.rpc} and ${x.ports.quorum}, and starts it. It makes new keys the first time.`,
    type: x => x.restored ? `start ${sn(x.n)}` : ""},
  {tab: "Public keys", h: "Get service node public keys", p: "Reads each node's public keys and saves them in the config.", action: "keys", rule: "running", all: "Get all keys"},
  {tab: "200k solo registration", h: "Get and set 200k solo registration", p: "Gets the line you paste into your wallet to stake 200,000 on your own. The node must be fully synced.", action: "register_solo", rule: "running", all: "Register all solo"},
  {tab: "100k pool registration", h: "Get and set 100k pool registration", p: "Gets the line you paste into your wallet to stake part of the 200,000 and share the node, with an operator fee.", action: "register_pool", rule: "running", all: "Register all pool", fields: [["operator_cut", "Operator fee (%)", "5"], ["amount", "Your contribution", "100000"]]},
  {tab: "Keys list", h: "Public keys and registrations", p: "Every node's public keys and its latest registration command. Click a row to see one node.", page: "keys"},
  {tab: "Import backup", h: "Import backup", p: "Bring a server back from files on your computer: first the blockchain into master, so nothing syncs from zero, then your nodes' keys.", page: "import"},
  {tab: "Start", h: "Start containers", p: "Starts a stopped node.", action: "start", rule: "stopped", all: "Start all"},
  {tab: "Sync with master", h: "Sync with master", p: "Replaces a node's chain with master's current chain, then starts it. Use it for a node that fell behind, for example after being stopped for days. Keys are not touched; the node is offline for a few minutes.", action: "resync", rule: "exists", all: "Sync all with master",
    ask: x => x ? `${sn(x.n)} is stopped while master's chain is copied into it, then started. Master pauses for the copy and carries on after.` : "Each node is stopped while master's chain is copied into it, then started. Master pauses once for the whole batch."},
  {tab: "Restart", h: "Restart containers", p: "Turns a node off and on again.", action: "restart", rule: "exists", all: "Restart all", ask: () => "The node is offline while it restarts."},
  {tab: "Stop", h: "Stop containers", p: "Turns a node off.", action: "stop", rule: "running", all: "Stop all", danger: 1, ask: () => "A node that is off for long can be decommissioned, then removed by the network. The health check does not restart a node you stopped."},
  {tab: "Remove", h: "Remove containers", p: "Deletes a stopped node's container. Its data and keys stay.", action: "remove", rule: "stopped", all: "Remove all", danger: 1, ask: () => "Deletes the container only. New node creates it again with the same keys."},
  {tab: "Purge data", h: "Purge data", p: "Warning: this destroys the node. A key backup is made on this server first.", action: "purge", rule: "purgeable", all: "Purge all", danger: 1, ask: () => "Deletes the node's folder: its keys and chain. The keys are saved in a key backup on this server first."},
  {tab: "Server", h: "Server overview", p: "CPU, memory, disk, network and each node's share, updated every 5 seconds.", page: "server"},
  {tab: "General status", h: "General status", p: "A one-line health summary.", action: "health", rule: "running", all: "Check all nodes"},
  {tab: "Chain height", h: "Chain height", p: "Shows how far each node has synced.", action: "height", rule: "running", all: "Check all heights"},
  {tab: "Registration status", h: "Registration status", p: "Checks each node's registration on the network.", action: "regstatus", rule: "running", all: "Check all registrations"},
  {tab: "Reports", h: "Reports", p: "Your Node ID, then each node 01-12 with its allowed downtime in blocks (2880 = the full 48 hours). Read from the network through master or a synced node on this server, not from a website. Below: the two kinds of Telegram messages, each with its own schedule.", page: "reports", list: [
    ["report", "Preview node results", "Each node's allowed downtime. Shown here only, not sent", {}],
    ["alerts", "Preview alerts", "What is wrong right now, and the last alerts. Shown here only, not sent", {}],
    ["report", "Send node results", "Send the node results to Telegram now", {params: {send: true}}],
    ["alerts", "Send alerts", "Send the alert report to Telegram now", {params: {send: true}}]]},
  {tab: "Scrape", h: "Scrape Explorer", p: "Reads each node's allowed downtime from the public XEQM explorer, as a second opinion next to Reports. The explorer is often down, so it never raises alerts, and its schedule to Telegram is off unless you turn it on.", page: "scrape", list: [
    ["scrape", "Preview scrape", "Read the explorer and show the results here only, not sent", {}],
    ["scrape", "Send scrape", "Read the explorer and send the results to Telegram now: node numbers and allowed downtime, no keys", {params: {send: true}}]]},
  {tab: "Stream logs", h: "Stream service node logs", p: "Opens a live log.", action: "stream", rule: "exists", noAll: 1},
  {tab: "Last 100 logs", h: "Last 100 log lines", p: "Opens the most recent 100 log lines.", action: "logs100", rule: "exists", all: "Show all logs"},
  {tab: "Last 200 logs", h: "Last 200 log lines", p: "Opens the most recent 200 log lines.", action: "logs200", rule: "exists", all: "Show all logs"},
  {tab: "Settings", h: "Settings", p: "The config file for this server, /root/xeqm-node-panel/xeqm.cfg.", page: "settings"},
  {tab: "SSL certificate", h: "SSL certificate", p: "The certificate that secures this panel's HTTPS address. Swap the self-signed one for a free, trusted Let's Encrypt certificate: no domain name needed.", page: "ssl"},
  {tab: "App access", h: "App access", p: "Keys for the XEQM Panel Android app. A key can only read this server's status: it cannot start or stop nodes, change settings, or see keys.", page: "appkeys"},
  {tab: "Export backup", h: "Export backup", p: "Save your nodes' keys and the blockchain. Bring them back with Set up > Import backup.", page: "backup"},
  {tab: "Tools", h: "Tools", p: "Updates, seed nodes, Docker images, and quick checks of the server.", page: "tools", list: [
    ["containers", "Containers", "List all containers", {}],
    ["stats", "Container stats", "CPU and memory per container", {}],
    ["resources", "Server resources", "CPU, memory, disk and busy processes", {}],
    ["help", "Help", "Folders, files and commands", {}],
    ["", "About", "Recommended server for 12 nodes", {about: 1}]]},
  {tab: "Tip the developer", h: "Tip the developer", p: "The panel is free. If it saves you time, a tip helps keep it maintained. Entirely optional.", page: "tip"},
];
const GROUPS = [["Set up", ["Set up", "New node", "Public keys", "200k solo registration", "100k pool registration", "Keys list", "Import backup"]],
  ["Control", ["Start", "Restart", "Stop", "Sync with master", "Remove", "Purge data"]],
  ["Logs", ["Stream logs", "Last 100 logs", "Last 200 logs"]],
  ["Status", ["General status", "Chain height", "Registration status", "Reports", "Scrape", "Server"]],
  ["Server", ["Settings", "SSL certificate", "App access", "Export backup", "Tools", "Tip the developer"]]]
  .map(g => ({name: g[0], ids: g[1].map(n => T.findIndex(t => t.tab === n))}));
const last = GROUPS.map(g => g.ids[0]), groupOf = i => GROUPS.findIndex(g => g.ids.includes(i));

const ABOUT = `<p><b>Recommended server for 12 nodes</b></p>
  <div class="scrollx"><table class="spec"><thead><tr><th></th><th>Minimum</th><th>Recommended</th></tr></thead><tbody>
  <tr><th>CPU</th><td>8 vCPU</td><td>12 vCPU</td></tr>
  <tr><th>Memory</th><td>24 GB</td><td>48 GB</td></tr>
  <tr><th>Disk</th><td>300 GB SSD</td><td>500 GB SSD or NVMe</td></tr>
  <tr><th>Network</th><td>Stable, always on</td><td>1 Gbps</td></tr>
  <tr><th>IP address</th><td colspan="2">One public, static IPv4 address</td></tr>
  <tr><th>System</th><td colspan="2">64-bit Intel or AMD (x86_64), Ubuntu 24.04</td></tr>
  <tr><th>Open to the internet</th><td colspan="2">TCP ${SLOTS.map(n => 9100 + 10 * n).join(", ")} (P2P)<br>TCP ${SLOTS.map(n => 9102 + 10 * n).join(", ")} (quorumnet)<br>TCP 443 (this panel)</td></tr>
  <tr><th>Keep private</th><td colspan="2">TCP ${SLOTS.map(n => 9101 + 10 * n).join(", ")} (admin RPC)</td></tr>
  </tbody></table></div>
  <p class="muted small">Estimates, not yet tested with 12 nodes. XEQM publishes figures for one node: 2 GB memory minimum, 4 GB recommended, and 10 to 20 GB of disk that grows over time.</p>`;

/* ---------------------------------------------------------------- master */
/* Master is the one copy of the blockchain that syncs from the network. New nodes copy it before they
   start, so they only sync the last blocks instead of every node syncing from zero at the same time. */
function parkedSync(k) {
  if (!k) return {text: "none", pct: null, synced: false};
  const h = k.height ?? k.last_height, t = k.target ?? k.last_target;
  if (!h) return {text: k.state === "running" ? "starting, height not known yet" : k.state === "none" ? "not running" : k.state, pct: null, synced: false};
  /* Synced comes from the back end: peers, the network height, and a newest block less than an hour old. */
  const synced = !!k.synced;
  if (synced) return {text: `synced, height ${num(h)}`, pct: 100, synced, h};
  if (t && t > h) { const pct = Math.min(99, Math.floor(h * 100 / t)); return {text: `${pct}% synced, height ${num(h)} of ${num(t)}`, pct, synced, h}; }
  return {text: `height ${num(h)}, ${k.state !== "running" ? "not running" : !k.peers ? "looking for peers (a new master can take a few minutes)" : k.sync_why ? "syncing, " + k.sync_why : "finding the network height"}`, pct: null, synced, h};
}
/* New nodes always start from a copy of master, and only once master is synced (the back end enforces it too),
   so nodes never sync the chain themselves and pin the CPU. */
function chainField() { return null; }
/* Restored keys: the default waits until the old server has gone quiet (its last uptime proof is over an hour old). */
const OLD_SERVER = ["oldserver", "Old server check", "check", [["check", "Check the network (safe): not started if active elsewhere in the last hour"], ["skip", "Skip the check: I already stopped it on the old server"]]];
function masterGate(title) {
  const r = S && S.master_ready;
  if (r && r[0]) return false;
  info(title, (r && r[1]) || "Master is not synced yet. Start it in Set up > Master and let it sync first.");
  return true;
}
function parkedPanel() {
  const k = S.keeper, ps = parkedSync(k), running = k && k.state === "running";
  const pill = !k ? ["idle", "Not set up"] : running ? (ps.synced ? ["good", "Synced"] : ["warn", ps.pct !== null ? `Syncing ${ps.pct}%` : "Starting"]) : ["warn", "Stopped"];
  return `<div class="bwbox parked"><h3>Master <span class="muted small">parked master node</span> <span class="pill ${pill[0]}">${pill[1]}</span></h3>
    <p class="small">The one copy of the blockchain that syncs from the network. New nodes copy it before they start, so they only sync the last few blocks. New nodes can be started once master is synced.</p>
    ${k ? `${ps.pct !== null ? bar(ps.pct, ps.synced ? "good" : "warn") : ""}<p class="small muted">${esc(ps.text)} · ${bytes(k.size)}${k.image_current === false && k.state !== "none" ? ` · <span class="err">older image</span>` : ""}</p>` : ""}
    <div class="row">${running ? `<button class="btn" data-parked="stop">Stop</button>` : `<button class="btn go" data-parked="start">${k ? "Start" : "Start master"}</button>`}
      <button class="btn" data-parked="seed">Sync a node</button><button class="btn" data-goto="Import backup">Upload XEQM blockchain</button>${k ? `<button class="btn bad" data-parked="remove">Remove</button>` : ""}</div></div>`;
}
function parkedAction(a) {
  if (a === "start") return runAction("Start master", {action: "keeper_start"}).catch(e => info("Master", e.message));
  if (a === "stop") return ask({title: "Stop master", text: "Stops it syncing. Nodes can still copy it, but it falls behind until you start it again.", run: () => runAction("Stop master", {action: "keeper_stop"})});
  if (a === "remove") return ask({title: "Remove master", text: "Removes master and its blockchain data. Nodes are not touched. New nodes then sync from zero until you start it again.", type: "remove master", danger: true,
    run: (v, c) => runAction("Remove master", {action: "keeper_remove", confirm: c})});
  if (a === "seed") {
    const src = SLOTS.map(slot).filter(x => x.data);
    if (!src.length) return info("Sync a node", "No node has a blockchain yet.");
    const h = x => (x.rpc ? x.height : x.last_height) || 0, best = [...src].sort((a, b) => h(b) - h(a))[0];
    return ask({title: "Sync master from a node", fields: [["from", "Copy from", String(best.n), src.map(x => [x.n, `${sn(x.n)} · ${h(x) ? `height ${num(h(x))}` : "height not known"}`])]],
      text: "Replaces master with a copy of this node's chain, then starts it. The node is stopped while it is read (a few minutes) and started again right after.",
      run: v => runAction("Sync master from a node", {action: "keeper_seed", params: {from: +v.from}})});
  }
}

/* ---------------------------------------------------------------- render */
function header() {
  if (!S) return;
  const s = S.server;
  $("host").innerHTML = esc(s.hostname) + (S.busy ? ` · busy: ${esc(S.busy)} · <a href="#" id="busyShow">show output</a>` : "");
  if ($("busyShow")) $("busyShow").onclick = e => { e.preventDefault(); watch(S.busy_id, S.busy, false); };
  const items = [["Node ID", s.name || "not set", s.name], ["Wallet", s.wallet_id ? short(s.wallet_id) : "not set", s.wallet_id], ["Image", s.image.split("/").pop(), s.image], ["Public IP", s.public_ip || "not set", s.public_ip]];
  /* A shortened value gets a popup with the full text on hover or keyboard focus; clicking it copies. */
  const html = items.map(([k, v, t]) => t && t !== v
    ? `<div class="has-full"><dt>${k}</dt><dd tabindex="0" data-copy="${esc(t)}">${esc(v)}</dd><span class="full" role="tooltip">${esc(t)}<small>Click to copy</small></span></div>`
    : `<div><dt>${k}</dt><dd>${esc(v)}</dd></div>`).join("");
  if ($("info").innerHTML !== html) $("info").innerHTML = html;   // redraw only on change, so an open popup stays
  const run = S.slots.filter(x => x.container === "running"), con = run.filter(srConnected), on = srOn();
  const [cls, text, tip] = !on ? ["idle", "Off", "Session Router is off: not routing. Click the switch to turn it on."]
    : !run.length ? ["warn", "On", "Session Router is on. No nodes are running; each gets its relay when it starts."]
    : con.length === run.length ? ["good", `${con.length}/${run.length}`, `Routing: all ${run.length} running nodes are connected to their Session Router relay.`]
    : ["warn", `${con.length}/${run.length}`, `${con.length} of ${run.length} running nodes are connected to their relay. A new relay takes a minute or two.`];
  const sw = `<button type="button" class="switch" role="switch" aria-checked="${on}" aria-label="Session Router" id="srSw" title="${on ? "Turn Session Router off" : "Turn Session Router on"}"><span></span></button>
    <div title="${esc(tip)}"><span class="srlabel">Session Router${S.session_router.version ? ` ${esc(S.session_router.version)}` : ""}${S.session_router.old || S.session_router.newer ? ` <b class="srupd" title="${S.session_router.old ? `${S.session_router.old} relay(s) run an older version` : `${esc(S.session_router.latest)} is out`}: see Tools &gt; Updates">update</b>` : ""}</span><span class="srstate"><i class="dot ${cls}"></i>${esc(text)}</span></div>`;
  if ($("sr").innerHTML !== sw) $("sr").innerHTML = sw;
  /* Alerts: red count = problems right now (decommissioned, deregistered); amber = alerts in the last 24 hours. */
  const a = S.alerts || {now: 0, recent: 0}, acls = a.now ? "bad" : a.recent ? "warn" : "";
  const atip = a.now ? `${a.now} problem${a.now > 1 ? "s" : ""} right now. Click to see.` : a.recent ? `No problems right now; ${a.recent} alert${a.recent > 1 ? "s" : ""} in the last 24 hours. Click to see.` : "No alerts. Click to check now.";
  const ab = `<button class="btn alertbtn ${acls}" id="alertsBtn" type="button" title="${esc(atip)}">Alerts${a.now || a.recent ? `<span class="count">${a.now || a.recent}</span>` : ""}</button>`;
  if ($("alerts").innerHTML !== ab) $("alerts").innerHTML = ab;
}
$("alerts").addEventListener("click", e => { if (e.target.closest("#alertsBtn")) runAction("Alerts", {action: "alerts"}).catch(err => info("Alerts", err.message)); });
$("sr").addEventListener("click", e => { if (!e.target.closest("#srSw") || !S) return;
  const on = srOn(), v = S.session_router.version, run = S.slots.filter(x => x.container === "running");
  if (on) return ask({title: "Turn Session Router off", text: "Removes the Session Router relays. Nodes keep running and keep earning: XEQM does not require Session Router yet.",
    run: () => runAction("Session Router off", {action: "session_router", params: {on: false}})});
  ask({title: "Turn Session Router on", text: `Downloads Session Router ${v} (XEQM Labs' release, checked against a pinned checksum) and runs one relay next to each running node, on UDP ports 1191 to 1202. `
    + `Nodes created by an older panel are re-created once so their relay can reach them: keys and data stay, each is offline for a minute or two. `
    + `XEQM does not require Session Router yet (planned for HF23), so rewards and uptime do not depend on it.${run.length ? "" : " No nodes are running now: each gets its relay when it starts."}`,
    run: () => runAction("Session Router on", {action: "session_router", params: {on: true}})});
});
$("info").addEventListener("click", e => { const d = e.target.closest("[data-copy]"); if (!d) return;
  const t = d.dataset.copy;
  (navigator.clipboard && window.isSecureContext ? navigator.clipboard.writeText(t) : Promise.reject()).then(() => toast("Copied " + t), () => toast(t)); });
function render(force) {
  header();
  const t = T[cur];
  /* Pages with forms are only redrawn on request, so typing is never lost. */
  if (!force && t.page && t.page !== "setup") return;
  const gi = groupOf(cur); last[gi] = cur;
  $("tabs").innerHTML = GROUPS.map((g, i) => `<button role="tab" data-group="${i}" aria-selected="${i === gi}">${g.name}</button>`).join("");
  const subs = `<div class="subs${GROUPS[gi].ids.length > 5 ? " many" : ""}" style="--n:${Math.max(5, GROUPS[gi].ids.length)}" role="group" aria-label="${GROUPS[gi].name}">${GROUPS[gi].ids.map(k => `<button data-tab="${k}" aria-pressed="${k === cur}">${T[k].tab}</button>`).join("")}</div>`;
  const keepY = window.scrollY;
  $("main").innerHTML = `<section>${subs}<div class="hero"><h2>${t.h}</h2><p class="muted">${t.p}</p></div><div id="body">${body(t)}</div></section>`;
  window.scrollTo(0, keepY);
  if (t.page === "keys") loadKeys();
  if (t.page === "server") loadServer();
  if (t.page === "settings") loadSettings();
  if (t.page === "backup") loadBackups();
  if (t.page === "tip") tipPage();
  if (t.page === "ssl") loadSSL();
  if (t.page === "appkeys") loadAppKeys();
  if (t.page === "tools") loadTools();
  if (t.page === "reports") loadReports();
  if (t.page === "scrape") loadScrape();
  if (t.page === "import" && S) importPage();
}
function body(t) {
  if (!S) return `<p class="muted">Loading…</p>`;
  if (t.page === "setup") return setupPage();
  if (t.page) return `<div id="pg"><p class="muted">Loading…</p></div>`;
  if (t.list) return `<div class="tiles">${t.list.map((c, k) => `<button class="tile" data-card="${k}"><b>${c[1]}</b><span>${c[2]}</span></button>`).join("")}</div>`;
  const cards = SLOTS.map(n => { const x = slot(n), why = RULES[t.rule](x);
    return `<button class="tile" data-card="${n}" aria-label="${t.tab} ${n}" ${why ? `title="${sn(n)} ${why}"` : ""}><b class="num">${n}</b>${pills(x)}<span class="cmd ${t.danger ? "err" : ""}">${x.pubkey ? short(x.pubkey) : sn(n)}${x.note ? " · " + esc(x.note) : ""}</span>${hl(x)}</button>`; }).join("");
  const gate = t.action === "create" && !(S.master_ready && S.master_ready[0]) ? `<p class="gate">${esc(S.master_ready ? S.master_ready[1] : "")} <button class="btn" data-goto="Set up">Go to Master</button></p>` : "";
  return `${gate}${MASTER_LOGS[t.action] ? masterLogTile() : ""}<div class="tiles">${cards}</div>${t.noAll ? "" : `<button class="btn all ${t.danger ? "bad" : "go"}" data-card="all">${t.all}</button>`}`;
}
/* Master's logs, at the top of the three Logs pages. */
const MASTER_LOGS = {stream: "stream", logs100: "100", logs200: "200"};
function masterLogTile() {
  const k = S.keeper, why = !k || k.state === "none" ? "has no container" : "";
  return `<div class="tiles master-logs"><button class="tile" data-master-log="1" ${why ? `title="Master ${why}"` : ""}><b>Master</b>
    <span class="pills"><span class="pill ${!k || k.state === "none" ? "idle" : k.state === "running" ? "good" : "warn"}">${!k || k.state === "none" ? "Not set up" : k.state === "running" ? "Running" : "Stopped"}</span></span>
    <span class="cmd">master</span><span class="small muted">parked master node</span></button></div>`;
}
function masterLog() {
  const t = T[cur], mode = MASTER_LOGS[t.action], k = S.keeper;
  if (!k || k.state === "none") return info(`${t.tab}: master`, "Master has no container, so it has no logs. Start it in Set up > Master.");
  runAction(`${t.tab}: master`, {action: "master_logs", params: {mode}}).catch(e => info(`${t.tab}: master`, e.message));
}
function setupPage() {
  const r = S.ready, chip = (ok, label, fix) => `<span class="pill ${ok ? "good" : "warn"}">${ok ? "✓" : "!"} ${label}</span>${ok || !fix ? "" : ` <button class="btn" data-goto="${fix}">Fix</button>`}`;
  const n = S.slots.filter(used).length;
  return `<div class="ready">${chip(r.docker, "Docker")}${chip(r.image, "Node image", "Tools:updates")}${chip(r.name, "Node ID", "Settings")}${chip(r.wallet, "Wallet address", "Settings")}${chip(r.ip, "Public IP", "Settings")}${chip(r.telegram, "Telegram", "Settings")}</div>
    ${parkedPanel()}
    <p class="muted">${n} of 12 slots in use. Pick an empty slot to add a node: <b>New node</b> makes new keys, <b>Import backup</b> brings nodes back from a backup file.</p>
    <div class="tiles">${SLOTS.map(i => { const x = slot(i);
      return `<button class="tile" data-slot="${i}"><b class="num">${i}</b>${pills(x)}<span class="cmd">${x.pubkey ? short(x.pubkey) : sn(i)}</span>${hl(x)}</button>`; }).join("")}</div>
    ${(() => { const rs = SLOTS.filter(i => slot(i).restored && slot(i).container === "none");
      return `<div class="row all-row"><button class="btn" data-goto="Import backup">Import backup</button>${rs.length ? `<button class="btn bad" id="startRestored">Start restored nodes (${rs.length})</button>` : ""}</div>`; })()}
    <p class="muted small">Telegram is optional. Export a backup of your keys (Server &gt; Export backup) after adding nodes, and keep the file safe.</p>`;
}

/* ---------------------------------------------------------------- dialog and jobs */
function btns(list) { $("scBtns").innerHTML = ""; for (const [label, cls, fn] of list) { const b = document.createElement("button"); b.className = "btn " + cls; b.textContent = label; b.onclick = fn; $("scBtns").append(b); } }
function state(cls, t) { $("scState").hidden = false; $("scState").className = "pill " + cls; $("scState").textContent = t; }
function open() { if (!$("dlg").open) $("dlg").showModal(); $("dlg").scrollTop = 0; }
function shut() { stopPolling(true); $("dlg").close(); }
function stopPolling(kill) {
  clearTimeout(poll); poll = null;
  /* Only a live log stream is stopped when its window closes. Other actions keep running in the background. */
  if (kill && job && job.live && !job.done) api(`/api/job/${job.id}/stop`, {}).catch(() => {});
  job = null;
}
/* Ask first (text, fields, type-to-confirm), then run. */
function ask({title, text, fields = [], type = "", danger = false, line = "", run}) {
  stopPolling(false);
  $("scT").textContent = title; state("idle", "Not started"); $("scOut").hidden = true;
  $("scBody").innerHTML = `${text ? `<p>${esc(text)}</p>` : ""}${fields.map(([id, label, val, ph]) => `<label for="f-${id}">${esc(label)}</label>${Array.isArray(ph) ? `<select id="f-${id}">${ph.map(([v, l]) => `<option value="${esc(v)}" ${String(v) === String(val) ? "selected" : ""}>${esc(l)}</option>`).join("")}</select>` : id === "key" ? `<textarea id="f-${id}" rows="4" spellcheck="false" placeholder="${esc(ph || "")}"></textarea>` : `<input type="text" id="f-${id}" value="${esc(val || "")}" placeholder="${esc(ph || "")}" autocomplete="off" spellcheck="false">`}`).join("")}
    ${type ? `<label for="typed">Type <b>${esc(type)}</b> to confirm</label><input type="text" id="typed" autocomplete="off" spellcheck="false">` : ""}<p class="err" id="scErr" hidden></p>${line ? `<p class="cmd">${esc(line)}</p>` : ""}`;
  btns([["Cancel", "", shut], ["Run", danger ? "bad" : "go", async () => {
    const vals = Object.fromEntries(fields.map(([id]) => [id, $("f-" + id).value.trim()]));
    const confirm = type ? $("typed").value.trim() : "";
    if (type && confirm !== type) { $("scErr").textContent = `Type ${type} to confirm.`; $("scErr").hidden = false; return; }
    try { await run(vals, confirm); } catch (e) { $("scErr").textContent = e.message; $("scErr").hidden = false; }
  }]]);
  open();
  const first = $("scBody").querySelector("input,textarea"); if (first) first.focus();
}
async function runAction(title, body) {
  const r = await api("/api/action", body);
  watch(r.job, title, body.action === "stream" || (body.action === "master_logs" && body.params.mode === "stream"));
}
/* Select all and Copy for the output window. Copy falls back to the older method if the clipboard API is not allowed. */
function selectOut() { const r = document.createRange(); r.selectNodeContents($("scOut")); const sel = getSelection(); sel.removeAllRanges(); sel.addRange(r); $("scOut").focus(); }
function copyOut() {
  const text = $("scOut").textContent;
  const old = () => { selectOut(); try { document.execCommand("copy") ? toast("Copied") : toast("Selected. Press Ctrl+C to copy."); } catch { toast("Selected. Press Ctrl+C to copy."); } };
  if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(() => toast(`Copied ${text.split("\n").length} lines`), old); else old();
}
function toggleWrap() { const on = $("scOut").classList.toggle("wrap"); localStorage.setItem("xeqmWrap", on ? "1" : ""); }
const COPY = [["Select all", "", selectOut], ["Copy", "", copyOut], ["Wrap lines", "", toggleWrap]];
if (localStorage.getItem("xeqmWrap")) $("scOut").classList.add("wrap");
function watch(id, title, live) {
  stopPolling(false);
  job = {id, next: 0, done: false, live};
  $("scT").textContent = title; state("good", live ? "Live" : "Running");
  $("scBody").innerHTML = "";
  const out = $("scOut"); out.hidden = false; out.textContent = "";
  btns(live ? [["Stop", "", () => stopPolling(true)], ...COPY, ["Close", "go", shut]] : [...COPY, ["Close", "go", shut]]);
  open();
  const tick = async () => {
    if (!job || job.id !== id) return;
    try {
      const r = await api(`/api/job/${id}?from=${job.next}`);
      if (r.lines.length) {
        const end = out.scrollHeight - out.scrollTop - out.clientHeight < 40;
        out.textContent = (out.textContent + r.lines.join("\n") + "\n").split("\n").slice(-3000).join("\n");
        if (end) out.scrollTop = out.scrollHeight;
      }
      job.next = r.next;
      if (r.done) { job.done = true; state(r.ok ? "good" : "bad", r.ok ? "Done" : "Failed"); btns([...COPY, ["Close", "go", shut]]); refresh(); if (T[cur].page === "backup" && $("bkTable")) loadBackups(); if (T[cur].page === "ssl" && $("sslBox")) loadSSL(); if (paneOpen("updates") && $("updBox")) loadUpdates(); if (paneOpen("images") && $("imgRe")) loadImages(); return; }
    } catch (e) { state("warn", "Lost"); out.textContent += `\n${e.message}\n`; return; }
    poll = setTimeout(tick, 700);
  };
  tick();
}

/* A node card: check the rule here first, then ask, then run. */
function nodeCard(k) {
  const t = T[cur];
  if (t.action === "create" && !(k === "all" ? SLOTS.filter(n => slot(n).container === "none" && !slot(n).keys).every(n => slot(n).chain_ok) : slot(+k).chain_ok)
      && masterGate(k === "all" ? t.all : `${t.tab}: ${sn(+k)}`)) return;
  if (t.action === "resync" && masterGate(k === "all" ? t.all : `${t.tab}: ${sn(+k)}`)) return;
  if (t.action === "start") {
    const list = k === "all" ? SLOTS.map(slot).filter(x => !RULES.stopped(x)) : [slot(+k)];
    const old = list.filter(x => (x.stopped_for || 0) >= 86400), ready = S.master_ready && S.master_ready[0];
    if (old.length && !RULES[t.rule](slot(k === "all" ? list[0].n : +k))) {
      const title = k === "all" ? t.all : `${t.tab}: ${sn(+k)}`, slots = k === "all" ? "all" : +k;
      const lines = old.map(x => `${sn(x.n)} stopped ${days(x.stopped_for)} ago (about ${num(Math.floor(x.stopped_for / 60))} blocks behind)`).join("; ");
      if (!ready) return ask({title, text: `${lines}. Master is not synced, so ${old.length > 1 ? "they catch" : "it catches"} up on ${old.length > 1 ? "their" : "its"} own after starting.`, run: () => runAction(title, {action: "start", slot: slots, params: {}})});
      return ask({title, text: `${lines}.`, fields: [["how", "How to catch up", "refresh", [["refresh", "Refresh from master first (recommended): copy master's chain in, then start"], ["catchup", "Start and catch up on its own (more CPU, takes longer)"]]]],
        run: v => runAction(title, {action: "start", slot: slots, params: {refresh: v.how === "refresh"}})});
    }
  }
  if (k === "all" && t.action === "create") {
    const free = SLOTS.filter(n => slot(n).container === "none" && !slot(n).keys), restored = SLOTS.filter(n => slot(n).container === "none" && slot(n).keys);
    if (!free.length) return info(t.all, restored.length ? `No empty slots. ${restored.map(sn).join(", ")} have restored keys: start them with Set up > Start restored nodes.` : "All 12 slots are in use.");
    return ask({title: t.all, fields: [["count", `How many (1 to ${free.length})`, String(free.length)], ...(chainField() ? [chainField()] : [])],
      text: `Creates new nodes with new keys in the lowest empty slots (${free.map(sn).join(", ")}), one after another. Each one first gets a copy of master (${esc(S.master_ready[1])}), so it only syncs the last few blocks.${restored.length ? ` ${restored.map(sn).join(", ")} have restored keys and are left out: start them with Set up > Start restored nodes.` : ""}`,
      run: v => runAction(t.all, {action: "create", slot: "all", params: {count: v.count, chain: v.chain || "none"}})});
  }
  if (k === "all") {
    const ok = SLOTS.filter(n => used(slot(n)) && !RULES[t.rule](slot(n)));
    if (!ok.length) return info(t.all, "No node can do this right now.");
    const type = t.danger ? `${t.action} all` : "";
    const go = (vals, confirm) => runAction(t.all, {action: t.action, slot: "all", params: vals, confirm});
    if (t.ask || t.fields || type) return ask({title: t.all, text: `${t.ask ? t.ask() + " " : ""}Runs on ${ok.map(sn).join(", ")}.`, fields: t.fields || [], type, danger: t.danger, run: go});
    return go({}, "").catch(e => info(t.all, e.message));
  }
  const n = +k, x = slot(n), why = RULES[t.rule](x);
  if (why) return info(`${t.tab}: ${sn(n)}`, `${sn(n)} ${why}.`);
  const type = t.type ? t.type(x) : t.danger ? `${t.action} ${sn(n)}` : "";
  const go = (vals, confirm) => runAction(`${t.tab}: ${sn(n)}`, {action: t.action, slot: n, params: vals, confirm});
  const fields = t.action === "create" && x.restored ? [OLD_SERVER] : t.action === "create" && chainField() ? [chainField()] : t.fields || [];
  if (t.ask || fields.length || type) return ask({title: `${t.tab}: ${sn(n)}`, text: t.ask ? t.ask(x) : "", fields, type, danger: t.danger || !!type, run: go});
  go({}, "").catch(e => info(t.tab, e.message));
}
function listCard(k) {
  const [action, title, , o] = T[cur].list[k];
  if (o.about) { stopPolling(false); $("scT").textContent = "About"; $("scState").hidden = true; $("scOut").hidden = true; $("scBody").innerHTML = ABOUT; btns([["Close", "go", shut]]); return open(); }
  const go = () => runAction(title, {action, params: o.params || {}});
  if (o.ask) return ask({title, text: o.ask, run: go});
  go().catch(e => info(title, e.message));
}
function info(title, msg) { stopPolling(false); $("scT").textContent = title; state("warn", "Cannot run"); $("scOut").hidden = true; $("scBody").innerHTML = `<p>${esc(msg)}</p>`; btns([["Close", "go", shut]]); open(); }

/* ---------------------------------------------------------------- server overview */
let srvTimer = null;
const GiB = 1024 ** 3;
const bytes = b => b >= GiB * 1000 ? (b / GiB / 1024).toFixed(2) + " TiB" : b >= GiB ? (b / GiB).toFixed(1) + " GiB" : b >= 1048576 ? (b / 1048576).toFixed(0) + " MiB" : (b / 1024).toFixed(0) + " KiB";
const rate = b => b >= 1048576 ? (b / 1048576).toFixed(1) + " MiB/s" : (b / 1024).toFixed(0) + " KiB/s";
const pct = (a, b) => b ? Math.min(100, Math.round(a * 100 / b)) : 0;
const level = (p, warn = 70, bad = 90) => p >= bad ? "bad" : p >= warn ? "warn" : "good";
const bar = (p, cls) => `<div class="bar" role="progressbar" aria-valuenow="${p}" aria-valuemin="0" aria-valuemax="100"><i class="${cls || level(p)}" style="width:${p}%"></i></div>`;
const upFor = s => { const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60); return d ? `${d} d ${h} h` : h ? `${h} h ${m} min` : `${m} min`; };
/* Blockchain card: master's chain (the download size of Export blockchain), its sync state, and how fast it grows. */
let chainSeen = null;
function parkedCard(k, box, kv) {
  if (!k) return box("Blockchain", `<p class="muted small">Master is not set up. Start it in Set up &gt; Master; this card follows its blockchain. Master is the one copy that syncs from the network, and the size of the Export blockchain download.</p>`);
  const ps = parkedSync(k), now = Date.now();
  if (!chainSeen || chainSeen.node !== "parked" || now - chainSeen.t >= 300000) chainSeen = {node: "parked", size: k.size, t: now, rate: chainSeen && chainSeen.node === "parked" ? chainSeen.rate : ""};
  else if (now - chainSeen.t >= 60000) chainSeen.rate = (k.size - chainSeen.size) > 0 ? `${bytes((k.size - chainSeen.size) / ((now - chainSeen.t) / 3600000))} per hour` : "not growing";
  return box("Blockchain", `<div class="big">${bytes(k.size)}</div><p class="small muted" style="margin:-4px 0 6px">Master · the download size of Export blockchain</p>${ps.pct !== null ? bar(ps.pct, ps.synced ? "good" : "warn") : ""}${kv([
    ["State", k.state === "none" ? "not created" : esc(k.state)], ["Sync", esc(ps.text)], ["Growing", chainSeen.rate || "measuring…"]])}`);
}
async function loadServer() {
  clearTimeout(srvTimer); srvTimer = null;
  if (T[cur].page !== "server" || !$("pg")) return;
  let r; try { r = await api("/api/server"); } catch (e) { $("pg").innerHTML = `<p class="err">${esc(e.message)}</p>`; srvTimer = setTimeout(loadServer, 5000); return; }
  if (T[cur].page !== "server" || !$("pg")) return;
  const c = r.cpu, m = r.memory, used = m.total - m.available, mp = pct(used, m.total), lp = pct(r.load[0], r.cores);
  const cpuNote = c.steal >= 10 ? `<span class="small err">Steal ${c.steal}%: the host is giving this server less CPU than it was sold.</span>`
    : c.iowait >= 20 ? `<span class="small err">Waiting on disk ${c.iowait}%: the disk is the bottleneck.</span>` : "";
  const box = (title, inner) => `<div class="stat"><h3>${title}</h3>${inner}</div>`;
  const kv = rows => `<dl class="kv">${rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>`;
  const nodeSize = Object.fromEntries(r.nodes.map(n => [n.name, n.size]));
  $("pg").innerHTML = `<div class="stats">
    ${box("CPU", `<div class="big">${c.used}%</div>${bar(Math.round(c.used))}${kv([["Cores", r.cores], ["Load", `${r.load.map(x => x.toFixed(2)).join(" · ")} <span class="muted small">(1, 5, 15 min)</span>`], ["User · system", `${c.user}% · ${c.system}%`], ["Disk wait · steal", `${c.iowait}% · ${c.steal}%`]])}${lp >= 100 ? `<span class="small err">Load is above the core count: more work than CPU.</span>` : ""}${cpuNote}`)}
    ${box("Memory", `<div class="big">${mp}%</div>${bar(mp)}${kv([["Used", `${bytes(used)} of ${bytes(m.total)}`], ["Available", bytes(m.available)], ["Cache", bytes(m.cache)], ["Swap", m.swap_total ? `${bytes(m.swap_used)} of ${bytes(m.swap_total)}` : "none"]])}`)}
    ${box("Disk", r.disks.map(d => { const p = pct(d.used, d.total); return `<p class="small"><b>${esc(d.label)}</b> <span class="muted">${bytes(d.used)} of ${bytes(d.total)}, ${bytes(d.free)} free</span></p>${bar(p, level(p, 80, 92))}`; }).join("") + kv([["Read · write", `${rate(r.disk_io.read)} · ${rate(r.disk_io.write)}`]]))}
    ${box("Network", kv([["Down", rate(r.net.rx)], ["Up", rate(r.net.tx)]]))}
    ${parkedCard(r.keeper, box, kv)}
    ${box("System", kv([["Host", esc(r.hostname)], ["Up for", upFor(r.uptime)], ["OS", esc(r.os)], ["Kernel", esc(r.kernel)], ["CPU", esc(r.cpu_model)]]))}
  </div>
  <h3 class="sec-title">Nodes</h3>
  ${r.containers.length || r.nodes.length ? `<div class="scrollx"><table class="keys"><thead><tr><th>Node</th><th>CPU</th><th>Memory</th><th>Data on disk</th><th>Network in / out</th><th>Disk read / write</th></tr></thead><tbody>
    ${[...new Set([...r.containers.map(x => x.name), ...r.nodes.map(x => x.name)])].sort().map(name => { const x = r.containers.find(c => c.name === name);
      return `<tr><td><b>${esc(name)}</b></td><td>${x ? esc(x.cpu) : `<span class="muted">not running</span>`}</td><td>${x ? `${esc(x.mem.split(" / ")[0])} <span class="muted small">${esc(x.mem_pct)}</span>` : ""}</td><td>${nodeSize[name] != null ? bytes(nodeSize[name]) : ""}</td><td>${x ? esc(x.net) : ""}</td><td>${x ? esc(x.block) : ""}</td></tr>`; }).join("")}
    </tbody></table></div><p class="muted small">Container CPU is a share of one core: 200% means two full cores.</p>` : `<p class="muted">No nodes yet.</p>`}
  <h3 class="sec-title">Busiest processes</h3>
  <div class="scrollx"><table class="keys"><thead><tr><th>Process</th><th>PID</th><th>CPU</th><th>Memory</th></tr></thead><tbody>
    ${r.processes.map(p => `<tr><td>${esc(p.name)}</td><td class="mono">${esc(p.pid)}</td><td>${esc(p.cpu)}%</td><td>${bytes(p.rss)} <span class="muted small">${esc(p.mem)}%</span></td></tr>`).join("")}
  </tbody></table></div>
  <p class="muted small">Updated ${new Date().toLocaleTimeString()}.</p>`;
  srvTimer = setTimeout(loadServer, 5000);
}

/* ---------------------------------------------------------------- keys list */
async function loadKeys() {
  let r; try { r = await api("/api/keys"); } catch (e) { $("pg").innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  const k = r.keys;
  if (!k.length) { $("pg").innerHTML = `<p class="muted">No keys yet. Create a node in New node, then use Public keys.</p>`; return; }
  $("pg").innerHTML = `<div class="row"><button class="btn go" id="kCopy">Copy all</button><button class="btn" id="kSave">Download as text</button></div>
    <div class="scrollx"><table class="keys klist"><thead><tr><th>Node</th><th>Public key</th><th>Registration</th></tr></thead><tbody>
    ${k.map((x, i) => `<tr class="pick" data-key="${i}" tabindex="0"><td><b>${x.name}</b></td><td class="mono">${esc(x.pubkey)}</td><td>${x.register_cmd ? `<button class="btn go sm" data-reg="${i}" title="Copy the registration command">Copy</button> ${esc(REG_KIND[x.registration] || x.registration)} <span class="small muted">${esc((x.register_time || "").replace("T", " ").slice(0, 16))}</span>` : `<span class="muted">none yet</span>`}</td></tr>`).join("")}
    </tbody></table></div>`;
  /* Plain text, one block per node: the keys, then the registration command on its own line (easy to select). */
  const text = all => {
    const line = "=".repeat(72), when = t => (t || "").replace("T", " ");
    const head = [`XEQM service node keys`, `Server:  ${S.server.name || S.server.hostname || "-"}${S.server.public_ip ? `  (${S.server.public_ip})` : ""}`,
      `Saved:   ${new Date().toISOString().slice(0, 16).replace("T", " ")} UTC`, `Nodes:   ${all.map(x => x.name).join(", ")}`, "",
      "Public keys only. The secret key files (key_ed25519, key_bls) are not in this file;",
      "back those up with Server > Export backup.", ""];
    const node = x => [line, `${x.name}${x.register_cmd ? `   ·   ${REG_KIND[x.registration] || x.registration} registration` : ""}`, line, "",
      `Public key   ${x.pubkey || "-"}`, `x25519       ${x.x25519_pubkey || "-"}`, `BLS          ${x.bls_pubkey || "-"}`, "",
      ...(x.register_cmd
        ? [`Registration command (${REG_KIND[x.registration] || x.registration}, made ${when(x.register_time)})`,
           "Paste this line into your wallet (xeqm-wallet-cli) and confirm there:", "", x.register_cmd, ""]
        : ["Registration command: none yet", ""])];
    return (all.length > 1 ? head : []).concat(...all.map(node)).join("\n");
  };
  $("kCopy").onclick = () => navigator.clipboard.writeText(text(k)).then(() => toast("Copied all keys"), () => toast("Copy failed. Use Download."));
  $("kSave").onclick = () => { const a = document.createElement("a"); a.href = URL.createObjectURL(new Blob([text(k)], {type: "text/plain"})); a.download = `${S.server.name || "xeqm"}-keys.txt`; a.click(); };
  $("pg").querySelectorAll("[data-reg]").forEach(b => b.onclick = e => { e.stopPropagation(); const x = k[+b.dataset.reg]; copyText(x.register_cmd, `${x.name} registration command`); });
  $("pg").querySelectorAll("tr.pick").forEach(tr => tr.onclick = tr.onkeydown = e => { if (e.type === "keydown" && e.key !== "Enter") return;
    if (e.target.closest("[data-reg]")) return;
    keyPopup(k[+tr.dataset.key], text); });
}

/* One node's keys. The registration command comes first: it is what goes into the wallet. */
const REG_KIND = {solo: "200k solo", pool: "100k pool"};
function keyPopup(x, text) {
  stopPolling(false);
  const reg = x.register_cmd
    ? `<div class="regbox"><h3>Registration command <span class="pill good">${esc(REG_KIND[x.registration] || x.registration)}</span></h3>
        <p class="small muted">Made ${esc((x.register_time || "").replace("T", " "))}. Paste it into your wallet (xeqm-wallet-cli) and confirm there. Nothing is staked until you do.</p>
        <p class="tipline" id="kReg">${esc(x.register_cmd)}</p>
        <div class="row"><button class="btn go" id="kRegCopy">Copy registration command</button></div></div>`
    : `<div class="regbox"><h3>Registration command</h3><p class="small">None yet. Get one with Set up &gt; 200k solo registration or 100k pool registration; the node must be synced.</p>
        <div class="row"><button class="btn" data-goto="200k solo registration">200k solo registration</button><button class="btn" data-goto="100k pool registration">100k pool registration</button></div></div>`;
  const keys = [["Public key", x.pubkey], ["x25519", x.x25519_pubkey], ["BLS", x.bls_pubkey]];
  $("scT").textContent = `Keys: ${x.name}`; $("scState").hidden = true; $("scOut").hidden = true;
  $("scBody").innerHTML = `${reg}<h3 class="sec-title">Public keys</h3><table class="keys kpop"><tbody>${keys.map(([l, v], i) => `<tr><th>${l}</th><td class="mono">${v ? esc(v) : `<span class="muted">not read yet (Set up &gt; Public keys)</span>`}</td><td>${v ? `<button class="btn" data-kc="${i}">Copy</button>` : ""}</td></tr>`).join("")}</tbody></table>
    ${x.register_cmd ? `<p class="small muted">A new registration replaces this one. Only the latest command is kept for each node.</p>` : ""}`;
  if ($("kRegCopy")) $("kRegCopy").onclick = () => copyText(x.register_cmd, "registration command");
  $("scBody").querySelectorAll("[data-kc]").forEach(b => b.onclick = () => copyText(keys[+b.dataset.kc][1], keys[+b.dataset.kc][0].toLowerCase()));
  $("scBody").querySelectorAll("[data-goto]").forEach(b => b.addEventListener("click", shut));
  btns([["Copy all as text", "", () => copyText(text([x]), "all keys")], ["Close", "go", shut]]); open();
}

/* ---------------------------------------------------------------- settings */
const FORM = {
  server: [["name", "Node ID", "Name of this server in reports and Telegram, like xsn01"], ["wallet_id", "Wallet address", "Your XEQM address. Used for new registrations"], ["public_ip", "Public IP", "Found during setup. Takes effect when a container is created again"]],
  backup: [["key_backup", "Weekly key backup", "A time like 03:00, or off", "schedule"], ["key_backup_day", "Key backup day", "mon, tue, wed, thu, fri, sat or sun (sun by default), or daily", "schedule"],
    ["keep", "Backups to keep", "Automatic key backups kept on this server. Imported backups stay until you delete them"]],
  telegram: [["chat_id", "Chat ID", "The chat or group that gets the messages"], ["token", "Bot token", "From @BotFather"]],
  schedule: [["health_check", "Health check", "Minutes between checks. A node that stops answering is restarted. 0 for off"], ["health_fails", "Failed checks before restart", "1 restarts on the first failed check (like the old cron job); 2 waits for a second one"], ["restart_all", "Restart all nodes", "Hours, at fixed times like cron: 12 = 00:00 and 12:00 server time. Running nodes only. 0 for off"]]};
const TITLES = {server: "This server", backup: "Key backups", telegram: "Telegram", schedule: "Schedule"};
let view = "form";
async function loadSettings() {
  try { CFG = await api("/api/config"); } catch (e) { $("pg").innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  const c = CFG, fld = (sec, [k, label, help]) => {
    const secret = sec === "telegram" && k === "token";
    const ph = secret ? (c.telegram.token_set ? `Saved, ends in ${c.telegram.token_last4}. Type to replace` : "123456789:AA...") : "";
    return `<div class="fld"><label for="c-${sec}-${k}">${label}</label><input type="${secret ? "password" : "text"}" id="c-${sec}-${k}" data-sec="${sec}" data-key="${k}" value="${secret ? "" : esc(c[sec][k])}" placeholder="${esc(ph)}" autocomplete="off" spellcheck="false"><span class="small">${help}</span></div>`; };
  const modes = `<div class="modes"><button data-view="form" aria-pressed="${view === "form"}"><b>Settings</b><span>Grouped fields with checks</span></button><button data-view="text" aria-pressed="${view === "text"}"><b>Config file</b><span>Edit every line of xeqm.cfg</span></button></div>`;
  if (view === "text") {
    const raw = await api("/api/config/raw");
    $("pg").innerHTML = `${modes}<form id="rawForm" class="cfgform"><div class="fld"><label for="c-text">xeqm.cfg</label><textarea id="c-text" rows="24" spellcheck="false" wrap="off">${esc(raw.text)}</textarea><span class="muted small">The Telegram token shows as ******** and is kept unless you replace it. The old file is kept as xeqm.cfg.bak.</span></div><p class="err" id="cfgErr" hidden></p><div class="row"><button class="btn go">Save</button><button class="btn" type="button" id="cfgSel">Select all</button><button class="btn" type="button" id="cfgCopy">Copy</button></div></form>`;
    $("cfgSel").onclick = () => { $("c-text").focus(); $("c-text").select(); };
    $("cfgCopy").onclick = () => { const t = $("c-text").value, old = () => { $("c-text").focus(); $("c-text").select(); try { document.execCommand("copy") ? toast("Copied") : toast("Selected. Press Ctrl+C to copy."); } catch { toast("Selected. Press Ctrl+C to copy."); } };
      if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(t).then(() => toast(`Copied ${t.split("\n").length} lines`), old); else old(); };
    $("rawForm").onsubmit = async e => { e.preventDefault(); try { await api("/api/config/raw", {text: $("c-text").value}); toast("Saved"); refresh(); } catch (err) { $("cfgErr").textContent = err.message; $("cfgErr").hidden = false; } };
    return;
  }
  const box = (sec, extra = "", buttons = "") => `<form class="bwbox" data-form="${sec}"><h3>${TITLES[sec]}</h3><div class="fields">${FORM[sec].map(f => fld(f[3] || sec, f)).join("")}</div>${extra}<div class="row"><button class="btn go">Save</button>${buttons}</div><p class="bwmsg" role="status"></p></form>`;
  const ipBtn = `<button class="btn" type="button" id="detectIp">Detect public IP</button>`;
  $("pg").innerHTML = `${modes}<p class="muted small">Saved in /root/xeqm-node-panel/xeqm.cfg, which only root can read. The old file is kept as xeqm.cfg.bak.</p><div class="bwgrid">
    ${box("server", "", ipBtn)}
    ${box("backup")}
    ${box("telegram", "", `<button class="btn" type="button" data-test="test_telegram">Send test message</button>${c.telegram.token_set ? `<button class="btn bad" type="button" id="clearTok">Remove token</button>` : ""}`)}
    ${box("schedule")}
    <form class="bwbox" id="pwForm" autocomplete="off"><h3>Panel login</h3>
      <p class="small muted">The user name and password for this panel. The password is stored only as a hash. Changing it logs out every other browser; this one stays logged in.</p>
      <div class="fields"><div class="fld"><label for="pwUser">User name</label><input type="text" id="pwUser" value="${esc(S.login_user || "")}" autocomplete="username" spellcheck="false"></div>
        <div class="fld"><label for="pwCur">Current password</label><input type="password" id="pwCur" autocomplete="current-password"></div>
        <div class="fld"><label for="pwNew">New password</label><input type="password" id="pwNew" autocomplete="new-password" placeholder="at least 16 characters"></div>
        <div class="fld"><label for="pwNew2">New password again</label><input type="password" id="pwNew2" autocomplete="new-password"></div></div>
      <div class="row"><button class="btn go">Change login</button><button class="btn bad" type="button" id="pwAll">Log out everywhere</button></div><p class="bwmsg" id="pwMsg" role="status"></p></form>
    <div class="bwbox"><h3>SSH login keys</h3><div id="sshList" class="muted small">Loading…</div>
      <div class="row"><button class="btn go" type="button" id="sshAdd">Add SSH key</button><button class="btn bad" type="button" id="noPw">Disable password login</button></div></div></div>`;
  $("pwForm").onsubmit = async e => { e.preventDefault(); const say = (c, t) => { $("pwMsg").className = "bwmsg " + c; $("pwMsg").textContent = t; };
    if (!$("pwCur").value) return say("bad", "Enter your current password.");
    if ($("pwNew").value.length < 16) return say("bad", "The new password must be at least 16 characters.");
    if ($("pwNew").value !== $("pwNew2").value) return say("bad", "The two new passwords are not the same.");
    try { const r = await api("/api/password", {current: $("pwCur").value, user: $("pwUser").value.trim(), password: $("pwNew").value});
      ["pwCur", "pwNew", "pwNew2"].forEach(i => $(i).value = ""); S.login_user = r.user; $("pwUser").value = r.user;
      say("ok", `Saved. Log in as ${r.user} with the new password from now on. Every other browser is logged out.`);
    } catch (err) { say("bad", err.message); $("pwCur").value = ""; } };
  $("pwAll").onclick = () => ask({title: "Log out everywhere", danger: true, text: "Ends every session of this panel, in every browser, this one too. You log in again afterwards.",
    run: async () => { await api("/api/logout-all", {}).catch(() => {}); location.replace("/"); }});
  document.querySelectorAll("form[data-form]").forEach(f => f.onsubmit = async e => {
    e.preventDefault(); const sec = f.dataset.form, msg = f.querySelector(".bwmsg");
    const vals = {};   // grouped by config section: a box can hold fields from more than one
    for (const i of f.querySelectorAll("input[data-key]")) (vals[i.dataset.sec] ||= {})[i.dataset.key] = i.value;
    try { await api("/api/config", vals); msg.className = "bwmsg ok"; msg.textContent = "Saved."; refresh(); if (sec === "telegram") loadSettings(); }
    catch (err) { msg.className = "bwmsg bad"; msg.textContent = err.message; } });
  $("detectIp").onclick = async () => { try { const r = await api("/api/detect-ip"); if (r.ip) { $("c-server-public_ip").value = r.ip; toast(`Found ${r.ip}. Save to keep it.`); } else toast("Could not find the public IP."); } catch (e) { toast(e.message); } };
  document.querySelectorAll("[data-test]").forEach(b => b.onclick = () => runAction(b.textContent, {action: b.dataset.test}).catch(e => info(b.textContent, e.message)));
  if ($("clearTok")) $("clearTok").onclick = async () => { await api("/api/config", {clear_token: true}); toast("Token removed"); loadSettings(); };
  $("sshAdd").onclick = () => ask({title: "Add SSH key", text: "Paste your public key, the file that ends in .pub. Never paste the private key.", fields: [["key", "SSH public key", "", "ssh-ed25519 AAAAC3Nza... you@computer"]],
    run: v => runAction("Add SSH key", {action: "add_ssh_key", params: {key: v.key}}).then(loadSsh)});
  $("noPw").onclick = () => ask({title: "Disable password login", text: "After this, only SSH keys can log in to this server. If your key does not work, you are locked out. Test key login first.", type: "disable-password", danger: true,
    run: (v, c) => runAction("Disable password login", {action: "disable_password", confirm: c})});
  loadSsh();
}
/* Status > Reports: the report buttons, and what goes to Telegram on its own (stored in xeqm.cfg [telegram]). */
const REPORT_BOXES = [
  ["Node results", "The allowed downtime of each node, 01-12, sent on a schedule whether or not anything is wrong.",
    [["report_minutes", "Send", "At fixed clock times, like cron: every hour = :00, every 30 min = :00 and :30", [["0", "Off"], ["15", "Every 15 min"], ["30", "Every 30 min"], ["60", "Every hour"], ["70", "Every 1 h 10 min"], ["80", "Every 1 h 20 min"], ["90", "Every 1 h 30 min"], ["100", "Every 1 h 40 min"], ["110", "Every 1 h 50 min"], ["120", "Every 2 hours"], ["180", "Every 3 hours"], ["240", "Every 4 hours"], ["360", "Every 6 hours"], ["480", "Every 8 hours"], ["720", "Every 12 hours"], ["1440", "Daily at 00:00"]]]]],
  ["Alerts", "Sent only when something is wrong: a node decommissioned, deregistered or active again. Also when the health check restarts a node, or a key backup or upgrade stops.",
    [["alerts", "Alerts", "yes or no"], ["alert_every", "Check the network every", "Minutes, 5 to 60. Each problem is sent once, not on every check"]]],
  ["Server status", "Optional: CPU, memory, disk and each node's status line.",
    [["daily_status", "Daily status", "A time like 12:00, or off"], ["status_every", "Frequent status", "Minutes between messages, 0 for off"]]]];
/* What each schedule is set to right now, shown at the right of its box title. */
function reportState(b, t) {
  const ready = t.token_set && t.chat_id, on = [b === 0 ? +t.report_minutes > 0 : b === 1 ? t.alerts === "yes" : t.daily_status !== "off" || +t.status_every > 0][0];
  const rm = +t.report_minutes, what = b === 0 ? (rm < 60 ? `every ${rm} min` : rm === 60 ? "every hour" : rm === 1440 ? "daily at 00:00" : rm % 60 ? `every ${Math.floor(rm / 60)} h ${rm % 60} min` : `every ${rm / 60} hours`)
    : b === 1 ? `checks every ${t.alert_every} min`
    : [t.daily_status !== "off" ? `daily at ${t.daily_status}` : "", +t.status_every > 0 ? `every ${t.status_every} min` : ""].filter(Boolean).join(", ");
  if (!on) return `<span class="pill idle">Off</span>`;
  return ready ? `<span class="pill good">On · ${esc(what)}</span>` : `<span class="pill warn" title="Nothing is sent until Telegram is set up">On · ${esc(what)} · Telegram not set up</span>`;
}
async function loadReports() {
  let c; try { c = await api("/api/config"); } catch (e) { $("pg").innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  const t = c.telegram, ready = t.token_set && t.chat_id;
  const gate = ready ? "" : `<p class="gate">Telegram is not set up yet, so nothing is sent. Add the Chat ID and Bot token first. <button class="btn" data-goto="Settings">Go to Settings</button></p>`;
  $("pg").innerHTML = `${gate}<div class="tiles">${T[cur].list.map((x, k) => `<button class="tile" data-card="${k}"><b>${x[1]}</b><span>${x[2]}</span></button>`).join("")}</div>
    <div class="bwgrid">${REPORT_BOXES.map(([title, about, fields], b) => `<form class="bwbox" data-rep="${b}"><h3 class="boxhead">${title}${reportState(b, t)}</h3><p class="small muted">${about}</p><div class="fields">${fields.map(([k, label, help, opts]) =>
      `<div class="fld"><label for="r-${k}">${label}</label>${opts ? `<select id="r-${k}" data-key="${k}">${opts.map(([v, l]) => `<option value="${v}" ${v === t[k] ? "selected" : ""}>${l}</option>`).join("")}</select>` : `<input type="text" id="r-${k}" data-key="${k}" value="${esc(t[k])}" autocomplete="off" spellcheck="false">`}<span class="small">${help}</span></div>`).join("")}</div>
    <div class="row"><button class="btn go">Save</button></div><p class="bwmsg" role="status"></p></form>`).join("")}</div>`;
  document.querySelectorAll("form[data-rep]").forEach(f => f.onsubmit = async e => { e.preventDefault(); const vals = {}, msg = f.querySelector(".bwmsg");
    for (const i of f.querySelectorAll("[data-key]")) vals[i.dataset.key] = i.value.trim();
    try { await api("/api/config", {telegram: vals}); Object.assign(t, vals); f.querySelector("h3 .pill").outerHTML = reportState(+f.dataset.rep, t); msg.className = "bwmsg ok"; msg.textContent = "Saved."; }
    catch (err) { msg.className = "bwmsg bad"; msg.textContent = err.message; } });
}
/* Status > Scrape: the explorer address and which nodes to read (stored in xeqm.cfg [scrape]). */
const SCRAPE_FORM = [["explorer", "Explorer", "The XEQM explorer address"],
  ["free_slots", "Free slots", "Numbers to show as FREE, like 7 14"]];
const SCRAPE_EVERY = [["0", "Off"], ["15", "Every 15 min"], ["30", "Every 30 min"], ["60", "Every hour"], ["120", "Every 2 hours"], ["360", "Every 6 hours"], ["720", "Every 12 hours"]];
function scrapeState(c) {
  const m = +c.scrape.scrape_minutes, what = m < 60 ? `every ${m} min` : m === 60 ? "every hour" : `every ${m / 60} hours`, t = c.telegram;
  if (!m) return `<span class="pill idle">Off</span>`;
  return t.token_set && t.chat_id ? `<span class="pill good">On · ${what}</span>` : `<span class="pill warn" title="Nothing is sent until Telegram is set up">On · ${what} · Telegram not set up</span>`;
}
async function loadScrape() {
  let c; try { c = await api("/api/config"); } catch (e) { $("pg").innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  const keys = (c.scrape.extra_pubkeys.match(/[0-9a-f]{64}/g) || []);
  const rows = keys.map((k, i) => `<tr><td>${13 + i}</td><td class="cmd">${k}</td><td><button class="btn bad" type="button" data-rm="${i}">Remove</button></td></tr>`).join("");
  $("pg").innerHTML = `<div class="tiles">${T[cur].list.map((x, k) => `<button class="tile" data-card="${k}"><b>${x[1]}</b><span>${x[2]}</span></button>`).join("")}</div>
    <div class="bwgrid">
    <form class="bwbox" id="scrForm"><h3>Scrape settings</h3><div class="fields">${SCRAPE_FORM.map(([k, label, help]) =>
      `<div class="fld"><label for="s-${k}">${label}</label><input type="text" id="s-${k}" data-key="${k}" value="${esc(c.scrape[k])}" autocomplete="off" spellcheck="false"><span class="small">${help}</span></div>`).join("")}</div>
    <div class="row"><button class="btn go">Save</button></div><p class="bwmsg" role="status"></p></form>
    <div class="bwbox"><h3>Other nodes</h3><p class="small muted">Nodes on your other servers to include in the scrape. They are listed from 13, after this server's 01-12.</p>
      ${keys.length ? `<div class="scrollx"><table class="spec"><thead><tr><th>#</th><th>Public key</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>` : `<p class="muted">No other nodes yet.</p>`}
      <form id="addNode" class="fields" autocomplete="off"><div class="fld"><label for="s-add">Add a node</label><input type="text" id="s-add" placeholder="64-character public key" spellcheck="false"><span class="small">Paste one or more public keys, separated by spaces</span></div></form>
      <div class="row"><button class="btn go" type="submit" form="addNode">Add</button></div><p class="bwmsg" id="addMsg" role="status"></p></div>
    <form class="bwbox" id="schForm"><h3 class="boxhead">Schedule${scrapeState(c)}</h3><p class="small muted">Sends the scrape to Telegram at fixed clock times, like cron. If the explorer is down, the message is just "Explorer down".</p>
      <div class="fields"><div class="fld"><label for="s-scrape_minutes">Send</label><select id="s-scrape_minutes">${SCRAPE_EVERY.map(([v, l]) => `<option value="${v}" ${v === c.scrape.scrape_minutes ? "selected" : ""}>${l}</option>`).join("")}</select><span class="small">Every hour = :00, every 30 min = :00 and :30</span></div></div>
      <div class="row"><button class="btn go">Save</button></div><p class="bwmsg" role="status"></p></form></div>`;
  $("schForm").onsubmit = async e => { e.preventDefault(); const f = $("schForm"), msg = f.querySelector(".bwmsg"), v = $("s-scrape_minutes").value;
    try { await api("/api/config", {scrape: {scrape_minutes: v}}); c.scrape.scrape_minutes = v; f.querySelector("h3 .pill").outerHTML = scrapeState(c); msg.className = "bwmsg ok"; msg.textContent = "Saved."; }
    catch (err) { msg.className = "bwmsg bad"; msg.textContent = err.message; } };
  const saveKeys = async list => { await api("/api/config", {scrape: {extra_pubkeys: list.join(" ")}}); await loadScrape(); };
  $("addNode").onsubmit = async e => { e.preventDefault(); const say = t => { $("addMsg").className = "bwmsg bad"; $("addMsg").textContent = t; };
    const v = $("s-add").value.trim().toLowerCase(), add = v.split(/[\s,]+/).filter(Boolean);
    if (!add.length) return say("Paste a public key first.");
    const bad = add.filter(k => !/^[0-9a-f]{64}$/.test(k));
    if (bad.length) return say(`Not a public key (64 characters, 0-9 and a-f): ${short(bad[0])}`);
    const fresh = add.filter((k, i) => !keys.includes(k) && add.indexOf(k) === i);
    if (!fresh.length) return say("Already in the list.");
    try { await saveKeys([...keys, ...fresh]); toast(`Added ${fresh.length} node${fresh.length > 1 ? "s" : ""}`); } catch (err) { say(err.message); } };
  document.querySelectorAll("[data-rm]").forEach(b => b.onclick = () => { const i = +b.dataset.rm;
    ask({title: "Remove from the scrape", text: `Remove node ${13 + i} (${short(keys[i])}) from the scrape list? Only the list changes; the node itself is not touched. Nodes after it move up one number.`,
      danger: true, run: () => saveKeys(keys.filter((_, j) => j !== i)).then(() => { shut(); toast("Removed"); })}); });
  $("scrForm").onsubmit = async e => { e.preventDefault(); const f = $("scrForm"), vals = {}, msg = f.querySelector(".bwmsg");
    for (const i of f.querySelectorAll("input[data-key]")) vals[i.dataset.key] = i.value.trim();
    try { await api("/api/config", {scrape: vals}); msg.className = "bwmsg ok"; msg.textContent = "Saved."; }
    catch (err) { msg.className = "bwmsg bad"; msg.textContent = err.message; } };
}
/* Node image: name, whether it is downloaded, which nodes run an older one, and the buttons to update. */
function imageBox() {
  const img = CFG.server.image, nodes = S ? S.slots.filter(x => x.container !== "none") : [];
  const old = nodes.filter(x => x.image_current === false), have = S && S.ready.image;
  const k = S && S.keeper, mOld = !!(k && k.state !== "none" && k.image_current === false);
  const oldText = [old.length ? `${old.length} node${old.length > 1 ? "s" : ""}` : "", mOld ? "master" : ""].filter(Boolean).join(" and ");
  const state = !have ? `<span class="pill warn">Not downloaded</span>` : oldText ? `<span class="pill warn">${oldText} on an older image</span>` : `<span class="pill good">Downloaded${nodes.length ? ", all nodes up to date" : ""}</span>`;
  return `<form class="bwbox" id="imgForm"><h3>Node image</h3>
    <div class="fields"><div class="fld"><label for="c-image">Image</label><input type="text" id="c-image" value="${esc(img)}" autocomplete="off" spellcheck="false"><span class="small">Name and version, like ghcr.io/xeqmlabs/xeqm-node:v1.1.4. With :latest, Download image gets the newest one.</span></div></div>
    <div class="ready">${state}</div>
    ${old.length ? `<p class="small">Older image: ${old.map(x => x.name).join(", ")}</p>` : ""}
    <p class="small">To update: change the name if needed and Save, then Download image, then Upgrade nodes. Upgrade re-creates each node on the new image one at a time, with the same keys and data, waits for it to come back, then restarts its Session Router relay, before the next.</p>
    <div class="row"><button class="btn go">Save</button><button class="btn" type="button" id="imgPull">Download image</button><button class="btn" type="button" id="imgUp">Upgrade nodes</button></div>
    <p class="bwmsg" id="imgMsg" role="status"></p></form>`;
}
/* Session Router: the version this panel pins, what each relay runs, the newest release on GitHub, and Update relays.
   A new release is only reported: it is used once it is pinned in panel.json and the panel is updated. */
function srBox() {
  const r = S.session_router, rel = r.relays || {}, ids = Object.keys(rel).sort((a, b) => a - b);
  const pill = !r.ready ? ["warn", "Not downloaded"] : r.old ? ["warn", `${r.old} relay${r.old > 1 ? "s" : ""} on an older version`]
    : r.newer ? ["warn", `${r.latest} available`] : ["good", ids.length ? "All relays up to date" : "Up to date"];
  const slot = n => S.slots.find(x => x.n === +n) || {};
  const rows = ids.map(n => { const x = slot(n), cur = rel[n] === r.version;
    return `<tr><td>${esc(x.name || "sn" + String(n).padStart(2, "0"))}</td><td class="${cur ? "" : "err"}">${esc(rel[n] || "?")}</td><td>${srConnected(x) ? "connected" : `<span class="muted">${x.container === "running" ? "waiting" : "node stopped"}</span>`}</td></tr>`; }).join("");
  return `<div class="bwbox" id="srBox"><h3>Session Router <span class="pill ${pill[0]}">${esc(pill[1])}</span></h3>
    <dl class="kv"><dt>This panel</dt><dd>${esc(r.version)}${r.ready ? "" : " (not downloaded)"}</dd>
      <dt>Newest on GitHub</dt><dd>${r.check_error ? `<span class="err">${esc(r.check_error)}</span>` : esc(r.latest || "-")} · checked ${sinceCheck(r.checked)}</dd>
      <dt>Switch</dt><dd>${r.on ? "On" : "Off"}</dd></dl>
    ${rows ? `<div class="scrollx"><table class="spec"><thead><tr><th>Relay</th><th>Version</th><th>Status</th></tr></thead><tbody>${rows}</tbody></table></div>` : ""}
    ${r.newer ? `<p class="small"><b>${esc(r.latest)} is out.</b> It is used once it is pinned in panel.json (tag and checksum) and this panel is updated with Update panel. Then click Update relays.</p>` : ""}
    <p class="small">Update relays downloads ${esc(r.version)} if needed (checked against the pinned checksum) and moves each relay onto it, one at a time. A relay is down a few seconds; its node keeps running. If a download fails, relays stay on the version they run.</p>
    <div class="row"><button class="btn" type="button" id="srCheck">Check for release</button><button class="btn go" type="button" id="srUpd" ${!r.ready || r.old ? "" : "disabled"}>Update relays</button></div></div>`;
}
function wireSrBox() {
  $("srCheck").onclick = () => runAction("Session Router release check", {action: "sr_check"}).catch(e => info("Session Router", e.message));
  $("srUpd").onclick = () => ask({title: "Update relays", text: `Moves each relay onto Session Router ${S.session_router.version}, one at a time. Nodes keep running.`,
    run: () => runAction("Update relays", {action: "sr_update"})});
}
function wireImageBox() {
  const msg = (cls, t) => { $("imgMsg").className = "bwmsg " + cls; $("imgMsg").textContent = t; };
  const pull = () => runAction("Download image", {action: "pull_image"}).catch(e => info("Download image", e.message));
  $("imgForm").onsubmit = async e => {
    e.preventDefault(); const v = $("c-image").value.trim(), changed = v !== CFG.server.image;
    try { await api("/api/config", {server: {image: v}}); CFG.server.image = v; msg("ok", "Saved."); await refresh(); }
    catch (err) { return msg("bad", err.message); }
    if (changed) ask({title: "Download the new image?", text: `Saved ${v}. Download it now? Running nodes keep their current image until you click Upgrade nodes.`, run: pull});
  };
  $("imgPull").onclick = pull;
  $("imgUp").onclick = () => { const k = S.keeper;
    const n = [...S.slots.filter(x => x.container !== "none" && x.image_current !== true),
      ...(k && k.state !== "none" && k.image_current !== true ? [{name: "master"}] : [])];
    if (!n.length) return info("Upgrade nodes", "Every node already runs the image in Settings.");
    ask({title: "Upgrade nodes", text: `Re-creates ${n.map(x => x.name).join(", ")} on ${CFG.server.image}, one at a time. Each node is offline for a minute or two while it restarts; keys and data stay. Stopped nodes are left stopped.`, type: "upgrade", danger: true,
      run: (v, c) => runAction("Upgrade nodes", {action: "upgrade_nodes", confirm: c})}); };
}
async function loadSsh() {
  try { const r = await api("/api/sshkeys"); $("sshList").innerHTML = r.keys.length ? `<ul>${r.keys.map(k => `<li><span class="cmd">${esc(k.type)} …${esc(k.end)}</span> ${esc(k.comment)}</li>`).join("")}</ul>` : "No SSH keys yet. Password login is the only way in."; }
  catch (e) { $("sshList").textContent = e.message; }
}

/* ---------------------------------------------------------------- app access (Android app) */
const when = t => t ? new Date(t * 1000).toLocaleString([], {dateStyle: "medium", timeStyle: "short"}) : "never";
async function loadAppKeys() {
  $("pg").innerHTML = `<div class="bwgrid">
    <form class="bwbox" id="akForm" autocomplete="off"><h3>New app key</h3>
      <p class="small muted">Make one key for each phone. The key is shown once, as a QR code: scan it with the phone's camera or in the app's Add server. You can revoke a key at any time.</p>
      <div class="fields"><div class="fld"><label for="akName">Name</label><input type="text" id="akName" maxlength="40" placeholder="My phone" spellcheck="false"></div></div>
      <div class="row"><button class="btn go">Make key</button></div><p class="bwmsg" id="akMsg" role="status"></p></form>
    <div class="bwbox"><h3>App keys</h3><div id="akList" class="muted">Loading…</div></div></div>`;
  $("akForm").onsubmit = async e => {
    e.preventDefault();
    try { showPairing(await api("/api/appkeys/create", {name: $("akName").value.trim()})); $("akName").value = ""; $("akMsg").textContent = ""; listAppKeys(); }
    catch (err) { $("akMsg").className = "bwmsg bad"; $("akMsg").textContent = err.message; }
  };
  listAppKeys();
}
async function listAppKeys() {
  try {
    const keys = (await api("/api/appkeys")).keys;
    if (T[cur].page !== "appkeys") return;
    $("akList").innerHTML = keys.length ? `<div class="scrollx"><table class="keys"><thead><tr><th>Name</th><th>Made</th><th>Last used</th><th></th></tr></thead><tbody>${keys.map((k, i) =>
      `<tr><td>${esc(k.name)}</td><td>${esc(when(k.created))}</td><td>${esc(when(k.last_used))}${k.last_ip ? `<br><span class="small muted">from ${esc(k.last_ip)}</span>` : ""}</td><td><button class="btn bad" data-ak="${i}">Revoke</button></td></tr>`).join("")}</tbody></table></div>`
      : "No app keys yet.";
    $("akList").querySelectorAll("[data-ak]").forEach(b => b.onclick = () => { const k = keys[+b.dataset.ak];
      ask({title: `Revoke ${k.name}`, danger: true, text: `The app on ${k.name} can no longer read this server. To use it again, make a new key.`,
        run: async () => { await api("/api/appkeys/revoke", {id: k.id}); shut(); toast(`Revoked ${k.name}`); listAppKeys(); }}); });
  } catch (e) { $("akList").textContent = e.message; }
}
function showPairing(r) {
  stopPolling(false);
  $("scT").textContent = `Pair ${r.name}`; $("scState").hidden = true; $("scOut").hidden = true;
  $("scBody").innerHTML = `<p>Scan this with the phone's camera, or in the XEQM Panel app under <b>Add server</b>. <b>It is shown only this once.</b></p>
    <div class="qrbox"><img alt="QR code with the pairing link" src="data:image/svg+xml;base64,${btoa(r.qr)}"></div>
    <p class="small muted">No camera? Copy the pairing link and paste it in the app. Keep it private: anyone with it can read this server's status until you revoke the key.</p>`;
  btns([["Copy pairing link", "", () => copyText(r.link, "pairing link")], ["Done", "go", shut]]);
  open();
}

/* ---------------------------------------------------------------- export and import backups */
const stampText = st => st.replace(/^(\d{4})(\d\d)(\d\d)T(\d\d)(\d\d)(\d\d)Z$/, "$1-$2-$3 $4:$5 UTC");
const SOURCE = {auto: "Automatic", purge: "Before a purge", export: "Exported", import: "Imported"};
const backupLabel = b => `${stampText(b.stamp)} · ${SOURCE[b.source] || b.source}${b.source === "import" && b.server ? ` from ${b.server}` : ""} · ${Object.keys(b.nodes).length} node${Object.keys(b.nodes).length === 1 ? "" : "s"}`;
async function getBackups() { return (await api("/api/backups")).backups; }
/* Download through fetch, so an error shows as a message instead of a broken file. */
async function download(url) {
  const r = await fetch(url);
  if (r.status === 401) { location.replace("/"); return new Promise(() => {}); }
  if (!r.ok) { let m = `The panel answered ${r.status}.`; try { m = (await r.json()).error || m; } catch {} throw new Error(m); }
  const name = (/filename="([^"]+)"/.exec(r.headers.get("Content-Disposition") || "") || [])[1] || "xeqm-keys.tar.gz";
  const a = document.createElement("a"); a.href = URL.createObjectURL(await r.blob()); a.download = name; document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 10000);
  return name;
}
async function loadBackups() {
  $("pg").innerHTML = `<section class="bwbox bk"><h3>Node keys</h3><p class="small muted">Each node's identity. Without them a node cannot be moved or brought back. Keep a copy off this server, private.</p>
      <div class="tiles"><button class="tile" id="bkExport"><b>Download keys</b><span>All nodes, in one small file</span></button><button class="tile" id="bkKeys"><b>Back up on this server</b><span>Also done every week and before a purge</span></button></div>
      <h4>Saved on this server</h4><div id="bkTable" class="muted">Loading…</div></section>
    <section class="bwbox bk"><h3>Blockchain</h3><p class="small muted">A synced copy, so a new server does not sync from zero.</p><div id="chainBox" class="muted">Loading…</div></section>`;
  chainSection();
  $("bkExport").onclick = async () => { try { toast("Preparing the file…"); const n = await download("/api/export"); toast(`Downloaded ${n}`); loadBackups(); } catch (e) { info("Export backup", e.message); } };
  $("bkKeys").onclick = () => runAction("Key backup", {action: "key_backup"}).catch(e => info("Key backup", e.message));
  let list; try { list = await getBackups(); } catch (e) { $("bkTable").innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  if (!$("bkTable")) return;
  $("bkTable").innerHTML = list.length ? `<div class="scrollx"><table class="keys"><thead><tr><th>Time</th><th>Kind</th><th>Nodes</th><th></th></tr></thead><tbody>${list.map((b, i) => `<tr><td>${esc(stampText(b.stamp))}</td><td>${esc(SOURCE[b.source] || b.source)}${b.source === "import" ? `<br><span class="small muted">${esc(b.file)}${b.server ? ` (from ${esc(b.server)})` : ""}</span>` : ""}</td><td>${Object.keys(b.nodes).map(esc).join(", ")}</td><td class="nowrap"><button class="btn" data-dl="${i}">Download</button> <button class="btn bad" data-del="${i}">Delete</button></td></tr>`).join("")}</tbody></table></div>`
    : `<p class="muted">None yet.</p>`;
  $("bkTable").querySelectorAll("[data-dl]").forEach(b => b.onclick = async () => { try { toast(`Downloaded ${await download(`/api/export?stamp=${list[+b.dataset.dl].stamp}`)}`); } catch (e) { info("Download", e.message); } });
  $("bkTable").querySelectorAll("[data-del]").forEach(b => b.onclick = () => { const x = list[+b.dataset.del];
    ask({title: "Delete backup", text: `Deletes the backup from ${stampText(x.stamp)} (${Object.keys(x.nodes).join(", ")}) from this server. Files you downloaded are not touched.`, type: "delete", danger: true,
      run: async (v, c) => { await api("/api/backup/delete", {stamp: x.stamp, confirm: c}); shut(); toast("Deleted"); loadBackups(); }}); });
}
function toBase64(buf) { const u = new Uint8Array(buf); let s = ""; for (let i = 0; i < u.length; i += 0x8000) s += String.fromCharCode.apply(null, u.subarray(i, i + 0x8000)); return btoa(s); }
async function importPage(select = "") {
  const opts = (list, sel) => list.map(([v, l]) => `<option value="${esc(v)}" ${String(v) === String(sel) ? "selected" : ""}>${esc(l)}</option>`).join("");
  const empty = SLOTS.filter(n => !slot(n).keys && slot(n).container === "none");
  let list = [];
  try { list = (await getBackups()).filter(b => Object.keys(b.nodes).length); } catch (e) { $("pg").innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  if (T[cur].page !== "import" || !$("pg")) return;
  const pick = select || (list.find(b => b.source === "import") || list[0] || {}).stamp || "";
  const backups = list.length ? opts([["", "Choose"], ...list.map(b => [b.stamp, backupLabel(b)])], pick) : `<option value="">No backups yet: import a file first</option>`;
  const nodesOf = st => { const b = list.find(x => x.stamp === st); return b ? Object.entries(b.nodes).sort() : []; };
  $("pg").innerHTML = `<div class="bwgrid">
    <div id="chainIn" class="bwgrid-sub"></div>
    <form class="bwbox" id="imForm"><h3>2. Upload keys</h3>
      <p class="small">Choose a file you downloaded with Server &gt; Export backup, from this server or another one. It is checked, then saved here as a backup. No node is changed yet.</p>
      <div class="fields"><div class="fld"><label for="imFile">Key backup file (.tar.gz)</label><input type="file" id="imFile" accept=".gz,.tgz,application/gzip"></div></div>
      <div class="row"><button class="btn go">Import</button></div><p class="bwmsg" id="imMsg" role="status"></p></form>
    <form class="bwbox" id="raForm"><h3>3. Restore all nodes</h3>
      <p class="small">Puts every node of the backup back into its own slot: sn01 into sn01, and so on. Slots already in use are skipped. Then start them with Set up &gt; Start restored nodes.</p>
      <div class="fields"><div class="fld wide"><label for="raPick">Backup</label><select id="raPick">${backups}</select></div></div>
      <div class="row"><button class="btn bad">Restore all</button></div><p class="bwmsg" id="raMsg" role="status"></p></form>
    <form class="bwbox" id="rsForm"><h3>Or restore one node</h3>
      <p class="small">Puts one node's keys into an empty slot of your choice. Then start it with New node.</p>
      <div class="fields">
        <div class="fld wide"><label for="rsPick">Backup</label><select id="rsPick">${backups}</select></div>
        <div class="fld"><label for="rsFrom">Node</label><select id="rsFrom"></select></div>
        <div class="fld"><label for="rsTo">Into slot</label><select id="rsTo">${opts([["", "Choose"], ...empty.map(n => [n, sn(n)])], restorePick.to)}</select></div></div>
      <div class="row"><button class="btn bad">Restore</button></div><p class="bwmsg" id="rsMsg" role="status"></p></form></div>`;
  const say = (id, cls, t) => { $(id).className = "bwmsg " + cls; $(id).textContent = t; };
  chainImportBoxes();
  const fillNodes = () => { $("rsFrom").innerHTML = opts(nodesOf($("rsPick").value).map(([s, pk]) => [s, `${s}${pk ? "  " + short(pk) : ""}`]), ""); };
  $("rsPick").onchange = fillNodes; fillNodes();
  $("imForm").onsubmit = async e => { e.preventDefault(); const f = $("imFile").files[0];
    if (!f) return say("imMsg", "bad", "Choose a file first.");
    if (f.size > 1000000) return say("imMsg", "bad", "That file is too large to be a key backup.");
    say("imMsg", "", "Checking…");
    try { const r = await api("/api/import", {name: f.name, data: toBase64(await f.arrayBuffer())});
      toast(`Imported ${Object.keys(r.nodes).length} node${Object.keys(r.nodes).length === 1 ? "" : "s"}`);
      await importPage(r.stamp);
      say("imMsg", "ok", `Imported ${Object.keys(r.nodes).join(", ")}.${r.damaged.length ? ` Left out, damaged: ${r.damaged.join(", ")}.` : ""} Now restore them below.`);
    } catch (err) { say("imMsg", "bad", err.message); } };
  $("raForm").onsubmit = e => { e.preventDefault(); const st = $("raPick").value, names = nodesOf(st).map(x => x[0]);
    if (!names.length) return say("raMsg", "bad", "Choose a backup.");
    const inUse = names.filter(s => { const x = slot(+s.slice(2)); return x.keys || x.container !== "none"; });
    ask({title: "Restore all", danger: true, type: "restore all",
      text: `Copies the keys of ${names.join(", ")} from the backup of ${stampText(st)} into the same slots.${inUse.length ? ` ${inUse.join(", ")} ${inUse.length > 1 ? "are" : "is"} in use here and will be skipped.` : ""} Start them afterwards, only once they are stopped on their old server.`,
      run: (v, c) => runAction("Restore all", {action: "restore_all", params: {stamp: st}, confirm: c})}); };
  $("rsForm").onsubmit = e => { e.preventDefault(); const st = $("rsPick").value, from = $("rsFrom").value, to = +$("rsTo").value;
    if (!st || !from || !to) return say("rsMsg", "bad", "Choose a backup, a node and a slot.");
    ask({title: `Restore into ${sn(to)}`, text: `Copies the keys of ${from} from the backup of ${stampText(st)} into ${sn(to)}. Start it afterwards with New node, only once it is stopped on its old server.`, type: `restore ${sn(to)}`, danger: true,
      run: (v, c) => runAction(`Restore ${sn(to)}`, {action: "restore", params: {stamp: st, from, to}, confirm: c})}); };
}

/* ---------------------------------------------------------------- blockchain export and import */
const gib = b => (b / 1024 ** 3).toFixed(1) + " GiB";
const chainLabel = c => `${stampText(c.name.slice(6, 22))} · ${c.source === "import" ? "Uploaded" : `Exported from ${c.node}`}${c.height ? ` · height ${num(c.height)}` : ""} · ${gib(c.size)}`;
const chainStats = (k = S.keeper) => k && k.size ? `Master · ${gib(k.size)} · ${parkedSync(k).text}` : "Master has no blockchain yet";
async function chainSection() {
  const el = $("chainBox"); if (!el) return;
  let r; try { r = await api("/api/chains"); } catch (e) { el.innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  if (!$("chainBox")) return;
  el.className = "";
  el.innerHTML = `<div class="tiles"><button class="tile" id="chExport"><b>Export blockchain</b><span id="chStats">${esc(chainStats())}</span></button></div>
    <h4>Saved on this server</h4>
    ${r.chains.length ? `<div class="scrollx"><table class="keys"><thead><tr><th>File</th><th>Size</th><th></th></tr></thead><tbody>${r.chains.map(c => `<tr><td>${esc(chainLabel(c))}</td><td>${gib(c.size)}</td><td class="nowrap"><a class="btn" href="/api/chain/file?name=${encodeURIComponent(c.name)}" download>Download</a> <button class="btn bad" data-chdel="${esc(c.name)}">Delete</button></td></tr>`).join("")}</tbody></table></div>` : `<p class="muted">None yet.</p>`}
    <p class="small muted">Master pauses for a few minutes while it is packed. Only the newest export is kept. Free disk: ${gib(r.free)}.</p>`;
  $("chExport").onclick = () => {
    const k = S.keeper;
    if (!(k && k.size)) return info("Export blockchain", "Master has no blockchain yet. Start it in Set up > Master and let it sync first.");
    ask({title: "Export blockchain", text: `Packs master's blockchain (${parkedSync(k).text}, ${gib(k.size)}) into a file on this server, to download. Master is stopped while it is read (a few minutes) and started again right after. It replaces the previous export. Needs free disk about the size of the chain.`,
      run: () => runAction("Export blockchain", {action: "chain_export"})});
  };
  el.querySelectorAll("[data-chdel]").forEach(b => b.onclick = () => ask({title: "Delete blockchain file", text: `Deletes ${b.dataset.chdel} from this server. Nodes are not touched.`, type: "delete", danger: true,
    run: async (v, c) => { await api("/api/chain/delete", {name: b.dataset.chdel, confirm: c}); shut(); toast("Deleted"); chainSection(); }}));
}
/* Upload in pieces. If the connection drops, Upload again with the same file carries on where it stopped. */
const PIECE = 64 * 1024 * 1024;
let uploading = false;
async function sendPiece(file, offset) {
  const end = Math.min(offset + PIECE, file.size);
  const url = `/api/chain/upload?name=${encodeURIComponent(file.name)}&total=${file.size}&offset=${offset}`;
  for (let tryNo = 1; ; tryNo++) {
    try {
      const r = await fetch(url, {method: "POST", headers: {"Content-Type": "application/octet-stream", "X-XEQM-Panel": "1"}, body: file.slice(offset, end)});
      if (r.status === 401) { location.replace("/"); return new Promise(() => {}); }
      const j = await r.json().catch(() => ({error: `The panel answered ${r.status}.`}));
      if (r.ok && !j.error) return j;
      if (r.status === 400 && j.error && !/did not arrive|failed/i.test(j.error)) throw Object.assign(new Error(j.error), {final: true});
      throw new Error(j.error || `The panel answered ${r.status}.`);
    } catch (e) { if (e.final || tryNo >= 5) throw e; await new Promise(ok => setTimeout(ok, 3000 * tryNo)); }
  }
}
async function chainImportBoxes() {
  const el = $("chainIn"); if (!el) return;
  let r; try { r = await api("/api/chains"); } catch (e) { el.innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  if (!$("chainIn")) return;
  const up = r.upload, opts = (list, sel) => list.map(([v, l]) => `<option value="${esc(v)}" ${v === sel ? "selected" : ""}>${esc(l)}</option>`).join("");
  el.innerHTML = `<form class="bwbox" id="cuForm"><h3>1. Upload XEQM master backup</h3>
      <p class="small">Do this first. Optional, but master then only syncs the blocks since the export, not the whole chain (about an hour or more). Choose a blockchain file you downloaded with Server &gt; Export backup. When it has arrived it goes into master, which starts and keeps it up to date. Nodes then copy it from master when they are created, or with Control &gt; Sync with master. Free disk here: ${gib(r.free)}.</p>
      ${up && !uploading ? `<p class="small err">An upload of ${esc(up.name)} stopped at ${Math.floor(up.size * 100 / up.total)}%. Choose the same file and Upload to carry on, or <a href="#" id="cuDrop">discard it</a>.</p>` : ""}
      <div class="fields"><div class="fld wide"><label for="cuFile">Blockchain file (.tar)</label><input type="file" id="cuFile" accept=".tar,application/x-tar"></div></div>
      <div class="bar" id="cuBar" hidden><i class="good" style="width:0%"></i></div>
      <div class="row"><button class="btn go" ${uploading ? "disabled" : ""}>Upload</button></div><p class="bwmsg" id="cuMsg" role="status"></p></form>`;
  const say = (id, cls, t) => { $(id).className = "bwmsg " + cls; $(id).textContent = t; };
  if ($("cuDrop")) $("cuDrop").onclick = async e => { e.preventDefault(); await api("/api/chain/delete", {name: "upload", confirm: "delete"}); chainImportBoxes(); };
  $("cuForm").onsubmit = async e => { e.preventDefault(); const f = $("cuFile").files[0];
    if (!f) return say("cuMsg", "bad", "Choose a file first.");
    if (f.size > r.free + (up ? up.size : 0) - 2 * 1024 ** 3) return say("cuMsg", "bad", `Not enough free disk: the file is ${gib(f.size)}.`);
    let offset = up && up.name === f.name.replace(/[^A-Za-z0-9._ -]/g, "").slice(0, 120) && up.total === f.size ? up.size : 0;
    uploading = true; $("cuForm").querySelector("button").disabled = true; $("cuBar").hidden = false;
    const bar = $("cuBar").firstElementChild, t0 = Date.now(), start = offset;
    try {
      while (offset < f.size) {
        const j = await sendPiece(f, offset);
        if (j.resume !== undefined) { offset = j.resume; continue; }
        offset = j.size;
        const pct = Math.floor(offset * 100 / f.size), mbs = (offset - start) / 1048576 / Math.max(1, (Date.now() - t0) / 1000);
        bar.style.width = pct + "%";
        if ($("cuMsg")) say("cuMsg", "", `${pct}% · ${gib(offset)} of ${gib(f.size)} · ${mbs.toFixed(1)} MiB/s · about ${Math.ceil((f.size - offset) / 1048576 / Math.max(mbs, 0.1) / 60)} min left. Keep this page open.`);
        if (j.done) { uploading = false; toast("Blockchain uploaded and checked");
          runAction("Load into master", {action: "keeper_load", params: {name: j.name}}).catch(e => info("Master", e.message));
          await chainImportBoxes(); return; }
      }
    } catch (err) { uploading = false; if ($("cuMsg")) { say("cuMsg", "bad", `${err.message} Choose the same file and Upload again to carry on.`); $("cuForm").querySelector("button").disabled = false; } }
    uploading = false;
  };
}

/* ---------------------------------------------------------------- SSL certificate */
const KIND = {selfsigned: ["warn", "Self-signed", "Encrypted, but browsers warn because no one vouches for it."],
  letsencrypt: ["good", "Trusted · Let's Encrypt", "Browsers trust it: no warning, normal padlock."],
  staging: ["warn", "Test certificate", "From Let's Encrypt's staging server: it proves the setup works, but browsers do not trust it."]};
const left = s => s == null ? "" : s <= 0 ? "expired" : s < 2 * 86400 ? `in ${Math.max(1, Math.round(s / 3600))} hours` : `in ${Math.round(s / 86400)} days`;
async function loadSSL() {
  let r; try { r = await api("/api/ssl"); } catch (e) { $("pg").innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  if (T[cur].page !== "ssl" || !$("pg")) return;
  const k = KIND[r.kind] || KIND.selfsigned, c = r.cert || {}, le = r.kind !== "selfsigned";
  const kv = rows => `<dl class="kv">${rows.map(([n, v]) => `<dt>${esc(n)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>`;
  $("pg").innerHTML = `<div class="bwgrid"><div class="bwbox" id="sslBox"><h3>Current certificate <span class="pill ${k[0]}">${k[1]}</span></h3>
      <p class="small">${k[2]}</p>
      ${kv([["For", (c.ips || []).join(", ") || "-"], ["Issued by", (c.issuer || "-").replace(/^.*CN\s*=\s*/, "")],
            ["Expires", c.ends ? `${c.ends.slice(0, 16).replace("T", " ")} UTC (${left(c.left)})` : "-"],
            ...(le ? [["Renews by itself", !r.autorenew ? "no, stopped" : r.renew_timer && r.renew_hook ? "yes, about every 3 days" : "not set up: get the certificate again"]] : []),
            ...(r.certbot ? [["Certbot", r.certbot]] : [])])}
    </div>
    <div class="bwbox"><h3>Change it</h3>
      ${le && !r.autorenew ? `<p class="gate">Automatic renewal is stopped. This certificate expires ${esc(left(c.left))}; after that browsers show an expired-certificate error.</p>` : ""}
      ${r.acme_ready ? "" : `<p class="gate">Apache is not ready for the Let's Encrypt check yet. Run sudo ./init.sh again in the panel folder.</p>`}
      <div class="row"><button class="btn go" id="sslGet" ${r.acme_ready ? "" : "disabled"}>${r.kind === "letsencrypt" ? "Get it again" : "Get a trusted certificate"}</button>
        <button class="btn" id="sslTest" ${r.acme_ready ? "" : "disabled"}>Test first</button>
        ${le ? (r.autorenew ? `<button class="btn" id="sslStop">Stop auto renewal</button>` : `<button class="btn go" id="sslOn">Turn auto renewal on</button>`) : ""}
        ${le ? `<button class="btn bad" id="sslSelf">Use self-signed</button>` : ""}</div>
      <p class="small muted">Let's Encrypt gives a free certificate for this server's IP address (${esc(r.ip || "not set")}), no domain name needed. It checks the server over port 80, so that port must be open. Certificates for an IP last 6 days; Certbot renews them on its own and reloads Apache. Let's Encrypt allows 5 certificates a week for the same IP, so use <b>Test first</b> when trying things: it uses their test server, which does not count.</p></div></div>`;
  $("sslGet").onclick = () => ask({title: "Get a trusted certificate", type: "get certificate",
    text: `Installs Certbot if needed, asks Let's Encrypt for a certificate for ${r.ip}, and switches the panel to it. If anything fails, the current certificate stays. This counts toward the limit of 5 a week for this IP.`,
    run: (v, cf) => runAction("SSL certificate", {action: "ssl_issue", params: {staging: false}, confirm: cf})});
  $("sslTest").onclick = () => ask({title: "Test certificate",
    text: `Gets an untrusted test certificate from Let's Encrypt's staging server and switches the panel to it, to prove the setup works. Browsers keep warning until you get the trusted one. Does not count toward the weekly limit.`,
    run: () => runAction("SSL test certificate", {action: "ssl_issue", params: {staging: true}})});
  if ($("sslStop")) $("sslStop").onclick = () => ask({title: "Stop auto renewal", type: "stop renewal", danger: true,
    text: `Certbot stops renewing this certificate. It is a 6-day certificate and expires ${left(c.left)}; after that browsers show an expired-certificate error until you turn renewal on again, get a new certificate, or switch to self-signed.`,
    run: (v, cf) => runAction("SSL auto renewal off", {action: "ssl_autorenew", params: {on: false}, confirm: cf})});
  if ($("sslOn")) $("sslOn").onclick = () => runAction("SSL auto renewal on", {action: "ssl_autorenew", params: {on: true}}).catch(e => info("SSL", e.message));
  if ($("sslSelf")) $("sslSelf").onclick = () => ask({title: "Use the self-signed certificate", type: "self-signed", danger: true,
    text: "Switches the panel back to its own self-signed certificate and removes the Let's Encrypt one, so it is no longer renewed. Browsers warn again.",
    run: (v, cf) => runAction("Self-signed certificate", {action: "ssl_selfsigned", confirm: cf})});
}

/* ---------------------------------------------------------------- updates */
/* The panel is a git clone: Update panel pulls from GitHub and runs init.sh again, which restarts the panel.
   The page then waits for the panel to come back on the new version and reloads. */
const sinceCheck = t => { if (!t) return "never"; const s = Date.now() / 1000 - t;
  return s < 90 ? "just now" : s < 5400 ? `${Math.round(s / 60)} minutes ago` : s < 129600 ? `${Math.round(s / 3600)} hours ago` : `${Math.round(s / 86400)} days ago`; };
async function loadUpdates(fetch) {
  let r; try { [r, CFG] = await Promise.all([api("/api/updates" + (fetch ? "?fetch=1" : "")), api("/api/config")]); }
  catch (e) { if ($("paneBody")) $("paneBody").innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  if (!paneOpen("updates")) return;
  const P = S.panel, c = r.commit || {}, kv = rows => `<dl class="kv">${rows.map(([n, v]) => `<dt>${esc(n)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>`;
  const pill = !r.git || r.problem ? `<span class="pill warn">Cannot update</span>` : r.update_running ? `<span class="pill warn">Updating…</span>`
    : r.behind ? `<span class="pill warn">${r.behind} update${r.behind > 1 ? "s" : ""} available</span>` : r.restart_needed ? `<span class="pill warn">Restart needed</span>` : `<span class="pill good">Up to date</span>`;
  const can = r.git && !r.problem && !r.update_running && !r.changed.length && (r.behind || r.restart_needed);
  $("paneBody").innerHTML = `<div class="bwbox about" id="aboutBox"><h3>About</h3>
      ${kv([["App", P.app_name], ["Built by", P.built_by], ["Version", P.version], ...(r.git && c.hash ? [["Commit", `${c.hash} · ${(c.date || "").slice(0, 10)}`]] : [])])}
      <p class="small"><b>Contact the developer</b> on <a href="https://getsession.org" target="_blank" rel="noopener noreferrer">Session</a>, the private messenger. Add this Session ID:</p>
      <p class="tipline" id="devSession">${esc(P.developer_session_id)}</p>
      <div class="row"><button class="btn" type="button" id="devSessionCopy">Copy Session ID</button></div>
      <p class="small">Source: <a href="${esc(P.source_url)}" target="_blank" rel="noopener noreferrer">${esc(P.source_url.replace(/^https?:\/\//, ""))}</a></p></div>
    <div class="bwgrid"><div class="bwbox" id="updBox"><h3>Panel ${pill}</h3>
      ${r.problem ? `<p class="gate">${esc(r.problem)}</p>` : ""}${r.fetch_error ? `<p class="gate">${esc(r.fetch_error)}</p>` : ""}
      ${r.git ? kv([["Version", `${c.hash || "-"} · ${(c.date || "").slice(0, 10)} · ${c.subject || ""}`],
        ...(r.restart_needed ? [["Running", `${r.running} (the files on disk are newer)`]] : []),
        ["Follows", r.upstream ? `${r.upstream} at ${r.remote}` : "-"], ["Last checked", sinceCheck(r.checked)],
        ...(r.ahead ? [["Own commits", `${r.ahead} not on GitHub`]] : [])]) : ""}
      ${r.new && r.new.length ? `<p class="small"><b>New on GitHub:</b></p><ul class="small">${r.new.map(x => `<li><span class="cmd">${esc(x.hash)}</span> ${esc(x.date.slice(0, 10))} ${esc(x.subject)}</li>`).join("")}</ul>${r.behind > r.new.length ? `<p class="small muted">and ${r.behind - r.new.length} older</p>` : ""}` : ""}
      ${r.changed && r.changed.length ? `<p class="gate">Panel files were changed on this server, so an update would replace them: ${esc(r.changed.join(", "))}. Undo them first: cd ${esc(r.folder)} &amp;&amp; git checkout -- .</p>` : ""}
      <div class="row"><button class="btn" id="updCheck" ${r.git && !r.problem ? "" : "disabled"}>Check for updates</button>
        <button class="btn go" id="updGo" ${can ? "" : "disabled"}>Update panel</button></div>
      <p class="small muted">Update panel pulls the newest version from GitHub and runs init.sh again, the same as <span class="cmd">git pull &amp;&amp; sudo ./init.sh</span> in ${esc(r.folder)}. Running nodes keep running; settings, keys and your login stay. The panel restarts and this page reloads by itself, in about a minute. init.sh's output goes to ${esc(r.log)}.</p></div>
    ${imageBox()}${srBox()}</div>`;
  wireImageBox(); wireSrBox();
  $("devSessionCopy").onclick = () => copyText(P.developer_session_id, "Session ID");
  $("updCheck").onclick = () => { $("updCheck").disabled = true; $("updCheck").textContent = "Checking…"; loadUpdates(true); };
  $("updGo").onclick = () => ask({title: "Update the panel", type: "update",
    text: `Pulls ${r.behind || "no"} new change${r.behind === 1 ? "" : "s"} from GitHub and runs init.sh again. The panel is unreachable for about a minute while it restarts; running nodes are not touched.`,
    run: async (v, cf) => { await runAction("Update the panel", {action: "update_panel", confirm: cf}); waitForRestart(r.running || c.hash); }});
}
/* After an update: poll until the panel answers from a new commit, then reload the page. */
function waitForRestart(old) {
  const end = Date.now() + 5 * 60000;
  const tick = async () => {
    if (Date.now() > end) return toast("The panel has not come back yet. Check logs/update.log on the server.");
    try { const r = await api("/api/updates"); if (r.running && r.running !== old && !r.update_running) { toast("Updated. Reloading…"); return setTimeout(() => location.reload(), 1200); } }
    catch { /* restarting */ }
    setTimeout(tick, 3000);
  };
  setTimeout(tick, 5000);
}

/* ---------------------------------------------------------------- seed nodes */
/* The seed list is in panel.json. Each seed: DNS address now, the address built into the node software, whether
   port 9230 answers on each, and which of this server's nodes (and master) are connected to it. */
/* Server > Images: every Docker image, why it is kept, and safe removal of the unused ones. */
/* Tools > Rewards: a calculator fed by the explorer's front page (SN Rewards (24h) and Active Service Nodes). The
   figures can be edited, so it still works when the explorer is down. */
async function rewardsPage() {
  let r; try { r = await api("/api/rewards"); } catch (e) { r = {ok: false, error: e.message}; }
  if (!paneOpen("rewards")) return;
  const mine = S.slots.filter(x => x.pubkey).length || 12, fix = (v, d = 2) => v == null || !isFinite(v) ? "" : (+v).toLocaleString(undefined, {minimumFractionDigits: d, maximumFractionDigits: d});
  const src = r.ok ? `From ${esc(r.explorer.replace(/^https?:\/\//, ""))}: block ${num(r.height || 0)}, ${fix(r.per_block)} XEQM per block to service nodes, ${num(r.active)} active nodes. Checked ${new Date(r.t * 1000).toLocaleTimeString()}.`
    : `${esc(r.error || "Explorer down")}. Type the figures in yourself to use the calculator.`;
  const fld = (id, label, v, help) => `<div class="fld"><label for="${id}">${label}</label><input type="text" id="${id}" value="${esc(v)}" inputmode="decimal" autocomplete="off"><span class="small">${help}</span></div>`;
  $("paneBody").innerHTML = `<div class="bwbox"><h3 class="boxhead">Calculator<span class="pill ${r.ok ? "good" : "warn"}">${r.ok ? "Live figures" : "Explorer down"}</span></h3>
    <p class="small muted">${src}</p>
    <div class="fields">${fld("rwNodes", "Your nodes", mine, "Nodes you run (this server has " + S.slots.filter(x => x.pubkey).length + " with keys)")}
      ${fld("rwActive", "Active nodes on the network", r.ok ? r.active : "", "From the explorer")}
      ${fld("rwDay", "SN rewards per day (XEQM)", r.ok ? r.per_day : "", "All service nodes together, last 24 hours")}
      ${fld("rwPrice", "XEQM price (optional)", "", "In your currency, to see the value")}</div>
    <div id="rwOut"></div>
    <p class="small muted">An estimate: it assumes the same rewards and number of active nodes from now on, and a full share per node (a shared pool node pays its operator fee first). Payouts arrive in weekly batches; the amount earned is the same.</p></div>`;
  const stake = r.ok && r.stake ? r.stake : 200000;
  const calc = () => {
    const n = parseFloat($("rwNodes").value) || 0, act = parseFloat($("rwActive").value), day = parseFloat($("rwDay").value), price = parseFloat($("rwPrice").value);
    if (!(act > 0 && day > 0)) { $("rwOut").innerHTML = `<p class="muted">Enter the active nodes and the daily rewards.</p>`; return; }
    const per = day / act, rows = [["Day", 1], ["Week", 7], ["Month (30 days)", 30], ["Year (365 days)", 365]];
    $("rwOut").innerHTML = `<div class="scrollx"><table class="spec"><thead><tr><th></th><th>Per node</th><th>Your ${num(n)} node${n === 1 ? "" : "s"}</th>${price > 0 ? "<th>Value</th>" : ""}</tr></thead><tbody>
      ${rows.map(([l, d]) => `<tr><th>${l}</th><td>${fix(per * d)} XEQM</td><td><b>${fix(per * d * n)} XEQM</b></td>${price > 0 ? `<td>${fix(per * d * n * price)}</td>` : ""}</tr>`).join("")}</tbody></table></div>
      <p class="small">Yearly return on the ${num(stake)} XEQM stake: <b>${fix(per * 365 / stake * 100)}%</b></p>`;
  };
  ["rwNodes", "rwActive", "rwDay", "rwPrice"].forEach(i => $(i).oninput = calc);
  calc();
}
/* Tools > Bugs & Features: links to GitHub issues. The form opens with a title and a short outline filled in;
   nothing is sent from this server, and nothing about it (IP, keys, wallet, settings) is included. */
function issuesPage() {
  const P = S.panel, base = P.source_url + "/issues", nl = "\n";
  const link = (title, body) => `${base}/new?title=${encodeURIComponent(title)}&body=${encodeURIComponent(body)}`;
  const bug = link("[Bug] ", `Panel version: ${P.version}${nl}${nl}What I did:${nl}${nl}What happened:${nl}${nl}What I expected:${nl}`);
  const feat = link("[Feature] ", `Panel version: ${P.version}${nl}${nl}What I would like:${nl}${nl}Why it helps:${nl}`);
  const a = (href, cls, text) => `<a class="btn ${cls}" href="${esc(href)}" target="_blank" rel="noopener noreferrer">${text}</a>`;
  if (!paneOpen("issues")) return;
  $("paneBody").innerHTML = `<div class="bwbox"><h3>On GitHub</h3>
    <p class="small muted">Each button opens GitHub in a new tab with the form started for you. Check it, add the details, then press Submit there. Nothing is sent from this server.</p>
    <div class="row">${a(bug, "go", "Report a bug")}${a(feat, "go", "Request a feature")}${a(base, "", "See existing issues")}</div>
    <p class="small muted">No GitHub account? Contact the developer on Session (see Tools &gt; Updates &gt; About).</p></div>`;
}
/* Server > Tools: tiles for quick checks (they open in the window) and for tools that open below the tiles. */
const PANES = {
  updates: ["Updates", "Get the newest panel from GitHub, and update the node image your nodes run.", () => loadUpdates()],
  seeds: ["Seed nodes", "The XEQM seed nodes new nodes find the network through: whether each one answers, and which of your nodes are connected to it.", () => loadSeeds()],
  rewards: ["Rewards", "What your nodes earn. Service node rewards are shared evenly by every active node, so one node earns the network's daily rewards divided by the number of active nodes.", () => rewardsPage()],
  issues: ["Bugs & Features", "Found a bug, or want a feature? Tell us on GitHub. You need a free GitHub account and must be signed in to post.", () => issuesPage()],
  images: ["Docker images", "Every Docker image on this server and why it is kept. Old node images pile up after each upgrade; remove the ones nothing uses. Images in use, the node image in Settings and the Session Router base are protected.", () => loadImages()]};
const PANE_TILES = [["updates", "Updates", "Panel version, updates and the node image"], ["seeds", "Seed nodes", "Whether the XEQM seed nodes answer"], ["images", "Docker images", "See every image and remove old ones"], ["rewards", "Rewards", "What your nodes earn a day, week, month and year"], ["issues", "Bugs & Features", "Report a bug or ask for a feature on GitHub"]];
let toolPane = "";
const paneOpen = k => T[cur].page === "tools" && toolPane === k && !!$("paneBody");
function openPane(k) {
  toolPane = k; const [h, p, load] = PANES[k];
  document.querySelectorAll("[data-pane]").forEach(b => b.setAttribute("aria-pressed", b.dataset.pane === k));
  $("toolPane").innerHTML = `<h3 class="paneh">${h}</h3><p class="small muted">${p}</p><div id="paneBody"><p class="muted">Loading…</p></div>`;
  load();
}
function loadTools() {
  $("pg").innerHTML = `<div class="tiles">${PANE_TILES.map(([k, b, t]) => `<button class="tile" data-pane="${k}" aria-pressed="false"><b>${b}</b><span>${t}</span></button>`).join("")}${T[cur].list.map((x, k) => `<button class="tile" data-card="${k}"><b>${x[1]}</b><span>${x[2]}</span></button>`).join("")}</div><div id="toolPane"></div>`;
  document.querySelectorAll("[data-pane]").forEach(b => b.onclick = () => openPane(b.dataset.pane));
  if (toolPane) openPane(toolPane);
}
async function loadImages() {
  let r; try { r = await api("/api/images"); } catch (e) { if ($("paneBody")) $("paneBody").innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  if (!paneOpen("images")) return;
  const name = x => x.tags.length ? x.tags.map(t => `<span class="cmd">${esc(t)}</span>`).join("<br>") : `<span class="muted">no name (left over from an update)</span>`;
  const rows = r.images.map((x, i) => `<tr><td>${x.removable ? `<input type="checkbox" data-img="${i}" aria-label="Select image">` : ""}</td>
      <td>${name(x)}<br><span class="small muted">${esc(x.id.replace("sha256:", "").slice(0, 12))} · ${esc(x.created)}</span></td>
      <td class="nowrap">${bytes(x.size || 0)}</td>
      <td>${x.removable ? `<span class="pill idle">Not used</span>` : x.keep.map(k => `<span class="pill good">${esc(k)}</span>`).join(" ")}</td></tr>`).join("");
  const unused = r.images.filter(x => x.removable);
  $("paneBody").innerHTML = `<div class="scrollx"><table class="spec"><thead><tr><th></th><th>Image</th><th>Size</th><th>Status</th></tr></thead><tbody>${rows || `<tr><td colspan="4" class="muted">No images.</td></tr>`}</tbody></table></div>
    <p class="small muted">Protected images have no checkbox: any image a container uses (running or stopped), the node image in Settings (${esc(r.settings_image)}), and ${esc(r.relay_base)}, which the Session Router relays run on. Removing an image never touches containers, node data or keys. ${unused.length ? `${unused.length} unused, ${bytes(r.unused_size)} in all.` : "Nothing to remove."}</p>
    <div class="row"><button class="btn" id="imgAll" ${unused.length ? "" : "disabled"}>Select all unused</button><button class="btn bad" id="imgRm" disabled>Remove selected</button><button class="btn" id="imgRe">Check again</button></div>`;
  const boxes = () => [...document.querySelectorAll("[data-img]")], picked = () => boxes().filter(b => b.checked).map(b => r.images[+b.dataset.img]);
  const sync = () => { const n = picked().length; $("imgRm").disabled = !n; $("imgRm").textContent = n ? `Remove selected (${n})` : "Remove selected"; };
  boxes().forEach(b => b.onchange = sync);
  $("imgAll").onclick = () => { const all = boxes().every(b => b.checked); boxes().forEach(b => b.checked = !all); sync(); };
  $("imgRe").onclick = loadImages;
  $("imgRm").onclick = () => { const list = picked(), size = list.reduce((a, x) => a + (x.size || 0), 0);
    ask({title: "Remove images", danger: true, text: `Removes ${list.length} image${list.length > 1 ? "s" : ""} (${bytes(size)}): ${list.map(x => x.tags[0] || x.id.replace("sha256:", "").slice(0, 12)).join(", ")}. Each one is checked again just before, and kept if anything started using it. Containers, node data and keys are not touched.`,
      run: () => runAction("Remove images", {action: "remove_images", params: {ids: list.map(x => x.id)}})}); };
}
async function loadSeeds() {
  let r; try { r = await api("/api/seeds"); } catch (e) { if ($("paneBody")) $("paneBody").innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  if (!paneOpen("seeds")) return;
  const port = p => p.open ? `<span class="pill good">open · ${p.ms} ms</span>` : `<span class="pill bad">${esc(p.error || "closed")}</span>`;
  const rows = r.seeds.map(x => {
    const up = Object.values(x.ports).some(p => p.open), con = x.connected.length;
    const addr = ip => `<span class="cmd">${esc(ip)}</span> ${port(x.ports[ip])}`;
    return `<tr><th>${esc(x.name)}${x.priority ? ` <span class="pill idle" title="Added to every node with --add-priority-node">priority</span>` : ""}<br><span class="small muted">${esc(x.host)}</span></th>
      <td><span class="pill ${!up ? "bad" : con ? "good" : "warn"}">${!up ? "Not answering" : con ? "Connected" : "Answering"}</span></td>
      <td>${x.dns.length ? x.dns.map(addr).join("<br>") : `<span class="pill bad">no DNS record</span>`}</td>
      <td>${x.dns_matches ? `<span class="small muted">same as DNS</span>` : addr(x.builtin_ip)}</td>
      <td>${con ? [...new Set(x.connected.map(c => c.node))].map(esc).join(", ") : `<span class="muted">none</span>`}${x.height ? `<br><span class="small muted">height ${num(x.height)}</span>` : ""}</td></tr>`; }).join("");
  const moved = r.seeds.filter(x => x.dns.length && !x.dns_matches).map(x => x.name);
  $("paneBody").innerHTML = `<div class="scrollx"><table class="spec seeds"><thead><tr><th>Seed</th><th>Status</th><th>DNS address now</th><th>Built into the node</th><th>Our nodes connected</th></tr></thead><tbody>${rows}</tbody></table></div>
    ${moved.length ? `<p class="gate seednote">${esc(moved.join(", "))}: the DNS name points somewhere other than the address built into the node software. Nodes try the built-in address; the DNS address is used only where a node is given the name (priority seeds).</p>` : ""}
    <p class="small muted">Port ${r.port} tested from this server just now. "Connected" uses ${r.checked_from.length ? esc(r.checked_from.join(", ")) : "no running node: start master or a node to see connections"}${r.unanswered.length ? ` (${esc(r.unanswered.join(", "))} did not answer)` : ""}. An open port only means something is listening; a seed can still refuse the node handshake. The list is in panel.json.</p>
    <div class="row"><button class="btn" id="seedCheck">Check again</button></div>`;
  $("seedCheck").onclick = () => { $("seedCheck").disabled = true; $("seedCheck").textContent = "Checking…"; loadSeeds(); };
}

/* ---------------------------------------------------------------- tip the developer */
/* The panel never sends coins and never holds wallet keys: this page only shows the address and a command to paste
   into your own wallet. The address, amounts and the "test address" flag are in panel.json (tip). */
function copyText(text, what) {
  const done = () => toast(`Copied ${what}`), fail = () => toast("Copy is not allowed here. Select the text and press Ctrl+C.");
  if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(done, fail); else fail();
}
function tipPage() {
  const TIP = {...S.panel.tip, address: S.panel.developer_address};
  let amount = TIP.amounts[0];
  $("pg").innerHTML = `${TIP.test ? `<p class="gate">Test address: this is a made-up address for trying the page, not the developer's real one. A wallet refuses it. Do not try to send anything to it.</p>` : ""}
    <div class="bwgrid">
      <div class="bwbox"><h3>Developer address</h3><p class="tipline" id="tipAddr">${esc(TIP.address)}</p>
        <div class="row"><button class="btn" id="tipCopyA">Copy address</button></div></div>
      <div class="bwbox"><h3>Amount</h3><div class="row" id="tipAmts">${TIP.amounts.map(a => `<button class="btn" data-tip="${a}">${num(a)} XEQM</button>`).join("")}</div>
        <div class="fields"><div class="fld"><label for="tipAmt">Or your own amount (XEQM)</label><input type="text" id="tipAmt" inputmode="decimal" autocomplete="off" spellcheck="false"></div></div>
        <p class="small">Paste this into your wallet (xeqm-wallet-cli), then confirm it there:</p><p class="tipline" id="tipCmd"></p>
        <div class="row"><button class="btn go" id="tipCopyC">Copy command</button></div><p class="bwmsg" id="tipMsg" role="status"></p></div></div>
    <p class="small muted">The panel never sends coins and never holds your wallet's keys. A tip is a normal payment from your own wallet and only happens if you send it there. Before you pay, check that the address matches the one published on the project page.</p>`;
  const show = () => {
    $("tipAmts").querySelectorAll("[data-tip]").forEach(b => b.classList.toggle("go", +b.dataset.tip === amount));
    $("tipCmd").textContent = amount ? `transfer ${TIP.address} ${amount}` : "Choose an amount.";
  };
  $("tipAmts").querySelectorAll("[data-tip]").forEach(b => b.onclick = () => { amount = +b.dataset.tip; $("tipAmt").value = ""; $("tipMsg").textContent = ""; show(); });
  $("tipAmt").oninput = () => { const v = $("tipAmt").value.trim();
    if (!v) { amount = TIP.amounts[0]; $("tipMsg").textContent = ""; return show(); }
    const ok = /^\d{1,9}(\.\d{1,9})?$/.test(v) && +v > 0;
    $("tipMsg").className = "bwmsg " + (ok ? "" : "bad"); $("tipMsg").textContent = ok ? "" : "Enter an amount like 75 or 12.5.";
    amount = ok ? +v : 0; show(); };
  $("tipCopyA").onclick = () => copyText(TIP.address, "address");
  $("tipCopyC").onclick = () => amount ? copyText($("tipCmd").textContent, "command") : toast("Choose an amount first.");
  show();
}

/* ---------------------------------------------------------------- events and refresh */
document.addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.group) { cur = last[+b.dataset.group]; render(true); $("tabs").querySelector('[aria-selected="true"]').focus(); }
  else if (b.dataset.tab) { cur = +b.dataset.tab; render(true); document.querySelector('.subs [aria-pressed="true"]').focus(); }
  else if (b.id === "startRestored") {
    if (masterGate("Start restored nodes")) return;
    const rs = SLOTS.filter(i => slot(i).restored && slot(i).container === "none");
    ask({title: "Start restored nodes", danger: true, type: "start restored", fields: [OLD_SERVER, ...(chainField() ? [chainField()] : [])],
      text: `Creates and starts ${rs.map(sn).join(", ")} with their restored keys. Each node is first checked against the network and is not started if its keys are still active on another server. Only continue once these nodes are stopped on their old server.`,
      run: (v, c) => runAction("Start restored nodes", {action: "create", slot: "all", params: {restored: true, chain: v.chain || "none", oldserver: v.oldserver}, confirm: c})});
  }
  else if (b.dataset.parked) { parkedAction(b.dataset.parked); }
  else if (b.dataset.goto) { const [tab, pane] = b.dataset.goto.split(":"); if (pane) toolPane = pane; cur = T.findIndex(t => t.tab === tab); render(true); }
  else if (b.dataset.view) { view = b.dataset.view; loadSettings(); }
  else if (b.dataset.slot) {
    const n = +b.dataset.slot, x = slot(n);
    if (x.container !== "none") { cur = T.findIndex(t => t.tab === "General status"); render(true); return; }
    stopPolling(false); $("scT").textContent = `Slot ${n} (${sn(n)})`; $("scState").hidden = true; $("scOut").hidden = true;
    $("scBody").innerHTML = `<p>${x.keys ? `This slot has restored keys (${esc(short(x.pubkey))}). Start it with New node.` : "Add a node to this slot."}</p>`;
    btns([["Cancel", "", shut], ["Import backup", "", () => { shut(); cur = T.findIndex(t => t.tab === "Import backup"); restorePick.to = n; render(true); }],
      ["New node", "go", () => { shut(); cur = T.findIndex(t => t.tab === "New node"); render(true); nodeCard(String(n)); }]]);
    open();
  }
  else if (b.dataset.masterLog !== undefined) masterLog();
  else if (b.dataset.card !== undefined) { T[cur].list ? listCard(+b.dataset.card) : nodeCard(b.dataset.card); }
});
/* The logo and title go back to the Set up home page. */
document.querySelectorAll(".home").forEach(a => a.onclick = e => { e.preventDefault(); cur = 0; render(true); window.scrollTo(0, 0); });
$("dlg").addEventListener("cancel", () => stopPolling(true));
$("logout").onclick = async () => { try { await api("/api/logout", {}); } catch {} location.replace("/"); };
async function refresh() {
  try { S = await api("/api/status"); render(false); if ($("chStats")) $("chStats").textContent = chainStats(); }
  catch (e) { $("host").textContent = "Panel not answering: " + e.message; }
}
(async () => { await refresh(); render(true); setInterval(refresh, 15000); })();
