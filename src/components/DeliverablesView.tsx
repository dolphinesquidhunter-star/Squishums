import { useState } from 'react';
import { Check, Copy, Download, FileCode2, FileText } from 'lucide-react';
import { DELIVERABLE_FILES, type DeliverableFile } from '../data/deliverables';

export function downloadTextFile(filename: string, content: string) {
  const blob = new Blob([content], { type: 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

export function DeliverablesView() {
  const [selectedId, setSelectedId] = useState<string>(DELIVERABLE_FILES[0].id);
  const [categoryFilter, setCategoryFilter] = useState<string>('All');
  const [copiedId, setCopiedId] = useState<string | null>(null);

  const categories = ['All', 'Mudlet Lua', 'Python Brain', 'Tests', 'Documentation'];
  const filteredFiles =
    categoryFilter === 'All'
      ? DELIVERABLE_FILES
      : DELIVERABLE_FILES.filter((f) => f.category === categoryFilter);

  const selectedFile: DeliverableFile =
    DELIVERABLE_FILES.find((f) => f.id === selectedId) ?? DELIVERABLE_FILES[0];

  const handleCopy = async (file: DeliverableFile) => {
    try {
      await navigator.clipboard.writeText(file.content);
      setCopiedId(file.id);
      setTimeout(() => setCopiedId(null), 1800);
    } catch {
      setCopiedId(null);
    }
  };

  return (
    <div className="bg-white border border-slate-200 rounded-lg overflow-hidden">
      <div className="px-6 py-4 border-b border-slate-200 flex flex-col lg:flex-row lg:items-center lg:justify-between gap-4">
        <div className="min-w-0">
          <h2 className="text-base font-semibold text-slate-900">
            Separate Bot Deliverable Files ({DELIVERABLE_FILES.length} files)
          </h2>
          <p className="text-xs text-slate-500 mt-0.5">
            Delivered on disk under dod_bot_pkg/, mudlet/, tests/, and docs/ and available here for individual inspection, copy, or download.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-1 p-1 bg-slate-100 rounded-md shrink-0">
          {categories.map((cat) => (
            <button
              key={cat}
              type="button"
              onClick={() => setCategoryFilter(cat)}
              className={`px-2.5 py-1 text-xs font-medium rounded transition-colors whitespace-nowrap shrink-0 ${
                categoryFilter === cat
                  ? 'bg-white text-slate-900 shadow-xs'
                  : 'text-slate-600 hover:text-slate-900'
              }`}
            >
              {cat}
            </button>
          ))}
        </div>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-12 min-h-[560px]">
        <aside className="lg:col-span-4 border-b lg:border-b-0 lg:border-r border-slate-200 divide-y divide-slate-100">
          {filteredFiles.map((file) => {
            const isActive = file.id === selectedFile.id;
            return (
              <button
                key={file.id}
                type="button"
                onClick={() => setSelectedId(file.id)}
                className={`w-full text-left px-5 py-3.5 transition-colors flex items-start gap-3 ${
                  isActive ? 'bg-slate-900 text-white' : 'hover:bg-slate-50 text-slate-900'
                }`}
              >
                {file.language === 'markdown' ? (
                  <FileText className={`w-4 h-4 mt-0.5 shrink-0 ${isActive ? 'text-slate-300' : 'text-slate-400'}`} />
                ) : (
                  <FileCode2 className={`w-4 h-4 mt-0.5 shrink-0 ${isActive ? 'text-slate-300' : 'text-slate-400'}`} />
                )}
                <div className="min-w-0 flex-1">
                  <div className="font-mono text-xs font-semibold truncate">{file.path}</div>
                  <div className={`text-xs mt-1 line-clamp-2 ${isActive ? 'text-slate-300' : 'text-slate-500'}`}>
                    {file.summary}
                  </div>
                </div>
              </button>
            );
          })}
        </aside>

        <div className="lg:col-span-8 flex flex-col">
          <div className="px-6 py-3.5 border-b border-slate-200 bg-slate-50 flex flex-wrap items-center justify-between gap-3">
            <div>
              <div className="font-mono text-xs font-semibold text-slate-900">{selectedFile.path}</div>
              <div className="text-xs text-slate-500 mt-0.5">
                {selectedFile.category} · {selectedFile.content.split('\n').length} lines
              </div>
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => handleCopy(selectedFile)}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-700 bg-white border border-slate-300 hover:bg-slate-50 rounded-md transition-colors whitespace-nowrap shrink-0"
              >
                {copiedId === selectedFile.id ? (
                  <Check className="w-3.5 h-3.5 text-emerald-700" />
                ) : (
                  <Copy className="w-3.5 h-3.5" />
                )}
                <span>{copiedId === selectedFile.id ? 'Copied' : 'Copy File'}</span>
              </button>
              <button
                type="button"
                onClick={() => downloadTextFile(selectedFile.name, selectedFile.content)}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-slate-900 hover:bg-slate-800 rounded-md transition-colors whitespace-nowrap shrink-0"
              >
                <Download className="w-3.5 h-3.5" />
                <span>Download {selectedFile.name}</span>
              </button>
            </div>
          </div>

          <pre className="flex-1 p-5 bg-slate-950 text-slate-100 text-xs leading-relaxed overflow-auto max-h-[540px]">
            <code>{selectedFile.content}</code>
          </pre>
        </div>
      </div>
    </div>
  );
}
