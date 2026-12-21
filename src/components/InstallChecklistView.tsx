import { useEffect, useState } from 'react';
import { RotateCcw } from 'lucide-react';
import { PREFLIGHT_CHECKLIST } from '../data/deliverables';

const STORAGE_KEY = 'dod_bot_preflight_checks_v1';

export function InstallChecklistView() {
  const [checkedIds, setCheckedIds] = useState<string[]>(() => {
    try {
      const saved = localStorage.getItem(STORAGE_KEY);
      return saved ? (JSON.parse(saved) as string[]) : [];
    } catch {
      return [];
    }
  });

  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(checkedIds));
    } catch {
      // Ignore storage quota errors
    }
  }, [checkedIds]);

  const toggle = (id: string) => {
    setCheckedIds((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id]
    );
  };

  const completedCount = checkedIds.length;
  const totalCount = PREFLIGHT_CHECKLIST.length;

  return (
    <div className="space-y-8">
      <section className="bg-white border border-slate-200 rounded-lg p-6">
        <h2 className="text-lg font-semibold text-slate-900">
          Windows Install Summary (Mudlet 5.0.2 + Python 3.10+)
        </h2>
        <div className="mt-4 grid grid-cols-1 md:grid-cols-3 gap-6 text-sm text-slate-600">
          <div>
            <div className="font-semibold text-slate-900 mb-1">1. Start Python Brain</div>
            <p className="text-xs leading-relaxed">
              Run <code className="bg-slate-100 px-1 rounded">Start_Bot.bat</code> (or{' '}
              <code className="bg-slate-100 px-1 rounded">python -m dod_bot_pkg.verify_launcher --start-brain</code>) to
              back up SQLite and start the localhost bridge. Stop safely with{' '}
              <code className="bg-slate-100 px-1 rounded">Stop_Bot.bat</code>.
            </p>
          </div>
          <div>
            <div className="font-semibold text-slate-900 mb-1">2. Load Mudlet Bridge</div>
            <p className="text-xs leading-relaxed">
              Open Mudlet 5.0.2 Scripts (<code className="bg-slate-100 px-1 rounded">Alt+I</code>), load{' '}
              <code className="bg-slate-100 px-1 rounded">mudlet/dod_bot_bridge.lua</code>, and connect to{' '}
              <code className="bg-slate-100 px-1 rounded">tdod.org:4000</code>. Built-in{' '}
              <code className="bg-slate-100 px-1 rounded">postHTTP/getHTTP</code> fallback works out of the box if LuaSocket is absent.
            </p>
          </div>
          <div>
            <div className="font-semibold text-slate-900 mb-1">3. Connect &amp; Arm Kill Switch</div>
            <p className="text-xs leading-relaxed">
              Run <code className="bg-slate-100 px-1 rounded">#botconnect</code> then{' '}
              <code className="bg-slate-100 px-1 rounded">#botstart</code> in Mudlet. Use{' '}
              <code className="bg-slate-100 px-1 rounded">#botstop</code> at any instant to clear queues and halt all sending.
            </p>
          </div>
        </div>
      </section>

      <section className="bg-white border border-slate-200 rounded-lg overflow-hidden">
        <div className="px-6 py-4 border-b border-slate-200 flex items-center justify-between gap-4">
          <div>
            <h3 className="text-base font-semibold text-slate-900">
              Pre-Flight &amp; Crawler Acceptance Checklist
            </h3>
            <p className="text-xs text-slate-500 mt-0.5 tabular-nums">
              {completedCount} of {totalCount} checks completed (persisted locally)
            </p>
          </div>
          <button
            type="button"
            onClick={() => setCheckedIds([])}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-600 bg-slate-100 hover:bg-slate-200 rounded-md transition-colors whitespace-nowrap shrink-0"
          >
            <RotateCcw className="w-3.5 h-3.5" />
            <span>Reset Checklist</span>
          </button>
        </div>

        <div className="divide-y divide-slate-200">
          {PREFLIGHT_CHECKLIST.map((item) => {
            const isChecked = checkedIds.includes(item.id);
            return (
              <label
                key={item.id}
                className="flex items-center gap-4 px-6 py-3.5 hover:bg-slate-50 cursor-pointer transition-colors"
              >
                <input
                  type="checkbox"
                  checked={isChecked}
                  onChange={() => toggle(item.id)}
                  className="w-4 h-4 rounded border-slate-300 text-slate-900 focus:ring-slate-900"
                />
                <span className="font-mono text-xs text-slate-500 w-24 shrink-0">{item.phase}</span>
                <span className={`text-sm ${isChecked ? 'line-through text-slate-400' : 'text-slate-900'}`}>
                  {item.label}
                </span>
              </label>
            );
          })}
        </div>
      </section>
    </div>
  );
}
