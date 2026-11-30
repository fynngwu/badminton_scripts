import type { ComponentProps, ReactNode } from 'react'
import { Button, Spinner } from '@heroui/react'

type BusyButtonProps = Omit<ComponentProps<typeof Button>, 'children'> & {
  busy?: boolean
  children?: ReactNode
}

export function BusyButton({ busy, children, ...props }: BusyButtonProps) {
  return (
    <Button {...props} isDisabled={busy || props.isDisabled}>
      {busy && <Spinner size="sm" />}
      {children}
    </Button>
  )
}

export function Hint({ children }: { children: ReactNode }) {
  return <span className="text-xs text-muted">{children}</span>
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="py-4 text-sm text-muted">{children}</div>
}
