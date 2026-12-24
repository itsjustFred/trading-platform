export type LiveHubPayload<TAccount, TDeployment> = {
  accounts: TAccount[];
  deployments: TDeployment[];
};

type LiveHubRefresherOptions<TAccount, TDeployment, TStats> = {
  loadHub: () => Promise<LiveHubPayload<TAccount, TDeployment>>;
  loadStats: (account: TAccount) => Promise<TStats>;
  onHub: (hub: LiveHubPayload<TAccount, TDeployment>) => void;
  onStats: (accountId: string, stats: TStats) => void;
};

/**
 * Refresh for the Live Hub: accounts and deployments first, stats afterwards.
 *
 * The returned promise settles once accounts and deployments are published, so
 * the controls and the status they set never wait for the per-account stats,
 * which read each account's whole balance history.
 *
 * Stats are read one account at a time. A browser opens at most six HTTP/1.1
 * connections per host; reading every account at once takes them all, and a Stop
 * or kill-switch request then waits behind the stats. An account already waiting
 * or being read is not queued again, because account pushes arrive every few
 * seconds.
 */
export function createLiveHubRefresher<TAccount extends { id: string }, TDeployment, TStats>({
  loadHub,
  loadStats,
  onHub,
  onStats,
}: LiveHubRefresherOptions<TAccount, TDeployment, TStats>): () => Promise<void> {
  let started = 0;
  let published = 0;
  const queue = new Map<string, TAccount>();
  let readingId: string | null = null;

  const readQueuedStats = async () => {
    for (let next = queue.entries().next(); !next.done; next = queue.entries().next()) {
      const [accountId, account] = next.value;
      queue.delete(accountId);
      readingId = accountId;
      try {
        onStats(accountId, await loadStats(account));
      } catch {
        // Unread stats stay unknown on the card; the next refresh asks again.
      }
    }
    readingId = null;
  };

  return async () => {
    started += 1;
    const sequence = started;
    const hub = await loadHub();
    // A slower, older answer must not undo a newer one (e.g. show ACTIVE again
    // after a pause).
    if (sequence < published) return;
    published = sequence;
    onHub(hub);

    for (const account of hub.accounts) {
      if (account.id !== readingId) queue.set(account.id, account);
    }
    if (readingId === null) void readQueuedStats();
  };
}
