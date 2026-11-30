import './agents.css'
import { useState } from 'react'
import { ViewVisible } from '../hooks'
import { AgentsPage } from './AgentsPage'
import { SkillsPage } from './SkillsPage'

type Tab = 'agents' | 'skills'

/**
 * Agent management. It stays mounted once opened so the tab, selections and reading positions
 * survive switching to projects; hidden parts stop polling.
 */
export function AgentWorkspace({ visible }: { visible: boolean }) {
  const [tab, setTab] = useState<Tab>('agents')
  const shown = (name: Tab) => visible && tab === name
  return (
    <main className="agent-workspace" hidden={!visible}>
      <section className="agent-mast pane">
        <div className="agent-mast-mark" aria-hidden="true">✦</div>
        <h1>Agent 管理</h1>
        <nav aria-label="管理目录">
          <button type="button" aria-pressed={tab === 'agents'} onClick={() => setTab('agents')}>专业 Agent</button>
          <button type="button" aria-pressed={tab === 'skills'} onClick={() => setTab('skills')}>技能库</button>
        </nav>
      </section>
      <ViewVisible.Provider value={shown('agents')}><AgentsPage visible={shown('agents')} /></ViewVisible.Provider>
      <ViewVisible.Provider value={shown('skills')}><SkillsPage visible={shown('skills')} /></ViewVisible.Provider>
    </main>
  )
}
