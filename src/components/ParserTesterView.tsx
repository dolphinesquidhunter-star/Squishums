import { useMemo, useState } from 'react';
import { Play, RotateCcw } from 'lucide-react';
import { PRESET_LOGS } from '../data/deliverables';
import { parseMudStream } from '../lib/dodParser';

const CLASSES = [
  'Mage', 'Cleric', 'Thief', 'Warrior', 'Vampire', 'Druid',
  'Ranger', 'Augurer', 'Paladin', 'Assassin', 'Demon', 'Angel', 'Psionicist',
];

export function ParserTesterView() {
  const [rawInput, setRawInput] = useState<string>(PRESET_LOGS[0].text);
  const [slistClass, setSlistClass] = useState<string>(PRESET_LOGS[0].slistClass);
  const [activeTab, setActiveTab] = useState<'events' | 'hlist' | 'slist' | 'unknown'>('events');

  const parsed = useMemo(() => parseMudStream(rawInput, slistClass), [rawInput, slistClass]);

  const loadPreset = (presetId: string) => {
    const found = PRESET_LOGS.find((p) => p.id === presetId);
    if (found) {
      setRawInput(found.text);
      setSlistClass(found.slistClass);
    }
  };

  return (
    <div className="space-y-6">
      <div className="bg-white border border-slate-200 rounded-lg p-6">
        <div className="flex flex-col lg:flex-row lg:items-center lg:justify-between gap-4 mb-4">
          <div>
            <h2 className="text-lg font-semibold text-slate-900">
              Live Dawn of Demise Log &amp; ANSI Parser Tester
            </h2>
            <p className="text-xs text-slate-500 mt-0.5">
              Mirrors dod_bot_pkg/parser.py line-for-line: strips ANSI for matching while preserving raw ANSI and routing unverified formats to unknown_lines.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {PRESET_LOGS.map((preset) => (
              <button
                key={preset.id}
                type="button"
                onClick={() => loadPreset(preset.id)}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-700 bg-slate-100 hover:bg-slate-200 rounded-md transition-colors whitespace-nowrap shrink-0"
              >
                <Play className="w-3 h-3" />
                <span>{preset.label}</span>
              </button>
            ))}
            <button
              type="button"
              onClick={() => setRawInput('')}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-600 bg-white border border-slate-300 hover:bg-slate-50 rounded-md transition-colors whitespace-nowrap shrink-0"
            >
              <RotateCcw className="w-3 h-3" />
              <span>Clear</span>
            </button>
          </div>
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-3 gap-4 mb-4">
          <div className="lg:col-span-2">
            <label htmlFor="mud-log-input" className="block text-xs font-medium text-slate-700 mb-1.5">
              Raw MUD Output (ANSI escape sequences or stripped lines)
            </label>
            <textarea
              id="mud-log-input"
              rows={8}
              value={rawInput}
              onChange={(e) => setRawInput(e.target.value)}
              placeholder="Paste raw Dawn of Demise output here..."
              className="w-full font-mono text-xs bg-slate-950 text-slate-100 border border-slate-800 rounded-md p-3 focus:outline-none focus:ring-2 focus:ring-slate-900"
            />
          </div>
          <div className="space-y-4">
            <div>
              <label htmlFor="slist-class-select" className="block text-xs font-medium text-slate-700 mb-1.5">
                slist Class Context
              </label>
              <select
                id="slist-class-select"
                value={slistClass}
                onChange={(e) => setSlistClass(e.target.value)}
                className="w-full text-sm bg-white border border-slate-300 rounded-md px-3 py-2 text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900"
              >
                {CLASSES.map((c) => (
                  <option key={c} value={c}>{c}</option>
                ))}
              </select>
            </div>

            <div className="rounded-md p-4 bg-slate-50">
              <div className="text-xs font-medium text-slate-500 mb-2">
                Latest Parsed Prompt Vitals
              </div>
              {parsed.latestVitals ? (
                <dl className="grid grid-cols-2 gap-y-2 gap-x-4 text-xs">
                  <div>
                    <dt className="text-slate-500">Mode</dt>
                    <dd className="font-mono font-semibold text-slate-900">
                      {parsed.latestVitals.inCombat ? 'Combat' : 'Standard'}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-slate-500">HP</dt>
                    <dd className="font-mono font-semibold text-slate-900">
                      {parsed.latestVitals.hpCur}/{parsed.latestVitals.hpMax}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-slate-500">Resource ({parsed.latestVitals.resourceType ?? 'm'})</dt>
                    <dd className="font-mono font-semibold text-slate-900">
                      {parsed.latestVitals.resourceCur ?? parsed.latestVitals.manaCur}/
                      {parsed.latestVitals.resourceMax ?? parsed.latestVitals.manaMax}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-slate-500">Moves</dt>
                    <dd className="font-mono font-semibold text-slate-900">
                      {parsed.latestVitals.mvCur}
                      {parsed.latestVitals.mvMax ? `/${parsed.latestVitals.mvMax}` : ''}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-slate-500">Room Vnum</dt>
                    <dd className="font-mono font-semibold text-slate-900">
                      {parsed.latestVitals.roomVnum !== undefined ? `#${parsed.latestVitals.roomVnum}` : 'Not in default combat'}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-slate-500">Alignment / Time</dt>
                    <dd className="font-mono font-semibold text-slate-900">
                      {parsed.latestVitals.alignment !== undefined
                        ? `${parsed.latestVitals.alignment} (${parsed.latestVitals.timeOfDay})`
                        : 'Not in default normal'}
                    </dd>
                  </div>
                </dl>
              ) : (
                <p className="text-xs text-slate-500">No prompt line detected in input.</p>
              )}
            </div>
          </div>
        </div>
      </div>

      <div className="bg-white border border-slate-200 rounded-lg overflow-hidden">
        <div className="px-6 py-3 border-b border-slate-200 flex flex-wrap items-center justify-between gap-4">
          <div className="flex items-center gap-1 p-1 bg-slate-100 rounded-md" role="tablist" aria-label="Parser output views">
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === 'events'}
              onClick={() => setActiveTab('events')}
              className={`px-3 py-1.5 text-xs font-medium rounded transition-colors whitespace-nowrap shrink-0 ${
                activeTab === 'events' ? 'bg-white text-slate-900 shadow-xs' : 'text-slate-600 hover:text-slate-900'
              }`}
            >
              All Events ({parsed.events.length})
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === 'hlist'}
              onClick={() => setActiveTab('hlist')}
              className={`px-3 py-1.5 text-xs font-medium rounded transition-colors whitespace-nowrap shrink-0 ${
                activeTab === 'hlist' ? 'bg-white text-slate-900 shadow-xs' : 'text-slate-600 hover:text-slate-900'
              }`}
            >
              hlist Topics ({parsed.hlistTopics.length})
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === 'slist'}
              onClick={() => setActiveTab('slist')}
              className={`px-3 py-1.5 text-xs font-medium rounded transition-colors whitespace-nowrap shrink-0 ${
                activeTab === 'slist' ? 'bg-white text-slate-900 shadow-xs' : 'text-slate-600 hover:text-slate-900'
              }`}
            >
              slist Skills ({parsed.slistSkills.length})
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === 'unknown'}
              onClick={() => setActiveTab('unknown')}
              className={`px-3 py-1.5 text-xs font-medium rounded transition-colors whitespace-nowrap shrink-0 ${
                activeTab === 'unknown' ? 'bg-white text-slate-900 shadow-xs' : 'text-slate-600 hover:text-slate-900'
              }`}
            >
              unknown_lines ({parsed.unknownLines.length})
            </button>
          </div>
        </div>

        <div className="overflow-x-auto">
          {activeTab === 'events' && (
            <table className="w-full text-left border-collapse">
              <thead>
                <tr className="border-b border-slate-200 bg-slate-50 text-xs font-medium text-slate-500">
                  <th className="py-2.5 px-6 w-16">Line</th>
                  <th className="py-2.5 px-6 w-40">Kind</th>
                  <th className="py-2.5 px-6">Extracted Summary</th>
                  <th className="py-2.5 px-6">Stripped Plain Text</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200 text-xs">
                {parsed.events.length === 0 ? (
                  <tr>
                    <td colSpan={4} className="py-8 text-center text-slate-500">
                      Paste MUD lines above to inspect parsed events.
                    </td>
                  </tr>
                ) : (
                  parsed.events.map((evt, idx) => (
                    <tr key={`${evt.lineNumber}-${idx}`} className="hover:bg-slate-50/80">
                      <td className="py-2.5 px-6 font-mono text-slate-500">{evt.lineNumber}</td>
                      <td className={`py-2.5 px-6 font-mono font-medium ${evt.kind === 'unknown' ? 'text-amber-700' : 'text-slate-900'}`}>
                        {evt.kind}
                      </td>
                      <td className="py-2.5 px-6 text-slate-700">{evt.summary}</td>
                      <td className="py-2.5 px-6 font-mono text-slate-600 max-w-md truncate">{evt.plain}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          )}

          {activeTab === 'hlist' && (
            <table className="w-full text-left border-collapse">
              <thead>
                <tr className="border-b border-slate-200 bg-slate-50 text-xs font-medium text-slate-500">
                  <th className="py-2.5 px-6 w-20">Level</th>
                  <th className="py-2.5 px-6">Primary Keyword (PK)</th>
                  <th className="py-2.5 px-6">Aliases</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200 text-xs">
                {parsed.hlistTopics.length === 0 ? (
                  <tr>
                    <td colSpan={3} className="py-8 text-center text-slate-500">
                      No hlist entries parsed from current input.
                    </td>
                  </tr>
                ) : (
                  parsed.hlistTopics.map((t) => (
                    <tr key={`${t.minLevel}-${t.primaryKeyword}`} className="hover:bg-slate-50/80">
                      <td className="py-2.5 px-6 font-mono text-slate-700">{t.minLevel}</td>
                      <td className="py-2.5 px-6 font-mono font-semibold text-slate-900">{t.primaryKeyword}</td>
                      <td className="py-2.5 px-6 font-mono text-slate-600">{t.aliases.join(' · ')}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          )}

          {activeTab === 'slist' && (
            <table className="w-full text-left border-collapse">
              <thead>
                <tr className="border-b border-slate-200 bg-slate-50 text-xs font-medium text-slate-500">
                  <th className="py-2.5 px-6">Class</th>
                  <th className="py-2.5 px-6">Type</th>
                  <th className="py-2.5 px-6">Level</th>
                  <th className="py-2.5 px-6">Name</th>
                  <th className="py-2.5 px-6 text-right">Adept %</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200 text-xs">
                {parsed.slistSkills.length === 0 ? (
                  <tr>
                    <td colSpan={5} className="py-8 text-center text-slate-500">
                      No slist entries parsed from current input.
                    </td>
                  </tr>
                ) : (
                  parsed.slistSkills.map((s, idx) => (
                    <tr key={`${s.name}-${idx}`} className="hover:bg-slate-50/80">
                      <td className="py-2.5 px-6 text-slate-700">{s.className}</td>
                      <td className="py-2.5 px-6 font-mono text-slate-700">{s.type}</td>
                      <td className="py-2.5 px-6 font-mono text-slate-700">{s.level}</td>
                      <td className="py-2.5 px-6 font-medium text-slate-900">{s.name}</td>
                      <td className="py-2.5 px-6 font-mono text-right text-slate-900">{s.adeptPct}%</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          )}

          {activeTab === 'unknown' && (
            <table className="w-full text-left border-collapse">
              <thead>
                <tr className="border-b border-slate-200 bg-slate-50 text-xs font-medium text-slate-500">
                  <th className="py-2.5 px-6 w-16">Line</th>
                  <th className="py-2.5 px-6 w-32">Context Mode</th>
                  <th className="py-2.5 px-6">Plain Text Captured</th>
                  <th className="py-2.5 px-6">Raw ANSI Preserved</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200 text-xs">
                {parsed.unknownLines.length === 0 ? (
                  <tr>
                    <td colSpan={4} className="py-8 text-center text-slate-500">
                      All lines in input matched verified patterns.
                    </td>
                  </tr>
                ) : (
                  parsed.unknownLines.map((u, idx) => (
                    <tr key={`${u.lineNumber}-${idx}`} className="hover:bg-slate-50/80">
                      <td className="py-2.5 px-6 font-mono text-slate-500">{u.lineNumber}</td>
                      <td className="py-2.5 px-6 font-mono text-amber-700">{u.contextMode}</td>
                      <td className="py-2.5 px-6 font-mono text-slate-900">{u.plain}</td>
                      <td className="py-2.5 px-6 font-mono text-slate-500">{JSON.stringify(u.rawAnsi)}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          )}
        </div>
      </div>
    </div>
  );
}
