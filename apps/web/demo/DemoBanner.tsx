export const REPO_URL = 'https://github.com/ChuksForge/forge-observer'

export function DemoBanner() {
  return (
    <div className="fo-banner" role="note">
      <span>Live demo with generated sample data. Nothing is sent to a server, and changes reset when you reload.</span>
      <a href={REPO_URL}>View the source</a>
    </div>
  )
}
