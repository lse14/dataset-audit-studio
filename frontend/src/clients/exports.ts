import { jsonBody, request } from '../transport/http'
import type { Task } from '../types'

export type RewritePreview = {
  preview_digest: string
  config_revision: number
  config_hash: string
  curated_sample_count: number
  rewrite_file_count: number
  relative_paths: string[]
}

export function previewRewrite(taskId: string): Promise<RewritePreview> {
  return request<RewritePreview>(`/api/tasks/${taskId}/rewrite-preview`, { method: 'POST' })
}

export function confirmRewrite(taskId: string, version: number, digest: string): Promise<Task> {
  return request<Task>(`/api/tasks/${taskId}/rewrite-preview/confirm`, {
    method: 'POST',
    ...jsonBody({ expected_version: version, preview_digest: digest }),
  })
}

export type RewriteBackupRestoreResult = {
  restored_files: number
}

export function restoreRewriteBackup(
  taskId: string,
  expectedVersion: number,
): Promise<RewriteBackupRestoreResult> {
  return request<RewriteBackupRestoreResult>(
    `/api/tasks/${taskId}/rewrite-backup/restore`,
    {
      method: 'POST',
      ...jsonBody({ expected_version: expectedVersion }),
    },
  )
}
