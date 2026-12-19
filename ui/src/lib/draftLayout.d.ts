export function orderItems(phases: { items: { id: string; after: string[] }[] }[]): string[][]
export function dedupeEdges<E extends { kind: string; from: string; to: string }>(edges: E[]): E[]
export type Route = { route: 'same' | 'next' | 'skip'; lane: number; outLane: number; inLane: number; corridor: number }
export function routeEdges(edges: { kind: string; from: string; to: string; fromCol: number; toCol: number }[]): Route[]
