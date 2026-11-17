import { useCallback, useEffect, useState } from 'react'
import { toast } from 'sonner'
import { localApi } from '../../api/client'
import { Modal, ModalPresence } from '../../components/ui/modal'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { ApiKeyField } from './ApiKeyField'
import { ProfileRow } from './ProfileRow'
import { SquarePen, Trash2, Volume2 } from 'lucide-react'

export interface SpeechProfile {
  id: string
  name: string
  backend: 'deepseek' | 'openai'
  is_active: boolean
  base_url: string
  api_key: string
  model: string
  voice: string
  speed: number
}

type FormData = Omit<SpeechProfile, 'id' | 'is_active'>

const EMPTY_FORM: FormData = {
  name: '',
  backend: 'deepseek',
  base_url: '',
  api_key: '',
  model: '',
  voice: 'stella',
  speed: 1,
}

const DEEPSEEK_VOICES = [
  { id: 'stella', label: 'Stella（女声）' },
  { id: 'tide', label: 'Tide（男声）' },
]

const BACKEND_LABEL: Record<SpeechProfile['backend'], string> = {
  deepseek: 'DeepSeek',
  openai: 'OpenAI 兼容',
}

interface TestResult {
  success: boolean
  message: string
  latency_ms: number
}

/**
 * 朗读配置：与对话、生图模型并列的独立一套。
 *
 * 一条都不启用 = 用浏览器自带朗读（零配置、不花钱，但音色由系统决定）。
 * 服务端合成目前认两种协议：DeepSeek 自家的 /v1/tools/tts，以及 OpenAI 兼容的
 * /audio/speech——后者覆盖 OpenAI、各类中转和 Kokoro 这类本机开源 TTS。
 */
export function SpeechProfilePanel({ openCreateAt = 0 }: { openCreateAt?: number }) {
  const [profiles, setProfiles] = useState<SpeechProfile[]>([])
  const [loading, setLoading] = useState(true)
  const [editingId, setEditingId] = useState<string | null>(null)
  const [form, setForm] = useState<FormData>(EMPTY_FORM)
  const [saving, setSaving] = useState(false)
  const [testingId, setTestingId] = useState<string | null>(null)

  const fetchProfiles = useCallback(async () => {
    try {
      setProfiles(await localApi.get<SpeechProfile[]>('/settings/ai/speech-profiles'))
    } catch {
      toast.error('加载朗读配置失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void fetchProfiles()
  }, [fetchProfiles])

  const startCreate = () => {
    setEditingId('new')
    setForm(EMPTY_FORM)
  }

  const startEdit = (p: SpeechProfile) => {
    setEditingId(p.id)
    setForm({
      name: p.name,
      backend: p.backend === 'openai' ? 'openai' : 'deepseek',
      base_url: p.base_url || '',
      api_key: p.api_key || '',
      model: p.model || '',
      voice: p.voice || (p.backend === 'openai' ? '' : 'stella'),
      speed: p.speed || 1,
    })
  }

  const cancelEdit = () => {
    setEditingId(null)
    setForm(EMPTY_FORM)
  }

  const revealKey = async (): Promise<string> => {
    if (editingId && editingId !== 'new' && form.api_key.includes('****')) {
      const res = await localApi.get<{ api_key: string }>(
        `/settings/ai/speech-profiles/${editingId}/key`,
      )
      setForm((f) => ({ ...f, api_key: res.api_key }))
      return res.api_key
    }
    return form.api_key
  }

  const handleSave = async () => {
    if (!form.name.trim()) {
      toast.error('请输入配置名称')
      return
    }
    if (form.backend === 'openai' && !form.model.trim()) {
      toast.error('请填写朗读模型名')
      return
    }
    setSaving(true)
    try {
      if (editingId === 'new') {
        await localApi.post('/settings/ai/speech-profiles', form)
        toast.success('朗读配置已创建')
      } else {
        await localApi.put(`/settings/ai/speech-profiles/${editingId}`, form)
        toast.success('朗读配置已更新')
      }
      cancelEdit()
      await fetchProfiles()
    } catch (e) {
      toast.error(`保存失败: ${e instanceof Error ? e.message : '未知错误'}`)
    } finally {
      setSaving(false)
    }
  }

  const handleActivate = async (id: string) => {
    try {
      await localApi.post(`/settings/ai/speech-profiles/${id}/activate`)
      toast.success('已切换朗读配置')
      await fetchProfiles()
    } catch {
      toast.error('切换失败')
    }
  }

  const handleUseBrowser = async () => {
    try {
      await localApi.post('/settings/ai/speech-profiles/deactivate')
      toast.success('已改用浏览器自带朗读')
      await fetchProfiles()
    } catch {
      toast.error('切换失败')
    }
  }

  const handleDelete = async (id: string, name: string) => {
    if (!window.confirm(`确定要删除朗读配置「${name}」吗？`)) return
    try {
      await localApi.delete(`/settings/ai/speech-profiles/${id}`)
      toast.success('朗读配置已删除')
      if (editingId === id) cancelEdit()
      await fetchProfiles()
    } catch (e) {
      toast.error(`删除失败：${e instanceof Error ? e.message : '未知原因'}`)
    }
  }

  const handleTest = async (id: string) => {
    setTestingId(id)
    try {
      const result = await localApi.post<TestResult>(`/settings/ai/speech-profiles/${id}/test`)
      if (result.success) toast.success(`${result.message}（${result.latency_ms}ms）`)
      else toast.error(`朗读测试失败: ${result.message}`)
    } catch (e) {
      toast.error(`测试出错: ${e instanceof Error ? e.message : '未知错误'}`)
    } finally {
      setTestingId(null)
    }
  }

  useEffect(() => {
    if (openCreateAt > 0) startCreate()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openCreateAt])

  const active = profiles.find((p) => p.is_active)

  if (loading) return <p style={{ color: 'var(--color-text-secondary)' }}>加载中...</p>

  const label = (text: string) => (
    <label className="block text-sm font-semibold mb-1" style={{ fontSize: '0.85rem' }}>
      {text}
    </label>
  )

  return (
    <div>
      <div className="role-grid role-grid--single">
        <div className="role-card">
          <div className="role-card__head">
            <span className="role-card__label">朗读</span>
            <span className="role-card__who">{active ? active.name : '浏览器自带'}</span>
          </div>
          <p className="role-card__duty">点消息旁的朗读按钮，把旁白与台词读出来</p>
          <p className="role-card__foot">
            {active
              ? `${BACKEND_LABEL[active.backend]} · ${active.voice || '默认音色'}`
              : '不花钱、无需配置，音色由系统决定；配了服务端朗读后，合成失败也会退回这里'}
          </p>
        </div>
      </div>

      {profiles.length === 0 ? (
        <div className="card" style={{ marginBottom: '1rem' }}>
          <p className="text-xs" style={{ color: 'var(--color-text-secondary)', margin: 0 }}>
            还没有添加朗读服务，游戏中用浏览器自带朗读。想要更自然的声音，可以新增一个
            DeepSeek 或 OpenAI 兼容的朗读配置。
          </p>
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.4rem', marginBottom: '1rem' }}>
          {profiles.map((p) => (
            <ProfileRow
              key={p.id}
              name={p.name}
              highlighted={p.is_active}
              menuLabel={`${p.name} 的更多操作`}
              badges={
                <>
                  {p.is_active && <span className="role-badge">朗读</span>}
                  <span className="badge">{BACKEND_LABEL[p.backend] ?? p.backend}</span>
                </>
              }
              meta={<>
                {p.backend === 'openai' ? (p.model || '（未填模型名）') : 'tools/tts'}
                {' · '}{p.voice || '默认音色'}
                {p.base_url && <span className="profile-row__url"> · {p.base_url}</span>}
              </>}
              primary={p.is_active ? undefined : {
                label: '设为朗读',
                onClick: () => void handleActivate(p.id),
                disabled: editingId !== null,
                title: editingId !== null ? '先保存或取消正在编辑的配置' : undefined,
                ariaLabel: `让 ${p.name} 来朗读`,
              }}
              menuItems={[
                ...(editingId !== null ? [] : [{
                  label: '编辑', icon: <SquarePen size={12} />, onClick: () => startEdit(p),
                }]),
                {
                  label: testingId === p.id ? '测试中…' : '测试朗读',
                  icon: <Volume2 size={12} />,
                  onClick: () => void handleTest(p.id),
                  title: '真合成一句短话，确认这份配置能正常朗读',
                },
                ...(p.is_active ? [{
                  label: '改用浏览器朗读',
                  icon: <Volume2 size={12} />,
                  onClick: () => void handleUseBrowser(),
                  title: '停用服务端朗读（配置保留，随时切回）',
                }] : []),
                {
                  label: '删除', icon: <Trash2 size={12} />,
                  onClick: () => void handleDelete(p.id, p.name), separated: true,
                },
              ]}
            />
          ))}
        </div>
      )}

      <ModalPresence>
      {editingId !== null && (
        <Modal onClose={cancelEdit} widthClass="max-w-xl" padded panelClassName="modal-panel--form">
          <h3 className="card-title modal-form-title">
            {editingId === 'new' ? '新增朗读配置' : '编辑朗读配置'}
          </h3>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.85rem' }}>
            <div>
              {label('配置名称')}
              <input
                type="text"
                className="input w-full"
                placeholder="例如：DeepSeek 朗读"
                value={form.name}
                onChange={(e) => setForm({ ...form, name: e.target.value })}
              />
            </div>

            <div>
              {label('朗读服务')}
              <Select
                value={form.backend}
                onValueChange={(v) => {
                  const backend = v as SpeechProfile['backend']
                  // 两家音色名互不通用，切换时换成对方的默认值，免得把 stella 发给 OpenAI
                  setForm({ ...form, backend, voice: backend === 'deepseek' ? 'stella' : '' })
                }}
              >
                <SelectTrigger className="w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="deepseek">DeepSeek 朗读</SelectItem>
                  <SelectItem value="openai">OpenAI 兼容（含中转与本机 TTS）</SelectItem>
                </SelectContent>
              </Select>
            </div>

            {form.backend === 'deepseek' ? (
              <div>
                {label('音色')}
                <Select value={form.voice || 'stella'} onValueChange={(v) => setForm({ ...form, voice: v })}>
                  <SelectTrigger className="w-full">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {DEEPSEEK_VOICES.map((v) => (
                      <SelectItem key={v.id} value={v.id}>{v.label}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <p className="text-xs mt-1" style={{ color: 'var(--color-text-secondary)' }}>
                  DeepSeek 不支持调语速；按字符计费，中文一字算两个字符。内容审核较严，
                  过于血腥的段落可能被拒，届时自动改用浏览器朗读。
                </p>
              </div>
            ) : (
              <>
                <div>
                  {label('朗读模型')}
                  <input
                    className="input w-full"
                    placeholder="如 gpt-4o-mini-tts、tts-1、kokoro"
                    value={form.model}
                    onChange={(e) => setForm({ ...form, model: e.target.value })}
                  />
                </div>
                <div>
                  {label('音色')}
                  <input
                    className="input w-full"
                    placeholder="如 alloy、onyx；本机服务填它自己的音色名，留空用 alloy"
                    value={form.voice}
                    onChange={(e) => setForm({ ...form, voice: e.target.value })}
                  />
                </div>
                <div>
                  {label(`语速（${form.speed.toFixed(2)}×）`)}
                  <input
                    type="range"
                    min={0.5}
                    max={2}
                    step={0.05}
                    className="w-full"
                    value={form.speed}
                    onChange={(e) => setForm({ ...form, speed: Number(e.target.value) })}
                  />
                </div>
              </>
            )}

            <div>
              {label('服务地址')}
              <input
                className="input w-full"
                placeholder={form.backend === 'deepseek'
                  ? '留空则使用 https://api.deepseek.com'
                  : '留空则使用 OpenAI 官方地址；本机 Kokoro 一般是 http://127.0.0.1:8880/v1'}
                value={form.base_url}
                onChange={(e) => setForm({ ...form, base_url: e.target.value })}
              />
            </div>
            <ApiKeyField
              value={form.api_key}
              onChange={(v) => setForm({ ...form, api_key: v })}
              placeholder="sk-..."
              hint={form.backend === 'deepseek'
                ? '可以直接用对话模型那把 DeepSeek 密钥。'
                : '本机部署的 TTS 一般不需要密钥，留空即可。'}
              revealKey={revealKey}
            />
          </div>
          <div className="modal-form-actions" style={{ display: 'flex', gap: '0.5rem', marginTop: '0.85rem' }}>
            <button className="btn-primary" onClick={handleSave} disabled={saving}>
              {saving ? '保存中...' : '保存'}
            </button>
            <button className="btn-secondary" onClick={cancelEdit}>
              取消
            </button>
          </div>
        </Modal>
      )}
      </ModalPresence>
    </div>
  )
}
