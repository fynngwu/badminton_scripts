import { createContext, useContext } from 'react'

export type Theme = 'light' | 'dark'

/**
 * 明暗主题：默认深色，只有用户手动切换过并保存为 light 时才用浅色。
 * 首屏由 index.html 的内联脚本按同一规则提前套用；系统的 prefers-color-scheme
 * 不参与判断，旧浏览器里的浅色系统偏好不会把界面刷成白色。
 */
export const ThemeContext = createContext<{ theme: Theme; setTheme: (theme: Theme) => void }>({
  theme: 'dark',
  setTheme: () => undefined,
})

export const useThemePreference = () => useContext(ThemeContext)

const KEY = 'court-theme'

export function readStoredTheme(): Theme {
  try {
    return localStorage.getItem(KEY) === 'light' ? 'light' : 'dark'
  } catch {
    return 'dark'
  }
}

export function applyTheme(theme: Theme) {
  const root = document.documentElement
  root.classList.toggle('dark', theme === 'dark')
  root.classList.toggle('light', theme === 'light')
  root.dataset.theme = theme
  root.style.colorScheme = theme
  try {
    localStorage.setItem(KEY, theme)
  } catch {
    // 无痕模式等拿不到存储：本次会话内仍然生效
  }
}
