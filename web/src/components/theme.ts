import { createContext, useContext } from 'react'

export type Theme = 'light' | 'dark'

/** 首屏与 index.html 保持一致，首次使用默认为浅色。 */
export const ThemeContext = createContext<{ theme: Theme; setTheme: (theme: Theme) => void }>({
  theme: 'light',
  setTheme: () => undefined,
})

export const useThemePreference = () => useContext(ThemeContext)

const KEY = 'court-theme'

export function readStoredTheme(): Theme {
  try {
    return localStorage.getItem(KEY) === 'dark' ? 'dark' : 'light'
  } catch {
    return 'light'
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
