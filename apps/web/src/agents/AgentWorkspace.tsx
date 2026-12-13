import './agents.css'
import { ViewVisible } from '../hooks'
import { AgentsPage } from './AgentsPage'

/** Keep selections and reading positions when returning from projects, and pause polling while hidden. */
export function AgentWorkspace({ visible }: { visible: boolean }) {
  return (
    <main className="agent-workspace" hidden={!visible}>
      <section className="agent-mast pane">
        <div className="agent-mast-mark" aria-hidden="true">✦</div>
        <h1>Agent 管理</h1>
        <span className="agent-subtle">选择岗位，配置模型或查看会话</span>
      </section>
      <ViewVisible.Provider value={visible}><AgentsPage visible={visible} /></ViewVisible.Provider>
    </main>
  )
}
