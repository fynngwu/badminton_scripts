import type { Jobs } from '../api'

/** 全局任务队列：所有场馆共用的调度顺序，正在执行的任务高亮。 */
export function TaskQueue({ jobs }: { jobs: Jobs }) {
  // 直接用服务端按优先级降序、同级按注册顺序排好的快照，不在这里重新排序。
  const { tasks, holder } = jobs.scheduler

  return (
    <aside className="sticky top-0 hidden h-dvh w-60 shrink-0 flex-col border-l border-separator xl:flex">
      <div className="flex h-14 shrink-0 items-center gap-2 border-b border-separator px-4">
        <h2 className="text-sm font-semibold">任务队列</h2>
        <span className="ml-auto text-xs text-muted tabular-nums">{tasks.length}</span>
      </div>
      <div className="flex flex-1 flex-col gap-1.5 overflow-y-auto p-3">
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
    <div className={`flex items-center gap-2 rounded-lg border px-2.5 py-1.5 text-xs ${
      active ? 'border-warning/60 bg-warning-soft' : 'border-separator'}`}>
      <span className={`min-w-0 flex-1 truncate ${active ? 'font-medium' : ''}`}>{name}</span>
      <span className={`font-mono tabular-nums ${active ? 'text-warning' : 'text-muted'}`}>{priority}</span>
    </div>
  )
}
