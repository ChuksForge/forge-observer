'use client'

import { orgApi } from '../../lib/api'
import { useAsync } from '../../hooks/useAsync'
import { ApiKeysPanel } from '../../components/settings/ApiKeysPanel'
import { ProjectsPanel } from '../../components/settings/ProjectsPanel'
import { UsagePanel } from '../../components/settings/UsagePanel'
import { ErrorBox, Loading } from '../../components/ui'

export default function SettingsPage() {
  const org = useAsync(() => orgApi.org(), 'org')
  const usage = useAsync(() => orgApi.usage(), 'usage')
  const projects = useAsync(() => orgApi.projects(), 'projects')
  const keys = useAsync(() => orgApi.keys(), 'keys')

  const refreshAll = () => { usage.reload(); projects.reload(); keys.reload() }
  const error = org.error || usage.error || projects.error || keys.error
  const ready = org.data && usage.data && projects.data && keys.data
  const isAdmin = org.data?.role === 'admin' && org.data?.kind !== 'api_key'

  return (
    <main style={{ maxWidth: 1000, margin: '0 auto', padding: 24, display: 'flex', flexDirection: 'column', gap: 16 }}>
      <h1 style={{ fontSize: 22, fontWeight: 650, letterSpacing: '-0.02em', margin: 0 }}>Settings</h1>
      {!ready && !error && <Loading />}
      {error && <ErrorBox message={error} onRetry={() => { org.reload(); refreshAll() }} />}
      {ready && (
        <>
          <UsagePanel org={org.data!} usage={usage.data!} />
          <ProjectsPanel projects={projects.data!} isAdmin={isAdmin} onChanged={refreshAll} />
          <ApiKeysPanel key={projects.data!.length} keys={keys.data!.keys} projects={projects.data!} isAdmin={isAdmin} onChanged={refreshAll} />
        </>
      )}
    </main>
  )
}
