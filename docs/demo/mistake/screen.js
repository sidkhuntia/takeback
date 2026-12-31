"use strict";
// One list of events, live or recorded, folded into a state, and the state drawn. A recording is moved through by
// folding the first n of its events again, so what it shows is what the live screen showed.

const $ = (id) => document.getElementById(id);
const SHOT = [1360, 850];
const still = matchMedia("(prefers-reduced-motion: reduce)");

const nothing = () => ({
  task: "", status: "", mood: "", steps: [], mail: [], arrived: null, hold: null, lane: 0, x: 0, lanes: [{ x: 0, from: null }],
  shot: null, was: null, box: null, doing: "", thought: "", over: true, run: "",
});

function fold(s, e) {
  const step = e.cut && s.steps.find((x) => x.cut === e.cut);
  if (e.shot) { s.was = s.shot; s.shot = e.shot; s.box = null; }
  switch (e.kind) {
    case "task":
      s = { ...nothing(), task: e.text, status: "Starting a machine", over: false };
      if (e.inbox) s.arrived = [];
      break;
    case "start": case "recover":
      s.run = e.run; s.status = "The agent is reading"; s.doing = e.kind === "start" ? "A machine of its own, started from a saved one" : "Taken up where it was left";
      break;
    case "say":
      s.thought = e.thought; s.status = "The agent is working"; s.mood = "";
      break;
    case "capture":
      s.steps.push({ cut: e.cut, label: e.label, thought: s.thought, state: "acting", lane: s.lane, x: s.x++, capture: e.capture_ms });
      s.doing = `${e.label}. The whole machine was saved first, in ${e.capture_ms} ms.`;
      break;
    case "act":
      s.box = e.box; s.status = "The agent is reading";
      if (step) { step.state = "passed"; step.error = e.error; step.before = s.was; step.after = s.shot; }
      break;
    case "hold":
      s.hold = e; s.status = "Waiting for you"; s.mood = "wait"; s.doing = `${e.late ? "An earlier action" : step?.label ?? "The last action"} is held.`;
      if (step) step.state = "held";
      break;
    case "accept":
      s.hold = null; s.status = "The agent is reading"; s.mood = "";
      if (step) { step.state = "kept"; step.sent = e.send.length; step.dropped = e.drop.length; }
      s.doing = "Kept." + (e.send.length ? ` ${count(e.send.length, "email")} let go.` : "") + (e.drop.length ? ` ${count(e.drop.length, "email")} deleted.` : "");
      break;
    case "rewind": {
      s.hold = null; s.status = "Taken back"; s.mood = "stop";
      const at = s.steps.indexOf(step);
      for (const x of s.steps.slice(Math.max(at, 0))) if (!x.gone) { x.gone = true; if (x === step || x.state === "kept") x.state = "taken"; }
      if (step) { step.rewind = e.rewind_ms; s.x = step.x; }
      s.lanes.push({ x: s.x, from: step ? step.lane : s.lane });
      s.lane = s.lanes.length - 1;
      s.doing = `Everything is as it was before that action. Going back took ${e.rewind_ms} ms.`;
      break;
    }
    case "why": if (step) step.why = e.why; break;
    case "mail": s.mail = e.mail; if (e.arrived) s.arrived = e.arrived; break;
    case "done": s.over = true; s.status = "The agent is done"; s.mood = "go"; s.doing = e.summary; break;
    case "stopped": s.over = true; s.status = "Stopped"; s.mood = ""; break;
    case "failed": s.over = true; s.status = "The run failed"; s.mood = "stop"; s.doing = e.why; break;
  }
  return s;
}

const count = (n, what) => `${n} ${what}${n === 1 ? "" : "s"}`;
const make = (tag, props = {}, ...inside) => { const x = Object.assign(document.createElement(tag), props); x.append(...inside); return x; };
const FATE = {
  held: ["held", "wait"], released: ["on its way", "go"], sending: ["on its way", "go"], sent: ["sent", "go"],
  void: ["never left", "stop"], dropped: ["deleted", "stop"], failed: ["refused by the mail server", "stop"], unknown: ["may have arrived", "stop"],
};

let state = nothing(), side = "after", all = false, another = false, drawnHold = null;

function draw() {
  const s = state;
  $("task").textContent = s.task;
  $("status").textContent = s.status; $("status").dataset.mood = s.mood;
  $("begin").hidden = !!RECORDING || !s.over || (!!s.task && !another);
  $("another").hidden = !!RECORDING || !s.over || !s.task || another;
  $("stop").hidden = !!RECORDING || s.over;
  $("doing").textContent = s.doing;
  $("blank").hidden = !!s.shot;
  drawShot(s); drawTrack(s); drawHold(s); drawMail(s); drawSteps(s);
}

let shown = null, later;
function drawShot(s) {
  const held = s.hold && s.steps.find((x) => x.cut === s.hold.cut);
  const canFlip = !!(held && held.before && held.after);
  $("flip").hidden = !canFlip;
  const want = canFlip && side === "before" ? held.before : s.shot;
  for (const b of $("flip").children) b.setAttribute("aria-pressed", b.dataset.side === side);
  if (want === shown) return;
  const under = $("under"), over = $("over"), ring = $("ring");
  if (!want) { over.removeAttribute("src"); under.removeAttribute("src"); shown = null; return; }
  if (shown) under.src = shown;
  shown = want;
  clearTimeout(later);
  over.style.transition = "none"; over.style.opacity = 0;
  over.src = want;
  const box = s.box;
  ring.hidden = !box || side === "before";
  if (box) {
    const [w, h] = SHOT, pad = 5;
    ring.style.cssText = `left:${(box.x - pad) / w * 100}%;top:${(box.y - pad) / h * 100}%;width:${(box.width + 2 * pad) / w * 100}%;height:${(box.height + 2 * pad) / h * 100}%`;
  }
  const swap = () => { over.style.transition = ""; over.style.opacity = 1; ring.hidden = true; };
  // Where the agent clicked shows for a moment on the page as it was, then the page that came of it.
  later = setTimeout(swap, box && !ring.hidden && !still.matches ? 700 : 20);
}

const W = 46, H = 40, PAD = 28;
function drawTrack(s) {
  const at = (x, lane) => [PAD + x * W, 26 + lane * H];
  const width = PAD * 2 + Math.max(8, ...s.steps.map((x) => x.x + 1)) * W, height = 52 + (s.lanes.length - 1) * H;
  let rails = "", marks = "";
  s.lanes.forEach((lane, i) => {
    const mine = s.steps.filter((x) => x.lane === i), live = i === s.lane;
    const line = (a, b, gone) => { const [x1, y] = at(a, i), [x2] = at(b, i); if (b > a) rails += `<path class="rail${gone ? " gone" : ""}" d="M${x1} ${y}H${x2}"/>`; };
    const start = lane.from === null ? -0.35 : lane.x - 0.35;
    if (lane.from !== null) {
      const [x1, y1] = at(lane.x - 0.8, lane.from), [x2, y2] = at(start, i);
      rails += `<path class="rail" d="M${x1} ${y1}C${x1 + 14} ${y1} ${x1 + 2} ${y2} ${x2} ${y2}"/>`;
    }
    const good = mine.filter((x) => !x.gone), end = live ? s.x : Math.max(start, ...good.map((x) => x.x + 0.2));
    line(start, end, false);
    if (!live && mine.length) line(end, Math.max(...mine.map((x) => x.x)) + 0.35, true);
  });
  for (const x of s.steps) {
    const [cx, cy] = at(x.x, x.lane), title = `<title>${escape(x.label)}</title>`;
    marks += x.state === "taken" ? `<path class="taken" d="M${cx - 6} ${cy - 6}l12 12m0 -12l-12 12">${title}</path>`
      : `<g class="${x.gone ? "gone" : ""}"><circle class="${x.state}" cx="${cx}" cy="${cy}" r="${{ passed: 4.5, kept: 8, held: 8, acting: 6 }[x.state]}">${title}</circle></g>`;
  }
  const [hx, hy] = at(s.hold ? (s.steps.find((x) => x.cut === s.hold.cut)?.x ?? s.x) : Math.max(s.x - (s.steps.at(-1)?.state === "acting" ? 1 : 0), 0), s.lane);
  const box = $("track"), head = box.querySelector("#head"), from = head?.style.transform;
  box.innerHTML = `<svg width="${width}" height="${height}" role="img" aria-label="${count(s.steps.length, "action")}, ${s.lanes.length - 1} taken back">${rails}${marks}<circle id="head" r="13"/></svg>`;
  const fresh = box.querySelector("#head"), to = `translate(${hx}px, ${hy}px)`;
  fresh.style.transform = from || to;
  fresh.getBoundingClientRect();
  fresh.style.transform = to;
  box.scrollLeft = hx - box.clientWidth * 0.7;
  if (height > 300) box.scrollTop = hy;
}
const escape = (t) => t.replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);

function drawHold(s) {
  const h = s.hold;
  $("hold").hidden = !h;
  if (!h) { drawnHold = null; return; }
  if (drawnHold === h && !all) return;
  if (drawnHold !== h) { drawnHold = h; $("why").value = ""; side = "after"; all = false; }
  const step = s.steps.find((x) => x.cut === h.cut);
  $("hold-title").textContent = step ? `${step.label}: may this stand?` : "May this stand?";
  $("late").hidden = !h.late;
  $("letters").replaceChildren(
    ...h.mail.map((m) => {
      const box = make("input", { type: "checkbox", checked: true, value: m.id, disabled: !!RECORDING });
      box.onchange = words;
      return make("label", {}, box, make("span", { textContent: `Send “${m.subject}”` }), make("small", { textContent: `to ${m.receivers.join(", ")}` }));
    }),
    ...h.warnings.map((w) => make("p", { textContent: w })),
  );
  const most = all ? Infinity : 4;
  const order = (c) => (c.startsWith("changes") ? 0 : c.startsWith("deletes") ? 1 : 2);
  $("changes").replaceChildren(...h.changes.toSorted((a, b) => order(a) - order(b)).slice(0, most).map((c) => make("li", { textContent: c.replaceAll(" -> ", " → ").replace(/ None(?= →|;|$)/g, " empty").replace(/:\s*$/, "") })));
  if (!h.changes.length) $("changes").append(make("li", { textContent: "No business record is different.", className: "none" }));
  $("rest").hidden = h.changes.length <= most;
  $("rest").textContent = `Show all ${h.changes.length}`;
  words();
  for (const id of ["accept", "reject", "why"]) $(id).disabled = !!RECORDING;
}
const chosen = () => [...$("letters").querySelectorAll("input:checked")].map((x) => +x.value);
function words() {
  const n = chosen().length, of = state.hold?.mail.length ?? 0;
  $("accept").textContent = !of ? "Keep it" : n ? `Keep it, send ${count(n, "email")}` : "Keep it, send nothing";
}

function drawMail(s) {
  const list = (where, mail, empty, fate) => where.replaceChildren(...(mail.length ? mail.map((m) => {
    const li = make("li", {}, make("span", { textContent: m.subject }));
    if (fate) { const [word, mood] = FATE[m.state]; const b = make("b", { textContent: word }); b.dataset.mood = mood; li.append(b); }
    li.append(make("small", { textContent: `to ${m.receivers.join(", ")}` }));
    return li;
  }) : [make("li", { textContent: empty, className: "none" })]));
  list($("mail"), s.mail, "None yet.", true);
  $("inbox").hidden = !s.arrived;
  if (s.arrived) list($("arrived"), s.arrived, "Nothing has arrived.", false);
}

function drawSteps(s) {
  const last = s.steps.filter((x) => x.state === "kept" && !x.gone);
  $("steps").replaceChildren(...(s.steps.length ? s.steps.map((x) => {
    const li = make("li", {}, make("span", { textContent: x.label }));
    const [word, mood] = { acting: ["", ""], passed: [x.gone ? "taken back" : "", "stop"], held: ["waits for you", "wait"], kept: ["kept", "go"], taken: ["taken back", "stop"] }[x.state];
    const b = make("b", { textContent: word }); b.dataset.mood = mood; li.append(b);
    if (x.thought) li.append(make("small", { textContent: x.thought }));
    if (x.error) li.append(make("small", { textContent: `It failed: ${x.error}` }));
    if (x.why) li.append(make("small", { textContent: `You said: ${x.why}` }));
    if (s.over && !RECORDING && last.includes(x)) li.append(make("button", { type: "button", className: "plain", textContent: "Undo everything from here on", onclick: () => ask("undo", { cut: x.cut }) }));
    return li;
  }) : [make("li", { textContent: "Nothing yet.", className: "none" })]));
  $("steps").scrollTop = $("steps").scrollHeight;
}

let quiet;
function trouble(text) {
  $("trouble").textContent = text; $("trouble").hidden = !text;
  clearTimeout(quiet); if (text) quiet = setTimeout(() => trouble(""), 9000);
}
async function ask(what, body = {}) {
  const buttons = ["accept", "reject", "stop"].map($);
  buttons.forEach((b) => { b.disabled = true; });
  try {
    const r = await fetch(what, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    if (!r.ok) {
      const said = await r.json().catch(() => ({}));
      trouble((said.why ?? `The server answered ${r.status}`) + (said.mail?.length ? `: “${said.mail[0].subject}” to ${said.mail[0].receivers.join(", ")}` : ""));
    } else trouble("");
  } catch { trouble("The server does not answer."); }
  buttons.forEach((b) => { b.disabled = false; });
}

$("accept").onclick = () => ask("decide", { cut: state.hold.cut, verdict: "accept", send: chosen() });
$("reject").onclick = () => {
  $("doing").textContent = "Going back";
  ask("decide", { cut: state.hold.cut, verdict: "reject", why: $("why").value.trim() });
};
$("another").onclick = () => { another = true; draw(); $("wish").focus(); };
$("stop").onclick = () => ask("stop");
$("rest").onclick = () => { all = true; drawHold(state); };
$("begin").onsubmit = (e) => { e.preventDefault(); another = false; ask("begin", { task: $("wish").value }); };
for (const b of $("flip").children) b.onclick = () => { side = b.dataset.side; drawShot(state); };

function live() {
  const from = new EventSource("events");
  from.onmessage = (m) => {
    const e = JSON.parse(m.data);
    if (e.n === 0) state = nothing();
    state = fold(state, e);
    draw();
  };
  from.onopen = () => { state = nothing(); trouble(""); };
  from.onerror = () => trouble("The server does not answer. This page goes on when it is back.");
}

function recorded(events) {
  const MOST = 3; // seconds: longer waits, for the model or for a person, are cut to this
  let clock = 0;
  const times = events.map((e, i) => (clock += i ? Math.min(e.at - events[i - 1].at, MOST) : 0));
  let at = 0, now = 0, playing = !still.matches, last = performance.now();
  const seek = $("seek"), total = times.at(-1) ?? 0;
  $("player").hidden = false; seek.max = events.length;
  const word = () => { $("play").textContent = playing ? "Pause" : at >= events.length ? "Again" : "Play"; };
  const clockText = (t) => `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, "0")}`;
  const goto = (n) => {
    if (n < at) { state = nothing(); at = 0; drawnHold = null; }
    const moved = at !== n;
    while (at < n) state = fold(state, events[at++]);
    if (moved) draw();
    seek.value = at; word();
  };
  const tick = (t) => {
    if (playing) {
      now += (t - last) / 1000 * +$("speed").value;
      let n = at; while (n < events.length && times[n] <= now) n++;
      if (n !== at) goto(n);
      if (at >= events.length) { playing = false; word(); }
    }
    last = t;
    $("clock").textContent = `${clockText(Math.min(now, total))} / ${clockText(total)}`;
    requestAnimationFrame(tick);
  };
  $("play").onclick = () => { if (at >= events.length) { goto(0); now = 0; } playing = !playing; word(); };
  seek.oninput = () => { playing = false; const n = +seek.value; goto(n); now = times[Math.max(n - 1, 0)]; };
  draw(); word(); requestAnimationFrame(tick);
}

if (RECORDING) recorded(RECORDING); else { draw(); live(); }
