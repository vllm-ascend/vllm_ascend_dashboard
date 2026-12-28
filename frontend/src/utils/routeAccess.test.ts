import { describe, expect, it } from 'vitest'
import { getNavigation } from '../components/navigation'
import { flattenNavigationCommands } from '../components/commandShortcuts'
import menu from '../permissions.json'
import communityPages from '../communityPages.json'
import { canVisit, communityPageFor, firstAllowedPage, permissionCheck } from './routeAccess'

describe('workspace authorization', () => {
  it('keeps each community grant scoped to its menu, giving complete access precedence', () => {
    for (const [path, page] of Object.entries(communityPages)) {
      const can = permissionCheck([page.permission])
      expect(flattenNavigationCommands(getNavigation(can)).map(entry => entry.path)).toEqual([path])
      expect(firstAllowedPage(can)).toBe(path)
      expect(communityPageFor(path, can)).toEqual(page)
      expect(communityPageFor(path, permissionCheck([page.permission, menu[path as keyof typeof menu]]))).toBeUndefined()
    }
  })
  it('matches the production catalog exactly and grants one leaf at a time', () => {
    const entries = flattenNavigationCommands(getNavigation(() => true))
    expect(entries.filter(entry => entry.path !== '/logs').map(entry => entry.path)).toEqual(Object.keys(menu))
    for (const [path, code] of Object.entries(menu)) {
      const can = permissionCheck([code])
      expect(flattenNavigationCommands(getNavigation(can)).map(entry => entry.path)).toEqual([path])
      expect(firstAllowedPage(can)).toBe(path)
      expect(canVisit(path, can)).toBe(true)
      expect(canVisit(path, permissionCheck([]))).toBe(false)
    }
  })

  it('never substitutes role names, missing grants or path prefixes for explicit permissions', () => {
    for (const invalid of [undefined, [], 'home.read', { role: 'super_admin' }, ['super_admin', '*']]) {
      const can = permissionCheck(invalid)
      expect(firstAllowedPage(can)).toBeUndefined()
      expect(getNavigation(can)).toEqual([])
    }
    expect(canVisit('/admin/users/permissions', permissionCheck(['iam.user.read']))).toBe(false)
    expect(canVisit('/ci/config/rules/new/other', () => true)).toBe(false)
    expect(canVisit('/unregistered', () => true)).toBe(false)
    expect(canVisit('/logs', permissionCheck(['system.read']))).toBe(false)
    expect(canVisit('/logs', permissionCheck(['system.logs']))).toBe(import.meta.env.DEV)
  })

  it('finds only permitted group destinations, including sparse assignments', () => {
    const can = permissionCheck(['usage.read', 'actions.log.read', 'ci.failure.read'])
    expect(firstAllowedPage(can, '/admin')).toBe('/admin/users/stats')
    expect(firstAllowedPage(can, '/ci')).toBe('/ci/daily-failure')
    expect(firstAllowedPage(can, '/workflow-actions')).toBe('/workflow-actions/logs')
    expect(firstAllowedPage(can, '/daily-pipeline')).toBeUndefined()
    expect(firstAllowedPage(can, '/main2main')).toBeUndefined()
    expect(firstAllowedPage(permissionCheck(['main2main.read']), '/main2main')).toBe('/main2main/upgrades')
  })

  it.each([
    ['/github-activity/vllm', 'project'],
    ['/github-activity/ascend/commits/7f22', 'project'],
    ['/main2main/upgrades?type=commit', 'main2main'],
    ['/main2main/upgrades?type=tag', 'main2main'],
    ['/pr-pipeline/3', 'pr'],
    ['/ci/runs/42?view=summary#logs', 'ci.workflow'],
    ['/ci/jobs/123', 'ci.workflow'],
    ['/ci/jobs/name/case/', 'ci.workflow'],
    ['/image-build/collection/runs/2', 'image.build'],
    ['/daily-pipeline/issue-tracking/issues/12/progress', 'daily.issue'],
    ['/daily-pipeline/issue-tracking/cases/12/progress', 'daily.issue'],
    ['/daily-pipeline/collection/runs/31', 'daily.collection'],
    ['/release-management/runs/49', 'release'],
    ['/contributor-board/detail/a', 'contributor'],
    ['/upstream-test/version', 'upstream'],
    ['/upstream-test/ci', 'upstream'],
    ['/upstream-test/issues', 'upstream'],
    ['/upstream-test/landscape', 'upstream'],
    ['/upstream-test/feature-review', 'upstream'],
    ['/models/8', 'model'],
    ['/user-stats', 'usage'],
    ['/admin/smtp-config', 'notify'],
    ['/daily-pipeline/trigger', 'daily.config'],
    ['/daily-pipeline/processing-progress', 'daily.issue'],
  ])('checks the exact owner for %s', (path, key) => {
    expect(canVisit(path, permissionCheck([key + '.read']))).toBe(true)
    expect(canVisit(path, code => code !== key + '.read')).toBe(false)
  })

  it.each([
    ['/ci/config/rules/new', 'ci.config'],
    ['/ci/config/rules/12/edit', 'ci.config'],
    ['/workflow-actions/commands/new', 'actions.command'],
    ['/workflow-actions/commands/3/edit', 'actions.command'],
    ['/daily-pipeline/cases/new', 'daily.case'],
    ['/daily-pipeline/cases/3/edit', 'daily.case'],
  ])('requires both grants before mounting %s', (path, key) => {
    expect(canVisit(path, permissionCheck([key + '.read']))).toBe(false)
    expect(canVisit(path, permissionCheck([key + '.edit']))).toBe(false)
    expect(canVisit(path, permissionCheck([key + '.read', key + '.edit']))).toBe(true)
  })
})
