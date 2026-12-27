import React, { useEffect, useMemo, useState } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import {
  Plug, FileText, ShieldCheck, PlayCircle, Gavel, Bug, PackageCheck,
  CheckCircle2, XCircle, AlertTriangle, ArrowRight, RefreshCw,
  SlidersHorizontal, ChevronDown, ChevronRight,
} from 'lucide-react';
import { ProvisionalBadge } from '../components/ProvisionalBadge';
import { useRBAC } from '../context/RBACContext';

/**
 * VerificationWorkflow; the primary product spine.
 *
 * Connect → Validate → Select/Compose → Preflight → Run → Diagnose → Evidence
 *
 * Every status shown here is derived from an authoritative runtime object
 * (RuntimeHealth / readiness checks / VerificationResult). The UI never
 * invents verification claims.
 */

interface RuntimeHealth {
  status: string;
  mode: string;
  version: string;
  last_heartbeat: string;
  dependencies: Record<string, string>;
  signing_backend: string;
  details: string[];
}

interface ReadinessCheck {
  name: string;
  status: string;
  tier?: string;
  message?: string;
  latency_ms?: number | null;
}

type StepState = 'pending' | 'active' | 'done' | 'blocked';

const STEPS = [
  { id: 1, label: 'Connect Agent', icon: <Plug className="w-4 h-4" /> },
  { id: 2, label: 'Choose Scenario', icon: <FileText className="w-4 h-4" /> },
  { id: 3, label: 'Preflight', icon: <ShieldCheck className="w-4 h-4" /> },
  { id: 4, label: 'Run', icon: <PlayCircle className="w-4 h-4" /> },
  { id: 5, label: 'Verdict', icon: <Gavel className="w-4 h-4" /> },
  { id: 6, label: 'Diagnose', icon: <Bug className="w-4 h-4" /> },
  { id: 7, label: 'Evidence', icon: <PackageCheck className="w-4 h-4" /> },
] as const;

const tierBadge = (tier?: string) => {
  switch (tier) {
    case 'VERIFIABLE':
      return 'bg-teal-500/15 text-teal-300 border-teal-500/30';
    case 'EXECUTABLE':
      return 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30';
    case 'REACHABLE':
      return 'bg-blue-500/15 text-blue-300 border-blue-500/30';
    case 'CONFIGURED':
      return 'bg-amber-500/15 text-amber-300 border-amber-500/30';
    default:
      return 'bg-slate-500/15 text-slate-400 border-slate-500/30';
  }
};

export const VerificationWorkflow: React.FC = () => {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { canRunEval, isAuthenticated, isAuthResolving, user } = useRBAC();
  const [protocol, setProtocol] = useState('http_rest');
  const [endpoint, setEndpoint] = useState('');
  const [scenarioId, setScenarioId] = useState('');
  const [executionMode, setExecutionMode] = useState<'live' | 'hybrid'>('live');
  const [preflightResult, setPreflightResult] = useState<{
    ready: boolean;
    is_verifiable?: boolean;
    execution_readiness?: string;
    signing_readiness?: string;
    certification_eligibility?: string;
    checks: ReadinessCheck[];
    fingerprint?: string;
  } | null>(null);
  const [runId, setRunId] = useState('');

  // Advanced execution settings (folded in from the retired standalone
  // runner page): max turns and evaluation metadata notes.
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [maxTurns, setMaxTurns] = useState('10');
  const [sessionNotes, setSessionNotes] = useState('Standard regression run');
  const [launching, setLaunching] = useState(false);
  const [launchError, setLaunchError] = useState('');
  const [boundScenarioHash, setBoundScenarioHash] = useState('');

  useEffect(() => {
    const sId = searchParams.get('scenario_id') || searchParams.get('scenarios');
    if (sId) {
      setScenarioId(sId.split(',')[0].trim());
    }
    const rId = searchParams.get('run_id');
    if (rId) {
      setRunId(rId);
    }
  }, [searchParams]);

  const runQuery = useQuery<{
    status?: string;
    verdict?: string;
    provisional?: boolean;
    execution_mode?: string;
    has_certificate?: boolean;
    verification_status?: string;
    decision?: any;
  }>({
    queryKey: ['run-detail', runId],
    queryFn: async () => {
      if (!runId.trim()) return {};
      const res = await fetch(`/api/v1/runs/${encodeURIComponent(runId.trim())}`);
      if (!res.ok) throw new Error(`Run query failed: HTTP ${res.status}`);
      return res.json();
    },
    enabled: !!runId.trim(),
    retry: 2,
    refetchInterval: (query) => {
      const st = (query.state.data as any)?.status;
      return st === 'RUNNING' || st === 'PENDING' ? 3000 : false;
    },
  });

  const runData = runQuery.data || {};
  const verdict =
    runData.verification_status ||
    (runData.status ? `${runData.status} (Unverified)` : null);

  // Authoritative runtime health; never render READY without this.
  const healthQuery = useQuery<RuntimeHealth>({
    queryKey: ['runtime-health'],
    queryFn: async () => {
      const res = await fetch('/api/status');
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      return res.json();
    },
    retry: 2,
    refetchInterval: 30_000,
  });

  const scenariosQuery = useQuery<{ scenarios?: { id: string; name?: string; path?: string; title?: string; industry?: string }[] }>({
    queryKey: ['scenario-list', user?.id, user?.workspace_id, user?.active_environment],
    queryFn: async () => {
      const res = await fetch('/api/scenarios');
      if (!res.ok) throw new Error(`Scenario catalog failed: HTTP ${res.status}`);
      return res.json();
    },
    enabled: isAuthenticated && !isAuthResolving,
    retry: 2,
    staleTime: 60_000,
  });

  const scenarios: { id: string; name?: string; path?: string; title?: string; industry?: string }[] = useMemo(() => {
    const raw =
      (scenariosQuery.data as any)?.scenarios ??
      (scenariosQuery.data as any)?.data ??
      [];
    return Array.isArray(raw) ? raw : [];
  }, [scenariosQuery.data]);

  const healthStatus = healthQuery.isError
    ? 'UNREACHABLE'
    : ((healthQuery.data as any)?.status ?? 'UNREACHABLE');

  type ServerVerdictState =
    | 'CERTIFIED_PASS'
    | 'VERIFIED'
    | 'VERIFIED_PROVISIONAL'
    | 'ATTESTED_FAIL'
    | 'FAILED_VERIFICATION'
    | 'POLICY_BREACH'
    | 'EXECUTION_COMPLETED'
    | 'UNVERIFIED'
    | 'UNKNOWN';

  const serverVerdict: ServerVerdictState = useMemo(() => {
    const raw = String(
      runData.verification_status ||
      runData.verdict ||
      (runData as any)?.terminal_verdict ||
      ''
    ).toUpperCase().trim();
    const st = String(runData.status || '').toUpperCase().trim();
    if (raw === 'CERTIFIED_PASS' || raw === 'CERTIFIED') return 'CERTIFIED_PASS';
    if (raw === 'VERIFIED') {
      return runData.provisional ? 'VERIFIED_PROVISIONAL' : 'VERIFIED';
    }
    if (raw === 'VERIFIED_PROVISIONAL') return 'VERIFIED_PROVISIONAL';
    if (raw === 'ATTESTED_FAIL' || raw === 'ATTESTED FAIL') return 'ATTESTED_FAIL';
    if (raw === 'FAILED_VERIFICATION' || raw === 'FAILED') return 'FAILED_VERIFICATION';
    if (raw === 'POLICY_BREACH') return 'POLICY_BREACH';
    if (raw === 'UNVERIFIED') return 'UNVERIFIED';
    if (st && st !== 'RUNNING' && st !== 'PENDING' && st !== 'OPEN') {
      return 'EXECUTION_COMPLETED';
    }
    return 'UNKNOWN';
  }, [runData]);

  const stepStates: Record<number, StepState> = useMemo(() => {
    const s1: StepState = endpoint.trim() ? 'done' : 'active';
    const s2: StepState = scenarioId.trim() ? 'done' : endpoint.trim() ? 'active' : 'pending';
    const s3: StepState = preflightResult
      ? (preflightResult.ready ? 'done' : 'blocked')
      : scenarioId ? 'active' : 'pending';
    const s4: StepState = runId ? 'done' : preflightResult?.ready ? 'active' : 'blocked';

    let s5: StepState = 'blocked';
    let s6: StepState = 'blocked';
    let s7: StepState = 'blocked';

    if (serverVerdict === 'CERTIFIED_PASS' || serverVerdict === 'VERIFIED' || serverVerdict === 'VERIFIED_PROVISIONAL') {
      s5 = 'done';
      s6 = 'done';
      s7 = 'active';
    } else if (serverVerdict === 'ATTESTED_FAIL') {
      s5 = 'done';
      s6 = 'active';
      s7 = 'blocked';
    } else if (serverVerdict === 'FAILED_VERIFICATION' || serverVerdict === 'POLICY_BREACH') {
      s5 = 'blocked';
      s6 = 'active';
      s7 = 'blocked';
    } else if (serverVerdict === 'EXECUTION_COMPLETED' || serverVerdict === 'UNVERIFIED') {
      s5 = 'blocked';
      s6 = 'active';
      s7 = 'blocked';
    } else if (runId) {
      s5 = 'active';
      s6 = 'blocked';
      s7 = 'blocked';
    }

    return { 1: s1, 2: s2, 3: s3, 4: s4, 5: s5, 6: s6, 7: s7 };
  }, [endpoint, scenarioId, preflightResult, runId, serverVerdict]);

  // [Chain binding] Deep-link preselection: /?scenario_id=<id> pre-fills the
  // scenario so first-value flows can land directly in the spine.
  useEffect(() => {
    const sid = searchParams.get('scenario_id');
    if (sid) setScenarioId(sid);
  }, [searchParams]);

  const runPreflight = async () => {
    setPreflightResult(null);
    try {
      const res = await fetch('/api/scenarios/readiness', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          scenario_id: scenarioId || undefined,
          agent_config: { protocol, endpoint },
          runtime_config: { max_turns: parseInt(maxTurns) || 10, execution_mode: executionMode },
          execution_mode: executionMode,
        }),
      });
      const data = await res.json();
      setPreflightResult({
        ready: !!data.ready,
        is_verifiable: !!data.is_verifiable,
        execution_readiness: data.execution_readiness,
        signing_readiness: data.signing_readiness,
        certification_eligibility: data.certification_eligibility,
        checks: data.checks ?? [],
        fingerprint: data.preflight_fingerprint,
      });
    } catch {
      setPreflightResult({ ready: false, checks: [] });
    }
  };

  // Reset preflight when any execution parameter changes; a stale pass
  const onParamChange = (setter: (val: string) => void) => (val: string) => {
    setter(val);
    setPreflightResult(null);
  };

  const [availableProtocols, setAvailableProtocols] = useState<string[]>([]);
  const [doctorError, setDoctorError] = useState<string | null>(null);
  const [savedTargets, setSavedTargets] = useState<any[]>([]);

  useEffect(() => {
    // Dynamic protocol discovery from Runtime health
    setAvailableProtocols([]);
    setDoctorError(null);
    setSavedTargets([]);
    if (isAuthResolving || !isAuthenticated) return;
    const controller = new AbortController();
    fetch('/api/v1/doctor', { signal: controller.signal })
      .then(res => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.json();
      })
      .then(data => {
        if (data && Array.isArray(data.available_protocols) && data.available_protocols.length > 0) {
          setAvailableProtocols(data.available_protocols);
          setDoctorError(null);
          setProtocol(curr => data.available_protocols.includes(curr) ? curr : data.available_protocols[0]);
        } else {
          setAvailableProtocols([]);
          setDoctorError('Runtime doctor returned no available protocols.');
        }
      })
      .catch(err => {
        if (controller.signal.aborted) return;
        setAvailableProtocols([]);
        setDoctorError(`Failed to reach runtime doctor: ${err.message}`);
      });

    // Fetch saved reusable targets
    fetch('/api/v1/agent-targets', { signal: controller.signal })
      .then(res => res.ok ? res.json() : null)
      .then(data => {
        if (data && Array.isArray(data.targets)) {
          setSavedTargets(data.targets);
        }
      })
      .catch(() => { });
    return () => controller.abort();
  }, [isAuthenticated, isAuthResolving, user?.id, user?.workspace_id, user?.active_environment]);

  const launchEvaluation = async () => {
    if (availableProtocols.length === 0 || doctorError) {
      setLaunchError('Cannot launch: runtime protocol registry is unavailable (fail-closed).');
      return;
    }
    if (!scenarioId || !endpoint.trim()) {
      setLaunchError('Please specify a valid Scenario ID and Agent Endpoint.');
      return;
    }
    if (!preflightResult || !preflightResult.ready) {
      setLaunchError('Cannot launch: a passing preflight check is required.');
      return;
    }
    if (executionMode === 'live' && preflightResult.signing_readiness !== 'TRUSTED') {
      setLaunchError('Cannot launch: Live execution requires TRUSTED signing readiness (fail-closed).');
      return;
    }
    setLaunching(true);
    setLaunchError('');
    const found = scenarios.find(s => s.id === scenarioId);
    const scenPath = found?.path || `scenarios/${scenarioId}.json`;
    try {
      const res = await fetch('/api/v1/evaluate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          path: scenPath,
          max_turns: parseInt(maxTurns) || 10,
          protocol,
          endpoint,
          execution_mode: executionMode,
          agent_config: { protocol, endpoint },
          runtime_config: { max_turns: parseInt(maxTurns) || 10, execution_mode: executionMode },
          preflight_fingerprint: preflightResult.fingerprint,
          metadata: {
            notes: sessionNotes || undefined,
            preflight_fingerprint: preflightResult.fingerprint,
            execution_mode: executionMode,
            execution_mode_declared: true,
          },
        }),
      });
      const data = await res.json();
      if (res.ok && data.run_id) {
        if (data.scenario_hash) setBoundScenarioHash(data.scenario_hash);
        setRunId(data.run_id);
        setSearchParams(current => {
          current.set('run_id', data.run_id);
          return current;
        }, { replace: true });
        navigate(`/debugger?run_id=${data.run_id}`);
      } else {
        setLaunchError(data.error || 'Failed to initialize evaluation.');
      }
    } catch (err: any) {
      setLaunchError(`Evaluation failure: ${err.message}`);
    } finally {
      setLaunching(false);
    }
  };



  return (
    <div className="p-6 max-w-5xl mx-auto space-y-6">
      {/* Header */}
      <div>
        <h1 className="text-xl font-bold text-white">New Verification</h1>
        <p className="text-xs text-slate-400 mt-1">
          Connect → Validate → Select → Preflight → Run → Diagnose → Evidence. Steps unlock in
          order; nothing here claims verification the runtime has not produced.
        </p>
      </div>

      {/* Stepper */}
      <div className="flex items-center gap-1 overflow-x-auto pb-1">
        {STEPS.map((s, i) => (
          <React.Fragment key={s.id}>
            <div
              className={`flex items-center gap-2 px-3 py-1.5 rounded-lg border text-[11px] font-semibold shrink-0 ${stepStates[s.id] === 'done'
                ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-300'
                : stepStates[s.id] === 'active'
                  ? 'border-indigo-500/40 bg-indigo-500/10 text-indigo-300'
                  : stepStates[Number(s.id)] === 'blocked'
                    ? 'border-slate-800 bg-slate-900/40 text-slate-600'
                    : 'border-slate-700 bg-slate-900/40 text-slate-400'
                }`}
            >
              {stepStates[s.id] === 'done' ? (
                <CheckCircle2 className="w-3.5 h-3.5" />
              ) : stepStates[s.id] === 'blocked' ? (
                <XCircle className="w-3.5 h-3.5" />
              ) : (
                s.icon
              )}
              {s.label}
            </div>
            {i < STEPS.length - 1 && <ArrowRight className="w-3 h-3 text-slate-700 shrink-0" />}
          </React.Fragment>
        ))}
      </div>

      {/* Runtime health strip */}
      <div
        className={`flex items-center gap-2 px-3 py-2 rounded-lg border text-xs font-mono ${healthStatus === 'HEALTHY'
          ? 'border-emerald-500/20 bg-emerald-500/5 text-emerald-300'
          : healthStatus === 'DEGRADED'
            ? 'border-amber-500/20 bg-amber-500/5 text-amber-300'
            : 'border-red-500/20 bg-red-500/5 text-red-300'
          }`}
      >
        {healthStatus === 'HEALTHY' ? (
          <CheckCircle2 className="w-3.5 h-3.5" />
        ) : (
          <AlertTriangle className="w-3.5 h-3.5" />
        )}
        Runtime: {healthStatus}
        {(healthQuery.data as any)?.signing_backend === 'ephemeral' && (
          <span className="ml-auto text-[10px] text-amber-400">
            ephemeral signer; runs will be Executable/Verifiable, not Cryptographically Attested
          </span>
        )}
      </div>

      {/* Step 1: Connect Agent */}
      <section className="bg-slate-950/50 border border-slate-900 rounded-xl p-5 space-y-3">
        <h2 className="text-sm font-bold text-white flex items-center gap-2">
          <Plug className="w-4 h-4 text-indigo-400" /> 1 · Connect Agent
        </h2>

        {doctorError && (
          <div className="p-3 rounded-lg bg-red-950/40 border border-red-900 text-xs text-red-300 flex items-center gap-2">
            <AlertTriangle className="w-4 h-4 text-red-400 shrink-0" />
            <span>Runtime protocol registry unavailable: {doctorError}. Verification launch is disabled until the runtime is healthy.</span>
          </div>
        )}

        {savedTargets.length > 0 && (
          <div>
            <label className="text-[11px] uppercase tracking-wider text-slate-500 font-bold block mb-1">
              Saved Reusable Target
            </label>
            <select
              defaultValue=""
              onChange={e => {
                const tgt = savedTargets.find(t => t.id === e.target.value);
                if (tgt) {
                  setEndpoint(tgt.endpoint || '');
                  if (tgt.protocol && availableProtocols.includes(tgt.protocol)) {
                    setProtocol(tgt.protocol);
                  }
                  setPreflightResult(null);
                }
              }}
              className="w-full bg-slate-900 border border-slate-800 rounded px-2 py-1.5 text-xs text-slate-200"
            >
              <option value="" disabled>— Select a saved target to autofill endpoint & protocol —</option>
              {savedTargets.map(t => (
                <option key={t.id} value={t.id}>
                  {t.name} ({t.protocol} · {t.endpoint})
                </option>
              ))}
            </select>
          </div>
        )}

        <div className="grid grid-cols-[180px_1fr] gap-3 items-center">
          <label className="text-[11px] uppercase tracking-wider text-slate-500 font-bold">
            Protocol
            <select
              value={protocol}
              disabled={availableProtocols.length === 0}
              onChange={e => onParamChange(setProtocol)(e.target.value)}
              className="mt-1 w-full bg-slate-900 border border-slate-800 rounded px-2 py-1.5 text-xs text-slate-200 disabled:opacity-50"
            >
              {availableProtocols.length === 0 ? (
                <option value="">No protocols available</option>
              ) : (
                availableProtocols.map(p => (
                  <option key={p} value={p}>{p}</option>
                ))
              )}
            </select>
          </label>

          <label className="text-[11px] uppercase tracking-wider text-slate-500 font-bold">
            Endpoint
            <input
              value={endpoint}
              onChange={e => onParamChange(setEndpoint)(e.target.value)}
              placeholder="https://your-agent.example.com (no implicit default)"
              className="mt-1 w-full bg-slate-900 border border-slate-800 rounded px-3 py-1.5 text-xs text-slate-200 font-mono"
            />
          </label>

          <label className="text-[11px] uppercase tracking-wider text-slate-500 font-bold sm:col-span-2">
            Execution Mode (Declared Truth)
            <select
              value={executionMode}
              onChange={e => {
                setExecutionMode(e.target.value as 'live' | 'hybrid');
                setPreflightResult(null);
              }}
              className="mt-1 w-full bg-slate-900 border border-slate-800 rounded px-3 py-1.5 text-xs text-slate-200 font-mono"
            >
              <option value="live">live — Evaluate using a live agent</option>
              <option value="hybrid" disabled={import.meta.env.PROD}>
                hybrid — {import.meta.env.PROD ? 'Prohibited in Production (provisional/non-certifiable)' : 'Simulated / mock environment (produces provisional certificates)'}
              </option>
            </select>
          </label>
        </div>
        {!endpoint.trim() && (
          <p className="text-[11px] text-slate-500">
            An explicit target is required for non-demo use. There is no implicit localhost target.
          </p>
        )}
      </section>

      {/* Step 2: Choose Scenario */}
      <section className="bg-slate-950/50 border border-slate-900 rounded-xl p-5 space-y-3">
        <h2 className="text-sm font-bold text-white flex items-center gap-2">
          <FileText className="w-4 h-4 text-indigo-400" /> 2 · Choose Scenario
        </h2>
        <select
          value={scenarioId}
          onChange={e => onParamChange(setScenarioId)(e.target.value)}
          className="w-full bg-slate-900 border border-slate-800 rounded px-3 py-2 text-xs text-slate-200 font-mono"
        >
          <option value="">— select a scenario;</option>
          {scenarios.map(s => (
            <option key={s.id} value={s.id}>
              {s.name || s.id}
            </option>
          ))}
        </select>
        {scenariosQuery.isError && (
          <div className="flex items-center justify-between p-2 rounded bg-red-950/40 border border-red-900 text-xs text-red-300">
            <span>Failed to load scenario catalog ({String(scenariosQuery.error)})</span>
            <button onClick={() => scenariosQuery.refetch()} className="underline font-semibold hover:text-white">Retry</button>
          </div>
        )}
        <div className="flex items-center justify-between">
          <Link to="/editor" className="text-[11px] text-indigo-400 hover:text-indigo-300">
            or compose a new scenario →
          </Link>
          {scenarioId && (
            <span className="text-[10px] font-mono text-slate-500">selected: {scenarioId}</span>
          )}
        </div>
      </section>

      {/* Step 3: Preflight */}
      <section className="bg-slate-950/50 border border-slate-900 rounded-xl p-5 space-y-3">
        <div className="flex items-center justify-between">
          <h2 className="text-sm font-bold text-white flex items-center gap-2">
            <ShieldCheck className="w-4 h-4 text-indigo-400" /> 3 · Preflight
          </h2>
          <button
            onClick={runPreflight}
            disabled={!scenarioId || !endpoint.trim()}
            className="flex items-center gap-2 px-3 py-1.5 rounded-lg bg-indigo-600 hover:bg-indigo-500 disabled:bg-slate-800 disabled:text-slate-600 text-white text-xs font-semibold transition-colors"
          >
            <RefreshCw className="w-3.5 h-3.5" /> Run preflight
          </button>
        </div>
        {preflightResult && (
          <div className="space-y-3">
            <div className="flex items-center justify-between p-2.5 rounded-lg bg-slate-900/80 border border-slate-800">
              <span className="text-xs text-slate-400 font-medium">Readiness &amp; Signing Status:</span>
              {preflightResult.signing_readiness === 'TRUSTED' &&
              (preflightResult.execution_readiness === 'READY_TO_EXECUTE' || preflightResult.ready) ? (
                <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded text-[11px] font-semibold bg-emerald-500/10 border border-emerald-500/30 text-emerald-300 font-mono" data-testid="preflight-trusted-signer-badge">
                  <span className="w-1.5 h-1.5 rounded-full bg-emerald-400 shrink-0" />
                  READY TO EXECUTE · TRUSTED SIGNER
                </span>
              ) : (
                <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded text-[11px] font-semibold bg-amber-500/10 border border-amber-500/30 text-amber-300 font-mono" data-testid="preflight-provisional-badge">
                  <span className="w-1.5 h-1.5 rounded-full bg-amber-400 animate-pulse shrink-0" />
                  EXECUTABLE · PROVISIONAL SIGNER
                </span>
              )}
            </div>
            <ul className="space-y-1.5">
            {preflightResult.checks.map(c => (
              <li
                key={c.name}
                className="flex items-center gap-3 px-3 py-2 rounded-lg bg-slate-900/60 border border-slate-800 text-xs"
              >
                {c.status === 'PASSED' ? (
                  <CheckCircle2 className="w-3.5 h-3.5 text-emerald-400 shrink-0" />
                ) : c.status === 'FAILED' ? (
                  <XCircle className="w-3.5 h-3.5 text-red-400 shrink-0" />
                ) : (
                  <AlertTriangle className="w-3.5 h-3.5 text-amber-400 shrink-0" />
                )}
                <span className="text-slate-300 font-semibold w-44 truncate">{c.name}</span>
                {c.tier && (
                  <span className={`px-1.5 py-0.5 rounded text-[9px] font-bold border ${tierBadge(c.tier)}`}>
                    {c.tier}
                  </span>
                )}
                <span className="text-slate-500 truncate">{c.message}</span>
                {typeof c.latency_ms === 'number' && (
                  <span className="ml-auto text-[10px] font-mono text-slate-600">{c.latency_ms}ms</span>
                )}
              </li>
            ))}
            </ul>
          </div>
        )}
      </section>

      {/* Steps 4–7: launch + post-run */}
      <section className="bg-slate-950/50 border border-slate-900 rounded-xl p-5 space-y-4">
        <h2 className="text-sm font-bold text-white flex items-center gap-2">
          <PlayCircle className="w-4 h-4 text-indigo-400" /> 4–7 · Run, Verdict, Diagnose, Evidence
        </h2>
        {!preflightResult?.ready ? (
          <p className="text-xs text-slate-500">
            Locked until all preflight checks pass. A run that cannot produce verification evidence
            is never equivalent to a verified run.
          </p>
        ) : (
          <>
            {/* [G1] Advanced execution settings drawer; folded in from the
                retired standalone runner page. */}
            <div className="border border-slate-800 rounded-lg overflow-hidden">
              <button
                type="button"
                onClick={() => setShowAdvanced(v => !v)}
                className="w-full flex items-center gap-2 px-3 py-2 bg-slate-900/60 hover:bg-slate-900 text-slate-300 text-xs font-semibold transition-colors"
              >
                <SlidersHorizontal className="w-3.5 h-3.5 text-indigo-400" />
                Advanced execution settings
                {showAdvanced ? (
                  <ChevronDown className="w-3.5 h-3.5 ml-auto text-slate-500" />
                ) : (
                  <ChevronRight className="w-3.5 h-3.5 ml-auto text-slate-500" />
                )}
              </button>
              {showAdvanced && (
                <div className="p-3 space-y-3 bg-slate-950/40">
                  <label className="block text-[11px] uppercase tracking-wider text-slate-500 font-bold">
                    Max Execution Turns
                    <input
                      type="number"
                      min={1}
                      max={100}
                      value={maxTurns}
                      onChange={e => onParamChange(setMaxTurns)(e.target.value)}
                      className="mt-1 w-full bg-slate-900 border border-slate-800 rounded px-3 py-1.5 text-xs text-slate-200 focus:outline-none focus:border-indigo-500"
                    />
                  </label>
                  <label className="block text-[11px] uppercase tracking-wider text-slate-500 font-bold">
                    Evaluation Metadata Notes
                    <input
                      type="text"
                      value={sessionNotes}
                      onChange={e => setSessionNotes(e.target.value)}
                      className="mt-1 w-full bg-slate-900 border border-slate-800 rounded px-3 py-1.5 text-xs text-slate-200 focus:outline-none focus:border-indigo-500"
                    />
                  </label>
                  <p className="text-[10px] text-slate-500">
                    Changing Max Execution Turns invalidates preflight. Evaluation Metadata Notes are
                    recorded with the run but do not change execution readiness.
                  </p>
                </div>
              )}
            </div>

            {launchError && (
              <div className="p-3 bg-red-500/5 border border-red-500/20 text-red-400 rounded-lg text-xs flex gap-2">
                <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                <span>{launchError}</span>
              </div>
            )}

            {!canRunEval && (
              <p className="text-[10px] text-amber-500 font-semibold italic">
                View-only access: MultiAgentOps Eng or Scenario Designer privileges are required to
                trigger evaluation runs.
              </p>
            )}

            <button
              onClick={launchEvaluation}
              disabled={
                launching ||
                !canRunEval ||
                !preflightResult?.ready ||
                (executionMode === 'live' && preflightResult?.signing_readiness !== 'TRUSTED') ||
                availableProtocols.length === 0 ||
                !!doctorError
              }
              className="inline-flex items-center gap-2 px-4 py-2 rounded-lg bg-emerald-600 hover:bg-emerald-500 disabled:bg-slate-800 disabled:text-slate-600 text-white text-xs font-bold transition-colors"
            >
              <PlayCircle className="w-4 h-4" />
              {launching ? 'Initializing job…' : 'Launch evaluation'}
            </button>
            {!preflightResult?.ready && (
              <p className="text-[10px] text-amber-400 font-medium">
                Preflight validation required: complete and pass preflight check before launch.
              </p>
            )}
            {preflightResult?.ready && preflightResult?.signing_readiness !== 'TRUSTED' && (
              <p className="text-[10px] text-amber-300 font-medium" data-testid="preflight-provisional-warning">
                {executionMode === 'live'
                  ? 'Launch blocked: Live mode requires TRUSTED signing readiness (active Ed25519 signer).'
                  : 'Note: No persistent Ed25519 signer active or simulated/hybrid mode selected. Run is executable, but generated certificates will be PROVISIONAL.'}
              </p>
            )}
            {boundScenarioHash && (
              <p className="text-[10px] font-mono text-slate-500">
                bound revision:{' '}
                <span className="text-slate-400">{boundScenarioHash.slice(0, 19)}…</span>
              </p>
            )}

            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 pt-2">
              <div className="flex items-center gap-2">
                <input
                  value={runId}
                  onChange={e => setRunId(e.target.value)}
                  placeholder="completed run_id"
                  className="bg-slate-900 border border-slate-800 rounded px-3 py-2 text-xs text-slate-200 font-mono w-full"
                />
                <ProvisionalBadge
                  provisional={runData.provisional || verdict === 'VERIFIED_PROVISIONAL'}
                  executionMode={(runData as any).execution_mode}
                  size="sm"
                />
              </div>
              <Link
                to={`/reports?run_id=${encodeURIComponent(runId)}`}
                className={`flex items-center justify-center gap-2 px-3 py-2 rounded-lg border text-xs font-semibold ${runId
                  ? 'border-indigo-500/30 text-indigo-300 hover:bg-indigo-500/10'
                  : 'border-slate-800 text-slate-600 pointer-events-none'
                  }`}
              >
                <Gavel className="w-3.5 h-3.5" /> Verdict & report
              </Link>
              <Link
                to={`/debugger?run_id=${encodeURIComponent(runId)}`}
                className={`flex items-center justify-center gap-2 px-3 py-2 rounded-lg border text-xs font-semibold ${runId
                  ? 'border-indigo-500/30 text-indigo-300 hover:bg-indigo-500/10'
                  : 'border-slate-800 text-slate-600 pointer-events-none'
                  }`}
              >
                <Bug className="w-3.5 h-3.5" /> Diagnose in debugger
              </Link>
              <Link
                to={`/trust?run_id=${encodeURIComponent(runId)}`}
                className={`flex items-center justify-center gap-2 px-3 py-2 rounded-lg border text-xs font-semibold ${runId
                  ? 'border-emerald-500/30 text-emerald-300 hover:bg-emerald-500/10'
                  : 'border-slate-800 text-slate-600 pointer-events-none'
                  }`}
              >
                <PackageCheck className="w-3.5 h-3.5" /> Evidence & certificate
              </Link>
            </div>
          </>
        )}
      </section>
    </div>
  );
};

export default VerificationWorkflow;


