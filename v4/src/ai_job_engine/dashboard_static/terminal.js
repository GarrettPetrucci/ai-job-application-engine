"use strict";
// Airport terminal view. It only reads saved records; the animation is presentation, never the record.
(() => {
  const {el, person, plane, look, INK} = TerminalArt;
  const DESK = [380, 760, 1140];                          // desk centres in the artwork's 2172x724 space
  const AT = (step) => [0, 0, 0, 1, 2][step - 1];         // recorded desks 1-5 -> drawn desk; 6 is the aircraft
  const UNIFORM = ["#7a4fb5", "#1f8a70", "#c2571c"];
  const SEATS = [1369, 1322, 1274, 1226, 1178, 884, 836, 788, 741, 693, 418, 370, 322, 274, 226];  // three benches, nearest the gate first
  const FLIGHT = 15;
  const LANE = 548, SPOT = 462, SEAT = 650, DOORS = [72, 1534], PARK = [1958, 445];
  const ROLES = ["Job Discovery", "Posting & Duplicate Check", "Resume & Cover Letter", "Application Autofill",
    "Final Review", "Submission Confirmation"];
  const PLATES = [["Resume &", "Cover Letter"], ["Application", "Autofill"], ["Final", "Review"]];
  const BUSY = ["working", "blocked", "you", "queued", "idle", "unknown"];
  // The first desk also covers the two recorded steps before documents.
  const desks = (stations) => {
    const first = stations.slice(0, 3);
    const lead = [...first].sort((a, b) => BUSY.indexOf(a.status) - BUSY.indexOf(b.status) || b.number - a.number)[0];
    const waiting = first.reduce((sum, s) => sum + (s.waiting || 0), 0);
    return [{...lead, waiting, unchecked: 0}, stations[3], stations[4]];
  };
  const DOT = {working: "#22c55e", queued: "#3b82f6", you: "#facc15", blocked: "#ef4444", idle: "#9ca3af", unknown: "#9ca3af"};
  const WORD = {working: "Working", queued: "Queued", you: "Waiting for you", blocked: "Blocked", idle: "Idle", unknown: "Unknown"};
  const still = () => matchMedia("(prefers-reduced-motion: reduce)").matches || document.hidden;

  let scene, view = null, shown = null, busy = false, queued = null, demo = null, timer, listTab = "jobs", stage = "";
  const actors = new Map();

  const wait = (ms) => new Promise((done) => setTimeout(done, ms));
  const short = (text, size) => text.length > size ? text.slice(0, size - 1).trimEnd() + "…" : text;
  const when = (value) => {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "";
    const day = date.toDateString() === new Date().toDateString() ? "" : date.toLocaleDateString("en-US", {month: "short", day: "numeric"}) + ", ";
    return day + date.toLocaleTimeString("en-US", {hour: "numeric", minute: "2-digit"});
  };
  const text = (parent, x, y, value, attrs = {}) => {
    const node = el("text", {x, y, "text-anchor": "middle", ...attrs}, parent);
    node.textContent = value;
    return node;
  };
  const press = (node, action) => {
    node.setAttribute("tabindex", "0");
    node.setAttribute("role", "button");
    node.classList.add("pressable");
    node.addEventListener("click", action);
    node.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); action(); }
    });
  };

  function build() {
    const svg = $("terminal-svg");
    svg.replaceChildren();
    el("image", {href: "/terminal.png", x: 0, y: 0, width: 2172, height: 724}, svg);
    const clip = el("clipPath", {id: "desk-fronts"}, el("defs", {}, svg));
    for (const x of DESK) {
      el("rect", {x: x - 79, y: 304, width: 158, height: 76}, clip);
      el("rect", {x: x - 23, y: 286, width: 46, height: 20}, clip);
    }
    scene = {svg};
    scene.workers = el("g", {}, svg);
    // The desks again, on top, so staff stand behind them.
    el("image", {href: "/terminal.png", x: 0, y: 0, width: 2172, height: 724, "clip-path": "url(#desk-fronts)", "pointer-events": "none"}, svg);
    scene.doors = DOORS.map((x) => {
      const door = el("g", {class: "door"}, svg);
      const leaf = (y) => el("rect", {x: x - 6, y, width: 12, height: 33, rx: 3, fill: "#8fc7ea", stroke: INK, "stroke-width": 2}, door);
      return {x, leaves: [leaf(478), leaf(511)], open: 0, holds: 0};
    });
    scene.plane = el("g", {class: "aircraft"}, svg);
    scene.plane.append(plane());
    park(PARK[0], PARK[1], 0, 1);
    scene.tube = el("rect", {x: 1866, y: 464, width: 56, height: 30, rx: 5, fill: "#9aa6bd", stroke: INK, "stroke-width": 3}, svg);
    scene.actors = el("g", {}, svg);
    scene.labels = el("g", {class: "labels"}, svg);
    const gate = el("g", {class: "gate-board"}, svg);
    el("rect", {x: 1578, y: 566, width: 206, height: 104, rx: 10, fill: "#16233d", stroke: "#fff", "stroke-width": 3}, gate);
    scene.flight = text(gate, 1681, 592, "", {class: "board-small"});
    scene.count = text(gate, 1681, 634, "", {class: "board-big"});
    scene.state = text(gate, 1681, 660, "", {class: "board-small"});
    press(gate, () => { listTab = "flights"; lists(); $("terminal-side").scrollIntoView({block: "nearest", behavior: still() ? "auto" : "smooth"}); });
    text(svg, 1500, 448, "GATE A1", {class: "sign"});
    scene.stamp = text(svg, 760, 162, "", {class: "stamp"});
    actors.clear();
  }

  function park(x, y, turn, size) {
    scene.plane.setAttribute("transform", `translate(${x} ${y}) rotate(${turn}) scale(${size})`);
  }
  function tween(ms, step) {
    return new Promise((done) => {
      const start = performance.now();
      const frame = (now) => {
        const t = Math.min(1, (now - start) / ms);
        step(t);
        if (t < 1) requestAnimationFrame(frame); else done();
      };
      requestAnimationFrame(frame);
    });
  }
  function door(index, open) {
    const item = scene.doors[index];
    item.holds = Math.max(0, item.holds + (open ? 1 : -1));
    const target = item.holds ? 1 : 0;
    if (item.open === target) return;
    const from = item.open;
    item.open = target;
    tween(240, (t) => {
      const height = 33 - 27 * (from + (target - from) * t);
      item.leaves[0].setAttribute("height", height);
      item.leaves[1].setAttribute("height", height);
      item.leaves[1].setAttribute("y", 544 - height);
    });
  }

  function actor(key, x, y) {
    let item = actors.get(key);
    if (item) return item;
    const g = el("g", {class: "traveler", "data-key": key}, scene.actors);
    g.append(person(look(key)));
    const title = el("title", {}, g);
    item = {key, g, title, x, y, run: 0};
    press(g, () => openTraveler(key));
    actors.set(key, item);
    place(item, x, y);
    return item;
  }
  function place(item, x, y) {
    item.x = x;
    item.y = y;
    item.g.setAttribute("transform", `translate(${x.toFixed(1)} ${y.toFixed(1)})`);
  }
  function remove(key) {
    const item = actors.get(key);
    if (!item) return;
    item.run++;
    item.g.remove();
    actors.delete(key);
  }

  // Walk a list of points at a steady pace, opening each door on approach.
  async function walk(item, points, pace = .42) {
    const run = ++item.run, near = new Set();
    item.g.classList.add("walking");
    item.g.classList.remove("seated");
    for (const [x, y] of points) {
      const fromX = item.x, fromY = item.y, length = Math.hypot(x - fromX, y - fromY);
      if (length < 1) continue;
      await tween(length / pace, (t) => {
        if (run !== item.run) return;
        place(item, fromX + (x - fromX) * t, fromY + (y - fromY) * t);
        DOORS.forEach((doorX, index) => {
          const close = Math.abs(item.x - doorX) < 80 && Math.abs(item.y - LANE) < 45;
          if (close !== near.has(index)) { close ? near.add(index) : near.delete(index); door(index, close); }
        });
      });
      if (run !== item.run) break;
    }
    near.forEach((index) => door(index, false));
    if (run === item.run) item.g.classList.remove("walking");
  }

  function deskTargets(floor) {
    const targets = new Map(), labels = [];
    DESK.forEach((x, index) => {
      const here = floor.filter((t) => AT(t.desk) === index);
      here.slice(0, 2).forEach((t, n) => targets.set(t.id, {x: here.length === 1 ? x : x - 36 + n * 72, y: SPOT, info: t}));
      if (here.length) labels.push({x, value: short(here[0].company, 17) + (here.length > 1 ? ` +${here.length - 1}` : ""), id: here[0].id});
    });
    return {targets, labels};
  }
  function seatTargets(waiting) {
    return new Map(waiting.map((p, index) => [p.pod, {x: SEATS[index], y: SEAT, seat: true, info: p}]));
  }

  function settle(next, animate) {
    const {targets, labels} = deskTargets(next.floor);
    for (const [key, value] of seatTargets(next.flights.waiting)) targets.set(key, value);
    for (const key of [...actors.keys()]) if (!targets.has(key)) remove(key);
    for (const [key, to] of targets) {
      const known = actors.get(key);
      const item = known || actor(key, animate ? -30 : to.x, animate ? LANE : to.y);
      item.title.textContent = `${to.info.company}: ${to.info.title}`;
      item.g.setAttribute("aria-label", item.title.textContent);
      const finish = () => item.g.classList.toggle("seated", !!to.seat);
      if (item.x === to.x && item.y === to.y) { finish(); continue; }
      if (item.goal === `${to.x},${to.y}` && item.g.classList.contains("walking")) continue;
      item.goal = `${to.x},${to.y}`;
      if (!animate) { item.run++; item.g.classList.remove("walking"); place(item, to.x, to.y); finish(); continue; }
      // Someone new comes in through the entrance.
      const path = [known ? [item.x, LANE] : [DOORS[0], LANE], [to.x, LANE], [to.x, to.y]];
      walk(item, path).then(finish);
    }
    scene.labels.replaceChildren();
    for (const label of labels) {
      const node = text(scene.labels, label.x, 494, label.value, {class: "tag"});
      press(node, () => openTraveler(label.id));
    }
  }

  function staff(stations) {
    scene.workers.replaceChildren();
    desks(stations).forEach((station, index) => {
      const x = DESK[index];
      const g = el("g", {class: "worker " + station.status}, scene.workers);
      const figure = person({...look("staff" + index), shirt: UNIFORM[index], pants: "#2a3350", briefcase: false, cap: false});
      const holder = el("g", {transform: `translate(${x - 46} 340)`}, g);
      holder.append(figure);
      el("rect", {x: x - 107, y: 192, width: 214, height: 54, rx: 8, class: "plate"}, g);
      el("circle", {cx: x - 95, cy: 203, r: 7, fill: DOT[station.status], stroke: INK, "stroke-width": 2}, g);
      PLATES[index].forEach((line, n) => text(g, x, 214 + n * 23, line, {class: "role"}));
      el("title", {}, g).textContent = `${station.role}: ${station.text}`;
      g.setAttribute("aria-label", `${station.role}: ${station.text}`);
      if (station.waiting > 2 || station.unchecked) {
        const value = station.waiting > 2 ? `${station.waiting} here` : `${station.unchecked.toLocaleString("en-US")} unchecked`;
        text(g, x, 366, value, {class: "badge"});
      }
      press(g, () => openWorker(station));
    });
  }

  function gateBoard(number, count, size, note) {
    scene.flight.textContent = number ? "FLIGHT JT-" + String(number).padStart(3, "0") : "FLIGHTS PAUSED";
    scene.count.textContent = number ? `${count}/${size}` : "—";
    scene.state.textContent = note;
    setText("flight-name", scene.flight.textContent);
    setText("flight-count", scene.count.textContent);
    setText("flight-note", note);
    $("flight-progress").max = size;
    $("flight-progress").value = number ? count : 0;
  }

  // Inside the jet bridge a passenger is out of sight; only the company name travels on to the aircraft.
  async function ride(name) {
    const chip = el("g", {class: "chip"}, scene.actors);
    el("rect", {x: -66, y: -15, width: 132, height: 30, rx: 9}, chip);
    text(chip, 0, 6, short(name, 13));
    const path = [[1600, 505], [1838, 498], [1925, 478]];
    chip.setAttribute("transform", `translate(${path[0]})`);
    for (let leg = 1; leg < path.length; leg++) {
      const [x, y] = path[leg - 1], [toX, toY] = path[leg];
      await tween(Math.hypot(toX - x, toY - y) / .3, (t) => chip.setAttribute("transform", `translate(${x + (toX - x) * t} ${y + (toY - y) * t})`));
    }
    chip.remove();
  }
  const restingBoard = (flights) => gateBoard(flights.number, flights.waiting.length, flights.size,
    flights.error ? "See below" : flights.waiting.length ? "confirmed, boarding" : "gate open");

  // Presentation only: the flight was already saved as departed before this runs.
  async function depart(flight, size) {
    const seats = [...flight.passengers];
    seats.forEach((p, index) => {
      const item = actor(p.pod, SEATS[index], SEAT);
      item.title.textContent = `${p.company}: ${p.title}`;
    });
    gateBoard(flight.number, size, size, "FLIGHT FULL");
    await wait(900);
    door(1, true);
    let aboard = 0;
    await Promise.all(seats.map(async (p, index) => {
      await wait(index * 540);
      const item = actors.get(p.pod);
      await walk(item, [[item.x, LANE], [DOORS[1], LANE]], .6);
      remove(p.pod);
      await ride(p.company);
      gateBoard(flight.number, size, size, `on board ${++aboard}/${size}`);
    }));
    door(1, false);
    gateBoard(flight.number, size, size, "doors closed");
    await tween(700, (t) => scene.tube.setAttribute("width", 56 - 50 * t));
    gateBoard(flight.number, size, size, "pushing back");
    await tween(1600, (t) => park(PARK[0], PARK[1] - 250 * t, 0, 1 - .12 * t));
    await tween(1100, (t) => park(1958 + 80 * t, 195 - 85 * Math.sin(t * Math.PI / 2), 90 * t, .88 - .1 * t));
    gateBoard(flight.number, size, size, "taking off");
    await tween(2200, (t) => park(2038 - 2350 * t * t, 110, 90, .78 + .3 * t * t));
    gateBoard(flight.number, size, size, "departed");
    await wait(500);
    gateBoard(flight.number + 1, 0, size, "next aircraft arriving");
    await tween(1300, (t) => park(-220 + 2098 * (1 - (1 - t) * (1 - t)), 110, -90, .8));
    await tween(800, (t) => park(1878 + 80 * Math.sin(t * Math.PI / 2), 110 + 90 * t * t, -90 + 90 * t, .8 + .08 * t));
    await tween(900, (t) => park(PARK[0], 200 + 245 * t, 0, .88 + .12 * t));
    await tween(500, (t) => scene.tube.setAttribute("width", 6 + 50 * t));
  }

  async function apply(next) {
    if (busy) { queued = next; return; }
    const previous = shown;
    view = next;
    const moving = !!previous && !still();
    const left = previous && next.flights.number > previous.flights.number
      ? next.flights.departed.filter((f) => f.number >= previous.flights.number).pop() : null;
    shown = next;
    metrics(next);
    staff(next.stations);
    lists();
    review();
    if (left && moving) {
      busy = true;
      // Everyone already seated stays; the last to be confirmed walks past the Gate Agent to a seat.
      const late = left.passengers.filter((p) => !previous.flights.waiting.some((w) => w.pod === p.pod));
      const from = new Map(late.map((p) => [p.pod, actors.get(p.pod)]).map(([key, item]) => [key, item ? [item.x, item.y] : [DESK[2], SPOT]]));
      settle({floor: next.floor, flights: {waiting: left.passengers}}, false);
      for (const p of late) {
        const item = actors.get(p.pod), to = [item.x, item.y], start = from.get(p.pod);
        item.g.classList.remove("seated");
        place(item, ...start);
        await walk(item, [[start[0], LANE], [to[0], LANE], to]);
        item.g.classList.add("seated");
      }
      await depart(left, next.flights.size);
      busy = false;
      settle(view, false);
      restingBoard(view.flights);
      if (queued) { const value = queued; queued = null; apply(value); }
      return;
    }
    settle(next, moving);
    restingBoard(next.flights);
  }

  function metrics(next) {
    const m = next.metrics;
    const inventory = m.inventory || {};
    for (const [id, key] of [["tm-discovered", "total"], ["tm-related", "related"], ["tm-unrelated", "unrelated"], ["tm-expired", "expired"]])
      setText(id, (inventory[key] ?? 0).toLocaleString("en-US"));
    for (const [id, key] of [["tm-sources", "sources"], ["tm-applied-from", "applied_from"]]) {
      // One chip per name in the data, so a new source or application site makes its own room.
      const box = document.getElementById(id), rows = inventory[key] || [], text = JSON.stringify(rows);
      if (!box || box.dataset.rows === text) continue;
      box.dataset.rows = text;
      box.replaceChildren(...rows.map(([name, count]) => {
        const chip = document.createElement("span"), number = document.createElement("strong");
        number.textContent = count.toLocaleString("en-US");
        chip.append(name + " ", number);
        return chip;
      }));
    }
    setText("tm-ready", m.ready);
    setText("tm-today", m.confirmed_today);
    setText("tm-applied", m.confirmed_total);
    setText("tm-active", next.floor.filter((t) => t.desk !== 5).length);
    setText("tm-today-note", `confirmed only`);
  }

  const row = (id, cells) => `<tr${id ? ` data-job="${escape(id)}" tabindex="0"` : ""}>${cells.map((c) => `<td>${c}</td>`).join("")}</tr>`;
  const names = (item) => `<b>${escape(item.company)}</b><small>${escape(item.title)}</small>`;

  const STAGES = {1: "Discovery", 2: "Posting Check", 3: "Documents", 4: "Autofill", 5: "Final Review", 6: "Confirmation"};
  const PATHS = {1: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zm5 12 4 4", 2: "M5 4h14v16H5zM8 9h8M8 13h8M8 17h5", 3: "M7 3h7l4 4v14H7zM14 3v4h4",
    4: "M13 3 5 14h6l-1 7 8-11h-6z", 5: "M12 4a4 4 0 1 0 0 8 4 4 0 0 0 0-8zM5 21c0-4 3-6 7-6s7 2 7 6", 6: "M5 12l5 5 9-11",
    engineer: "M7 7h10v10H7zM10 2v3M14 2v3M10 19v3M14 19v3M2 10h3M2 14h3M19 10h3M19 14h3", analyst: "M5 20V11M12 20V4M19 20v-6",
    other: "M4 8h16v12H4zM9 8V5h6v3M4 13h16", company: "M5 21V4h10v17M15 9h4v12M3 21h18M8 8h1M11 8h1M8 12h1M11 12h1M8 16h1M11 16h1"};
  const glyph = (key) => `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${PATHS[key]}"/></svg>`;
  const kind = (title) => /engineer|developer/i.test(title) ? "engineer" : /analy|scien|intelligence/i.test(title) ? "analyst" : "other";

  function ago(value) {
    const minutes = Math.floor((Date.now() - new Date(value).getTime()) / 60000);
    if (Number.isNaN(minutes)) return "";
    if (minutes < 1) return "now";
    if (minutes < 60) return `${minutes}m ago`;
    if (minutes < 1440) return `${Math.floor(minutes / 60)}h ago`;
    if (minutes < 43200) return `${Math.floor(minutes / 1440)}d ago`;
    return new Date(value).toLocaleDateString("en-US", {month: "short", day: "numeric"});
  }

  function jobRow(t) {
    const done = t.desk === 6, value = done ? view.steps : t.done;
    const said = done ? "Complete" : `${t.done} of ${view.steps} steps recorded`;
    return `<tr data-job="${escape(t.id)}" tabindex="0">` +
      `<td><span class="job-icon">${glyph(kind(t.title))}</span><b title="${escape(t.title)}">${escape(t.title)}</b></td>` +
      `<td><span class="job-company" title="${escape(t.company)}">${glyph("company")}${escape(t.company)}</span></td>` +
      `<td><span class="badge-stage s${t.desk}" title="${escape(t.step)}">${glyph(t.desk)}${STAGES[t.desk]}</span></td>` +
      `<td><span class="job-progress${done ? " complete" : ""}"><progress max="${view.steps}" value="${value}" aria-label="${said}" title="${said}"></progress><em>${done ? "Complete" : `${t.done}/${view.steps}`}</em></span></td>` +
      `<td title="${escape(when(t.since))}">${ago(t.since)}</td>` +
      `<td><button type="button" data-job="${escape(t.id)}" aria-label="Details for ${escape(t.company)}">⋯</button></td></tr>`;
  }

  function jobs(find) {
    const all = [...view.floor, ...view.confirmed];
    stableMarkup("terminal-chips", [["", "All"], ...Object.entries(STAGES)].map(([desk, name]) =>
      `<button type="button" data-stage="${desk}" aria-pressed="${desk === stage}">${escape(name)} <b>${all.filter((t) => !desk || String(t.desk) === desk).length}</b></button>`).join(""));
    const found = all.filter((t) => (!stage || String(t.desk) === stage) && (!find || `${t.company} ${t.title}`.toLowerCase().includes(find)));
    stableMarkup("terminal-active", found.slice(0, 60).map(jobRow).join("") || row("", ['<span class="muted">No applications match.</span>']));
    setText("terminal-active-count", `${Math.min(found.length, 60)} of ${found.length} shown` +
      (view.backlog.older ? ` · ${view.backlog.older} older packages are under Applications` : ""));
  }

  // The review panel: forms filled and waiting, then saved packages from the Applications list.
  let saved = {rows: [], total: 0}, savedAt = 0;
  async function loadSaved() {
    if (Date.now() - savedAt < 30000) return;
    savedAt = Date.now();
    try {
      const reply = await api("/api/applications?filter=" + encodeURIComponent("Ready for My Review"));
      saved = {rows: reply.rows, total: reply.page.total};
      review();
    } catch { savedAt = 0; }
  }
  function review() {
    if (!view) return;
    const filled = view.floor.filter((t) => t.desk === 5);
    stableMarkup("review-filled", filled.map((t) => `<li><button type="button" data-job="${escape(t.id)}">${names(t)}</button></li>`).join("") ||
      '<li class="muted">None waiting.</li>');
    $("review-packages").hidden = !!demo;
    stableMarkup("review-saved", saved.rows.map((r) =>
      `<li><button type="button" data-filter="Ready for My Review" data-app="${escape(r.application_id)}" data-query="${escape(`${r.company} ${r.title}`)}">${names(r)}</button></li>`).join("") +
      (saved.total > saved.rows.length ? `<li class="muted">${saved.total - saved.rows.length} more under Saved packages.</li>` : ""));
    setText("review-summary", `${filled.length} filled` + (demo ? "" : ` · ${saved.total} saved`));
  }

  function lists() {
    if (!view) return;
    const find = $("terminal-find").value.trim().toLowerCase();
    $("terminal-jobs").hidden = listTab !== "jobs";
    $("terminal-other").hidden = listTab === "jobs";
    jobs(find);
    for (const tab of document.querySelectorAll("[data-tab]")) tab.setAttribute("aria-pressed", tab.dataset.tab === listTab);
    let rows = "";
    if (listTab === "activity") {
      rows = view.activity.map((a) =>
        row("", [when(a.at), `<b>${escape(a.company)}</b><small>${escape(a.what)}${a.reason ? " · " + escape(a.reason) : ""}</small>`, escape(a.who)])).join("");
    } else if (listTab === "set_aside") {
      rows = view.set_aside.map((t) => row(t.id, [names(t), `${escape(t.kind)}<small>${escape(t.step)}</small>`, when(t.since)])).join("");
    } else {
      const flights = view.flights;
      rows = (flights.error ? row("", [escape(flights.error)]) : "") + [...flights.departed].reverse().map((f) =>
        row("", [`<b>JT-${String(f.number).padStart(3, "0")}</b><small>departed with ${f.passengers.length}</small>`,
          escape(f.passengers.map((p) => p.company).join(", ")), when(f.sealed_at)])).join("")
        + flights.waiting.map((p) => row(p.pod, [names(p), "at the gate", when(p.submitted_at)])).join("");
    }
    stableMarkup("terminal-list", rows || row("", ['<span class="muted">Nothing to show.</span>']));
    const counts = view.set_aside_counts;
    setText("terminal-list-note", listTab === "set_aside"
      ? Object.entries(counts).map(([name, n]) => `${n} ${name}`).join(" · ") + " · newest 50 of each; all are under History and Search Results" : "");
  }

  function dialog(title, body) {
    $("pod-body").innerHTML = `<h2 id="pod-name">${escape(title)}</h2>${body}`;
    if (!$("pod-dialog").open) $("pod-dialog").showModal();
  }
  const pairs = (items) => `<dl>${items.map(([name, value]) => `<dt>${name}</dt><dd>${value}</dd>`).join("")}</dl>`;

  function openWorker(station) {
    const last = station.last;
    dialog(station.role, `<p>${escape(station.duty)}.</p><p class="state">${WORD[station.status]}: ${escape(station.text)}</p>`
      + pairs([["Handled by", escape(station.handler)], ["Current assignment", escape(station.assignment || "None")],
        ["Last recorded", last ? `${escape(last.what)}${last.company ? " · " + escape(last.company) : ""}<br>${when(last.at)} by ${escape(last.who)}` : "Nothing recorded"],
        ["Blocker", escape(station.blocker || "None recorded")]])
      + (demo ? '<p class="meta">DEMO: made-up activity.</p>' : ""));
  }

  async function openTraveler(key) {
    const item = view.floor.find((t) => t.id === key) || view.confirmed.find((t) => t.id === key) || view.set_aside.find((t) => t.id === key)
      || view.flights.waiting.find((p) => p.pod === key) || view.flights.departed.flatMap((f) => f.passengers).find((p) => p.pod === key);
    if (demo) {
      if (item) dialog(item.company, `<p>${escape(item.title)}</p><p class="state">DEMO: ${escape(item.step || item.proof)}</p><p>Made-up job. Nothing was searched, filled or submitted.</p>`);
      return;
    }
    try {
      const job = await api("/api/pipeline/pod/" + encodeURIComponent(key));
      const link = (url) => url ? `<a href="${escape(url)}" target="_blank" rel="noopener noreferrer">${escape(url)}</a>` : "Not recorded";
      const list = (values) => values?.length ? escape(values.join(", ")) : "Not recorded";
      const latest = job.timeline.at(-1);
      dialog(job.company, `<p>${escape(job.title)}</p><p class="state ${escape(job.kind)}">${escape(job.step)}</p>`
        + (job.possible_copies ? `<p class="meta">Possible copy: ${job.possible_copies} other saved job(s) with this employer and title.</p>` : "")
        + pairs([["Stage", `Step ${job.stage} of 8`], ["Official posting", link(job.official_url)], ["Saved listing", link(job.listing_url)],
          ["Latest event", latest ? `${escape(latest.name)}: ${escape(latest.outcome)}<br>${when(latest.at)}` : "No steps recorded"],
          ["Location", escape(job.location || "Not recorded")], ["Found on", list(job.found_on)],
          ["Documents", job.documents.length ? list(job.documents) : job.document_run ? "Saved with this application" : "Not recorded"],
          ["Receipt", job.receipt ? `${escape(job.receipt.proof)}, ${when(job.receipt.submitted_at)}<br>${escape(job.receipt.destination)}` : "None"],
          ["Fit", job.fit ? `${escape(job.fit.fit)} · supported: ${list(job.fit.supported)} · gaps: ${list(job.fit.gaps)}` : "Not recorded"]])
        + (job.blanks.length ? `<h3>Left blank for you</h3><ul>${job.blanks.map((b) => `<li>${escape(b.field)}: ${escape(b.reason)}</li>`).join("")}</ul>` : "")
        + (job.timeline.length ? `<h3>Recorded steps</h3><ol class="timeline">${job.timeline.map((e) => `<li><b>${e.stage}. ${escape(e.name)}</b> ${escape(e.outcome)} (${escape(e.actor)}) ${when(e.at)}${e.reason ? `<small>${escape(e.reason)}</small>` : ""}</li>`).join("")}</ol>` : ""));
    } catch (error) { setText("terminal-error", error.message); }
  }

  function reset() {
    shown = view = queued = null;
    busy = false;
    build();
  }

  async function load() {
    clearTimeout(timer);
    if (stopped || !token || demo) return;
    if (!document.hidden && !$("home").hidden) {
      try {
        const next = await api("/api/terminal");
        if (demo) return;
        if (!view || JSON.stringify(next) !== JSON.stringify(view)) {
          await apply(next);
          $("home").toggleAttribute("data-board", !next.legacy_preparation);
        }
        setText("terminal-error", next.flights.error);
        loadSaved();
      } catch (error) { setText("terminal-error", error.message); }
    }
    timer = setTimeout(load, 3000);
  }

  // ---- DEMO: made-up jobs, run through the same drawing code. Nothing is sent to the engine.
  const DEMO_NAMES = ["Harrowgate Grid", "Velloway Health", "Dunlin & Ash", "Sorrel Point Bank", "Fennimore Labs", "Brindle Rail", "Copperfen Energy",
    "Juniper Vale", "Larkspur Media", "Ashgrove Credit", "Kestrel Foods", "Pellmarsh Studios", "Wexford Robotics", "Mossgate Labs", "Osprey Quill"];
  const DEMO_ROLES = ["Data Engineer", "Analytics Engineer", "Data Analyst"];

  function demoState() {
    const stamp = () => new Date().toISOString();
    const make = (n) => ({id: "demo-" + n, pod: "demo-" + n, job_ids: ["demo-" + n], company: DEMO_NAMES[n % DEMO_NAMES.length], title: DEMO_ROLES[n % 3], since: stamp(), kind: "belt"});
    return {made: 0, make, stamp, floor: [], waiting: [], departed: [], log: []};
  }
  function demoView(d) {
    const steps = ["Found by the search", "Checking posting and duplicates", "Preparing documents", "Filling the form", "Ready for you to review and submit", "Recording the confirmation"];
    const floor = d.floor.map((t) => ({...t, step: steps[t.desk - 1], done: t.desk}));
    const confirmed = [...d.waiting, ...d.departed.flatMap((f) => f.passengers)].reverse()
      .map((p) => ({...p, desk: 6, step: "Confirmed", since: p.submitted_at, done: 7}));
    const stations = ROLES.map((role, i) => {
      const here = floor.filter((t) => t.desk === i + 1), status = here.length ? (i === 4 ? "you" : "working") : "idle";
      return {number: i + 1, role, duty: "DEMO station", status, text: here.length ? "DEMO: " + here[0].company : "Idle", handler: "DEMO",
        assignment: here.length ? here[0].company : "", last: null, blocker: "", waiting: here.length, unchecked: 0};
    });
    return {stations, floor, confirmed, steps: 7, activity: d.log.slice(-30).reverse(), set_aside: [], set_aside_counts: {}, backlog: {new: 0, older: 0},
      flights: {error: "", size: FLIGHT, number: d.departed.length + 1, waiting: [...d.waiting], departed: [...d.departed]},
      metrics: {searched: true, discovered: d.made, qualified: d.made, ready: floor.filter((t) => t.desk === 5).length,
        confirmed_today: d.waiting.length + d.departed.length * FLIGHT, confirmed_total: d.waiting.length + d.departed.length * FLIGHT, discovered_total: d.made}};
  }
  const demoLog = (d, job, what) => d.log.push({at: d.stamp(), who: "demo", company: job.company, what: "DEMO: " + what, reason: ""});
  function demoConfirm(d, job) {
    d.floor = d.floor.filter((t) => t.id !== job.id);
    d.waiting.push({...job, proof: "Confirmed", submitted_at: d.stamp()});
    demoLog(d, job, "confirmed");
    if (d.waiting.length === FLIGHT) d.departed.push({number: d.departed.length + 1, sealed_at: d.stamp(), passengers: d.waiting.splice(0, FLIGHT)});
  }

  function demoStart(waiting = 7) {
    clearTimeout(timer);
    demo = demoState();
    for (let n = 0; n < waiting; n++) demoConfirm(demo, demo.make(demo.made++));
    reset();
    scene.stamp.textContent = "DEMO · MADE-UP JOBS · NOTHING IS SEARCHED OR SUBMITTED";
    $("terminal-card").dataset.demo = "";
    $("terminal-demo").hidden = true;
    for (const id of ["terminal-walk", "terminal-fill", "terminal-live"]) $(id).hidden = false;
    apply(demoView(demo));
  }
  // One made-up traveler through all six desks and onto a bench.
  async function demoWalk(pause = 2600) {
    const d = demo, job = d.make(d.made++);
    d.floor.push({...job, desk: 1});
    for (let desk = 1; desk <= 6; desk++) {
      if (demo !== d) return;
      d.floor.find((t) => t.id === job.id).desk = desk;
      demoLog(d, job, "at desk " + desk);
      await apply(demoView(d));
      await wait(pause);
    }
    if (demo !== d) return;
    demoConfirm(d, job);
    await apply(demoView(d));
  }
  async function demoFill() {
    const d = demo;
    $("terminal-fill").disabled = true;
    const target = d.departed.length + 1;
    while (demo === d && d.departed.length < target) {
      const job = d.make(d.made++);
      d.floor.push({...job, desk: 6});
      await apply(demoView(d));
      await wait(1100);
      if (demo !== d) return;
      demoConfirm(d, job);
      await apply(demoView(d));
      if (d.departed.length < target) await wait(2600);
    }
    while (demo === d && busy) await wait(200);
    $("terminal-fill").disabled = false;
  }
  function demoStop() {
    demo = null;
    delete $("terminal-card").dataset.demo;
    $("terminal-demo").hidden = false;
    $("terminal-fill").disabled = false;
    for (const id of ["terminal-walk", "terminal-fill", "terminal-live"]) $(id).hidden = true;
    reset();
    load();
  }

  // A window of about half a screen or less gets the narrow layout: flight bar, job cards, bottom navigation.
  const narrow = matchMedia("(max-width:1000px)");
  function layout() {
    document.documentElement.dataset.view = narrow.matches ? "narrow" : "desktop";
    const route = location.hash.slice(1) || "home";
    const page = ["history", "applications-all"].includes(route) ? "applications" : route === "history-searches" ? "search-results" : route;
    for (const link of document.querySelectorAll("#bottom-nav a")) {
      if (link.hash === "#" + page) link.setAttribute("aria-current", "page"); else link.removeAttribute("aria-current");
    }
  }
  // Beside the airport the panel is always open; stacked under it, it starts closed.
  function panel() {
    // Half-screen keeps it closed unless a question is waiting.
    $("review-panel").open = !narrow.matches || Boolean($("review-inbox").querySelector(".ib-card"));
    $("review-panel").querySelector("summary").tabIndex = narrow.matches ? 0 : -1;
  }
  narrow.addEventListener("change", panel);
  setInterval(() => { if (!$("home").hidden && !document.hidden) lists(); }, 60000);
  $("terminal-expand").addEventListener("click", () => {
    const open = $("terminal-card").toggleAttribute("data-open");
    $("terminal-expand").setAttribute("aria-pressed", String(open));
    setText("terminal-expand", open ? "Shrink" : "Expand");
  });
  const menu = (open) => {
    document.querySelector(".sidebar").toggleAttribute("data-open", open);
    $("nav-menu").setAttribute("aria-expanded", String(open));
  };
  $("nav-menu").addEventListener("click", () => menu(!document.querySelector(".sidebar").hasAttribute("data-open")));
  window.addEventListener("hashchange", () => menu(false));
  // Add job lives with the search tools; this opens it with the address box ready.
  $("add-job-shortcut").addEventListener("click", () => {
    location.hash = "search-results";
    setTimeout(() => $("posting-url").focus(), 50);
  });
  panel();
  narrow.addEventListener("change", layout);
  window.addEventListener("hashchange", layout);
  layout();

  build();
  $("terminal-demo").addEventListener("click", () => demoStart());
  $("terminal-walk").addEventListener("click", () => demoWalk());
  $("terminal-fill").addEventListener("click", demoFill);
  $("terminal-live").addEventListener("click", demoStop);
  $("terminal-find").addEventListener("input", lists);
  document.addEventListener("click", (event) => {
    const tab = event.target.closest("button[data-tab]");
    if (tab) { listTab = tab.dataset.tab; lists(); }
    const chip = event.target.closest("button[data-stage]");
    if (chip) { stage = chip.dataset.stage; lists(); $("terminal-chips").querySelector(`[data-stage="${stage}"]`)?.focus({preventScroll: true}); }
    const line = event.target.closest("tr[data-job], button[data-job]");
    if (line) openTraveler(line.dataset.job);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && event.target.matches?.("tr[data-job]")) openTraveler(event.target.dataset.job);
  });
  window.terminalDemo = {start: demoStart, walk: demoWalk, fill: demoFill, stop: demoStop, busy: () => busy};
  window.addEventListener("hashchange", load);
  window.addEventListener("dashboard-data-changed", () => { clearTimeout(timer); timer = setTimeout(load, 200); });
  document.addEventListener("visibilitychange", load);
  load();
})();
