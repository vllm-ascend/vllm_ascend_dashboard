import type { UpgradeKind, UpgradeRecord, UpgradeTrack } from '../services/main2main'
import { formatTimezone } from './timezone'

const upstream = 'https://github.com/vllm-project/vllm'

export const refUrl = (kind: UpgradeKind, value: string, time: string | null) => {
  const path = kind === 'commit' ? 'commit' : time ? 'releases/tag' : 'tree'
  return `${upstream}/${path}/${encodeURIComponent(value)}`
}

export const compareUrl = (from: string, to: string) =>
  `${upstream}/compare/${encodeURIComponent(from)}...${encodeURIComponent(to)}`

function formatDuration(diff: number) {
  if (diff < 60000) return '< 1 分钟'
  const minutes = Math.round(diff / 60000)
  const days = Math.floor(minutes / 1440)
  const hours = Math.floor(minutes / 60) % 24
  return [days && `${days} 天`, hours && `${hours} 小时`, minutes % 60 && `${minutes % 60} 分`]
    .filter(Boolean).join(' ')
}

export function elapsed(row: UpgradeRecord) {
  if (row.is_rollback || !row.to_time) return '—'
  const diff = Date.parse(row.merged_at) - Date.parse(row.to_time)
  if (!Number.isFinite(diff)) return '—'
  return diff < 0 ? '提前合入' : formatDuration(diff)
}

export function commitLag(track: UpgradeTrack) {
  if (track.behind == null || track.behind <= 0 || !track.time) return null
  const diff = Date.parse(track.latest_time) - Date.parse(track.time)
  return Number.isFinite(diff) && diff >= 0 ? formatDuration(diff) : null
}

export function historySummary(rows: UpgradeRecord[]) {
  const rollbacks = rows.filter(row => row.is_rollback).length
  const upgrades = rows.length - rollbacks
  return rollbacks ? `${upgrades} 次升级 · ${rollbacks} 次回退` : `${upgrades} 次升级`
}

export function matchUpgrade(row: UpgradeRecord, query: string, dates: string[]) {
  const term = query.trim().replace(/^#/, '').toLowerCase()
  if (term && ![String(row.pr_number), row.from_ref, row.to_ref, row.author]
    .some(value => value.toLowerCase().includes(term))) return false
  if (!dates.length) return true
  const date = formatTimezone(row.merged_at, 'YYYY-MM-DD')
  return date >= dates[0] && date <= dates[1]
}
