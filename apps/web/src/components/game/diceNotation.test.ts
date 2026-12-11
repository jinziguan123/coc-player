import { describe, expect, it } from 'vitest'
import { buildCheckCaption, diceSpecsOf, specToNotation, type DiceCheck, type DiceSpec } from './diceNotation'

// 基础 check 骰规格工厂（无奖惩，单十位）。
function check(over: Partial<DiceCheck>): DiceCheck {
  return { kind: 'check', result: 35, tens: [30], tens_kept: 30, units: 5, ...over }
}

describe('buildCheckCaption', () => {
  it('普通检定（无奖惩骰）不标注', () => {
    expect(buildCheckCaption(check({}))).toBeNull()
  })

  it('骰池不标注', () => {
    expect(buildCheckCaption({ kind: 'pool', dice: [{ sides: 6, value: 4 }] })).toBeNull()
  })

  it('奖励骰：标出取更有利的十位、列出全部十位与最终结果', () => {
    const cap = buildCheckCaption(check({ bonus: 1, tens: [30, 70], tens_kept: 30, result: 35 }))
    expect(cap).not.toBeNull()
    expect(cap!.kind).toBe('bonus')
    expect(cap!.title).toBe('奖励骰 ×1')
    expect(cap!.rule).toContain('更有利')
    expect(cap!.breakdown).toBe('十位 30/70 → 采用 30 · 个位 5')
    expect(cap!.result).toBe(35)
  })

  it('惩罚骰：取更不利的十位；多颗计数正确', () => {
    const cap = buildCheckCaption(check({ penalty: 2, tens: [10, 40, 90], tens_kept: 90, units: 3, result: 93 }))
    expect(cap!.kind).toBe('penalty')
    expect(cap!.title).toBe('惩罚骰 ×2')
    expect(cap!.rule).toContain('更不利')
    expect(cap!.breakdown).toBe('十位 10/40/90 → 采用 90 · 个位 3')
    expect(cap!.result).toBe(93)
  })

  it('“00”十位面原样显示为 00', () => {
    const cap = buildCheckCaption(check({ bonus: 1, tens: [0, 30], tens_kept: 0, units: 5, result: 5 }))
    expect(cap!.breakdown).toBe('十位 00/30 → 采用 00 · 个位 5')
  })
})

describe('specToNotation（奖惩骰多十位一并投掷）', () => {
  it('奖励骰把多颗十位与个位串成单个 @ 列表', () => {
    // tens=[30,70] → 2d100+1d10@30,70,5
    expect(specToNotation(check({ bonus: 1, tens: [30, 70], units: 5 }))).toBe('2d100+1d10@30,70,5')
  })
})

describe('diceSpecsOf：一条事件要播哪几段骰', () => {
  const d100: DiceSpec = {
    kind: 'check', result: 73, tens: [70], tens_kept: 70, units: 3, bonus: 0, penalty: 0,
  }
  const pool = (values: number[]): DiceSpec => ({
    kind: 'pool',
    notation: `${values.length}d6`,
    dice: values.map((value) => ({ sides: 6, value })),
    modifier: 0,
    total: values.reduce((a, b) => a + b, 0),
  })

  it('理智检定失败：先播 d100 判成败，再播损失骰', () => {
    // 此前只播后者，判成败那次投掷凭空消失
    const specs = diceSpecsOf({ check_dice: d100, dice: pool([6]) })
    expect(specs.map((s) => s.kind)).toEqual(['check', 'pool'])
  })

  it('理智检定成功且固定损失：只播 d100，不为空骰池播一次空动画', () => {
    // 固定损失（SAN −1）落成一个空骰池。此前这里没有任何东西可播，
    // 于是同一批检定里成功的人干脆看不到动画、失败的人只看到六面骰。
    const specs = diceSpecsOf({
      check_dice: d100,
      dice: { kind: 'pool', notation: '0', dice: [], modifier: 1, total: 1 },
    })
    expect(specs.map((s) => s.kind)).toEqual(['check'])
  })

  it('普通技能检定只有一段', () => {
    expect(diceSpecsOf({ dice: d100 }).map((s) => s.kind)).toEqual(['check'])
  })

  it('KP 自定义骰池只有一段', () => {
    expect(diceSpecsOf({ dice: pool([4, 5]) }).map((s) => s.kind)).toEqual(['pool'])
  })

  it('1d2 自定义随机决定骰支持原生 3D 投掷，并映射为 1d2@<结果>', () => {
    const d2: DiceSpec = {
      kind: 'pool', notation: '1d2', dice: [{ sides: 2, value: 1 }], modifier: 0, total: 1,
    }
    expect(diceSpecsOf({ dice: d2 })).toEqual([d2])
    expect(specToNotation(d2)).toBe('1d2@1')
  })

  it('3D 引擎不支持的面数（如 1d7）跳过动画避免超时，直接展示结果卡', () => {
    const d7: DiceSpec = {
      kind: 'pool', notation: '1d7', dice: [{ sides: 7, value: 4 }], modifier: 0, total: 4,
    }
    expect(diceSpecsOf({ dice: d7 })).toEqual([])
  })

  it('没有骰子数据时不播（旧事件、暗投）', () => {
    expect(diceSpecsOf(undefined)).toEqual([])
    expect(diceSpecsOf({})).toEqual([])
    expect(diceSpecsOf({ blind: true })).toEqual([])
  })
})

describe('奖惩骰理由', () => {
  const base = { kind: 'check' as const, result: 35, tens: [30, 60], tens_kept: 30, units: 5 }

  it('把同向的来由列进 caption', () => {
    const cap = buildCheckCaption({
      ...base, penalty: 1,
      modifiers: [{ kind: 'penalty', n: 1, reason: '目标有半掩体遮挡' }],
    })
    expect(cap?.reasons).toEqual(['目标有半掩体遮挡'])
  })

  it('多条来由都列出来（战斗几何可能同时超程 + 掩体）', () => {
    const cap = buildCheckCaption({
      ...base, penalty: 2,
      modifiers: [
        { kind: 'penalty', n: 1, reason: '超出武器基础射程' },
        { kind: 'penalty', n: 1, reason: '目标有半掩体遮挡' },
      ],
    })
    expect(cap?.reasons).toEqual(['超出武器基础射程', '目标有半掩体遮挡'])
  })

  it('只列与最终净效果同向的来由', () => {
    // 抵近 +1 与掩体 -1 抵消后净剩惩罚：把「抵近射击」也列出来，玩家会算不明白这一掷怎么了
    const cap = buildCheckCaption({
      ...base, penalty: 1,
      modifiers: [
        { kind: 'bonus', n: 1, reason: '抵近射击' },
        { kind: 'penalty', n: 2, reason: '目标有半掩体遮挡' },
      ],
    })
    expect(cap?.kind).toBe('penalty')
    expect(cap?.reasons).toEqual(['目标有半掩体遮挡'])
  })

  it('后端没给理由时是空数组，标注照常显示数量', () => {
    const cap = buildCheckCaption({ ...base, penalty: 1 })
    expect(cap?.title).toBe('惩罚骰 ×1')
    expect(cap?.reasons).toEqual([])
  })

  it('没有奖惩骰仍然不标注', () => {
    expect(buildCheckCaption({ ...base, modifiers: [] })).toBeNull()
  })
})
