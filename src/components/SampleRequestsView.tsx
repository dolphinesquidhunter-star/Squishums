import { useState } from 'react';
import { Check, Copy, AlertTriangle, CheckCircle2, Terminal } from 'lucide-react';
import { SAMPLE_OUTPUT_REQUESTS } from '../data/deliverables';

interface SampleRequestsViewProps {
  onOpenTester: () => void;
  onOpenFiles: () => void;
}

export function SampleRequestsView({ onOpenTester, onOpenFiles }: SampleRequestsViewProps) {
  const [copiedBatch, setCopiedBatch] = useState(false);

  const commandBatch = [
    'score',
    'help prompt',
    'help alignment',
    'help align zapping',
    'look',
    'consider',
    'eq',
    'inventory',
    'practice',
    'train',
  ].join('\n');

  const handleCopyBatch = async () => {
    try {
      await navigator.clipboard.writeText(commandBatch);
      setCopiedBatch(true);
      setTimeout(() => setCopiedBatch(false), 1800);
    } catch {
      setCopiedBatch(false);
    }
  };

  return (
    <div className="space-y-8">
      <section className="bg-white border border-slate-200 rounded-lg p-6">
        <div className="flex flex-col lg:flex-row lg:items-start lg:justify-between gap-6">
          <div className="max-w-2xl space-y-2">
            <p className="text-xs font-medium text-slate-500">
              Phase 1 Delivered · Ground Rule 1 &amp; 7 Compliant
            </p>
            <h2 className="text-xl font-semibold text-slate-900 tracking-tight">
              Autonomous Crawlers &amp; World Mapper Ready; Combat &amp; Questing Gated on Sample Output
            </h2>
            <p className="text-sm text-slate-600 leading-relaxed">
              The Mudlet 5.0.2 Lua bridge, Python 3.10+ asyncio brain, SQLite schema, prompt/combat/hlist/slist parsers,
              autonomous resumable crawlers, and vnum-based world mapper (with Mudlet map mirroring) are implemented.
              Alignment bands, gear scoring, blood-refill commands, and live room look edge cases stay gated on your pasted sample outputs.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-3 shrink-0">
            <button
              type="button"
              onClick={onOpenFiles}
              className="px-4 py-2 text-sm font-medium text-white bg-slate-900 rounded-md hover:bg-slate-800 transition-colors whitespace-nowrap shrink-0"
            >
              Inspect Deliverable Files
            </button>
            <button
              type="button"
              onClick={onOpenTester}
              className="px-4 py-2 text-sm font-medium text-slate-700 bg-white border border-slate-300 rounded-md hover:bg-slate-50 transition-colors whitespace-nowrap shrink-0"
            >
              Test Parser with Logs
            </button>
          </div>
        </div>

        <div className="mt-6 pt-6 border-t border-slate-200 grid grid-cols-1 md:grid-cols-3 gap-6">
          <div>
            <div className="flex items-center gap-2 text-xs font-semibold text-emerald-700">
              <CheckCircle2 className="w-4 h-4 shrink-0" />
              <span>Autonomous First-Start Crawlers</span>
            </div>
            <p className="mt-1.5 text-sm text-slate-600">
              Runs <code className="text-xs bg-slate-100 px-1 py-0.5 rounded">help class</code>, 13-class{' '}
              <code className="text-xs bg-slate-100 px-1 py-0.5 rounded">slist</code>,{' '}
              <code className="text-xs bg-slate-100 px-1 py-0.5 rounded">hlist 0 100</code>, full{' '}
              <code className="text-xs bg-slate-100 px-1 py-0.5 rounded">help</code> bodies, races, areas, deities,
              quests, clans, and socials headers with idempotent SQLite resume.
            </p>
          </div>
          <div>
            <div className="flex items-center gap-2 text-xs font-semibold text-emerald-700">
              <CheckCircle2 className="w-4 h-4 shrink-0" />
              <span>Kill Switch &amp; Pacing Verified</span>
            </div>
            <p className="mt-1.5 text-sm text-slate-600">
              <code className="text-xs bg-slate-100 px-1 py-0.5 rounded">#botstop</code> halts Mudlet sending and drains
              Python queues instantly. Non-combat commands use random 0.8–2.5s jitter; combat queue uses 0s delay.
            </p>
          </div>
          <div>
            <div className="flex items-center gap-2 text-xs font-semibold text-amber-700">
              <AlertTriangle className="w-4 h-4 shrink-0" />
              <span>Unknown Lines Safe Capture</span>
            </div>
            <p className="mt-1.5 text-sm text-slate-600">
              Every unrecognized line is stored with raw ANSI and stripped plain text in{' '}
              <code className="text-xs bg-slate-100 px-1 py-0.5 rounded">unknown_lines</code> instead of inventing
              parsers or routes.
            </p>
          </div>
        </div>
      </section>

      <section className="bg-white border border-slate-200 rounded-lg overflow-hidden">
        <div className="px-6 py-4 border-b border-slate-200 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
          <div>
            <h3 className="text-base font-semibold text-slate-900">
              Sample Outputs Requested Before Coding Phase 2 Modules
            </h3>
            <p className="text-xs text-slate-500 mt-0.5">
              Run these commands in Mudlet (or let Phase 1 crawler capture them into dod_master.db) and paste the raw output here.
            </p>
          </div>
          <button
            type="button"
            onClick={handleCopyBatch}
            className="inline-flex items-center gap-2 px-3.5 py-2 text-xs font-medium text-slate-700 bg-slate-100 hover:bg-slate-200 rounded-md transition-colors whitespace-nowrap shrink-0"
          >
            {copiedBatch ? <Check className="w-3.5 h-3.5 text-emerald-700" /> : <Copy className="w-3.5 h-3.5" />}
            <span>{copiedBatch ? 'Copied Command List' : 'Copy Command Batch'}</span>
          </button>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse">
            <thead>
              <tr className="border-b border-slate-200 bg-slate-50 text-xs font-medium text-slate-500">
                <th className="py-3 px-6">In-Game Command</th>
                <th className="py-3 px-6">Blocked Module</th>
                <th className="py-3 px-6">Exact Uncertainty to Resolve</th>
                <th className="py-3 px-6 text-right">Status</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200 text-sm">
              {SAMPLE_OUTPUT_REQUESTS.map((req) => (
                <tr key={req.id} className="hover:bg-slate-50/70 transition-colors">
                  <td className="py-3.5 px-6 align-top">
                    <span className="inline-flex items-center gap-1.5 font-mono text-xs font-medium text-slate-900 bg-slate-100 px-2 py-1 rounded">
                      <Terminal className="w-3 h-3 text-slate-500" />
                      {req.command}
                    </span>
                  </td>
                  <td className="py-3.5 px-6 align-top font-medium text-slate-900">
                    {req.moduleBlocked}
                  </td>
                  <td className="py-3.5 px-6 align-top text-slate-600 max-w-md">
                    {req.whyNeeded}
                  </td>
                  <td className="py-3.5 px-6 align-top text-right whitespace-nowrap">
                    <span className="text-xs font-medium text-amber-700">
                      Awaiting sample output
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}
