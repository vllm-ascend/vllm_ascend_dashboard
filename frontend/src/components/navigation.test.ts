import { describe, expect, it } from 'vitest'
import { canVisit, firstAllowedPage, permissionCheck } from '../utils/routeAccess'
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
    for (const path of ['/ci/runs/42?mode=detail', '/ci/jobs/98765432', '/ci/jobs/Nightly-A3/test-qwen']) {
      expect(getSectionTarget(delivery, standard, path)).toBe('/ci/workflow-status')
    }
    expect(getSectionTarget(delivery, standard, '/contributor-board')).toBe('/ci/workflow-status')
    expect(getSectionTarget(delivery, standard, '/ci/config/rules/new')).toBe('/ci/workflow-status')
    expect(getSectionTarget(delivery, standard, '/ci/daily-failure')).toBe('/ci/workflow-status')
    expect(getSectionTarget(delivery, standard, '/ci/not-defined')).toBe('/ci/workflow-status')
  })

  it('uses the same permission-filtered entries in the sidebar and the drawer', () => {
    for (const can of [standard, partial, all]) {
      const items = getNavigation(can)
      const drawer = getDrawerItems(items)
      expect(drawer.map(item => item?.key)).toEqual(items.map(item => item.key))
      expect(items.some(item => item.key === 'management')).toBe(can !== standard)
      expect(items.some(item => item.children?.some(child => child.key === 'contributor-board')))
        .toBe(can === all)
    }
  })

  it('keeps the three active board settings and drops retired CI links and saved destinations', () => {
    const menu = getSectionMenu(getNavigation(all), 'management')
    expect(menu.find(item => item.key === 'admin-boards')?.children?.map(child => child.key)).toEqual([
      '/admin/project-board-config', '/admin/model-board-config', '/admin/resource-dashboard-config',
    ])
    const retired = '/admin/ci-board-config'
    expect(canVisit(retired, all)).toBe(false)
    const legacy = permissionCheck(['config.ci.read', 'config.ci.workflow_edit', 'config.ci.edit'])
    expect(firstAllowedPage(legacy, '/admin')).toBeUndefined()
    expect(getNavigation(legacy).some(item => item.key === 'management')).toBe(false)
    const can = permissionCheck(['config.model.read', 'config.ci.read'])
    const admin = getNavigation(can).find(item => item.key === 'management')!
    expect(getSectionTarget(admin, can, retired)).toBe('/admin/model-board-config')
    expect(canVisit('/ci/config', permissionCheck(['ci.config.read']))).toBe(true)
  })

  it('keeps the PR overview as the landing page and highlights the source of a detail link', () => {
    const items = getNavigation(permissionCheck(['pr.read']))
    const [group] = getSectionMenu(items, 'delivery')
    expect(group.key).toBe('pr-pipeline')
    expect(group.children?.map(child => child.name)).toEqual([
      '流水线概览', '待办看板', 'PR 列表', '效能分析',
    ])
    expect(getFirstLeafPath(group)).toBe('/pr-pipeline')
    expect(getPageContext(items, '/pr-pipeline/metrics')).toMatchObject({
      key: '/pr-pipeline/metrics', parents: ['pr-pipeline'], isDetail: false,
      titles: ['研发交付', 'PR 流水线', '效能分析'],
    })
    expect(getPageContext(items, '/pr-pipeline/42')).toMatchObject({
      key: '/pr-pipeline/list', parents: ['pr-pipeline'], isDetail: true,
      titles: ['研发交付', 'PR 流水线', 'PR 详情'],
    })
    expect(getPageContext(items, '/pr-pipeline/42', 'kanban').key).toBe('/pr-pipeline/kanban')
    expect(getPageContext(items, '/pr-pipeline/42', 'metrics').key).toBe('/pr-pipeline/metrics')
    expect(getPageContext(items, '/pr-pipeline/42', 'overview').key).toBe('/pr-pipeline')
  })

  it('keeps contributor analytics beside PR delivery and preserves only the selected repo between views', () => {
    const items = getNavigation(permissionCheck(['pr.read', 'contributor.read']))
    const delivery = getSectionMenu(items, 'delivery')
    expect(delivery.map(group => group.name)).toEqual(['PR 流水线', '贡献者分析'])
    expect(delivery[1].children?.map(entry => entry.name)).toEqual([
      '贡献分布', '贡献排行', '综合报告', '数据同步', '分析设置',
    ])
    expect(getPageContext(items, '/contributor-board/detail/demo', 'ranking')).toMatchObject({
      key: '/contributor-board/ranking', parents: ['contributor-board'], isDetail: true,
    })
    const current = { pathname: '/contributor-board/ranking', search: '?repo=demo%2Ftest&page=3', hash: '' }
    expect(getMenuDestination('/contributor-board/reports', current, appUrl(current.pathname)))
      .toBe('/contributor-board/reports?repo=demo%2Ftest')
    expect(getMenuDestination('/pr-pipeline', current, appUrl(current.pathname))).toBe('/pr-pipeline')
  })

  it('places Main2Main immediately after Runner management under delivery for authorized readers', () => {
    const items = getNavigation(all)
    const menu = getSectionMenu(items, 'delivery')
    const runners = menu.findIndex(item => item.name === 'Runner 管理')
    expect(menu.slice(runners, runners + 3).map(item => item.key)).toEqual(['/runners', '/main2main', '/release-management'])
    expect(getFirstLeafPath(menu[runners + 1])).toBe('/main2main/upgrades')
    expect(menu[runners + 1].children?.map(item => item.key)).toEqual(['/main2main/upgrades', '/main2main/bugfix'])
    expect(getPageContext(items, '/main2main/bugfix')).toMatchObject({
      sectionKey: 'delivery',
      parents: ['/main2main'],
      titles: ['研发交付', 'main2main 专项', 'Bugfix 适配'],
    })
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
      { path: '/pr-pipeline', name: 'PR 流水线' },
    ]
    expect(filterNavigationItems(sample, standard)).toEqual([])
    expect(filterNavigationItems(sample, permissionCheck(['pr.read'])).map(item => item.key)).toEqual(['/pr-pipeline'])
    expect(filterNavigationItems(sample, all)[0].children?.map(item => item.key)).toEqual(['/admin/system'])
    expect(getNavigation(permissionCheck([]))).toEqual([])
  })

  it.each([
    ['/', '/', '/', [], '运营总览', false],
    ['/ci/config/rules/3/edit', '/ci/config', 'delivery', ['/ci'], '配置', false],
    ['/github-activity/vllm-ascend', '/', '/', [], '项目动态', true],
    ['/runners', '/runners', 'delivery', [], 'Runner 管理', false],
    ['/image-build-monitor', '/image-build-monitor', 'delivery', ['images'], '定时监控', false],
    ['/image-build-overview', '/image-build-overview', 'delivery', ['images'], '日构建镜像', false],
    ['/image-transfer', '/image-transfer', 'delivery', ['images'], '镜像传递', false],
    ['/models', '/models', 'quality', [], '模型验证', false],
    ['/resources', '/resources', 'operations', [], '算力资源', false],
    ['/admin/users', '/admin/users', 'management', ['admin-iam'], '用户管理', false],
    ['/admin/users/permissions', '/admin/users/permissions', 'management', ['admin-iam'], '权限中心', false],
    ['/admin/users/stats', '/admin/users/stats', 'management', ['admin-iam'], '使用统计', false],
    ['/admin/project-board-config', '/admin/project-board-config', 'management', ['admin-boards'], '项目看板配置', false],
    ['/admin/model-board-config', '/admin/model-board-config', 'management', ['admin-boards'], '模型看板配置', false],
    ['/admin/resource-dashboard-config', '/admin/resource-dashboard-config', 'management', ['admin-boards'], '资源看板配置', false],
    ['/admin/system', '/admin/system', 'management', [], '系统配置', false],
    ['/admin/notifications', '/admin/notifications', 'management', [], '通知服务', false],
    ['/admin/daily-report', '/admin/daily-report', 'management', [], '运行日报推送', false],
    ['/admin/github-operations', '/admin/github-operations', 'management', [], 'GitHub 操作记录', false],
    ['/admin/feedback', '/admin/feedback', 'management', [], '意见反馈', false],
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
      '/admin/feedback',
    ])
    expect(superItems.map(item => [item.key, getFirstLeafPath(item)])).toEqual([
      ['/', '/'],
      ['delivery', '/pr-pipeline'],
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
      '/admin/feedback',
    ])
    const adminIam = adminManagementMenu.find(item => item.key === 'admin-iam')
    expect(adminIam?.children?.map(item => item.key)).toEqual([
      '/admin/users/permissions',
      '/admin/users/stats',
    ])
    const managementSection = adminItems.find(item => item.key === 'management')!
    expect(getFirstLeafPath(managementSection)).toBe('/admin/users/permissions')
  })

  it('resolves /account/settings cleanly without highlighting a top section or rendering a sider', () => {
    const items = getNavigation(all)
    expect(getPageContext(items, '/account/settings')).toEqual({
      key: '/account/settings',
      sectionKey: 'account',
      sectionName: '个人设置',
      parents: [],
      titles: ['个人设置'],
      isDetail: false,
    })
    expect(getSectionMenu(items, 'account')).toEqual([])
  })
})
