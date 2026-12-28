import { useState } from 'react'

import { confirmRewrite, previewRewrite, type RewritePreview } from '../clients/exports'
import { controlTask } from '../clients/tasks'
import type { Task } from '../types'
import { ConfirmDialog, ErrorBlock, Pagination } from '../ui'

const pageSize = 25

export function RewritePreviewPanel({ task, onChanged, onConfirmed }: {
  task: Task
  onChanged: () => Promise<void>
  onConfirmed: (task: Task) => void
}) {
  const [snapshot, setSnapshot] = useState<{ version: number; preview: RewritePreview } | null>(null)
  const [offset, setOffset] = useState(0)
  const [busy, setBusy] = useState(false)
  const [confirmOpen, setConfirmOpen] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // Confirmation itself advances the task version. Keep the pending dialog
  // mounted until release resolves, but never reuse a stale idle preview.
  const preview = snapshot && (busy || snapshot.version === task.row_version) ? snapshot.preview : null

  const load = async () => {
    setBusy(true)
    setError(null)
    setOffset(0)
    setSnapshot(null)
    setConfirmOpen(false)
    try {
      setSnapshot({ version: task.row_version, preview: await previewRewrite(task.id) })
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '无法生成复写清单')
    } finally {
      setBusy(false)
    }
  }

  const release = async () => {
    if (!preview || busy) return
    setBusy(true)
    setError(null)
    try {
      const confirmed = await confirmRewrite(task.id, task.row_version, preview.preview_digest)
      onConfirmed(confirmed)
      await controlTask(task.id, 'review-gate/release', confirmed.row_version, {
        expected_gate: 'evidence_review',
      })
    } catch (reason) {
      const detail = reason instanceof Error ? reason.message : '复写未能放行'
      setError(`${detail}。请重新预览并确认清单。`)
    } finally {
      setConfirmOpen(false)
      setSnapshot(null)
      setBusy(false)
      await onChanged()
    }
  }

  return (
    <section className="panel table-panel">
      <header className="panel-header">
        <div>
          <h2>复写源目录</h2>
          <span>筛除的文件会移出源目录，原件保存在同级备份目录中。</span>
        </div>
        <button className="button secondary" disabled={busy} onClick={() => void load()} type="button">
          {busy ? '正在校验' : '预览复写清单'}
        </button>
      </header>
      {error ? <ErrorBlock message={error} /> : null}
      {preview ? (
        <section className="export-preview">
          <header>
            <strong>保留 {preview.curated_sample_count.toLocaleString()} 张图片</strong>
            <span>将移走 {preview.rewrite_file_count.toLocaleString()} 个文件</span>
          </header>
          <div className="export-preview-folders">
            {preview.relative_paths.slice(offset, offset + pageSize).map((path) => (
              <div className="export-preview-folder" key={path}><strong>{path}</strong></div>
            ))}
          </div>
          <div className="repeat-export-actions">
            <Pagination offset={offset} limit={pageSize} total={preview.relative_paths.length} onChange={setOffset} />
            <button className="button danger" disabled={busy} onClick={() => setConfirmOpen(true)} type="button">
              确认复写清单
            </button>
          </div>
          <ConfirmDialog
            open={confirmOpen}
            busy={busy}
            danger
            title="确定要修改源目录吗？"
            detail={`将从 ${task.source_root} 移走清单中的 ${preview.rewrite_file_count.toLocaleString()} 个文件，并保存原件备份。`}
            confirmLabel="备份并执行复写"
            onCancel={() => { if (!busy) setConfirmOpen(false) }}
            onConfirm={() => void release()}
          />
        </section>
      ) : null}
    </section>
  )
}
