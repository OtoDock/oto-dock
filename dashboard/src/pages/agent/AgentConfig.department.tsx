import type { Department, useDepartments } from '../../api/departments'
import { wiringSentence } from '../../lib/kinds/department'
import { Select } from '../../components/ui/Field'
import InfoTip from '../../components/ui/InfoTip'
import { SaveState } from '../../components/ui/SettingsControls'
import type { SaveStatus } from '../../hooks/useSaveState'

interface DepartmentRowProps {
  assignedDept: Department | undefined
  canAssignDepartment: boolean
  departmentId: string
  departmentLevelId: string
  departments: ReturnType<typeof useDepartments>['data']
  isReadOnly: boolean
  saveDepartment: (deptId: string, levelId: string) => void
  stateOf: (key: string) => SaveStatus
}

/** The agent's department and level, for an admin or a creator: a row of the settings card. */
export function DepartmentRow({ assignedDept, canAssignDepartment, departmentId, departmentLevelId, departments, isReadOnly, saveDepartment, stateOf }: DepartmentRowProps) {
  return (
    <>
      {/* Department — admins + creators only (backend 403s everyone
          else; hidden rather than shown-then-rejected, like the
          Execution Target row). Both ids always save together in one
          PATCH via saveDepartment. */}
      {canAssignDepartment && (
      <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between sm:gap-4">
        <div>
          <p className="text-sm font-medium text-primary">
            Department
            {!assignedDept && (
              <InfoTip label="Department">
                Auto-wires delegation within the department, following its delegation mode and reach.
              </InfoTip>
            )}
            <SaveState state={stateOf('department')} />
          </p>
          {assignedDept && (
            <p className="text-xs text-tertiary">{wiringSentence(assignedDept.mode, assignedDept.reach)}</p>
          )}
        </div>
        <div className="flex items-center gap-2">
          <Select
            aria-label="Department"
            value={departmentId}
            disabled={isReadOnly}
            onChange={(e) => {
              const deptId = e.target.value
              if (!deptId) {
                // Unassign: both ids clear together (backend contract).
                saveDepartment('', '')
                return
              }
              // Picking a department auto-picks its top level (rank
              // order) so the pair is always complete in one PATCH.
              const dept = (departments ?? []).find((d) => d.id === deptId)
              const firstLevel = [...(dept?.levels ?? [])].sort((a, b) => a.rank - b.rank)[0]
              saveDepartment(deptId, firstLevel?.id || '')
            }}
            className="max-w-max sm:w-auto"
          >
            <option value="">None</option>
            {/* The departments this person may place an agent in (the
                server's answer), and the one it is in already. */}
            {(departments ?? []).filter((d) => d.can_place !== false || d.id === departmentId).map((d) => (
              <option key={d.id} value={d.id}>{d.name}</option>
            ))}
          </Select>
          {departmentId && (
            <Select
              aria-label="Level"
              value={departmentLevelId}
              disabled={isReadOnly || assignedDept?.can_place === false}
              onChange={(e) => saveDepartment(departmentId, e.target.value)}
              className="max-w-max sm:w-auto"
            >
              {[...((departments ?? []).find((d) => d.id === departmentId)?.levels ?? [])]
                .sort((a, b) => a.rank - b.rank)
                .map((l) => (
                  <option key={l.id} value={l.id}>{l.name}</option>
                ))}
            </Select>
          )}
        </div>
      </div>
      )}
    </>
  )
}
