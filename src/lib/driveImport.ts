export interface DriveFileCandidate {
  id: string;
  name: string;
  mimeType: string;
  sizeBytes: number | null;
  modifiedTime: string | null;
  parents: string[];
  md5Checksum: string | null;
  kind: 'sqlite' | 'wal' | 'shm' | 'archive' | 'other';
}

export interface DriveListResponse {
  ok: boolean;
  files: DriveFileCandidate[];
  targetDbExists: boolean;
  targetDbPath: string;
  error?: string;
}

export interface DriveImportResponse {
  ok: boolean;
  requiresOverwriteConfirmation?: boolean;
  error?: string;
  targetDbPath?: string;
  backupPath?: string | null;
  sha256?: string;
  sizeBytes?: number;
  walCopied?: boolean;
  shmCopied?: boolean;
  verification?: {
    quick_check?: string;
    integrity_check?: string;
    table_count?: number;
    matching_schema_table_count?: number;
    expected_schema_table_count?: number;
    readonly_summary?: {
      character_state?: {
        char_name?: string | null;
        level?: number | null;
        class_name?: string | null;
        room_vnum?: number | null;
        room_title?: string | null;
      } | null;
      counts?: Record<string, number>;
    };
  };
}

export function classifyDriveCandidateKind(name: string): DriveFileCandidate['kind'] {
  const low = name.trim().toLowerCase();
  if (low.endsWith('.db-wal')) {
    return 'wal';
  }
  if (low.endsWith('.db-shm')) {
    return 'shm';
  }
  if (low.endsWith('.zip')) {
    return 'archive';
  }
  if (low.endsWith('.db') || low.endsWith('.sqlite') || low.endsWith('.sqlite3')) {
    return 'sqlite';
  }
  return 'other';
}

export function isImportablePrimaryCandidate(file: Pick<DriveFileCandidate, 'name' | 'kind'>): boolean {
  return file.kind === 'sqlite' || file.kind === 'archive';
}

export function findCompanionWalAndShm(
  primary: DriveFileCandidate,
  allFiles: DriveFileCandidate[]
): { wal: DriveFileCandidate | null; shm: DriveFileCandidate | null } {
  if (primary.kind !== 'sqlite') {
    return { wal: null, shm: null };
  }
  const baseLower = primary.name.trim().toLowerCase();
  const primaryParents = new Set(primary.parents);

  const matchesParent = (cand: DriveFileCandidate): boolean => {
    if (primaryParents.size === 0 || cand.parents.length === 0) {
      return true;
    }
    return cand.parents.some((p) => primaryParents.has(p));
  };

  const wal =
    allFiles.find(
      (f) =>
        f.id !== primary.id &&
        f.kind === 'wal' &&
        f.name.trim().toLowerCase() === `${baseLower}-wal` &&
        matchesParent(f)
    ) ?? null;

  const shm =
    allFiles.find(
      (f) =>
        f.id !== primary.id &&
        f.kind === 'shm' &&
        f.name.trim().toLowerCase() === `${baseLower}-shm` &&
        matchesParent(f)
    ) ?? null;

  return { wal, shm };
}

export function formatFileSize(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes) || bytes < 0) {
    return 'Unknown size';
  }
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  const kb = bytes / 1024;
  if (kb < 1024) {
    return `${kb.toFixed(1)} KB`;
  }
  const mb = kb / 1024;
  if (mb < 1024) {
    return `${mb.toFixed(2)} MB`;
  }
  return `${(mb / 1024).toFixed(2)} GB`;
}

export function isDriveAuthErrorStatus(status: number): boolean {
  return status === 401;
}

export async function listDriveDatabaseFiles(
  accessToken: string,
  searchQuery: string
): Promise<{ status: number; data: DriveListResponse }> {
  const qs = searchQuery.trim() ? `?q=${encodeURIComponent(searchQuery.trim())}` : '';
  const res = await fetch(`/api/drive/files${qs}`, {
    method: 'GET',
    headers: {
      Accept: 'application/json',
      Authorization: `Bearer ${accessToken}`,
    },
  });
  const data = (await res.json()) as DriveListResponse;
  return { status: res.status, data };
}

export async function importDatabaseFromDrive(
  accessToken: string,
  payload: {
    fileId: string;
    fileName: string;
    walFileId?: string | null;
    shmFileId?: string | null;
    overwriteConfirmed: boolean;
  }
): Promise<{ status: number; data: DriveImportResponse }> {
  const res = await fetch('/api/drive/import', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Accept: 'application/json',
      Authorization: `Bearer ${accessToken}`,
      'X-Requested-With': 'DoD-Workbench',
    },
    body: JSON.stringify(payload),
  });
  const data = (await res.json()) as DriveImportResponse;
  return { status: res.status, data };
}
