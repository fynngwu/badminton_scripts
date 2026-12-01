import { useEffect, useState } from 'react'
import type { AutoConfig, VenueConfig } from '../api'

type Field = keyof AutoConfig
type Draft = AutoConfig

/** 全自动参数草稿：服务端配置变化时同步，只有被改过的字段保持本地值。 */
export function useAutoPlan(venue: VenueConfig | null) {
  const [draft, setDraft] = useState<Draft | null>(venue?.auto ?? null)
  const [dirty, setDirty] = useState<Set<Field>>(new Set())

  useEffect(() => {
    if (dirty.size === 0) setDraft(venue?.auto ?? null)
  }, [venue?.auto, dirty.size])

  const change = <K extends Field>(key: K, value: Draft[K]) => {
    setDraft((current) => (current ? { ...current, [key]: value } : current))
    setDirty((current) => new Set(current).add(key))
  }

  const saved = () => setDirty(new Set())

  return { draft, dirty, change, saved }
}
