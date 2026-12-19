// Loads the signed-in person and the auth config at the app's root and
// keeps them current for `useAuth` (AuthContext.ts).

import { useEffect, useState, useCallback, type ReactNode } from 'react'
import { type User, type AuthConfig, fetchCurrentUser, fetchAuthConfig, startLogin, logout as doLogout } from '../api/auth'
import { bindChatDrafts, clearChatDrafts } from '../store/chatDrafts'
import { useAgentPrefsStore, migrateAgentPrefsToUser } from '../store/agentPrefsStore'
import { migrateAudioPrefsToUser } from '../store/audioPrefsStore'
import { saveAllDocumentPanes, useDocumentPaneStore } from '../store/documentPaneStore'
import { setWakeDiag } from '../audio/wakeDiag'
import { clearShareConfirm } from '../lib/shareConfirm'
import { clearReadMarks } from '../lib/chat/readMarks'
import { logError } from '../lib/debug/log'
import { AuthContext } from './AuthContext'

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null)
  const [authConfig, setAuthConfig] = useState<AuthConfig | null>(null)
  const [loading, setLoading] = useState(true)
  const [loginError, setLoginError] = useState<string | null>(null)

  useEffect(() => {
    // Load auth config and current user in parallel
    Promise.all([fetchAuthConfig(), fetchCurrentUser()])
      .then(([cfg, u]) => {
        setAuthConfig(cfg)
        // The document pane's stored ids name their owner's files: another
        // person's are dropped before any chat page renders them.
        if (u?.sub) useDocumentPaneStore.getState().setOwner(u.sub)
        setUser(u)
        // Per-user isolation for persisted localStorage stores: wipe drafts
        // + sticky prefs when the booting user differs from what was last
        // persisted on this machine (shared/family device case). agentPrefs
        // self-checks via its __user_sub field. The chat drafts are stored
        // under their person and load before any chat page renders; the one
        // record of an earlier version names nobody, so the same signal
        // decides whose it is.
        if (u?.sub) {
          const prevAgentSub = useAgentPrefsStore.getState().__user_sub
          if (prevAgentSub && prevAgentSub !== u.sub) clearChatDrafts()
          bindChatDrafts(u.sub)
          migrateAgentPrefsToUser(u.sub)
          migrateAudioPrefsToUser(u.sub)
        }
      })
      .catch((e: unknown) => logError('[auth] boot failed:', e))
      .finally(() => setLoading(false))
  }, [])

  // Bypass mode's start: a refusal (the SSO start bound's 429, a provider
  // the server cannot reach) is the person's to read, never a console line;
  // RequireAuth shows it and stops asking until they try again.
  const login = useCallback(() => {
    startLogin().catch((e: unknown) => {
      setLoginError(e instanceof Error && e.message ? e.message : 'Could not start the sign-in.')
    })
  }, [])

  // Re-fetch /auth/me and swap the snapshot in place. The user object is
  // otherwise loaded ONCE at app mount, so any mutation that changes the
  // CURRENT user's server-side profile must call this or the change is
  // invisible until a page reload — e.g. creating an agent assigns the
  // creator as its manager, and `user.agent_roles` drives the
  // Remote Machines settings tab and the per-agent role gates.
  // Keeps the existing snapshot on failure: never null out a logged-in
  // user over a transient refetch error.
  const refreshUser = useCallback(async () => {
    const u = await fetchCurrentUser()
    if (u) setUser(u)
  }, [])

  const logout = useCallback(() => {
    // Clear persisted drafts + sticky prefs so the next user on a shared
    // machine doesn't inherit them. Theme stays (display preference).
    try { clearChatDrafts() } catch { /* ignore */ }
    try { useAgentPrefsStore.persist.clearStorage() } catch { /* ignore */ }
    // The document pane's per-chat ids name the previous person's files.
    try { useDocumentPaneStore.persist.clearStorage() } catch { /* ignore */ }
    // The wake-word diagnostics recorder is a per-tab switch: it ends with
    // the session, never with the next user's sign-in.
    try { setWakeDiag(false) } catch { /* ignore */ }
    // A share waiting on an identity-provider confirm belongs to this
    // account alone.
    clearShareConfirm()
    // A read mark held for the next socket is this person's.
    clearReadMarks()
    // The open documents save first: the sign-out ends their editors' passes.
    void saveAllDocumentPanes().finally(doLogout)
  }, [])

  return (
    <AuthContext.Provider value={{ user, loading, authConfig, loginError, login, logout, setUser, refreshUser }}>
      {children}
    </AuthContext.Provider>
  )
}
