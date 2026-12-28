"use strict";
// Shared vector parts for the terminal: one person drawing and one aircraft, recolored in code.
const TerminalArt = (() => {
  const NS = "http://www.w3.org/2000/svg";
  const el = (tag, attrs = {}, parent) => {
    const node = document.createElementNS(NS, tag);
    for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
    parent?.append(node);
    return node;
  };
  const INK = "#232a3d";
  const SKIN = ["#f4c7a1", "#e0a878", "#b97c52", "#8a5a3b", "#f8d5b8"];
  const HAIR = ["#2b2118", "#5a3a22", "#8b5a2b", "#c99b4a", "#3a3f4b", "#7a2e1d"];
  const SHIRT = ["#3b82c4", "#4f9a6b", "#8566b8", "#c4643b", "#3f7f8c", "#a8486a", "#5d6fa8", "#9a7b2f"];
  const PANTS = ["#2f3a55", "#4a4038", "#3d4a47", "#55536b"];
  const hash = (text) => [...String(text)].reduce((h, c) => Math.imul(h ^ c.charCodeAt(0), 16777619) >>> 0, 2166136261);
  const look = (id) => {
    const h = hash(id), pick = (list, shift) => list[(h >>> shift) % list.length];
    return {skin: pick(SKIN, 0), hair: pick(HAIR, 4), shirt: pick(SHIRT, 9), pants: pick(PANTS, 14), style: (h >>> 18) % 3, briefcase: true};
  };

  // Origin is between the feet; about 84 units tall.
  function person(options) {
    const {skin, hair, shirt, pants, style, briefcase, cap} = options;
    const root = el("g", {class: "person"});
    el("ellipse", {cx: 0, cy: 0, rx: 19, ry: 6, fill: "#1b2335", opacity: ".22"}, root);
    const body = el("g", {class: "body", stroke: INK, "stroke-width": 2, "stroke-linejoin": "round"}, root);
    for (const [side, x] of [["left", -11], ["right", 2]]) {
      const leg = el("g", {class: "leg " + side}, body);
      el("rect", {x, y: -24, width: 9, height: 20, fill: pants}, leg);
      el("rect", {x: x - 2, y: -7, width: 13, height: 7, rx: 3, fill: "#1f2230"}, leg);
    }
    el("rect", {x: -21, y: -48, width: 8, height: 22, rx: 4, fill: shirt}, body);
    el("rect", {x: 13, y: -48, width: 8, height: 22, rx: 4, fill: shirt}, body);
    el("circle", {cx: -17, cy: -25, r: 4, fill: skin}, body);
    el("circle", {cx: 17, cy: -25, r: 4, fill: skin}, body);
    el("rect", {x: -15, y: -51, width: 30, height: 30, rx: 8, fill: shirt}, body);
    el("path", {d: "M-7 -50 L0 -38 L7 -50 Z", fill: "#fff"}, body);
    el("path", {d: "M-2 -46 L2 -46 L3 -30 L0 -26 L-3 -30 Z", fill: INK, stroke: "none"}, body);
    el("circle", {cx: 0, cy: -65, r: 15, fill: skin}, body);
    const top = ["M-15 -66 Q-16 -84 0 -82 Q16 -84 15 -66 Q8 -75 -2 -73 Q-9 -72 -15 -66 Z",
      "M-16 -58 Q-20 -83 0 -82 Q20 -83 16 -58 L12 -70 Q0 -75 -12 -70 Z",
      "M-15 -68 Q-14 -81 -4 -80 Q2 -87 10 -80 Q17 -76 15 -66 Q4 -71 -15 -68 Z"][style];
    el("path", {d: top, fill: hair}, body);
    for (const x of [-7, 4]) el("rect", {x, y: -66, width: 3, height: 5, fill: INK, stroke: "none"}, body);
    el("path", {d: "M-4 -56 Q0 -53 4 -56", fill: "none"}, body);
    if (cap) {
      el("path", {d: "M-15 -73 Q-13 -87 0 -86 Q13 -87 15 -73 Z", fill: shirt}, body);
      el("rect", {x: -17, y: -75, width: 34, height: 5, rx: 2, fill: INK}, body);
      el("circle", {cx: 0, cy: -80, r: 3, fill: "#ffd34d"}, body);
    }
    if (!briefcase) el("rect", {x: 4, y: -43, width: 7, height: 7, rx: 1, fill: "#ffd34d"}, body);
    if (briefcase) {
      const bag = el("g", {class: "case"}, body);
      el("rect", {x: 14, y: -20, width: 19, height: 14, rx: 3, fill: "#8a5a34"}, bag);
      el("path", {d: "M19 -20 v-4 h9 v4", fill: "none"}, bag);
    }
    // Legs for sitting: knees toward the viewer, drawn over the lap.
    const lap = el("g", {class: "lap"}, body);
    for (const x of [-13, 2]) {
      el("rect", {x, y: -15, width: 11, height: 13, rx: 4, fill: pants}, lap);
      el("rect", {x: x - 1, y: -4, width: 13, height: 7, rx: 3, fill: "#1f2230"}, lap);
    }
    return root;
  }

  // Origin is mid fuselage; the nose points down (+y).
  function plane() {
    const g = el("g", {stroke: INK, "stroke-width": 3, "stroke-linejoin": "round"});
    for (const side of [-1, 1]) {
      el("path", {d: `M${side * 30} -62 L${side * 134} -112 L${side * 134} -88 L${side * 30} -4 Z`, fill: "#cfd8e6"}, g);
      el("rect", {x: side * 74 - 12, y: -68, width: 24, height: 46, rx: 11, fill: "#7f8da6"}, g);
      el("path", {d: `M${side * 16} -122 L${side * 62} -158 L${side * 62} -143 L${side * 16} -97 Z`, fill: "#3566b8"}, g);
    }
    el("path", {d: "M-36 -112 Q-30 -160 0 -162 Q30 -160 36 -112 L36 105 Q34 160 0 162 Q-34 160 -36 105 Z", fill: "#f7f9fc"}, g);
    el("path", {d: "M-7 -158 L7 -158 L5 -98 L-5 -98 Z", fill: "#3566b8"}, g);
    el("path", {d: "M-24 128 Q0 112 24 128 L19 142 Q0 132 -19 142 Z", fill: "#4a6d9c"}, g);
    for (let y = -70; y <= 92; y += 18) for (const x of [-25, 18]) el("rect", {x, y, width: 7, height: 9, rx: 3, fill: "#7fc4e8", "stroke-width": 1.5}, g);
    el("rect", {x: -38, y: 20, width: 9, height: 26, rx: 2, fill: "#ffd34d"}, g);
    return g;
  }
  return {el, person, plane, look, INK};
})();
