"""Encode a self-contained, read-only effort map from the shared aggregate snapshot."""

from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime
from statistics import mean
from typing import Literal
from urllib.parse import quote

import msgspec

from pinboard.adapters.files import html_hold
from pinboard.application import hotspot_map, roadmap
from pinboard.domain.identifiers import WorkItemId


class _Lane(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    label: str


class _Node(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: str
    title: str
    status: str
    hold: tuple[html_hold.Part, ...]
    target: str
    lanes: tuple[int, ...]
    column: int
    delivered_at: datetime | None
    sizing: hotspot_map.ItemSize
    without_attempts: bool
    attempts: int
    artifacts: int
    artifact_bytes: int
    lease_generations: int
    checkpoints: int
    definition_revisions: int


class _Page(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-map-page/v1"]
    delivered_columns: int
    delivery_periods: tuple[hotspot_map.DeliveryPeriod, ...]
    max_delivery_area: int
    lanes: tuple[_Lane, ...]
    items: tuple[_Node, ...]
    dependencies: tuple[hotspot_map.Dependency, ...]


def _page(facts: hotspot_map.Facts, projection: roadmap.Projection, live: Mapping[WorkItemId, str]) -> _Page:
    dependencies = hotspot_map.reduced_dependencies(facts)
    topology = hotspot_map.topology(facts.items, facts.dependencies)
    columns = topology.columns
    lanes: list[_Lane] = []
    memberships: dict[WorkItemId, list[int]] = defaultdict(list)
    initiatives = sorted(projection.facts.initiatives, key=lambda value: value.initiative_id)
    for index, initiative in enumerate(initiatives):
        lanes.append(_Lane(initiative.revisions[-1].definition.title))
        for member in initiative.memberships:
            if member.removed is None:
                memberships[member.item_id].append(index)
    off_roadmap = frozenset(projection.off_roadmap)
    off_roadmap_lane = len(lanes)
    unassigned_lane = off_roadmap_lane + 1
    before_initiatives_lane = off_roadmap_lane + 2
    lanes.extend((_Lane("Off-roadmap"), _Lane("No initiative"), _Lane("Before initiatives")))
    initiative_start = min((value.revisions[0].provenance.committed_at for value in initiatives), default=None)
    ordered_columns: dict[int, list[int]] = defaultdict(list)
    for item in facts.items:
        key = item.item_id
        if not memberships[key]:
            if key in off_roadmap:
                memberships[key].append(off_roadmap_lane)
            elif (
                initiative_start is not None
                and item.delivery is not None
                and item.delivery.committed_at is not None
                and item.delivery.committed_at < initiative_start
            ):
                memberships[key].append(before_initiatives_lane)
            else:
                memberships[key].append(unassigned_lane)
        for lane in memberships[key]:
            ordered_columns[lane].append(columns[key])
    order = sorted(
        ordered_columns, key=lambda lane: (lane != before_initiatives_lane, mean(ordered_columns[lane]), lane)
    )
    lane_positions = {lane: position for position, lane in enumerate(order)}

    sizes = hotspot_map.recorded_sizes(facts.items)
    nodes: list[_Node] = []
    for item in facts.items:
        item_id = item.item_id
        anchor = quote(item_id, safe="")
        labels = tuple(lane_positions[lane] for lane in memberships[item_id])
        status = live.get(item_id)
        hold = projection.holds.get(item_id)
        nodes.append(
            _Node(
                item_id,
                item.title,
                status or "delivered",
                () if hold is None else html_hold.sentence_parts(hold, live),
                f"board.html#item-{anchor}" if status is not None else f"items/{anchor}.md",
                labels,
                columns[item_id],
                item.delivery.committed_at if item.delivery is not None else None,
                sizes[item_id],
                item.delivery is not None and item.recorded.attempts == 0,
                item.recorded.attempts,
                item.recorded.artifacts,
                item.recorded.artifact_bytes,
                item.recorded.lease_generations,
                item.recorded.checkpoints,
                item.definition_revisions,
            )
        )
    return _Page(
        "pinboard-map-page/v1",
        topology.delivered_columns,
        topology.delivery_periods,
        hotspot_map.MAX_DELIVERY_AREA,
        tuple(lanes[index] for index in order),
        tuple(nodes),
        dependencies,
    )


def render(facts: hotspot_map.Facts, projection: roadmap.Projection, live: Mapping[WorkItemId, str]) -> bytes:
    encoded = msgspec.json.encode(_page(facts, projection, live)).replace(b"<", b"\\u003c")
    return _HEAD.encode() + encoded + _SCRIPT.encode()


_HEAD = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pinboard effort map</title>
<style>
:root { color-scheme: light dark;
  --page: light-dark(#faf9f6,#131416); --ink: light-dark(#211f1a,#f0eeea);
  --muted: light-dark(#59584f,#aaa9a1); --rule: light-dark(#cdcbc1,#525158);
  --panel: light-dark(#f2f0e9,#1c1d20); --lane: light-dark(#eeece6,#1a1b1e);
  --lane-alt: light-dark(#e8e5de,#1e2024); --meter: light-dark(#ac4527,#e47e56);
  --heat0: light-dark(#7b8798,#47505f); --heat1: light-dark(#4e627d,#536982);
  --heat2: light-dark(#995338,#a45c42); --heat3: light-dark(#ad321d,#d0493a);
  --tile-line: light-dark(#565a62,#9fa5b1); --edge: light-dark(#787477,#9896a1);
  --up: light-dark(#1254ae,#68b0ff); --down: light-dark(#a45312,#ffac58);
  --focus: light-dark(#161612,#fffaf0); --ready: light-dark(#146d48,#57c893);
  --progress: light-dark(#eab44f,#f4c160); --waiting: light-dark(#dcd9d0,#2b2e35);
  --hold: light-dark(#68418a,#bb98db); --blocked: light-dark(#97372f,#ee877c); }
:root:has(#theme-light:checked) { color-scheme: light; }
:root:has(#theme-dark:checked) { color-scheme: dark; }
* { box-sizing: border-box; }
body { margin: 0; height: 100dvh; overflow: hidden; background: var(--page); color: var(--ink);
  display: grid; grid-template-rows: auto auto minmax(0,1fr);
  font: 14px/1.35 system-ui, -apple-system, sans-serif; }
header { display: flex; flex-wrap: wrap; align-items: center; gap: .45rem 1rem; padding: .55rem .85rem;
  border-bottom: 1px solid var(--rule); background: var(--panel); }
h1 { margin: 0; font-size: 1.15rem; }
#zoom-controls { margin-left: auto; display: inline-flex; align-items: center; gap: .25rem; }
#zoom-controls button { min-width: 1.9rem; padding: .1rem .45rem; border: 1px solid var(--rule); border-radius: 4px;
  background: var(--page); cursor: pointer; }
#zoom-level { min-width: 3.2rem; text-align: right; color: var(--muted); font-variant-numeric: tabular-nums; }
a { color: var(--up); }
select, button { font: inherit; color: inherit; }
fieldset { display: inline-flex; gap: .5rem; border: 0; padding: 0; margin: 0; }
fieldset label { white-space: nowrap; }
fieldset input { accent-color: var(--up); }
.visually-hidden { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
#canvas { display: block; width: 100%; height: 100%; min-width: 0; min-height: 0; touch-action: none; }
#canvas.zoomed { cursor: grab; }
#canvas.panning { cursor: grabbing; }
#canvas text { fill: var(--ink); pointer-events: none; }
#world rect, #world path, #world line { vector-effect: non-scaling-stroke; }
.lane-head { fill: var(--lane); }
.lane:nth-child(even) .lane-head { fill: var(--lane-alt); }
.lane-meter { fill: var(--meter); }
.lane-track { fill: var(--rule); opacity: .48; }
.lane-label { font-weight: 650; font-size: 11px; }
.lane-detail, .axis-label { font-size: 10px; }
#canvas .lane-detail, #canvas .axis-label { fill: var(--muted); }
.shade { fill: var(--page); }
.divider { stroke: var(--rule); stroke-dasharray: 4 4; }
.month { stroke: var(--rule); opacity: .55; }
.tile { cursor: pointer; }
.tile rect { stroke: var(--tile-line); stroke-width: .6; }
.tile[data-status="delivered"] rect { stroke-width: .3; }
.tile.no-attempts rect { stroke-dasharray: 3 2; }
.tile[data-status="in progress"] rect, .tile[data-status="being prepared"] rect { fill: var(--progress); }
.tile[data-status="can start now"] rect { fill: var(--ready); }
.tile[data-status="waiting"] rect { fill: var(--waiting); }
.tile[data-status="on hold"] rect { fill: var(--hold); }
.tile[data-status="cannot proceed"] rect { fill: var(--blocked); }
.tile[data-status="being prepared"] rect { stroke-dasharray: 1 1; }
.tile:hover rect, .tile:focus rect, .tile.selected rect { stroke: var(--focus); stroke-width: 2; }
.tile:focus { outline: none; }
.tile.upstream rect { stroke: var(--up); stroke-width: 1.7; }
.tile.downstream rect { stroke: var(--down); stroke-width: 1.7; }
.tile.dim { opacity: .18; }
.edge { fill: none; stroke: var(--edge); opacity: .16; stroke-width: .85; pointer-events: none; }
.edge.inactive { opacity: .055; }
.edge.upstream, .edge.downstream { opacity: .94; stroke-width: 2; }
.edge.upstream { stroke: var(--up); }
.edge.downstream { stroke: var(--down); }
.name { font: 650 10.5px ui-monospace, SFMono-Regular, Menlo, monospace; }
.name.minor { font-weight: 400; }
.name.beside, .title.beside { paint-order: stroke; stroke: var(--page); stroke-width: 3px; stroke-linejoin: round; }
.leader { stroke: var(--muted); stroke-width: .8; pointer-events: none; }
.title { font: 10.5px system-ui, -apple-system, sans-serif; }
#canvas .title { fill: var(--muted); }
#canvas .name.upstream { fill: var(--up); }
#canvas .name.downstream { fill: var(--down); }
#canvas .inside[data-status="delivered"] { fill: #fff; }
#canvas .inside[data-status="in progress"], #canvas .inside[data-status="being prepared"] { fill: #241a07; }
#canvas .inside[data-status="can start now"], #canvas .inside[data-status="on hold"],
#canvas .inside[data-status="cannot proceed"] { fill: light-dark(#fff,#151316); }
#measure { visibility: hidden; }
#empty { display: grid; grid-row: 3; place-items: center; padding: 1rem; margin: 0; color: var(--muted); }
#empty[hidden], #canvas[hidden], #inspection[hidden], #zoom-controls[hidden], [hidden] { display: none; }
#map-controls { padding: .5rem .85rem; border-bottom: 1px solid var(--rule); background: var(--panel);
  height: clamp(2.7rem, 15dvh, 5.75rem); overflow: auto; }
#legend { color: var(--muted); }
#inspection { display: flex; flex-wrap: wrap; align-items: center; gap: .15rem .75rem; }
#readout, #item-title, #metrics { overflow-wrap: anywhere; min-width: 0; }
#item-title, #metrics { margin: .12rem 0 0; }
#metrics { color: var(--muted); font-size: .85em; }
#target, #unpin, #zoom-trace { white-space: nowrap; }
.up { color: var(--up); font-weight: 650; }
.down { color: var(--down); font-weight: 650; }
#hold { margin: .12rem 0; overflow-wrap: anywhere; }
@media (max-width: 650px) {
  header { gap: .3rem .6rem; padding: .4rem; }
  #zoom-controls { margin-left: 0; }
  #map-controls { padding: .35rem .4rem; font-size: .79rem; }
}
</style>
</head>
<body>
<header>
<h1>Effort map</h1>
<a href="board.html">Work board</a>
<span id="snapshot"></span>
<span id="zoom-controls" hidden>
<button type="button" id="zoom-out" aria-label="Zoom out">\N{MINUS SIGN}</button>
<button type="button" id="zoom-in" aria-label="Zoom in">+</button>
<button type="button" id="zoom-fit">Fit</button>
<span id="zoom-level" aria-live="polite">100%</span>
</span>
<label id="size-control" hidden>Size <select id="lens">
<option value="effort">Effort</option><option value="documents">Documents</option>
<option value="iterations">Iterations</option><option value="uniform">Uniform</option>
</select></label>
<fieldset><legend class="visually-hidden">Theme</legend>
<label><input id="theme-system" name="theme" type="radio" checked> System</label>
<label><input id="theme-light" name="theme" type="radio"> Light</label>
<label><input id="theme-dark" name="theme" type="radio"> Dark</label>
</fieldset>
</header>
<section id="map-controls" aria-label="Item inspection" hidden>
<div id="legend"></div>
<div id="inspection" hidden><strong id="readout"></strong>
<a id="target" hidden>Open item</a><button type="button" id="zoom-trace" hidden>Zoom to trace</button>
<button type="button" id="unpin" hidden>Clear pin</button></div>
<p id="item-title" hidden></p>
<p id="metrics" hidden></p>
<p id="hold" hidden></p>
</section>
<svg id="canvas" aria-label="Initiative lanes and dependencies" hidden>
<g id="world"></g><g id="overlay"></g><text id="measure" x="0" y="-99"></text>
</svg>
<p id="empty" hidden>No delivered or live items.</p>
<noscript><p>Enable JavaScript to open the map, or use the <a href="board.html">work board</a>.</p></noscript>
<script type="application/json" id="map-data">"""

_SCRIPT = r"""</script>
<script>
'use strict';
const ZOOM_MAX = 12;
const LIVE_WIDTH = 22;
const LIVE_HEIGHT = 12;

const data = JSON.parse(document.getElementById('map-data').textContent);
const svg = document.getElementById('canvas');
const world = document.getElementById('world');
const overlay = document.getElementById('overlay');
const measure = document.getElementById('measure');
const lens = document.getElementById('lens');
const readout = document.getElementById('readout');
const legend = document.getElementById('legend');
const inspection = document.getElementById('inspection');
const itemTitle = document.getElementById('item-title');
const metrics = document.getElementById('metrics');
const target = document.getElementById('target');
const unpin = document.getElementById('unpin');
const zoomTrace = document.getElementById('zoom-trace');
const zoomLevel = document.getElementById('zoom-level');
const hold = document.getElementById('hold');
const items = new Map(data.items.map(item => [item.item_id, item]));
const prerequisites = new Map(data.items.map(item => [item.item_id, []]));
const dependents = new Map(data.items.map(item => [item.item_id, []]));
const tiles = new Map();
const edges = [];
const view = {k: 1, x: 0, y: 0};
let scene = null;
let size = {width: 0, height: 0};
let pinned = null;
let hovered = null;
let focused = null;
let drag = null;
let suppressClick = false;
let overlayQueued = false;
let animation = 0;

const deliveredCount = data.items.filter(item => item.status === 'delivered').length;
const hasItems = items.size > 0;
document.getElementById('snapshot').textContent =
  `${deliveredCount} delivered · ${data.items.length - deliveredCount} live · ${data.dependencies.length} dependencies`;
svg.toggleAttribute('hidden', !hasItems);
document.getElementById('empty').hidden = hasItems;
document.getElementById('map-controls').hidden = !hasItems;
document.getElementById('size-control').hidden = !hasItems;
document.getElementById('zoom-controls').hidden = !hasItems;
for (const [child, parent] of data.dependencies) {
  prerequisites.get(child).push(parent);
  dependents.get(parent).push(child);
}

function element(tag, attributes = {}, content) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  if (content !== undefined) node.textContent = content;
  return node;
}

// ---- Sizing: linear share of recorded effort, landmarks, heat ----------------------------------

function sizing(lensName) {
  const shares = new Map();
  const areas = new Map();
  const landmarks = new Set();
  for (const item of data.items) {
    const size = item.sizing[lensName];
    shares.set(item.item_id, size.share);
    areas.set(item.item_id, size.area);
    if (size.landmark) landmarks.add(item.item_id);
  }
  return {shares, areas, landmarks};
}

function heat(area) {
  const position = Math.sqrt((area - 1) / (data.max_delivery_area - 1)) * 3;
  const from = Math.min(2, Math.floor(position));
  const percent = 100 * (position - from);
  return 'color-mix(in srgb, var(--heat' + (from + 1) + ') ' + percent + '%, var(--heat' + from + '))';
}

// ---- Layout at fit zoom ---------------------------------------------------------------------

function layout(width, height, sized) {
  const padding = 6;
  const left = Math.min(225, width * .23);
  const top = 20;
  const columns = [];
  const lanes = data.lanes.map(() => ({cells: new Map(), share: 0, count: 0}));
  const sizes = new Map();
  const uniform = lens.value === 'uniform';
  for (const item of data.items) {
    const delivered = item.status === 'delivered';
    const area = sized.areas.get(item.item_id);
    const w = delivered ? 10 * Math.sqrt(area) : LIVE_WIDTH;
    const h = delivered ? 5.6 * Math.sqrt(area) : LIVE_HEIGHT;
    sizes.set(item.item_id, {w, h});
    columns[item.column] = Math.max(columns[item.column] ?? 0, w);
    const cells = lanes[item.lanes[0]].cells;
    if (!cells.has(item.column)) cells.set(item.column, []);
    cells.get(item.column).push(item.item_id);
    for (const lane of item.lanes) {
      lanes[lane].share += (uniform ? 1 / data.items.length : sized.shares.get(item.item_id)) / item.lanes.length;
      lanes[lane].count++;
    }
  }

  const undatedEnd = data.delivery_periods[0]?.month === null ? data.delivery_periods[1]?.column ?? data.delivered_columns : 0;
  if (undatedEnd) {
    const used = columns.slice(0, undatedEnd).reduce((sum, width) => sum + width, 0);
    const labelWidth = textWidth('Undated', 'axis-label') + 18;
    columns[0] += Math.max(0, labelWidth - used);
  }
  const delivered = columns.slice(0, data.delivered_columns);
  const live = columns.slice(data.delivered_columns);
  const split = Boolean(delivered.length && live.length);
  const gap = Math.min(4, (width - left) / (3 * columns.length));
  const division = split ? 4 * gap : 0;
  const availableWidth = Math.max(1, width - left - padding - division - (columns.length - (split ? 2 : 1)) * gap);
  // Give each live depth an equal slot with space on both sides for branching links.
  const liveWidth = split ? Math.min(live.length * 112, availableWidth * .4) : availableWidth;
  const bounds = new Map();
  function placeColumns(demand, offset, x, budget, limit) {
    const summed = demand.reduce((sum, value) => sum + value, 0);
    demand.forEach((value, index) => {
      const colWidth = budget * value / summed;
      bounds.set(offset + index, {x, width: colWidth, scale: Math.min(limit, colWidth / value)});
      x += colWidth + gap;
    });
    return x - gap;
  }
  const deliveredEnd = placeColumns(delivered, 0, left, split ? availableWidth - liveWidth : availableWidth, 2);
  const liveStart = split ? deliveredEnd + division : left;
  placeColumns(live, data.delivered_columns, liveStart, liveWidth, 1);

  const laneGap = Math.min(5, height / (5 * lanes.length));
  const availableHeight = Math.max(1, height - top - padding - laneGap * (lanes.length - 1));
  // Every lane keeps a readable floor; above it a lane is as tall as its tallest stack. One tile
  // scale is solved so the lanes fill the height, which leaves no padding inside the busy lanes.
  const floor = Math.min(26, availableHeight * .6 / lanes.length);
  const inset = Math.min(10, floor / 3);
  const tallest = (lane, pick) => Math.max(0, ...[...lane.cells.entries()].filter(([column]) => pick(column))
    .map(([, cell]) => cell.reduce((sum, id) => sum + sizes.get(id).h + 2, 0)));
  const demand = lanes.map(lane => tallest(lane, column => column < data.delivered_columns));
  const fixed = lanes.map(lane => tallest(lane, column => column >= data.delivered_columns));
  // A deep graph keeps at least half of each slot clear. Shrink both dimensions together.
  const liveLimit = live.length ? Math.min(1, liveWidth / (2 * LIVE_WIDTH * live.length)) : 0;
  const liveScale = scale => Math.min(liveLimit, scale / .9);
  const laneHeight = (index, scale) =>
    Math.max(floor, fixed[index] * liveScale(scale) + inset, demand[index] * scale + inset);
  const filled = scale => lanes.reduce((sum, _, index) => sum + laneHeight(index, scale), 0);
  let tilesScale = 0;
  for (let step = 2; step > 1e-4; step /= 2) if (filled(tilesScale + step) <= availableHeight) tilesScale += step;
  tilesScale = Math.max(.15, Math.min(2, tilesScale));
  const spare = Math.max(0, availableHeight - filled(tilesScale)) / lanes.length;
  let y = top;
  lanes.forEach((lane, index) => {
    lane.height = laneHeight(index, tilesScale) + spare;
    lane.y = y;
    y += lane.height + laneGap;
  });

  const deliveredScale = data.delivered_columns ? Math.min(bounds.get(0).scale, 1.6 * tilesScale) : 0;
  const positions = new Map();
  function placeStack(lane, column, cell) {
    const delivered = column < data.delivered_columns;
    const scale = delivered ? tilesScale : liveScale(tilesScale);
    const stack = cell.reduce((sum, id) => sum + sizes.get(id).h + 2, 0) * scale;
    let y = lane.y + (lane.height - stack) / 2;
    for (const id of cell) {
      const box = bounds.get(column);
      const tileWidth = sizes.get(id).w * (delivered ? deliveredScale : scale);
      const tileHeight = sizes.get(id).h * scale;
      const center = (box.width - tileWidth) / 2;
      positions.set(id, {x: box.x + center, y, width: tileWidth, height: tileHeight});
      y += tileHeight + 2 * scale;
    }
  }

  const stacks = lanes.flatMap(lane => [...lane.cells.entries()].map(([column, cell]) => ({lane, column, cell})));
  stacks.sort((a, b) => a.column - b.column || a.lane.y - b.lane.y);
  for (const {lane, column, cell} of stacks) placeStack(lane, column, cell);
  function barycenter(id, lane, sweep) {
    const around = sweep === 0 ? prerequisites.get(id) : [...prerequisites.get(id), ...dependents.get(id)];
    if (!around.length) return lane.y + lane.height / 2;
    return around.reduce((sum, key) => {
      const box = positions.get(key);
      return sum + box.y + box.height / 2;
    }, 0) / around.length;
  }
  for (let sweep = 0; sweep < 4; sweep++) {
    for (const {lane, column, cell} of stacks) {
      cell.sort((a, b) => barycenter(a, lane, sweep) - barycenter(b, lane, sweep) ||
        sizes.get(b).h - sizes.get(a).h || (a < b ? -1 : a === b ? 0 : 1));
      placeStack(lane, column, cell);
    }
  }

  const months = data.delivery_periods.map(({month, column}) => ({
    month, x: bounds.get(column).x - (column ? gap / 2 : 0),
  }));
  return {positions, lanes, left, top, split, deliveredEnd, liveStart, months, ...sized};
}

// ---- World: lanes, edges and tiles, drawn once per size or lens --------------------------------

function draw() {
  const {width, height} = svg.getBoundingClientRect();
  if (width < 2 || height < 2 || !items.size) return;
  const focusBefore = document.activeElement?.dataset.item;
  const resized = width !== size.width || height !== size.height;
  if (resized) Object.assign(view, {k: 1, x: 0, y: 0});
  size = {width, height};
  svg.setAttribute('viewBox', '0 0 ' + width + ' ' + height);
  world.replaceChildren();
  tiles.clear();
  edges.length = 0;
  scene = layout(width, height, sizing(lens.value));
  const {positions, lanes, left, top, split, deliveredEnd, liveStart, months} = scene;

  lanes.forEach(lane => {
    const group = element('g', {class: 'lane'});
    group.append(element('rect', {
      class: 'lane-head', x: left - 3, y: lane.y, width: width - left - 3, height: lane.height, rx: 3,
    }));
    world.append(group);
  });
  for (const {x} of months.slice(1)) {
    world.append(element('line', {class: 'month', x1: x, x2: x, y1: top - 2, y2: height - 4}));
  }
  if (split) {
    const divider = (deliveredEnd + liveStart) / 2;
    world.append(element('line', {class: 'divider', x1: divider, x2: divider, y1: top - 4, y2: height - 4}));
  }

  const edgeGroup = element('g', {'aria-label': 'Dependency edges'});
  for (const [child, parent] of data.dependencies) {
    const from = positions.get(parent);
    const to = positions.get(child);
    const forward = to.x > from.x;
    const x1 = forward ? from.x + from.width : from.x;
    const x2 = forward ? to.x : to.x + to.width;
    const y1 = from.y + from.height / 2;
    const y2 = to.y + to.height / 2;
    const mid = (x1 + x2) / 2;
    const path = element('path', {class: 'edge', d: ['M', x1, y1, 'C', mid, y1, mid, y2, x2, y2].join(' ')});
    edgeGroup.append(path);
    edges.push({child, parent, path, x1, y1, x2, y2});
  }
  world.append(edgeGroup);

  const tileGroup = element('g', {'aria-label': 'Work items'});
  for (const item of data.items) {
    const box = positions.get(item.item_id);
    const deliveryDate = item.delivered_at ? ' · ' + item.delivered_at.slice(0, 10) : '';
    const description = item.item_id + ' · ' + item.title + ' · ' + item.status + deliveryDate;
    const tile = element('g', {class: item.without_attempts ? 'tile no-attempts' : 'tile', role: 'button',
      tabindex: 0, 'aria-label': description, 'data-item': item.item_id, 'data-status': item.status});
    tile.append(element('title', {}, description),
      element('rect', {...box, rx: 2, fill: heat(scene.areas.get(item.item_id))}));
    tile.addEventListener('pointerenter', () => { if (!drag?.moved) { hovered = item.item_id; trace(); } });
    tile.addEventListener('pointerleave', () => { if (!drag?.moved) { hovered = null; trace(); } });
    tile.addEventListener('focus', () => { focused = item.item_id; reveal(item.item_id); trace(); });
    tile.addEventListener('blur', () => { focused = null; trace(); });
    tile.addEventListener('click', event => {
      event.stopPropagation();
      if (!suppressClick) pin(item.item_id);
    });
    tile.addEventListener('keydown', event => {
      if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); pin(item.item_id); }
    });
    tileGroup.append(tile);
    tiles.set(item.item_id, tile);
  }
  world.append(tileGroup);

  const named = scene.landmarks.size;
  legend.replaceChildren();
  if (lens.value === 'uniform') {
    legend.append('Delivered tiles have equal area. ');
  } else if (named === 0) {
    legend.append('No recorded effort for this lens. ');
  } else {
    const basis = lens.value === 'documents' ? 'documents and their bytes' :
      lens.value === 'iterations' ? 'lease generations' : 'documents, their bytes and lease generations';
    legend.append('Delivered tile area reflects recorded effort from ' + basis + '. The top ' + named +
      ' account for at least half (bold where space permits). ');
  }
  if (deliveredCount < data.items.length) legend.append('Live tiles have equal size. Color shows status. ');
  if (data.items.some(item => item.without_attempts)) legend.append('Dashed tiles have no recorded attempts. ');
  legend.append('Hover or focus to trace ');
  legend.append(Object.assign(document.createElement('span'), {className: 'up', textContent: 'built on'}), ' and ');
  legend.append(Object.assign(document.createElement('span'), {className: 'down', textContent: 'unlocks'}));
  legend.append('; select a tile to pin. Scroll to zoom, drag to pan.');

  clampView();
  applyView();
  if (focusBefore) tiles.get(focusBefore)?.focus({preventScroll: true});
  trace();
}

// ---- View: zoom and pan are a transform of the world; text stays at screen size -----------------

function clampView() {
  view.k = Math.min(ZOOM_MAX, Math.max(1, view.k));
  view.x = Math.min(scene.left * (1 - view.k), Math.max(size.width * (1 - view.k), view.x));
  view.y = Math.min(scene.top * (1 - view.k), Math.max(size.height * (1 - view.k), view.y));
}

function applyView() {
  world.setAttribute('transform', `translate(${view.x} ${view.y}) scale(${view.k})`);
  svg.classList.toggle('zoomed', view.k > 1);
  zoomLevel.textContent = Math.round(view.k * 100) + '%';
  if (overlayQueued) return;
  overlayQueued = true;
  requestAnimationFrame(() => { overlayQueued = false; drawOverlay(); });
}

function zoomGoal(px, py, factor) {
  const k = Math.min(ZOOM_MAX, Math.max(1, view.k * factor));
  return {k, x: px - (px - view.x) * k / view.k, y: py - (py - view.y) * k / view.k};
}

function zoomAt(px, py, factor) {
  cancelAnimationFrame(animation);
  Object.assign(view, zoomGoal(px, py, factor));
  clampView();
  applyView();
}

function glide(goal) {
  cancelAnimationFrame(animation);
  const from = {...view};
  const started = performance.now();
  const duration = matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : 220;
  function step(now) {
    const t = duration ? Math.min(1, (now - started) / duration) : 1;
    const eased = 1 - (1 - t) ** 3;
    for (const key of ['k', 'x', 'y']) view[key] = from[key] + (goal[key] - from[key]) * eased;
    clampView();
    applyView();
    if (t < 1) animation = requestAnimationFrame(step);
  }
  animation = requestAnimationFrame(step);
}

function zoomCenter(factor) {
  const px = (scene.left + size.width) / 2;
  const py = (scene.top + size.height) / 2;
  glide(zoomGoal(px, py, factor));
}

function frame(ids) {
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (const id of ids) {
    const box = scene.positions.get(id);
    x0 = Math.min(x0, box.x); y0 = Math.min(y0, box.y);
    x1 = Math.max(x1, box.x + box.width); y1 = Math.max(y1, box.y + box.height);
  }
  // Keep room on the right of the last column for the names beside its tiles.
  const roomX = size.width - scene.left - 220;
  const roomY = size.height - scene.top - 40;
  const k = Math.min(ZOOM_MAX, Math.max(1, Math.min(roomX / Math.max(1, x1 - x0), roomY / Math.max(1, y1 - y0))));
  return {
    k,
    x: scene.left + 20 + (roomX - (x1 - x0) * k) / 2 - x0 * k,
    y: scene.top + 20 + (roomY - (y1 - y0) * k) / 2 - y0 * k,
  };
}

function chain(id) {
  return new Set([...neighbors(id, prerequisites), ...neighbors(id, dependents)]);
}

function reveal(id) {
  const box = scene.positions.get(id);
  const cx = (box.x + box.width / 2) * view.k + view.x;
  const cy = (box.y + box.height / 2) * view.k + view.y;
  if (cx > scene.left + 8 && cx < size.width - 8 && cy > scene.top + 8 && cy < size.height - 8) return;
  glide({k: view.k, x: view.x + (scene.left + size.width) / 2 - cx, y: view.y + (scene.top + size.height) / 2 - cy});
}

// ---- Overlay: names, lane column and time axis, redrawn for every view or trace change ----------

const widths = new Map();
function textWidth(text, className) {
  const key = className + '\n' + text;
  let width = widths.get(key);
  if (width === undefined) {
    measure.setAttribute('class', className);
    measure.textContent = text;
    width = measure.getComputedTextLength();
    widths.set(key, width);
  }
  return width;
}

function clip(text, className, room) {
  const full = textWidth(text, className);
  if (full <= room) return text;
  const count = Math.floor(text.length * room / full) - 1;
  return count >= 4 ? text.slice(0, count).trimEnd() + '…' : '';
}

function traced() {
  const active = pinned ?? hovered ?? focused;
  return {
    active,
    upstream: active === null ? new Set() : neighbors(active, prerequisites),
    downstream: active === null ? new Set() : neighbors(active, dependents),
  };
}

function overlaps(a, b) {
  return a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;
}

function span(x1, y1, x2, y2) {
  return {x: Math.min(x1, x2), y: Math.min(y1, y2), w: Math.abs(x1 - x2), h: Math.abs(y1 - y2)};
}

// Each dependency curve is monotone in both axes. Check its full bounds first, then short
// sections of the midpoint cubic so names can still sit between branches.
function crossesEdge(rect, {x1, y1, x2, y2}) {
  const {k, x, y} = view;
  let px = x1 * k + x, py = y1 * k + y;
  if (!overlaps(rect, span(px, py, x2 * k + x, y2 * k + y))) return false;
  for (let step = 1; step <= 16; step++) {
    const t = step / 16;
    const nx = (x1 + (x2 - x1) * t * (1.5 - 1.5 * t + t * t)) * k + x;
    const ny = (y1 + (y2 - y1) * t * t * (3 - 2 * t)) * k + y;
    if (overlaps(rect, span(px, py, nx, ny))) return true;
    px = nx;
    py = ny;
  }
  return false;
}

function drawOverlay() {
  if (!scene) return;
  const {k, x: tx, y: ty} = view;
  const {width, height} = size;
  const {positions, lanes, left, top, shares, landmarks, months} = scene;
  const {active, upstream, downstream} = traced();
  overlay.replaceChildren();

  // Try the full ID inside first, then beside the tile where it clears other names, tiles and links.
  const boxes = [];
  for (const item of data.items) {
    const box = positions.get(item.item_id);
    const screen = {id: item.item_id, x: box.x * k + tx, y: box.y * k + ty, w: box.width * k, h: box.height * k};
    if (screen.x + screen.w > left && screen.x < width && screen.y + screen.h > top && screen.y < height) boxes.push(screen);
  }
  const direct = active === null ? new Set() : new Set([...prerequisites.get(active), ...dependents.get(active)]);
  const wanted = boxes.filter(box => active !== null
    ? upstream.has(box.id) || downstream.has(box.id)
    : items.get(box.id).status !== 'delivered' || landmarks.has(box.id) || box.h >= 15);
  const rank = id => active !== null
    ? (id === active ? 0 : direct.has(id) ? 1 : 2)
    : (items.get(id).status !== 'delivered' ? 0 : landmarks.has(id) ? 1 : 2);
  wanted.sort((a, b) => rank(a.id) - rank(b.id) || shares.get(b.id) - shares.get(a.id) || (a.id < b.id ? -1 : 1));
  const taken = [];
  const routes = edges.filter(edge => !edge.path.classList.contains('inactive'));
  function free(rect, self) {
    if (rect.x < left + 2 || rect.x + rect.w > width - 2 || rect.y < top + 1 || rect.y + rect.h > height - 1) return false;
    if (taken.some(other => overlaps(rect, other)) || boxes.some(box => box.id !== self && overlaps(rect, box))) return false;
    const clearance = {x: rect.x - 3, y: rect.y - 3, w: rect.w + 6, h: rect.h + 6};
    return !routes.some(route => crossesEdge(clearance, route));
  }
  const names = element('g', {'aria-hidden': 'true'});
  function write(text, className, x, y, item) {
    const tone = item.item_id === active ? '' : upstream.has(item.item_id) ? ' upstream' :
      downstream.has(item.item_id) ? ' downstream' : '';
    const ordinaryName = active === null && !landmarks.has(item.item_id) &&
      (className === 'name beside' || (className === 'name inside' && item.status === 'delivered'));
    names.append(element('text', {x, y, class: className + (className.includes('beside') ? tone : '') +
      (ordinaryName ? ' minor' : ''),
      'data-status': item.status, 'dominant-baseline': 'central'}, text));
  }
  for (const box of wanted) {
    const item = items.get(box.id);
    const mid = box.y + box.h / 2;
    const nameWidth = textWidth(box.id, 'name');
    const start = Math.max(box.x, left) + 4;
    const room = Math.min(width, box.x + box.w) - start - 4;
    const inside = nameWidth <= room && box.h >= 13 && mid >= top + 7 && mid <= height - 7;
    if (inside) {
      const twoLines = k >= 2.5 && box.h >= 28 && room >= 110 && mid >= top + 14 && mid <= height - 14;
      write(box.id, 'name inside', start, twoLines ? mid - 6.5 : mid, item);
      const title = twoLines ? clip(item.title, 'title', room) : '';
      if (title) write(title, 'title inside', start, mid + 7, item);
      continue;
    }
    const right = box.x + box.w;
    const spots = [{x: right + 4, y: mid - 6, side: 'right'}, {x: box.x - 4 - nameWidth, y: mid - 6}];
    for (const row of [0, 1, 2, 3, 4]) {
      for (const x of [box.x, right - nameWidth, box.x + (box.w - nameWidth) / 2]) {
        spots.push({x, y: box.y - 13 - 12 * row, leader: row > 0}, {x, y: box.y + box.h + 1 + 12 * row, leader: row > 0});
      }
    }
    for (const shift of [-12, 12, -24, 24, -36, 36]) {
      spots.push({x: right + 9, y: mid - 6 + shift, leader: true}, {x: box.x - 9 - nameWidth, y: mid - 6 + shift, leader: true});
    }
    let spot;
    for (const candidate of spots) {
      if (!free({...candidate, w: nameWidth, h: 12}, box.id)) continue;
      if (!candidate.leader) {
        spot = candidate;
        break;
      }
      // Check the route to a distant name too, so its leader cannot run through another tile.
      const x1 = Math.min(candidate.x + nameWidth, Math.max(candidate.x, box.x + box.w / 2));
      const y1 = Math.min(candidate.y + 11, Math.max(candidate.y + 1, mid));
      const x2 = Math.min(right, Math.max(box.x, x1));
      const y2 = Math.min(box.y + box.h, Math.max(box.y, y1));
      const route = span(x1, y1, x2, y2);
      if (!free(route, box.id)) continue;
      taken.push(route);
      names.append(element('line', {class: 'leader', x1, y1, x2, y2}));
      spot = candidate;
      break;
    }
    if (!spot) continue;
    taken.push({x: spot.x - 2, y: spot.y, w: nameWidth + 4, h: 12});
    write(box.id, 'name beside', spot.x, spot.y + 6, item);
    if (k < 2.5 || spot.side !== 'right') continue;
    for (const limit of [72, 44, 26]) {
      const title = item.title.length > limit ? item.title.slice(0, limit - 1).trimEnd() + '…' : item.title;
      const rect = {x: spot.x, y: spot.y + 12, w: textWidth(title, 'title'), h: 12};
      if (free(rect, box.id)) {
        taken.push(rect);
        write(title, 'title beside', rect.x, rect.y + 6, item);
        break;
      }
    }
  }
  overlay.append(names);

  // Lane column, pinned on the left. A lane's label follows the visible part of its lane.
  overlay.append(element('rect', {class: 'shade', x: 0, y: 0, width: left - 3, height}));
  overlay.append(element('rect', {class: 'shade', x: 0, y: 0, width, height: top - 2}));
  const labelWidth = left - 14;
  lanes.forEach((lane, index) => {
    const y0 = Math.max(top, lane.y * k + ty);
    const y1 = Math.min(height, (lane.y + lane.height) * k + ty);
    if (y1 - y0 < 12 || labelWidth <= 15) return;
    const name = data.lanes[index].label;
    const detail = lane.count + ' · ' + (100 * lane.share).toFixed(1) + '%';
    const full = y1 - y0 >= 26;
    const mid = full ? Math.min(y1 - 16, Math.max(y0 + 14, (lane.y + lane.height / 2) * k + ty)) : (y0 + y1) / 2;
    const basis = lens.value === 'uniform' ? ' of items' : ' of recorded effort';
    const group = element('g', {'aria-label': name + ' · ' + lane.count + ' items · ' +
      (100 * lane.share).toFixed(1) + '%' + basis});
    group.append(element('text', {x: 7, y: full ? mid - 7 : mid, class: 'lane-label', 'dominant-baseline': 'central'},
      clip(full ? name : name + ' · ' + detail, 'lane-label', labelWidth)));
    if (full) {
      group.append(element('text', {x: 7, y: mid + 6, class: 'lane-detail', 'dominant-baseline': 'central'}, detail));
      const bar = labelWidth * .8;
      group.append(element('rect', {class: 'lane-track', x: 7, y: mid + 13, width: bar, height: 2, rx: 1}));
      group.append(element('rect', {class: 'lane-meter', x: 7, y: mid + 13, width: bar * lane.share, height: 2, rx: 1}));
    }
    overlay.append(group);
  });

  // Time axis, pinned on top: one label per month, the current month held at the left edge.
  const end = scene.split ? scene.deliveredEnd * k + tx : width;
  const liveAt = Math.max(left, scene.liveStart * k + tx);
  const ticks = months.map(({month, x}) => ({month, x: x * k + tx}));
  let year = null;
  ticks.forEach((tick, index) => {
    const next = ticks[index + 1]?.x ?? end;
    const at = Math.max(left, tick.x) + 3;
    const room = Math.min(next, end, scene.split ? liveAt : width) - at - 6;
    if (next <= left || at > width) return;
    const tickYear = tick.month?.slice(0, 4);
    const date = tick.month === null ? null : new Date(tick.month + '-01T00:00:00Z');
    const short = date === null ? 'Undated' : date.toLocaleString('en', {month: 'short', timeZone: 'UTC'});
    const long = tickYear ? short + ' ' + tickYear : short;
    const text = year !== tickYear && textWidth(long, 'axis-label') <= room ? long :
      textWidth(short, 'axis-label') <= room ? short : '';
    if (!text) return;
    if (tickYear && text === long) year = tickYear;
    overlay.append(element('text', {x: at, y: 9, class: 'axis-label', 'dominant-baseline': 'central'}, text));
  });
  if (deliveredCount < data.items.length && liveAt < width - 30) {
    overlay.append(element('text', {x: liveAt + 3, y: 9, class: 'axis-label', 'dominant-baseline': 'central'},
      clip('Live · dependency order', 'axis-label', width - liveAt - 8)));
  }
}

// ---- Trace and inspection ----------------------------------------------------------------------

function neighbors(start, graph) {
  const result = new Set([start]);
  const pending = [start];
  while (pending.length) {
    for (const next of graph.get(pending.pop())) {
      if (!result.has(next)) { result.add(next); pending.push(next); }
    }
  }
  return result;
}

function showHold(parts) {
  hold.replaceChildren();
  hold.hidden = !parts.length;
  for (const part of parts) {
    if (part.kind === 'text') {
      hold.append(part.text);
    } else {
      const link = document.createElement('a');
      const id = encodeURIComponent(part.item_id);
      link.href = part.on_board ? `board.html#item-${id}` : `items/${id}.md`;
      link.textContent = part.item_id;
      hold.append(link);
    }
  }
}

function trace() {
  const {active, upstream, downstream} = traced();
  for (const [id, tile] of tiles) {
    tile.classList.toggle('selected', active === id);
    tile.classList.toggle('upstream', active !== id && upstream.has(id));
    tile.classList.toggle('downstream', active !== id && downstream.has(id));
    tile.classList.toggle('dim', active !== null && !upstream.has(id) && !downstream.has(id));
    tile.setAttribute('aria-pressed', String(pinned === id));
  }
  for (const {child, parent, path} of edges) {
    const up = upstream.has(child) && upstream.has(parent);
    const down = downstream.has(child) && downstream.has(parent);
    path.classList.toggle('upstream', up);
    path.classList.toggle('downstream', down);
    path.classList.toggle('inactive', active !== null && !up && !down);
  }
  const item = items.get(active);
  unpin.hidden = pinned === null;
  zoomTrace.hidden = pinned === null;
  target.hidden = !item;
  legend.hidden = Boolean(item);
  inspection.hidden = !item;
  itemTitle.hidden = !item;
  metrics.hidden = !item;
  showHold(item?.hold ?? []);
  drawOverlay();
  if (!item) {
    target.removeAttribute('href');
    return;
  }
  readout.textContent = item.item_id + ' · ' + item.status + ' · ' +
    item.lanes.map(index => data.lanes[index].label).join(', ');
  itemTitle.textContent = item.title;
  const portion = scene.shares.get(item.item_id);
  const basis =
    `${item.attempts} attempts · ${item.artifacts} documents (${(item.artifact_bytes / 1000000).toFixed(1)} MB) · ` +
    `${item.checkpoints} checkpoints` +
    (item.status === 'delivered' ? ` · ${item.lease_generations} lease generations` : '');
  metrics.textContent = basis + (portion ? ` · ${(100 * portion).toFixed(1)}% of recorded effort` : '') +
    ` · ${item.definition_revisions} revisions · ${upstream.size - 1} built on · ${downstream.size - 1} unlocks`;
  metrics.title = metrics.textContent;
  target.href = item.target;
}

function pin(id) {
  pinned = pinned === id ? null : id;
  trace();
}

// ---- Input -------------------------------------------------------------------------------------

svg.addEventListener('wheel', event => {
  event.preventDefault();
  const bounds = svg.getBoundingClientRect();
  const delta = event.deltaY * (event.deltaMode === 1 ? 16 : 1);
  zoomAt(event.clientX - bounds.left, event.clientY - bounds.top, Math.exp(-delta * (event.ctrlKey ? .01 : .0018)));
}, {passive: false});
svg.addEventListener('pointerdown', event => {
  if (event.button !== 0) return;
  drag = {pointer: event.pointerId, px: event.clientX, py: event.clientY, x: view.x, y: view.y, moved: false};
});
svg.addEventListener('pointermove', event => {
  if (!drag || event.pointerId !== drag.pointer) return;
  const dx = event.clientX - drag.px;
  const dy = event.clientY - drag.py;
  if (!drag.moved) {
    if (Math.hypot(dx, dy) < 4) return;
    drag.moved = true;
    cancelAnimationFrame(animation);
    svg.setPointerCapture(event.pointerId);
    svg.classList.add('panning');
    if (hovered !== null) { hovered = null; trace(); }
  }
  view.x = drag.x + dx;
  view.y = drag.y + dy;
  clampView();
  applyView();
});
function endDrag() {
  if (drag?.moved) {
    suppressClick = true;
    setTimeout(() => { suppressClick = false; }, 0);
    svg.classList.remove('panning');
  }
  drag = null;
}
svg.addEventListener('pointerup', endDrag);
svg.addEventListener('pointercancel', endDrag);
svg.addEventListener('dblclick', event => {
  if (event.target.closest('.tile')) return;
  const bounds = svg.getBoundingClientRect();
  const px = event.clientX - bounds.left;
  const py = event.clientY - bounds.top;
  glide(zoomGoal(px, py, 2));
});
svg.addEventListener('click', () => { if (!suppressClick && pinned !== null) pin(pinned); });
unpin.addEventListener('click', () => { if (pinned !== null) pin(pinned); });
zoomTrace.addEventListener('click', () => {
  if (pinned !== null) glide(frame(chain(pinned)));
});
document.getElementById('zoom-in').addEventListener('click', () => zoomCenter(1.6));
document.getElementById('zoom-out').addEventListener('click', () => zoomCenter(1 / 1.6));
document.getElementById('zoom-fit').addEventListener('click', () => glide({k: 1, x: 0, y: 0}));
document.addEventListener('keydown', event => {
  if (event.target.closest?.('select, input, a, button') || event.metaKey || event.ctrlKey || event.altKey) return;
  const step = 80;
  if (event.key === 'Escape' && pinned !== null) pin(pinned);
  else if (event.key === '+' || event.key === '=') zoomCenter(1.6);
  else if (event.key === '-') zoomCenter(1 / 1.6);
  else if (event.key === '0') glide({k: 1, x: 0, y: 0});
  else if (event.key === 'ArrowLeft') glide({k: view.k, x: view.x + step, y: view.y});
  else if (event.key === 'ArrowRight') glide({k: view.k, x: view.x - step, y: view.y});
  else if (event.key === 'ArrowUp') glide({k: view.k, x: view.x, y: view.y + step});
  else if (event.key === 'ArrowDown') glide({k: view.k, x: view.x, y: view.y - step});
  else return;
  event.preventDefault();
});
lens.addEventListener('change', draw);
new ResizeObserver(draw).observe(svg);
</script>
</body>
</html>
"""
