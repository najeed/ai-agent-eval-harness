/**
 * LiveDebugger unit tests:
 * - Deterministic waterfall correlation by execution_instance_id
 * - O(N) single-pass telemetry diagnostics computation
 * - Sequential gap bookkeeping
 */

import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  buildTraceGraph,
  normalizeRunStatus,
  reduceRunLifecycle,
  getGraphNodeDimensions,
  buildWaterfall,
  computeTelemetryDiagnostics,
  computeTraceIntegrity,
  mergeSeqGap,
  projectTraceGraphTopology,
  subtractSeqFromGaps,
  type LogEvent,
} from '../../src/lib/debuggerLogic.js';

test('buildTraceGraph projects retries, divergence, edges, positions, and late hydration', () => {
  const events: LogEvent[] = [
    { _seq: 1, event: 'execution_graph_node', scenario_node_id: 'intake', status: 'failed', attempt: 1 },
    { _seq: 2, event: 'execution_graph_node', scenario_node_id: 'intake', status: 'completed', attempt: 2, duration_ms: 25 },
    { _seq: 3, event: 'execution_graph_node', scenario_node_id: 'runtime_review', status: 'completed' },
    { _seq: 4, event: 'execution_graph_edge', from_scenario_node_id: 'intake', to_scenario_node_id: 'review' },
    { _seq: 5, event: 'execution_graph_edge', from_scenario_node_id: 'intake', to_scenario_node_id: 'review', edge_type: 'retry' },
    { _seq: 6, event: 'execution_graph_edge', from_scenario_node_id: 'missing', to_scenario_node_id: 'review' },
  ];
  const scenario = {
    workflow: {
      nodes: [{ id: 'intake' }, { id: 'review' }, { id: 'notify' }],
      edges: [{ from: 'intake', to: 'review' }],
    },
  };
  const positions = new Map([['intake', { x: 7, y: 9 }]]);
  const key = (id: string) => id;

  assert.equal(buildTraceGraph(events, null, null, 'executed', false, new Map(), key).provenance, 'TOPOLOGY_UNAVAILABLE');
  const graph = buildTraceGraph(events, scenario, null, 'divergence', true, positions, key);
  assert.equal(graph.provenance, 'CANONICAL');
  assert.deepEqual(graph.flowNodes.map(node => node.id), ['intake', 'review', 'notify', 'runtime_review']);
  const intake = graph.flowNodes.find(node => node.id === 'intake')!;
  assert.equal(intake.data.maxAttempt, 2);
  assert.equal(intake.data.passCount, 1);
  assert.equal(intake.data.failCount, 1);
  assert.deepEqual(intake.position, { x: 7, y: 9 });
  assert.equal(graph.flowNodes.find(node => node.id === 'notify')!.data.isSkipped, true);
  assert.equal(graph.flowNodes.find(node => node.id === 'runtime_review')!.data.isUnplanned, true);
  assert.equal(graph.droppedEdgeCount, 1);
  assert.equal(graph.flowEdges.length, 3);
  assert.deepEqual(graph.flowEdges.map(edge => edge.data.pathOffset).filter(Boolean), [20, 36, 52]);
});

test('graph node dimensions expand to a maximum width and then wrap long content', () => {
  const shortNode = getGraphNodeDimensions({
    id: 'review',
    label: 'Review',
    statusLabel: 'Completed',
  });
  const longNode = getGraphNodeDimensions({
    id: 'verify_physician_review_and_business_state',
    label: 'A deliberately long node description that must remain readable in the graph.',
    statusLabel: 'Waiting for an external physician decision before verification can continue.',
    isHitlPaused: true,
  });
  const unboundedNode = getGraphNodeDimensions({
    id: 'x'.repeat(500),
    label: 'y'.repeat(500),
    statusLabel: 'z'.repeat(500),
  });

  assert.ok(longNode.width > shortNode.width);
  assert.equal(unboundedNode.width, 360);
  assert.ok(unboundedNode.height > shortNode.height);
});

test('graph topology keeps planned, executed, and divergence nodes distinct', () => {
  const scenario = {
    workflow: {
      nodes: [{ id: 'intake' }, { id: 'eligibility' }, { id: 'notify' }],
    },
  };
  const events: LogEvent[] = [
    { _seq: 3, event: 'execution_graph_node', scenario_node_id: 'eligibility' },
    { _seq: 1, event: 'execution_graph_node', scenario_node_id: 'intake' },
    { _seq: 4, event: 'execution_graph_node', scenario_node_id: 'unplanned_review' },
  ];
  const ids = (mode: 'planned' | 'executed' | 'divergence') =>
    projectTraceGraphTopology(events, scenario, mode).visibleNodes.map(node => node.id);

  assert.deepEqual(ids('planned'), ['intake', 'eligibility', 'notify']);
  assert.deepEqual(ids('executed'), ['intake', 'eligibility', 'unplanned_review']);
  assert.deepEqual(ids('divergence'), ['intake', 'eligibility', 'notify', 'unplanned_review']);
});


test('buildWaterfall correlates markers by execution_instance_id', () => {
  const events: LogEvent[] = [
    {
      _seq: 1,
      timestamp: '2026-08-27T08:00:00.000Z',
      event: 'execution_graph_node',
      scenario_node_id: 'node_1',
      execution_instance_id: 'node_1#1',
      status: 'running',
    },
    {
      _seq: 2,
      timestamp: '2026-08-27T08:00:01.000Z',
      event: 'tool_call',
      execution_instance_id: 'node_1#1',
      tool_name: 'alpha_tool',
    },
    {
      _seq: 3,
      timestamp: '2026-08-27T08:00:02.000Z',
      event: 'execution_graph_node',
      scenario_node_id: 'node_1',
      execution_instance_id: 'node_1#1',
      status: 'completed',
      duration_ms: 2000,
    },
  ];

  const waterfall = buildWaterfall(events);
  assert.equal(waterfall.rows.length, 1);
  assert.equal(waterfall.rows[0].execId, 'node_1#1');
  assert.equal(waterfall.rows[0].status, 'completed');
  assert.equal(waterfall.rows[0].markers.length, 1);
  assert.equal(waterfall.rows[0].markers[0].kind, 'tool_call');
});

test('computeTelemetryDiagnostics executes in O(N) and detects structured error signals', () => {
  const events: LogEvent[] = [
    {
      _seq: 1,
      timestamp: '2026-08-27T08:00:00.000Z',
      event: 'agent_request',
      node_id: 'node_alpha',
    },
    {
      _seq: 2,
      timestamp: '2026-08-27T08:00:01.000Z',
      event: 'error',
      node_id: 'node_alpha',
      error: 'Simulated failure',
    },
    {
      _seq: 3,
      timestamp: '2026-08-27T08:00:02.000Z',
      event: 'node_start',
      node_id: 'node_beta',
    },
  ];

  const diagnostics = computeTelemetryDiagnostics(events);
  assert.equal(diagnostics.length, 2);

  const alpha = diagnostics.find(d => d.nodeId === 'node_alpha');
  assert.ok(alpha);
  assert.equal(alpha.suspectedStatus, 'failed');

  const beta = diagnostics.find(d => d.nodeId === 'node_beta');
  assert.ok(beta);
  assert.equal(beta.suspectedStatus, 'running');
});

test('mergeSeqGap merges contiguous sequence intervals', () => {
  const initial = [{ from: 1, to: 5 }, { from: 10, to: 15 }];
  const next = { from: 6, to: 9 };
  const merged = mergeSeqGap(initial, next);

  assert.equal(merged.length, 1);
  assert.equal(merged[0].from, 1);
  assert.equal(merged[0].to, 15);
});

test('gap recovery subtracts a middle sequence into two exact intervals', () => {
  assert.deepEqual(subtractSeqFromGaps([{ from: 2, to: 4 }], 3), [
    { from: 2, to: 2 }, { from: 4, to: 4 },
  ]);
});

test('gap subtraction is order-independent for arbitrary recovered members', () => {
  const recover = (order: number[]) => order.reduce(
    (gaps, seq) => subtractSeqFromGaps(gaps, seq), [{ from: 2, to: 9 }]
  );
  assert.deepEqual(recover([3, 6, 8]), recover([8, 3, 6]));
  assert.deepEqual(recover([3, 6, 8]), [
    { from: 2, to: 2 }, { from: 4, to: 5 }, { from: 7, to: 7 }, { from: 9, to: 9 },
  ]);
});

test('buildWaterfall handles zero-duration and single-event traces deterministically', () => {
  const events: LogEvent[] = [
    {
      _seq: 1,
      timestamp: '2026-08-27T08:00:00.000Z',
      event: 'execution_graph_node',
      scenario_node_id: 'instant_node',
      execution_instance_id: 'instant_node#1',
      status: 'completed',
      duration_ms: 0,
    },
  ];

  const waterfall = buildWaterfall(events);
  assert.equal(waterfall.rows.length, 1);
  assert.equal(waterfall.rows[0].execId, 'instant_node#1');
  assert.equal(waterfall.tMin, waterfall.tMax);
});

test('computeTraceIntegrity identifies absent sequence IDs and marks gaps & missingSequences', () => {
  const eventsWithoutSeq: LogEvent[] = [
    { event: 'run_start', timestamp: '2026-08-27T08:00:00.000Z' },
    { event: 'tool_call', timestamp: '2026-08-27T08:00:01.000Z' },
    { event: 'run_end', timestamp: '2026-08-27T08:00:02.000Z' },
  ];
  const res = computeTraceIntegrity(eventsWithoutSeq, false);
  assert.equal(res.hasEvents, true);
  assert.equal(res.missingSequences, true);
  assert.equal(res.hasValidSequences, false);
  assert.equal(res.gaps, true);
  assert.ok(res.issues.some(i => i.includes('lack server-assigned _seq identifiers')));
});

test('computeTraceIntegrity identifies partially missing sequence IDs', () => {
  const eventsPartialSeq: LogEvent[] = [
    { _seq: 1, event: 'run_start', timestamp: '2026-08-27T08:00:00.000Z' },
    { event: 'tool_call', timestamp: '2026-08-27T08:00:01.000Z' },
    { _seq: 2, event: 'run_end', timestamp: '2026-08-27T08:00:02.000Z' },
  ];
  const res = computeTraceIntegrity(eventsPartialSeq, false);
  assert.equal(res.missingSequences, true);
  assert.equal(res.hasValidSequences, false);
  assert.equal(res.gaps, true);
  assert.ok(res.issues.some(i => i.includes('1 event(s) lack server-assigned _seq identifiers')));
});

test('computeTraceIntegrity identifies duplicate sequence IDs', () => {
  const eventsWithDuplicates: LogEvent[] = [
    { _seq: 1, event: 'run_start', timestamp: '2026-08-27T08:00:00.000Z' },
    { _seq: 2, event: 'tool_call', timestamp: '2026-08-27T08:00:01.000Z' },
    { _seq: 2, event: 'tool_result', timestamp: '2026-08-27T08:00:02.000Z' },
    { _seq: 3, event: 'run_end', timestamp: '2026-08-27T08:00:03.000Z' },
  ];
  const res = computeTraceIntegrity(eventsWithDuplicates, false);
  assert.equal(res.gaps, true);
  assert.equal(res.hasValidSequences, false);
  assert.ok(res.issues.some(i => i.includes('1 duplicate frame(s)')));
});

test('computeTraceIntegrity identifies reordered sequence IDs', () => {
  const eventsReordered: LogEvent[] = [
    { _seq: 1, event: 'run_start', timestamp: '2026-08-27T08:00:00.000Z' },
    { _seq: 3, event: 'tool_call', timestamp: '2026-08-27T08:00:01.000Z' },
    { _seq: 2, event: 'tool_result', timestamp: '2026-08-27T08:00:02.000Z' },
    { _seq: 4, event: 'run_end', timestamp: '2026-08-27T08:00:03.000Z' },
  ];
  const res = computeTraceIntegrity(eventsReordered, false);
  assert.equal(res.reordered, true);
  assert.equal(res.hasValidSequences, false);
  assert.ok(res.issues.some(i => i.includes('out of monotonic _seq order')));
});

test('computeTraceIntegrity identifies gapped sequence intervals', () => {
  const eventsGapped: LogEvent[] = [
    { _seq: 1, event: 'run_start', timestamp: '2026-08-27T08:00:00.000Z' },
    { _seq: 2, event: 'tool_call', timestamp: '2026-08-27T08:00:01.000Z' },
    { _seq: 5, event: 'run_end', timestamp: '2026-08-27T08:00:03.000Z' },
  ];
  const res = computeTraceIntegrity(eventsGapped, false);
  assert.equal(res.gaps, true);
  assert.equal(res.hasValidSequences, false);
  assert.ok(res.issues.some(i => i.includes('missing _seq 3, 4')));
});

test('computeTraceIntegrity marks contiguous valid sequences as clean and valid', () => {
  const eventsValid: LogEvent[] = [
    { _seq: 1, event: 'run_start', timestamp: '2026-08-27T08:00:00.000Z' },
    { _seq: 2, event: 'tool_call', timestamp: '2026-08-27T08:00:01.000Z' },
    { _seq: 3, event: 'tool_result', timestamp: '2026-08-27T08:00:02.000Z' },
    { _seq: 4, event: 'run_end', timestamp: '2026-08-27T08:00:03.000Z' },
  ];
  const res = computeTraceIntegrity(eventsValid, false);
  assert.equal(res.gaps, false);
  assert.equal(res.reordered, false);
  assert.equal(res.missingSequences, false);
  assert.equal(res.hasValidSequences, true);
  assert.equal(res.missingStart, false);
  assert.equal(res.missingEnd, false);
  assert.equal(res.issues.length, 0);
});

test('buildTraceGraph detects replayed nodes, applies blue theme, and preserves original durations', () => {
  const scenario = {
    workflow: {
      nodes: [{ id: 'intake' }, { id: 'adjudicate' }],
      edges: [{ from: 'intake', to: 'adjudicate' }],
    },
  };
  const events: LogEvent[] = [
    // Pre-pause execution
    { _seq: 1, event: 'execution_graph_node', scenario_node_id: 'intake', status: 'completed', duration_ms: 1250 },
    // Resumed fast-forward replayed execution
    { _seq: 10, event: 'execution_graph_node', scenario_node_id: 'intake', status: 'completed', duration_ms: 0.05, is_replayed: true, original_duration_ms: 1250 },
    { _seq: 11, event: 'execution_graph_node', scenario_node_id: 'adjudicate', status: 'completed', duration_ms: 850 },
    // Pre-pause and replayed edge
    { _seq: 2, event: 'execution_graph_edge', from_scenario_node_id: 'intake', to_scenario_node_id: 'adjudicate', edge_type: 'sequential', iteration: 1 },
    { _seq: 12, event: 'execution_graph_edge', from_scenario_node_id: 'intake', to_scenario_node_id: 'adjudicate', edge_type: 'sequential', iteration: 1, is_replayed: true },
  ];

  const graph = buildTraceGraph(events, scenario, null, 'executed', true, new Map(), (id) => id);
  const intake = graph.flowNodes.find((n) => n.id === 'intake')!;
  assert.equal(intake.data.isReplayed, true);
  assert.equal(intake.data.originalDurationMs, 1250);
  assert.equal(intake.data.replayedDurationMs, 0.05);
  assert.equal(intake.data.durationMs, 1250); // Preserves original compute time, not 0.00s!
  assert.ok(String(intake.style.border).includes('#3b82f6'), 'Replayed node styled with blue border');
  assert.ok(String(intake.style.background).replace(/\s+/g, '').includes('rgba(30,58,138,0.4)'), 'Replayed node styled with blue bg');
  assert.ok(intake.data.statusLabel.includes('Replayed (1.25s)'));

  // Edge deduplication: only the single transition between intake and adjudicate should exist
  assert.equal(graph.flowEdges.length, 1, 'Replayed transition was deduplicated; no double line');
});

test('graph split timing uses explicit evaluator facts', () => {
  const graph = projectHumanTrace(canonicalHumanTrace());
  const data = graph.flowNodes.find(node => node.id === 'review')!.data;
  assert.deepEqual(data.splitDuration, { preMs: 450, waitMs: 10000, postMs: 350, totalComputeMs: 800 });
  assert.equal(data.durationMs, 800);
});


test('buildTraceGraph preserves distinct conditional loop and retry edge transitions', () => {
  const scenario = {
    workflow: {
      nodes: [{ id: 'step_a' }, { id: 'step_b' }],
      edges: [],
    },
  };
  const events: LogEvent[] = [
    { _seq: 1, event: 'execution_graph_node', scenario_node_id: 'step_a', status: 'completed' },
    { _seq: 2, event: 'execution_graph_edge', from_scenario_node_id: 'step_a', to_scenario_node_id: 'step_b', edge_type: 'sequential', iteration: 1 },
    { _seq: 3, event: 'execution_graph_node', scenario_node_id: 'step_b', status: 'completed' },
    // Conditional loop back from step_b to step_a on iteration 2
    { _seq: 4, event: 'execution_graph_edge', from_scenario_node_id: 'step_b', to_scenario_node_id: 'step_a', edge_type: 'conditional', iteration: 2 },
    // Retry edge from step_a to step_b
    { _seq: 5, event: 'execution_graph_edge', from_scenario_node_id: 'step_a', to_scenario_node_id: 'step_b', edge_type: 'retry', iteration: 2 },
  ];

  const graph = buildTraceGraph(events, scenario, null, 'executed', true, new Map(), (id) => id);
  // All three non-replayed transitions must be preserved!
  assert.equal(graph.flowEdges.length, 3);
  const retryEdge = graph.flowEdges.find((e) => e.style.strokeDasharray === '5,5');
  assert.ok(retryEdge, 'Retry edge preserved with dasharray');
});

test('waterfall keeps measured compute separate from human wait', () => {
  const row = buildWaterfall(canonicalHumanTrace()).rows.find(row => row.nodeId === 'review')!;
  assert.deepEqual(row.splitDuration, { preMs: 450, waitMs: 10000, postMs: 350, totalComputeMs: 800 });
  assert.equal(row.durationMs, 800);
});


test('re-emitted pause preserves its recorded entry time', () => {
  const events = canonicalHumanTrace();
  events.splice(3, 0, { ...events[1], _seq: 4, timestamp: '2026-12-29T00:00:11Z' });
  events.forEach((event, index) => { event._seq = index + 1; });
  const data = projectHumanTrace(events).flowNodes.find(node => node.id === 'review')!.data;
  assert.equal(data.splitDuration!.waitMs, 10000);
  assert.equal(data.splitDuration!.preMs, 450);
});


test('buildWaterfall sets status completed and authoritative original duration for replayed rows', () => {
  const events: LogEvent[] = [
    // Node initially started
    {
      _seq: 1,
      event: 'execution_graph_node',
      scenario_node_id: 'reset_authority',
      execution_instance_id: 'reset_authority#1',
      status: 'running',
      duration_ms: 1150,
      timestamp: '2026-10-07T10:00:00.000Z',
    },
    // Pause happened
    {
      _seq: 2,
      event: 'hitl_pause',
      task_id: 'verify_physician_review_and_business_state',
      timestamp: '2026-10-07T10:00:01.000Z',
    },
    // Replay fast-forwarded reset_authority upon resume
    {
      _seq: 3,
      event: 'execution_graph_node',
      scenario_node_id: 'reset_authority',
      execution_instance_id: 'reset_authority#1',
      is_replayed: true,
      duration_ms: 0.05,
      original_duration_ms: 880,
      timestamp: '2026-10-07T10:03:00.000Z',
    },
  ];

  const waterfall = buildWaterfall(events);
  const row = waterfall.rows.find((r) => r.nodeId === 'reset_authority')!;
  assert.ok(row, 'reset_authority row found in waterfall');
  assert.equal(row.isReplayed, true, 'isReplayed flag is true');
  assert.equal(row.status, 'completed', 'status is completed (not running/amber)');
  assert.equal(row.originalDurationMs, 880, 'original duration is 880ms (0.88s)');
  assert.equal(row.durationMs, 880, 'durationMs is updated to original duration 880ms');
});

test('unavailable human timing is not inferred from event or decision timestamps', () => {
  const events = canonicalHumanTrace();
  events[1] = { ...events[1], pause_start_ts: null, pre_pause_duration_ms: null };
  events[3] = { ...events[3], pause_start_ts: null, wait_duration_ms: null, pre_pause_duration_ms: null,
    timing_unavailable_reason: 'pause_start_unavailable' };
  assert.equal(projectHumanTrace(events).flowNodes.find(node => node.id === 'review')!.data.splitDuration, undefined);
  assert.equal(buildWaterfall(events).rows.find(row => row.nodeId === 'review')!.splitDuration, undefined);
});


test('rejected review has an actual resume fact and zero post-gate compute', () => {
  const events = canonicalHumanTrace('REJECTED');
  const data = projectHumanTrace(events).flowNodes.find(node => node.id === 'review')!.data;
  assert.equal(data.status, 'rejected');
  assert.equal(data.splitDuration!.waitMs, 10000);
  assert.equal(data.splitDuration!.postMs, 0);
  const row = buildWaterfall(events).rows.find(row => row.nodeId === 'review')!;
  assert.equal(row.status, 'rejected');
  assert.equal(row.splitDuration!.postMs, 0);
});


test('buildTraceGraph marks unresumed node as paused when run is live, or stalled when terminal', () => {
  const scenario = {
    workflow: {
      nodes: [{ id: 'physician_review', task_description: 'Physician Review' }],
    },
  };

  const events: LogEvent[] = [
    {
      _seq: 1,
      event: 'execution_graph_node',
      scenario_node_id: 'physician_review',
      status: 'running',
    },
    {
      _seq: 2,
      event: 'hitl_pause',
      task_id: 'physician_review',
      approval_token: 'appr_active_1',
      status: 'PAUSED_FOR_APPROVAL',
      pre_pause_duration_ms: 100,
    },
  ];

  // Active / Live run: node is paused waiting for approval
  const liveGraph = buildTraceGraph(events, scenario, null, 'executed', false, new Map(), (id) => id);
  const liveNode = liveGraph.flowNodes.find((n) => n.id === 'physician_review')!;
  assert.equal(liveNode.data.status, 'paused', 'Active paused node is paused, not running');
  assert.equal(liveNode.data.isHitlPaused, true);
  assert.equal(liveNode.data.statusLabel, 'Paused for Approval');

  // Terminal / Stalled run without resume: node is stalled
  const stalledGraph = buildTraceGraph(events, scenario, null, 'executed', true, new Map(), (id) => id);
  const stalledNode = stalledGraph.flowNodes.find((n) => n.id === 'physician_review')!;
  assert.equal(stalledNode.data.status, 'stalled', 'Unresumed node in terminal run is stalled');
  assert.match(stalledNode.data.statusLabel, /Stalled/);
});

test('completion does not invent missing human resume timing', () => {
  const events = canonicalHumanTrace().filter(event => event.event !== 'hitl_resume');
  const data = projectHumanTrace(events).flowNodes.find(node => node.id === 'review')!.data;
  assert.equal(data.status, 'completed');
  assert.equal(data.splitDuration, undefined);
  const row = buildWaterfall(events).rows.find(row => row.nodeId === 'review')!;
  assert.equal(row.status, 'completed');
  assert.equal(row.splitDuration, undefined);
});


test('lifecycle reduction supersedes pauses in evidence order and never guesses unknown outcomes', () => {
  let state = { status: 'IDLE', sequence: 0 };
  state = reduceRunLifecycle(state, { event: 'hitl_pause', _seq: 39 });
  assert.equal(state.status, 'PAUSED_FOR_APPROVAL');
  state = reduceRunLifecycle(state, { event: 'run_start', _seq: 40 });
  assert.equal(state.status, 'RUNNING');
  state = reduceRunLifecycle(state, { event: 'hitl_pause', _seq: 39 });
  assert.equal(state.status, 'RUNNING');
  state = reduceRunLifecycle(state, { event: 'run_end', _seq: 74, status: 'success' });
  assert.equal(state.status, 'COMPLETED');
  assert.equal(reduceRunLifecycle(state, { event: 'hitl_pause', _seq: 80 }), state);
  assert.equal(normalizeRunStatus('canceled'), 'CANCELLED');
  assert.equal(normalizeRunStatus('unrecognized'), 'UNRECOGNIZED');
  assert.equal(reduceRunLifecycle({ status: 'RUNNING', sequence: 1 }, { event: 'run_end', _seq: 2 }).status, 'UNKNOWN');
});


test('reported human input and a reviewer decision do not claim evaluator resume', () => {
  const active = { status: 'RUNNING', sequence: 1 };
  assert.deepEqual(reduceRunLifecycle(active, {
    event: 'external_human_input_requested', _seq: 2,
    source: 'external_agent_telemetry', provenance: 'reported',
    adapter: 'framework', agent_id: 'agent', message: 'Review requested',
  }), active);
  const paused = reduceRunLifecycle(active, { event: 'hitl_pause', _seq: 3 });
  assert.equal(reduceRunLifecycle(paused, {
    event: 'approval_resolved', _seq: 4, decision: 'APPROVED',
  }).status, 'PAUSED_FOR_APPROVAL');
  assert.equal(reduceRunLifecycle(paused, {
    event: 'hitl_resume', _seq: 5, resume_ts: 1050,
  }).status, 'RUNNING');
});


function canonicalHumanTrace(decision: 'APPROVED' | 'REJECTED' = 'APPROVED'): LogEvent[] {
  const base = Date.parse('2026-12-29T00:00:00Z') / 1000;
  return [
    { _seq: 1, event: 'execution_graph_node', scenario_node_id: 'review',
      execution_instance_id: 'review:attempt:1', status: 'running',
      timestamp: '2026-12-29T00:00:00.550Z' },
    { _seq: 2, event: 'hitl_pause', task_id: 'review', approval_token: 'request',
      status: 'PAUSED_FOR_APPROVAL', pause_start_ts: base + 1, pre_pause_duration_ms: 450,
      timestamp: '2026-12-29T00:00:01Z' },
    { _seq: 3, event: 'approval_resolved', task_id: 'review', approval_token: 'request',
      status: decision, decision, decision_ts: base + 5, decision_reason: 'Reviewed',
      timestamp: '2026-12-29T00:00:05Z' },
    { _seq: 4, event: 'hitl_resume', task_id: 'review', approval_token: 'request',
      status: 'RESUMED', pause_start_ts: base + 1, resume_ts: base + 11,
      decision_ts: base + 5, wait_duration_ms: 10000, pre_pause_duration_ms: 450,
      timestamp: '2026-12-29T00:00:11Z' },
    { _seq: 5, event: 'execution_graph_node', scenario_node_id: 'review',
      execution_instance_id: 'review:attempt:1', status: decision === 'REJECTED' ? 'failed' : 'completed',
      duration_ms: decision === 'REJECTED' ? 0 : 350, timestamp: '2026-12-29T00:00:11.350Z' },
  ];
}

function projectHumanTrace(events: LogEvent[]) {
  return buildTraceGraph(events, { workflow: { nodes: [{ id: 'review' }], edges: [] } },
    null, 'executed', true, new Map(), id => id);
}
