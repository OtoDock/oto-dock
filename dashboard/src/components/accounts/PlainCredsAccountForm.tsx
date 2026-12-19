/**
 * Plain credentials (username/password) form for a person's own accounts:
 * its save comes in through the ``ops`` bundle, which the person's own page
 * builds. A tool that lets each person set some settings folds them under
 * "Additional settings": they belong to this account, and the form's one
 * Save sends them with its fields (an emptied one leaves the account).
 * The route saves by label, so an Add whose label an account already has
 * sends nothing: it would change that account.
 */

import { useId, useState } from 'react'
import type {
  AccountSummary,
  CredentialField,
  Integration,
} from '../../api/credentials'
import type { AccountsOps } from './types'
import { useDialogs } from '../ui/dialogs'
import Button from '../ui/Button'
import CollapsedCard from '../ui/CollapsedCard'
import InfoTip from '../ui/InfoTip'
import { Input } from '../ui/Field'

interface Props {
  integration: Integration
  account: AccountSummary | null
  ops: AccountsOps
  onDone: () => void
}

export function PlainCredsAccountForm({ integration, account, ops, onDone }: Props) {
  const dialogs = useDialogs()
  const [values, setValues] = useState<Record<string, string>>({})
  const [accountLabel, setAccountLabel] = useState(
    account?.account_label || '',
  )
  const [error, setError] = useState('')
  const settings = integration.overridable_config ?? []
  const [own, setOwn] = useState<Record<string, string>>(() =>
    Object.fromEntries(settings.map((f) => [f.key, account?.own_values?.[f.key] ?? ''])),
  )
  const [moreOpen, setMoreOpen] = useState(false)
  const idBase = useId()

  const fields = integration.fields || []
  const requireLabel = !account

  const handleSave = async () => {
    setError('')
    let finalLabel = (accountLabel || '').trim()
    if (!finalLabel && account) finalLabel = account.account_label
    if (!finalLabel && integration.accounts.length === 0) finalLabel = 'default'
    if (!finalLabel) {
      finalLabel = (values['EMAIL_USER'] || '').trim() || 'account'
    }
    if (!account && integration.accounts.some((a) => a.account_label === finalLabel)) {
      setError('You already have an account with this label. Choose another label.')
      return
    }

    try {
      await ops.setIntegration.mutateAsync({
        mcpName: integration.mcp_name,
        credentials: {
          ...values,
          ...Object.fromEntries(settings.map((f) => [f.key, (own[f.key] ?? '').trim()])),
        },
        accountLabel: finalLabel,
      })
      onDone()
    } catch (e: unknown) {
      const message = e instanceof Error ? e.message : 'Failed to save'
      setError(message)
    }
  }

  const handleRemove = async () => {
    if (!account) return
    if (!(await dialogs.confirm({
      title: `Remove ${account.display_email || account.account_label} from ${integration.display_name}?`,
      confirmLabel: 'Remove',
      tone: 'danger',
    })))
      return
    try {
      await ops.deleteIntegration.mutateAsync({
        mcpName: integration.mcp_name,
        accountLabel: account.account_label,
      })
      onDone()
    } catch (e: unknown) {
      const message = e instanceof Error ? e.message : 'Failed to remove'
      setError(message)
    }
  }

  return (
    <div className="space-y-3">
      {requireLabel && (
        <div>
          <label className="block text-sm text-secondary mb-1">
            Account label
          </label>
          <Input
            type="text"
            placeholder="e.g. Work, Personal"
            value={accountLabel}
            onChange={(e) => setAccountLabel(e.target.value)}
          />
          <div className="text-xs text-tertiary mt-1">
            Choose a friendly name to tell accounts apart.
          </div>
        </div>
      )}

      {account?.missing_required?.length ? (
        <div className="text-xs text-status-warning-fg">
          This account needs {account.missing_required.join(', ')} before
          its agents can use it.
        </div>
      ) : null}

      {fields.map((field: CredentialField) => (
        <div key={field.key}>
          <label className="block text-sm text-secondary mb-1">
            {field.label}
            {field.required === false && (
              <span className="text-tertiary">, optional</span>
            )}
          </label>
          <Input
            type={field.input_type === 'password' ? 'password' : 'text'}
            placeholder={
              account?.configured_keys.includes(field.key)
                ? 'Configured'
                : ''
            }
            value={values[field.key] || ''}
            onChange={(e) =>
              setValues((prev) => ({ ...prev, [field.key]: e.target.value }))
            }
          />
        </div>
      ))}

      {settings.length > 0 && (
        <CollapsedCard
          open={moreOpen}
          onToggle={() => setMoreOpen((o) => !o)}
          header={<span className="text-sm text-secondary">Additional settings</span>}
          bodyClassName="px-3 pb-3 space-y-3"
        >
          <p className="text-xs text-tertiary">Leave a field empty to use the default.</p>
          {settings.map((f) => (
            <div key={f.key}>
              <div className="flex items-center mb-1">
                <label htmlFor={`${idBase}-${f.key}`} className="text-sm text-secondary">{f.label}</label>
                {f.description && <InfoTip label={f.label}>{f.description}</InfoTip>}
              </div>
              <Input
                id={`${idBase}-${f.key}`}
                type="text"
                placeholder={f.default_value}
                value={own[f.key] ?? ''}
                onChange={(e) => setOwn((prev) => ({ ...prev, [f.key]: e.target.value }))}
              />
            </div>
          ))}
        </CollapsedCard>
      )}

      <div className="flex gap-2">
        <Button variant="primary" size="md"
          onClick={handleSave}
          disabled={ops.setIntegration.isPending}
        >
          {ops.setIntegration.isPending ? 'Saving…' : account ? 'Save' : 'Add account'}
        </Button>
        {account && (
          <Button variant="danger" size="md"
            onClick={handleRemove}
            disabled={ops.deleteIntegration.isPending}
          >
            {ops.deleteIntegration.isPending ? 'Removing...' : 'Remove'}
          </Button>
        )}
      </div>

      {error && <div className="text-sm text-status-danger-fg">{error}</div>}
    </div>
  )
}
