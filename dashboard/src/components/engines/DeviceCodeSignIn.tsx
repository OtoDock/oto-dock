/**
 * The one sign-in window of an engine whose login is a device code (Codex's
 * ChatGPT sign-in), for both AI Engines pages: Settings opens it for the
 * person's own account, Admin for the account the agents share. The page
 * names whose it is (`ownerType`); the server stores the account for the
 * person who signed in and answers whether the account is new; this window
 * only says what was stored when it is not what the page promised. Mounted
 * only while open: closing it unmounts
 * it, which stops the poll and the native sign-in flag, and `aliveRef` drops
 * every answer that lands after that.
 */

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'

import type { EngineDescriptor } from '../../api/engineDescriptor'
import {
  DEVICE_LOGIN,
  SIGN_IN_OWNER,
  type SignInOwner,
  type OpenAIFinish,
  type Subscription,
  accountEmail,
  alreadyConnectedMessage,
  reconnectNotice,
  useFinishOpenAIOAuth,
  useOpenAIOAuthStatus,
  useStartOpenAIOAuth,
} from '../../api/executionLayers'
import { useAuth } from '../../contexts/AuthContext'
import { accountLabel } from '../../lib/engines'
import { ApiError } from '../../lib/http/apiJson'
import { setNativeAuthInProgress } from '../../lib/nativeBridge'
import { isAdmin } from '../../lib/permissions'
import { ENGINE_SUBSCRIPTION_STATUS } from '../../lib/status/engineSubscription'
import { CopyButton } from '../CopyButton'
import { primaryPointerCoarse } from '../common/useInvokedForm'
import Button from '../ui/Button'
import Dialog from '../ui/Dialog'
import { detailSentence } from '../../lib/http/serverSentence'

/** How often the window asks whether the sign-in finished. */
const POLL_MS = 2000

/** What the stored row says that the page did not promise, or null: a
 *  renewed row that is disabled, or an account already connected (but for
 *  Settings' Reconnect, which asked for that renewal), and on Admin one the
 *  agents do not share. */
function storedNotice({ subscription: sub, created }: OpenAIFinish, ownerType: SignInOwner, reconnecting: boolean): string | null {
  if (sub.status === ENGINE_SUBSCRIPTION_STATUS.DISABLED) {
    return 'Its login was refreshed. The account is still disabled.'
  }
  if (created || reconnecting) return null
  const said = alreadyConnectedMessage(accountEmail(sub.oauth_email), false)
  return ownerType === SIGN_IN_OWNER.PLATFORM && !sub.contribute_platform
    ? `${said} Your agents do not use it. To share it, tick Shared with agents on its row in Settings, AI Engines.`
    : said
}

export default function DeviceCodeSignIn({ engine, ownerType, reconnect = null, adding = false, onClose }: {
  engine: EngineDescriptor
  ownerType: SignInOwner
  /** Settings' Reconnect: the row the person pressed it on. */
  reconnect?: Subscription | null
  adding?: boolean
  onClose: () => void
}) {
  const { user } = useAuth()
  const account = accountLabel(engine)
  const start = useStartOpenAIOAuth()
  const checkStatus = useOpenAIOAuthStatus()
  const finish = useFinishOpenAIOAuth()
  const [step, setStep] = useState<'start' | 'code' | 'notice'>('start')
  const [userCode, setUserCode] = useState('')
  const [authUrl, setAuthUrl] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  // Nothing closes the window while the finish stores the account. A start
  // may hang: Cancel stays, and the liveness guard drops its late answer.
  const busy = finish.isPending
  const startRef = useRef<HTMLButtonElement>(null)
  const stepRef = useRef<HTMLDivElement>(null)

  const aliveRef = useRef(true)
  // A status call slower than the poll's period must not overlap the next:
  // two "completed" answers would finish twice.
  const pollingRef = useRef(false)
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null)
  const stopPoll = useCallback(() => {
    if (pollRef.current) {
      clearInterval(pollRef.current)
      pollRef.current = null
    }
  }, [])
  useEffect(() => {
    aliveRef.current = true
    return () => {
      aliveRef.current = false
      stopPoll()
    }
  }, [stopPoll])

  // No install switch while a code is out: the step would be lost.
  useEffect(() => {
    setNativeAuthInProgress(step === 'code')
    return () => setNativeAuthInProgress(false)
  }, [step])

  // A step change unmounts the control that held the focus: give it to the
  // new step's button.
  useLayoutEffect(() => {
    const el = stepRef.current
    const active = document.activeElement
    if (!el || (el.contains(active) && active !== el)) return
    const field = primaryPointerCoarse() ? null : el.querySelector<HTMLElement>('input:not([disabled])')
    const target = field ?? el.querySelector<HTMLElement>('button:not([disabled])') ?? el
    target.focus({ preventScroll: true })
  }, [step])

  // The account is stored: close, unless what was stored is not what the
  // page promised (Settings' Reconnect landed on another row, the row is
  // disabled, or the sign-in renewed an account already connected).
  const stored = (fin: OpenAIFinish) => {
    const said = reconnectNotice(reconnect, fin.subscription, fin.created)
      ?? storedNotice(fin, ownerType, !!reconnect)
    if (!said) {
      onClose()
      return
    }
    setNotice(said)
    setStep('notice')
  }

  const handleStart = async () => {
    setError('')
    setNotice('')
    try {
      const result = await start.mutateAsync({ layer: engine.name, ownerType })
      if (!aliveRef.current) return
      setAuthUrl(result.url)
      setUserCode(result.user_code)
      setStep('code')
      stopPoll()
      pollRef.current = setInterval(async () => {
        if (pollingRef.current) return
        pollingRef.current = true
        try {
          const status = await checkStatus.mutateAsync({ loginId: result.login_id })
          if (!aliveRef.current) return
          if (status.status === DEVICE_LOGIN.COMPLETED) {
            stopPoll()
            try {
              const fin = await finish.mutateAsync({ loginId: result.login_id, layer: engine.name })
              if (!aliveRef.current) return
              stored(fin)
            } catch (err) {
              if (!aliveRef.current) return
              setError((err as Error).message)
              setStep('start')
            }
          } else if (status.status === DEVICE_LOGIN.FAILED) {
            stopPoll()
            setError(detailSentence(status.message) || 'Login failed')
            setStep('start')
          }
        } catch (err) {
          // A login the server no longer holds ended: say so and start
          // again. Any other refusal passes, and the next tick asks again.
          if (err instanceof ApiError && err.status === 404) {
            stopPoll()
            if (!aliveRef.current) return
            setError(err.message)
            setStep('start')
          }
        } finally {
          pollingRef.current = false
        }
      }, POLL_MS)
    } catch (e) {
      if (aliveRef.current) setError((e as Error).message)
    }
  }

  const who = reconnect ? (accountEmail(reconnect.oauth_email) || reconnect.label) : ''
  const title = ownerType === SIGN_IN_OWNER.PLATFORM
    ? `Connect a ${account} account`
    : reconnect
      ? `Reconnect ${who || `your ${account} account`}`
      : adding ? `Add another ${account} account` : `Connect your ${account} account`
  const intro = ownerType === SIGN_IN_OWNER.PLATFORM
    ? `Click below to sign in with a ${account} account. Your agents will use it. Your own chats can use it too.`
    : reconnect && who
      ? `Click below to sign in again as ${who}.`
      : `Click below to sign in with your ${account} account.`
  // An admin's own account joins the agents' shared ones by default.
  const shares = ownerType === SIGN_IN_OWNER.USER && !reconnect && isAdmin(user)

  return (
    <Dialog
      onClose={onClose}
      title={title}
      placement="sheet"
      dismissible="escape"
      busy={busy}
      initialFocus={startRef}
    >
      <div ref={stepRef} tabIndex={-1} className="px-4 py-3 space-y-3 outline-none" data-testid="device-code-sign-in">
        {step === 'start' && (
          <div className="space-y-2">
            <p className="text-sm text-primary">{intro}</p>
            {shares && (
              <p className="text-xs text-tertiary">
                Your agents will use it too. To stop that, untick Shared with agents on its row.
              </p>
            )}
            <div className="flex gap-2">
              <Button variant="primary" size="sm" ref={startRef} onClick={() => { void handleStart() }} disabled={start.isPending}>
                {start.isPending ? 'Starting...' : 'Connect'}
              </Button>
              <Button variant="ghost" size="sm" onClick={onClose}>Cancel</Button>
            </div>
          </div>
        )}

        {step === 'code' && (
          <div className="space-y-3">
            <p className="text-sm font-medium text-primary">Sign in with {account}</p>
            <div className="space-y-1">
              <p className="text-xs text-secondary">1. Open this link and sign in:</p>
              <div className="flex items-center gap-2">
                <a href={authUrl} target="_blank" rel="noopener noreferrer" className="text-sm text-link hover:underline truncate">{authUrl}</a>
                <Button variant="primary" size="xs" className="shrink-0" onClick={() => window.open(authUrl, '_blank', 'noopener,noreferrer')}>Open</Button>
              </div>
            </div>
            <div className="space-y-1">
              <p className="text-xs text-secondary">2. Enter this one-time code:</p>
              <div className="flex items-center gap-2">
                <span className="px-4 py-2 text-lg font-mono font-bold tracking-widest bg-surface-sunken border border-subtle rounded-control text-primary select-all">{userCode}</span>
                <CopyButton text={userCode} className="shrink-0" />
              </div>
            </div>
            <div role="status" className="flex items-center gap-2 text-xs text-secondary">
              <svg className="animate-spin h-3.5 w-3.5 text-secondary" fill="none" viewBox="0 0 24 24"><circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" /><path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z" /></svg>
              Waiting for you to sign in...
            </div>
            <Button variant="ghost" size="xs" onClick={onClose} disabled={busy}>Cancel</Button>
          </div>
        )}

        {step === 'notice' && (
          <div className="space-y-2">
            <p className="text-sm text-status-warning-fg" role="status" data-testid="device-code-notice">{notice}</p>
            <div className="flex gap-2">
              <Button variant="primary" size="sm" onClick={onClose}>Done</Button>
            </div>
          </div>
        )}

        {error && <p className="text-xs text-status-danger-fg" role="alert">{error}</p>}
      </div>
    </Dialog>
  )
}
