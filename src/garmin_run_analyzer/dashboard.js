"use strict";

const english = document.documentElement.lang === "en";
const dashboardLocale = english ? "en-GB" : "nl-NL";
const ui = (dutch, englishLabel) => english ? englishLabel : dutch;

const languageSwitch = document.querySelector(".language-switch");
languageSwitch?.addEventListener("change", () => window.location.assign(languageSwitch.value));

for (const button of document.querySelectorAll("button[data-confirm]")) {
  button.form.addEventListener("submit", (event) => {
    if (event.submitter === button && !window.confirm(button.dataset.confirm)) event.preventDefault();
  });
}

for (const form of document.querySelectorAll("[data-workout-builder]")) {
  const definition = JSON.parse(form.dataset.workoutBuilder);
  const fields = form.querySelectorAll("[data-field]");
  for (const field of fields) {
    if (definition[field.dataset.field] != null) field.value = definition[field.dataset.field];
  }
  const steps = form.querySelector("[data-steps]");
  const stepTemplate = form.querySelector("[data-step-template]");
  const repeatTemplate = form.querySelector("[data-repeat-template]");
  const sport = form.querySelector('[data-field="sport_type"]');
  const environment = form.querySelector('[data-field="activity_type"]');
  const sports = JSON.parse(form.dataset.workoutSports);
  const localNotice = form.querySelector("[data-local-workout]");

  function filterOptions(select, supported) {
    for (const option of select.options) {
      option.hidden = Boolean(option.value) && !supported.includes(option.value);
      option.disabled = option.hidden;
      if (option.hidden && option.selected) select.value = "";
    }
  }

  function addStep(container, item = { kind: "run", duration: { type: "time", value: 300 } }) {
    const node = stepTemplate.content.firstElementChild.cloneNode(true);
    const durationType = node.querySelector("[data-duration-type]");
    const durationValue = node.querySelector("[data-duration-value]");
    const targetType = node.querySelector("[data-target-type]");
    const targetLow = node.querySelector("[data-target-low]");
    const targetHigh = node.querySelector("[data-target-high]");
    node.querySelector("[data-step-kind]").value = item.kind;
    node.querySelector("[data-step-intensity]").value = item.intensity ?? "";
    durationType.value = item.duration.type;
    durationValue.value = item.duration.value ?? "";
    targetType.value = item.target?.type ?? "";
    targetLow.value = item.target?.low ?? "";
    targetHigh.value = item.target?.high ?? "";
    function update() {
      durationValue.disabled = durationType.value === "lap_button";
      for (const input of [targetLow, targetHigh]) {
        input.disabled = !targetType.value;
        input.required = Boolean(targetType.value);
        input.placeholder = ["pace", "rowing_pace"].includes(targetType.value) ? "m:ss" : "";
      }
    }
    durationType.addEventListener("change", update);
    targetType.addEventListener("change", update);
    filterOptions(targetType, sports[sport.value].target_types);
    update();
    container.append(node);
  }

  function addRepeat(item = {
    repetitions: 3, skip_last_recovery: true,
    steps: [{kind: "run", duration: {type: "time", value: 240}}, {kind: "recovery", duration: {type: "time", value: 120}}],
  }) {
    const node = repeatTemplate.content.firstElementChild.cloneNode(true);
    const children = node.querySelector("[data-repeat-steps]");
    node.querySelector("[data-count]").value = item.repetitions;
    node.querySelector("[data-skip]").checked = item.skip_last_recovery;
    item.steps.forEach(step => addStep(children, step));
    node.querySelector("[data-add-child]").addEventListener("click", () => addStep(children));
    steps.append(node);
  }

  function serializeStep(node) {
    const field = name => node.querySelector(`[data-${name}]`);
    const kind = field("step-kind").value;
    const type = field("duration-type").value;
    const targetType = field("target-type").value;
    const intensity = field("step-intensity").value;
    const bound = input => /^\d+$/.test(input.value.trim()) ? Number(input.value) : input.value.trim();
    return {
      kind,
      duration: {type, value: type === "lap_button" ? null : Number(field("duration-value").value)},
      target: targetType ? {type: targetType, low: bound(field("target-low")), high: bound(field("target-high"))} : null,
      ...(intensity ? {intensity} : {}),
    };
  }

  for (const item of definition.steps ?? []) {
    if (item.kind === "repeat") addRepeat(item);
    else addStep(steps, item);
  }
  if (!steps.children.length) addStep(steps);
  function updateSport() {
    const capabilities = sports[sport.value];
    filterOptions(environment, capabilities.activity_types);
    environment.disabled = !capabilities.activity_types.length;
    localNotice.hidden = capabilities.structured_garmin_publication;
    for (const target of steps.querySelectorAll("[data-target-type]")) {
      filterOptions(target, capabilities.target_types);
      target.dispatchEvent(new Event("change"));
    }
  }
  updateSport();
  sport.addEventListener("change", updateSport);
  form.querySelector("[data-add-step]").addEventListener("click", () => addStep(steps));
  form.querySelector("[data-add-repeat]").addEventListener("click", () => addRepeat());
  steps.addEventListener("click", event => {
    const button = event.target.closest("button");
    const row = button?.closest(".builder-step, .builder-repeat");
    if (!row) return;
    if (button.hasAttribute("data-remove")) row.remove();
    if (button.hasAttribute("data-up") && row.previousElementSibling) row.previousElementSibling.before(row);
    if (button.hasAttribute("data-down") && row.nextElementSibling) row.before(row.nextElementSibling);
  });
  form.addEventListener("submit", () => {
    const workout = Object.fromEntries([...fields].map(field => [field.dataset.field, field.value]));
    if (!workout.scheduled_date) delete workout.scheduled_date;
    if (!workout.activity_type) delete workout.activity_type;
    workout.steps = [...steps.children].map(node => {
      const children = node.querySelector("[data-repeat-steps]");
      if (!children) return serializeStep(node);
      return {
        kind: "repeat",
        repetitions: Number(node.querySelector("[data-count]").value),
        skip_last_recovery: node.querySelector("[data-skip]").checked,
        steps: [...children.children].map(serializeStep),
      };
    });
    form.elements.workout.value = JSON.stringify(workout);
  });
}

function clockLabel(seconds) {
  const whole = Math.round(seconds);
  const minutes = Math.floor(whole / 60);
  return `${minutes}:${String(whole % 60).padStart(2, "0")}`;
}

function dateTimeFormat(timeZone) {
  return new Intl.DateTimeFormat(dashboardLocale, {
    day: "numeric", month: "short", year: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit", timeZoneName: "short", timeZone,
  });
}

function showTooltip(canvas, message, x = 0) {
  const tooltip = canvas.nextElementSibling;
  tooltip.hidden = message === null;
  if (message === null) return;
  if (tooltip.textContent !== message) tooltip.textContent = message;
  const width = canvas.clientWidth;
  const tooltipWidth = tooltip.offsetWidth;
  const side = x > width / 2 ? x - tooltipWidth - 8 : x + 8;
  tooltip.style.left = `${Math.max(0, Math.min(side, width - tooltipWidth))}px`;
}

const MONTHS_SHORT = english
  ? ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
  : ["jan", "feb", "mrt", "apr", "mei", "jun", "jul", "aug", "sep", "okt", "nov", "dec"];
const WEEKDAYS_SHORT = english ? ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"] : ["zo", "ma", "di", "wo", "do", "vr", "za"];
const DAY_MS = 86400000;

function isoWeek(ms) {
  const thursday = new Date(ms);
  thursday.setUTCDate(thursday.getUTCDate() + 3 - ((thursday.getUTCDay() + 6) % 7));
  return Math.floor((thursday - Date.UTC(thursday.getUTCFullYear(), 0, 1)) / (7 * DAY_MS)) + 1;
}

function monthLabel(ms, withYear) {
  const day = new Date(ms);
  return withYear ? `${MONTHS_SHORT[day.getUTCMonth()]} ${day.getUTCFullYear()}` : MONTHS_SHORT[day.getUTCMonth()];
}

function strideFor(count, capacity, options = [1, 2, 3, 4, 6, 8, 12, 13, 26, 52]) {
  return options.find((stride) => Math.ceil(count / stride) <= capacity) ?? options.at(-1);
}

// Calendar ticks for daily or weekly series: { index, main, sub } with UTC day timestamps.
function dateTicks(days, capacity) {
  if (!days.length) return [];
  const gaps = days.slice(1).map((day, index) => (day - days[index]) / DAY_MS).sort((a, b) => a - b);
  const weekly = gaps.length > 0 && gaps[Math.floor(gaps.length / 2)] >= 6;
  const span = (days.at(-1) - days[0]) / DAY_MS;
  let candidates;
  let showSub = "change";
  if (weekly) {
    candidates = days.map((day, index) => ({ index, day, main: `wk ${isoWeek(day)}`, sub: monthLabel(day) }));
  } else if (span <= 14) {
    candidates = days.map((day, index) => {
      const value = new Date(day);
      return { index, day, main: `${WEEKDAYS_SHORT[value.getUTCDay()]} ${value.getUTCDate()}`, sub: monthLabel(day) };
    });
  } else if (span <= 120) {
    showSub = "always";
    candidates = days.flatMap((day, index) => new Date(day).getUTCDay() === 1
      ? [{ index, day, main: `wk ${isoWeek(day)}`, sub: `${new Date(day).getUTCDate()} ${monthLabel(day)}` }]
      : []);
  } else {
    candidates = days.flatMap((day, index) => {
      const value = new Date(day);
      return value.getUTCDate() === 1 ? [{ index, day, main: monthLabel(day), sub: String(value.getUTCFullYear()) }] : [];
    });
    const stride = strideFor(candidates.length, capacity, [1, 2, 3, 6, 12]);
    return candidates
      .filter((tick) => new Date(tick.day).getUTCMonth() % stride === 0)
      .map((tick, position, kept) => ({
        ...tick,
        sub: position === 0 || new Date(tick.day).getUTCMonth() < stride || kept[position - 1].sub !== tick.sub ? tick.sub : "",
      }));
  }
  const stride = strideFor(candidates.length, capacity);
  const kept = candidates.filter((_, position) => (candidates.length - 1 - position) % stride === 0);
  return kept.map((tick, position) => ({
    ...tick,
    sub: showSub === "always" || position === 0 || kept[position - 1].sub !== tick.sub ? tick.sub : "",
  }));
}

// Draws two-line axis labels, keeping them inside the plot and skipping collisions.
function drawAxisTicks(context, ticks, x, left, right, baseline) {
  context.textAlign = "center";
  let previousEnd = -Infinity;
  for (const tick of ticks) {
    const widths = [tick.main, tick.sub || ""].map((value) => context.measureText(value).width);
    const half = Math.max(...widths) / 2;
    const center = Math.min(Math.max(x(tick.index), left + half), right - half);
    if (center - half < previousEnd + 6) continue;
    previousEnd = center + half;
    context.beginPath();
    context.moveTo(x(tick.index), baseline);
    context.lineTo(x(tick.index), baseline + 4);
    context.stroke();
    context.fillText(tick.main, center, baseline + 16);
    if (tick.sub) context.fillText(tick.sub, center, baseline + 29);
  }
}

function elapsedLabel(seconds, step) {
  if (step < 60) return seconds < 60 ? `${Math.round(seconds)} s` : clockLabel(seconds);
  if (seconds < 3600 && seconds % 60 === 0) return `${seconds / 60} min`;
  if (seconds < 3600) return `${Math.round(seconds / 60)} min`;
  const minutes = Math.round(seconds / 60);
  return `${Math.floor(minutes / 60)}:${String(minutes % 60).padStart(2, "0")} ${ui("u", "h")}`;
}

const chartDialog = document.createElement("dialog");
chartDialog.className = "chart-dialog";
chartDialog.innerHTML = `<button type="button" class="secondary chart-close">${ui("Sluiten", "Close")}</button>`;
let expandedChart = null;
let chartCount = 0;
chartDialog.querySelector(".chart-close").addEventListener("click", () => chartDialog.close());
chartDialog.addEventListener("close", () => {
  if (!expandedChart) return;
  const { node, placeholder, button } = expandedChart;
  expandedChart = null;
  placeholder.replaceWith(node);
  node.classList.remove("chart-expanded");
  button.focus();
});

function addExpandButton(node, heading) {
  if (!heading || typeof chartDialog.showModal !== "function") return;
  chartCount += 1;
  heading.id ||= `chart-title-${chartCount}`;
  const button = document.createElement("button");
  button.type = "button";
  button.className = "secondary chart-expand";
  button.textContent = ui("Vergroten", "Enlarge");
  const title = heading.textContent.replace(/\s+/g, " ").trim();
  button.setAttribute("aria-label", ui(`${title} vergroten`, `Enlarge ${title}`));
  button.addEventListener("click", () => {
    if (!chartDialog.isConnected) document.body.append(chartDialog);
    const placeholder = document.createComment("expanded chart");
    node.before(placeholder);
    chartDialog.append(node);
    node.classList.add("chart-expanded");
    chartDialog.setAttribute("aria-labelledby", heading.id);
    expandedChart = { node, placeholder, button };
    chartDialog.showModal();
  });
  node.append(button);
}

for (const timeline of document.querySelectorAll("[data-timeline]")) {
  const { interval, points, laps, start, timezone, intervals = [] } = JSON.parse(timeline.dataset.timeline);
  const output = timeline.querySelector("output");
  const instructions = output.textContent;
  const tracks = Array.from(timeline.querySelectorAll("canvas"));
  const colors = ["", "#74efbf", "#f4a8ab", "#ffda8f", "#9ebdff", "#dfbaff", "#7edddc", "#ffa889", "#c5e28c", "#f6b6e0"];
  const specs = Object.fromEntries(tracks.map(({dataset}) => [dataset.track, dataset]));
  const isPace = (track) => specs[track].unit.startsWith("/");
  const formatters = Object.fromEntries(tracks.map(({dataset: {track, decimals}}) => [
    track, new Intl.NumberFormat(dashboardLocale, {maximumFractionDigits: Number(decimals)}),
  ]));
  const reading = (track, value) => isPace(track) ? clockLabel(value) : formatters[track].format(value);
  const timestamp = dateTimeFormat(timezone);
  const origin = Date.parse(start);
  const end = points.at(-1)[0] + interval;
  const margin = { left: 50, right: 12, top: 10, bottom: 23 };
  let selected = null;

  function label(track, value) {
    if (value === null) return ui("niet beschikbaar", "not available");
    return `${reading(track, value)} ${specs[track].unit}`;
  }

  function draw(canvas) {
    const context = canvas.getContext("2d");
    if (!context) return;

    const track = Number(canvas.dataset.track);
    const bounds = canvas.getBoundingClientRect();
    if (bounds.width <= margin.left + margin.right || bounds.height <= margin.top + margin.bottom) return;
    const scale = window.devicePixelRatio || 1;
    canvas.width = Math.round(bounds.width * scale);
    canvas.height = Math.round(bounds.height * scale);
    context.scale(scale, scale);

    const width = bounds.width - margin.left - margin.right;
    const height = bounds.height - margin.top - margin.bottom;
    const startX = margin.left;
    const bottom = margin.top + height;
    const observed = points.map((point) => point[track]).filter((value) => value !== null);
    const lower = Math.min(...observed);
    const upper = Math.max(...observed);
    const minimumPadding = isPace(track) ? 5 : 2 * 10 ** -Number(specs[track].decimals);
    const padding = Math.max(minimumPadding, (upper - lower) * 0.1);
    const min = track === 4 ? lower - padding : Math.max(0, lower - padding);
    const max = upper + padding;
    const x = (seconds) => startX + width * seconds / end;
    const y = (value) => {
      const fraction = (value - min) / (max - min);
      return margin.top + height * (isPace(track) ? fraction : 1 - fraction);
    };

    function line(x1, y1, x2, y2) {
      context.beginPath();
      context.moveTo(x1, y1);
      context.lineTo(x2, y2);
      context.stroke();
    }

    for (const [begin, finish, work] of intervals) {
      context.fillStyle = work ? "#233e38" : "#233142";
      context.fillRect(x(begin), margin.top, Math.max(0, x(Math.min(end, finish)) - x(begin)), height);
    }
    context.font = "11px system-ui, sans-serif";
    context.fillStyle = "#aebfcb";
    context.strokeStyle = "#34434f";
    context.textAlign = "right";
    for (const value of [min, (min + max) / 2, max]) {
      const row = y(value);
      line(startX, row, startX + width, row);
      context.fillText(reading(track, value), startX - 7, row + 4);
    }
    const capacity = Math.max(2, Math.floor(width / 64));
    const step = [15, 30, 60, 120, 300, 600, 900, 1200, 1800, 3600, 5400, 7200, 10800]
      .find((value) => end / value <= capacity) ?? 14400;
    const ticks = [];
    for (let seconds = 0; seconds <= end; seconds += step) {
      ticks.push({ index: seconds, main: elapsedLabel(seconds, step), sub: "" });
    }
    drawAxisTicks(context, ticks, x, startX, startX + width, bottom);

    context.strokeStyle = "#657784";
    context.setLineDash([3, 4]);
    for (const lap of laps) {
      if (lap >= 0 && lap <= end) line(x(lap), margin.top, x(lap), bottom);
    }
    context.setLineDash([]);

    context.strokeStyle = colors[track];
    context.fillStyle = colors[track];
    context.lineWidth = 2;
    let previous = null;
    for (const point of points) {
      if (point[track] === null) {
        previous = null;
        continue;
      }
      if (previous !== null && point[0] - previous[0] <= interval) {
        line(x(previous[0]), y(previous[track]), x(point[0]), y(point[track]));
      }
      context.fillRect(x(point[0]) - 1, y(point[track]) - 1, 2, 2);
      previous = point;
    }

    if (selected !== null) {
      const cursor = x(selected);
      context.strokeStyle = "#eef4f7";
      context.lineWidth = 1;
      line(cursor, margin.top, cursor, bottom);
    }
  }

  function select(canvas, seconds) {
    const position = Math.max(0, Math.min(end, Math.round(seconds)));
    const sample = points.findLast((point) => point[0] <= position);
    const recorded = sample && position < sample[0] + interval;
    const offset = recorded ? sample[0] : position;
    const when = `${timestamp.format(origin + offset * 1000)} · ${clockLabel(offset)} ${ui("verstreken", "elapsed")}`;
    const track = Number(canvas.dataset.track);
    const detail = recorded ? `${specs[track].label}: ${label(track, sample[track])}` : ui("Geen meetpunten", "No readings");
    if (selected !== offset) {
      selected = offset;
      tracks.forEach(draw);
      output.textContent = recorded
        ? `${when} · ${tracks.filter((view) => view.getClientRects().length).map((view) => {
          const index = Number(view.dataset.track);
          return `${specs[index].label} ${label(index, sample[index])}`;
        }).join(" · ")}`
        : `${when} · ${detail}`;
    }
    const x = margin.left + (canvas.clientWidth - margin.left - margin.right) * offset / end;
    for (const view of tracks) {
      if (view !== canvas) showTooltip(view, null);
    }
    showTooltip(canvas, `${when}\n${detail}`, x);
  }

  function clear(canvas) {
    showTooltip(canvas, null);
    if (selected === null) return;
    selected = null;
    output.textContent = instructions;
    tracks.forEach(draw);
  }

  for (const canvas of tracks) {
    function inspect(event) {
      const bounds = canvas.getBoundingClientRect();
      const fraction = (event.clientX - bounds.left - margin.left)
        / (bounds.width - margin.left - margin.right);
      select(canvas, end * fraction);
    }
    canvas.addEventListener("pointermove", (event) => {
      if (event.pointerType !== "touch") inspect(event);
    });
    canvas.addEventListener("pointerup", (event) => {
      if (event.pointerType === "touch") inspect(event);
    });
    canvas.addEventListener("pointerleave", (event) => {
      if (event.pointerType !== "touch") clear(canvas);
    });
    canvas.addEventListener("focus", () => select(canvas, selected ?? points[0][0]));
    canvas.addEventListener("blur", () => clear(canvas));
    canvas.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        clear(canvas);
        return;
      }
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      if (event.key === "Home" || event.key === "End") {
        select(canvas, event.key === "Home" ? points[0][0] : points.at(-1)[0]);
      } else {
        const direction = event.key === "ArrowRight" ? 1 : -1;
        select(canvas, selected === null ? points[0][0] : selected + direction * interval);
      }
    });
  }
  timeline.hidden = false;
  addExpandButton(timeline, timeline.querySelector("h2"));
  new ResizeObserver(() => tracks.forEach(draw)).observe(timeline);
}

const healthCharts = Array.from(document.querySelectorAll("[data-health-chart]"), (chart) =>
  [chart, JSON.parse(chart.dataset.healthChart)]);
const linkedHealthCharts = new Map();
for (const [chart, { points }] of healthCharts) {
  const container = chart.closest("[data-linked-health-charts]");
  if (!container) continue;
  if (!linkedHealthCharts.has(container)) {
    linkedHealthCharts.set(container, { days: new Set(), listeners: [] });
  }
  const group = linkedHealthCharts.get(container);
  points.forEach((value, index) => {
    if (value !== null) group.days.add(index);
  });
}
for (const group of linkedHealthCharts.values()) {
  group.indices = Array.from(group.days).sort((a, b) => a - b);
}

for (const [chart, data] of healthCharts) {
  const {
    points, label, unit, start, end, timestamps, timezone,
    links = [], overlays = [], overlayLabels = [], markers = [], stacks = [], dates = [],
    scatter = false,
  } = data;
  const canvas = chart.querySelector("canvas");
  const context = canvas?.getContext("2d");
  if (!context) continue;
  const readings = [points, ...overlays].flat().filter((point) => point !== null);
  const group = linkedHealthCharts.get(chart.closest("[data-linked-health-charts]"));
  const indices = group?.indices ?? points.flatMap((value, index) =>
    value !== null || overlays.some((series) => series[index] !== null) ? [index] : []);
  if (!indices.length && !group) continue;
  const low = stacks.length || !readings.length ? 0 : Math.min(...readings);
  const high = readings.length ? Math.max(...readings) : 1;
  const padding = Math.max(0.1, (high - low) * 0.1);
  const left = 44;
  const rightMargin = 10;
  const steps = Math.max(1, points.length - 1);
  const date = new Intl.DateTimeFormat(dashboardLocale, { dateStyle: "medium", timeZone: "UTC" });
  const timestamp = timestamps ? dateTimeFormat(timezone) : null;
  const startDay = timestamps ? null : Date.parse(`${start}T00:00:00Z`);
  const number = new Intl.NumberFormat(dashboardLocale, { maximumFractionDigits: 2, useGrouping: false });
  const phases = english ? ["Deep sleep", "Light sleep", "REM sleep", "Awake"]
    : ["Diepe slaap", "Lichte slaap", "REM-slaap", "Wakker"];
  let selected = null;
  let touchSelection = null;

  function plotX(index, width) {
    return left + (width - left - rightMargin) * index / steps;
  }

  function readingLabel(value) {
    if (unit.startsWith("min/")) return `${clockLabel(value)} /${unit.slice(4)}`;
    if (unit === "h") {
      const minutes = Math.round(value * 60);
      return `${Math.floor(minutes / 60)} ${ui("u", "h")} ${String(minutes % 60).padStart(2, "0")} min`;
    }
    return unit ? `${number.format(value)} ${unit}` : number.format(value);
  }

  function tooltipText(index) {
    const when = timestamp
      ? timestamp.format(Date.parse(timestamps[index]))
      : date.format(dates.length ? Date.parse(dates[index]) : startDay + index * 86400000);
    if (stacks.length) {
      return [when, ...stacks[index].map((value, phase) => `${phases[phase]}: ${readingLabel(value)}`)].join("\n");
    }
    const values = [];
    if (points[index] !== null) {
      values.push(`${label}: ${readingLabel(points[index])}`);
    } else if (group) {
      values.push(`${label}: ${ui("Geen meting", "No reading")}`);
    }
    overlays.forEach((series, overlay) => {
      if (series[index] !== null) values.push(`${overlayLabels[overlay]}: ${readingLabel(series[index])}`);
    });
    return [when, ...values].join("\n");
  }

  function draw() {
    const { width, height } = canvas.getBoundingClientRect();
    if (width <= left + rightMargin) return;
    const scale = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
    context.scale(scale, scale);
    const intraday = Boolean(timestamps);
    const bottom = height - (intraday ? 24 : 36);
    const right = width - rightMargin;
    const x = (index) => plotX(index, width);
    const y = (value) => bottom - (bottom - 10) * (value - low + padding) / (high - low + 2 * padding);
    context.font = "11px system-ui, sans-serif";
    context.fillStyle = "#aebfcb";
    context.strokeStyle = "#34434f";
    context.textAlign = "right";
    const middle = high - low > 0 && (bottom - 10) > 70 ? [(low + high) / 2] : [];
    const range = high - low;
    const rounded = new Intl.NumberFormat(dashboardLocale, {
      maximumFractionDigits: range >= 10 ? 0 : range >= 1 ? 1 : 2, useGrouping: false,
    });
    for (const tick of readings.length ? new Set([low, ...middle, high]) : []) {
      const format = middle.includes(tick) ? rounded : number;
      context.fillText(unit.startsWith("min/") ? clockLabel(tick) : format.format(tick), left - 5, y(tick) + 4);
      context.beginPath();
      context.moveTo(left, y(tick));
      context.lineTo(right, y(tick));
      context.stroke();
    }
    const capacity = Math.max(2, Math.floor((right - left) / 56));
    if (intraday) {
      const hours = strideFor(24, capacity, [1, 2, 3, 4, 6, 12]);
      const ticks = [];
      for (let hour = 0; hour <= 24; hour += hours) {
        ticks.push({ index: steps * hour / 24, main: `${String(hour).padStart(2, "0")}:00`, sub: "" });
      }
      drawAxisTicks(context, ticks, x, left, right, bottom);
    } else {
      const days = dates.length
        ? dates.map((value) => Date.parse(value))
        : points.map((_, index) => startDay + index * DAY_MS);
      drawAxisTicks(context, dateTicks(days, capacity), x, left, right, bottom);
    }
    if (!readings.length) {
      context.textAlign = "center";
      context.fillText(ui("Geen metingen in deze periode", "No readings in this period"), (left + right) / 2, bottom / 2);
    }

    context.strokeStyle = "#7994a6";
    context.setLineDash([3, 4]);
    for (const [index] of markers) {
      context.beginPath();
      context.moveTo(x(index), 9);
      context.lineTo(x(index), bottom);
      context.stroke();
    }
    // Scatter charts show independent observations as points and never bridge trend gaps.
    function plot(values, color, baseline, showPoints, connect = true) {
      context.strokeStyle = color;
      context.fillStyle = color;
      context.lineWidth = scatter && !showPoints ? 3 : 1;
      let previous = null;
      values.forEach((value, index) => {
        if (value === null) return;
        if (connect && previous !== null && (!timestamps || index - previous === 1)
          && (!scatter || index - previous === 1)) {
          const gap = index - previous > 1;
          context.setLineDash(gap ? [2, 4] : baseline ? [5, 3] : []);
          context.beginPath();
          context.moveTo(x(previous), y(values[previous]));
          context.lineTo(x(index), y(value));
          context.stroke();
        }
        if (showPoints && scatter) {
          // Individual runs stay visible but subdued, so the trend line carries the message.
          context.globalAlpha = 0.55;
          context.beginPath();
          context.arc(x(index), y(value), 2.5, 0, Math.PI * 2);
          context.fill();
          context.globalAlpha = 1;
        } else if (showPoints) context.fillRect(x(index) - 1.5, y(value) - 1.5, 3, 3);
        previous = index;
      });
    }
    const drawOverlays = () => overlays.forEach((values, index) =>
      plot(values, index === 0 ? "#ffda8f" : "#7994a6", index !== 0 && !scatter, false));
    if (!scatter) drawOverlays();
    if (stacks.length) {
      const barWidth = Math.max(2, Math.min(20, (right - left) / points.length * 0.7));
      const colors = ["#78aaff", "#74efbf", "#caafff", "#ffda8f"];
      stacks.forEach((stage, index) => {
        if (!stage) return;
        let total = 0;
        stage.forEach((value, phase) => {
          context.fillStyle = colors[phase];
          context.fillRect(x(index) - barWidth / 2, y(total + value), barWidth, y(total) - y(total + value));
          total += value;
        });
      });
    } else {
      plot(points, "#74efbf", false, true, !scatter);
    }
    if (scatter) drawOverlays();  // The trend stays visible on top of the observations.
    context.lineWidth = 1;
    if (selected !== null) {
      const cursor = x(selected);
      context.setLineDash([]);
      context.strokeStyle = "#eef4f7";
      context.beginPath();
      context.moveTo(cursor, 9);
      context.lineTo(cursor, bottom);
      context.stroke();
      if (points[selected] !== null && !stacks.length) {
        context.fillStyle = "#eef4f7";
        context.beginPath();
        context.arc(cursor, y(points[selected]), 3, 0, Math.PI * 2);
        context.fill();
      }
      showTooltip(canvas, tooltipText(selected), cursor);
    }
  }

  function updateSelection(index) {
    if (selected === index) return;
    selected = index;
    if (index === null) showTooltip(canvas, null);
    draw();
  }
  if (group) group.listeners.push(updateSelection);

  function inspect(index) {
    if (group) {
      group.listeners.forEach((update) => update(index));
    } else {
      updateSelection(index);
    }
  }

  function hit(event) {
    const bounds = canvas.getBoundingClientRect();
    const offset = event.clientX - bounds.left;
    let index = null;
    let distance = 13;
    for (const point of indices) {
      const separation = Math.abs(plotX(point, bounds.width) - offset);
      if (separation < distance) {
        index = point;
        distance = separation;
      }
    }
    const marker = markers.find(([position]) => Math.abs(plotX(position, bounds.width) - offset) < 8);
    return { index, link: marker?.[1] ?? links[index] };
  }

  if (links.length || markers.length) canvas.classList.add("clickable-chart");
  canvas.addEventListener("pointermove", (event) => {
    if (event.pointerType === "touch") return;
    touchSelection = null;
    inspect(hit(event).index);
  });
  canvas.addEventListener("pointerleave", (event) => {
    if (event.pointerType !== "touch") inspect(null);
  });
  canvas.addEventListener("pointerup", (event) => {
    if (event.button !== 0) return;
    const { index, link } = hit(event);
    if (event.pointerType === "touch" && index !== null && touchSelection !== index) {
      touchSelection = index;
      inspect(index);
      return;
    }
    if (link) window.location.assign(link);
  });
  canvas.addEventListener("focus", () => inspect(selected ?? indices[0] ?? null));
  canvas.addEventListener("blur", () => {
    touchSelection = null;
    inspect(null);
  });
  canvas.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      touchSelection = null;
      inspect(null);
    } else if (event.key === "Enter" && selected !== null && links[selected]) {
      window.location.assign(links[selected]);
    } else if (indices.length && ["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) {
      event.preventDefault();
      if (event.key === "Home" || event.key === "End") {
        inspect(indices.at(event.key === "Home" ? 0 : -1));
      } else {
        const direction = event.key === "ArrowRight" ? 1 : -1;
        const current = indices.indexOf(selected);
        inspect(indices[Math.max(0, Math.min(indices.length - 1, current + direction))]);
      }
    }
  });

  chart.hidden = false;
  addExpandButton(chart, chart.querySelector("h3"));
  draw();
  new ResizeObserver(draw).observe(chart);
}
