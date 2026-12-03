import { useState } from 'react';
import { SQLITE_TABLES } from '../data/deliverables';
import {
  checkVnumCollision,
  evaluateAlignmentSafety,
  evaluateBpSafety,
  type ResourceType,
} from '../lib/dodParser';

export function SafetySchemaView() {
  const [charClass, setCharClass] = useState<'Demon' | 'Vampire' | 'Mage' | 'Psionicist'>('Demon');
  const [resCur, setResCur] = useState<number>(32);
  const [resMax, setResMax] = useState<number>(110);
  const [alignment, setAlignment] = useState<number>(-861);
  const [alignMin, setAlignMin] = useState<number>(-1000);
  const [alignMax, setAlignMax] = useState<number>(-350);

  const [roomVnum, setRoomVnum] = useState<number>(1716);
  const [roomTitle, setRoomTitle] = useState<string>('Dark Reef');
  const [roomArea, setRoomArea] = useState<string>('Ocean');

  const resourceType: ResourceType =
    charClass === 'Demon' || charClass === 'Vampire'
      ? 'bp'
      : charClass === 'Psionicist'
      ? 'psi'
      : 'm';

  const bpEval = evaluateBpSafety(charClass, resourceType, resCur, resMax);
  const alignEval = evaluateAlignmentSafety(alignment, alignMin, alignMax);
  const vnumCheck = checkVnumCollision(roomVnum, roomTitle, roomArea, [
    { roomKey: '1716::Temple Square::Midgaard', vnum: 1716, title: 'Temple Square', area: 'Midgaard' },
    { roomKey: '3001::Temple of Mota::Midgaard', vnum: 3001, title: 'Temple of Mota', area: 'Midgaard' },
  ]);

  return (
    <div className="space-y-8">
      <section className="bg-white border border-slate-200 rounded-lg p-6">
        <div className="mb-5">
          <h2 className="text-lg font-semibold text-slate-900">
            Survival Invariants &amp; Room-Keying Simulator
          </h2>
          <p className="text-xs text-slate-500 mt-0.5">
            Verify Vampire/Demon bp fatal-floor triggers, alignment band guards, and vnum-reuse isolation before live play.
          </p>
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
          <div className="border border-slate-200 rounded-md p-4 space-y-3">
            <h3 className="text-sm font-semibold text-slate-900">1. Blood / Resource Guard</h3>
            <div className="grid grid-cols-2 gap-3">
              <div>
                <label htmlFor="sim-class" className="block text-xs text-slate-600 mb-1">Class</label>
                <select
                  id="sim-class"
                  value={charClass}
                  onChange={(e) => setCharClass(e.target.value as typeof charClass)}
                  className="w-full text-xs border border-slate-300 rounded px-2.5 py-1.5 bg-white text-slate-900"
                >
                  <option value="Demon">Demon (bp fatal)</option>
                  <option value="Vampire">Vampire (bp fatal)</option>
                  <option value="Mage">Mage (mana)</option>
                  <option value="Psionicist">Psionicist (psi)</option>
                </select>
              </div>
              <div>
                <label htmlFor="sim-bp-cur" className="block text-xs text-slate-600 mb-1">
                  Current {resourceType} (Max {resMax})
                </label>
                <input
                  id="sim-bp-cur"
                  type="number"
                  min={0}
                  max={resMax}
                  value={resCur}
                  onChange={(e) => setResCur(Number(e.target.value))}
                  className="w-full font-mono text-xs border border-slate-300 rounded px-2.5 py-1.5 text-slate-900"
                />
              </div>
            </div>
            <div>
              <label htmlFor="sim-bp-max" className="block text-xs text-slate-600 mb-1">
                Max {resourceType}
              </label>
              <input
                id="sim-bp-max"
                type="number"
                min={1}
                value={resMax}
                onChange={(e) => setResMax(Math.max(1, Number(e.target.value)))}
                className="w-full font-mono text-xs border border-slate-300 rounded px-2.5 py-1.5 text-slate-900"
              />
            </div>
            <div
              className={`p-3 rounded text-xs font-medium ${
                bpEval.status === 'critical_flee'
                  ? 'bg-red-50 text-red-800 border border-red-200'
                  : bpEval.status === 'refill_needed'
                  ? 'bg-amber-50 text-amber-800 border border-amber-200'
                  : 'bg-emerald-50 text-emerald-800 border border-emerald-200'
              }`}
            >
              <div className="font-mono uppercase text-[11px] mb-0.5">
                {bpEval.status} · {bpEval.pct}%
              </div>
              <div>{bpEval.message}</div>
            </div>
          </div>

          <div className="border border-slate-200 rounded-md p-4 space-y-3">
            <h3 className="text-sm font-semibold text-slate-900">2. Alignment Range Guard</h3>
            <div className="grid grid-cols-3 gap-2">
              <div>
                <label htmlFor="sim-align-cur" className="block text-xs text-slate-600 mb-1">Current</label>
                <input
                  id="sim-align-cur"
                  type="number"
                  value={alignment}
                  onChange={(e) => setAlignment(Number(e.target.value))}
                  className="w-full font-mono text-xs border border-slate-300 rounded px-2 py-1.5 text-slate-900"
                />
              </div>
              <div>
                <label htmlFor="sim-align-min" className="block text-xs text-slate-600 mb-1">Min</label>
                <input
                  id="sim-align-min"
                  type="number"
                  value={alignMin}
                  onChange={(e) => setAlignMin(Number(e.target.value))}
                  className="w-full font-mono text-xs border border-slate-300 rounded px-2 py-1.5 text-slate-900"
                />
              </div>
              <div>
                <label htmlFor="sim-align-max" className="block text-xs text-slate-600 mb-1">Max</label>
                <input
                  id="sim-align-max"
                  type="number"
                  value={alignMax}
                  onChange={(e) => setAlignMax(Number(e.target.value))}
                  className="w-full font-mono text-xs border border-slate-300 rounded px-2 py-1.5 text-slate-900"
                />
              </div>
            </div>
            <p className="text-[11px] text-slate-500">
              Demo band shown above; real per-class/race bounds load from <code className="bg-slate-100 px-1 rounded">help alignment</code>.
            </p>
            <div
              className={`p-3 rounded text-xs font-medium ${
                alignEval.status === 'out_of_range'
                  ? 'bg-red-50 text-red-800 border border-red-200'
                  : alignEval.status === 'drifting'
                  ? 'bg-amber-50 text-amber-800 border border-amber-200'
                  : 'bg-emerald-50 text-emerald-800 border border-emerald-200'
              }`}
            >
              <div className="font-mono uppercase text-[11px] mb-0.5">{alignEval.status}</div>
              <div>{alignEval.message}</div>
            </div>
          </div>

          <div className="border border-slate-200 rounded-md p-4 space-y-3">
            <h3 className="text-sm font-semibold text-slate-900">3. Reused Vnum Key Tester</h3>
            <div className="grid grid-cols-3 gap-2">
              <div>
                <label htmlFor="sim-vnum" className="block text-xs text-slate-600 mb-1">Vnum</label>
                <input
                  id="sim-vnum"
                  type="number"
                  value={roomVnum}
                  onChange={(e) => setRoomVnum(Number(e.target.value))}
                  className="w-full font-mono text-xs border border-slate-300 rounded px-2 py-1.5 text-slate-900"
                />
              </div>
              <div>
                <label htmlFor="sim-title" className="block text-xs text-slate-600 mb-1">Title</label>
                <input
                  id="sim-title"
                  type="text"
                  value={roomTitle}
                  onChange={(e) => setRoomTitle(e.target.value)}
                  className="w-full text-xs border border-slate-300 rounded px-2 py-1.5 text-slate-900"
                />
              </div>
              <div>
                <label htmlFor="sim-area" className="block text-xs text-slate-600 mb-1">Area</label>
                <input
                  id="sim-area"
                  type="text"
                  value={roomArea}
                  onChange={(e) => setRoomArea(e.target.value)}
                  className="w-full text-xs border border-slate-300 rounded px-2 py-1.5 text-slate-900"
                />
              </div>
            </div>
            <div className="p-3 rounded bg-slate-50 border border-slate-200 text-xs space-y-1">
              <div className="text-slate-500">Composite SQLite Key:</div>
              <div className="font-mono font-semibold text-slate-900 break-all">{vnumCheck.roomKey}</div>
              {vnumCheck.collisionWith ? (
                <div className="text-amber-700 font-medium pt-1">
                  Vnum reused! Isolated from {vnumCheck.collisionWith}
                </div>
              ) : (
                <div className="text-emerald-700 font-medium pt-1">No vnum collision detected.</div>
              )}
            </div>
          </div>
        </div>
      </section>

      <section className="bg-white border border-slate-200 rounded-lg overflow-hidden">
        <div className="px-6 py-4 border-b border-slate-200">
          <h3 className="text-base font-semibold text-slate-900">
            SQLite Schema — dod_master.db
          </h3>
          <p className="text-xs text-slate-500 mt-0.5">
            Resumable single-source-of-truth schema preserving raw ANSI, stripped text, and idempotent crawl progress.
          </p>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse">
            <thead>
              <tr className="border-b border-slate-200 bg-slate-50 text-xs font-medium text-slate-500">
                <th className="py-3 px-6">Table</th>
                <th className="py-3 px-6">Primary / Key Columns</th>
                <th className="py-3 px-6">Responsibility</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200 text-xs">
              {SQLITE_TABLES.map((t) => (
                <tr key={t.name} className="hover:bg-slate-50/70">
                  <td className="py-3 px-6 font-mono font-semibold text-slate-900 whitespace-nowrap">{t.name}</td>
                  <td className="py-3 px-6 font-mono text-slate-600">{t.keyColumns}</td>
                  <td className="py-3 px-6 text-slate-700">{t.purpose}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}
