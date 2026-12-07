'use strict';

const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
const distance = (a, b) => Math.hypot(a.x - b.x, a.y - b.y);
const midpoint = (a, b) => ({ x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 });

function route(a, b, bend) {
  if (a.id === b.id) {
    const r = a.radius + 22 + Math.abs(bend);
    return [
      { x: a.x - a.radius * .7, y: a.y - a.radius * .7 },
      { x: a.x - r, y: a.y - r * 2 },
      { x: a.x + r, y: a.y - r * 2 },
      { x: a.x + a.radius * .7, y: a.y - a.radius * .7 },
    ];
  }
  const dx = b.x - a.x;
  const dy = b.y - a.y;
  const length = Math.hypot(dx, dy) || 1;
  const control = {
    x: (a.x + b.x) / 2 - dy / length * bend,
    y: (a.y + b.y) / 2 + dx / length * bend,
  };
  const offset = (center, direction) => {
    const factor = Math.min(.72, (center.radius + 2) / (distance(center, direction) || 1));
    return {
      x: center.x + (direction.x - center.x) * factor,
      y: center.y + (direction.y - center.y) * factor,
    };
  };
  return [offset(a, control), control, offset(b, control)];
}

function along(points, t) {
  const u = 1 - t;
  const weights = points.length === 4
    ? [u ** 3, 3 * t * u * u, 3 * t * t * u, t ** 3]
    : [u * u, 2 * t * u, t * t];
  return points.reduce((point, control, i) => ({
    x: point.x + control.x * weights[i], y: point.y + control.y * weights[i],
  }), { x: 0, y: 0 });
}

function distanceToSegment(p, a, b) {
  const u = b.x - a.x;
  const v = b.y - a.y;
  const t = clamp(((p.x - a.x) * u + (p.y - a.y) * v) / (u * u + v * v || 1), 0, 1);
  return Math.hypot(p.x - a.x - t * u, p.y - a.y - t * v);
}

class CodeCanvas {
  constructor(canvas, handlers) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.handlers = handlers;
    this.nodes = new Map();
    this.edges = [];
    this.drawnNodes = [];
    this.drawnEdges = [];
    this.camera = { x: 0, y: 0, scale: 1 };
    this.size = { w: 0, h: 0, ratio: 1 };
    this.pointers = new Map();
    this.pendingFit = true;
    this.frame = 0;
    this.drag = null;
    this.selection = null;
    this.hover = null;
    this.focus = null;
    if (!this.ctx) return;
    new ResizeObserver(() => this.resize()).observe(canvas);
    canvas.addEventListener('pointerdown', event => this.down(event));
    canvas.addEventListener('pointermove', event => this.move(event));
    canvas.addEventListener('pointerup', event => this.up(event));
    canvas.addEventListener('pointercancel', event => this.up(event, true));
    canvas.addEventListener('lostpointercapture', event => this.up(event, true));
    canvas.addEventListener('pointerleave', () => {
      if (!this.pointers.size) this.highlight(null);
    });
    canvas.addEventListener('wheel', event => {
      event.preventDefault();
      const unit = event.deltaMode === 1 ? 14 : event.deltaMode === 2 ? this.size.h : 1;
      this.zoom(Math.exp(clamp(-event.deltaY * unit * .0014, -.35, .35)), this.point(event));
    }, { passive: false });
    canvas.addEventListener('dblclick', event => {
      const mark = this.pick(this.point(event));
      if (mark?.node) this.handlers.open(mark.node);
    });
    canvas.addEventListener('keydown', event => this.key(event));
  }

  setScene(scene, focus, selection) {
    this.nodes = new Map(scene.nodes.map(node => [node.id, { ...node }]));
    const byPair = new Map();
    for (const edge of scene.edges) {
      const key = JSON.stringify([edge.src_id, edge.dst_id].sort());
      if (!byPair.has(key)) byPair.set(key, []);
      byPair.get(key).push(edge);
    }
    this.edges = [...byPair.values()].flatMap(group => group.map((edge, i) => {
      const ordinal = i - (group.length - 1) / 2;
      const sign = String(edge.src_id) <= String(edge.dst_id) ? 1 : -1;
      return { ...edge, bend: ordinal * 19 * sign };
    }));
    this.focus = focus;
    this.selection = selection;
    this.highlight(null);
    this.fit();
  }

  select(selection) {
    this.selection = selection;
    this.queue();
  }

  resize() {
    const { width, height } = this.canvas.getBoundingClientRect();
    if (!width || !height) return;
    const ratio = Math.min(2, window.devicePixelRatio || 1);
    const old = this.size;
    if (old.w === width && old.h === height && old.ratio === ratio && !this.pendingFit) return;
    this.size = { w: width, h: height, ratio };
    this.canvas.width = Math.round(width * ratio);
    this.canvas.height = Math.round(height * ratio);
    if (this.pendingFit) this.fit();
    else {
      this.camera.x += (width - old.w) / 2;
      this.camera.y += (height - old.h) / 2;
      this.queue();
    }
  }

  fit() {
    const { w, h } = this.size;
    this.pendingFit = !w || !h;
    if (this.pendingFit) return;
    const nodes = [...this.nodes.values()];
    const xs = nodes.map(node => node.x);
    const ys = nodes.map(node => node.y);
    if (!nodes.length) {
      this.camera = { x: w / 2, y: h / 2, scale: 1 };
      this.queue();
      return;
    }
    const minX = Math.min(...xs);
    const maxX = Math.max(...xs);
    const minY = Math.min(...ys);
    const maxY = Math.max(...ys);
    const scale = clamp(Math.min(
      (w - (w < 520 ? 82 : 165)) / (maxX - minX || 1),
      (h - 128) / (maxY - minY || 1),
    ), .14, 1.24);
    this.camera = {
      x: w / 2 - (maxX + minX) * scale / 2,
      y: (h - 20) / 2 - (maxY + minY) * scale / 2, scale,
    };
    this.handlers.scale(scale);
    this.queue();
  }

  zoom(factor, point = { x: this.size.w / 2, y: this.size.h / 2 }) {
    const scale = clamp(this.camera.scale * factor, .12, 3.8);
    const relative = scale / this.camera.scale;
    this.camera.x = point.x - (point.x - this.camera.x) * relative;
    this.camera.y = point.y - (point.y - this.camera.y) * relative;
    this.camera.scale = scale;
    this.handlers.scale(scale);
    this.queue();
  }

  point(event) {
    const { left, top } = this.canvas.getBoundingClientRect();
    return { x: event.clientX - left, y: event.clientY - top };
  }

  project(node) {
    return {
      id: node.id, x: this.camera.x + this.camera.scale * node.x,
      y: this.camera.y + this.camera.scale * node.y,
      radius: clamp(node.radius * Math.sqrt(this.camera.scale), 5, 28),
    };
  }

  pick(point, touch = false) {
    let best = touch ? 22 : 14;
    let mark = null;
    for (const dot of this.drawnNodes) {
      const label = dot.label;
      const onLabel = label && point.x >= label.left && point.x <= label.right &&
        point.y >= label.top && point.y <= label.bottom;
      const score = onLabel ? 0 : Math.max(0, distance(dot, point) - dot.radius);
      if (score >= best) continue;
      best = score;
      mark = { node: this.nodes.get(dot.id) };
    }
    if (mark) return mark;
    best = touch ? 11 : 7;
    for (const link of this.drawnEdges) {
      link.samples ??= Array.from({ length: 13 }, (_, i) => along(link.points, i / 12));
      for (let i = 1; i < link.samples.length; i++) {
        const [a, b] = [link.samples[i - 1], link.samples[i]];
        const score = distanceToSegment(point, a, b);
        if (score < best) {
          best = score;
          mark = { edge: link.edge };
        }
      }
    }
    return mark;
  }

  highlight(mark) {
    if (this.hover?.node?.id === mark?.node?.id &&
        this.hover?.edge?.id === mark?.edge?.id) return;
    this.hover = mark;
    this.canvas.style.cursor = mark ? 'pointer' : 'grab';
    this.handlers.hover(mark);
    this.queue();
  }

  down(event) {
    if (event.button !== 0 || this.pointers.size >= 2) return;
    const point = this.point(event);
    this.pointers.set(event.pointerId, point);
    this.canvas.setPointerCapture(event.pointerId);
    this.canvas.focus({ preventScroll: true });
    if (this.pointers.size === 1) {
      const target = this.pick(point, event.pointerType === 'touch');
      this.drag = { start: point, last: point, target, moved: false };
    } else {
      this.drag.moved = true;
    }
  }

  move(event) {
    const point = this.point(event);
    if (!this.pointers.has(event.pointerId)) {
      if (!this.pointers.size && event.pointerType !== 'touch') this.highlight(this.pick(point));
      return;
    }
    if (this.pointers.size === 2) {
      const before = [...this.pointers.values()];
      this.pointers.set(event.pointerId, point);
      const after = [...this.pointers.values()];
      const oldCenter = midpoint(...before);
      const center = midpoint(...after);
      this.camera.x += center.x - oldCenter.x;
      this.camera.y += center.y - oldCenter.y;
      this.zoom(distance(...after) / Math.max(distance(...before), 1), center);
      this.drag.target = null;
      return;
    }
    this.pointers.set(event.pointerId, point);
    if (!this.drag.moved && distance(point, this.drag.start) < 4) return;
    this.drag.moved = true;
    this.canvas.style.cursor = 'grabbing';
    const dx = point.x - this.drag.last.x;
    const dy = point.y - this.drag.last.y;
    if (this.drag.target?.node && event.pointerType !== 'touch') {
      const node = this.drag.target.node;
      node.x += dx / this.camera.scale;
      node.y += dy / this.camera.scale;
    } else {
      this.camera.x += dx;
      this.camera.y += dy;
    }
    this.drag.last = point;
    this.queue();
  }

  up(event, cancelled = false) {
    if (!this.pointers.delete(event.pointerId)) return;
    if (this.pointers.size) {
      this.drag.last = this.pointers.values().next().value;
      this.drag.moved = true;
      return;
    }
    const { moved, target } = this.drag;
    this.drag = null;
    this.canvas.style.cursor = 'grab';
    if (!moved && !cancelled) this.handlers.inspect(target);
  }

  key(event) {
    const delta = {
      ArrowLeft: [45, 0], ArrowRight: [-45, 0], ArrowUp: [0, 45], ArrowDown: [0, -45],
    }[event.key];
    if (delta) {
      this.camera.x += delta[0];
      this.camera.y += delta[1];
      this.queue();
    } else if (['+', '='].includes(event.key)) this.zoom(1.25);
    else if (event.key === '-') this.zoom(.8);
    else if (event.key.toLowerCase() === 'f') this.fit();
    else return;
    event.preventDefault();
  }

  queue() {
    if (!this.ctx || this.frame) return;
    this.frame = requestAnimationFrame(() => {
      this.frame = 0;
      this.paint();
    });
  }

  paint() {
    const { w, h, ratio } = this.size;
    if (!w || !h) return;
    const ctx = this.ctx;
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.clearRect(0, 0, w, h);
    const centers = new Map([...this.nodes].map(([id, node]) => [id, this.project(node)]));
    const highlighted = this.hover?.node?.id ?? this.selection?.node?.id ?? this.focus;
    const focusedEdge = this.hover?.edge?.id ?? this.selection?.edge?.id;
    this.drawnNodes = [];
    this.drawnEdges = [];
    for (const edge of this.edges) {
      const a = centers.get(edge.src_id);
      const b = centers.get(edge.dst_id);
      if (!a || !b) continue;
      const isSelected = edge.id === focusedEdge;
      const active = isSelected || edge.src_id === highlighted || edge.dst_id === highlighted;
      const points = route(a, b, edge.bend);
      if (
        points.every(point => point.x < -24) || points.every(point => point.x > w + 24) ||
        points.every(point => point.y < -24) || points.every(point => point.y > h + 24)
      ) continue;
      this.strokeEdge(points, edge, active, isSelected);
      this.drawnEdges.push({ edge, points });
    }
    const labels = [];
    const ordered = [...this.nodes.values()].sort(
      (a, b) => Number(b.id === highlighted) - Number(a.id === highlighted)
    );
    for (const node of ordered) {
      const dot = centers.get(node.id);
      if (dot.x < -40 || dot.x > w + 40 || dot.y < -35 || dot.y > h + 35) continue;
      this.paintNode(node, dot, labels, highlighted);
      this.drawnNodes.push(dot);
    }
  }

  strokeEdge(points, edge, active, selected) {
    const ctx = this.ctx;
    const start = points[0];
    const end = points.at(-1);
    const control = points.at(-2);
    const angle = Math.atan2(end.y - control.y, end.x - control.x);
    const color = selected ? '#f5cb91' : active ? '#a1c4f4' :
      edge.confidence === 'aggregate' ? '#526c91' : '#405775';
    const count = edge.count || edge.occurrences?.length;
    ctx.lineWidth = selected ? 2.5 : count ? Math.min(4, 1 + Math.log10(count)) :
      active ? 1.65 : 1;
    ctx.strokeStyle = ctx.fillStyle = color;
    ctx.setLineDash(edge.confidence === 'heuristic' ? [5, 4] : []);
    ctx.beginPath();
    ctx.moveTo(start.x, start.y);
    if (points.length === 4) {
      ctx.bezierCurveTo(points[1].x, points[1].y, control.x, control.y, end.x, end.y);
    } else {
      ctx.quadraticCurveTo(control.x, control.y, end.x, end.y);
    }
    ctx.stroke();
    ctx.setLineDash([]);
    const head = active ? 8 : 6;
    ctx.beginPath();
    ctx.moveTo(end.x, end.y);
    for (const turn of [-.47, .47]) {
      ctx.lineTo(end.x - Math.cos(angle + turn) * head, end.y - Math.sin(angle + turn) * head);
    }
    ctx.closePath();
    ctx.fill();
  }

  paintNode(node, dot, labels, highlighted) {
    const ctx = this.ctx;
    const emphasis = node.id === highlighted;
    const kind = nodeKind(node);
    ctx.fillStyle = NODE_COLORS[kind][1];
    ctx.beginPath();
    ctx.arc(dot.x, dot.y, dot.radius, 0, 2 * Math.PI);
    ctx.fill();
    ctx.strokeStyle = emphasis ? '#edf5ff' : '#111d31';
    ctx.lineWidth = emphasis ? 2.7 : 1.4;
    ctx.stroke();
    if (node.members && dot.radius >= 13) {
      ctx.font = '650 11px system-ui, sans-serif';
      ctx.fillStyle = '#0d182d';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(node.members.size.toString(), dot.x, dot.y + .5);
    }
    if (!emphasis && !node.members && this.camera.scale < .48) return;
    const short = node.name.length > 31 ? node.name.slice(0, 28) + '…' : node.name;
    ctx.font = `${emphasis ? 650 : 500} ${emphasis ? 13 : 12}px system-ui, sans-serif`;
    const width = ctx.measureText(short).width + 12;
    const top = dot.y + dot.radius + 6;
    const left = clamp(dot.x - width / 2, 2, Math.max(2, this.size.w - width - 2));
    const label = { left, right: left + width, top, bottom: top + 20 };
    if (!emphasis && labels.some(other => label.left < other.right &&
      label.right > other.left && label.top < other.bottom && label.bottom > other.top)) return;
    ctx.fillStyle = emphasis ? '#253749' : '#101c2d';
    ctx.fillRect(label.left, label.top, width, 20);
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    ctx.fillStyle = emphasis ? '#f1f7ff' : '#d7e5f7';
    ctx.fillText(short, label.left + 6, top + 10);
    dot.label = label;
    labels.push(label);
  }
}
