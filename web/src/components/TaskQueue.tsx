import type { Jobs } from '../api'

/** 全局任务队列：所有场馆共用的调度顺序，正在执行的任务高亮。 */
export function TaskQueue({ jobs }: { jobs: Jobs }) {
  // 直接用服务端按优先级降序、同级按注册顺序排好的快照，不在这里重新排序。
  const { tasks, holder } = jobs.scheduler

  return (
    <aside className="sticky top-0 hidden h-dvh w-52 shrink-0 flex-col bg-surface xl:flex">
      <div className="flex h-16 shrink-0 items-center gap-2 px-5">
        <h2 className="text-sm font-semibold">任务队列</h2>
        <span className="ml-auto rounded-md bg-surface-secondary px-2 py-1 text-xs text-muted tabular-nums">{tasks.length}</span>
      </div>
      <div className="flex flex-1 flex-col overflow-y-auto px-5">
        {tasks.length === 0
          ? <p className="px-1 py-2 text-xs text-muted">暂无任务</p>
          : tasks.map((task) => (
            <TaskCard key={task.id} name={task.name} priority={task.priority}
              active={
                holder?.id === task.id ||
                (!holder && task.id.startsWith('auto:') && task.priority === 50)
              } />
          ))}
      </div>
    </aside>
  )
}

function TaskCard({ name, priority, active }: {
  name: string
  priority: number
  active: boolean
}) {
  return (
    <div className="flex flex-col gap-2 border-b border-separator py-3 text-sm">
      <span className="break-words font-medium">{name}</span>
      <div className="flex items-center justify-between text-xs text-muted">
        <span className={active ? 'text-success' : ''}>{active ? '● 执行中' : '等待中'}</span>
        <span className="tabular-nums">优先级 {priority}</span>
      </div>
    </div>
  )
}
