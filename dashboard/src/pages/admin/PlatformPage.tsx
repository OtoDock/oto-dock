import { useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { ScrollableTabs } from '../../components/ScrollableTabs'
import { tabId, tabPanelId } from '../../components/ui/tabIds'
import { PAGE_TITLE } from '../../components/ui/classes'
import GeneralTab from './GeneralTab'
import ExecutionLayersTab from './ExecutionLayersTab'
import OtodockTab from './OtodockTab'
import SystemSettingsTab from './SystemSettingsTab'
import AudioTab from './AudioTab'
import PhoneServersTab from './PhoneServersTab'
import SecurityTab from './SecurityTab'

// ---------------------------------------------------------------------------
// Main page with tabs
// ---------------------------------------------------------------------------

type Tab = 'general' | 'execution-layers' | 'system' | 'otodock' | 'audio' | 'phone-servers' | 'security'

const SETUP_TABS: { id: Tab; label: string }[] = [
  { id: 'general', label: 'General' },
  { id: 'execution-layers', label: 'AI Engines' },
  { id: 'otodock', label: 'OtoDock' },
  { id: 'audio', label: 'Audio' },
  { id: 'phone-servers', label: 'Phone' },
  { id: 'security', label: 'Security' },
  { id: 'system', label: 'System Settings' },
]

const SETUP_IDS = 'setup'

function asTab(value: string | null): Tab | null {
  return SETUP_TABS.find((t) => t.id === value)?.id ?? null
}

export default function PlatformPage() {
  // ?tab= opens a tab (the forwarding banner links to Security).
  const [params] = useSearchParams()
  const asked = asTab(params.get('tab'))
  const [tab, setTab] = useState<Tab>(asked ?? 'general')
  const [asking, setAsking] = useState(asked)
  if (asking !== asked) {
    setAsking(asked)
    if (asked) setTab(asked)
  }

  return (
    <div className="max-w-3xl">
      <h2 className={`${PAGE_TITLE} mb-1`}>Setup</h2>
      <p className="text-sm text-tertiary mb-4">
        Configure your platform identity, AI engines, integrations, and policies.
      </p>

      {/* Horizontally scrollable tab bar — scales to any width / tab count. */}
      <div className="mb-5">
        <ScrollableTabs tabs={SETUP_TABS} active={tab} onChange={setTab} label="Setup sections" idBase={SETUP_IDS} />
      </div>

      {/* Tab content: the chosen tab's panel */}
      <div role="tabpanel" id={tabPanelId(SETUP_IDS, tab)} aria-labelledby={tabId(SETUP_IDS, tab)}>
        {tab === 'general' && <GeneralTab />}
        {tab === 'execution-layers' && <ExecutionLayersTab />}
        {tab === 'otodock' && <OtodockTab />}
        {tab === 'system' && <SystemSettingsTab />}
        {tab === 'audio' && <AudioTab />}
        {tab === 'phone-servers' && <PhoneServersTab />}
        {tab === 'security' && <SecurityTab />}
      </div>
    </div>
  )
}
