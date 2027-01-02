import type { RoadmapView } from '../api'

export type TaskState = 'works now' | 'built, not checked' | 'being built' | 'waiting' | 'blocked'
export type TaskBox = {
  id: string; title: string; status: string; state: TaskState; col: number; lane: number; step: string; stepFull: string
  under: number | null; waits: string[]; item: string
}
export type TaskStep = { n: number | null; name: string | null; text: string; tasks: TaskBox[] }
export type TaskRow = { id: string; title: string; phase: string; boxes: TaskBox[]; steps: TaskStep[]; lanes: number }
export type MilestoneBar = { id: string; name: string; done: boolean; from: number; to: number; sub: string; state: TaskState }
export function layout(view: RoadmapView): { rows: TaskRow[]; milestones: MilestoneBar[]; now: number }
export type Placed = { col: number; row: number; x: number; y: number; h: number }
export function arrows(
  edges: { from: string; to: string }[], pos: Record<string, Placed>, rows: { top: number; bottom: number }[],
  size: { w: number; g: number; nameH: number },
): { from: string; to: string; d: string }[]
