'use strict';

const NODE_COLORS = {
  directory: ['Directory', '#6fa4ff'],
  operation: ['Operation', '#54dfc2'],
  endpoint: ['Endpoint', '#b7a4ff'],
  data: ['Data', '#f4c278'],
  test: ['Test', '#ff9bac'],
  deployment: ['Deployment', '#96d891'],
  code: ['Code', '#a8bedc'],
};

function nodeKind(node) {
  if (node.type === 'directory' || node.type === 'operation' || node.type === 'endpoint') {
    return node.type;
  }
  if (['sqlite_table', 'state_file', 'config_key', 'config_file'].includes(node.type)) return 'data';
  if (/(^|\/)(tests?|e2e|__tests__)(\/|$)|(^|\/)test_|\.test\.[^/]+$/.test(node.path)) return 'test';
  if (['unit', 'script', 'image', 'service', 'directive', 'command'].includes(node.type)) {
    return 'deployment';
  }
  return 'code';
}

function edgeRank(edge) {
  if (/^(queues_operation|operation_|rpc_|handles|calls_api)/.test(edge.type)) return 0;
  if (['reads', 'writes', 'defines', 'tests', 'requires', 'activates', 'starts'].includes(edge.type)) {
    return 1;
  }
  return edge.type === 'imports' ? 3 : 2;
}

function bundleRelationships(edges) {
  const bundles = new Map();
  for (const edge of edges) {
    const key = JSON.stringify([edge.src_id, edge.dst_id, edge.type, edge.confidence]);
    if (!bundles.has(key)) bundles.set(key, []);
    bundles.get(key).push(edge);
  }
  return [...bundles.values()].map(occurrences => occurrences.length === 1
    ? occurrences[0] : { ...occurrences[0], occurrences });
}

function groupsFor(nodes, edges) {
  const dirs = new Map();
  for (const node of nodes) {
    const slash = node.path.indexOf('/');
    const key = slash === -1 ? '.' : node.path.slice(0, slash);
    if (!dirs.has(key)) dirs.set(key, []);
    dirs.get(key).push(node.id);
  }
  const sorted = [...dirs].sort((a, b) => b[1].length - a[1].length || a[0].localeCompare(b[0]));
  const visible = sorted.slice(0, 10);
  if (sorted.length > 10) visible.push(['*', sorted.slice(10).flatMap(([, ids]) => ids)]);
  const owners = new Map();
  const groups = new Map();
  for (const [key, ids] of visible) {
    const id = 'dir:' + key;
    const name = key === '.' ? 'Project root' : key === '*' ? 'Other directories' : key + '/';
    const directory = {
      id, key, name, path: name, qualified_name: name, type: 'directory',
      members: new Set(ids), internal: 0,
    };
    groups.set(id, directory);
    for (const member of ids) owners.set(member, directory);
  }
  const links = new Map();
  for (const edge of edges) {
    const from = owners.get(edge.src_id);
    const to = owners.get(edge.dst_id);
    if (from === to) {
      from.internal++;
      continue;
    }
    const id = JSON.stringify([from.id, to.id]);
    if (!links.has(id)) links.set(id, {
      id, src_id: from.id, dst_id: to.id, type: 'directory links',
      count: 0, inferred: 0, confidence: 'aggregate',
    });
    const link = links.get(id);
    link.count++;
    if (edge.confidence === 'heuristic') link.inferred++;
  }
  return { groups, links: [...links.values()] };
}

class CodeTopology {
  constructor(nodes, edges) {
    this.nodes = new Map(nodes.map(node => [node.id, node]));
    this.incoming = new Map();
    this.outgoing = new Map();
    for (const edge of edges) {
      for (const [map, id] of [[this.incoming, edge.dst_id], [this.outgoing, edge.src_id]]) {
        if (!map.has(id)) map.set(id, []);
        map.get(id).push(edge);
      }
    }
    for (const map of [this.incoming, this.outgoing]) {
      for (const links of map.values()) links.sort(
        (a, b) => edgeRank(a) - edgeRank(b) || a.id - b.id
      );
    }
    const { groups, links } = groupsFor(nodes, edges);
    this.groups = groups;
    this.groupLinks = links;
    this.edgeLimit = 200;
  }

  around(id, direction, kind) {
    const links = [];
    if (direction !== 'out') {
      for (const edge of this.incoming.get(id) || []) {
        if (!kind || edge.type === kind) links.push({ edge, other: edge.src_id, side: -1 });
      }
    }
    if (direction !== 'in') {
      for (const edge of this.outgoing.get(id) || []) {
        if (!kind || edge.type === kind) links.push({ edge, other: edge.dst_id, side: 1 });
      }
    }
    links.sort((a, b) => edgeRank(a.edge) - edgeRank(b.edge) || a.edge.id - b.edge.id);
    return links;
  }

  overview() {
    const nodes = [...this.groups.values()].map((node, i, entries) => {
      const angle = 2 * Math.PI * i / entries.length - Math.PI / 2;
      const radius = Math.max(175, entries.length * 38);
      return {
        ...node, x: entries.length === 1 ? 0 : Math.cos(angle) * radius,
        y: entries.length === 1 ? 0 : Math.sin(angle) * radius * .65,
        radius: Math.min(25, 16 + Math.log2(node.members.size + 1)),
      };
    });
    return { nodes, edges: this.groupLinks, hiddenNodes: 0, hiddenEdges: 0 };
  }

  directory(group, { kind, limit }) {
    const members = [...group.members].map(id => ({
      id, degree: this.around(id, 'both', kind).length,
    })).sort((a, b) => b.degree - a.degree || a.id - b.id);
    const count = Math.min(members.length, limit);
    const columns = Math.max(1, Math.ceil(Math.sqrt(count * 1.4)));
    const shown = members.slice(0, count).map(({ id }, index) => ({
      ...this.nodes.get(id), x: (index % columns) * 167, y: Math.floor(index / columns) * 106,
      radius: 11,
    }));
    return this.scene(shown, 'both', kind, members.length - count);
  }

  neighborhood(root, { direction, kind, depth, limit }) {
    const layers = new Map([[root.id, 0]]);
    const children = new Set();
    const traversed = new Map();
    let frontier = [root.id];
    for (let distance = 1; distance <= depth && frontier.length; distance++) {
      const next = [];
      for (const id of frontier) {
        for (const { edge, other, side } of this.around(id, direction, kind)) {
          traversed.set(edge.id, edge);
          if (layers.has(other)) continue;
          if (layers.size >= limit) {
            children.add(other);
            continue;
          }
          layers.set(other, (Math.sign(layers.get(id)) || side) * distance);
          next.push(other);
        }
      }
      frontier = next;
    }
    const byLayer = new Map();
    for (const [id, layer] of layers) {
      if (!byLayer.has(layer)) byLayer.set(layer, []);
      byLayer.get(layer).push(id);
    }
    const scene = [{ ...root, x: 0, y: 0, radius: 19 }];
    for (const side of [-1, 1]) {
      let column = 0;
      for (let distance = 1; distance <= depth; distance++) {
        const ids = byLayer.get(side * distance) || [];
        for (let start = 0; start < ids.length; start += 7) {
          column++;
          const batch = ids.slice(start, start + 7);
          batch.forEach((id, i) => scene.push({
            ...this.nodes.get(id), x: side * column * 195,
            y: (i - (batch.length - 1) / 2) * 87, radius: distance === 1 ? 13 : 10,
          }));
        }
      }
    }
    return this.scene(scene, direction, kind, children.size, root.id, traversed);
  }

  scene(nodes, direction, kind, hiddenNodes, root, traversed) {
    const ids = new Set(nodes.map(node => node.id));
    const chosen = new Map();
    if (traversed && direction !== 'both') {
      for (const edge of traversed.values()) {
        if (ids.has(edge.src_id) && ids.has(edge.dst_id)) chosen.set(edge.id, edge);
      }
    } else {
      for (const node of nodes) {
        for (const { edge, other } of this.around(node.id, direction, kind)) {
          if (ids.has(other)) chosen.set(edge.id, edge);
        }
      }
    }
    const order = edge => Number(edge.src_id !== root && edge.dst_id !== root);
    const edges = bundleRelationships([...chosen.values()].sort(
      (a, b) => order(a) - order(b) || edgeRank(a) - edgeRank(b) || a.id - b.id
    ));
    return {
      nodes, edges: edges.slice(0, this.edgeLimit), hiddenNodes,
      hiddenEdges: Math.max(0, edges.length - this.edgeLimit),
    };
  }
}
