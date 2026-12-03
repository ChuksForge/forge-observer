// Small seeded helpers so the demo data is the same on every load.
export type Rng = () => number

export function mulberry32(seed: number): Rng {
  let a = seed >>> 0
  return () => {
    a = (a + 0x6d2b79f5) | 0
    let t = Math.imul(a ^ (a >>> 15), 1 | a)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

export function pick<T>(r: Rng, items: readonly T[]): T {
  return items[Math.floor(r() * items.length)]
}

export function gauss(r: Rng): number {
  let u = 0
  let v = 0
  while (u === 0) u = r()
  while (v === 0) v = r()
  return Math.sqrt(-2 * Math.log(u)) * Math.cos(2 * Math.PI * v)
}

export const clamp = (x: number, lo: number, hi: number): number => Math.min(hi, Math.max(lo, x))

export function id(r: Rng, prefix: string, len = 10): string {
  let s = ''
  while (s.length < len) s += Math.floor(r() * 36 ** 4).toString(36).padStart(4, '0')
  return prefix + s.slice(0, len)
}

// Additive-recurrence sequences (fractional parts of multiples of independent irrationals). Unlike independent random
// draws they are evenly spread, so a rate such as "7% of calls fail" comes out at 7% in any sample of useful size.
const STEPS = [0.7548776662466927, 0.5698402909980532, 0.41421356237309503, 0.7320508075688772, 0.2360679774997898,
  0.6457513110645907, 0.4494897427831781, 0.3166247903553998, 0.6055512754639892]

export function lds(counter: number, dim: number): number {
  const x = counter * STEPS[dim % STEPS.length] + 0.137 * (dim + 1)
  return x - Math.floor(x)
}

/** Inverse of the standard normal CDF (Acklam's approximation). */
export function normInv(p: number): number {
  const q0 = Math.min(1 - 1e-6, Math.max(1e-6, p))
  const a = [-39.69683028665376, 220.9460984245205, -275.9285104469687, 138.357751867269, -30.66479806614716, 2.506628277459239]
  const b = [-54.47609879822406, 161.5858368580409, -155.6989798598866, 66.80131188771972, -13.28068155288572]
  const c = [-0.007784894002430293, -0.3223964580411365, -2.400758277161838, -2.549732539343734, 4.374664141464968, 2.938163982698783]
  const d = [0.007784695709041462, 0.3224671290700398, 2.445134137142996, 3.754408661907416]
  if (q0 < 0.02425) {
    const q = Math.sqrt(-2 * Math.log(q0))
    return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
  }
  if (q0 > 1 - 0.02425) {
    const q = Math.sqrt(-2 * Math.log(1 - q0))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
  }
  const q = q0 - 0.5
  const r = q * q
  return ((((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q) / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)
}
