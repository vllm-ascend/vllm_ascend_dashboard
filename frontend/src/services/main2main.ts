import api from './api'

export type UpgradeKind = 'commit' | 'tag'

export interface UpgradeTrack {
  ref: string
  time: string | null
  merge_sha: string
  latest_ref: string
  latest_time: string
  behind: number | null
  checked_at: string
}

export interface UpgradeRecord {
  kind: UpgradeKind
  is_rollback: boolean
  merge_sha: string
  pr_number: number
  author: string
  from_ref: string
  from_time: string | null
  to_ref: string
  to_time: string | null
  merged_at: string
}

export interface UpgradeReport {
  synced_at: string | null
  reconciled_at: string | null
  sync_failed: boolean
  tracks: Partial<Record<UpgradeKind, UpgradeTrack>>
  history: UpgradeRecord[]
}

export async function getUpgrades() {
  const response = await api.get<UpgradeReport>('/project-dashboard/main2main/upgrades')
  return response.data
}
