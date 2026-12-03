'use client'

import { useEffect, useState } from 'react'
import { orgApi } from '../../lib/api'
import { useAsync } from '../../hooks/useAsync'
import { useProject } from '../../hooks/useProject'

/** Sidebar project selector. Accepts any project id; known projects are offered as suggestions. */
export function ProjectSwitcher() {
  const [project, setProject] = useProject()
  const projects = useAsync(() => orgApi.projects(), 'shell-projects')
  const [draft, setDraft] = useState('')
  const known = (projects.data ?? []).map((p) => p.key)

  useEffect(() => { if (project) setDraft(project) }, [project])

  const commit = (value: string) => {
    const v = value.trim()
    if (v && v !== project) setProject(v)
    else setDraft(project ?? '')
  }

  return (
    <div className="fo-project">
      <label className="fo-label" htmlFor="fo-project-input">Project</label>
      <input id="fo-project-input" className="fo-field" list="fo-projects" value={draft} spellCheck={false}
             aria-label="project id" placeholder="project id"
             onChange={(e) => { setDraft(e.target.value); if (known.includes(e.target.value)) commit(e.target.value) }}
             onBlur={(e) => commit(e.target.value)}
             onKeyDown={(e) => { if (e.key === 'Enter') e.currentTarget.blur() }} />
      <datalist id="fo-projects">
        {(projects.data ?? []).map((p) => <option key={p.key} value={p.key}>{p.name}</option>)}
      </datalist>
    </div>
  )
}
