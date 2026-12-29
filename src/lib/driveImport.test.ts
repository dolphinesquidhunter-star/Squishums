import assert from 'node:assert/strict';
import test from 'node:test';
import {
  classifyDriveCandidateKind,
  findCompanionWalAndShm,
  formatFileSize,
  isDriveAuthErrorStatus,
  isImportablePrimaryCandidate,
  type DriveFileCandidate,
} from './driveImport';

test('classifyDriveCandidateKind and isImportablePrimaryCandidate identify DB, WAL, SHM, and zip files', () => {
  assert.equal(classifyDriveCandidateKind('dod_master.db'), 'sqlite');
  assert.equal(classifyDriveCandidateKind('backup.sqlite3'), 'sqlite');
  assert.equal(classifyDriveCandidateKind('dod_master.db-wal'), 'wal');
  assert.equal(classifyDriveCandidateKind('dod_master.db-shm'), 'shm');
  assert.equal(classifyDriveCandidateKind('dod_master_db.zip'), 'archive');
  assert.equal(classifyDriveCandidateKind('notes.txt'), 'other');

  assert.equal(isImportablePrimaryCandidate({ name: 'dod_master.db', kind: 'sqlite' }), true);
  assert.equal(isImportablePrimaryCandidate({ name: 'dod_master.zip', kind: 'archive' }), true);
  assert.equal(isImportablePrimaryCandidate({ name: 'dod_master.db-wal', kind: 'wal' }), false);
  assert.equal(isImportablePrimaryCandidate({ name: 'notes.txt', kind: 'other' }), false);
});

test('findCompanionWalAndShm matches WAL and SHM in the same Drive folder only', () => {
  const primary: DriveFileCandidate = {
    id: 'file_db_1',
    name: 'dod_master.db',
    mimeType: 'application/octet-stream',
    sizeBytes: 20_000_000,
    modifiedTime: '2026-12-28T00:00:00Z',
    parents: ['folder_dod'],
    md5Checksum: null,
    kind: 'sqlite',
  };
  const wrongFolderWal: DriveFileCandidate = {
    id: 'file_wal_other',
    name: 'dod_master.db-wal',
    mimeType: 'application/octet-stream',
    sizeBytes: 123,
    modifiedTime: '2026-12-28T00:00:00Z',
    parents: ['folder_old'],
    md5Checksum: null,
    kind: 'wal',
  };
  const rightFolderWal: DriveFileCandidate = {
    id: 'file_wal_match',
    name: 'dod_master.db-wal',
    mimeType: 'application/octet-stream',
    sizeBytes: 8_668_512,
    modifiedTime: '2026-12-28T00:00:00Z',
    parents: ['folder_dod'],
    md5Checksum: null,
    kind: 'wal',
  };
  const rightFolderShm: DriveFileCandidate = {
    id: 'file_shm_match',
    name: 'dod_master.db-shm',
    mimeType: 'application/octet-stream',
    sizeBytes: 32_768,
    modifiedTime: '2026-12-28T00:00:00Z',
    parents: ['folder_dod'],
    md5Checksum: null,
    kind: 'shm',
  };

  const found = findCompanionWalAndShm(primary, [primary, wrongFolderWal, rightFolderWal, rightFolderShm]);
  assert.equal(found.wal?.id, 'file_wal_match');
  assert.equal(found.shm?.id, 'file_shm_match');
});

test('formatFileSize and auth helper format edge cases safely', () => {
  assert.equal(formatFileSize(null), 'Unknown size');
  assert.equal(formatFileSize(512), '512 B');
  assert.equal(formatFileSize(2048), '2.0 KB');
  assert.equal(formatFileSize(20 * 1024 * 1024), '20.00 MB');
  assert.equal(isDriveAuthErrorStatus(401), true);
  assert.equal(isDriveAuthErrorStatus(400), false);
});
