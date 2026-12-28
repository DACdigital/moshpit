import type { TaskState } from '../lib/tasksLayout.js'

export const cls = (state: TaskState) => `s-${state.replace(/[^a-z]+/g, '-')}`
export const taskPath = (pid: string, id: string) => `/p/${pid}/outcomes?task=${encodeURIComponent(id)}`
