/* Meetup Point Finder - front-end */

const STORE_KEY = "meetup-finder-v1";
const MODE_LABEL = { walk: "Walking", cycle: "Cycling", drive: "Driving" };
const POSTAL_ONLY = /^\d{6}$/;

const state = {
  chips: [],
  mode: "walk",
  report: null,
  busy: false,
  editable: true,
};

const $ = (id) => document.getElementById(id);
const ui = {
  addForm: $("add-form"),
  input: $("place-input"),
  chips: $("chips"),
  chipsEmpty: $("chips-empty"),
  preview: $("preview"),
  previewCoords: $("preview-coords"),
  previewNote: $("preview-note"),
  find: $("find"),
  findLabel: document.querySelector("#find .primary-label"),
  clearAll: $("clear-all"),
  error: $("error"),
  result: $("result"),
  mapEl: $("map"),
  mapEmpty: $("map-empty"),
  pill: $("account-pill"),
  setupOpen: $("setup-open"),
  setupDialog: $("setup-dialog"),
  setupForm: $("setup-form"),
  setupError: $("setup-error"),
  setupManaged: $("setup-managed"),
  setupSave: document.querySelector("#setup-form .primary.small"),
  tokenInput: $("token-input"),
  emailInput: $("email-input"),
  passwordInput: $("password-input"),
  setupCancel: $("setup-cancel"),
};

let map = null;
let mapLayer = null;

/* ------------------------------------------------------------------ helpers */

function el(tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key === "html") node.innerHTML = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  for (const child of [].concat(children)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function icon(paths, className) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", "15");
  svg.setAttribute("height", "15");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "2");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  if (className) svg.setAttribute("class", className);
  for (const d of paths) {
    const path = document.createElementNS(ns, "path");
    path.setAttribute("d", d);
    svg.append(path);
  }
  return svg;
}

function splitIntoQueries(text) {
  const out = [];
  for (const rawLine of String(text).split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line) continue;
    const parts = line.split(",").map((part) => part.trim()).filter(Boolean);
    if (parts.length > 1 && parts.every((part) => POSTAL_ONLY.test(part))) {
      out.push(...parts);
    } else {
      out.push(line.replace(/^[,\s]+|[,\s]+$/g, ""));
    }
  }
  return out.filter(Boolean);
}

function showError(message) {
  ui.error.textContent = message;
  ui.error.hidden = !message;
}

function setBusy(busy, label) {
  state.busy = busy;
  ui.find.disabled = busy;
  ui.find.classList.toggle("is-loading", busy);
  if (label) ui.findLabel.textContent = label;
  else ui.findLabel.textContent = "Find the spot";
}

async function api(path, body) {
  let response;
  try {
    response = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
  } catch (networkError) {
    throw new Error("Could not reach the app. Is its window still open?");
  }
  let data = {};
  try {
    data = await response.json();
  } catch (parseError) {
    data = {};
  }
  if (!response.ok) {
    throw new Error(data.error || `Something went wrong (HTTP ${response.status}).`);
  }
  return data;
}

/* --------------------------------------------------------------------- chips */

function save() {
  try {
    localStorage.setItem(
      STORE_KEY,
      JSON.stringify({ chips: state.chips, mode: state.mode })
    );
  } catch (ignored) {
    /* storage is a convenience only */
  }
}

function load() {
  try {
    const raw = localStorage.getItem(STORE_KEY);
    if (!raw) return;
    const data = JSON.parse(raw);
    if (Array.isArray(data.chips)) {
      state.chips = data.chips
        .filter((chip) => chip && typeof chip.query === "string")
        .map((chip) => ({ id: chip.id || nextId(), query: chip.query, pin: chip.pin || null }));
    }
    if (["walk", "cycle", "drive"].includes(data.mode)) state.mode = data.mode;
  } catch (ignored) {
    /* start fresh */
  }
}

let idCounter = 0;
function nextId() {
  idCounter += 1;
  return `c${Date.now().toString(36)}${idCounter}`;
}

function addQueries(text) {
  const queries = splitIntoQueries(text);
  if (!queries.length) return;
  const existing = new Set(state.chips.map((chip) => chip.query.toLowerCase().replace(/\s+/g, "")));
  let added = 0;
  for (const query of queries) {
    const key = query.toLowerCase().replace(/\s+/g, "");
    if (existing.has(key)) continue;
    existing.add(key);
    state.chips.push({ id: nextId(), query, pin: null });
    added += 1;
  }
  if (!added) showError("Those places are already in the list.");
  else showError("");
  renderChips();
  save();
  scheduleCenterPreview();
}

function renderChips() {
  ui.chips.replaceChildren(
    ...state.chips.map((chip, index) => {
      const detail =
        chip.pin && chip.pin.address
          ? chip.pin.address
          : chip.missing
            ? "Not found - check the spelling"
            : chip.ambiguous
              ? "Several matches - choose one below"
              : "Not looked up yet";
      return el("li", { class: "chip" }, [
        el("span", { class: "chip-index", text: String(index + 1) }),
        el("div", { class: "chip-body" }, [
          el("div", { class: "chip-query", text: chip.query }),
          el("div", {
            class: `chip-sub${chip.missing || chip.ambiguous ? " is-unknown" : ""}`,
            text: detail,
          }),
        ]),
        el("button", {
          class: "chip-remove",
          type: "button",
          title: "Remove",
          "aria-label": `Remove ${chip.query}`,
          text: "×",
          onclick: () => {
            state.chips = state.chips.filter((item) => item.id !== chip.id);
            renderChips();
            save();
            if (state.report) renderStale();
            scheduleCenterPreview();
          },
        }),
      ]);
    })
  );
  ui.chipsEmpty.hidden = state.chips.length > 0;
  if (ui.clearAll) ui.clearAll.hidden = state.chips.length === 0;
}

function renderStale() {
  state.report = null;
  ui.result.replaceChildren(
    el("div", { class: "result-empty" }, [
      el("h2", { text: "The list changed" }),
      el("p", {
        class: "muted",
        text: "Press “Find the spot” to recalculate with the updated group.",
      }),
    ])
  );
}

/* ------------------------------------------------------------------ find flow */

async function findSpot() {
  if (state.busy) return;
  if (state.chips.length < 2) {
    showError("Add at least two places so there is something to meet in between.");
    return;
  }
  showError("");
  setBusy(true, "Finding places…");

  try {
    const needsLookup = state.chips.filter((chip) => !chip.pin).map((chip) => chip.query);
    if (needsLookup.length) {
      const data = await api("/api/resolve", { queries: needsLookup });
      for (const result of data.results) {
        const chips = state.chips.filter(
          (chip) => chip.query === result.query && !chip.pin
        );
        const target = chips[0];
        if (!target) continue;
        target.ambiguous = false;
        target.missing = false;
        target.candidates = result.candidates;
        if (!result.candidates.length) {
          target.missing = true;
        } else if (result.candidates.length === 1) {
          target.pin = result.candidates[0];
        } else {
          target.ambiguous = true;
        }
      }
      renderChips();
    }

    const missing = state.chips.filter((chip) => chip.missing);
    if (missing.length) {
      showError(`OneMap could not find: ${missing.map((chip) => chip.query).join(", ")}.`);
      setBusy(false);
      return;
    }

    const open = state.chips.filter((chip) => !chip.pin);
    if (open.length) {
      renderPicker(open);
      setBusy(false);
      return;
    }

    await compute();
  } catch (error) {
    showError(error.message);
    setBusy(false);
  }
}

function renderPicker(openChips) {
  const groups = openChips.map((chip) =>
    el("div", { class: "picker-group" }, [
      el("h3", {}, [chip.query, el("span", { text: ` - ${chip.candidates.length} matches` })]),
      el(
        "div",
        { class: "picker" },
        chip.candidates.map((candidate) =>
          el(
            "button",
            {
              class: "choice",
              type: "button",
              onclick: () => {
                chip.pin = candidate;
                chip.ambiguous = false;
                renderChips();
                save();
                const stillOpen = state.chips.filter((item) => !item.pin);
                if (stillOpen.length) renderPicker(stillOpen);
                else findSpot();
              },
            },
            [
              el("strong", { text: candidate.name || candidate.address }),
              el("span", {
                text: candidate.name
                  ? candidate.address
                  : `${candidate.lat.toFixed(5)}, ${candidate.lng.toFixed(5)}`,
              }),
            ]
          )
        )
      ),
    ])
  );

  ui.result.replaceChildren(
    el("div", { class: "hero" }, [
      el("span", { class: "eyebrow", text: "Which one did you mean?" }),
      el("h2", { text: "Pick the right place" }),
      el("p", {
        class: "muted",
        text: "Some searches matched more than one place. Choose one for each, and we will finish the calculation.",
      }),
      el("div", { class: "picker" }, groups),
    ])
  );
  ui.result.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

async function compute() {
  setBusy(true, "Measuring routes…");
  try {
    const report = await api("/api/meetup", {
      pins: state.chips.map((chip) => ({ query: chip.query, ...chip.pin })),
      mode: state.mode,
    });
    state.report = report;
    renderReport(report);
    drawMap(report);
  } catch (error) {
    showError(error.message);
  } finally {
    setBusy(false);
  }
}

/* -------------------------------------------------------------------- result */

function legDistance(leg) {
  return leg.distance_m ?? leg.straight_line_m ?? 0;
}

function formatKm(metres) {
  if (metres === null || metres === undefined) return "-";
  if (metres < 1000) return `${Math.round(metres)} m`;
  return `${(metres / 1000).toFixed(1)} km`;
}

function formatMinutes(seconds) {
  if (seconds === null || seconds === undefined) return "-";
  return `${Math.max(1, Math.round(seconds / 60))} min`;
}

function copyText(report) {
  const place = report.meeting_place;
  const title = place
    ? `${place.name && place.name !== place.address ? `${place.name}, ` : ""}${place.address}`
    : `Coordinates ${report.meeting.lat.toFixed(5)}, ${report.meeting.lng.toFixed(5)}`;
  const lines = [`Meetup spot: ${title}`, `Map: ${report.links.onemap}`];
  const legs = report.legs;
  if (legs.length) {
    lines.push(`${MODE_LABEL[report.route_type] || "Travel"} times:`);
    legs.forEach((leg, index) => {
      lines.push(
        `  ${index + 1}. ${leg.query} - ${formatKm(leg.distance_m)} (${formatMinutes(leg.time_s)})`
      );
    });
  }
  return lines.join("\n");
}

function renderReport(report) {
  const place = report.meeting_place;
  const meeting = report.meeting;
  const maxDistance = Math.max(...report.legs.map(legDistance), 1);
  const longest = report.summary && report.summary.longest ? report.summary.longest.query : null;

  const meta = [
    el("span", { class: "meta-item" }, [
      el("code", { text: `${meeting.lat.toFixed(5)}, ${meeting.lng.toFixed(5)}` }),
    ]),
  ];
  if (place && report.distance_from_median_m !== null) {
    meta.push(
      el("span", {
        class: "meta-item",
        text:
          report.distance_from_median_m < 5
            ? "at the exact centre"
            : `${Math.round(report.distance_from_median_m)} m from the exact centre`,
      })
    );
  }
  if (!place) {
    meta.push(el("span", { class: "meta-item", text: "No address nearby - exact midpoint" }));
  }

  const copyButton = el(
    "button",
    {
      type: "button",
      onclick: async (event) => {
        const button = event.currentTarget;
        try {
          await navigator.clipboard.writeText(copyText(report));
          button.classList.add("copied");
          button.lastChild.textContent = "Copied";
          setTimeout(() => {
            button.classList.remove("copied");
            button.lastChild.textContent = "Copy for the group";
          }, 2000);
        } catch (error) {
          showError("Could not copy. Select the text and copy it manually.");
        }
      },
    },
    [icon(["M9 5h9a2 2 0 0 1 2 2v9", "M5 9h9a2 2 0 0 1 2 2v9H7a2 2 0 0 1-2-2V9Z"]), "Copy for the group"]
  );

  const legs = el(
    "ul",
    { class: "legs" },
    report.legs.map((leg, index) => {
      const distance = legDistance(leg);
      const width = Math.max(6, Math.round((distance / maxDistance) * 100));
      return el("li", { class: `leg${leg.query === longest ? " is-longest" : ""}` }, [
        el("span", { class: "leg-index", text: String(index + 1) }),
        el("div", { class: "leg-main" }, [
          el("div", { class: "leg-name", text: leg.query }),
          el("span", {
            class: "leg-place",
            text: leg.distance_m === null ? "route unavailable - straight line" : "",
          }),
          el("div", { class: "bar" }, [el("i", { style: `width:${width}%` })]),
        ]),
        el("div", { class: "leg-value" }, [
          el("span", { class: "leg-distance", text: formatKm(distance) }),
          el("span", { class: "leg-time", text: formatMinutes(leg.time_s) }),
        ]),
      ]);
    })
  );

  const summaryBits = [];
  if (report.summary && report.summary.longest) {
    summaryBits.push(
      el("span", {}, [
        "Longest trip: ",
        el("strong", {
          text: `${formatKm(report.summary.longest.distance_m)} (${formatMinutes(
            report.summary.longest.time_s
          )})`,
        }),
        ` for ${report.summary.longest.query}`,
      ])
    );
  }
  if (report.summary && report.summary.average_m !== null) {
    summaryBits.push(
      el("span", {}, ["Average: ", el("strong", { text: formatKm(report.summary.average_m) })])
    );
  }

  const children = [
    el("span", {
      class: "eyebrow",
      text: report.legs.length === 1 ? "Meeting point" : "Meeting point for the group",
    }),
    el("h2", { text: place && place.name ? place.name : "The midpoint" }),
    el("p", {
      class: "hero-address",
      text: place ? place.address : "No address close by, so use these coordinates.",
    }),
    el("div", { class: "meta" }, meta),
    el("div", { class: "actions" }, [
      el("a", { href: report.links.onemap, target: "_blank", rel: "noreferrer" }, [
        icon(["M12 21s-6.5-5.5-6.5-11a6.5 6.5 0 1 1 13 0c0 5.5-6.5 11-6.5 11Z"]),
        "OneMap",
      ]),
      el("a", { href: report.links.google_maps, target: "_blank", rel: "noreferrer" }, [
        icon(["M12 21s-6.5-5.5-6.5-11a6.5 6.5 0 1 1 13 0c0 5.5-6.5 11-6.5 11Z"]),
        "Google Maps",
      ]),
      copyButton,
    ]),
    el("div", { class: "section-title" }, [
      el("h3", {
        text: `${MODE_LABEL[report.route_type] || "Travel"} route to the spot`,
      }),
      el("span", { class: "muted", text: `${report.legs.length} people` }),
    ]),
    legs,
  ];

  if (summaryBits.length) children.push(el("div", { class: "summary" }, summaryBits));
  if (report.summary && report.summary.routed_count < report.legs.length) {
    children.push(
      el("p", {
        class: "note",
        text: "Some routes were unavailable, so straight-line distances are shown for those.",
      })
    );
  }

  ui.result.replaceChildren(el("div", { class: "hero" }, children));
}

/* ----------------------------------------------------------------------- map */

function initMap() {
  if (map || typeof L === "undefined") return;
  map = L.map(ui.mapEl, { scrollWheelZoom: false, zoomControl: true }).setView(
    [1.3521, 103.8198],
    12
  );
  L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  }).addTo(map);
  mapLayer = L.layerGroup().addTo(map);
}

function pinIcon(text, className) {
  const size = className === "pin-meet" ? [40, 40] : [26, 26];
  return L.divIcon({
    className: "",
    html: `<div class="${className}">${text}</div>`,
    iconSize: size,
    iconAnchor: className === "pin-meet" ? [20, 38] : [13, 13],
  });
}

function drawMap(report) {
  const label =
    report.meeting_place && report.meeting_place.name ? report.meeting_place.name : "Meeting point";
  drawMapData(report.locations, [report.meeting.lat, report.meeting.lng], label);
}

function drawMapData(locations, meeting, label, options = {}) {
  initMap();
  if (!map || !mapLayer) return;
  mapLayer.clearLayers();
  ui.mapEmpty.hidden = true;

  const accent =
    getComputedStyle(document.documentElement).getPropertyValue("--accent").trim() || "#4f46e5";
  const bounds = [];

  locations.forEach((location, index) => {
    const point = [location.lat, location.lng];
    bounds.push(point);
    if (options.lines !== false) {
      L.polyline([point, meeting], {
        color: accent,
        weight: 2,
        opacity: 0.55,
        dashArray: "4 7",
      }).addTo(mapLayer);
    }
    L.marker(point, { icon: pinIcon(String(index + 1), "pin-person"), title: location.query })
      .addTo(mapLayer)
      .bindPopup(
        `<strong>${index + 1}. ${escapeHtml(location.query)}</strong><br>${escapeHtml(
          location.address || ""
        )}`
      );
  });

  L.marker(meeting, { icon: pinIcon("★", "pin-meet"), zIndexOffset: 1000 })
    .addTo(mapLayer)
    .bindPopup(`<strong>${escapeHtml(label)}</strong>`);

  bounds.push(meeting);
  if (bounds.length > 1) {
    map.fitBounds(bounds, { padding: [38, 38], maxZoom: 15 });
  } else {
    map.setView(meeting, 15);
  }
  setTimeout(() => map.invalidateSize(), 60);
}

/* ------------------------------------------------------------ centre preview */

let previewTimer = null;
let previewSeq = 0;

function scheduleCenterPreview() {
  clearTimeout(previewTimer);
  if (!state.chips.length) {
    previewSeq += 1;
    ui.preview.hidden = true;
    return;
  }
  previewTimer = setTimeout(() => {
    runCenterPreview(state.chips.map((chip) => chip.query));
  }, 300);
}

async function runCenterPreview(queries) {
  const seq = ++previewSeq;
  ui.preview.hidden = false;
  ui.preview.classList.add("is-busy");

  let data = {};
  try {
    const response = await fetch("/api/center", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ postcodes: queries }),
    });
    data = await response.json().catch(() => ({}));
    if (seq !== previewSeq) return;
    if (!response.ok) {
      ui.previewCoords.textContent = "-";
      ui.previewNote.textContent = "could not check";
      return;
    }
    applyPreviewPins(data);
    if (data.center) {
      ui.previewCoords.textContent = `${data.center.lat.toFixed(5)}, ${data.center.lng.toFixed(5)}`;
      ui.previewNote.textContent = `${data.count} place${data.count === 1 ? "" : "s"}`;
      drawMapData(
        data.points.map((point) => ({
          query: point.input,
          address: point.address,
          lat: point.lat,
          lng: point.lng,
        })),
        [data.center.lat, data.center.lng],
        "Centre so far",
        { lines: false }
      );
    } else {
      ui.previewCoords.textContent = "not found yet";
      ui.previewNote.textContent = "";
    }
  } catch (error) {
    if (seq === previewSeq) {
      ui.previewCoords.textContent = "-";
      ui.previewNote.textContent = "offline";
    }
  } finally {
    if (seq === previewSeq) ui.preview.classList.remove("is-busy");
  }
}

function applyPreviewPins(data) {
  const ambiguous = new Set(data.ambiguous || []);
  let changed = false;

  for (const point of data.points || []) {
    const chip = state.chips.find((item) => item.query === point.input);
    if (!chip) continue;
    if (ambiguous.has(point.input)) {
      if (!chip.ambiguous) {
        chip.ambiguous = true;
        changed = true;
      }
      continue;
    }
    if (!chip.pin) {
      chip.pin = {
        name: point.name,
        address: point.address,
        postal: point.postal,
        lat: point.lat,
        lng: point.lng,
      };
      chip.missing = false;
      chip.ambiguous = false;
      changed = true;
    }
  }

  for (const query of data.not_found || []) {
    const chip = state.chips.find((item) => item.query === query);
    if (chip && !chip.pin) {
      chip.missing = true;
      chip.ambiguous = false;
      changed = true;
    }
  }

  if (changed) {
    renderChips();
    save();
  }
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  })[char]);
}

/* ------------------------------------------------------------ status / setup */

async function refreshStatus() {
  try {
    const response = await fetch("/api/status");
    const data = await response.json();
    if (!data.configured) {
      ui.pill.hidden = false;
      ui.pill.className = "pill is-bad";
      ui.pill.textContent = "OneMap not connected";
      openSetup();
      return;
    }
    ui.pill.hidden = false;
    state.editable = data.editable !== false;
    const seconds = data.expires_in_seconds;
    if (seconds !== null && seconds < 86400) {
      ui.pill.className = "pill is-warn";
      ui.pill.textContent =
        seconds <= 0 ? "Token expired" : `Token expires in ${Math.max(1, Math.round(seconds / 3600))} h`;
    } else {
      ui.pill.className = "pill";
      ui.pill.textContent = "OneMap connected";
    }
  } catch (error) {
    ui.pill.hidden = false;
    ui.pill.className = "pill is-bad";
    ui.pill.textContent = "App not reachable";
  }
}

function openSetup() {
  ui.setupError.hidden = true;
  const managed = state.editable === false;
  if (ui.setupManaged) ui.setupManaged.hidden = !managed;
  if (ui.setupSave) ui.setupSave.hidden = managed;
  ui.setupForm.querySelectorAll(".tabs, .tab-panel").forEach((node) => {
    node.hidden = managed;
  });
  if (typeof ui.setupDialog.showModal === "function") ui.setupDialog.showModal();
  else ui.setupDialog.setAttribute("open", "");
}

function activeTab() {
  const tab = ui.setupForm.querySelector(".tab.is-active");
  return tab ? tab.dataset.tab : "token";
}

function switchTab(name) {
  ui.setupForm.querySelectorAll(".tab").forEach((tab) => {
    tab.classList.toggle("is-active", tab.dataset.tab === name);
  });
  ui.setupForm.querySelectorAll(".tab-panel").forEach((panel) => {
    panel.hidden = panel.dataset.panel !== name;
  });
}

/* ------------------------------------------------------------------- wiring */

ui.addForm.addEventListener("submit", (event) => {
  event.preventDefault();
  addQueries(ui.input.value);
  ui.input.value = "";
  ui.input.focus();
});

ui.input.addEventListener("paste", (event) => {
  const text = (event.clipboardData || window.clipboardData).getData("text");
  if (/[,\n]/.test(text)) {
    event.preventDefault();
    addQueries(text);
    ui.input.value = "";
  }
});

document.querySelectorAll(".segmented button").forEach((button) => {
  button.addEventListener("click", () => {
    state.mode = button.dataset.mode;
    document
      .querySelectorAll(".segmented button")
      .forEach((other) => other.classList.toggle("is-active", other === button));
    save();
    if (state.report && state.chips.every((chip) => chip.pin)) compute();
  });
});

ui.find.addEventListener("click", findSpot);
ui.clearAll.addEventListener("click", () => {
  state.chips = [];
  state.report = null;
  previewSeq += 1;
  clearTimeout(previewTimer);
  ui.preview.hidden = true;
  renderChips();
  save();
  showError("");
  ui.result.replaceChildren(
    el("div", { class: "result-empty" }, [
      el("h2", { text: "Where should we meet?" }),
      el("p", {
        class: "muted",
        text: "Add each friend's postal code or address, then press “Find the spot”.",
      }),
    ])
  );
  ui.mapEmpty.hidden = false;
  if (mapLayer) mapLayer.clearLayers();
});
ui.setupOpen.addEventListener("click", openSetup);
ui.setupCancel.addEventListener("click", () => ui.setupDialog.close());

ui.setupForm.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => switchTab(tab.dataset.tab));
});

ui.setupForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  ui.setupError.hidden = true;
  const payload =
    activeTab() === "token"
      ? { token: ui.tokenInput.value.trim() }
      : { email: ui.emailInput.value.trim(), password: ui.passwordInput.value };

  if (activeTab() === "token" && !payload.token) {
    ui.setupError.textContent = "Paste your access token first.";
    ui.setupError.hidden = false;
    return;
  }
  if (activeTab() === "login" && (!payload.email || !payload.password)) {
    ui.setupError.textContent = "Enter both your email and password.";
    ui.setupError.hidden = false;
    return;
  }

  try {
    await api("/api/setup", payload);
    ui.tokenInput.value = "";
    ui.passwordInput.value = "";
    ui.setupDialog.close();
    refreshStatus();
  } catch (error) {
    ui.setupError.textContent = error.message;
    ui.setupError.hidden = false;
  }
});

/* --------------------------------------------------------------------- start */

load();
renderChips();
initMap();
if (state.chips.length) scheduleCenterPreview();
document
  .querySelectorAll(".segmented button")
  .forEach((button) => button.classList.toggle("is-active", button.dataset.mode === state.mode));
refreshStatus();
