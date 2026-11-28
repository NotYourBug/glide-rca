import cytoscape from 'cytoscape';
import { useEffect, useRef } from 'react';
import { entityKey, entityName, type Entity, type Graph } from '../types';

export default function Topology({ graph, candidates, entry, onSelect }: {
  graph: Graph; candidates: Set<string>; entry: Entity | null; onSelect: (entity: Entity) => void;
}) {
  const container = useRef<HTMLDivElement>(null);
  const chart = useRef<cytoscape.Core | null>(null);
  const select = useRef(onSelect);
  useEffect(() => { select.current = onSelect; }, [onSelect]);

  useEffect(() => {
    if (!container.current || !graph.nodes.length) return;
    const entries = new Map(graph.nodes.map(node => [entityKey(node.entity), node.entity]));
    const entryKey = entry && entityKey(entry);
    const cy = cytoscape({
      container: container.current,
      minZoom: 0.12,
      maxZoom: 3,
      elements: [
        ...graph.nodes.map(node => {
          const id = entityKey(node.entity);
          const classes = [candidates.has(id) ? 'candidate' : '', id === entryKey ? 'entry' : '', node.trace_completeness !== 'complete' ? 'missing' : ''];
          return { data: { id, label: node.entity.service_name }, classes: classes.join(' ') };
        }),
        ...graph.edges.map((edge, index) => ({ data: { id: `edge-${index}`, source: entityKey(edge.caller), target: entityKey(edge.callee) } })),
      ],
      layout: { name: graph.edges.length ? 'breadthfirst' : 'grid', directed: true, padding: 36 },
      style: [
        { selector: 'node', style: { label: 'data(label)', shape: 'round-rectangle', width: 30, height: 22, 'background-color': '#346269', color: '#21313c', 'font-size': 11, 'text-valign': 'bottom', 'text-margin-y': 6 } },
        { selector: 'node.candidate', style: { 'background-color': '#ac4c21' } },
        { selector: 'node.entry', style: { 'border-width': 3, 'border-color': '#2d4b94' } },
        { selector: 'node.missing', style: { 'border-style': 'dashed', 'border-width': 2 } },
        { selector: 'edge', style: { width: 1.3, 'line-color': '#8b9aa1', 'target-arrow-color': '#607782', 'target-arrow-shape': 'triangle', 'curve-style': 'bezier' } },
        { selector: ':selected', style: { 'overlay-color': '#a3c1bb', 'overlay-opacity': 0.25 } },
      ],
    });
    chart.current = cy;
    cy.on('tap', 'node', event => {
      const entity = entries.get(event.target.id());
      if (entity) select.current(entity);
    });
    return () => { cy.destroy(); chart.current = null; };
  }, [graph, candidates, entry]);

  function zoom(factor: number) {
    const cy = chart.current;
    if (!cy) return;
    cy.zoom({ level: cy.zoom() * factor, renderedPosition: { x: cy.width() / 2, y: cy.height() / 2 } });
  }

  return <section className="surface inset" aria-labelledby="graph-heading">
    <div className="section-heading"><h2 id="graph-heading">观测调用图</h2><span className="muted">{graph.nodes.length} 个实体 · {graph.edges.length} 条调用</span></div>
    {graph.nodes.length ? <>
      <div className="toolbar graph-controls"><button type="button" onClick={() => zoom(1.25)}>放大</button><button type="button" onClick={() => zoom(0.8)}>缩小</button><button type="button" onClick={() => chart.current?.resize().fit(undefined, 36)}>适应画布</button></div>
      <div className="graph" ref={container} aria-hidden="true" />
      <p className="legend"><span><i className="swatch candidate" />融合候选</span><span><i className="swatch entry" />事故入口</span><span><i className="swatch missing" />链路完整性未知</span></p>
      {!graph.edges.length && <p className="muted">未观测到服务间调用。</p>}
      <details><summary>实体与调用列表</summary>
        <ul className="graph-list">{graph.nodes.map(node => {
          const key = entityKey(node.entity);
          const roles = [candidates.has(key) ? '融合候选' : '', entry && entityKey(entry) === key ? '事故入口' : '', node.trace_completeness !== 'complete' ? '链路完整性未知' : ''].filter(Boolean);
          return <li key={key}><button type="button" onClick={() => onSelect(node.entity)}>{entityName(node.entity)}</button>{roles.length > 0 && <small>{roles.join(' · ')}</small>}{node.completeness_reasons.length > 0 && <small>{node.completeness_reasons.join('、')}</small>}</li>;
        })}</ul>
        {graph.edges.length > 0 && <ul className="edge-list">{graph.edges.map(edge => <li key={JSON.stringify([entityKey(edge.caller), entityKey(edge.callee)])}>{entityName(edge.caller)} → {entityName(edge.callee)} · {edge.relation_count} 次观测</li>)}</ul>}
      </details>
    </> : <p className="muted">当前快照没有可显示的调用图。</p>}
  </section>;
}
