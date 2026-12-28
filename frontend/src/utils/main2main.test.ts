import { describe, expect, it } from 'vitest'
import type { UpgradeRecord, UpgradeTrack } from '../services/main2main'
import { commitLag, compareUrl, elapsed, historySummary, matchUpgrade, refUrl } from './main2main'

const record: UpgradeRecord = {
  kind: 'commit', is_rollback: false, merge_sha: 'd'.repeat(40), pr_number: 28862, author: 'submitter-dev',
  from_ref: 'a2bf3a188a584643c9e5ef558afa33badbae3959',
  to_ref: '15ed2a49b51113cbb94e5f10b1c2ad35ef31a034',
  from_time: '2026-12-26T16:20:11Z', to_time: '2026-12-27T15:38:06Z', merged_at: '2026-12-28T03:33:03Z',
}

const track: UpgradeTrack = {
  ref: record.to_ref, time: record.to_time, merge_sha: record.merge_sha,
  latest_ref: '8cd4b9d1f3ca63b9f33278d9d1c36b20ec389d2e', latest_time: '2026-12-28T14:51:42+08:00',
  behind: 23, checked_at: '2026-12-28T06:54:38Z',
}

describe('Main2Main 升级', () => {
  it('links to full upstream refs and the correct compare direction', () => {
    const root = 'https://github.com/vllm-project/vllm'
    expect(refUrl('commit', record.to_ref, record.to_time)).toBe(`${root}/commit/${record.to_ref}`)
    expect(refUrl('tag', 'v0.36.0', record.to_time)).toBe(`${root}/releases/tag/v0.36.0`)
    expect(refUrl('tag', 'v0.36.0rc1', null)).toBe(`${root}/tree/v0.36.0rc1`)
    expect(compareUrl(record.from_ref, record.to_ref))
      .toBe(`${root}/compare/${record.from_ref}...${record.to_ref}`)
  })

  it('uses the target timestamp and never fabricates a duration', () => {
    expect(elapsed(record)).toBe('11 小时 55 分')
    expect(elapsed({ ...record, to_time: null })).toBe('—')
    expect(elapsed({ ...record, merged_at: record.from_time! })).toBe('提前合入')
    expect(elapsed({ ...record, merged_at: '2026-12-27T13:55:35Z', to_time: '2026-12-25T10:21:27Z' }))
      .toBe('2 天 3 小时 34 分')
  })

  it('measures lag between the two upstream commits, independently of merge and check times', () => {
    expect(commitLag(track)).toBe('15 小时 14 分')
    expect(commitLag({ ...track, latest_time: '2026-12-27T15:38:31Z' })).toBe('< 1 分钟')
    expect(commitLag({ ...track, latest_time: '2026-12-30T16:38:06Z' })).toBe('3 天 1 小时')
  })

  it('does not report a false time lag for synced, divergent, missing or reversed data', () => {
    expect(commitLag({ ...track, behind: 0 })).toBeNull()
    expect(commitLag({ ...track, behind: null })).toBeNull()
    expect(commitLag({ ...track, time: null })).toBeNull()
    expect(commitLag({ ...track, latest_time: 'invalid' })).toBeNull()
    expect(commitLag({ ...track, latest_time: record.from_time! })).toBeNull()
  })

  it('keeps a rollback searchable but excludes it from upgrade counts and durations', () => {
    const rollback: UpgradeRecord = {
      ...record, kind: 'tag', is_rollback: true, pr_number: 16949, from_ref: 'v0.29.0', to_ref: 'v0.28.0',
      to_time: '2026-08-26T09:46:30Z', merged_at: '2026-09-20T04:54:16Z',
    }
    const upgrade = { ...rollback, is_rollback: false, pr_number: 17004, from_ref: 'v0.28.0', to_ref: 'v0.29.0' }
    const rows = [upgrade, rollback]
    expect(elapsed(rollback)).toBe('—')
    expect(historySummary(rows)).toBe('1 次升级 · 1 次回退')
    expect(historySummary(rows.filter(row => matchUpgrade(row, '#16949', [])))).toBe('0 次升级 · 1 次回退')
    expect(historySummary([upgrade])).toBe('1 次升级')
  })

  it('filters by PR, author or either ref and includes the entire Beijing date', () => {
    const row = { ...record, merged_at: '2026-12-27T16:00:00Z' }
    for (const query of ['#28862', 'submitter', 'a2BF', '15ed']) {
      expect(matchUpgrade(row, query, ['2026-12-28', '2026-12-28'])).toBe(true)
    }
    expect(matchUpgrade(row, '', ['2026-12-27', '2026-12-27'])).toBe(false)
    expect(matchUpgrade(row, 'unknown', [])).toBe(false)
  })
})
