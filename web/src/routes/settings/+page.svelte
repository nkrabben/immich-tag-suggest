<script lang="ts">
  const pages = [
    ['sorting', 'Sorting', 'Which photos to sort, and into which categories'],
    ['schedule', 'Schedule', 'When runs look for matches on their own'],
    ['suggestions', 'Suggestions', 'Photos to skip, tracking new tags'],
    ['safety', 'Dry run', 'Whether changes reach Immich, and what is queued'],
    ['lost', 'Lost tags', 'Tags the app added that are gone from the photo'],
    ['backups', 'Snapshots and export', 'Daily copies of this app\'s own data, and lists to keep'],
    ['connection', 'Connection and login', 'Immich, its database, and your password'],
    ['servers', 'Other Immich servers', 'Search their photos too, view-only']
  ];
</script>

<h1>Settings</h1>
<div class="card links">
  {#each pages as [href, title, text]}
    <a href="/settings/{href}"><span>{title}<br /><span class="muted small">{text}</span></span></a>
  {/each}
  <a href="/history"><span>Change history<br /><span class="muted small">What was done to which photo, and taking it back</span></span></a>
  <a href="/runs"><span>Runs<br /><span class="muted small">Start one, or see what past ones did</span></span></a>
</div>
