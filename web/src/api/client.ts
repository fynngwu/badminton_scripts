/** 统一 HTTP 入口：所有请求都在这里处理 JSON、错误与缓存策略。 */

export class ApiError extends Error {
  readonly status: number

  constructor(message: string, status: number) {
    super(message)
    this.status = status
  }
}

export const errorText = (error: unknown) => {
  if (error instanceof Error) return error.message
  return String(error)
}

export async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(path, {
    ...init,
    cache: 'no-store',
    headers: {
      ...(init.body === undefined ? {} : { 'Content-Type': 'application/json' }),
      ...init.headers,
    },
  })
  const body = await response.json().catch(() => ({}))
  if (!response.ok) {
    const message = typeof body?.detail === 'string' ? body.detail : `HTTP ${response.status}`
    throw new ApiError(message, response.status)
  }
  return body as T
}
