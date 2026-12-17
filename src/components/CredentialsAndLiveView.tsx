import { useCallback, useEffect, useState, type FormEvent } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  Database,
  KeyRound,
  Lock,
  Play,
  RefreshCw,
  ShieldCheck,
} from 'lucide-react';

interface CharacterStatusEntry {
  profile_id: string;
  name: string;
  role: string;
  race?: string | null;
  class_name?: string | null;
  is_active_character: boolean;
  is_research_character: boolean;
  has_credentials: boolean;
  credential_source: 'local_file' | 'env' | 'missing';
}

interface ValidationStatus {
  profiles_path: string;
  credentials_path: string;
  credentials_file_exists: boolean;
  file_mode: string | null;
  permissions_ok: boolean;
  gitignore_excludes_credentials: boolean;
  active_character: string | null;
  research_character: string | null;
  missing_credentials_for: string[];
  all_required_ready: boolean;
  characters: CharacterStatusEntry[];
}

interface ResearchCharRow {
  char_name: string;
  race?: string | null;
  class_name?: string | null;
  level?: number | null;
  cycles_completed?: number | null;
  total_xp_gained?: number | null;
  total_kills?: number | null;
  current_area?: string | null;
  status?: string | null;
  current_room_vnum?: number | null;
  updated_at?: string | null;
}

interface DatabaseSummary {
  exists: boolean;
  counts?: {
    cartobot_areas: number;
    cartobot_rooms: number;
    cartobot_exits: number;
    cartobot_mobs: number;
    cartobot_items: number;
    cartobot_discrepancies: number;
    knowledge_claims: number;
    hlist_entries: number;
    research_experiments: number;
    command_log: number;
  };
  character_state?: {
    char_name?: string | null;
    level?: number | null;
    class_name?: string | null;
    race?: string | null;
    room_vnum?: number | null;
    room_title?: string | null;
    room_area?: string | null;
    hp_cur?: number | null;
    hp_max?: number | null;
    mv_cur?: number | null;
    mv_max?: number | null;
    updated_at?: string | null;
  } | null;
  research_characters?: ResearchCharRow[];
}

interface StatusPayload {
  validation: ValidationStatus;
  readiness?: {
    ready: boolean;
    reason: string;
    character_name?: string | null;
    mud_host?: string;
    mud_port?: number;
  };
  database?: DatabaseSummary;
  checkedAt?: string;
}

interface InspectOutputEntry {
  command: string;
  outcome: string;
  provenance: string;
  plain_lines: string[];
}

interface LiveInspectResult {
  authenticated: boolean;
  connected: boolean;
  character_id: string;
  char_name?: string;
  session_id?: string;
  reason: string;
  character_state?: {
    char_name?: string | null;
    level?: number | null;
    class_name?: string | null;
    race?: string | null;
    hp_cur?: number | null;
    hp_max?: number | null;
    resource_type?: string | null;
    resource_cur?: number | null;
    resource_max?: number | null;
    mv_cur?: number | null;
    mv_max?: number | null;
    alignment?: number | null;
    alignment_label?: string | null;
    room_vnum?: number | null;
    room_title?: string | null;
    room_area?: string | null;
    total_copper?: number | null;
  };
  commands_executed?: number;
  outputs?: InspectOutputEntry[];
}

export function CredentialsAndLiveView() {
  const [status, setStatus] = useState<StatusPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [statusError, setStatusError] = useState<string | null>(null);

  const [selectedCharId, setSelectedCharId] = useState<string>('loriska');
  const [passwordInput, setPasswordInput] = useState<string>('');
  const [savingPassword, setSavingPassword] = useState(false);
  const [saveMessage, setSaveMessage] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null);

  const [inspectingId, setInspectingId] = useState<string | null>(null);
  const [inspectResult, setInspectResult] = useState<LiveInspectResult | null>(null);
  const [inspectError, setInspectError] = useState<string | null>(null);

  const fetchStatus = useCallback(async () => {
    setLoading(true);
    setStatusError(null);
    try {
      const res = await fetch('/api/status', { cache: 'no-store' });
      const data = (await res.json()) as StatusPayload & { error?: string };
      if (!res.ok) {
        setStatusError(data.error || 'Failed to read local credential validation status.');
      } else {
        setStatus(data);
        const activeId = data.validation?.active_character;
        if (activeId && !selectedCharId) {
          setSelectedCharId(activeId);
        }
      }
    } catch {
      setStatusError('Unable to reach local Express backend (/api/status).');
    } finally {
      setLoading(false);
    }
  }, [selectedCharId]);

  useEffect(() => {
    void fetchStatus();
  }, [fetchStatus]);

  const handleSavePassword = async (e: FormEvent) => {
    e.preventDefault();
    const secretToSubmit = passwordInput;
    setPasswordInput('');
    setSaveMessage(null);

    if (!secretToSubmit) {
      setSaveMessage({ kind: 'err', text: 'Enter a non-empty password before submitting.' });
      return;
    }

    setSavingPassword(true);
    try {
      const res = await fetch('/api/credentials/recover', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Requested-With': 'DoD-Workbench',
        },
        body: JSON.stringify({
          characterId: selectedCharId,
          password: secretToSubmit,
        }),
      });
      const data = (await res.json()) as {
        ok?: boolean;
        error?: string;
        profile_id?: string;
        char_name?: string;
        file_mode?: string;
        active_character_preserved?: string;
      };
      if (!res.ok || !data.ok) {
        setSaveMessage({
          kind: 'err',
          text: data.error || 'Could not save credentials.',
        });
      } else {
        setSaveMessage({
          kind: 'ok',
          text: `Saved password for ${data.char_name ?? data.profile_id} to gitignored dod_local_credentials.json (mode ${data.file_mode ?? '0o600'}). Active character remains ${data.active_character_preserved ?? 'loriska'}.`,
        });
        await fetchStatus();
      }
    } catch {
      setSaveMessage({ kind: 'err', text: 'Network error submitting credentials to local server.' });
    } finally {
      setSavingPassword(false);
    }
  };

  const handleLiveInspect = async (characterId: string) => {
    setInspectingId(characterId);
    setInspectError(null);
    setInspectResult(null);
    try {
      const res = await fetch('/api/live/inspect-readonly', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Requested-With': 'DoD-Workbench',
        },
        body: JSON.stringify({ characterId }),
      });
      const data = (await res.json()) as LiveInspectResult & { error?: string };
      if (!res.ok) {
        setInspectError(data.error || 'Live read-only inspection failed.');
      } else {
        setInspectResult(data);
        await fetchStatus();
      }
    } catch {
      setInspectError('Failed to execute live read-only inspection request.');
    } finally {
      setInspectingId(null);
    }
  };

  const validation = status?.validation;
  const characters = validation?.characters ?? [];
  const selectableProfiles = characters.filter((c) => c.name.toLowerCase() !== 'examplechar');
  const db = status?.database;

  return (
    <div className="space-y-8">
      <section className="bg-white border border-slate-200 rounded-lg p-6">
        <div className="flex flex-wrap items-start justify-between gap-4 mb-5">
          <div>
            <h2 className="text-lg font-semibold text-slate-900">
              Secure Credential Storage &amp; Live Operations
            </h2>
            <p className="text-xs text-slate-500 mt-0.5">
              Credentials live exclusively in gitignored <code className="font-mono">dod_local_credentials.json</code> (POSIX <code className="font-mono">0o600</code>) and are never sent to logs, SQLite, or browser storage.
            </p>
          </div>
          <button
            type="button"
            onClick={() => void fetchStatus()}
            disabled={loading}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-700 bg-slate-100 hover:bg-slate-200 rounded-md transition-colors disabled:opacity-50"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
            <span>Refresh Status</span>
          </button>
        </div>

        {statusError && (
          <div className="mb-4 p-3 rounded border border-red-200 bg-red-50 text-xs text-red-800 flex items-center gap-2">
            <AlertTriangle className="w-4 h-4 shrink-0" />
            <span>{statusError}</span>
          </div>
        )}

        {validation && (
          <div className="grid grid-cols-1 md:grid-cols-4 gap-3 mb-6">
            <div className="border border-slate-200 rounded-md p-3">
              <div className="text-[11px] font-mono uppercase text-slate-500">Credentials File</div>
              <div className="mt-1 flex items-center gap-1.5 text-xs font-semibold text-slate-900">
                {validation.credentials_file_exists ? (
                  <CheckCircle2 className="w-4 h-4 text-emerald-600 shrink-0" />
                ) : (
                  <AlertTriangle className="w-4 h-4 text-amber-600 shrink-0" />
                )}
                <span>
                  {validation.credentials_file_exists ? `Present (${validation.file_mode ?? 'unknown'})` : 'Not created yet'}
                </span>
              </div>
              <div className="text-[11px] text-slate-500 mt-1 font-mono truncate">
                {validation.permissions_ok ? 'POSIX 0o600 enforced' : 'Awaiting 0o600 creation'}
              </div>
            </div>

            <div className="border border-slate-200 rounded-md p-3">
              <div className="text-[11px] font-mono uppercase text-slate-500">.gitignore Guard</div>
              <div className="mt-1 flex items-center gap-1.5 text-xs font-semibold text-slate-900">
                <ShieldCheck
                  className={`w-4 h-4 shrink-0 ${
                    validation.gitignore_excludes_credentials ? 'text-emerald-600' : 'text-red-600'
                  }`}
                />
                <span>
                  {validation.gitignore_excludes_credentials ? 'Excluded from Git' : 'Missing rule'}
                </span>
              </div>
              <div className="text-[11px] text-slate-500 mt-1 font-mono">dod_local_credentials.json</div>
            </div>

            <div className="border border-slate-200 rounded-md p-3">
              <div className="text-[11px] font-mono uppercase text-slate-500">Active Character</div>
              <div className="mt-1 text-xs font-semibold text-slate-900 font-mono">
                {validation.active_character ?? 'none'}
              </div>
              <div className="text-[11px] text-slate-500 mt-1">Preserved across runs</div>
            </div>

            <div className="border border-slate-200 rounded-md p-3">
              <div className="text-[11px] font-mono uppercase text-slate-500">Research Character</div>
              <div className="mt-1 text-xs font-semibold text-slate-900 font-mono">
                {validation.research_character ?? 'none'}
              </div>
              <div className="text-[11px] text-slate-500 mt-1">
                {status?.readiness?.mud_host ?? 'tdod.org'}:{status?.readiness?.mud_port ?? 4000}
              </div>
            </div>
          </div>
        )}

        <div className="grid grid-cols-1 lg:grid-cols-12 gap-6">
          <div className="lg:col-span-5 border border-slate-200 rounded-md p-5 bg-slate-50/70">
            <div className="flex items-center gap-2 mb-3">
              <KeyRound className="w-4 h-4 text-slate-700" />
              <h3 className="text-sm font-semibold text-slate-900">
                Secure Local Password Entry
              </h3>
            </div>
            <p className="text-xs text-slate-600 mb-4 leading-relaxed">
              Enter Loriska&apos;s existing <code className="font-mono">tdod.org</code> password locally. It is piped over <code className="font-mono">stdin</code> to Python and saved only to <code className="font-mono">dod_local_credentials.json</code> without printing, logging, or altering other characters.
            </p>

            <form onSubmit={handleSavePassword} className="space-y-3.5" autoComplete="off">
              <div>
                <label htmlFor="cred-char-select" className="block text-xs font-medium text-slate-700 mb-1">
                  Character Profile
                </label>
                <select
                  id="cred-char-select"
                  value={selectedCharId}
                  onChange={(e) => setSelectedCharId(e.target.value)}
                  className="w-full text-xs border border-slate-300 rounded px-2.5 py-2 bg-white text-slate-900 font-mono"
                >
                  {selectableProfiles.length === 0 ? (
                    <option value="loriska">loriska (Loriska)</option>
                  ) : (
                    selectableProfiles.map((c) => (
                      <option key={c.profile_id} value={c.profile_id}>
                        {c.name} ({c.profile_id})
                        {c.is_active_character ? ' — active' : ''}
                        {c.is_research_character ? ' — research' : ''}
                      </option>
                    ))
                  )}
                </select>
              </div>

              <div>
                <label htmlFor="cred-password-input" className="block text-xs font-medium text-slate-700 mb-1">
                  Existing Server Password
                </label>
                <div className="relative">
                  <input
                    id="cred-password-input"
                    type="password"
                    name="mud_character_password"
                    autoComplete="current-password"
                    value={passwordInput}
                    onChange={(e) => setPasswordInput(e.target.value)}
                    placeholder="Enter password (masked, cleared on submit)"
                    className="w-full text-xs border border-slate-300 rounded pl-8 pr-3 py-2 bg-white text-slate-900 font-mono focus:outline-none focus:ring-2 focus:ring-slate-900/20 focus:border-slate-900"
                  />
                  <Lock className="w-3.5 h-3.5 text-slate-400 absolute left-2.5 top-2.5 pointer-events-none" />
                </div>
              </div>

              <button
                type="submit"
                disabled={savingPassword}
                className="w-full inline-flex items-center justify-center gap-2 px-4 py-2 text-xs font-semibold text-white bg-slate-900 hover:bg-slate-800 rounded-md transition-colors disabled:opacity-50"
              >
                <Lock className="w-3.5 h-3.5" />
                <span>{savingPassword ? 'Saving to 0o600 Storage...' : 'Save Password Locally (0o600)'}</span>
              </button>
            </form>

            {saveMessage && (
              <div
                className={`mt-4 p-3 rounded text-xs border ${
                  saveMessage.kind === 'ok'
                    ? 'bg-emerald-50 border-emerald-200 text-emerald-900'
                    : 'bg-red-50 border-red-200 text-red-900'
                }`}
              >
                {saveMessage.text}
              </div>
            )}
          </div>

          <div className="lg:col-span-7 border border-slate-200 rounded-md p-5">
            <div className="flex items-center justify-between gap-2 mb-3">
              <h3 className="text-sm font-semibold text-slate-900">
                Character Profiles &amp; Live Read-Only Verification
              </h3>
              <span className="text-[11px] font-mono text-slate-500">CommandGate + Telnet</span>
            </div>

            <div className="overflow-x-auto">
              <table className="w-full text-left border-collapse text-xs">
                <thead>
                  <tr className="border-b border-slate-200 text-slate-500 font-mono text-[11px] uppercase">
                    <th className="py-2 pr-3">Character</th>
                    <th className="py-2 pr-3">Role / Build</th>
                    <th className="py-2 pr-3">Credentials</th>
                    <th className="py-2 text-right">Live Verify</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {characters.map((ch) => (
                    <tr key={ch.profile_id}>
                      <td className="py-2.5 pr-3">
                        <div className="font-semibold text-slate-900">{ch.name}</div>
                        <div className="font-mono text-[11px] text-slate-500">{ch.profile_id}</div>
                      </td>
                      <td className="py-2.5 pr-3 text-slate-700">
                        <div>
                          {ch.is_active_character && 'Active'}
                          {ch.is_active_character && ch.is_research_character && ' · '}
                          {ch.is_research_character && 'Research'}
                          {!ch.is_active_character && !ch.is_research_character && ch.role}
                        </div>
                        {(ch.race || ch.class_name) && (
                          <div className="text-[11px] text-slate-500">
                            {[ch.race, ch.class_name].filter(Boolean).join(' ')}
                          </div>
                        )}
                      </td>
                      <td className="py-2.5 pr-3 font-mono text-[11px]">
                        {ch.has_credentials ? (
                          <span className="text-emerald-700 font-semibold">
                            ready ({ch.credential_source})
                          </span>
                        ) : (
                          <span className="text-amber-700 font-semibold">missing</span>
                        )}
                      </td>
                      <td className="py-2.5 text-right">
                        <button
                          type="button"
                          disabled={!ch.has_credentials || inspectingId !== null}
                          onClick={() => void handleLiveInspect(ch.profile_id)}
                          className="inline-flex items-center gap-1.5 px-2.5 py-1.5 text-[11px] font-medium text-white bg-slate-900 hover:bg-slate-800 rounded disabled:opacity-40 transition-colors"
                        >
                          <Play className="w-3 h-3" />
                          <span>
                            {inspectingId === ch.profile_id ? 'Connecting...' : 'Inspect Read-Only'}
                          </span>
                        </button>
                      </td>
                    </tr>
                  ))}
                  {characters.length === 0 && (
                    <tr>
                      <td colSpan={4} className="py-6 text-center text-slate-500">
                        No character profiles loaded yet.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>

            {inspectError && (
              <div className="mt-4 p-3 rounded border border-red-200 bg-red-50 text-xs text-red-800">
                {inspectError}
              </div>
            )}

            {inspectResult && (
              <div className="mt-4 border border-slate-200 rounded-md p-4 bg-slate-50 space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="text-xs font-semibold text-slate-900">
                    Live Inspection: {inspectResult.char_name ?? inspectResult.character_id}
                  </div>
                  <div
                    className={`text-[11px] font-mono font-semibold ${
                      inspectResult.authenticated ? 'text-emerald-700' : 'text-red-700'
                    }`}
                  >
                    {inspectResult.authenticated ? 'AUTHENTICATED' : `FAILED (${inspectResult.reason})`}
                  </div>
                </div>

                {inspectResult.character_state && (
                  <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-[11px] font-mono bg-white border border-slate-200 rounded p-2.5">
                    <div>
                      <span className="text-slate-500">Level:</span>{' '}
                      <span className="text-slate-900 font-semibold">
                        {inspectResult.character_state.level ?? '?'}
                      </span>
                    </div>
                    <div>
                      <span className="text-slate-500">Build:</span>{' '}
                      <span className="text-slate-900">
                        {inspectResult.character_state.race ?? '?'}{' '}
                        {inspectResult.character_state.class_name ?? '?'}
                      </span>
                    </div>
                    <div>
                      <span className="text-slate-500">HP/MV:</span>{' '}
                      <span className="text-slate-900">
                        {inspectResult.character_state.hp_cur ?? '?'}/{inspectResult.character_state.hp_max ?? '?'}{' '}
                        · {inspectResult.character_state.mv_cur ?? '?'}/{inspectResult.character_state.mv_max ?? '?'}
                      </span>
                    </div>
                    <div>
                      <span className="text-slate-500">Room:</span>{' '}
                      <span className="text-slate-900">
                        #{inspectResult.character_state.room_vnum ?? '?'}{' '}
                        {inspectResult.character_state.room_title ?? ''}
                      </span>
                    </div>
                  </div>
                )}

                {inspectResult.outputs && inspectResult.outputs.length > 0 && (
                  <div className="space-y-2 max-h-64 overflow-y-auto">
                    {inspectResult.outputs.map((out) => (
                      <div key={out.command} className="bg-slate-900 text-slate-100 rounded p-2.5 text-[11px] font-mono">
                        <div className="text-slate-400 mb-1">
                          &gt; {out.command} ({out.outcome})
                        </div>
                        <pre className="whitespace-pre-wrap break-words leading-relaxed">
                          {out.plain_lines.join('\n') || '(no output)'}
                        </pre>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      </section>

      <section className="bg-white border border-slate-200 rounded-lg p-6">
        <div className="flex items-center gap-2 mb-4">
          <Database className="w-4 h-4 text-slate-700" />
          <h3 className="text-sm font-semibold text-slate-900">
            SQLite World Knowledge &amp; Progression Snapshot (<code className="font-mono">dod_master.db</code>)
          </h3>
        </div>

        {!db?.exists ? (
          <p className="text-xs text-slate-500">
            <code className="font-mono">dod_master.db</code> has not been initialized yet.
          </p>
        ) : (
          <div className="space-y-4">
            <div className="grid grid-cols-2 sm:grid-cols-5 gap-3">
              <div className="border border-slate-200 rounded p-3">
                <div className="text-[11px] text-slate-500">Cartobot Rooms</div>
                <div className="text-base font-bold font-mono text-slate-900">
                  {db.counts?.cartobot_rooms ?? 0}
                </div>
                <div className="text-[11px] text-slate-500 font-mono">
                  {db.counts?.cartobot_areas ?? 0} areas · {db.counts?.cartobot_exits ?? 0} exits
                </div>
              </div>
              <div className="border border-slate-200 rounded p-3">
                <div className="text-[11px] text-slate-500">Cartobot Mobs/Items</div>
                <div className="text-base font-bold font-mono text-slate-900">
                  {db.counts?.cartobot_mobs ?? 0} / {db.counts?.cartobot_items ?? 0}
                </div>
                <div className="text-[11px] text-slate-500 font-mono">
                  {db.counts?.cartobot_discrepancies ?? 0} discrepancies
                </div>
              </div>
              <div className="border border-slate-200 rounded p-3">
                <div className="text-[11px] text-slate-500">Knowledge Claims</div>
                <div className="text-base font-bold font-mono text-slate-900">
                  {db.counts?.knowledge_claims ?? 0}
                </div>
                <div className="text-[11px] text-slate-500 font-mono">verified + documented</div>
              </div>
              <div className="border border-slate-200 rounded p-3">
                <div className="text-[11px] text-slate-500">HLIST Topics</div>
                <div className="text-base font-bold font-mono text-slate-900">
                  {db.counts?.hlist_entries ?? 0}
                </div>
                <div className="text-[11px] text-slate-500 font-mono">help archive</div>
              </div>
              <div className="border border-slate-200 rounded p-3">
                <div className="text-[11px] text-slate-500">CommandGate Log</div>
                <div className="text-base font-bold font-mono text-slate-900">
                  {db.counts?.command_log ?? 0}
                </div>
                <div className="text-[11px] text-slate-500 font-mono">
                  {db.counts?.research_experiments ?? 0} experiments
                </div>
              </div>
            </div>

            {db.research_characters && db.research_characters.length > 0 && (
              <div className="overflow-x-auto border border-slate-200 rounded">
                <table className="w-full text-left text-xs border-collapse">
                  <thead>
                    <tr className="bg-slate-50 border-b border-slate-200 text-[11px] font-mono text-slate-500 uppercase">
                      <th className="py-2 px-3">Research Character</th>
                      <th className="py-2 px-3">Build</th>
                      <th className="py-2 px-3">Level</th>
                      <th className="py-2 px-3">Cycles</th>
                      <th className="py-2 px-3">XP Gained</th>
                      <th className="py-2 px-3">Room VNUM</th>
                      <th className="py-2 px-3">Status</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100 font-mono">
                    {db.research_characters.map((rc) => (
                      <tr key={rc.char_name}>
                        <td className="py-2 px-3 font-sans font-semibold text-slate-900">{rc.char_name}</td>
                        <td className="py-2 px-3 text-slate-700">
                          {rc.race ?? '?'} {rc.class_name ?? '?'}
                        </td>
                        <td className="py-2 px-3 text-slate-900">
                          {rc.level ?? 1}
                        </td>
                        <td className="py-2 px-3 text-slate-700">{rc.cycles_completed ?? 0}</td>
                        <td className="py-2 px-3 text-slate-700">{rc.total_xp_gained ?? 0}</td>
                        <td className="py-2 px-3 text-slate-700">#{rc.current_room_vnum ?? '?'}</td>
                        <td className="py-2 px-3 text-slate-700">{rc.status ?? 'unknown'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        )}
      </section>
    </div>
  );
}
