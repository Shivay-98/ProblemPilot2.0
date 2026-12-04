'use client';

import React, { useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { DeploymentRecord } from '@/types';
import { CloudLightning, ExternalLink, CheckCircle2, Clock, Globe, AlertCircle, RotateCcw } from 'lucide-react';

export default function DeploymentsPage() {
  const [deployments, setDeployments] = useState<DeploymentRecord[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [rollingBackId, setRollingBackId] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  const loadDeployments = async () => {
    try {
      const list = await api.getDeployments();
      setDeployments(list);
    } catch (err) {
      console.error('Failed to load deployments:', err);
    } finally {
      setIsLoading(false);
    }
  };

  useEffect(() => {
    loadDeployments();
  }, []);

  const handleRollback = async (deploymentId: string) => {
    setRollingBackId(deploymentId);
    setStatusMessage(null);
    try {
      const res = await api.rollbackDeployment(deploymentId);
      setStatusMessage(res.message || res.error || 'Rollback action processed.');
      await loadDeployments();
    } catch (err: any) {
      setStatusMessage(`Rollback failed: ${err.message}`);
    } finally {
      setRollingBackId(null);
    }
  };

  return (
    <div className="space-y-8">
      <div>
        <h1 className="text-2xl font-black text-white">Cloud Deployments & Health Checks</h1>
        <p className="mt-1 text-xs text-slate-400">
          History of all autonomous and guided production cloud builds, live endpoints, and health probes.
        </p>
      </div>

      {statusMessage && (
        <div className="rounded-xl border border-brand-500/40 bg-brand-500/10 p-3 text-xs text-brand-200">
          {statusMessage}
        </div>
      )}

      {isLoading ? (
        <div className="space-y-3">
          {[1, 2].map((i) => (
            <div key={i} className="h-28 rounded-2xl border border-border-subtle bg-surface-300/40 animate-pulse" />
          ))}
        </div>
      ) : deployments.length === 0 ? (
        <div className="rounded-2xl border border-border-subtle bg-surface-300/40 p-12 text-center">
          <CloudLightning className="mx-auto h-12 w-12 text-slate-500 mb-3" />
          <h3 className="text-sm font-bold text-white">No Cloud Deployments Executed</h3>
          <p className="mt-1 text-xs text-slate-400">
            When you build and deploy a project, its manifests and live verification status will appear here.
          </p>
        </div>
      ) : (
        <div className="space-y-4">
          {deployments.map((dep) => {
            const liveUrl = dep.deploy_url || dep.deployment_url;
            return (
              <div
                key={dep.id}
                className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 rounded-2xl border border-border-subtle bg-surface-300/80 p-5 shadow-md"
              >
                <div>
                  <div className="flex items-center gap-2 mb-1">
                    <span className="rounded bg-brand-500/20 px-2 py-0.5 text-[10px] font-bold text-brand-300 uppercase">
                      Provider: {dep.provider}
                    </span>
                    <span className="text-xs text-slate-400 font-mono">
                      Project: {dep.project_id.slice(0, 8)}
                    </span>
                    <span className="text-[10px] text-slate-400 font-mono uppercase">
                      ({dep.status})
                    </span>
                  </div>

                  {liveUrl ? (
                    <div className="flex items-center gap-2 mt-1">
                      <Globe className="h-4 w-4 text-accent-emerald" />
                      <a
                        href={liveUrl}
                        target="_blank"
                        rel="noreferrer"
                        className="text-xs font-mono text-brand-300 hover:underline flex items-center gap-1"
                      >
                        <span>{liveUrl}</span>
                        <ExternalLink className="h-3 w-3" />
                      </a>
                    </div>
                  ) : (
                    <div className="flex items-center gap-2 mt-1 text-xs text-slate-400">
                      <AlertCircle className="h-3.5 w-3.5 text-amber-400" />
                      <span>{dep.error_details || 'No public URL assigned (manifest-only or blocked by credentials)'}</span>
                    </div>
                  )}
                </div>

                <div className="flex items-center gap-3">
                  {dep.health_check_result?.verified ? (
                    <span className="flex items-center gap-1.5 rounded-full border border-accent-emerald/40 bg-accent-emerald/10 px-3 py-1 text-xs font-bold text-accent-emerald">
                      <CheckCircle2 className="h-3.5 w-3.5" />
                      <span>Healthy (200 OK)</span>
                    </span>
                  ) : (
                    <span className="flex items-center gap-1.5 rounded-full border border-slate-700 bg-surface-400 px-3 py-1 text-xs font-medium text-slate-400">
                      <Clock className="h-3.5 w-3.5" />
                      <span>{dep.status === 'failed' ? 'Failed' : dep.status === 'rolled_back' ? 'Rolled Back' : 'Pending / Unverified'}</span>
                    </span>
                  )}

                  {dep.status !== 'rolled_back' && (
                    <button
                      onClick={() => handleRollback(dep.id)}
                      disabled={rollingBackId === dep.id}
                      className="btn-press flex items-center gap-1 rounded-lg border border-border-subtle bg-surface-400 px-2.5 py-1 text-[11px] font-semibold text-slate-300 hover:text-white disabled:opacity-50"
                    >
                      <RotateCcw className="h-3 w-3" />
                      <span>{rollingBackId === dep.id ? 'Rolling back...' : 'Rollback'}</span>
                    </button>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
