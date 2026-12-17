import React, { useState, useEffect, useMemo, useRef } from 'react';
import { BrowserRouter, Routes, Route, Link, useLocation, Outlet, Navigate } from 'react-router-dom';
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query';
import { CommandPalette } from './components/CommandPalette';
import {
  Home, FileText, Play, Activity, BarChart2, ShieldCheck,
  Settings, BookOpen, ChevronDown, ChevronRight, Menu,
  AlertTriangle, CheckCircle2, Server, Terminal, ExternalLink, Shield, Sparkles, Database
} from 'lucide-react';
import { RBACProvider, useRBAC } from './context/RBACContext';
// Import P1 Pages (Runtime OSS Core)
import { Settings as SettingsPage } from './pages/Settings';
import { Docs as DocsPage } from './pages/Docs';
import { TrustCenter as TrustCenterPage } from './pages/TrustCenter';
import { Dashboard as DashboardPage } from './pages/Dashboard';
import { VerificationWorkflow as VerificationWorkflowPage } from './pages/VerificationWorkflow';
import { ScenarioLibrary as ScenarioLibraryPage } from './pages/ScenarioLibrary';
import { ScenarioComposer as ScenarioComposerPage } from './pages/ScenarioComposer';
import { LiveDebugger as LiveDebuggerPage } from './pages/LiveDebugger';
import { RunsReports as RunsReportsPage } from './pages/RunsReports';
// Import Diagnostics & Tooling Pages (Runtime OSS Diagnostics)
import { FailureCorpus } from './pages/FailureCorpus';
import { Triage } from './pages/Triage';
import { SpecToEvalImporter } from './pages/SpecToEvalImporter';
import { AdversarialMutator } from './pages/AdversarialMutator';
import { LoginModal } from './components/LoginModal';
// Extension host: generic load/contract fallback + RuntimeExtension contract
import { ExtensionLoadError } from './components/ExtensionLoadError';
import { RemoteErrorBoundary } from './components/RemoteErrorBoundary';
import {
  validateExtensionManifest,
  EXTENSION_CONTRACT_VERSION,
  hostApisForTier,
  canCallHostApi,
  READ_ONLY_HOST_APIS,
  type ExtensionTier,
  type RuntimeExtensionManifest,
  type ExtensionRuntimeContextApi,
} from './types/extension-contract';
import { verifySubresourceIntegrity } from './utils/crypto';
import { authorizedRuntimeFetch } from './auth/runtimeAuthContext';
import { resolveNavigationIcon } from './utils/navigationIcons';
// Supported remote-extension ABI: a Vite extension externalizes React and
// reads this singleton as its peer runtime.  It must never bundle React.
(globalThis as typeof globalThis & { __AGENTV_EXTENSION_REACT__?: typeof React })
  .__AGENTV_EXTENSION_REACT__ = React;

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: false,
      retry: 1,
    },
  },
});
// Extended Nav Item schema
export interface NavItem {
  id?: string;
  name: string;
  path: string;
  icon?: string | React.ReactNode;
  group?: string;               // Target nav group (e.g., "Operations", "Audit & Compliance", "Build", "System")
  badge?: string;               // Optional badge chip (e.g., "LIVE", "HOT-RELOAD", "FLEET", "APM", "◆ ENT")
  provenance?: string;          // Signed extension presentation annotation
  tier?: 'core' | 'enterprise' | 'local'; // Visual delineation marker
  // 'local': unsigned plugin contribution — flagged in nav and limited to read-only host APIs.
  remoteEntry?: string;         // ESM bundle URL for dynamic micro-frontend mounting
  sriHash?: string;             // Subresource integrity digest (FIPS 202 SHA3 / WebCrypto SHA-2)
  required_permissions?: string[];
  slot?: 'header';
}
export interface NavGroup {
  title: string;
  items: NavItem[];
}
/**
 * Dynamic Icon Resolver: Maps string icon identifiers to Lucide icon elements
 */
/**
 * Merges backend GET /api/nav items with hardcoded fallback base navigation groups.
 */
export function mergeNavManifest(
  baseGroups: NavGroup[],
  remoteItems: any[] | null | undefined
): NavGroup[] {
  if (!remoteItems || !Array.isArray(remoteItems) || remoteItems.length === 0) {
    return baseGroups;
  }
  // Deep clone base groups
  const merged: NavGroup[] = baseGroups.map(g => ({
    title: g.title,
    items: [...g.items],
  }));
  const existingPaths = new Set<string>();
  merged.forEach(g => g.items.forEach(item => existingPaths.add(item.path)));
  for (const rawItem of remoteItems) {
    if (!rawItem || typeof rawItem !== 'object') continue;
    if (rawItem.type === 'heading') continue;
    if (rawItem.slot === 'header') continue;
    if (rawItem.hidden) continue;
    if (!rawItem.path && !rawItem.remoteEntry) continue;
    const name = rawItem.name || rawItem.title || rawItem.id || 'Plugin Item';
    const path = rawItem.path || (rawItem.id ? `/${rawItem.id}` : '#');
    const rawPerms = rawItem.required_permissions || rawItem.required_permission;
    const required_permissions = Array.isArray(rawPerms)
      ? rawPerms
      : (typeof rawPerms === 'string' ? [rawPerms] : undefined);
    if (existingPaths.has(path)) {
      const existingItem = merged.flatMap(g => g.items).find(i => i.path === path);
      if (existingItem) {
        if (required_permissions) {
          existingItem.required_permissions = Array.from(
            new Set([...(existingItem.required_permissions || []), ...required_permissions])
          );
        }
      }
      continue;
    }
    const targetGroupTitle =
      rawItem.group || (rawItem.tier === 'enterprise' ? 'Enterprise' : 'System');
    const navItem: NavItem = {
      id: rawItem.id,
      name,
      path,
      icon: resolveNavigationIcon(rawItem.icon),
      badge: rawItem.badge,
      provenance: rawItem.provenance,
      tier: rawItem.tier,
      remoteEntry: rawItem.remoteEntry,
      sriHash: rawItem.sriHash || rawItem.integrity || rawItem.sri,
      required_permissions,
      // [D2] Unsigned plugin contributions are stamped LOCAL: they render a
      // visible flag in the nav. Signed contributions must carry their own SRI.
      ...(rawItem.tier
        ? { tier: rawItem.tier }
        : !(rawItem.sriHash || rawItem.integrity || rawItem.sri)
          ? { tier: 'local' as const }
          : {}),
    };
    let targetGroup = merged.find(
      g => g.title.toLowerCase() === targetGroupTitle.toLowerCase()
    );
    if (!targetGroup) {
      targetGroup = { title: targetGroupTitle, items: [] };
      const systemIdx = merged.findIndex(g => g.title.toLowerCase() === 'system');
      if (systemIdx !== -1) {
        merged.splice(systemIdx, 0, targetGroup);
      } else {
        merged.push(targetGroup);
      }
    }
    targetGroup.items.push(navItem);
    existingPaths.add(path);
  }
  return merged;
}
// ---------------------------------------------------------------------------
// [D2] Extension host API surface.
// SECURITY NOTICE: Dynamic extensions execute directly within the console origin
// as trusted privileged ESM code. ExtensionHostContext defines host API allowances
// and feature gates, NOT an isolated iframe or browser process sandbox.
// In production builds (import.meta.env.PROD), unsigned extensions are strictly
// rejected and cannot be loaded under any circumstance.
// ---------------------------------------------------------------------------
interface ExtensionHostApiInfo {
  tier: ExtensionTier;
  allowedApis: readonly string[];
  /** Tier-gated host-API authorization check (string-typed for forward compat). */
  can(call: string): boolean;
}
const ExtensionHostContext = React.createContext<ExtensionHostApiInfo>({
  tier: 'unsigned-local',
  allowedApis: READ_ONLY_HOST_APIS,
  can: () => false,
});
export const useExtensionHost = (): ExtensionHostApiInfo =>
  React.useContext(ExtensionHostContext);
const ExtensionHostProvider: React.FC<{
  tier: ExtensionTier;
  manifest?: RuntimeExtensionManifest;
  children: React.ReactNode;
}> = ({
  tier,
  manifest,
  children,
}) => {
    const value = useMemo<ExtensionHostApiInfo>(() => {
      const tierApis = hostApisForTier(tier);
      const allowedApis = manifest?.host_apis
        ? tierApis.filter(api => manifest.host_apis.includes(api))
        : tierApis;
      return {
        tier,
        allowedApis,
        can: (call: string) => canCallHostApi(tier, call, manifest),
      };
    }, [tier, manifest]);
    return <ExtensionHostContext.Provider value={value}>{children}</ExtensionHostContext.Provider>;
  };

/**
 * Generic Runtime Micro-Frontend Remote Loader:
 * Loads dynamic ESM components on demand behind a signed origin and cryptographic SRI verification policy.
 * Natively enforces FIPS 202 SHA3-256 / SHA3-384 / SHA3-512 with legacy WebCrypto SHA-2 fallback.
 */
export const RemoteComponentLoader: React.FC<{ entryUrl: string; sriHash?: string; route?: import('./types/extension-contract').ExtensionRoute }> = ({ entryUrl, sriHash, route }) => {
  const {
    authorizedContexts,
    workspaceId,
    tenantId,
    user,
    switchContext,
    isAuthenticated,
    isAuthResolving,
  } = useRBAC();
  const extensionIdRef = useRef('');
  const extensionContext = useMemo<ExtensionRuntimeContextApi>(() => ({
    context: {
      context_version: '2',
      context: user?.active_environment
        ? { org_id: user.org_id || '', tenant_id: tenantId, workspace_id: workspaceId, active_environment: user.active_environment }
        : null,
      authorized_contexts: authorizedContexts,
    },
    switchContext,
    authorizedFetch: (input, init) => authorizedRuntimeFetch(extensionIdRef.current || 'enterprise', input, init),
  }), [authorizedContexts, switchContext, tenantId, user?.active_environment, workspaceId]);
  const [loadingState, setLoadingState] = useState<{
    status:
    | 'idle'
    | 'verifying'
    | 'ready'
    | 'untrusted_origin'
    | 'sri_failed'
    | 'contract_violation'
    | 'publisher_failed'
    | 'load_error';
    Component?: React.ComponentType<any>;
    errorMessage?: string;
    computedDigest?: string;
    violations?: string[];
    publisherReason?: string;
    tier?: ExtensionTier;
    manifest?: RuntimeExtensionManifest;
  }>({ status: 'idle' });

  const isTrustedOrigin = useMemo(() => {
    try {
      if (entryUrl.startsWith('/') || entryUrl.startsWith('./')) return true;
      // Cross-origin extensions are allowed if pinned with cryptographic SRI
      if (sriHash) return true;
      const parsed = new URL(entryUrl, window.location.origin);
      return (
        parsed.hostname === window.location.hostname ||
        parsed.hostname === 'localhost' ||
        parsed.hostname === '127.0.0.1'
      );
    } catch {
      return false;
    }
  }, [entryUrl, sriHash]);

  useEffect(() => {
    let active = true;
    async function loadAndVerifyModule() {
      // Publisher verification is an authenticated Runtime operation.  Do not
      // turn the expected pre-login 401 into a terminal publisher failure;
      // this effect reruns after a successful login.
      if (isAuthResolving || !isAuthenticated) {
        if (active) setLoadingState({ status: 'idle' });
        return;
      }
      if (!isTrustedOrigin) {
        if (active) setLoadingState({ status: 'untrusted_origin' });
        return;
      }
      try {
        if (active) setLoadingState({ status: 'verifying' });
        // [D2] Trust-tier classification for this entry.
        const isRemotePinned = !!sriHash;
        // Resolve the trust tier for an already-validated manifest.
        //   signature present -> server-side publisher verification
        //   no signature      -> ONLY locally-served modules qualify, as
        //                        'unsigned-local' (read-only host APIs).
        async function resolveTier(manifestObj: any): Promise<ExtensionTier> {
          if (!manifestObj.signature) {
            if (import.meta.env.PROD) {
              throw { kind: 'publisher', reason: 'unsigned-extensions-prohibited-in-production' };
            }
            if (!isRemotePinned) return 'unsigned-local';
            throw { kind: 'publisher', reason: 'remote-without-signature' };
          }
          try {
            const res = await fetch('/api/v1/extensions/verify-publisher', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ manifest: manifestObj }),
            });
            const data = await res.json();
            if (res.status === 401) {
              window.dispatchEvent(new CustomEvent('agentv-auth-required'));
              throw { kind: 'publisher', reason: 'authentication-required' };
            }
            if (res.status === 403) {
              throw { kind: 'publisher', reason: 'publisher-verification-forbidden' };
            }
            if (!res.ok) {
              throw { kind: 'publisher', reason: data.reason || 'verification-unavailable' };
            }
            if (res.ok && data.valid) {
              // [Trust hardening] The BACKEND's classification is the ONLY
              // authority. A signed manifest cannot self-promote to
              // 'official' via its own tier field — that field is ignored.
              // In production OSS, community remote execution is disabled until
              // an isolation boundary exists. Only backend-verified official extensions mount.
              if (data.tier === 'official') {
                return 'official';
              }
              if (data.tier === 'community') {
                if (import.meta.env.PROD) {
                  throw { kind: 'publisher', reason: 'community-extensions-prohibited-in-production' };
                }
                return 'community';
              }
              throw { kind: 'publisher', reason: 'unrecognized-backend-tier' };
            }
            throw { kind: 'publisher', reason: data.reason || 'signature-mismatch' };
          } catch (err: any) {
            if (err && err.kind === 'publisher') throw err;
            // Server unreachable: fail-closed for remote modules; local dev
            // degrades to the restricted unsigned-local surface.
            if (!isRemotePinned && !import.meta.env.PROD) return 'unsigned-local';
            throw { kind: 'publisher', reason: 'verification-unavailable' };
          }
        }
        // If SRI hash is provided, enforce byte-level integrity verification
        if (isRemotePinned) {
          const res = await fetch(entryUrl);
          if (!res.ok) {
            throw new Error(`HTTP ${res.status}: Failed to fetch remote module.`);
          }
          const buffer = await res.arrayBuffer();
          const { valid, computed, algorithm } = await verifySubresourceIntegrity(buffer, sriHash);
          if (!valid) {
            console.error(`[ZeroTrust SRI] ${algorithm} digest mismatch for ${entryUrl}. Expected: ${sriHash}, Computed: ${computed}`);
            if (active) {
              setLoadingState({
                status: 'sri_failed',
                errorMessage: `Integrity check failed (${algorithm}): expected ${sriHash}, got ${computed}`,
                computedDigest: computed,
              });
            }
            return;
          }
          // Pre-execution Manifest Verification: deterministic sidecar .manifest.json contract
          let preManifest: any = null;
          try {
            const manifestUrl = entryUrl.replace(/\.[^/.]+$/, '') + '.manifest.json';
            const mRes = await fetch(manifestUrl);
            if (mRes.ok) {
              preManifest = await mRes.json();
            }
          } catch {
            // Sidecar manifest fetch failed
          }
          if (!preManifest && !import.meta.env.PROD) {
            try {
              const sourceText = new TextDecoder().decode(buffer);
              const match = sourceText.match(/(?:export\s+)?(?:const|let|var)?\s*manifest\s*=\s*(\{[\s\S]*?\n\s*\});?/);
              if (match) {
                preManifest = JSON.parse(match[1]);
              }
            } catch {
              // Static regex parse failed
            }
          }
          if (!preManifest) {
            if (active) {
              setLoadingState({
                status: 'contract_violation',
                violations: [
                  import.meta.env.PROD
                    ? "Production extension security policy strictly requires an external signed sidecar manifest (.manifest.json)."
                    : "Pre-execution verification failed: Remote extension must supply a statically verifiable signed manifest prior to module execution."
                ]
              });
            }
            return;
          }
          const preViolations = validateExtensionManifest(preManifest, { requireSignature: true });
          if (import.meta.env.PROD && preManifest.react_peer !== true) {
            preViolations.push('Production extensions must declare react_peer: true and use the host React singleton.');
          }
          if (preViolations.length > 0) {
            if (active) setLoadingState({ status: 'contract_violation', violations: preViolations });
            return;
          }
          // Enforce binding between requested entryUrl/sriHash and preManifest declarations
          const manifestRemoteEntry = (preManifest as any).remote_entry ?? (preManifest as any).remoteEntry;
          const manifestSriHash = (preManifest as any).sri_hash ?? (preManifest as any).sriHash;
          const bindingViolations: string[] = [];
          if (manifestRemoteEntry) {
            let matches = manifestRemoteEntry === entryUrl;
            if (!matches) {
              try {
                const normReq = new URL(entryUrl, window.location.origin).pathname;
                const normMan = new URL(manifestRemoteEntry, window.location.origin).pathname;
                matches = normReq === normMan;
              } catch {
                matches = false;
              }
            }
            if (!matches) {
              bindingViolations.push(
                `Manifest remote_entry mismatch: manifest declared '${manifestRemoteEntry}', but requested '${entryUrl}'`
              );
            }
          }
          if (manifestSriHash && sriHash && manifestSriHash !== sriHash) {
            bindingViolations.push(
              `Manifest sri_hash mismatch: manifest declared '${manifestSriHash}', but requested '${sriHash}'`
            );
          }
          if (bindingViolations.length > 0) {
            if (active) {
              setLoadingState({
                status: 'contract_violation',
                violations: bindingViolations,
              });
            }
            return;
          }
          const tier = await resolveTier(preManifest);
          // Zero-Trust TOCTOU Elimination: Load verified extension chunks and entry
          // from cryptographically checked in-memory Blobs rather than refetching over the network.
          const chunks = preManifest.verified_chunks || {};
          const chunkBlobUrls: Record<string, string> = {};
          const createdBlobUrls: string[] = [];

          for (const [chunkPath, chunkSri] of Object.entries(chunks)) {
            const resolvedEntryUrl = new URL(entryUrl, window.location.origin).toString();
            const chunkUrl = new URL(chunkPath, resolvedEntryUrl).toString();
            const chunkResponse = await fetch(chunkUrl, { cache: 'no-store' });
            if (!chunkResponse.ok) throw new Error(`HTTP ${chunkResponse.status}: Failed to fetch extension chunk.`);
            const chunkBuf = await chunkResponse.arrayBuffer();
            const verification = await verifySubresourceIntegrity(chunkBuf, chunkSri as string);
            if (!verification.valid) {
              throw new Error(`Integrity check failed for extension chunk '${chunkPath}'.`);
            }
            const chunkBlob = new Blob([chunkBuf], { type: 'application/javascript' });
            const blobUrl = URL.createObjectURL(chunkBlob);
            chunkBlobUrls[chunkPath] = blobUrl;
            createdBlobUrls.push(blobUrl);
          }

          let entryCode = new TextDecoder().decode(buffer);
          // Rewrite relative import paths to point to verified in-memory Blob URLs
          for (const [chunkPath, blobUrl] of Object.entries(chunkBlobUrls)) {
            const escaped = chunkPath.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
            const pattern = new RegExp(`(['"])(?:\\.\\/)?${escaped}(['"])`, 'g');
            entryCode = entryCode.replace(pattern, `$1${blobUrl}$2`);
          }

          const entryBlob = new Blob([entryCode], { type: 'application/javascript' });
          const entryBlobUrl = URL.createObjectURL(entryBlob);
          createdBlobUrls.push(entryBlobUrl);

          let mod: any;
          try {
            mod = await import(/* @vite-ignore */ entryBlobUrl);
          } finally {
            for (const bUrl of createdBlobUrls) {
              URL.revokeObjectURL(bUrl);
            }
          }
          const manifestObj = (mod as any)?.manifest || preManifest;
          // Mandatory manifest confirmation post-import
          const violations = validateExtensionManifest(manifestObj, { requireSignature: true });
          if (violations.length > 0) {
            console.error(`[ExtensionHost] Contract violations for ${entryUrl}:`, violations);
            if (active) setLoadingState({ status: 'contract_violation', violations });
            return;
          }
          const ResolvedComp = mod.default || mod[Object.keys(mod)[0]] || mod;
          extensionIdRef.current = manifestObj.extension_id || manifestObj.id || 'enterprise';
          if (active) setLoadingState({ status: 'ready', Component: ResolvedComp, tier, manifest: manifestObj });
        } else {
          if (import.meta.env.PROD) {
            console.error(`[ExtensionHost] Unsigned remote extensions without SRI pin are forbidden in production: ${entryUrl}`);
            if (active) {
              setLoadingState({
                status: 'load_error',
                errorMessage: 'Unsigned extension rejected in production. Extensions must specify a valid SRI hash and cryptographic signature.',
              });
            }
            return;
          }
          // Local/trusted-origin ESM without SRI pin (DEV mode only).
          // J1/P0 #5 Hardening: Pre-execution Manifest Validation.
          // Fetch source to parse statically declared manifest or .manifest.json BEFORE calling import().
          let preManifest: any = null;
          try {
            const res = await fetch(entryUrl);
            if (res.ok) {
              const srcText = await res.text();
              const match = srcText.match(/(?:export\s+)?(?:const|let|var)?\s*manifest\s*=\s*(\{[\s\S]*?\n\s*\});?/);
              if (match) {
                try {
                  preManifest = JSON.parse(match[1]);
                } catch {
                  // Json parse fallback
                }
              }
            }
          } catch {
            // Static fetch attempt failed
          }
          if (!preManifest) {
            try {
              const manifestUrl = entryUrl.replace(/\.[^/.]+$/, '') + '.manifest.json';
              const mRes = await fetch(manifestUrl);
              if (mRes.ok) {
                preManifest = await mRes.json();
              }
            } catch {
              // Manifest file fetch failed
            }
          }
          if (preManifest) {
            const preViolations = validateExtensionManifest(preManifest, { requireSignature: false });
            if (preViolations.length > 0 && active) {
              setLoadingState({ status: 'contract_violation', violations: preViolations });
              return;
            }
          }
          const mod = await import(/* @vite-ignore */ entryUrl);
          const manifestObj = (mod as any)?.manifest || preManifest;
          const violations = !manifestObj
            ? [
              "Module exports no 'manifest' — every extension must declare its identity, capabilities and host-API usage (RuntimeExtension contract).",
            ]
            : validateExtensionManifest(manifestObj, { requireSignature: false });
          if (violations.length > 0 && active) {
            setLoadingState({ status: 'contract_violation', violations });
            return;
          }
          const tier = await resolveTier(manifestObj);
          const ResolvedComp = mod.default || mod[Object.keys(mod)[0]] || mod;
          extensionIdRef.current = manifestObj?.extension_id || manifestObj?.id || 'enterprise';
          if (active) setLoadingState({ status: 'ready', Component: ResolvedComp, tier, manifest: manifestObj });
        }
      } catch (err: any) {
        console.error(`[ZeroTrust Loader] Error mounting module ${entryUrl}:`, err);
        if (!active) return;
        if (err && err.kind === 'publisher') {
          // [P1.7/V06] Publisher verification failures carry a structured
          // `reason` (not a `message`). They must surface as the actionable
          // publisher_failed state; routing them through load_error hid the
          // actual trust failure from operators.
          setLoadingState({
            status: 'publisher_failed',
            publisherReason: String(err.reason || 'unknown'),
          });
          return;
        }
        setLoadingState({
          status: 'load_error',
          errorMessage: err?.message || 'Module evaluation failed.',
        });
      }
    }
    loadAndVerifyModule();
    return () => {
      active = false;
    };
  }, [entryUrl, sriHash, isTrustedOrigin, isAuthenticated, isAuthResolving]);
  if (loadingState.status === 'untrusted_origin') {
    return (
      <ExtensionLoadError
        title="Untrusted Extension Origin Blocked"
        entryUrl={entryUrl}
        message="Module origin is outside the trusted domain policy and was blocked by Zero-Trust security rules."
      />
    );
  }
  if (loadingState.status === 'sri_failed') {
    return (
      <ExtensionLoadError
        title="Subresource Integrity (SRI) Violation"
        entryUrl={entryUrl}
        violations={[
          `Expected: ${sriHash}`,
          `Actual: ${loadingState.computedDigest}`,
        ]}
        message="Cryptographic integrity mismatch detected. Execution blocked to prevent tamper attacks."
      />
    );
  }
  if (loadingState.status === 'publisher_failed') {
    return (
      <ExtensionLoadError
        title={loadingState.publisherReason === 'authentication-required' ? 'Sign in to verify publisher' : 'Publisher Verification Failed'}
        entryUrl={entryUrl}
        violations={[`Reason: ${loadingState.publisherReason}`]}
        message={
          loadingState.publisherReason === 'authentication-required'
            ? 'Publisher verification requires an authenticated Runtime session. Sign in and try again.'
            : loadingState.publisherReason === 'publisher-verification-forbidden'
              ? 'The current account does not have permission to verify this publisher.'
              : loadingState.publisherReason === 'community-extensions-prohibited-in-production'
            ? 'Production console strictly enforces official signed extensions only. Community remote extensions are disabled until an isolation boundary exists.'
            : 'The manifest signature could not be verified against the runtime trust root. Unsigned LOCAL extensions are limited to read-only APIs; remote extensions require a verified publisher.'
        }
      />
    );
  }
  if (loadingState.status === 'contract_violation') {
    return (
      <ExtensionLoadError
        title={`Extension Contract Violation (api ${EXTENSION_CONTRACT_VERSION})`}
        entryUrl={entryUrl}
        violations={loadingState.violations}
        message="SRI proves bytes, not trust: extensions must present a signed manifest with declared capabilities."
      />
    );
  }
  if (loadingState.status === 'load_error') {
    return (
      <ExtensionLoadError
        title="Failed to Load Extension Module"
        entryUrl={entryUrl}
        message={loadingState.errorMessage}
      />
    );
  }
  if (loadingState.status === 'ready' && loadingState.Component) {
    const Component = loadingState.Component;
    const tier: ExtensionTier = loadingState.tier ?? 'unsigned-local';
    if (route && !((loadingState.manifest?.capabilities || []).some((cap: string) => cap === 'routes' || cap === 'navigation'))) {
      return <ExtensionLoadError title="Extension Contract Violation" entryUrl={entryUrl} message="Extension manifest does not declare a route capability." />;
    }
    return (
      <ExtensionHostProvider tier={tier} manifest={loadingState.manifest}>
        {tier === 'unsigned-local' && (
          <div className="bg-amber-500/10 border-b border-amber-500/20 px-6 py-2 flex items-center gap-2 text-[10px] text-amber-300 font-medium shrink-0">
            <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
            <span>
              LOCAL EXTENSION — unsigned. Mounted with READ-ONLY host APIs only;
              routes/nav contributions are flagged in navigation.
            </span>
          </div>
        )}
        <RemoteErrorBoundary entryUrl={entryUrl}>
          <Component context={extensionContext.context} switchContext={extensionContext.switchContext} authorizedFetch={extensionContext.authorizedFetch} route={route} />
        </RemoteErrorBoundary>
      </ExtensionHostProvider>
    );
  }
  return (
    <div className="flex h-full min-h-[400px] items-center justify-center p-8">
      <div className="flex flex-col items-center gap-3">
        <div className="w-8 h-8 border-2 border-indigo-500 border-t-transparent rounded-full animate-spin" />
        <span className="text-xs font-mono text-slate-400">
          {sriHash ? 'Verifying cryptographic subresource integrity...' : 'Loading module...'}
        </span>
      </div>
    </div>
  );
};
const ConsoleLayout: React.FC = () => {
  const location = useLocation();
  // [P1-15] RBAC is presentation gating only. The role shown here comes from
  // the server (/api/auth/me); there is no client-side persona switching.
  const {
    user,
    role,
    isAuthenticated,
    isAuthResolving,
    isLoginModalOpen,
    openLoginModal,
    closeLoginModal,
    logout,
    canRunEval,
    canAccessSettings,
    canEditScenario,
    canVerifyCert,
    hasPermission,
  } = useRBAC();
  const [isCmdOpen, setIsCmdOpen] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [toasts, setToasts] = useState<{ id: string; message: string; type: string }[]>([]);
  const [expandedGroups, setExpandedGroups] = useState<Record<string, boolean>>({
    Verify: true,
    Author: true,
    Inspect: true,
    Audit: true,
    Advanced: false,
    Settings: false,
  });
  // Authoritative RuntimeHealth (P0-1) + operating mode (P0-5).
  const {
    data: runtimeHealth,
    error: healthError,
  } = useQuery({
    queryKey: ['runtime-health'],
    queryFn: async () => {
      const res = await fetch('/api/status');
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      return res.json();
    },
    refetchInterval: 30_000,
    retry: 1,
  });
  // Dynamic Manifest Query (TanStack Query)
  const { data: remoteNav } = useQuery({
    queryKey: ['console-nav-registry'],
    queryFn: async () => {
      const res = await fetch('/api/nav');
      if (!res.ok) return null;
      const data = await res.json();
      return Array.isArray(data) ? data : (data.nav || []);
    },
    staleTime: 60_000,
    enabled: !isAuthResolving,
  });
  useEffect(() => {
    const handleToast = (e: Event) => {
      const detail = (e as CustomEvent).detail;
      const id = Math.random().toString(36).substr(2, 9);
      setToasts(prev => [...prev, { id, ...detail }]);
      setTimeout(() => {
        setToasts(prev => prev.filter(t => t.id !== id));
      }, 4000);
    };
    window.addEventListener('agentv-toast', handleToast);
    // [N2/J2 Scoped Network & Auth Signaling Interceptor]
    const originalFetch = window.fetch;
    const isInternalApi = (urlStr: string): boolean => {
      if (!urlStr) return false;
      try {
        const parsed = new URL(urlStr, window.location.origin);
        if (parsed.origin !== window.location.origin) return false;
        return parsed.pathname.startsWith('/api/') || parsed.pathname.startsWith('/v1/');
      } catch {
        return urlStr.startsWith('/api/') || urlStr.startsWith('/v1/');
      }
    };
    const isAmbientBackgroundApi = (urlStr: string): boolean => {
      try {
        const parsed = new URL(urlStr, window.location.origin);
        const p = parsed.pathname;
        return (
          p.startsWith('/api/scenarios') ||
          p.startsWith('/api/v1/doctor') ||
          p.startsWith('/api/v1/agent-targets') ||
          p.startsWith('/api/runs') ||
          p.startsWith('/api/v1/extensions/verify-publisher') ||
          p.startsWith('/api/auth/') ||
          p.startsWith('/api/status') ||
          p.startsWith('/api/nav') ||
          p.startsWith('/api/info') ||
          p.startsWith('/api/ping')
        );
      } catch {
        return false;
      }
    };
    window.fetch = async (...args) => {
      const urlStr = typeof args[0] === 'string' ? args[0] : (args[0] as Request)?.url || '';
      if (!isInternalApi(urlStr)) {
        return originalFetch(...args);
      }
      try {
        const response = await originalFetch(...args);
        if (
          // A 401 means the session is absent or expired.  A 403 means the
          // session is valid but lacks permission (for example, a
          // Configuration Center scope or permission).  Prompting to log in
          // again for a 403 creates an authentication loop that cannot grant
          // the missing authorization.
          response.status === 401 &&
          !isAmbientBackgroundApi(urlStr) &&
          !window.location.pathname.startsWith('/trust') &&
          !window.location.pathname.startsWith('/verify')
        ) {
          window.dispatchEvent(new CustomEvent('agentv-auth-required'));
          window.dispatchEvent(
            new CustomEvent('agentv-toast', {
              detail: {
                type: 'error',
                title: 'Authentication Required',
                message: 'Active PBAC session required. Please authenticate.',
              },
            })
          );
        }
        return response;
      } catch (err: any) {
        window.dispatchEvent(
          new CustomEvent('agentv-toast', {
            detail: {
              type: 'error',
              title: 'Harness Connection Error',
              message: err?.message || 'Failed to communicate with AgentV Console API backend.',
            },
          })
        );
        throw err;
      }
    };
    return () => {
      window.removeEventListener('agentv-toast', handleToast);
      window.fetch = originalFetch;
    };
  }, []);

  const toggleGroup = (title: string) => {
    setExpandedGroups(prev => ({ ...prev, [title]: !prev[title] }));
  };
  // [G6] Navigation is organized around user jobs, not internal feature
  // names. Primary jobs are expanded by default; power tools live in the
  // collapsed "Advanced" group and stay reachable via routes/⌘K.
  const baseNavGroups: NavGroup[] = [
    {
      title: 'Verify',
      items: [
        { name: 'New Verification', path: '/', icon: <Home className="w-4 h-4" />, required_permissions: ['eval:trigger'] },
      ],
    },
    {
      title: 'Author',
      items: [
        { name: 'Scenario Library', path: '/scenarios', icon: <FileText className="w-4 h-4" /> },
        { name: 'Visual Composer', path: '/editor', icon: <Activity className="w-4 h-4" /> },
      ],
    },
    {
      title: 'Inspect',
      items: [
        { name: 'Runs & History', path: '/reports', icon: <BarChart2 className="w-4 h-4" /> },
        { name: 'Live Debugger', path: '/debugger', icon: <Play className="w-4 h-4" /> },
      ],
    },
    {
      title: 'Audit',
      items: [
        { name: 'Evidence Packages & Certs', path: '/reports?view=packages', icon: <FileText className="w-4 h-4" /> },
        { name: 'Trust Center', path: '/trust', icon: <ShieldCheck className="w-4 h-4" /> },
      ],
    },
    {
      title: 'Advanced',
      items: [
        { name: 'Triage Center', path: '/triage', icon: <AlertTriangle className="w-4 h-4" /> },
        { name: 'Adversarial Mutator', path: '/mutator', icon: <Sparkles className="w-4 h-4" /> },
        { name: 'Spec-to-Eval Importer', path: '/spec-import', icon: <FileText className="w-4 h-4" /> },
        { name: 'Failure Corpus', path: '/failures', icon: <Database className="w-4 h-4" /> },
      ],
    },
    {
      title: 'System',
      items: [
        { name: 'Documentation', path: '/docs', icon: <BookOpen className="w-4 h-4" /> },
        { name: 'Settings & Security', path: '/settings', icon: <Settings className="w-4 h-4" /> },
      ],
    },
  ];
  // Merge dynamic plugin groups with core built-in navigation
  const navGroups = useMemo(() => {
    return mergeNavManifest(baseNavGroups, remoteNav);
  }, [remoteNav]);
  const headerExtensions = useMemo(
    () => (Array.isArray(remoteNav) ? remoteNav.filter(item => item?.slot === 'header' && item?.remoteEntry) : []),
    [remoteNav],
  );
  // Verified-permission-only navigation gating.
  const isNavItemRestricted = (item: NavItem): boolean => {
    // Admin / wildcard bypass
    if (user?.permissions?.includes('*') || role === 'System Admin') return false;
    if (item.required_permissions && item.required_permissions.length > 0) {
      if (!item.required_permissions.every(permission => hasPermission(permission))) return true;
    }
    if (item.path === '/' && !canRunEval) return true;
    if (item.path === '/settings' && !canAccessSettings) return true;
    if (item.path === '/editor' && !canEditScenario) return true;
    if (item.path === '/trust' && !canVerifyCert) return true;
    if (item.path === '/mutator' && !canEditScenario) return true;
    return false;
  };
  const roleColors: Record<string, string> = {
    'System Admin': 'text-indigo-400 bg-indigo-500/10 border-indigo-500/20',
    'Compliance Auditor': 'text-cyan-400 bg-cyan-500/10 border-cyan-500/20',
    'Scenario Designer': 'text-emerald-400 bg-emerald-500/10 border-emerald-500/20',
    'MultiAgentOps Eng.': 'text-amber-400 bg-amber-500/10 border-amber-500/20',
    'Viewer': 'text-slate-400 bg-slate-500/10 border-slate-500/20',
  };
  if (isAuthResolving) {
    return (
      <div className="flex h-screen w-screen items-center justify-center bg-slate-950 text-slate-400">
        <div className="flex flex-col items-center gap-3">
          <div className="w-8 h-8 rounded-full border-2 border-cyan-500 border-t-transparent animate-spin" />
          <span className="font-mono text-xs uppercase tracking-wider text-slate-300">
            Initializing Security Context...
          </span>
        </div>
      </div>
    );
  }
  return (
    <div className="flex h-screen w-screen overflow-hidden bg-navy-base font-sans antialiased text-slate-200">
      <CommandPalette isOpen={isCmdOpen} setIsOpen={setIsCmdOpen} />
      {/* Sidebar Navigation */}
      <aside
        className={`bg-slate-950/40 border-r border-slate-900 flex flex-col shrink-0 transition-all duration-300 ${sidebarCollapsed ? 'w-16' : 'w-64'
          }`}
      >
        {/* Header / Brand */}
        <div className="h-14 border-b border-slate-900 flex items-center justify-between px-3">
          {sidebarCollapsed ? (
            <img
              src="/favicon.png"
              alt="AgentV"
              className="w-8 h-8 rounded-lg object-contain"
            />
          ) : (
            <div className="flex items-center gap-2 min-w-0">
              <img
                src="/logo-premium.png"
                alt="AgentV Console"
                className="h-8 w-auto object-contain rounded"
              />
              <div className="flex flex-col min-w-0">
                <span className="font-bold text-xs tracking-wide text-white uppercase leading-tight">AgentV Console</span>
                <span className="text-[9px] text-slate-500 font-medium leading-tight"></span>
              </div>
            </div>
          )}
          <button
            onClick={() => setSidebarCollapsed(!sidebarCollapsed)}
            className="p-1.5 rounded-lg hover:bg-slate-900 text-slate-400 hover:text-white transition-colors shrink-0"
          >
            <Menu className="w-4 h-4" />
          </button>
        </div>
        {/* Navigation Groups */}
        <div className="flex-1 overflow-y-auto p-3 space-y-4">
          {navGroups.map(group => {
            const isExpanded = expandedGroups[group.title] ?? true;
            return (
              <div key={group.title} className="space-y-1">
                {/* Group Heading */}
                {!sidebarCollapsed && (
                  <button
                    onClick={() => toggleGroup(group.title)}
                    className="flex items-center justify-between w-full px-2.5 py-1 text-left text-[10px] font-bold text-slate-500 uppercase tracking-wider hover:text-slate-400"
                  >
                    <span>{group.title}</span>
                    {isExpanded ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
                  </button>
                )}
                {/* Group Items */}
                {(isExpanded || sidebarCollapsed) && (
                  <div className="space-y-0.5">
                    {group.items.map(item => {
                      const currentUrl = location.pathname + location.search;
                      const isActive = item.path.includes('?')
                        ? currentUrl === item.path
                        : location.pathname === item.path && (!location.search || !location.search.includes('view='));
                      const restricted = isNavItemRestricted(item);
                      const isExternal = item.path.startsWith('http://') || item.path.startsWith('https://');
                      if (restricted) {
                        return (
                          <div
                            key={item.id || item.name}
                            title="Restricted: insufficient verified permissions"
                            className="flex items-center gap-3 px-3 py-2 rounded-lg text-xs border border-transparent text-slate-600 opacity-50 cursor-not-allowed select-none"
                          >
                            <div className="shrink-0">{item.icon}</div>
                            {!sidebarCollapsed && <span className="truncate">{item.name}</span>}
                            {!sidebarCollapsed && <span className="ml-auto text-[8px] uppercase tracking-wider text-slate-600 font-bold">🔒</span>}
                          </div>
                        );
                      }
                      if (isExternal) {
                        return (
                          <a
                            key={item.id || item.path || item.name}
                            href={item.path}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="flex items-center gap-3 px-3 py-2 rounded-lg text-xs border border-transparent text-slate-400 hover:text-white hover:bg-slate-900/60 transition-all group"
                          >
                            <div className="shrink-0 group-hover:scale-110 transition-transform">{item.icon}</div>
                            {!sidebarCollapsed && <span className="truncate">{item.name}</span>}
                            {!sidebarCollapsed && <ExternalLink className="w-3 h-3 ml-auto opacity-50" />}
                          </a>
                        );
                      }
                      return (
                        <Link
                          key={item.id || item.name}
                          to={item.path}
                          className={`flex items-center gap-3 px-3 py-2 rounded-lg text-xs transition-all ${isActive
                            ? 'bg-indigo-600/10 text-indigo-400 border border-indigo-500/20 font-semibold'
                            : 'text-slate-400 hover:text-white hover:bg-slate-900/60 border border-transparent'
                            }`}
                        >
                          <div className="shrink-0">{item.icon}</div>
                          {!sidebarCollapsed && <span className="truncate">{item.name}</span>}
                          {!sidebarCollapsed && item.badge && (
                            <span className="ml-auto px-1.5 py-0.5 rounded text-[8px] font-bold uppercase tracking-wider bg-indigo-500/20 text-indigo-300 border border-indigo-500/30">
                              {item.badge}
                            </span>
                          )}
                          {!sidebarCollapsed && !item.badge && item.tier === 'local' && (
                            <span
                              title="[D2] Unsigned/local extension: read-only host APIs only."
                              className="ml-auto px-1.5 py-0.5 rounded text-[8px] font-bold uppercase tracking-wider bg-amber-500/15 text-amber-300 border border-amber-500/30"
                            >
                              LOCAL
                            </span>
                          )}
                        </Link>
                      );
                    })}
                  </div>
                )}
              </div>
            );
          })}
        </div>
        {/* Global User Profile Footer */}
        <div className="p-3 border-t border-slate-900 bg-slate-950/20">
          <div className="flex items-center justify-between gap-2">
            {!sidebarCollapsed && (
              <div className="flex flex-col min-w-0">
                <span className="text-[11px] font-bold text-slate-300 truncate">{user?.name || 'Local Operator'}</span>
                <span className="text-[9px] font-mono text-slate-500 truncate">{user?.id || 'dev@local'}</span>
              </div>
            )}
            <span
              className={`px-2 py-0.5 rounded text-[9px] font-mono uppercase font-bold border shrink-0 ${roleColors[role] || 'text-slate-400'
                }`}
            >
              {sidebarCollapsed ? role[0] : role}
            </span>
          </div>
        </div>
      </aside>
      {/* Main Content Area */}
      <div className="flex-1 flex flex-col min-w-0 overflow-hidden">
        {/* Top Operational Bar */}
        <header className="h-14 border-b border-slate-900 bg-slate-950/40 flex items-center justify-between px-6 shrink-0">
          <div className="flex items-center gap-4">
            <button
              onClick={() => setIsCmdOpen(true)}
              className="flex items-center gap-2 px-3 py-1.5 rounded-lg bg-slate-900/80 hover:bg-slate-900 border border-slate-800 text-xs text-slate-400 hover:text-white transition-all shadow-inner"
            >
              <Terminal className="w-3.5 h-3.5 text-indigo-400" />
              <span>Search actions...</span>
              <kbd className="text-[9px] font-mono bg-slate-950 px-1.5 py-0.5 rounded border border-slate-800 text-slate-500">
                ⌘K
              </kbd>
            </button>
          </div>
          <div className="flex items-center gap-3">
            {/* User Persona & Authentication Gateway */}
            {isAuthenticated ? (
              <div className="flex items-center gap-2 bg-slate-900/80 border border-slate-800 rounded-lg px-2.5 py-1 text-xs">
                <span className="w-2 h-2 rounded-full bg-emerald-400" />
                <span className="text-slate-300 font-medium">{user?.name || 'Operator'}</span>
                <span className="text-[10px] bg-slate-800 text-cyan-400 px-1.5 py-0.5 rounded border border-slate-700 font-mono">
                  {role}
                </span>
                <button
                  onClick={logout}
                  className="ml-1 text-[11px] text-slate-400 hover:text-rose-400 transition-colors cursor-pointer"
                  title="Sign Out"
                >
                  Logout
                </button>
              </div>
            ) : (
              <button
                onClick={openLoginModal}
                className="flex items-center gap-1.5 px-3 py-1 bg-gradient-to-r from-cyan-600 to-blue-600 hover:from-cyan-500 hover:to-blue-500 text-white text-xs font-semibold rounded-lg shadow cursor-pointer transition-all"
              >
                <Shield className="w-3.5 h-3.5" />
                <span>Sign In</span>
              </button>
            )}
            {headerExtensions.map(item => (
              <RemoteComponentLoader
                key={item.id || item.remoteEntry}
                entryUrl={item.remoteEntry}
                sriHash={item.sriHash || item.integrity || item.sri}
              />
            ))}
            {/* Authoritative Runtime Health (P0-1): server-derived only.
                Never render READY without a successful health verification. */}
            {(() => {
              const h = runtimeHealth;
              const status = healthError
                ? 'UNREACHABLE'
                : (h?.status as string | undefined) ?? 'UNREACHABLE';
              const cls =
                status === 'HEALTHY'
                  ? 'bg-emerald-500/10 border-emerald-500/20 text-emerald-400'
                  : status === 'DEGRADED'
                    ? 'bg-amber-500/10 border-amber-500/20 text-amber-400'
                    : 'bg-red-500/10 border-red-500/20 text-red-400';
              const dotCls =
                status === 'HEALTHY'
                  ? 'bg-emerald-400 animate-pulse'
                  : status === 'DEGRADED'
                    ? 'bg-amber-400'
                    : 'bg-red-500';
              const label =
                status === 'HEALTHY' ? 'RUNTIME READY' : `RUNTIME ${status}`;
              const title = [
                `mode: ${h?.mode ?? 'unknown'}`,
                `version: ${h?.version ?? '?'}`,
                `heartbeat: ${h?.last_heartbeat ?? 'never'}`,
                ...Object.entries(h?.dependencies ?? {}).map(
                  ([k, v]) => `${k}: ${v}`
                ),
                ...(h?.details ?? []),
              ].join('\n');
              return (
                <div
                  title={title}
                  className={`flex items-center gap-2 px-2.5 py-1 rounded-full border text-[10px] font-mono cursor-help ${cls}`}
                >
                  <span className={`w-1.5 h-1.5 rounded-full ${dotCls}`} />
                  <span>{label}</span>
                </div>
              );
            })()}
          </div>
        </header>
        {/* Demo-mode banner (P0-5): production never shows it. */}
        {runtimeHealth?.mode === 'demo' && (
          <div className="px-6 py-1.5 bg-amber-500/10 border-b border-amber-500/20 text-[11px] font-mono text-amber-300 flex items-center gap-2">
            🔬 DEMO MODE — sample data & simulated executions. This is not independent
            verification of your agent.
          </div>
        )}

        {/* Page Content Viewport */}
        <main className="flex-1 overflow-y-auto bg-navy-base">
          <Outlet />
        </main>
      </div>
      {/* Global Toast Container */}
      <div className="fixed top-4 right-4 z-50 space-y-2 pointer-events-none">
        {toasts.map(t => (
          <div
            key={t.id}
            className={`p-4 rounded-xl border shadow-2xl backdrop-blur bg-slate-900/90 text-xs text-white max-w-sm pointer-events-auto flex items-start gap-3 transition-all transform duration-300 animate-slide-in ${t.type === 'error' ? 'border-red-500/20 text-red-300' :
              t.type === 'success' ? 'border-emerald-500/20 text-emerald-300' :
                t.type === 'warning' ? 'border-amber-500/20 text-amber-300' :
                  'border-indigo-500/20 text-indigo-300'
              }`}
          >
            {t.type === 'error' && <AlertTriangle className="w-4 h-4 text-red-400 shrink-0 mt-0.5" />}
            {t.type === 'success' && <CheckCircle2 className="w-4 h-4 text-emerald-400 shrink-0 mt-0.5" />}
            {t.type === 'warning' && <AlertTriangle className="w-4 h-4 text-amber-400 shrink-0 mt-0.5" />}
            {t.type === 'info' && <Server className="w-4 h-4 text-indigo-400 shrink-0 mt-0.5" />}
            <span className="leading-relaxed font-semibold">{t.message}</span>
          </div>
        ))}
      </div>
      {/* Authentication Gateway Modal */}
      <LoginModal
        isOpen={isLoginModalOpen}
        onClose={closeLoginModal}
        canDismiss={true}
      />
    </div>
  );
};
const RemoteRouteGuard: React.FC<{ item: any }> = ({ item }) => {
  const { hasPermission } = useRBAC();
  const requiredPerm = item.required_permission || item.permission;
  const requiredPermissions = Array.isArray(item.required_permissions)
    ? item.required_permissions
    : requiredPerm ? [requiredPerm] : [];
  if (!requiredPermissions.every((permission: string) => hasPermission(permission))) {
    return (
      <div className="p-8 text-center text-slate-400">
        <h3 className="text-lg font-bold text-red-400 mb-2">Access Denied</h3>
        <p className="text-sm">Verified permission is required to access this extension view.</p>
      </div>
    );
  }
  return (
    <RemoteComponentLoader
      entryUrl={item.remoteEntry}
      sriHash={item.sriHash || item.integrity || item.sri}
      route={{ path: item.path, label: item.name || item.path, required_permissions: requiredPermissions }}
    />
  );
};
const PermissionRouteGuard: React.FC<{
  permissions: string[];
  element: React.ReactElement;
}> = ({ permissions, element }) => {
  const { hasPermission, user, role } = useRBAC();
  if (user?.permissions?.includes('*') || role === 'System Admin') return element;
  if (!permissions.every(p => hasPermission(p))) {
    return (
      <div className="p-8 text-center text-slate-400">
        <h3 className="text-lg font-bold text-red-400 mb-2">Access Denied</h3>
        <p className="text-sm">Verified permission is required to access this view.</p>
      </div>
    );
  }
  return element;
};
const RootVerificationRoute: React.FC = () => {
  const { canRunEval, hasPermission } = useRBAC();
  const { data: remoteNav } = useQuery({
    queryKey: ['console-nav-registry'],
    queryFn: async () => {
      const res = await fetch('/api/nav');
      if (!res.ok) return null;
      const data = await res.json();
      return Array.isArray(data) ? data : data.nav || [];
    },
    staleTime: 60_000,
  });

  // Resolve enterprise navigation exclusively from signed extension manifests
  const enterpriseTriageRoute = useMemo(() => {
    if (!remoteNav || !Array.isArray(remoteNav)) return null;
    const match = remoteNav.find(
      (item: any) =>
        item &&
        item.remoteEntry &&
        (item.path === '/enterprise/hitl-triage' ||
          item.path === 'enterprise/hitl-triage' ||
          item.id === 'hitl-triage' ||
          item.id === 'enterprise-triage')
    );
    return match ? (match.path.startsWith('/') ? match.path : `/${match.path}`) : null;
  }, [remoteNav]);

  // Hooks must run in the same order before we branch on a newly-authenticated
  // user's permissions.  Otherwise login changes this component from the
  // memoized enterprise path to an early return and React unmounts the UI.
  if (canRunEval) {
    return <VerificationWorkflowPage />;
  }

  if (
    hasPermission('enterprise.triage.read') ||
    hasPermission('enterprise:triage:read') ||
    hasPermission('hitl:resolve') ||
    hasPermission('hitl.resolve')
  ) {
    if (enterpriseTriageRoute) {
      return <Navigate to={enterpriseTriageRoute} replace />;
    }
    // OSS Core fallback: navigate to OSS triage route
    return <Navigate to="/triage" replace />;
  }
  if (
    hasPermission('eval:read') ||
    hasPermission('eval.read') ||
    hasPermission('runs:read') ||
    hasPermission('runs.read')
  ) {
    return <Navigate to="/reports" replace />;
  }
  return (
    <div className="p-8 text-center text-slate-400">
      <h3 className="text-lg font-bold text-red-400 mb-2">Access Denied</h3>
      <p className="text-sm">Verified evaluation execution permission (eval:trigger) is required to access the verification runner.</p>
    </div>
  );
};
export function ConsoleRoutes() {
  const { data: remoteNav } = useQuery({
    queryKey: ['console-nav-registry'],
    queryFn: async () => {
      const res = await fetch('/api/nav');
      if (!res.ok) return null;
      const data = await res.json();
      return Array.isArray(data) ? data : data.nav || [];
    },
    staleTime: 60_000,
  });
  const remoteRoutes = useMemo(() => {
    if (!remoteNav || !Array.isArray(remoteNav)) return [];
    return remoteNav.filter(
      (item: any) =>
        item &&
        item.remoteEntry &&
        item.path &&
        !item.path.startsWith('http://') &&
        !item.path.startsWith('https://')
    );
  }, [remoteNav]);
  return (
    <Routes>
      <Route element={<ConsoleLayout />}>
        {/* Primary Product Spine (P1-12): Connect → Verify → Diagnose */}
        <Route path="/" element={<RootVerificationRoute />} />
        <Route path="/dashboard" element={<DashboardPage />} />
        {/* Runtime OSS Core Screens */}
        <Route path="/scenarios" element={<ScenarioLibraryPage />} />
        <Route
          path="/scenarios/compose"
          element={<PermissionRouteGuard permissions={['scenarios:write']} element={<ScenarioComposerPage />} />}
        />
        <Route
          path="/editor"
          element={<PermissionRouteGuard permissions={['scenarios:write']} element={<ScenarioComposerPage />} />}
        />
        {/* [G1] The standalone runner page was folded into the verification
            workflow's Advanced execution settings drawer. Old /runner links
            redirect to the primary spine. */}
        <Route path="/runner" element={<Navigate to="/" replace />} />
        <Route path="/debugger" element={<LiveDebuggerPage />} />
        <Route path="/reports" element={<RunsReportsPage />} />
        <Route path="/runs" element={<RunsReportsPage />} />
        <Route path="/evidence" element={<RunsReportsPage />} />
        <Route path="/evidence/packages" element={<RunsReportsPage />} />
        <Route path="/trust" element={<TrustCenterPage />} />
        <Route path="/docs" element={<DocsPage />} />
        <Route path="/docs/:docId" element={<DocsPage />} />
        <Route path="/settings" element={<SettingsPage />} />
        {/* Runtime OSS Diagnostics & Tooling */}
        <Route path="/spec-import" element={<SpecToEvalImporter />} />
        <Route
          path="/mutator"
          element={<PermissionRouteGuard permissions={['scenarios:write']} element={<AdversarialMutator />} />}
        />
        <Route path="/failures" element={<FailureCorpus />} />
        <Route path="/triage" element={<Triage />} />
        {/* Dynamic Micro-Frontend Remote Routes (Control Plane extensions).
            Enterprise routes are NOT declared in OSS; they exist only when a
            signed extension manifest contributes them via /api/nav. */}
        {remoteRoutes.map((item: any) => (
          <Route
            key={item.path}
            path={item.path.startsWith('/') ? item.path : `/${item.path}`}
            element={<RemoteRouteGuard item={item} />}
          />
        ))}
      </Route>
    </Routes>
  );
}
const getConsoleBasename = () => {
  if (typeof window !== 'undefined' && window.location.pathname.startsWith('/v2')) {
    return '/v2';
  }
  return '';
};
export function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <RBACProvider>
        <BrowserRouter basename={getConsoleBasename()}>
          <ConsoleRoutes />
        </BrowserRouter>
      </RBACProvider>
    </QueryClientProvider>
  );
}
export default App;
