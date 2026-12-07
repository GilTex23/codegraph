'use strict';

(() => {
  const $ = id => document.getElementById(id);
  const { project, nodes, edges, operations, focus } = JSON.parse($('snapshot').textContent);
  const data = new CodeTopology(nodes, edges);
  const qualified = new Map(nodes.map(node => [node.qualified_name, node]));
  const searchable = nodes.map(node => ({
    node, name: node.name.toLowerCase(), full: node.qualified_name.toLowerCase(),
    path: node.path.toLowerCase(),
  }));
  const types = [...new Set(edges.map(edge => edge.type))].sort();
  const pageSize = 32;
  const maxNodes = 104;
  let scope = null;
  let scene = null;
  let mode = 'graph';
  let limit = pageSize;
  let activeStage = null;

  function element(tag, value = '', className = '') {
    const node = document.createElement(tag);
    node.textContent = value;
    node.className = className;
    return node;
  }

  function button(value, className, action) {
    const node = element('button', value, className);
    node.type = 'button';
    node.addEventListener('click', action);
    return node;
  }

  function location(record, path = 'path', line = 'line') {
    if (!record[path]) return '';
    return record[line] ? `${record[path]}:${record[line]}` : record[path];
  }

  function endpoint(id) {
    return data.nodes.get(id) || data.groups.get(id);
  }

  function relationLabel(edge) {
    if (edge.count) return `${edge.count.toLocaleString()} links`;
    const type = edge.type.replaceAll('_', ' ');
    return edge.occurrences ? `${type} ×${edge.occurrences.length}` : type;
  }

  function inspect(title, entries, action, reveal = false) {
    const box = $('inspector');
    box.replaceChildren(element('h2', title));
    const fields = element('dl');
    for (const [label, value] of entries) {
      if (value !== '' && value !== null && value !== undefined) {
        fields.append(element('dt', label), element('dd', String(value), 'mono'));
      }
    }
    if (fields.childElementCount) box.append(fields);
    if (action) box.append(button(action[0], '', action[1]));
    if (reveal && matchMedia('(max-width: 1160px)').matches) {
      box.scrollIntoView({ block: 'nearest' });
    }
  }

  function emptyInspector() {
    $('inspector').replaceChildren(
      element('h2', 'Inspector'),
      element('p', 'Select a node or arrow to inspect the relationship.', 'muted'),
    );
  }

  function inspectMark(mark, reveal = true) {
    if (activeStage) activeStage.setAttribute('aria-pressed', 'false');
    activeStage = null;
    surface.select(mark);
    if (!mark) {
      emptyInspector();
      return;
    }
    if (mark.node) {
      const { node } = mark;
      if (node.type === 'directory') {
        inspect(node.name, [
          ['Indexed nodes', node.members.size.toLocaleString()],
          ['Internal links', node.internal.toLocaleString()],
        ], ['Open directory', () => open(node)], reveal);
      } else {
        const action = scope?.id === node.id ? null : ['Focus graph', () => open(node)];
        inspect(node.name, [
          ['Symbol', node.qualified_name], ['Kind', node.type], ['Definition', location(node)],
          ['Incoming', (data.incoming.get(node.id) || []).length],
          ['Outgoing', (data.outgoing.get(node.id) || []).length],
        ], action, reveal);
      }
      return;
    }
    const { edge } = mark;
    const from = endpoint(edge.src_id);
    const to = endpoint(edge.dst_id);
    if (edge.count) {
      inspect('Directory links', [
        ['From', from.name], ['To', to.name], ['Resolved relationships', edge.count],
        ['Heuristic relationships', edge.inferred],
      ], ['Open destination', () => open(to)], reveal);
    } else inspectRelationship(edge, edge, reveal);
  }

  function inspectRelationship(bundle, edge, reveal) {
    inspect('Relationship', [
      ['From', endpoint(edge.src_id).qualified_name], ['To', endpoint(edge.dst_id).qualified_name],
      ['Kind', relationLabel(bundle)], ['Confidence', edge.confidence],
      ['Evidence location', location(edge)], ['Basis', edge.evidence], ['Condition', edge.condition],
    ], null, reveal);
    if (!bundle.occurrences) return;
    const group = element('div', '', 'occurrences');
    group.append(element('h3', 'Evidence locations'));
    bundle.occurrences.forEach((occurrence, i) => {
      const item = button(location(occurrence) || `Relationship ${i + 1}`, 'link-button',
        () => {
          inspectRelationship(bundle, occurrence, false);
          $('inspector').querySelector('.occurrences button[aria-pressed="true"]')?.focus({
            preventScroll: true,
          });
        });
      item.setAttribute('aria-pressed', String(edge.id === occurrence.id));
      group.append(item);
    });
    $('inspector').append(group);
  }

  const surface = new CodeCanvas($('canvas'), {
    inspect: inspectMark,
    open,
    scale: zoom => { $('zoom-level').value = Math.round(zoom * 100) + '%'; },
    hover: mark => {
      const tooltip = $('hover');
      tooltip.hidden = !mark;
      tooltip.textContent = mark?.node?.qualified_name || (mark?.edge ? relationLabel(mark.edge) : '');
    },
  });

  function matches(query) {
    if (!query) {
      if (scope?.type === 'directory') {
        return scene.nodes.map(node => data.nodes.get(node.id));
      }
      return [...data.groups.values(), ...nodes.filter(node => node.type === 'operation')];
    }
    const exact = [];
    const related = [];
    for (const item of searchable) {
      if (item.name === query || item.full === query) exact.push(item.node);
      else if (item.full.includes(query) || item.path.includes(query)) related.push(item.node);
    }
    return exact.concat(related);
  }

  function renderSearch() {
    const query = $('search').value.trim().toLowerCase();
    const entries = matches(query);
    $('result-status').textContent = query
      ? `${Math.min(24, entries.length)} of ${entries.length} matches`
      : scope?.type === 'directory' ? 'Symbols in view' : 'Directories and operations';
    $('results').replaceChildren();
    for (const item of entries.slice(0, 24)) {
      const result = button(item.name, 'result', () => open(item));
      if (item.id === scope?.id) result.setAttribute('aria-current', 'true');
      if (item.type !== 'directory') result.title = location(item);
      result.append(element('small', item.type === 'directory'
        ? `${item.members.size} nodes` : `${item.type} · ${item.path.split('/').at(-1)}:${item.line}`));
      $('results').append(result);
    }
  }

  function renderConnections() {
    const destination = $('connections');
    destination.replaceChildren();
    const vertices = element('section', '', 'connections-section');
    vertices.append(element('h3', `Nodes (${scene.nodes.length})`));
    for (const node of scene.nodes) {
      const row = element('div', '', 'connection-row');
      row.append(button(node.name, 'link-button', () => inspectMark({ node })));
      row.append(button(node.type === 'directory' ? 'Open directory' : 'Focus', '', () => open(node)));
      vertices.append(row);
    }
    destination.append(vertices);
    const links = element('section', '', 'connections-section');
    links.append(element('h3', `Relationships (${scene.edges.length})`));
    for (const edge of scene.edges) {
      const label = `${endpoint(edge.src_id).name} → ${endpoint(edge.dst_id).name} · ${relationLabel(edge)}`;
      links.append(button(label, `link-button ${edge.confidence}`, () => inspectMark({ edge })));
    }
    destination.append(links);
  }

  function renderStages() {
    const steps = operations[scope?.id] || [];
    const panel = $('operation');
    panel.hidden = !steps.length;
    panel.open = false;
    const stages = $('stages');
    stages.replaceChildren();
    if (!steps.length) return;
    const groups = [
      ['Operation path', steps.filter(step => !['reads', 'writes', 'tests'].includes(step.type))],
      ['Data access', steps.filter(step => step.type === 'reads' || step.type === 'writes')],
      ['Test references', steps.filter(step => step.type === 'tests')],
    ];
    for (const [name, items] of groups) {
      if (!items.length) continue;
      const group = element('section', '', 'stage-group');
      group.append(element('h3', name));
      for (const step of items) {
        const item = button(step.label, `stage ${step.confidence}`, () => {
          surface.select(null);
          if (activeStage) activeStage.setAttribute('aria-pressed', 'false');
          activeStage = item;
          item.setAttribute('aria-pressed', 'true');
          const target = qualified.get(step.qualified_name);
          inspect(step.label, [
            ['Target', step.qualified_name], ['Definition', location(step, 'path', 'line_start')],
            ['Evidence location', location(step, 'evidence_path')],
            ['Basis', step.evidence], ['Condition', step.condition], ['Confidence', step.confidence],
          ], target && ['Focus graph', () => open(target)], true);
        });
        item.setAttribute('aria-pressed', 'false');
        item.append(element('small', step.type === 'rpc_socket' ? step.dst_name : step.name));
        group.append(item);
      }
      stages.append(group);
    }
  }

  function renderScene() {
    const settings = {
      direction: $('direction').value, depth: Number($('depth').value),
      kind: $('relation').value, limit,
    };
    const directory = scope?.type === 'directory';
    if (!scope) scene = data.overview();
    else if (directory) scene = data.directory(scope, settings);
    else scene = data.neighborhood(scope, settings);
    document.body.classList.toggle('overview', !scope);
    $('scope-name').textContent = scope?.qualified_name || 'Project overview';
    const units = scope ? 'nodes' : 'directories';
    let stats = `${scene.nodes.length} ${units} · ${scene.edges.length} ${scope ? 'links' : 'directory links'}`;
    if (scene.hiddenNodes) stats += ` · ${scene.hiddenNodes} more nodes`;
    if (scene.hiddenEdges) stats += ` · ${scene.hiddenEdges} more links`;
    $('scope-stats').textContent = stats;
    $('toolbar').hidden = !scope;
    $('direction-label').hidden = directory;
    $('depth-label').hidden = directory;
    $('show-more').hidden = !scene.hiddenNodes || limit >= maxNodes;
    $('empty').hidden = scene.nodes.length !== 0;
    $('canvas-help').textContent = scope
      ? 'Drag to move, scroll or pinch to zoom. Dashed arrows are heuristic. Repeated links share an arrow.'
      : 'Open a directory to explore its symbols. Thicker arrows represent more relationships.';
    const kinds = new Set(scene.nodes.map(nodeKind));
    $('legend').replaceChildren();
    for (const [kind, [name, color]] of Object.entries(NODE_COLORS)) {
      if (!kinds.has(kind)) continue;
      const key = element('li');
      const swatch = element('span');
      swatch.style.setProperty('--swatch', color);
      key.append(swatch, document.createTextNode(name));
      $('legend').append(key);
    }
    const initial = scope && !directory ? { node: scope } : null;
    surface.setScene(scene, initial?.node.id, initial);
    inspectMark(initial, false);
    if (mode === 'list') renderConnections();
    renderSearch();
  }

  function setMode(next) {
    mode = surface.ctx ? next : 'list';
    $('board').hidden = mode !== 'graph';
    $('connections').hidden = mode !== 'list';
    $('key').hidden = mode !== 'graph';
    $('graph-mode').setAttribute('aria-pressed', String(mode === 'graph'));
    $('list-mode').setAttribute('aria-pressed', String(mode === 'list'));
    if (mode === 'graph') surface.resize();
    else if (scene) renderConnections();
  }

  function store(push) {
    const state = new URLSearchParams();
    if (scope?.type === 'directory') state.set('directory', scope.key);
    else if (scope) {
      state.set('node', scope.qualified_name);
      state.set('id', scope.id);
    }
    else state.set('view', 'project');
    if (scope) {
      if ($('direction').value !== 'both') state.set('direction', $('direction').value);
      if ($('depth').value !== '1') state.set('depth', $('depth').value);
      if ($('relation').value) state.set('relation', $('relation').value);
    }
    if (mode === 'list') state.set('mode', 'list');
    const hash = '#' + state.toString();
    if (hash === window.location.hash) return;
    history[push ? 'pushState' : 'replaceState'](null, '', hash);
  }

  function open(node) {
    scope = node || null;
    limit = pageSize;
    $('relation').value = '';
    $('depth').value = '1';
    $('direction').value = 'both';
    $('search').value = '';
    renderScene();
    renderStages();
    store(true);
  }

  function restore() {
    const params = new URLSearchParams(window.location.hash.slice(1));
    const savedNode = data.nodes.get(Number(params.get('id')));
    const name = params.get('node');
    let target = savedNode && savedNode.qualified_name === name
      ? savedNode : qualified.get(name) || data.groups.get('dir:' + params.get('directory'));
    if (!window.location.hash && focus) target = qualified.get(focus) ||
      matches(focus.toLowerCase()).find(node => node.name.toLowerCase() === focus.toLowerCase());
    scope = target || null;
    limit = pageSize;
    const direction = params.get('direction');
    $('direction').value = ['in', 'out'].includes(direction) ? direction : 'both';
    const depth = params.get('depth');
    $('depth').value = ['2', '3'].includes(depth) ? depth : '1';
    const relation = params.get('relation');
    $('relation').value = types.includes(relation) ? relation : '';
    $('search').value = '';
    setMode(params.get('mode') === 'list' ? 'list' : 'graph');
    renderScene();
    renderStages();
  }

  $('project').textContent = `${project} · ${nodes.length.toLocaleString()} nodes`;
  $('relation').append(new Option('All relationships', ''));
  for (const kind of types) $('relation').append(new Option(kind.replaceAll('_', ' '), kind));
  $('graph-mode').disabled = !surface.ctx;
  $('search').addEventListener('input', renderSearch);
  $('search').addEventListener('keydown', event => {
    if (event.key === 'Enter') $('results').firstElementChild?.click();
  });
  $('project-view').addEventListener('click', () => open(null));
  for (const name of ['direction', 'depth', 'relation']) {
    $(name).addEventListener('change', () => { renderScene(); store(false); });
  }
  $('show-more').addEventListener('click', () => {
    limit = Math.min(maxNodes, limit + 24);
    renderScene();
  });
  $('zoom-out').addEventListener('click', () => surface.zoom(.8));
  $('zoom-in').addEventListener('click', () => surface.zoom(1.25));
  $('fit').addEventListener('click', () => surface.fit());
  for (const view of ['graph', 'list']) {
    $(view + '-mode').addEventListener('click', () => { setMode(view); store(false); });
  }
  window.addEventListener('popstate', restore);
  restore();
})();
