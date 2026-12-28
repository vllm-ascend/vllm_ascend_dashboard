import { describe, expect, it } from 'vitest'
import { permissionCheck } from '../utils/routeAccess'
import { appUrl } from '../utils/basePath'
import {
  filterNavigationItems,
  getDrawerItems,
  getFirstLeafPath,
  getMenuDestination,
  getNavigation,
  getPageContext,
  getSectionMenu,
  getSectionTarget,
  type NavItem,
} from './navigation'

describe('workspace navigation', () => {
  const all = () => true
  const partial = (code: string) => !['iam.user.read', 'system.read', 'contributor.read', 'contributor.summary'].includes(code)
  const standard = permissionCheck(['project.read', 'ci.workflow.read'])
  const current = { pathname: '/admin/system', search: '?panel=info', hash: '#sync' }

  it('keeps the latest click and the original URL when returning during a lazy navigation', () => {
    expect(getMenuDestination('/admin/system', current, appUrl('/admin/notifications')))
      .toBe('/admin/system?panel=info#sync')
  })

  it('does not push a second copy of the pending or active page', () => {
    expect(getMenuDestination('/admin/notifications', current, appUrl('/admin/notifications/'))).toBeUndefined()
    expect(getMenuDestination('/admin/system', current, appUrl('/admin/system'))).toBeUndefined()
  })

  it('uses the new menu target when another page is still loading', () => {
    expect(getMenuDestination('/admin/users', current, appUrl('/admin/notifications'))).toBe('/admin/users')
  })

  it('only restores destinations that still belong to the permission-filtered section', () => {
    const admin = getNavigation(partial).find(item => item.key === 'management')!
    expect(getSectionTarget(admin, partial, '/admin/system?panel=info')).toBe('/admin/users/permissions')
    expect(getSectionTarget(admin, partial, '/admin/notifications?tab=email')).toBe('/admin/notifications?tab=email')
    const delivery = getNavigation(standard).find(item => item.key === 'delivery')!
    expect(getSectionTarget(delivery, standard, '/ci/runs/42?mode=detail')).toBe('/ci/runs/42?mode=detail')
    expect(getSectionTarget(delivery, standard, '/contributor-board')).toBe('/project')
    expect(getSectionTarget(delivery, standard, '/ci/config/rules/new')).toBe('/project')
    expect(getSectionTarget(delivery, standard, '/ci/daily-failure')).toBe('/project')
    expect(getSectionTarget(delivery, standard, '/ci/not-defined')).toBe('/project')
  })

  it('uses the same permission-filtered entries in the sidebar and the drawer', () => {
    for (const can of [standard, partial, all]) {
      const items = getNavigation(can)
      const drawer = getDrawerItems(items)
      expect(drawer.map(item => item?.key)).toEqual(items.map(item => item.key))
      expect(items.some(item => item.key === 'management')).toBe(can !== standard)
      expect(items.some(item => item.children?.some(child => child.key === '/contributor-board')))
        .toBe(can === all)
    }
  })

  it('places Main2Main immediately after Workflow under delivery for authorized readers', () => {
    const items = getNavigation(all)
    const menu = getSectionMenu(items, 'delivery')
    const workflow = menu.findIndex(item => item.name === 'Workflow')
    expect(menu.slice(workflow, workflow + 3).map(item => item.key)).toEqual(['images', '/main2main', '/daily-pipeline'])
    expect(getFirstLeafPath(menu[workflow + 1])).toBe('/main2main/upgrades')
    expect(getPageContext(items, '/main2main/upgrades')).toMatchObject({
      key: '/main2main/upgrades',
      sectionKey: 'delivery',
      parents: ['/main2main'],
      titles: ['研发交付', 'main2main 专项', 'Main2Main 升级'],
      isDetail: false,
    })
    expect(getSectionMenu(getNavigation(standard), 'delivery').map(item => item.key)).not.toContain('/main2main')
  })

  it('drops empty groups and denies unregistered menu items even to privileged accounts', () => {
    const sample: NavItem[] = [
      {
        key: 'settings',
        name: '配置',
        children: [
          { path: '/admin/system', name: '系统配置' },
          { path: '/unregistered', name: '未登记' },
        ],
      },
      { path: '/project', name: '项目动态' },
    ]
    expect(filterNavigationItems(sample, standard).map(item => item.key)).toEqual(['/project'])
    expect(filterNavigationItems(sample, all)[0].children?.map(item => item.key)).toEqual(['/admin/system'])
    expect(getNavigation(permissionCheck([]))).toEqual([])
  })

  it.each([
    ['/', '/', '/', [], '运营总览', false],
    ['/ci/config/rules/3/edit', '/ci/config', 'delivery', ['/ci'], '配置', false],
    ['/ci/runs/51689768091', '/ci/workflow-status', 'delivery', ['/ci'], 'Workflow 运行详情', true],
    ['/ci/jobs/98765432', '/ci/workflow-status', 'delivery', ['/ci'], 'Job 详情', true],
    ['/ci/jobs/Nightly-A3/test-qwen', '/ci/workflow-status', 'delivery', ['/ci'], 'Job 详情', true],
    ['/github-activity/vllm-ascend', '/project', 'delivery', [], '项目动态', true],
    ['/runners', '/runners', 'delivery', [], 'Runner 管理', false],
    ['/image-build-monitor', '/image-build-monitor', 'delivery', ['images'], '定时监控', false],
    ['/models', '/models', 'quality', [], '模型验证', false],
    ['/resources', '/resources', 'operations', [], '算力资源', false],
    ['/admin/users', '/admin/users', 'management', ['admin-iam'], '用户管理', false],
    ['/admin/users/permissions', '/admin/users/permissions', 'management', ['admin-iam'], '权限中心', false],
    ['/admin/users/stats', '/admin/users/stats', 'management', ['admin-iam'], '使用统计', false],
    ['/admin/project-board-config', '/admin/project-board-config', 'management', ['admin-boards'], '项目看板配置', false],
    ['/admin/ci-board-config', '/admin/ci-board-config', 'management', ['admin-boards'], 'CI 看板配置', false],
    ['/admin/model-board-config', '/admin/model-board-config', 'management', ['admin-boards'], '模型看板配置', false],
    ['/admin/resource-dashboard-config', '/admin/resource-dashboard-config', 'management', ['admin-boards'], '资源看板配置', false],
    ['/admin/system', '/admin/system', 'management', [], '系统配置', false],
    ['/admin/notifications', '/admin/notifications', 'management', [], '通知服务', false],
    ['/admin/daily-report', '/admin/daily-report', 'management', [], '运行日报推送', false],
    ['/admin/github-operations', '/admin/github-operations', 'management', [], 'GitHub 操作记录', false],
    ['/daily-pipeline/processing-progress', '/daily-pipeline/issue-tracking', 'delivery', ['/daily-pipeline'], '处理进展', true],
    ['/workflow-actions/commands/new', '/workflow-actions/commands', 'delivery', ['/workflow-actions'], '命令触发', false],
  ] as const)(
    'resolves %s to its owning menu, top section, and detail breadcrumb flag',
    (path, key, sectionKey, parents, title, isDetail) => {
      const page = getPageContext(getNavigation(all), path)
      expect(page).toMatchObject({ key, sectionKey, parents, isDetail })
      expect(page.titles[page.titles.length - 1]).toBe(title)
    },
  )

  it('splits top sections cleanly and resolves management landing paths by permission', () => {
    const superItems = getNavigation(all)
    expect(getSectionMenu(superItems, '/')).toEqual([])
    expect(getSectionMenu(superItems, 'quality').map(item => item.key)).toEqual([
      '/test-board', '/models', '/upstream-test', '/issue-board', '/code-metrics',
    ])
    expect(getSectionMenu(superItems, 'management').map(item => item.key)).toEqual([
      'admin-iam',
      'admin-boards',
      '/admin/system',
      '/admin/notifications',
      '/admin/daily-report',
      '/admin/github-operations',
    ])
    expect(superItems.map(item => [item.key, getFirstLeafPath(item)])).toEqual([
      ['/', '/'],
      ['delivery', '/project'],
      ['quality', '/test-board'],
      ['operations', '/resources'],
      ['management', '/admin/users'],
    ])

    const adminItems = getNavigation(partial)
    const adminManagementMenu = getSectionMenu(adminItems, 'management')
    expect(adminManagementMenu.map(item => item.key)).toEqual([
      'admin-iam',
      'admin-boards',
      '/admin/notifications',
      '/admin/daily-report',
      '/admin/github-operations',
    ])
    const adminIam = adminManagementMenu.find(item => item.key === 'admin-iam')
    expect(adminIam?.children?.map(item => item.key)).toEqual([
      '/admin/users/permissions',
      '/admin/users/stats',
    ])
    const managementSection = adminItems.find(item => item.key === 'management')!
    expect(getFirstLeafPath(managementSection)).toBe('/admin/users/permissions')
  })
})
