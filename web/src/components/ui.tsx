/** 各页面共用的展示组件：面板、统计、状态标签、忙碌按钮、空状态、确认框。 */
import { useState, type ComponentProps, type ReactNode } from 'react'
import {
  AlertDialog, Button, Card, Chip as HeroChip, EmptyState, Popover, Spinner,
} from '@heroui/react'
import { errorText } from '../api'
import { RefreshIcon } from './icons'

export type Tone = 'success' | 'warning' | 'danger' | 'accent' | 'default'

/** 页面里的一块：标题 + 说明 + 右侧操作 + 内容。 */
export function Panel({ title, desc, actions, children, className = '', contentClassName = 'flex flex-col gap-4' }: {
  title?: ReactNode
  desc?: ReactNode
  actions?: ReactNode
  children?: ReactNode
  className?: string
  contentClassName?: string
}) {
  return (
    <Card className={className}>
      {(title || actions) && (
        <Card.Header className="flex flex-row flex-wrap items-center gap-x-3 gap-y-2">
          <div className="min-w-0">
            {title && <Card.Title>{title}</Card.Title>}
            {desc && <Card.Description>{desc}</Card.Description>}
          </div>
          {actions && <div className="ml-auto flex flex-wrap items-center gap-2">{actions}</div>}
        </Card.Header>
      )}
      {children !== undefined && <Card.Content className={contentClassName}>{children}</Card.Content>}
    </Card>
  )
}

/** 一个小统计：数字 + 说明。 */
export function Stat({ label, value, tone, hint }: {
  label: ReactNode
  value: ReactNode
  tone?: Tone
  hint?: ReactNode
}) {
  const color = tone === 'success' ? 'text-success'
    : tone === 'warning' ? 'text-warning'
    : tone === 'danger' ? 'text-danger' : ''
  return (
    <div className="flex min-w-0 flex-col gap-0.5">
      <span className={`truncate text-lg font-semibold tabular-nums ${color}`}>{value}</span>
      <span className="truncate text-xs text-muted">{label}</span>
      {hint && <span className="truncate text-[11px] text-muted">{hint}</span>}
    </div>
  )
}

/** 带圆点的状态标签。 */
export function Dot({ tone, children }: { tone: Tone; children: ReactNode }) {
  const color = {
    success: 'bg-success', warning: 'bg-warning', danger: 'bg-danger',
    accent: 'bg-accent', default: 'bg-muted',
  }[tone]
  return (
    <span className="inline-flex min-w-0 items-center gap-1.5 text-xs text-muted">
      <span className={`size-1.5 shrink-0 rounded-full ${color}`} aria-hidden="true" />
      <span className="truncate">{children}</span>
    </span>
  )
}

const CHIP_COLOR = {
  success: 'success', warning: 'warning', danger: 'danger', accent: 'accent', default: 'default',
} as const

/** 状态标签：软色底，不参与版面强调。 */
export function Chip({ tone = 'default', children, className = '' }: {
  tone?: Tone
  children: ReactNode
  className?: string
}) {
  return (
    <HeroChip size="sm" variant="soft" color={CHIP_COLOR[tone]} className={`whitespace-nowrap ${className}`}>
      {children}
    </HeroChip>
  )
}

/** 运行 / 停止按钮：运行中用 danger 语气，停止用 secondary。 */
export function ToggleButton({ running, label, busy, onPress, isDisabled }: {
  running: boolean
  label: string
  busy?: boolean
  onPress: () => void
  isDisabled?: boolean
}) {
  return (
    <BusyButton size="sm" busy={busy} isDisabled={isDisabled}
      variant={running ? 'danger' : 'secondary'} onPress={onPress}>
      {running ? `停止${label}` : `启动${label}`}
    </BusyButton>
  )
}

/** 提交中转圈的按钮。 */
export function BusyButton({ busy, children, ...rest }: ComponentProps<typeof Button> & {
  busy?: boolean
  children?: ReactNode
}) {
  return (
    <Button {...rest} isPending={busy}>
      {busy && <Spinner color="current" size="sm" />}
      {children}
    </Button>
  )
}

export function Empty({ title, children, action }: {
  title: ReactNode
  children?: ReactNode
  action?: ReactNode
}) {
  return (
    <EmptyState className="flex flex-col items-center gap-1.5 px-4 py-8 text-center">
      <p className="font-medium">{title}</p>
      {children && <p className="max-w-md text-sm text-muted">{children}</p>}
      {action && <div className="mt-2">{action}</div>}
    </EmptyState>
  )
}

/** 行内说明：点一下看解释，手机上没有悬停。 */
export function Hint({ tip }: { tip: ReactNode }) {
  return (
    <Popover>
      <Button isIconOnly size="sm" variant="ghost" aria-label="查看说明"
        className="size-5 min-w-5 shrink-0 text-muted">
        <RefreshIcon className="size-3.5" />
      </Button>
      <Popover.Content className="max-w-xs">
        <Popover.Dialog>
          <p className="whitespace-pre-line text-sm leading-6">{tip}</p>
        </Popover.Dialog>
      </Popover.Content>
    </Popover>
  )
}

export function Field({ label, children, hint }: {
  label: ReactNode
  children: ReactNode
  hint?: ReactNode
}) {
  return (
    <div className="flex flex-col gap-1">
      <span className="text-xs font-medium text-muted">{label}</span>
      {children}
      {hint && <span className="text-[11px] text-muted">{hint}</span>}
    </div>
  )
}

interface Ask {
  title: ReactNode
  body: ReactNode
  confirmLabel?: string
  danger?: boolean
  onConfirm: () => void
}

/** 危险操作前问一句：const [confirmEl, ask] = useConfirm(); ask({...})。 */
export function useConfirm() {
  const [open, setOpen] = useState(false)
  const [ask, setAsk] = useState<Ask>({ title: '', body: '', onConfirm: () => undefined })
  const el = (
    <AlertDialog.Backdrop isOpen={open} onOpenChange={(value) => { if (!value) setOpen(false) }}>
      <AlertDialog.Container>
        <AlertDialog.Dialog className="sm:max-w-[420px]">
          <AlertDialog.Header>
            <AlertDialog.Icon status={ask.danger === false ? 'accent' : 'danger'} />
            <AlertDialog.Heading>{ask.title}</AlertDialog.Heading>
          </AlertDialog.Header>
          <AlertDialog.Body><div className="text-sm leading-6 text-muted">{ask.body}</div></AlertDialog.Body>
          <AlertDialog.Footer>
            <Button variant="tertiary" onPress={() => setOpen(false)}>取消</Button>
            <Button variant={ask.danger === false ? 'primary' : 'danger'}
              onPress={() => { ask.onConfirm(); setOpen(false) }}>
              {ask.confirmLabel || '确认'}
            </Button>
          </AlertDialog.Footer>
        </AlertDialog.Dialog>
      </AlertDialog.Container>
    </AlertDialog.Backdrop>
  )
  const request = (next: Ask) => { setAsk(next); setOpen(true) }
  return [el, request] as const
}

/** 把可能抛错的异步动作包装成“忙碌 + 提示”的一次点击。 */
export function useAction(notify: (kind: 'ok' | 'warn' | 'err', text: string) => void) {
  const [busy, setBusy] = useState<string | null>(null)
  const run = async (key: string, action: () => Promise<string | void | { kind: 'ok' | 'warn' | 'err'; msg: string }>) => {
    setBusy(key)
    try {
      const outcome = await action()
      if (outcome == null) return
      if (typeof outcome === 'string') notify('ok', outcome)
      else notify(outcome.kind, outcome.msg)
    } catch (error) {
      notify('err', errorText(error))
    } finally {
      setBusy(null)
    }
  }
  return { busy, run }
}
