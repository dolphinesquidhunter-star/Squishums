import { useCallback, useEffect, useState, type FormEvent } from 'react';
import type { User } from 'firebase/auth';
import {
  AlertTriangle,
  CheckCircle2,
  Database,
  FileArchive,
  FolderSync,
  HardDriveDownload,
  LogOut,
  RefreshCw,
  Search,
  ShieldCheck,
} from 'lucide-react';
import {
  clearCachedDriveAccessToken,
  initDriveAuth,
  signInWithGoogleDrive,
  signOutGoogleDrive,
} from '../lib/driveAuth';
import {
  findCompanionWalAndShm,
  formatFileSize,
  importDatabaseFromDrive,
  isDriveAuthErrorStatus,
  isImportablePrimaryCandidate,
  listDriveDatabaseFiles,
  type DriveFileCandidate,
  type DriveImportResponse,
} from '../lib/driveImport';

interface GoogleDriveDbImporterProps {
  dbExists: boolean;
  onImported: () => Promise<void> | void;
}

export function GoogleDriveDbImporter({ dbExists, onImported }: GoogleDriveDbImporterProps) {
  const [isCheckingAuth, setIsCheckingAuth] = useState(true);
  const [needsAuth, setNeedsAuth] = useState(true);
  const [user, setUser] = useState<User | null>(null);
  const [accessToken, setAccessToken] = useState<string | null>(null);
  const [isSigningIn, setIsSigningIn] = useState(false);
  const [authNotice, setAuthNotice] = useState<string | null>(null);

  const [searchQuery, setSearchQuery] = useState('dod_master');
  const [loadingFiles, setLoadingFiles] = useState(false);
  const [files, setFiles] = useState<DriveFileCandidate[]>([]);
  const [targetDbPath, setTargetDbPath] = useState<string>('/app/applet/dod_master.db');
  const [serverTargetExists, setServerTargetExists] = useState<boolean>(dbExists);
  const [listError, setListError] = useState<string | null>(null);

  const [pendingImportFile, setPendingImportFile] = useState<DriveFileCandidate | null>(null);
  const [importing, setImporting] = useState(false);
  const [importError, setImportError] = useState<string | null>(null);
  const [importResult, setImportResult] = useState<DriveImportResponse | null>(null);

  useEffect(() => {
    setServerTargetExists(dbExists);
  }, [dbExists]);

  const fetchDriveFiles = useCallback(async (token: string, query: string) => {
    setLoadingFiles(true);
    setListError(null);
    try {
      const { status, data } = await listDriveDatabaseFiles(token, query);
      if (isDriveAuthErrorStatus(status)) {
        clearCachedDriveAccessToken();
        setAccessToken(null);
        setNeedsAuth(true);
        setAuthNotice(data.error || 'Your Google Drive authorization expired. Please sign in again.');
        return;
      }
      if (!data.ok) {
        setListError(data.error || 'Unable to list files from Google Drive.');
        return;
      }
      setFiles(data.files);
      setServerTargetExists(data.targetDbExists);
      if (data.targetDbPath) {
        setTargetDbPath(data.targetDbPath);
      }
    } catch {
      setListError('Network error communicating with Google Drive importer.');
    } finally {
      setLoadingFiles(false);
    }
  }, []);

  useEffect(() => {
    const unsubscribe = initDriveAuth(
      (signedInUser, token) => {
        setUser(signedInUser);
        setAccessToken(token);
        setNeedsAuth(false);
        setIsCheckingAuth(false);
      },
      () => {
        setUser(null);
        setAccessToken(null);
        setNeedsAuth(true);
        setIsCheckingAuth(false);
      }
    );
    return unsubscribe;
  }, []);

  const handleGoogleSignIn = async () => {
    setIsSigningIn(true);
    setAuthNotice(null);
    setImportError(null);
    try {
      const res = await signInWithGoogleDrive();
      setUser(res.user);
      setAccessToken(res.accessToken);
      setNeedsAuth(false);
      await fetchDriveFiles(res.accessToken, searchQuery);
    } catch (err) {
      const msg = err instanceof Error ? err.message : '';
      if (msg.toLowerCase().includes('popup')) {
        setAuthNotice('Sign-in was cancelled or blocked. Please allow pop-ups and try again.');
      } else {
        setAuthNotice('Sign-in did not complete. Please try again and allow Google Drive read-only access.');
      }
    } finally {
      setIsSigningIn(false);
    }
  };

  const handleGoogleSignOut = async () => {
    await signOutGoogleDrive();
    setUser(null);
    setAccessToken(null);
    setNeedsAuth(true);
    setFiles([]);
    setPendingImportFile(null);
    setListError(null);
  };

  const handleSearchSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!accessToken) {
      return;
    }
    await fetchDriveFiles(accessToken, searchQuery);
  };

  const handleConfirmImport = async () => {
    if (!pendingImportFile || !accessToken) {
      return;
    }
    const chosen = pendingImportFile;
    const companions = findCompanionWalAndShm(chosen, files);
    setImporting(true);
    setImportError(null);

    try {
      const { status, data } = await importDatabaseFromDrive(accessToken, {
        fileId: chosen.id,
        fileName: chosen.name,
        walFileId: companions.wal?.id ?? null,
        shmFileId: companions.shm?.id ?? null,
        overwriteConfirmed: serverTargetExists,
      });

      if (isDriveAuthErrorStatus(status)) {
        clearCachedDriveAccessToken();
        setAccessToken(null);
        setNeedsAuth(true);
        setPendingImportFile(null);
        setAuthNotice(data.error || 'Your Google Drive authorization expired. Please sign in again.');
        return;
      }

      if (!data.ok) {
        setImportError(data.error || 'Database import verification failed.');
        return;
      }

      setImportResult(data);
      setPendingImportFile(null);
      setServerTargetExists(true);
      await onImported();
    } catch {
      setImportError('Failed importing database file from Google Drive.');
    } finally {
      setImporting(false);
    }
  };

  const importableFiles = files.filter((f) => isImportablePrimaryCandidate(f));
  const pendingCompanions = pendingImportFile ? findCompanionWalAndShm(pendingImportFile, files) : { wal: null, shm: null };

  return (
    <section
      data-testid="google-drive-db-importer"
      className="bg-white border border-slate-200 rounded-lg p-6 space-y-4"
    >
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="flex items-start gap-3">
          <div className="p-2 rounded-md bg-slate-100 text-slate-800 shrink-0">
            <FolderSync className="w-5 h-5" />
          </div>
          <div>
            <h2 className="text-lg font-semibold text-slate-900">
              Google Drive Database Import
            </h2>
            <p className="text-xs text-slate-500 mt-0.5">
              Connect Google Drive (read-only) to locate <code className="font-mono">dod_master.db</code> or a <code className="font-mono">.zip</code> backup, verify SQLite integrity read-only, and place it at{' '}
              <code className="font-mono text-slate-700">{targetDbPath}</code>.
            </p>
          </div>
        </div>

        {!needsAuth && user && (
          <div className="flex items-center gap-2.5 text-xs">
            <span className="font-mono text-slate-600 truncate max-w-[220px]" title={user.email ?? undefined}>
              {user.email ?? user.displayName ?? 'Connected'}
            </span>
            <button
              type="button"
              onClick={() => void handleGoogleSignOut()}
              className="inline-flex items-center gap-1.5 px-2.5 py-1.5 font-medium text-slate-700 bg-slate-100 hover:bg-slate-200 rounded-md transition-colors"
            >
              <LogOut className="w-3.5 h-3.5" />
              <span>Disconnect Drive</span>
            </button>
          </div>
        )}
      </div>

      {isCheckingAuth ? (
        <div className="border border-slate-200 rounded-md p-5 bg-slate-50 animate-pulse space-y-2.5">
          <div className="h-4 w-48 bg-slate-200 rounded" />
          <div className="h-3 w-80 bg-slate-200 rounded" />
        </div>
      ) : needsAuth ? (
        <div className="border border-slate-200 rounded-md p-5 bg-slate-50/70 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
          <div className="space-y-1.5">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-900">
              <Database className="w-4 h-4 text-slate-700 shrink-0" />
              <span>
                {dbExists
                  ? 'Import or Refresh Database from Google Drive'
                  : 'Connect Google Drive to Copy Existing dod_master.db'}
              </span>
            </div>
            <p className="text-xs text-slate-600 max-w-2xl leading-relaxed">
              Grant read-only Google Drive access to search for your <code className="font-mono">dod_master.db</code> (plus any companion <code className="font-mono">-wal</code>/<code className="font-mono">-shm</code> or <code className="font-mono">.zip</code>). Every file is verified with <code className="font-mono">PRAGMA integrity_check</code> before entering the workspace, and stays excluded from Git.
            </p>
            {authNotice && (
              <div className="pt-1 text-xs text-amber-800 flex items-center gap-1.5">
                <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
                <span>{authNotice}</span>
              </div>
            )}
          </div>

          <button
            type="button"
            onClick={() => void handleGoogleSignIn()}
            disabled={isSigningIn}
            className="gsi-material-button inline-flex items-center justify-center gap-3 px-4 py-2.5 bg-white hover:bg-slate-50 border border-slate-300 rounded-md shadow-xs text-sm font-medium text-[#1F1F1F] transition-colors shrink-0 whitespace-nowrap cursor-pointer disabled:opacity-60"
          >
            <span className="w-5 h-5 shrink-0" aria-hidden="true">
              <svg version="1.1" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48" className="w-full h-full block">
                <path fill="#EA4335" d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z" />
                <path fill="#4285F4" d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z" />
                <path fill="#FBBC05" d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z" />
                <path fill="#34A853" d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z" />
                <path fill="none" d="M0 0h48v48H0z" />
              </svg>
            </span>
            <span>{isSigningIn ? 'Signing in...' : 'Sign in with Google'}</span>
          </button>
        </div>
      ) : (
        <div className="space-y-4">
          <form onSubmit={handleSearchSubmit} className="flex flex-col sm:flex-row gap-2">
            <label htmlFor="drive-search-input" className="sr-only">
              Search Google Drive files
            </label>
            <div className="relative flex-1">
              <Search className="w-4 h-4 text-slate-400 absolute left-3 top-2.5 pointer-events-none" />
              <input
                id="drive-search-input"
                type="text"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="Search Drive by filename (e.g. dod_master, .db, .zip) or leave blank for all DB files"
                className="w-full pl-9 pr-3 py-2 text-xs border border-slate-300 rounded-md bg-white text-slate-900 font-mono focus:outline-none focus:ring-2 focus:ring-slate-900/20 focus:border-slate-900"
              />
            </div>
            <button
              type="submit"
              disabled={loadingFiles || !accessToken}
              className="inline-flex items-center justify-center gap-1.5 px-4 py-2 text-xs font-semibold text-white bg-slate-900 hover:bg-slate-800 rounded-md transition-colors disabled:opacity-50"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${loadingFiles ? 'animate-spin' : ''}`} />
              <span>{loadingFiles ? 'Searching...' : 'Search Drive'}</span>
            </button>
          </form>

          {listError && (
            <div className="p-3 rounded-md border border-red-200 bg-red-50 text-xs text-red-900 flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <AlertTriangle className="w-4 h-4 shrink-0" />
                <span>{listError}</span>
              </div>
              <button
                type="button"
                onClick={() => accessToken && void fetchDriveFiles(accessToken, searchQuery)}
                className="px-2.5 py-1 font-medium bg-white border border-red-300 rounded hover:bg-red-100 text-red-900"
              >
                Retry
              </button>
            </div>
          )}

          {importError && (
            <div className="p-3 rounded-md border border-red-200 bg-red-50 text-xs text-red-900 flex items-center gap-2">
              <AlertTriangle className="w-4 h-4 shrink-0" />
              <span>{importError}</span>
            </div>
          )}

          {loadingFiles ? (
            <div className="space-y-2">
              <div className="h-12 rounded-md bg-slate-100 animate-pulse" />
              <div className="h-12 rounded-md bg-slate-100 animate-pulse" />
            </div>
          ) : importableFiles.length === 0 ? (
            <div className="border border-dashed border-slate-300 rounded-md p-6 text-center space-y-1.5">
              <div className="text-xs font-semibold text-slate-800">
                No matching database or archive files found
              </div>
              <p className="text-xs text-slate-500">
                Try clearing the search box or searching for <code className="font-mono">.db</code> or <code className="font-mono">.zip</code>.
              </p>
            </div>
          ) : (
            <div className="border border-slate-200 rounded-md divide-y divide-slate-200">
              {importableFiles.map((file) => {
                const companions = findCompanionWalAndShm(file, files);
                const isArchive = file.kind === 'archive';
                return (
                  <div
                    key={file.id}
                    className="p-3.5 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 hover:bg-slate-50/70"
                  >
                    <div className="min-w-0 space-y-1">
                      <div className="flex flex-wrap items-center gap-2">
                        {isArchive ? (
                          <FileArchive className="w-4 h-4 text-slate-600 shrink-0" />
                        ) : (
                          <Database className="w-4 h-4 text-slate-700 shrink-0" />
                        )}
                        <span className="text-xs font-semibold font-mono text-slate-900 truncate">
                          {file.name}
                        </span>
                        <span className="text-[11px] font-mono text-slate-500">
                          {formatFileSize(file.sizeBytes)}
                        </span>
                        {companions.wal && (
                          <span className="text-[11px] font-mono text-emerald-700 bg-emerald-50 border border-emerald-200 px-1.5 py-0.5 rounded">
                            + -wal ({formatFileSize(companions.wal.sizeBytes)})
                          </span>
                        )}
                        {companions.shm && (
                          <span className="text-[11px] font-mono text-slate-700 bg-slate-100 border border-slate-200 px-1.5 py-0.5 rounded">
                            + -shm
                          </span>
                        )}
                      </div>
                      <div className="text-[11px] text-slate-500 font-mono truncate">
                        Modified: {file.modifiedTime ? new Date(file.modifiedTime).toLocaleString() : 'Unknown'}
                        {file.md5Checksum ? ` · MD5: ${file.md5Checksum.slice(0, 12)}…` : ''}
                      </div>
                    </div>

                    <button
                      type="button"
                      disabled={importing}
                      onClick={() => {
                        setImportError(null);
                        setPendingImportFile(file);
                      }}
                      className="inline-flex items-center justify-center gap-1.5 px-3 py-1.5 text-xs font-semibold text-white bg-slate-900 hover:bg-slate-800 rounded-md transition-colors shrink-0 disabled:opacity-50"
                    >
                      <HardDriveDownload className="w-3.5 h-3.5" />
                      <span>Copy &amp; Verify</span>
                    </button>
                  </div>
                );
              })}
            </div>
          )}

          {importResult?.ok && (
            <div
              data-testid="drive-import-success"
              className="border border-emerald-200 bg-emerald-50 rounded-md p-4 space-y-2 text-xs text-emerald-950"
            >
              <div className="flex items-center gap-2 font-semibold">
                <CheckCircle2 className="w-4 h-4 text-emerald-700 shrink-0" />
                <span>Database verified read-only and copied to {importResult.targetDbPath}</span>
              </div>
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2 font-mono text-[11px] text-emerald-900">
                <div>quick_check: {importResult.verification?.quick_check ?? 'ok'}</div>
                <div>integrity_check: {importResult.verification?.integrity_check ?? 'ok'}</div>
                <div>
                  schema tables: {importResult.verification?.matching_schema_table_count ?? 0}/
                  {importResult.verification?.expected_schema_table_count ?? 142}
                </div>
                <div>size: {formatFileSize(importResult.sizeBytes)}</div>
              </div>
              {importResult.verification?.readonly_summary?.character_state && (
                <div className="font-mono text-[11px] text-emerald-900">
                  Active Character:{' '}
                  {importResult.verification.readonly_summary.character_state.char_name ?? 'Unknown'} (Lv{' '}
                  {importResult.verification.readonly_summary.character_state.level ?? '?'}{' '}
                  {importResult.verification.readonly_summary.character_state.class_name ?? ''}) · Room #
                  {importResult.verification.readonly_summary.character_state.room_vnum ?? '?'}
                </div>
              )}
              <div className="font-mono text-[11px] text-emerald-800 break-all">
                SHA-256: {importResult.sha256}
                {importResult.walCopied ? ' · Companion -wal copied' : ''}
                {importResult.backupPath ? ` · Previous DB backed up to ${importResult.backupPath}` : ''}
              </div>
            </div>
          )}
        </div>
      )}

      {pendingImportFile && (
        <div
          role="dialog"
          aria-modal="true"
          aria-labelledby="confirm-drive-import-title"
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4"
        >
          <div className="bg-white border border-slate-200 rounded-lg max-w-md w-full p-6 space-y-4 shadow-xl">
            <div className="flex items-start gap-3">
              <ShieldCheck className="w-5 h-5 text-slate-900 shrink-0 mt-0.5" />
              <div className="space-y-1">
                <h3 id="confirm-drive-import-title" className="text-sm font-semibold text-slate-900">
                  {serverTargetExists
                    ? 'Back Up and Replace Existing Workspace Database?'
                    : 'Verify and Copy Database to Workspace?'}
                </h3>
                <p className="text-xs text-slate-600 leading-relaxed">
                  Selected Drive file: <code className="font-mono text-slate-900">{pendingImportFile.name}</code> ({formatFileSize(pendingImportFile.sizeBytes)}).
                  {pendingCompanions.wal ? ` Companion ${pendingCompanions.wal.name} will also be copied.` : ''}
                </p>
                <p className="text-xs text-slate-600 leading-relaxed">
                  Destination: <code className="font-mono text-slate-900">{targetDbPath}</code>. Squishums will verify <code className="font-mono">PRAGMA integrity_check</code> read-only before copying.
                  {serverTargetExists
                    ? ' Your existing database will be backed up to backups/ first.'
                    : ''}
                </p>
              </div>
            </div>

            <div className="flex items-center justify-end gap-2 pt-2">
              <button
                type="button"
                disabled={importing}
                onClick={() => setPendingImportFile(null)}
                className="px-3.5 py-2 text-xs font-medium text-slate-700 bg-slate-100 hover:bg-slate-200 rounded-md transition-colors disabled:opacity-50"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={importing}
                onClick={() => void handleConfirmImport()}
                className="px-4 py-2 text-xs font-semibold text-white bg-slate-900 hover:bg-slate-800 rounded-md transition-colors disabled:opacity-50"
              >
                {importing ? 'Verifying & Copying...' : 'Confirm & Copy'}
              </button>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
