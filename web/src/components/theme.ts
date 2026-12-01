import { createContext, useContext } from 'react'

export type Theme = 'light' | 'dark'

/** 明暗主题：偏好保存在 localStorage，首屏由 index.html 的内联脚本提前套用。 */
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
