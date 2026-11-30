"use strict";

function clockLabel(seconds) {
  const whole = Math.round(seconds);
  const minutes = Math.floor(whole / 60);
  return `${minutes}:${String(whole % 60).padStart(2, "0")}`;
}

for (const timeline of document.querySelectorAll("[data-timeline]")) {
  const { interval, points, laps } = JSON.parse(timeline.dataset.timeline);
  const output = timeline.querySelector("output");
  const tracks = Array.from(timeline.querySelectorAll("canvas"));
  const colors = ["", "#74efbf", "#f4a8ab", "#ffda8f"];
  const end = points.at(-1)[0] + interval;
  const margin = { left: 50, right: 12, top: 10, bottom: 23 };
  let selected = null;

  function label(track, value) {
    if (value === null) return "unavailable";
    if (track === 1) return `${clockLabel(value)} /km`;
    return `${Math.round(value)} ${track === 2 ? "bpm" : "W"}`;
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
    const min = Math.max(0, lower - padding);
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

  function select(seconds) {
    selected = Math.max(0, Math.min(end, seconds));
    const sample = points.findLast((point) => point[0] <= selected);
    if (!sample || selected >= sample[0] + interval) {
      output.textContent = `${clockLabel(selected)} · No samples recorded`;
    } else {
      const values = tracks.map((canvas) => {
        const track = Number(canvas.dataset.track);
        const name = ["", "Pace", "Heart rate", "Power"][track];
        return `${name} ${label(track, sample[track])}`;
      });
      output.textContent = `${clockLabel(sample[0])} · ${values.join(" · ")}`;
    }
    tracks.forEach(draw);
  }

  for (const canvas of tracks) {
    canvas.addEventListener("pointermove", (event) => {
      const bounds = canvas.getBoundingClientRect();
      const fraction = (event.clientX - bounds.left - margin.left)
        / (bounds.width - margin.left - margin.right);
      select(end * fraction);
    });
    canvas.addEventListener("keydown", (event) => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      event.preventDefault();
      const direction = event.key === "ArrowRight" ? 1 : -1;
      select(selected === null ? points[0][0] : selected + direction * interval);
    });
  }
  timeline.hidden = false;
  new ResizeObserver(() => tracks.forEach(draw)).observe(timeline);
}

for (const chart of document.querySelectorAll("[data-health-chart]")) {
  const { points, start, end, links = [], overlays = [], markers = [], stacks = [] } = JSON.parse(chart.dataset.healthChart);
  const canvas = chart.querySelector("canvas");
  const context = canvas?.getContext("2d");
  if (!context) continue;
  const readings = [points, ...overlays].flat().filter((point) => point !== null);
  const low = stacks.length ? 0 : Math.min(...readings);
  const high = Math.max(...readings);
  const padding = Math.max(0.1, (high - low) * 0.1);

  function draw() {
    const { width, height } = canvas.getBoundingClientRect();
    const scale = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
    context.scale(scale, scale);
    const left = 34;
    const bottom = height - 24;
    const right = width - 10;
    const x = (index) => left + (right - left) * index / Math.max(1, points.length - 1);
    const y = (value) => bottom - (bottom - 10) * (value - low + padding) / (high - low + 2 * padding);
    context.font = "11px system-ui, sans-serif";
    context.fillStyle = "#aebfcb";
    context.strokeStyle = "#34434f";
    context.textAlign = "right";
    for (const tick of new Set([low, high])) {
      context.fillText(String(tick), left - 5, y(tick) + 4);
      context.beginPath();
      context.moveTo(left, y(tick));
      context.lineTo(right, y(tick));
      context.stroke();
    }
    context.textAlign = "left";
    context.fillText(start.length === 10 ? start.slice(5) : start, left, height - 6);
    context.textAlign = "right";
    context.fillText(end.length === 10 ? end.slice(5) : end, right, height - 6);

    context.strokeStyle = "#7994a6";
    context.setLineDash([3, 4]);
    for (const [index] of markers) {
      context.beginPath();
      context.moveTo(x(index), 9);
      context.lineTo(x(index), bottom);
      context.stroke();
    }
    function plot(values, color, dashed, showPoints) {
      context.strokeStyle = color;
      context.fillStyle = color;
      context.setLineDash(dashed ? [3, 4] : []);
      values.forEach((value, index) => {
        if (value === null) return;
        if (index > 0 && values[index - 1] !== null) {
          context.beginPath();
          context.moveTo(x(index - 1), y(values[index - 1]));
          context.lineTo(x(index), y(value));
          context.stroke();
        }
        if (showPoints) context.fillRect(x(index) - 1.5, y(value) - 1.5, 3, 3);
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
  }

  if (links.length || markers.length) {
    canvas.classList.add("clickable-chart");
    canvas.addEventListener("click", (event) => {
      const bounds = canvas.getBoundingClientRect();
      const index = (event.clientX - bounds.left - 34) * (points.length - 1) / (bounds.width - 44);
      if (markers.length) {
        const marker = markers.find(([position]) => Math.abs(position - index) < 8 * points.length / (bounds.width - 44));
        if (marker) window.location.assign(marker[1]);
      } else {
        const selected = Math.round(index);
        if (links[selected] && points[selected] !== null) window.location.assign(links[selected]);
      }
    });
  }

  chart.hidden = false;
  draw();
  new ResizeObserver(draw).observe(chart);
}
