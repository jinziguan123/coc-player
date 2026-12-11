// —— 共享数据契约（后端产出 msg.metadata.dice）与 dice-box 预定结果 notation 映射 ——
// 独立于组件文件，便于单独复用/测试，也让 DiceRoller.tsx 保持「只导出组件」以支持 Fast Refresh。

// 技能/属性检定（CoC d100）
export interface DiceCheck {
  kind: 'check'
  result: number
  tens: number[]        // 所有掷出的十位（奖励/惩罚骰会有多个），每个 ∈ {0,10,...,90}
  tens_kept: number     // 采用的十位
  units: number         // 个位 0..9
  bonus?: number
  penalty?: number
  /** 这些奖惩骰**因何而来**：KP 判的理由、或战斗几何算出的（超程/掩体/抵近/瞄准）。
   *  后端 dice_runtime._check_dice_detail 产出；旧事件没有这个字段。 */
  modifiers?: DiceModifier[]
}
/** 一条奖惩骰的来由。 */
export interface DiceModifier {
  kind: 'bonus' | 'penalty'
  n: number
  reason: string
}
// 骰池（SAN 损失 / 伤害 NdM+K）
export interface DicePool {
  kind: 'pool'
  notation?: string
  dice: { sides: number; value: number }[]
  modifier?: number
  total?: number
}
export type DiceSpec = DiceCheck | DicePool

// 奖励/惩罚骰的呈现说明：本次 d100 检定是否掷了额外的十位骰，取更有利/更不利者。
// 供 3D 投掷覆盖层与结果卡「单独标出奖励/惩罚骰、并展示采用的十位与最终结果」。
export interface CheckCaption {
  kind: 'bonus' | 'penalty'
  title: string       // 「奖励骰 ×1」「惩罚骰 ×2」
  rule: string        // 「多掷的十位取更有利者」/「…更不利者」
  breakdown: string   // 「十位 00/30 → 采用 00 · 个位 5」
  result: number      // 最终 d100 点数
  /** 凭什么加的，如 ["抵近射击", "目标有半掩体遮挡"]。后端没给理由时为空数组。 */
  reasons: string[]
}

// d100 十位面文本：值 0 即“00”面（按个位可为 100 或 0X），原样显示 "00"。
function tensFace(tens: number): string {
  return tens === 0 ? '00' : String(tens)
}

/** 若本次 check 含奖励/惩罚骰则给出呈现说明，否则 null（普通检定/骰池不标注）。纯函数，便于单测。 */
export function buildCheckCaption(spec: DiceSpec): CheckCaption | null {
  if (spec.kind !== 'check') return null
  const bonus = spec.bonus || 0
  const penalty = spec.penalty || 0
  if (bonus <= 0 && penalty <= 0) return null
  const isBonus = bonus > 0
  const count = isBonus ? bonus : penalty
  const tensList = spec.tens && spec.tens.length > 0 ? spec.tens : [spec.tens_kept]
  // 只取与最终净效果同向的那些来由：奖惩骰互相抵消，若净结果是惩罚，把「抵近射击 +1」
  // 也列出来会让玩家算不明白这一掷到底怎么了。
  const reasons = (spec.modifiers || [])
    .filter((m) => m.kind === (isBonus ? 'bonus' : 'penalty') && m.reason)
    .map((m) => m.reason)
  return {
    kind: isBonus ? 'bonus' : 'penalty',
    title: `${isBonus ? '奖励骰' : '惩罚骰'} ×${count}`,
    reasons,
    rule: isBonus ? '多掷的十位取更有利者' : '多掷的十位取更不利者',
    breakdown: `十位 ${tensList.map(tensFace).join('/')} → 采用 ${tensFace(spec.tens_kept)} · 个位 ${spec.units}`,
    result: spec.result,
  }
}

// CoC 十位 d100：面为 10..90,00。tens 值 0（即“00”面）对应预定结果 100。
function tensToNotationValue(tens: number): number {
  return tens === 0 ? 100 : tens
}
// CoC 个位 d10：面为 1..9,0。units 0（即“0”面）对应预定结果 10。
function unitsToNotationValue(units: number): number {
  return units === 0 ? 10 : units
}

// 把契约里的骰子规格映射为 dice-box 预定结果 notation。
// **关键**：dice-box-threejs 的 parseNotation 按**第一个 `@`** 切分——`@` 之前是全部骰子、
// 之后是所有预定值（逗号分隔，按骰子出现顺序消费）。因此复合骰必须是
// 「所有骰子段用 + 连接 + 单个 @ + 全部值」：如 `1d100+1d10@40,2`、`2d6+1d8@4,5,3`。
// 早先误写成 `1d100@40+1d10@2`（多个 @）会让解析在第一个 @ 处截断、只剩一颗骰子。
// check → 十位 d100（奖励/惩罚骰可多颗）+ 个位 d10；pool → 各面数骰子落在各自 value。
export function specToNotation(spec: DiceSpec): string {
  if (spec.kind === 'check') {
    const tens = spec.tens && spec.tens.length > 0 ? spec.tens : [spec.tens_kept]
    const dicePart = `${tens.length}d100+1d10`
    const values = [...tens.map(tensToNotationValue), unitsToNotationValue(spec.units)]
    return `${dicePart}@${values.join(',')}`
  }
  // pool：按面数分组成骰子段（用 + 连接），所有值汇成末尾单个 @ 列表（顺序与骰子段一致）。
  const bySides = new Map<number, number[]>()
  for (const d of spec.dice) {
    const arr = bySides.get(d.sides) || []
    arr.push(d.value)
    bySides.set(d.sides, arr)
  }
  const diceParts: string[] = []
  const values: number[] = []
  for (const [sides, vals] of bySides) {
    diceParts.push(`${vals.length}d${sides}`)
    values.push(...vals)
  }
  return `${diceParts.join('+')}@${values.join(',')}`
}

/**
 * 从一条 dice 事件的 metadata 里取出**按顺序要播的每一段骰**。
 *
 * 多数检定只有一段（`metadata.dice`）。理智检定是两段：先掷 d100 判成败
 * （明细在 `metadata.check_dice`），再按结果掷 SAN 损失（`metadata.dice`）。
 *
 * 此前动画只读 `dice`，于是理智检定**从来没播过 d100 判定那一段**——玩家看到的
 * 是一颗六面骰（损失骰），而判成败的那次投掷凭空消失了。更容易让人误会的是：
 * 检定成功且损失是固定值（如 SAN −1）时，`dice` 是个空骰池，那次连骰子都没有，
 * 于是同一批检定里成功的人和失败的人看到的动画完全不同。
 */
export function diceSpecsOf(metadata: Record<string, unknown> | undefined): DiceSpec[] {
  if (!metadata) return []
  const out: DiceSpec[] = []
  const check = metadata.check_dice as DiceSpec | undefined
  if (hasDiceToRoll(check)) out.push(check as DiceSpec)
  const main = metadata.dice as DiceSpec | undefined
  // 固定损失（不掷骰）落成一个空骰池，别为它播一次空动画。
  if (hasDiceToRoll(main)) out.push(main as DiceSpec)
  return out
}

// dice-box-threejs 原生支持的 3D 多面体/硬币面数（含 d2、d3、d4、d6、d8、d10、d12、d20、d100）。
// 非常规面数（如 1d5、1d7、1d50）没有对应 3D 模型，直接跳过动画，避免干等 2.5s 兜底超时。
const SUPPORTED_3D_SIDES = new Set([2, 3, 4, 6, 8, 10, 12, 20, 100])

function hasDiceToRoll(spec: DiceSpec | undefined): boolean {
  if (!spec) return false
  if (spec.kind === 'pool') {
    return (spec.dice?.length ?? 0) > 0 && spec.dice.every((d) => SUPPORTED_3D_SIDES.has(d.sides))
  }
  return true
}
