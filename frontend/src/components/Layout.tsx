import { useQuery, useQueryClient } from '@tanstack/react-query'
import { memo, startTransition, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useOptimistic, useRef, useState } from 'react'
import { Outlet, useLocation, useNavigate, useNavigationType } from 'react-router-dom'
import {
  App as AntdApp,
  Avatar,
  Breadcrumb,
  Button,
  ConfigProvider,
  Drawer,
  Dropdown,
  Menu,
  Space,
  Tooltip,
} from 'antd'
import {
  AlertOutlined,
  DownOutlined,
  GithubOutlined,
  LockOutlined,
  LogoutOutlined,
  MenuFoldOutlined,
  MenuOutlined,
  MenuUnfoldOutlined,
  RightOutlined,
  SearchOutlined,
} from '@ant-design/icons'
import { ProLayout } from '@ant-design/pro-components'
import { LoadingState } from './LoadingFeedback'
import {
  getDrawerItems,
  getFirstLeafPath,
  getMenuDestination,
  getNavigation,
  getPageContext,
  getSectionMenu,
  getSectionTarget,
  type NavItem,
} from './navigation'
import type { MenuProps } from 'antd'
import {
  authorizeGitHubBind,
  getGitHubOAuthStatus,
  logout,
  unbindGitHubAccount,
} from '../services/auth'
import { responseErrorText } from '../utils/requestError'
import { useCurrentUser } from '../hooks/useCurrentUser'
import { preloadRoute } from '../utils/routePreload'
import { appUrl } from '../utils/basePath'
import BrandMark from './BrandMark'
import ChangePasswordModal from './ChangePasswordModal'
import AppearanceSettings from './AppearanceSettings'
import CommandPalette from './CommandPalette'
import ErrorBoundary from './ErrorBoundary'
import {
  flattenNavigationCommands,
  isApplePlatform,
  normalizeCommandPath,
  openAppearanceSettings,
  openCommandPalette,
  recordRecentPath,
} from './commandShortcuts'
import { useAppearance, workspaceTheme } from './appearance'
import './Layout.css'

const submenuChevron = <RightOutlined className="app-submenu-chevron" aria-hidden />
const HEADER_HEIGHT = 60
const layoutToken = {
  bgLayout: 'transparent',
  header: { heightLayoutHeader: HEADER_HEIGHT, colorBgHeader: 'transparent' },
  sider: { colorMenuBackground: 'transparent', paddingInlineLayoutMenu: 0, paddingBlockLayoutMenu: 0 },
}
const CONTENT_STYLE = { padding: 0 }
const MENU_CONFIG = { type: 'sub' as const, locale: false as const }
const HEADER_TOOLTIP_STYLES = { root: { pointerEvents: 'none' as const } }

const ROLE_LABEL: Record<string, string> = {
  super_admin: '超级管理员',
  admin: '管理员',
  user: '社区成员',
}

function attachMenuPreload(items: NonNullable<MenuProps['items']>): NonNullable<MenuProps['items']> {
  return items.map(entry => {
    if (!entry || typeof entry !== 'object') return entry
    if ('children' in entry && Array.isArray(entry.children)) {
      return { ...entry, children: attachMenuPreload(entry.children) }
    }
    if ('key' in entry && typeof entry.key === 'string' && entry.key.startsWith('/')) {
      const targetPath = entry.key
      return {
        ...entry,
        onMouseEnter: () => preloadRoute(targetPath),
      }
    }
    return entry
  })
}

function findNavItemByKey(items: NavItem[], targetKey: string): NavItem | undefined {
  for (const item of items) {
    if (item.key === targetKey) return item
    if (item.children) {
      const found = findNavItemByKey(item.children, targetKey)
      if (found) return found
    }
  }
  return undefined
}

// Shell controls (drawer, account, sidebar) don't change the current route.
const PageContent = memo(function PageContent({
  page,
  pathname,
  navigation,
  onNavigate,
}: {
  page: ReturnType<typeof getPageContext>
  pathname: string
  navigation: NavItem[]
  onNavigate: (target: string) => void
}) {
  const showBreadcrumb = page.key !== '/' && page.isDetail

  const breadcrumbItems = useMemo(() => {
    if (!showBreadcrumb) return []
    const ancestorKeys = [page.sectionKey, ...page.parents]
    const normalizedCurrent = pathname.replace(/\/+$/, '') || '/'
    return page.titles.map((title, index) => {
      const isLast = index === page.titles.length - 1
      if (isLast) {
        return { title: <span aria-current="page">{title}</span> }
      }
      const ancestorKey = ancestorKeys[index]
      const node = ancestorKey ? findNavItemByKey(navigation, ancestorKey) : undefined
      const targetPath = node ? getFirstLeafPath(node) : undefined
      if (!targetPath) return { title }
      const normalizedTarget = targetPath.replace(/\/+$/, '') || '/'
      if (normalizedTarget === normalizedCurrent) return { title }
      return {
        title: (
          <a
            href={appUrl(targetPath)}
            className="page-context-link"
            onMouseEnter={() => preloadRoute(targetPath)}
            onFocus={() => preloadRoute(targetPath)}
            onClick={event => {
              if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) {
                return
              }
              event.preventDefault()
              onNavigate(targetPath)
            }}
          >
            {title}
          </a>
        ),
      }
    })
  }, [navigation, onNavigate, page.parents, page.sectionKey, page.titles, pathname, showBreadcrumb])

  const handleGoHome = useCallback(() => onNavigate('/'), [onNavigate])

  return (
    <div
      id="main-content"
      className={showBreadcrumb ? 'app-content app-content--with-context' : 'app-content'}
      tabIndex={-1}
    >
      {showBreadcrumb && (
        <div className="page-context">
          <Breadcrumb items={breadcrumbItems} />
        </div>
      )}
      {/* Keep the revealed Suspense boundary while a new page chunk loads. */}
      <ErrorBoundary resetKey={pathname} compact onGoHome={handleGoHome}>
        <Suspense fallback={<LoadingState layout="page" />}>
          <Outlet key={page.key} />
        </Suspense>
      </ErrorBoundary>
    </div>
  )
})

// Highlight the clicked tab without rendering a new sidebar around the old page.
const TopSectionNav = memo(function TopSectionNav({ sections, activeKey, resolveTarget, onNavigate }: {
  sections: NavItem[]
  activeKey: string
  resolveTarget: (section: NavItem) => string | undefined
  onNavigate: (target: string) => void
}) {
  const [selected, select] = useOptimistic(activeKey)

  function handleClick(section: NavItem) {
    if (section.key === selected) return
    const target = resolveTarget(section)
    if (!target) return
    startTransition(() => {
      select(section.key!)
      onNavigate(target)
    })
  }

  return (
    <nav className="app-top-nav" aria-label="一级模块导航">
      {sections.map(section => {
        const active = section.key === selected
        return (
          <button
            key={section.key}
            type="button"
            className={active ? 'app-top-nav-item is-active' : 'app-top-nav-item'}
            aria-current={active ? 'page' : undefined}
            onPointerEnter={() => preloadRoute(resolveTarget(section))}
            onFocus={() => preloadRoute(resolveTarget(section))}
            onClick={() => handleClick(section)}
          >
            {section.icon && <span className="app-top-nav-icon" aria-hidden>{section.icon}</span>}
            <span>{section.name}</span>
          </button>
        )
      })}
    </nav>
  )
})

// Opening a submenu should update the menu, not the entire ProLayout and outlet.
const SectionMenu = memo(function SectionMenu({ items, selectedKey, parentsKey, parents, collapsed, onClick, ...props }: {
  items: NavItem[]
  selectedKey: string
  parentsKey: string
  parents: string[]
  collapsed: boolean
} & Pick<MenuProps, 'theme' | 'onClick'>) {
  const [openKeys, setOpenKeys] = useState(parents)
  const menuItems = useMemo(() => attachMenuPreload(getDrawerItems(items, false)), [items])
  const [selected, select] = useOptimistic(selectedKey)
  const selectedKeys = useMemo(() => [selected], [selected])

  useEffect(() => {
    if (!parents.length) return
    setOpenKeys(prev => {
      const next = new Set([...prev, ...parents])
      return next.size === prev.length ? prev : [...next]
    })
    // Depend on serialized parent keys rather than fresh array identity.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [parentsKey])

  return (
    <Menu
      {...props}
      mode="inline"
      inlineCollapsed={collapsed}
      items={menuItems}
      selectedKeys={selectedKeys}
      onClick={info => startTransition(() => {
        select(info.key)
        onClick?.(info)
      })}
      expandIcon={submenuChevron}
      openKeys={collapsed ? undefined : openKeys}
      onOpenChange={collapsed ? undefined : setOpenKeys}
    />
  )
})

// Refetch only the active data queries for a reselected Daily submenu.
const dailyMenuQueries: Record<string, readonly string[]> = {
  '/daily-pipeline/configuration': ['trigger-config', 'cases', 'schedule-preview', 'failure-notification-config', 'notification-records', 'analysis-model'],
  '/daily-pipeline/cases': ['cases'],
  '/daily-pipeline/collection': ['collection-runs'],
  '/daily-pipeline/issue-tracking': ['failed-cases', 'issues'],
  '/daily-pipeline/agent-evaluation': ['agent-evaluation'],
}

function Layout() {
  const [settings, setSettings] = useAppearance()
  const { navTheme, colorPrimary } = settings
  const theme = useMemo(
    () => workspaceTheme({ navTheme, colorPrimary }),
    [navTheme, colorPrimary],
  )
  const handleToggleTheme = useCallback(() => {
    setSettings(prev => ({
      ...prev,
      navTheme: prev.navTheme === 'realDark' ? 'light' : 'realDark',
    }))
  }, [setSettings])
  return (
    <ConfigProvider theme={theme}>
      <AntdApp component={false}>
        <Workspace settings={settings} onChange={setSettings} onToggleTheme={handleToggleTheme} />
      </AntdApp>
    </ConfigProvider>
  )
}

function Workspace({
  settings,
  onChange,
  onToggleTheme,
}: React.ComponentProps<typeof AppearanceSettings> & { onToggleTheme: () => void }) {
  const { message: appMessage, modal: appModal } = AntdApp.useApp()
  const [changePasswordModalOpen, setChangePasswordModalOpen] = useState(false)
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false)
  const [drawerOpenedOnce, setDrawerOpenedOnce] = useState(false)
  const [collapsed, setCollapsed] = useState(() => localStorage.getItem('navigation_collapsed') === 'true')
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const location = useLocation()
  const navigationType = useNavigationType()
  // Ant Menu can call a handler from a render that is still suspended.
  // Keep the full URL of the page actually on screen until commit.
  const committedLocation = useRef(location)

  useLayoutEffect(() => {
    const changedPage = committedLocation.current.pathname !== location.pathname
    committedLocation.current = location
    if (changedPage && navigationType !== 'POP' && !location.hash) {
      window.scrollTo({ top: 0, behavior: 'instant' })
    }
  }, [location, navigationType])

  const { data: currentUser } = useCurrentUser()
  const { data: githubOAuthStatus } = useQuery({
    queryKey: ['github-oauth-status'],
    queryFn: getGitHubOAuthStatus,
    staleTime: 5 * 60 * 1000,
    retry: false,
  })
  const githubOAuthEnabled = Boolean(githubOAuthStatus?.enabled)

  useEffect(() => {
    localStorage.setItem('navigation_collapsed', String(collapsed))
  }, [collapsed])

  const role = currentUser?.role
  const navigation = useMemo(() => getNavigation(role), [role])
  const navigableCommandPaths = useMemo(
    () => new Set(flattenNavigationCommands(navigation).map(entry => entry.path)),
    [navigation],
  )
  const page = useMemo(() => getPageContext(navigation, location.pathname), [navigation, location.pathname])
  const activeSection = useMemo(
    () => navigation.find(item => item.key === page.sectionKey),
    [navigation, page.sectionKey],
  )
  const sectionMenu = useMemo(
    () => getSectionMenu(navigation, page.sectionKey),
    [navigation, page.sectionKey],
  )
  const hasSider = sectionMenu.length > 0
  const navParentsKey = page.parents.join('|')

  // Remember the last visited route inside each top-level domain during the session.
  const lastPathBySection = useRef<Record<string, string>>({})
  useEffect(() => {
    if (page.sectionKey === '/' && location.pathname !== '/') return
    lastPathBySection.current[page.sectionKey] = `${location.pathname}${location.search}`
  }, [page.sectionKey, location.pathname, location.search])

  // Sync document title with the current page breadcrumb.
  useEffect(() => {
    const leafTitle = page.titles[page.titles.length - 1]
    document.title = leafTitle ? `${leafTitle} - vLLM Ascend` : 'vLLM Ascend Dashboard'
  }, [page.titles])

  // Record recently visited leaf pages for quick switching on `/` and Ctrl+K.
  useEffect(() => {
    const normalizedKey = normalizeCommandPath(page.key)
    if (normalizedKey !== '/' && navigableCommandPaths.has(normalizedKey)) {
      recordRecentPath(normalizedKey)
    }
  }, [navigableCommandPaths, page.key])

  const shortcutHint = useMemo(() => (isApplePlatform() ? '⌘K' : 'Ctrl K'), [])

  const isShortcutsHome = useMemo(
    () => location.pathname === '/' && new URLSearchParams(location.search).get('view') === 'shortcuts',
    [location.pathname, location.search],
  )

  const navigateSmooth = useCallback((target: string) => {
    preloadRoute(target)
    navigate(target)
  }, [navigate])

  const handleLogout = useCallback(async () => {
    try {
      await logout()
    } catch (error) {
      console.error('Logout error:', error)
    } finally {
      localStorage.removeItem('access_token')
      localStorage.removeItem('refresh_token')
      localStorage.removeItem('user_info')
      queryClient.clear()
      appMessage.success('已安全退出')
      navigate('/login')
    }
  }, [appMessage, navigate, queryClient])

  const handleBindGitHub = useCallback(async () => {
    try {
      const redirectUri = `${window.location.origin}/auth/github/callback`
      const { authorize_url } = await authorizeGitHubBind({
        redirect_uri: redirectUri,
        next_path: `${window.location.pathname}${window.location.search}`,
      })
      window.location.assign(authorize_url)
    } catch (error) {
      appMessage.error(responseErrorText(error) || '发起 GitHub 绑定失败')
    }
  }, [appMessage])

  const handleUnbindGitHub = useCallback(() => {
    const ghLogin = currentUser?.github_login
    if (currentUser?.has_password === false) {
      appMessage.warning('当前账号尚未设置本地密码，请先设置本地密码后再解绑 GitHub')
      setChangePasswordModalOpen(true)
      return
    }
    appModal.confirm({
      title: `解绑 GitHub 账号${ghLogin ? ` @${ghLogin}` : ''}？`,
      content: '解绑后将无法再通过该 GitHub 账号快捷登录，可随时重新绑定。',
      okText: '确认解绑',
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: async () => {
        try {
          await unbindGitHubAccount()
          await queryClient.invalidateQueries({ queryKey: ['current-user'] })
          await queryClient.invalidateQueries({ queryKey: ['users'] })
          appMessage.success('已成功解绑 GitHub 账号')
        } catch (error) {
          appMessage.error(responseErrorText(error) || '解绑 GitHub 失败')
        }
      },
    })
  }, [appMessage, appModal, currentUser?.github_login, currentUser?.has_password, queryClient])

  const userMenuItems: MenuProps['items'] = useMemo(() => {
    const items: MenuProps['items'] = [
      {
        key: 'change-password',
        icon: <LockOutlined />,
        label: currentUser?.has_password === false ? '设置本地密码' : '修改密码',
        onClick: () => setChangePasswordModalOpen(true),
      },
    ]
    if (currentUser?.github_login) {
      items.push({
        key: 'unbind-github',
        icon: <GithubOutlined />,
        label: `解绑 GitHub (@${currentUser.github_login})`,
        onClick: handleUnbindGitHub,
      })
    } else if (githubOAuthEnabled) {
      items.push({
        key: 'bind-github',
        icon: <GithubOutlined />,
        label: '绑定 GitHub 账号',
        onClick: () => void handleBindGitHub(),
      })
    }
    items.push(
      { type: 'divider' },
      { key: 'logout', icon: <LogoutOutlined />, label: '退出登录', onClick: () => void handleLogout() },
    )
    return items
  }, [
    currentUser?.github_login,
    currentUser?.has_password,
    githubOAuthEnabled,
    handleBindGitHub,
    handleLogout,
    handleUnbindGitHub,
  ])

  const userDropdownMenu = useMemo(() => ({ items: userMenuItems }), [userMenuItems])

  const drawerItems = useMemo(
    () => (drawerOpenedOnce ? getDrawerItems(navigation) : undefined),
    [drawerOpenedOnce, navigation],
  )

  const handleOpenMobileMenu = useCallback(() => {
    setDrawerOpenedOnce(true)
    setMobileMenuOpen(true)
  }, [])

  const handleCloseMobileMenu = useCallback(() => {
    setMobileMenuOpen(false)
  }, [])

  const handleToggleCollapsed = useCallback(() => {
    startTransition(() => setCollapsed(value => !value))
  }, [])

  const handleCloseChangePassword = useCallback(() => {
    setChangePasswordModalOpen(false)
  }, [])

  const handleChangePasswordSuccess = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ['current-user'] })
  }, [queryClient])

  const handleNavigate = useCallback<NonNullable<MenuProps['onClick']>>(({ key }) => {
    setMobileMenuOpen(false)
    const current = committedLocation.current
    const target = getMenuDestination(key, current, window.location.pathname)
    if (target) {
      navigateSmooth(target)
      return
    }
    const queryNames = dailyMenuQueries[key]
    if (queryNames && key === normalizeCommandPath(current.pathname)) {
      for (const name of queryNames) {
        void queryClient.refetchQueries({ queryKey: ['daily-pipeline', name], type: 'active' })
      }
    }
  }, [navigateSmooth, queryClient])

  const resolveSectionTarget = useCallback((section: NavItem) => {
    return getSectionTarget(section, lastPathBySection.current[section.key!])
  }, [])

  const proLocation = useMemo(() => ({ pathname: location.pathname }), [location.pathname])
  const menuDataRender = useCallback(() => sectionMenu, [sectionMenu])
  const menuTheme = settings.navTheme === 'realDark' ? 'dark' : 'light'

  const menuExtraRender = useCallback(
    () =>
      activeSection ? (
        <div className="app-sider-section-header" title={collapsed ? activeSection.name : undefined}>
          {activeSection.icon && (
            <span className="app-sider-section-icon" aria-hidden>
              {activeSection.icon}
            </span>
          )}
          {!collapsed && <span className="app-sider-section-name">{activeSection.name}</span>}
        </div>
      ) : null,
    [activeSection, collapsed],
  )

  const menuContentRender = useCallback(
    () => (
      <nav className="app-nav" aria-label={activeSection?.name || '子导航'}>
        <SectionMenu
          key={page.sectionKey}
          items={sectionMenu}
          selectedKey={page.key}
          parentsKey={navParentsKey}
          parents={page.parents}
          collapsed={collapsed}
          theme={menuTheme}
          onClick={handleNavigate}
        />
      </nav>
    ),
    [activeSection?.name, collapsed, handleNavigate, menuTheme, page.key, page.parents, page.sectionKey, navParentsKey, sectionMenu],
  )

  const menuFooterRender = useCallback(
    () => (
      <div className="app-sider-footer">
        <Tooltip title={collapsed ? '展开导航' : null} placement="right">
          <Button
            type="text"
            icon={collapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />}
            onClick={handleToggleCollapsed}
            className="sider-collapse-button"
            aria-label={collapsed ? '展开导航' : '收起导航'}
            aria-expanded={!collapsed}
          >
            {!collapsed && '收起导航'}
          </Button>
        </Tooltip>
      </div>
    ),
    [collapsed, handleToggleCollapsed],
  )

  const workspace = (
    <ProLayout
      className={hasSider ? 'app-shell app-shell-mix' : 'app-shell app-shell-mix app-shell-no-sider'}
      layout="mix"
      navTheme={settings.navTheme}
      fixedHeader
      fixSiderbar={false}
      ErrorBoundary={false}
      title="vLLM Ascend"
      pageTitleRender={false}
      location={proLocation}
      disableMobile
      breakpoint={false}
      siderWidth={settings.siderWidth}
      collapsed={collapsed}
      onCollapse={setCollapsed}
      collapsedButtonRender={false}
      token={layoutToken}
      contentStyle={CONTENT_STYLE}
      menu={MENU_CONFIG}
      menuDataRender={menuDataRender}
      menuRender={hasSider ? undefined : false}
      menuExtraRender={menuExtraRender}
      menuContentRender={menuContentRender}
      menuFooterRender={menuFooterRender}
      headerRender={() => (
        <div className="app-header">
          <div className="app-header-left">
            <Button
              type="text"
              icon={<MenuOutlined />}
              onClick={handleOpenMobileMenu}
              className="mobile-menu-toggle"
              aria-label="打开导航菜单"
              aria-haspopup="dialog"
              aria-expanded={mobileMenuOpen}
            />
            <button
              type="button"
              className="app-header-brand"
              onMouseEnter={() => preloadRoute('/')}
              onFocus={() => preloadRoute('/')}
              onClick={() => navigateSmooth('/')}
              aria-label="返回运营总览"
            >
              <BrandMark title="vLLM Ascend" />
            </button>
            <span className="app-header-divider" aria-hidden />
            <TopSectionNav
              sections={navigation}
              activeKey={page.sectionKey}
              resolveTarget={resolveSectionTarget}
              onNavigate={navigateSmooth}
            />
          </div>

          <Space className="app-header-actions" size={8}>
            <Tooltip
              title={`全局搜索与快捷跳转 (${shortcutHint})`}
              placement="bottom"
              styles={HEADER_TOOLTIP_STYLES}
            >
              <Button
                icon={<SearchOutlined />}
                onClick={() => openCommandPalette()}
                className="header-search-button"
                aria-label={`打开全局快捷搜索 (${shortcutHint})`}
              >
                <span className="header-search-label">搜索</span>
                <kbd className="header-search-kbd">{shortcutHint}</kbd>
              </Button>
            </Tooltip>
            <Tooltip
              title="进入 AI 问题定位"
              placement="bottom"
              styles={HEADER_TOOLTIP_STYLES}
            >
              <Button
                icon={<AlertOutlined />}
                onMouseEnter={() => preloadRoute('/issue-diagnosis')}
                onFocus={() => preloadRoute('/issue-diagnosis')}
                onClick={() => navigateSmooth('/issue-diagnosis')}
                className="header-action-button"
                aria-label="进入 AI 问题定位"
              >
                <span className="diagnosis-label">快速诊断</span>
              </Button>
            </Tooltip>
            <AppearanceSettings settings={settings} onChange={onChange} />
            <Dropdown menu={userDropdownMenu} placement="bottomRight" arrow trigger={['click']} autoFocus>
              <Button type="text" className="user-menu-trigger" aria-label="打开用户菜单" aria-haspopup="menu">
                <Avatar size={26} className="user-avatar">
                  {(currentUser?.username || 'U').charAt(0).toUpperCase()}
                </Avatar>
                <span className="user-copy">
                  <strong>{currentUser?.username || '用户'}</strong>
                  <span>{ROLE_LABEL[currentUser?.role || 'user'] || currentUser?.role}</span>
                </span>
                <DownOutlined className="user-menu-chevron" />
              </Button>
            </Dropdown>
          </Space>
        </div>
      )}
    >
      <PageContent
        page={page}
        pathname={location.pathname}
        navigation={navigation}
        onNavigate={navigateSmooth}
      />

      <Drawer
        title={<span className="drawer-title">vLLM Ascend · 导航</span>}
        placement="left"
        width={304}
        onClose={handleCloseMobileMenu}
        open={mobileMenuOpen}
        destroyOnHidden
        rootClassName="app-mobile-drawer"
      >
        {drawerItems && (
          <Menu
            className="app-menu"
            theme={menuTheme}
            mode="inline"
            key={page.key}
            defaultOpenKeys={page.parents}
            expandIcon={submenuChevron}
            selectedKeys={[page.key]}
            items={drawerItems}
            onClick={handleNavigate}
          />
        )}
      </Drawer>

      <CommandPalette
        navigation={navigation}
        currentPath={page.key}
        navTheme={settings.navTheme}
        isShortcutsHome={isShortcutsHome}
        onNavigate={navigateSmooth}
        onToggleTheme={onToggleTheme}
        onOpenAppearance={openAppearanceSettings}
      />

      {changePasswordModalOpen && (
        <ChangePasswordModal
          open
          hasPassword={currentUser?.has_password !== false}
          onClose={handleCloseChangePassword}
          onSuccess={handleChangePasswordSuccess}
        />
      )}
    </ProLayout>
  )

  // ProLayout renders the sidebar before the header in the desktop DOM.
  return (
    <>
      <a className="skip-link" href="#main-content">跳到主要内容</a>
      {workspace}
    </>
  )
}

export default Layout
