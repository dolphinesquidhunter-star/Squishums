import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Database,
  FlaskConical,
  KeyRound,
  Lock,
  OctagonX,
  Play,
  Power,
  RefreshCw,
  ShieldCheck,
  Square,
  Unplug,
  UserCheck,
} from 'lucide-react';
import { GoogleDriveDbImporter } from './GoogleDriveDbImporter';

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
  ok?: boolean;
  status?: string;
  error?: string;
  mudlet_gameplay_locked?: boolean;
  kill_switch_active?: boolean;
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

interface OperationalStateMeta {
  id:
    | 'brain_offline_or_failed'
    | 'db_unavailable'
    | 'bridge_disconnected'
    | 'game_disconnected'
    | 'bot_stopped'
    | 'verifying'
    | 'paused_stuck'
    | 'running';
  label: string;
  severity: 'ok' | 'warn' | 'error' | 'idle';
  summary: string;
}

interface SupportedModeMeta {
  id: string;
  label: string;
  requires_mudlet: boolean;
  requires_brain: boolean;
  mutates_mud: boolean;
  description: string;
}

interface BrainRuntimeStatus {
  ok: boolean;
  overall_state: string;
  operating_mode: string;
  brain: {
    listening: boolean;
    host: string;
    port: number;
    pid?: number | null;
    managed_pid_running?: boolean;
    port_occupied_by_other?: boolean;
    auth_required?: boolean;
    health?: {
      transport_mode?: string;
      connected?: boolean;
      kill_switch?: boolean;
      login_state?: string;
      mud_logged_in?: boolean;
      active_character?: string | null;
    } | null;
    status?: {
      operational_state?: string;
      operating_mode?: string;
      bridge_connected?: boolean;
      transport_mode?: string;
      kill_switch?: boolean;
      login_state?: string;
      mud_logged_in?: boolean;
      mudlet_gameplay_locked?: boolean;
      active_character?: string | null;
      active_character_id?: string | null;
    } | null;
  };
  database?: DatabaseSummary;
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
  runtime?: BrainRuntimeStatus | null;
  operational_state?: OperationalStateMeta;
  supported_operating_modes?: SupportedModeMeta[];
  database?: DatabaseSummary;
  checkedAt?: string;
}

interface DiagnosticsPayload {
  ok: boolean;
  checked_at?: string;
  runtime?: BrainRuntimeStatus;
  mud_tcp_probe?: {
    host?: string;
    port?: number;
    reachable?: boolean;
    latency_ms?: number;
    error?: string | null;
  };
  backups?: Array<{
    name: string;
    size_bytes: number;
    modified: string;
  }>;
  error?: string;
}

interface ReplaySimPayload {
  ok: boolean;
  report_path?: string;
  latest_report_path?: string;
  summary?: {
    seed?: number;
    scenarios_passed?: number;
    total_scenarios?: number;
    checks_passed?: number;
    checks_failed?: number;
    defects?: string[];
  };
  error?: string;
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
    mv_cur?: number | null;
    mv_max?: number | null;
    room_vnum?: number | null;
    room_title?: string | null;
  };
  outputs?: InspectOutputEntry[];
}

const FIVE_STATES: Array<{ id: OperationalStateMeta['id']; label: string }> = [
  { id: 'brain_offline_or_failed', label: 'Brain Offline' },
  { id: 'db_unavailable', label: 'DB Unavailable' },
  { id: 'bridge_disconnected', label: 'Bridge Disconnected' },
  { id: 'game_disconnected', label: 'Game Disconnected' },
  { id: 'bot_stopped', label: 'Bot Stopped' },
];

export function CredentialsAndLiveView() {
  const [status, setStatus] = useState<StatusPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [statusError, setStatusError] = useState<string | null>(null);

  const [opsBusy, setOpsBusy] = useState<string | null>(null);
  const [opsNotice, setOpsNotice] = useState<{ kind: 'ok' | 'err' | 'warn'; text: string } | null>(null);
  const [diagnostics, setDiagnostics] = useState<DiagnosticsPayload | null>(null);
  const [replayResult, setReplayResult] = useState<ReplaySimPayload | null>(null);

  const [selectedCharId, setSelectedCharId] = useState<string>('loriska');
  const syncedInitialCharRef = useRef(false);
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
        setStatusError(data.error || 'Failed to read local operational status.');
      } else {
        setStatus(data);
        const activeId = data.validation?.active_character;
        if (activeId && !syncedInitialCharRef.current) {
          syncedInitialCharRef.current = true;
          setSelectedCharId(activeId);
        }
      }
    } catch {
      setStatusError('Unable to reach local Express backend (/api/status).');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void fetchStatus();
  }, [fetchStatus]);

  const postOpsJson = async <T,>(url: string, payload: Record<string, unknown> = {}): Promise<{ ok: boolean; status: number; data: T }> => {
    const res = await fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Requested-With': 'DoD-Workbench',
      },
      body: JSON.stringify(payload),
    });
    const data = (await res.json()) as T;
    return { ok: res.ok, status: res.status, data };
  };

  const handleStartBrain = async () => {
    setOpsBusy('start_brain');
    setOpsNotice(null);
    try {
      const res = await postOpsJson<{ ok?: boolean; pid?: number; port?: number; backup_path?: string; already_running?: boolean; error?: string }>(
        '/api/ops/brain/start',
        {}
      );
      if (!res.ok || !res.data.ok) {
        setOpsNotice({ kind: 'err', text: res.data.error || 'Failed to start BotBrain.' });
      } else {
        setOpsNotice({
          kind: 'ok',
          text: res.data.already_running
            ? `BotBrain already running on 127.0.0.1:${res.data.port ?? 4765} (PID ${res.data.pid ?? '?'}).`
            : `BotBrain started on 127.0.0.1:${res.data.port ?? 4765} (PID ${res.data.pid ?? '?'}). Connect Mudlet with #botconnect.`,
        });
        await fetchStatus();
      }
    } catch {
      setOpsNotice({ kind: 'err', text: 'Request error starting BotBrain.' });
    } finally {
      setOpsBusy(null);
    }
  };

  const handleStopBrain = async () => {
    setOpsBusy('stop_brain');
    setOpsNotice(null);
    try {
      const res = await postOpsJson<{ ok?: boolean; brain_still_listening?: boolean; error?: string }>(
        '/api/ops/brain/stop',
        {}
      );
      if (!res.ok || !res.data.ok) {
        setOpsNotice({
          kind: 'err',
          text: res.data.error || 'Could not confirm BotBrain shutdown (check unmanaged processes).',
        });
      } else {
        setOpsNotice({ kind: 'ok', text: '#botstop sent and managed BotBrain stopped cleanly.' });
        await fetchStatus();
      }
    } catch {
      setOpsNotice({ kind: 'err', text: 'Request error stopping BotBrain.' });
    } finally {
      setOpsBusy(null);
    }
  };

  const handleBrainControl = async (
    action: 'botstop' | 'botstart' | 'disconnect_mudlet' | 'set_mode',
    extra: Record<string, unknown> = {}
  ) => {
    setOpsBusy(action);
    setOpsNotice(null);
    try {
      const res = await postOpsJson<{ ok?: boolean; message?: string; error?: string; mode?: string }>(
        '/api/ops/control',
        { action, ...extra }
      );
      if (!res.ok || !res.data.ok) {
        setOpsNotice({
          kind: res.status === 409 ? 'warn' : 'err',
          text: res.data.message || res.data.error || `Control action ${action} rejected.`,
        });
      } else {
        const msgMap: Record<string, string> = {
          botstop: 'Emergency #botstop engaged: command sending halted and queues cleared.',
          botstart: 'Autonomous loop started (#botstart).',
          disconnect_mudlet: 'Mudlet bridge session disconnected and #botstop engaged.',
          set_mode: `Switched Brain operating mode to ${res.data.mode ?? String(extra.mode ?? '')}.`,
        };
        setOpsNotice({ kind: 'ok', text: msgMap[action] || `Action ${action} completed.` });
        await fetchStatus();
      }
    } catch {
      setOpsNotice({ kind: 'err', text: `Failed sending ${action} command to BotBrain.` });
    } finally {
      setOpsBusy(null);
    }
  };

  const handleRunDiagnostics = async () => {
    setOpsBusy('diagnostics');
    setOpsNotice(null);
    try {
      const res = await postOpsJson<DiagnosticsPayload>('/api/ops/diagnostics', {});
      setDiagnostics(res.data);
      setOpsNotice({
        kind: res.data.ok ? 'ok' : 'warn',
        text: res.data.ok
          ? 'Operational diagnostics completed (config, DB PRAGMA quick_check, backups, and TCP probe).'
          : 'Diagnostics finished with warnings — inspect results below.',
      });
      await fetchStatus();
    } catch {
      setOpsNotice({ kind: 'err', text: 'Failed to run operational diagnostics.' });
    } finally {
      setOpsBusy(null);
    }
  };

  const handleRunReplaySim = async () => {
    setOpsBusy('replay_sim');
    setOpsNotice(null);
    try {
      const res = await postOpsJson<ReplaySimPayload>('/api/ops/replay-sim', {});
      setReplayResult(res.data);
      setOpsNotice({
        kind: res.ok && res.data.ok ? 'ok' : 'err',
        text:
          res.ok && res.data.ok
            ? `Offline Replay/Sim passed (${res.data.summary?.scenarios_passed ?? 0}/${res.data.summary?.total_scenarios ?? 0} scenarios; zero live MUD traffic).`
            : res.data.error || 'Offline Replay/Sim failed.',
      });
    } catch {
      setOpsNotice({ kind: 'err', text: 'Failed to execute offline Replay/Sim suite.' });
    } finally {
      setOpsBusy(null);
    }
  };

  const handleSelectActiveCharacter = async (characterId: string) => {
    setOpsBusy(`select_${characterId}`);
    setOpsNotice(null);
    try {
      const res = await postOpsJson<{ ok?: boolean; active_character?: string; error?: string }>(
        '/api/ops/character/select',
        { characterId }
      );
      if (!res.ok || !res.data.ok) {
        setOpsNotice({
          kind: res.status === 409 ? 'warn' : 'err',
          text: res.data.error || 'Unable to switch active character.',
        });
      } else {
        setSelectedCharId(characterId);
        setOpsNotice({
          kind: 'ok',
          text: `Active character switched to ${res.data.active_character ?? characterId} in dod_profiles.json.`,
        });
        await fetchStatus();
      }
    } catch {
      setOpsNotice({ kind: 'err', text: 'Failed to switch active character.' });
    } finally {
      setOpsBusy(null);
    }
  };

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
      const res = await postOpsJson<{
        ok?: boolean;
        error?: string;
        profile_id?: string;
        char_name?: string;
        file_mode?: string;
        active_character_preserved?: string;
      }>('/api/credentials/recover', {
        characterId: selectedCharId,
        password: secretToSubmit,
      });
      if (!res.ok || !res.data.ok) {
        setSaveMessage({
          kind: 'err',
          text: res.data.error || 'Could not save credentials.',
        });
      } else {
        setSaveMessage({
          kind: 'ok',
          text: `Saved password for ${res.data.char_name ?? res.data.profile_id} to gitignored dod_local_credentials.json (mode ${res.data.file_mode ?? '0o600'}). Active character remains ${res.data.active_character_preserved ?? 'loriska'}.`,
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
      const res = await postOpsJson<LiveInspectResult & { error?: string }>(
        '/api/live/inspect-readonly',
        { characterId }
      );
      if (!res.ok) {
        setInspectError(res.data.error || 'Live read-only inspection failed.');
      } else {
        setInspectResult(res.data);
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
  const runtime = status?.runtime;
  const brain = runtime?.brain;
  const brainListening = Boolean(brain?.listening);
  const bridgeConnected = Boolean(brain?.status?.bridge_connected ?? brain?.health?.connected);
  const mudLoggedIn = Boolean(brain?.status?.mud_logged_in ?? brain?.health?.mud_logged_in);
  const killSwitchActive = Boolean(brain?.status?.kill_switch ?? brain?.health?.kill_switch ?? db?.kill_switch_active);
  const opState = status?.operational_state;
  const activeMode = runtime?.operating_mode ?? 'mudlet_gameplay';
  const supportedModes = status?.supported_operating_modes ?? [];
  const activePlayBlocksSwitch =
    opState?.id === 'running' || opState?.id === 'verifying' || bridgeConnected;

  const stateBannerColors: Record<OperationalStateMeta['severity'], string> = {
    ok: 'border-emerald-200 bg-emerald-50 text-emerald-950',
    warn: 'border-amber-200 bg-amber-50 text-amber-950',
    error: 'border-red-200 bg-red-50 text-red-950',
    idle: 'border-slate-200 bg-slate-100 text-slate-900',
  };

  return (
    <div className="space-y-8">
      {!db?.exists && (
        <GoogleDriveDbImporter
          dbExists={false}
          onImported={fetchStatus}
        />
      )}

      <section className="bg-white border border-slate-200 rounded-lg p-6 space-y-5">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <h2 className="text-lg font-semibold text-slate-900">
              Operational Control Console
            </h2>
            <p className="text-xs text-slate-500 mt-0.5">
              Manage local BotBrain lifecycle, Mudlet 5.0.2 bridge safety, operating modes, diagnostics, and active character switching.
            </p>
          </div>
          <button
            type="button"
            onClick={() => void fetchStatus()}
            disabled={loading || opsBusy !== null}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-700 bg-slate-100 hover:bg-slate-200 rounded-md transition-colors disabled:opacity-50"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
            <span>Refresh Status</span>
          </button>
        </div>

        {statusError && (
          <div className="p-3 rounded border border-red-200 bg-red-50 text-xs text-red-800 flex items-center gap-2">
            <AlertTriangle className="w-4 h-4 shrink-0" />
            <span>{statusError}</span>
          </div>
        )}

        {opState && (
          <div
            data-testid="operational-state-banner"
            className={`border rounded-md p-4 ${stateBannerColors[opState.severity]}`}
          >
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-2.5">
                <Activity className="w-4 h-4 shrink-0" />
                <div>
                  <div className="text-sm font-semibold">{opState.label}</div>
                  <div className="text-xs opacity-85 mt-0.5">{opState.summary}</div>
                </div>
              </div>
              <div className="text-[11px] font-mono opacity-80">
                state={opState.id} · mode={activeMode}
              </div>
            </div>

            <div className="mt-3 pt-3 border-t border-current/15 grid grid-cols-2 sm:grid-cols-5 gap-2 text-[11px] font-mono">
              {FIVE_STATES.map((st) => {
                const isCurrent = opState.id === st.id;
                return (
                  <div
                    key={st.id}
                    className={`px-2 py-1 rounded border ${
                      isCurrent
                        ? 'border-slate-900 bg-white text-slate-900 font-semibold'
                        : 'border-current/15 opacity-70'
                    }`}
                  >
                    {isCurrent ? '● ' : '○ '}
                    {st.label}
                  </div>
                );
              })}
            </div>
          </div>
        )}

        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
          <div className="border border-slate-200 rounded-md p-3">
            <div className="text-[11px] font-mono uppercase text-slate-500">BotBrain Host</div>
            <div className="mt-1 text-xs font-semibold text-slate-900 font-mono">
              {brainListening
                ? `Listening (PID ${brain?.pid ?? '?'})`
                : brain?.port_occupied_by_other
                  ? 'Port occupied (non-Brain)'
                  : 'Offline'}
            </div>
            <div className="text-[11px] text-slate-500 mt-1 font-mono">
              127.0.0.1:{brain?.port ?? 4765} · {brain?.auth_required ? 'Token auth on' : 'Localhost-only'}
            </div>
          </div>

          <div className="border border-slate-200 rounded-md p-3">
            <div className="text-[11px] font-mono uppercase text-slate-500">Mudlet Bridge &amp; MUD</div>
            <div className="mt-1 text-xs font-semibold text-slate-900 font-mono">
              {bridgeConnected
                ? `Connected (${brain?.status?.transport_mode ?? brain?.health?.transport_mode ?? 'bridge'})`
                : 'Bridge disconnected'}
            </div>
            <div className="text-[11px] text-slate-500 mt-1 font-mono">
              MUD: {mudLoggedIn ? 'logged_in' : brain?.status?.login_state ?? 'offline'}
            </div>
          </div>

          <div className="border border-slate-200 rounded-md p-3">
            <div className="text-[11px] font-mono uppercase text-slate-500">Kill Switch &amp; Mode</div>
            <div className="mt-1 text-xs font-semibold text-slate-900 font-mono">
              {killSwitchActive ? '#botstop ACTIVE' : 'Kill switch clear'}
            </div>
            <div className="text-[11px] text-slate-500 mt-1 font-mono truncate">
              mode: {activeMode}
            </div>
          </div>

          <div className="border border-slate-200 rounded-md p-3">
            <div className="text-[11px] font-mono uppercase text-slate-500">SQLite Safety</div>
            <div className="mt-1 text-xs font-semibold text-slate-900 font-mono">
              {!db?.exists
                ? 'Missing (not created)'
                : db.ok
                  ? 'quick_check: ok'
                  : `Unavailable (${db.status ?? 'corrupt'})`}
            </div>
            <div className="text-[11px] text-slate-500 mt-1 font-mono">
              {db?.mudlet_gameplay_locked ? 'Mudlet gameplay locked' : 'Phase 1 unlocked'}
            </div>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2.5 pt-1">
          <button
            type="button"
            onClick={() => void handleStartBrain()}
            disabled={opsBusy !== null || brainListening || (Boolean(db?.exists) && !db?.ok)}
            className="inline-flex items-center gap-1.5 px-3.5 py-2 text-xs font-semibold text-white bg-slate-900 hover:bg-slate-800 rounded-md transition-colors disabled:opacity-40"
          >
            <Power className="w-3.5 h-3.5" />
            <span>{opsBusy === 'start_brain' ? 'Starting Brain...' : 'Start Brain'}</span>
          </button>

          <button
            type="button"
            onClick={() => void handleStopBrain()}
            disabled={opsBusy !== null || !brainListening}
            className="inline-flex items-center gap-1.5 px-3.5 py-2 text-xs font-semibold text-slate-800 bg-slate-100 hover:bg-slate-200 border border-slate-300 rounded-md transition-colors disabled:opacity-40"
          >
            <Square className="w-3.5 h-3.5" />
            <span>{opsBusy === 'stop_brain' ? 'Stopping Brain...' : 'Stop Brain'}</span>
          </button>

          <button
            type="button"
            onClick={() => void handleBrainControl('botstop', { reason: 'workbench_emergency_stop' })}
            disabled={opsBusy !== null || !brainListening}
            className="inline-flex items-center gap-1.5 px-3.5 py-2 text-xs font-semibold text-white bg-red-700 hover:bg-red-800 rounded-md transition-colors disabled:opacity-40"
          >
            <OctagonX className="w-3.5 h-3.5" />
            <span>{opsBusy === 'botstop' ? 'Halting...' : 'Emergency Stop (#botstop)'}</span>
          </button>

          <button
            type="button"
            onClick={() => void handleBrainControl('disconnect_mudlet', { reason: 'workbench_disconnect' })}
            disabled={opsBusy !== null || !brainListening || !bridgeConnected}
            className="inline-flex items-center gap-1.5 px-3 py-2 text-xs font-medium text-slate-700 bg-white hover:bg-slate-50 border border-slate-300 rounded-md transition-colors disabled:opacity-40"
          >
            <Unplug className="w-3.5 h-3.5" />
            <span>Disconnect Mudlet</span>
          </button>

          <button
            type="button"
            onClick={() => void handleRunDiagnostics()}
            disabled={opsBusy !== null}
            className="inline-flex items-center gap-1.5 px-3 py-2 text-xs font-medium text-slate-700 bg-white hover:bg-slate-50 border border-slate-300 rounded-md transition-colors disabled:opacity-40"
          >
            <ShieldCheck className="w-3.5 h-3.5" />
            <span>{opsBusy === 'diagnostics' ? 'Checking...' : 'Run Diagnostics'}</span>
          </button>

          <button
            type="button"
            onClick={() => void handleRunReplaySim()}
            disabled={opsBusy !== null}
            className="inline-flex items-center gap-1.5 px-3 py-2 text-xs font-medium text-slate-700 bg-white hover:bg-slate-50 border border-slate-300 rounded-md transition-colors disabled:opacity-40"
          >
            <FlaskConical className="w-3.5 h-3.5" />
            <span>{opsBusy === 'replay_sim' ? 'Running Replay/Sim...' : 'Run Offline Replay/Sim'}</span>
          </button>
        </div>

        {opsNotice && (
          <div
            data-testid="ops-notice"
            className={`p-3 rounded border text-xs ${
              opsNotice.kind === 'ok'
                ? 'bg-emerald-50 border-emerald-200 text-emerald-900'
                : opsNotice.kind === 'warn'
                  ? 'bg-amber-50 border-amber-200 text-amber-900'
                  : 'bg-red-50 border-red-200 text-red-900'
            }`}
          >
            {opsNotice.text}
          </div>
        )}

        {supportedModes.length > 0 && (
          <div className="border-t border-slate-200 pt-4">
            <div className="text-xs font-semibold text-slate-900 mb-2">
              Supported Operating Modes
            </div>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-2.5">
              {supportedModes.map((m) => {
                const isActive = activeMode === m.id;
                const switchableViaBrain = m.id === 'mudlet_gameplay' || m.id === 'autonomous_verification';
                return (
                  <div
                    key={m.id}
                    className={`border rounded-md p-3 flex flex-col justify-between gap-2 ${
                      isActive ? 'border-slate-900 bg-slate-50' : 'border-slate-200 bg-white'
                    }`}
                  >
                    <div>
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-xs font-semibold text-slate-900">{m.label}</span>
                        <span className="text-[10px] font-mono text-slate-500">
                          {m.requires_mudlet ? 'Mudlet' : m.requires_brain ? 'Local Brain' : 'Offline/CLI'}
                        </span>
                      </div>
                      <p className="text-[11px] text-slate-600 mt-1 leading-relaxed">
                        {m.description}
                      </p>
                    </div>
                    {switchableViaBrain && (
                      <button
                        type="button"
                        disabled={opsBusy !== null || !brainListening || isActive}
                        onClick={() => void handleBrainControl('set_mode', { mode: m.id })}
                        className="self-start px-2.5 py-1 text-[11px] font-medium border border-slate-300 rounded bg-white hover:bg-slate-100 text-slate-800 disabled:opacity-40"
                      >
                        {isActive ? 'Current Mode' : 'Select Brain Mode'}
                      </button>
                    )}
                  </div>
                );
              })}
            </div>
          </div>
        )}

        {(diagnostics || replayResult) && (
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 border-t border-slate-200 pt-4">
            {diagnostics && (
              <div
                data-testid="diagnostics-snapshot"
                className="border border-slate-200 rounded-md p-4 bg-slate-50/70 space-y-2 text-xs"
              >
                <div className="font-semibold text-slate-900">Diagnostics Snapshot</div>
                <div className="font-mono text-[11px] text-slate-700">
                  MUD TCP ({diagnostics.mud_tcp_probe?.host ?? 'tdod.org'}:
                  {diagnostics.mud_tcp_probe?.port ?? 4000}):{' '}
                  {diagnostics.mud_tcp_probe?.reachable
                    ? diagnostics.mud_tcp_probe.latency_ms !== undefined
                      ? `reachable (${diagnostics.mud_tcp_probe.latency_ms} ms)`
                      : 'reachable (TCP ok)'
                    : `unreachable (${diagnostics.mud_tcp_probe?.error ?? 'blocked'})`}
                </div>
                <div className="font-mono text-[11px] text-slate-700">
                  Backups found: {diagnostics.backups?.length ?? 0}
                  {diagnostics.backups && diagnostics.backups[0]
                    ? ` (latest: ${diagnostics.backups[0].name})`
                    : ''}
                </div>
              </div>
            )}

            {replayResult && (
              <div
                data-testid="replay-sim-results"
                className="border border-slate-200 rounded-md p-4 bg-slate-50/70 space-y-2 text-xs"
              >
                <div className="font-semibold text-slate-900">
                  Offline Replay &amp; Simulation Results
                </div>
                <div className="font-mono text-[11px] text-slate-700">
                  Scenarios: {replayResult.summary?.scenarios_passed ?? 0}/
                  {replayResult.summary?.total_scenarios ?? 0} PASS · Checks:{' '}
                  {replayResult.summary?.checks_passed ?? 0} pass /{' '}
                  {replayResult.summary?.checks_failed ?? 0} fail
                </div>
                <div className="text-[11px] text-slate-500">
                  Provenance: simulated offline sandbox (never counts as live MUD verification).
                </div>
              </div>
            )}
          </div>
        )}
      </section>

      {db?.exists && (
        <GoogleDriveDbImporter
          dbExists={true}
          onImported={fetchStatus}
        />
      )}

      <section className="bg-white border border-slate-200 rounded-lg p-6">
        <div className="flex flex-wrap items-start justify-between gap-4 mb-5">
          <div>
            <h2 className="text-lg font-semibold text-slate-900">
              Secure Credential Storage &amp; Character Profiles
            </h2>
            <p className="text-xs text-slate-500 mt-0.5">
              Credentials live exclusively in gitignored <code className="font-mono">dod_local_credentials.json</code> (POSIX <code className="font-mono">0o600</code>) and are never sent to logs, SQLite, or browser storage.
            </p>
          </div>
        </div>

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
              <div className="text-[11px] text-slate-500 mt-1">Stored in dod_profiles.json</div>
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
              Enter your existing <code className="font-mono">tdod.org</code> character password locally. It is piped over <code className="font-mono">stdin</code> to Python and saved only to <code className="font-mono">dod_local_credentials.json</code> without printing, logging, or altering other characters.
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
                Character Profiles, Switching &amp; Read-Only Verify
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
                    <th className="py-2 text-right">Actions</th>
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
                        <div className="inline-flex items-center justify-end gap-1.5">
                          <button
                            type="button"
                            disabled={
                              ch.is_active_character ||
                              activePlayBlocksSwitch ||
                              opsBusy !== null
                            }
                            onClick={() => void handleSelectActiveCharacter(ch.profile_id)}
                            title={
                              activePlayBlocksSwitch
                                ? 'Stop bot and disconnect Mudlet before switching active character'
                                : undefined
                            }
                            className="inline-flex items-center gap-1 px-2 py-1.5 text-[11px] font-medium text-slate-700 bg-slate-100 hover:bg-slate-200 rounded disabled:opacity-40 transition-colors"
                          >
                            <UserCheck className="w-3 h-3" />
                            <span>{ch.is_active_character ? 'Active' : 'Set Active'}</span>
                          </button>

                          <button
                            type="button"
                            disabled={!ch.has_credentials || inspectingId !== null}
                            onClick={() => void handleLiveInspect(ch.profile_id)}
                            className="inline-flex items-center gap-1 px-2.5 py-1.5 text-[11px] font-medium text-white bg-slate-900 hover:bg-slate-800 rounded disabled:opacity-40 transition-colors"
                          >
                            <Play className="w-3 h-3" />
                            <span>
                              {inspectingId === ch.profile_id ? 'Connecting...' : 'Inspect'}
                            </span>
                          </button>
                        </div>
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
            <code className="font-mono">dod_master.db</code> has not been initialized yet. Non-mutating status checks never create a blank database.
          </p>
        ) : !db.ok ? (
          <div className="p-3 rounded border border-red-200 bg-red-50 text-xs text-red-800">
            <code className="font-mono">dod_master.db</code> failed read-only integrity check ({db.error ?? db.status ?? 'corrupt'}). Startup refuses modifying a corrupt database.
          </div>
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
