/** 页面里的图标：内联 SVG，不引入额外图标依赖，尺寸与颜色跟随文字。 */
import type { SVGProps } from 'react'

const base = {
  width: 16, height: 16, viewBox: '0 0 24 24', fill: 'none',
  stroke: 'currentColor', strokeWidth: 2, strokeLinecap: 'round', strokeLinejoin: 'round',
} as const

type IconProps = Omit<SVGProps<SVGSVGElement>, 'children'>

const icon = (paths: string[]) => (props: IconProps) => (
  <svg {...base} aria-hidden="true" {...props}>
    {paths.map((d) => <path key={d} d={d} />)}
  </svg>
)

export const CalendarIcon = icon(['M8 2v4', 'M16 2v4', 'M3 10h18',
  'M5 4h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z'])

export const TasksIcon = icon(['M9 11l3 3 8-8', 'M20 12v7a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h9'])

export const OrdersIcon = icon(['M6 2h12l2 5H4l2-5z', 'M4 7v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7',
  'M9 11h6'])

export const SettingsIcon = icon(['M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z',
  'M19.4 15a1.7 1.7 0 0 0 .3 1.9l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.9-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.9.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.9 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.9l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.9.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.9-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.9V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z'])

export const MenuIcon = icon(['M3 6h18', 'M3 12h18', 'M3 18h18'])
export const SidebarIcon = icon(['M4 4h16a1 1 0 0 1 1 1v14a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1z', 'M9 4v16'])
export const SunIcon = icon(['M12 17a5 5 0 1 0 0-10 5 5 0 0 0 0 10z', 'M12 1v2', 'M12 21v2',
  'M4.2 4.2l1.4 1.4', 'M18.4 18.4l1.4 1.4', 'M1 12h2', 'M21 12h2', 'M4.2 19.8l1.4-1.4', 'M18.4 5.6l1.4-1.4'])
export const MoonIcon = icon(['M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z'])
export const TerminalIcon = icon(['M4 17l6-5-6-5', 'M12 19h8'])
export const RefreshIcon = icon(['M21 12a9 9 0 1 1-2.6-6.4', 'M21 3v6h-6'])
export const ChevronDownIcon = icon(['M6 9l6 6 6-6'])
export const ChevronRightIcon = icon(['M9 6l6 6-6 6'])
export const SearchIcon = icon(['M11 18a7 7 0 1 0 0-14 7 7 0 0 0 0 14z', 'M20 21l-4.3-4.3'])
export const KeyIcon = icon(['M15 7a4 4 0 1 0 0 8 4 4 0 0 0 0-8z',
  'M11.5 10.5L3 19v2h3l1.5-1.5', 'M7 15l2 2'])
export const SyncIcon = icon(['M3 12a9 9 0 0 1 15.5-6.2L21 8', 'M21 3v5h-5',
  'M21 12a9 9 0 0 1-15.5 6.2L3 16', 'M3 21v-5h5'])
export const PlugIcon = icon(['M9 2v6', 'M15 2v6', 'M6 8h12v3a6 6 0 0 1-12 0V8z', 'M12 17v5'])
