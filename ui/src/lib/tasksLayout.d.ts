import type { RoadmapView } from '../api'

export type TaskState = 'works now' | 'built, not checked' | 'being built' | 'waiting' | 'blocked'
export type TaskBox = { id: string; title: string; status: string; state: TaskState; step: string; under: number | null; item: string }
export type TaskStep = { n: number | null; name: string | null; text: string; tasks: TaskBox[] }
export type TaskRow = { id: string; title: string; phase: string; boxes: TaskBox[]; steps: TaskStep[] }
export function layout(view: RoadmapView): { rows: TaskRow[] }
