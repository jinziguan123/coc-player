import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'

/**
 * 气泡内 markdown：保留加粗/斜体与段落换行（用 block span 避免 span 内嵌 p），
 * 防止多段 NPC 台词被压成无换行的字墙。
 */
export function InlineMd({ text }: { text: string }) {
  return (
    <ReactMarkdown
      remarkPlugins={[remarkGfm]}
      components={{ p: ({ children }) => <span className="inline-md-p">{children}</span> }}
    >
      {text}
    </ReactMarkdown>
  )
}
