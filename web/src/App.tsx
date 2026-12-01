import { useEffect, useMemo, useState } from 'react'
import { toast } from '@heroui/react'
import { useAppStore } from './state'
import { useVenueView } from './state'
import { Layout } from './components/Layout'
import type { Page } from './components/Layout'
import { LogPanel } from './components/LogPanel'
import { ThemeContext, applyTheme, readStoredTheme } from './components/theme'
import type { Theme } from './components/theme'
import { Reservation } from './components/reservation/Reservation'
import { Tasks } from './components/tasks/Tasks'
import { Orders } from './components/orders/Orders'
import { Settings } from './components/settings/Settings'

export function App() {
  const { app, notify, clearNotice, load } = useAppStore()
  const venue = useVenueView(app)
  const [page, setPage] = useState<Page>('reservation')
  const [theme, setTheme] = useState<Theme>(readStoredTheme)

  useEffect(() => {
    void load()
  }, [load])

  useEffect(() => {
    applyTheme(theme)
  }, [theme])

  useEffect(() => {
    if (!app.notice) return
    const { kind, text } = app.notice
    if (kind === 'ok') toast.success(text)
    else if (kind === 'warn') toast.warning(text)
    else toast.danger(text)
    clearNotice()
  }, [app.notice, clearNotice])

  const preference = useMemo(() => ({ theme, setTheme }), [theme])

  return (
    <ThemeContext.Provider value={preference}>
      <Layout page={page} onNavigate={setPage} config={app.config} connected={app.connected}
        current={venue.current} onVenueChange={venue.select}>
        {page === 'reservation' && (
          <Reservation app={app} venue={venue} notify={notify} onOpenSettings={() => setPage('settings')} />
        )}
        {page === 'tasks' && (
          <Tasks app={app} venue={venue} notify={notify} onOpenSettings={() => setPage('settings')} />
        )}
        {page === 'orders' && <Orders app={app} notify={notify} onOpenSettings={() => setPage('settings')} />}
        {page === 'settings' && <Settings app={app} notify={notify} onReload={load} />}
        <LogPanel logs={app.logs} connected={app.connected} />
      </Layout>
    </ThemeContext.Provider>
  )
}
