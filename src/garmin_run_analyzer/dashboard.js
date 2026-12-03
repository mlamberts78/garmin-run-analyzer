"use strict";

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
  const targets = {
    running: ["pace", "heart_rate", "power", "cadence"],
    cycling: ["speed", "heart_rate", "power", "cadence"],
    rowing: ["rowing_pace", "heart_rate", "power", "stroke_rate"],
  };
  const environments = {
    running: ["outdoor", "indoor", "treadmill", "virtual", "trail"],
    cycling: ["outdoor", "indoor", "virtual"],
    rowing: ["outdoor", "indoor"],
  };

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
    filterOptions(targetType, targets[sport.value]);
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
  filterOptions(environment, environments[sport.value]);
  sport.addEventListener("change", () => {
    filterOptions(environment, environments[sport.value]);
    for (const target of steps.querySelectorAll("[data-target-type]")) {
      filterOptions(target, targets[sport.value]);
      target.dispatchEvent(new Event("change"));
    }
  });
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
  return new Intl.DateTimeFormat("nl-NL", {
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

for (const timeline of document.querySelectorAll("[data-timeline]")) {
  const { interval, points, laps, start, timezone, intervals = [] } = JSON.parse(timeline.dataset.timeline);
  const output = timeline.querySelector("output");
  const instructions = output.textContent;
  const tracks = Array.from(timeline.querySelectorAll("canvas"));
  const colors = ["", "#74efbf", "#f4a8ab", "#ffda8f", "#9ebdff"];
  const names = ["", "Tempo", "Hartslag", "Vermogen", "Hoogte"];
  const timestamp = dateTimeFormat(timezone);
  const origin = Date.parse(start);
  const end = points.at(-1)[0] + interval;
  const margin = { left: 50, right: 12, top: 10, bottom: 23 };
  let selected = null;

  function label(track, value) {
    if (value === null) return "niet beschikbaar";
    if (track === 1) return `${clockLabel(value)} /km`;
    return `${Math.round(value)} ${["", "", "bpm", "W", "m"][track]}`;
  }

  function draw(canvas) {
    const context = canvas.getContext("2d");
    if (!context) return;

    const track = Number(canvas.dataset.track);
    const bounds = canvas.getBoundingClientRect();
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
    const padding = Math.max(track === 1 ? 5 : 2, (upper - lower) * 0.1);
    const min = track === 4 ? lower - padding : Math.max(0, lower - padding);
    const max = upper + padding;
    const x = (seconds) => startX + width * seconds / end;
    const y = (value) => {
      const fraction = (value - min) / (max - min);
      return margin.top + height * (track === 1 ? fraction : 1 - fraction);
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
      const tick = track === 1 ? clockLabel(value) : String(Math.round(value));
      context.fillText(tick, startX - 7, row + 4);
    }
    for (let tick = 0; tick <= 4; tick += 1) {
      const seconds = end * tick / 4;
      context.textAlign = tick === 0 ? "left" : tick === 4 ? "right" : "center";
      context.fillText(clockLabel(seconds), x(seconds), bottom + 16);
    }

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
    const when = `${timestamp.format(origin + offset * 1000)} · ${clockLabel(offset)} verstreken`;
    const track = Number(canvas.dataset.track);
    const detail = recorded ? `${names[track]}: ${label(track, sample[track])}` : "Geen meetpunten";
    if (selected !== offset) {
      selected = offset;
      tracks.forEach(draw);
      output.textContent = recorded
        ? `${when} · ${tracks.map((view) => {
          const index = Number(view.dataset.track);
          return `${names[index]} ${label(index, sample[index])}`;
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
  const date = new Intl.DateTimeFormat("nl-NL", { dateStyle: "medium", timeZone: "UTC" });
  const timestamp = timestamps ? dateTimeFormat(timezone) : null;
  const startDay = timestamps ? null : Date.parse(`${start}T00:00:00Z`);
  const number = new Intl.NumberFormat("nl-NL", { maximumFractionDigits: 2, useGrouping: false });
  const phases = ["Diepe slaap", "Lichte slaap", "REM-slaap", "Wakker"];
  let selected = null;
  let touchSelection = null;

  function plotX(index, width) {
    return left + (width - left - rightMargin) * index / steps;
  }

  function readingLabel(value) {
    if (unit === "min/km") return `${clockLabel(value)} /km`;
    if (unit === "h") {
      const minutes = Math.round(value * 60);
      return `${Math.floor(minutes / 60)} u ${String(minutes % 60).padStart(2, "0")} min`;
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
      values.push(`${label}: Geen meting`);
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
    const bottom = height - 24;
    const right = width - rightMargin;
    const x = (index) => plotX(index, width);
    const y = (value) => bottom - (bottom - 10) * (value - low + padding) / (high - low + 2 * padding);
    context.font = "11px system-ui, sans-serif";
    context.fillStyle = "#aebfcb";
    context.strokeStyle = "#34434f";
    context.textAlign = "right";
    for (const tick of readings.length ? new Set([low, high]) : []) {
      context.fillText(unit === "min/km" ? clockLabel(tick) : number.format(tick), left - 5, y(tick) + 4);
      context.beginPath();
      context.moveTo(left, y(tick));
      context.lineTo(right, y(tick));
      context.stroke();
    }
    context.textAlign = "left";
    context.fillText(start.length === 10 ? `${start.slice(8)}-${start.slice(5, 7)}` : start, left, height - 6);
    context.textAlign = "right";
    context.fillText(end.length === 10 ? `${end.slice(8)}-${end.slice(5, 7)}` : end, right, height - 6);
    if (!readings.length) {
      context.textAlign = "center";
      context.fillText("Geen metingen in deze periode", (left + right) / 2, bottom / 2);
    }

    context.strokeStyle = "#7994a6";
    context.setLineDash([3, 4]);
    for (const [index] of markers) {
      context.beginPath();
      context.moveTo(x(index), 9);
      context.lineTo(x(index), bottom);
      context.stroke();
    }
    function plot(values, color, baseline, showPoints) {
      context.strokeStyle = color;
      context.fillStyle = color;
      let previous = null;
      values.forEach((value, index) => {
        if (value === null) return;
        if (previous !== null && (!timestamps || index - previous === 1)) {
          const gap = index - previous > 1;
          context.setLineDash(gap ? [2, 4] : baseline ? [5, 3] : []);
          context.beginPath();
          context.moveTo(x(previous), y(values[previous]));
          context.lineTo(x(index), y(value));
          context.stroke();
        }
        if (showPoints) context.fillRect(x(index) - 1.5, y(value) - 1.5, 3, 3);
        previous = index;
      });
    }
    overlays.forEach((values, index) => plot(values, index === 0 ? "#ffda8f" : "#7994a6", index !== 0, false));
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
      plot(points, "#74efbf", false, true);
    }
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
  draw();
  new ResizeObserver(draw).observe(chart);
}
