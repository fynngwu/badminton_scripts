import { useState, type JSX, type ReactNode } from 'react'
import {
  Button, Drawer, Tooltip, useMediaQuery,
} from '@heroui/react'
import type { Config } from '../api'
import { useThemePreference } from './theme'
import {
  CalendarIcon, MenuIcon, MoonIcon, OrdersIcon, SettingsIcon, SidebarIcon, SunIcon, TerminalIcon,
} from './icons'
import { Dot } from './ui'

export type Page = 'reservation' | 'orders' | 'logs' | 'settings'
type Icon = (props: { className?: string }) => JSX.Element

export const PAGES: Array<{ id: Page; label: string; icon: Icon }> = [
  { id: 'reservation', label: '场馆预约', icon: CalendarIcon },
  { id: 'orders', label: '订单管理', icon: OrdersIcon },
  { id: 'logs', label: '实时日志', icon: TerminalIcon },
  { id: 'settings', label: '系统设置', icon: SettingsIcon },
]

const COLLAPSE_KEY = 'court-sidebar'

/** 外壳：可折叠左侧导航 + 顶栏（页面标题、场馆、连接状态、明暗切换）+ 页面内容 + 右侧任务队列。 */
export function Layout({ page, onNavigate, config, connected, current, onVenueChange, queue, children }: {
  page: Page
  onNavigate: (page: Page) => void
  config: Config | null
  connected: boolean
  /** 当前显示的场馆；场馆选择器只出现在会用到的页面。 */
  current: string
  onVenueChange: (venue: string) => void
  /** 全局任务队列：所有页面共用，宽度不足时隐藏。 */
  queue?: ReactNode
  children: ReactNode
}) {
  const isDesktop = useMediaQuery('(min-width: 1024px)')
  const { theme, setTheme } = useThemePreference()
  const [collapsed, setCollapsed] = useState(() => localStorage.getItem(COLLAPSE_KEY) === 'collapsed')
  const [drawer, setDrawer] = useState(false)
  const title = PAGES.find((item) => item.id === page)?.label || ''

  const toggleCollapsed = () => {
    const next = !collapsed
    setCollapsed(next)
    localStorage.setItem(COLLAPSE_KEY, next ? 'collapsed' : 'expanded')
  }

  const navigate = (next: Page) => {
    onNavigate(next)
    setDrawer(false)
  }

  return (
    <div className="flex min-h-dvh bg-background text-foreground">
      <aside className={`sticky top-0 hidden h-dvh shrink-0 flex-col bg-surface lg:flex ${collapsed ? 'w-16' : 'w-48'}`}>
        <Sidebar page={page} collapsed={collapsed} config={config} onNavigate={navigate} />
      </aside>

      <Drawer.Backdrop isOpen={drawer && !isDesktop} onOpenChange={setDrawer}>
        <Drawer.Content placement="left">
          <Drawer.Dialog aria-label="导航菜单" className="w-64 p-0">
            <Sidebar page={page} collapsed={false} config={config} onNavigate={navigate} />
          </Drawer.Dialog>
        </Drawer.Content>
      </Drawer.Backdrop>

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-40 flex min-h-16 shrink-0 flex-wrap items-center gap-2 bg-background/95 py-2 px-3 backdrop-blur-md sm:px-6">
          <Button isIconOnly aria-label="打开菜单" variant="ghost" className="lg:hidden" onPress={() => setDrawer(true)}>
            <MenuIcon />
          </Button>
          <Tooltip delay={200}>
            <Button isIconOnly size="sm" variant="ghost" className="hidden lg:inline-flex"
              aria-label={collapsed ? '展开侧边栏' : '收起侧边栏'} onPress={toggleCollapsed}>
              <SidebarIcon />
            </Button>
            <Tooltip.Content>{collapsed ? '展开侧边栏' : '收起侧边栏'}</Tooltip.Content>
          </Tooltip>
          <h1 className="truncate text-lg font-semibold tracking-tight sm:text-[22px]">{title}</h1>
          {page === 'reservation' && config?.ready && (
            <VenueSelect config={config} current={current} onChange={onVenueChange} />
          )}
          <div className="ml-auto flex items-center gap-2">
            <Dot tone={connected ? 'success' : 'warning'}>{connected ? '实时已连接' : '实时连接中断'}</Dot>
            <ThemeSwitch theme={theme} onToggle={() => setTheme(theme === 'dark' ? 'light' : 'dark')} />
          </div>
        </header>
        <main className="mx-auto flex w-full max-w-7xl flex-1 flex-col gap-4 px-3 pt-2 pb-6 sm:gap-5 sm:px-6">
          {children}
        </main>
      </div>

      {queue}
    </div>
  )
}

function VenueSelect({ config, current, onChange }: {
  config: Config
  current: string
  onChange: (venue: string) => void
}) {
  return (
    <div className="segment order-last sm:order-none"
      aria-label="切换场馆" role="group">
      {config.venue_order.map((key) => (
        <button key={key} type="button" aria-pressed={current === key}
          onClick={() => onChange(key)}
        >
          {key === 'badminton' ? '羽毛球' : '网球'}
        </button>
      ))}
    </div>
  )
}

function ThemeSwitch({ theme, onToggle }: { theme: 'light' | 'dark'; onToggle: () => void }) {
  const next = theme === 'dark' ? 'light' : 'dark'
  return (
    <Tooltip delay={200}>
      <Button isIconOnly size="sm" variant="ghost" aria-label={`切换到${next === 'dark' ? '深色' : '浅色'}主题`}
        onPress={onToggle}>
        {theme === 'dark' ? <SunIcon /> : <MoonIcon />}
      </Button>
      <Tooltip.Content>切换到{next === 'dark' ? '深色' : '浅色'}主题</Tooltip.Content>
    </Tooltip>
  )
}

function Sidebar({ page, collapsed, config, onNavigate }: {
  page: Page
  collapsed: boolean
  config: Config | null
  onNavigate: (page: Page) => void
}) {
  return (
    <>
      <div className={`flex items-center gap-2 ${collapsed ? 'justify-center px-2 py-4' : 'px-4 py-4'}`}>
        <img src="/favicon.svg" width={32} height={32} alt="" />
        {!collapsed && (
          <div className="min-w-0">
            <div className="truncate text-[15px] font-semibold">场馆预约助手</div>
            <div className="truncate text-xs text-muted">
              {config?.ready ? `${config.venue_order.length} 个场馆` : '等待初始化'}
            </div>
          </div>
        )}
      </div>

      <nav aria-label="导航" className="flex flex-1 flex-col gap-1.5 px-3">
        {PAGES.map((item) => {
          const Icon = item.icon
          const active = page === item.id
          return (
            <Tooltip key={item.id} delay={120} isDisabled={!collapsed}>
              <Button
                variant="ghost"
                fullWidth
                aria-current={active ? 'page' : undefined}
                aria-label={item.label}
                onPress={() => onNavigate(item.id)}
                className={`h-10 gap-3 text-sm ${active ? '' : 'text-muted hover:text-foreground'}
                  ${collapsed ? 'justify-center px-0' : 'justify-start px-3'}`}
              >
                <Icon className="size-4 shrink-0" />
                {!collapsed && <span className="truncate">{item.label}</span>}
              </Button>
              {collapsed && <Tooltip.Content placement="right">{item.label}</Tooltip.Content>}
            </Tooltip>
          )
        })}
      </nav>
    </>
  )
}
