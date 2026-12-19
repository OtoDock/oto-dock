import { lazy, Suspense, useEffect } from 'react'
// The handler the shell calls with a held otodock:// link must exist before
// dashboardReady below: the forms import this module lazily, so a page the
// app recreated while the person consented would otherwise have none.
import './lib/oauth'
import AppToastHost from './components/AppToastHost'
import DialogsHost from './components/ui/DialogsHost'
import ToastViewport from './components/ui/Toast'
import { BrowserRouter, Routes, Route, Navigate, useLocation, useNavigate } from 'react-router-dom'
import Layout from './components/Layout'
import AgentLayout from './components/AgentLayout'
import RequireAuth from './components/RequireAuth'
import RequireRole from './components/RequireRole'
import RouteBoundary from './components/RouteBoundary'
import AgentGuard from './components/AgentGuard'
import DefaultAgentRedirect from './components/DefaultAgentRedirect'
import AuthCallback from './pages/AuthCallback'
import RunRedirect from './pages/RunRedirect'
import UserSettings, {
  GeneralSection, IntegrationsSection, RemoteMachinesSection, AiEnginesSection, AudioSection,
  UsageRoute, UnknownSection,
} from './pages/UserSettings'
import HistoryTrail from './components/settings/HistoryTrail'
import TabTitle from './components/common/TabTitle'
import AppPage from './pages/apps/AppPage'
import AgentOverview from './pages/agent/AgentOverview'
import AgentChat from './pages/agent/AgentChat'
import AgentSchedules from './pages/agent/AgentSchedules'
import AgentTriggers from './pages/agent/AgentTriggers'
import AgentNotifications from './pages/agent/AgentNotifications'
import AgentMeetings from './pages/agent/AgentMeetings'
import AgentConversations from './pages/agent/AgentConversations'
import ConversationView from './pages/ConversationView'
import AgentMcps from './pages/agent/AgentMcps'
import AgentSkills from './pages/agent/AgentSkills'
import AgentApps from './pages/agent/AgentApps'
import AgentConfig from './pages/agent/AgentConfig'
import AgentChecks from './pages/agent/AgentChecks'
import ChangePassword from './pages/ChangePassword'
import ResetPassword from './pages/ResetPassword'
import AcceptInvite from './pages/AcceptInvite'
import Setup2FA from './pages/Setup2FA'
import NativePasskey from './pages/NativePasskey'
import { callNative } from './lib/nativeBridge'

// The agents page carries three.js (the 3D company map) — the app's first
// lazy route, so the 3D chunk never taxes the initial load. Stale-chunk
// recovery already exists (vite:preloadError handler in main.tsx).
const AgentsPage = lazy(() => import('./pages/AgentsPage'))

// Every route inside the admin Layout is admin-only and loads when first
// opened; Layout holds the Suspense boundary, so the sidebar stays put while
// a page's chunk arrives. The chat route stays eager: it is the landing
// screen, and a fetch in front of it would move the cost, not remove it.
const Overview = lazy(() => import('./pages/Overview'))
const Schedules = lazy(() => import('./pages/Schedules'))
const Triggers = lazy(() => import('./pages/Triggers'))
const History = lazy(() => import('./pages/History'))
const UsersPage = lazy(() => import('./pages/admin/UsersPage'))
const UsagePage = lazy(() => import('./pages/admin/UsagePage'))
const McpServersPage = lazy(() => import('./pages/admin/McpServersPage'))
const CommunityAppsPage = lazy(() => import('./pages/admin/CommunityAppsPage'))
const McpRequestsPage = lazy(() => import('./pages/admin/McpRequestsPage'))
const SkillsPage = lazy(() => import('./pages/admin/SkillsPage'))
const PlatformPage = lazy(() => import('./pages/admin/PlatformPage'))
const NotificationsPage = lazy(() => import('./pages/admin/NotificationsPage'))
const MeetingsPage = lazy(() => import('./pages/admin/MeetingsPage'))
const RemoteMachinesPage = lazy(() => import('./pages/admin/RemoteMachinesPage'))
const SharesPage = lazy(() => import('./pages/admin/SharesPage'))
const ReportsPage = lazy(() => import('./pages/admin/ReportsPage'))
const SharedChatPage = lazy(() => import('./pages/SharedChatPage'))

/**
 * Ensures back button works on secondary pages (settings, agents, admin).
 *
 * When a secondary page is loaded fresh (direct URL, app restore, page refresh),
 * there's no prior history entry — back would exit the platform. This guard
 * injects the root path into history behind the current page so back navigates
 * to the chat page (via DefaultAgentRedirect) instead of exiting.
 */
function NavigationGuard() {
  const location = useLocation()
  const navigate = useNavigate()

  useEffect(() => {
    // location.key === 'default' means direct URL load, not navigated from within the app
    if (
      location.key === 'default' &&
      location.pathname !== '/' &&
      location.pathname !== '/auth/callback' &&
      location.pathname !== '/change-password' &&
      location.pathname !== '/reset-password' &&
      location.pathname !== '/accept-invite' &&
      location.pathname !== '/setup-2fa' &&
      location.pathname !== '/native-passkey' &&
      !location.pathname.startsWith('/chat/') &&
      !location.pathname.startsWith('/apps/') &&
      !location.pathname.startsWith('/shared/')
    ) {
      const returnTo = location.pathname + location.search
      navigate('/', { replace: true })
      navigate(returnTo)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  return null
}

export default function App() {
  useEffect(() => {
    // Signal native that the SPA has mounted, so it can deliver any OAuth deep
    // link it is holding for this installation (see MainActivity.dashboardReady).
    callNative('dashboardReady')
  }, [])

  return (
    <BrowserRouter>
      <NavigationGuard />
      {/* Records the tab's history for the settings areas' back and Back to
          Chat; after the guard, so a cold load records the guard's entry. */}
      <HistoryTrail />
      {/* The tab's title, from the route and the names the pages loaded. */}
      <TabTitle />
      <ToastViewport />
      <AppToastHost />
      <DialogsHost />
      <Routes>
        {/* Public routes — no auth required */}
        <Route path="/auth/callback" element={<AuthCallback />} />
        <Route path="/reset-password" element={<ResetPassword />} />
        <Route path="/accept-invite" element={<AcceptInvite />} />
        <Route path="/native-passkey" element={<NativePasskey />} />

        {/* All other routes require auth */}
        <Route element={<RequireAuth />}>
          {/* Force password change / 2FA enrollment (exempt from setup guard) */}
          <Route path="change-password" element={<ChangePassword />} />
          <Route path="setup-2fa" element={<Setup2FA />} />
          {/* A crash in one page shows its card, never a blank app. */}
          <Route element={<RouteBoundary />}>
          {/* Landing page: redirect to default agent chat */}
          <Route index element={<DefaultAgentRedirect />} />

          {/* Chat routes (standalone, no AgentLayout) */}
          <Route path="chat/:name" element={<AgentGuard />}>
            <Route index element={<AgentChat />} />
            <Route path=":chatId" element={<AgentChat />} />
          </Route>

          {/* User settings: one route per section; the index shows General on
              a desktop and the section list on a phone. */}
          <Route path="user-settings" element={<UserSettings />}>
            <Route index element={<GeneralSection />} />
            <Route path="general" element={<GeneralSection />} />
            <Route path="integrations" element={<IntegrationsSection />} />
            <Route path="remote-machines" element={<RemoteMachinesSection />} />
            <Route path="ai-engines" element={<AiEnginesSection />} />
            <Route path="audio" element={<AudioSection />} />
            <Route path="usage" element={<UsageRoute />} />
            <Route path="*" element={<UnknownSection />} />
          </Route>

          {/* One app, full screen: the menu's "Open full screen", app
              navigation, notification taps */}
          <Route path="apps/:appId" element={<AppPage />} />
          {/* A chat shared with the viewer, as a read-only snapshot. */}
          <Route path="shared/:shareId" element={<SharedChatPage />} />

          {/* Agent selector */}
          <Route
            path="agents"
            element={
              <Suspense fallback={<div className="min-h-screen bg-surface-page" />}>
                <AgentsPage />
              </Suspense>
            }
          />

          {/* Per-agent management (no Chat tab) */}
          <Route path="agents/:name" element={<AgentGuard />}>
            <Route element={<AgentLayout />}>
              <Route index element={<AgentOverview />} />
              <Route path="overview" element={<AgentOverview />} />
              <Route path="scheduled-tasks" element={<AgentSchedules />} />
              <Route path="config" element={<AgentConfig />} />
              <Route path="checks" element={<AgentChecks />} />
              <Route path="mcps" element={<AgentMcps />} />
              <Route path="skills" element={<AgentSkills />} />
              <Route path="apps" element={<AgentApps />} />
              <Route path="triggers" element={<AgentTriggers />} />
              <Route path="notifications" element={<AgentNotifications />} />
              <Route path="meetings" element={<AgentMeetings />} />
              <Route path="conversations" element={<AgentConversations />} />
            </Route>
          </Route>

          {/* Admin: global views + user management (admin only) */}
          <Route path="admin" element={<RequireRole minRole="admin" />}>
            <Route element={<Layout />}>
              <Route index element={<Overview />} />
              <Route path="overview" element={<Overview />} />
              <Route path="scheduled-tasks" element={<Schedules />} />
              <Route path="triggers" element={<Triggers />} />
              <Route path="notifications" element={<NotificationsPage />} />
              <Route path="task-history" element={<History />} />
              <Route path="meetings" element={<MeetingsPage />} />
              <Route path="users" element={<UsersPage />} />
              <Route path="usage" element={<UsagePage />} />
              <Route path="mcp-servers" element={<McpServersPage />} />
              <Route path="community-apps" element={<CommunityAppsPage />} />
              <Route path="skills" element={<SkillsPage />} />
              <Route path="mcp-requests" element={<McpRequestsPage />} />
              <Route path="remote-machines" element={<RemoteMachinesPage />} />
              <Route path="shares" element={<SharesPage />} />
              <Route path="reports" element={<ReportsPage />} />
              <Route path="platform" element={<PlatformPage />} />
            </Route>
          </Route>

          {/* Old run deep links resolve to the chat page (task mode on) */}
          <Route path="runs/:runId" element={<RunRedirect />} />
          <Route path="conversations/:chatId" element={<ConversationView />} />
          </Route>{/* end RouteBoundary */}
        </Route>

        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </BrowserRouter>
  )
}
