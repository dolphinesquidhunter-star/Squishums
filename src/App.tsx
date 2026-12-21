import { useState } from 'react';
import {
  CheckSquare,
  Database,
  Download,
  FileCode2,
  KeyRound,
  ListChecks,
  Terminal,
} from 'lucide-react';
import { DELIVERABLE_FILES } from './data/deliverables';
import { CredentialsAndLiveView } from './components/CredentialsAndLiveView';
import { DeliverablesView, downloadTextFile } from './components/DeliverablesView';
import { InstallChecklistView } from './components/InstallChecklistView';
import { ParserTesterView } from './components/ParserTesterView';
import { SafetySchemaView } from './components/SafetySchemaView';
import { SampleRequestsView } from './components/SampleRequestsView';

type NavSection = 'overview' | 'credentials' | 'tester' | 'files' | 'safety' | 'checklist';

const NAV_ITEMS: Array<{ id: NavSection; label: string; icon: typeof ListChecks }> = [
  { id: 'credentials', label: 'Live Ops & Credentials', icon: KeyRound },
  { id: 'tester', label: 'Parser & Log Tester', icon: Terminal },
  { id: 'files', label: 'Deliverable Files', icon: FileCode2 },
  { id: 'safety', label: 'SQLite & Safety Guards', icon: Database },
  { id: 'checklist', label: 'Install & Checklist', icon: CheckSquare },
  { id: 'overview', label: 'Sample Gate & Spec', icon: ListChecks },
];

export default function App() {
  const [section, setSection] = useState<NavSection>('credentials');

  const activeNav = NAV_ITEMS.find((n) => n.id === section) ?? NAV_ITEMS[0];

  const handleDownloadBundleManifest = () => {
    const bundle = DELIVERABLE_FILES.map(
      (f) => `${'='.repeat(72)}\nFILE: ${f.path}\n${'='.repeat(72)}\n${f.content}\n`
    ).join('\n');
    downloadTextFile('dod_bot_all_files_bundle.txt', bundle);
  };

  return (
    <div className="min-h-screen bg-slate-50 text-slate-900 flex flex-col md:flex-row">
      <aside className="w-full md:w-64 bg-white border-b md:border-b-0 md:border-r border-slate-200 shrink-0 flex flex-col">
        <div className="px-6 py-5 border-b border-slate-200">
          <div className="text-base font-bold tracking-tight text-slate-900 whitespace-nowrap">
            Dawn of Demise Bot
          </div>
          <div className="text-xs text-slate-500 mt-0.5">
            Mudlet 5.0.2 · Python 3.10+ · SQLite
          </div>
        </div>

        <nav className="p-3 flex md:flex-col gap-1 overflow-x-auto" aria-label="Primary navigation">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const isActive = section === item.id;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setSection(item.id)}
                className={`flex items-center gap-2.5 px-3 py-2.5 rounded-md text-sm font-medium transition-colors whitespace-nowrap shrink-0 text-left ${
                  isActive
                    ? 'bg-slate-900 text-white'
                    : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900'
                }`}
              >
                <Icon className="w-4 h-4 shrink-0" />
                <span>{item.label}</span>
              </button>
            );
          })}
        </nav>

        <div className="hidden md:block mt-auto p-5 border-t border-slate-200 text-xs text-slate-500 space-y-1.5">
          <div className="font-medium text-slate-700">Kill Switch Active Rule</div>
          <div>
            Mudlet <code className="font-mono bg-slate-100 px-1 py-0.5 rounded text-slate-900">#botstop</code> halts sending instantly and clears Python queues.
          </div>
        </div>
      </aside>

      <div className="flex-1 min-w-0 flex flex-col">
        <header className="bg-white border-b border-slate-200 px-4 sm:px-6 py-3.5 sm:py-4 flex items-center justify-between gap-2 sm:gap-4">
          <div className="text-xs sm:text-sm font-medium text-slate-600 truncate">
            <span className="hidden sm:inline">DoD Workbench</span>
            <span className="hidden sm:inline mx-2 text-slate-300">/</span>
            <span className="text-slate-900 font-semibold">{activeNav.label}</span>
          </div>
          <div className="flex items-center gap-3 shrink-0">
            <button
              type="button"
              onClick={handleDownloadBundleManifest}
              className="inline-flex items-center gap-1.5 sm:gap-2 px-2.5 sm:px-3.5 py-2 text-xs font-medium text-white bg-slate-900 hover:bg-slate-800 rounded-md transition-colors whitespace-nowrap shrink-0"
            >
              <Download className="w-3.5 h-3.5" />
              <span>Export All Files</span>
            </button>
          </div>
        </header>

        <main className="flex-1 p-6 lg:p-8 max-w-6xl w-full mx-auto">
          {section === 'overview' && (
            <SampleRequestsView
              onOpenTester={() => setSection('tester')}
              onOpenFiles={() => setSection('files')}
            />
          )}
          {section === 'credentials' && <CredentialsAndLiveView />}
          {section === 'tester' && <ParserTesterView />}
          {section === 'files' && <DeliverablesView />}
          {section === 'safety' && <SafetySchemaView />}
          {section === 'checklist' && <InstallChecklistView />}
        </main>
      </div>
    </div>
  );
}
