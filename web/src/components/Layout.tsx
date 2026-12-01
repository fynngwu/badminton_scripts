import { useState, type JSX, type ReactNode } from 'react'
import {
  Button, Drawer, Label, ListBox, Select, Tooltip, useMediaQuery,
} from '@heroui/react'
import type { Config } from '../api'
import { useThemePreference } from './theme'
import {
  CalendarIcon, MenuIcon, MoonIcon, OrdersIcon, SettingsIcon, SidebarIcon, SunIcon,
  TasksIcon,
} from './icons'
import { Dot } from './ui'

export type Page = 'reservation' | 'tasks' | 'orders' | 'settings'
type Icon = (props: { className?: string }) => JSX.Element

export const PAGES: Array<{ id: Page; label: string; icon: Icon }> = [
  { id: 'reservation', label: '场馆预约', icon: CalendarIcon },
  { id: 'tasks', label: '任务中心', icon: TasksIcon },
  { id: 'orders', label: '订单管理', icon: OrdersIcon },
  { id: 'settings', label: '系统设置', icon: SettingsIcon },
]

const COLLAPSE_KEY = 'court-sidebar'

/** 外壳：可折叠左侧导航 + 顶栏（页面标题、场馆、连接状态、明暗切换）+ 页面内容。 */
export function Layout({ page, onNavigate, config, connected, current, onVenueChange, children }: {
  page: Page
  onNavigate: (page: Page) => void
  config: Config | null
  connected: boolean
  /** 当前显示的场馆；场馆选择器只出现在会用到的页面。 */
  current: string
  onVenueChange: (venue: string) => void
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
      <aside className={`sticky top-0 hidden h-dvh shrink-0 flex-col border-r border-separator lg:flex ${collapsed ? 'w-16' : 'w-56'}`}>
        <Sidebar page={page} collapsed={collapsed} config={config} connected={connected} onNavigate={navigate} />
      </aside>

      <Drawer.Backdrop isOpen={drawer && !isDesktop} onOpenChange={setDrawer}>
        <Drawer.Content placement="left">
          <Drawer.Dialog aria-label="导航菜单" className="w-64 p-0">
            <Sidebar page={page} collapsed={false} config={config} connected={connected} onNavigate={navigate} />
          </Drawer.Dialog>
        </Drawer.Content>
      </Drawer.Backdrop>

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-40 flex h-14 shrink-0 items-center gap-2 border-b border-separator bg-background/80 px-3 backdrop-blur-md sm:px-6">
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
          <h1 className="truncate text-base font-semibold sm:text-lg">{title}</h1>
          {(page === 'reservation' || page === 'tasks') && config?.ready && (
            <VenueSelect config={config} current={current} onChange={onVenueChange} />
          )}
          <div className="ml-auto flex items-center gap-2">
            <Dot tone={connected ? 'success' : 'warning'}>{connected ? '实时已连接' : '实时连接中断'}</Dot>
            <ThemeSwitch theme={theme} onToggle={() => setTheme(theme === 'dark' ? 'light' : 'dark')} />
          </div>
        </header>
        <main className="mx-auto flex w-full max-w-7xl flex-1 flex-col gap-3 px-3 pb-3 pt-3 sm:px-6 sm:pt-4">
          {children}
        </main>
      </div>
    </div>
  )
}

function VenueSelect({ config, current, onChange }: {
  config: Config
  current: string
  onChange: (venue: string) => void
}) {
  return (
    <Select className="w-36 shrink-0" aria-label="切换场馆" value={current || null}
      onChange={(value) => value != null && onChange(String(value))}>
      <Label className="sr-only">场馆</Label>
      <Select.Trigger>
        <Select.Value />
        <Select.Indicator />
      </Select.Trigger>
      <Select.Popover>
        <ListBox>
          {config.venue_order.map((key) => (
            <ListBox.Item key={key} id={key} textValue={config.venues[key].name}>
              {config.venues[key].icon} {config.venues[key].name}
              <ListBox.ItemIndicator />
            </ListBox.Item>
          ))}
        </ListBox>
      </Select.Popover>
    </Select>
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

function Sidebar({ page, collapsed, config, connected, onNavigate }: {
  page: Page
  collapsed: boolean
  config: Config | null
  connected: boolean
  onNavigate: (page: Page) => void
}) {
  return (
    <>
      <div className={`flex items-center gap-2 ${collapsed ? 'justify-center px-2 py-4' : 'px-4 py-4'}`}>
        <span className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-accent-soft text-xs font-bold text-accent-soft-foreground">
          场
        </span>
        {!collapsed && (
          <div className="min-w-0">
            <div className="truncate text-sm font-semibold">场馆预约助手</div>
            <div className="truncate text-xs text-muted">
              {config?.ready ? `${config.venue_order.length} 个场馆` : '等待初始化'}
            </div>
          </div>
        )}
      </div>

      <nav aria-label="导航" className="flex flex-1 flex-col gap-0.5 px-2">
        <div className={`px-2.5 pb-1 pt-2 text-[11px] font-medium text-muted ${collapsed ? 'text-center' : ''}`}>
          {collapsed ? '··' : '功能'}
        </div>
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
                className={`h-9 justify-start gap-2.5 px-2.5 text-sm font-normal ${
                  active ? 'bg-default text-foreground' : 'text-muted hover:text-foreground'
                } ${collapsed ? 'justify-center px-0' : ''}`}
              >
                <Icon className="size-4 shrink-0" />
                {!collapsed && <span className="truncate">{item.label}</span>}
              </Button>
              {collapsed && <Tooltip.Content placement="right">{item.label}</Tooltip.Content>}
            </Tooltip>
          )
        })}
      </nav>

      <div className={`flex flex-col gap-1 border-t border-separator text-xs text-muted ${collapsed ? 'items-center px-2 py-3' : 'px-4 py-3'}`}>
        <Dot tone={connected ? 'success' : 'warning'}>
          {connected ? '实时连接正常' : '实时连接中断'}
        </Dot>
      </div>
    </>
  )
}
