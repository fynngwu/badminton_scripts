import { useCallback, useState } from 'react'
import type { AutoConfig } from '../api'

type Field = keyof AutoConfig
type VenuePlan = { draft: AutoConfig; dirty: Set<Field> }
type Drafts = Record<string, VenuePlan>

const empty = (auto: AutoConfig, dirty: Field[] = []): VenuePlan =>
  ({ draft: { ...auto }, dirty: new Set(dirty) })

/** 草稿中未保存的字段覆盖到服务端配置之上。 */
export const mergePlan = (auto: AutoConfig, draft: AutoConfig | null, dirty: Set<Field>) => {
  if (!draft) return auto
  const merged = { ...auto }
  for (const field of dirty) (merged as Record<Field, unknown>)[field] = draft[field]
  return merged
}

/**
 * 全自动参数草稿：按场馆分别保存。
 *
 * 未保存的字段保留本地值，其余字段始终取最新的服务端配置，所以保存成功后即使先到达
 * 一条旧的 SSE 配置，草稿与配置一致而不会被旧值覆盖；切换场馆只是换一个草稿。
 */
export function useAutoPlan() {
  const [drafts, setDrafts] = useState<Drafts>({})

  const get = useCallback((key: string, auto: AutoConfig): VenuePlan => drafts[key] ?? empty(auto), [drafts])

  const change = useCallback((key: string, auto: AutoConfig,
                              field: Field, value: AutoConfig[Field]) => {
    setDrafts((current) => {
      const plan = current[key] ?? empty(auto)
      return {
        ...current,
        [key]: { draft: { ...plan.draft, [field]: value }, dirty: new Set(plan.dirty).add(field) },
      }
    })
  }, [])

  /** 保存成功的字段和值：草稿立即对齐这批值，并以服务端为准同步其余字段。 */
  const accepted = useCallback((key: string, auto: AutoConfig, saved: Partial<AutoConfig>) => {
    setDrafts((current) => {
      const plan = current[key] ?? empty(auto)
      const draft = { ...auto, ...saved } as AutoConfig
      const dirty = new Set(plan.dirty)
      for (const field of Object.keys(saved) as Field[]) dirty.delete(field)
      return { ...current, [key]: { draft, dirty } }
    })
  }, [])

  return { get, change, accepted }
}
