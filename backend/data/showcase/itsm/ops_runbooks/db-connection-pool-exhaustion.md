# Runbook: Database Connection Pool Exhaustion (`DB_POOL_EXHAUSTED`)

- **Runbook ID:** `RB-DB-POOL-001`
- **Services:** `checkout-api`, `order-service`
- **Severity:** `Sev-1 / Critical`

## Symptoms
- `PoolError: connection pool exhausted (active=50/50, waiting>0)`
- Elevated p99 checkout latency and HTTP `503` responses

## Immediate Triage Steps
1. Check `pg_stat_activity` for long-running idle-in-transaction queries.
2. Verify recent deploy changes to SQLAlchemy pool size or missing session close.
3. Confirm primary DB CPU and replication lag.

## Remediation (Requires HITL Approval Gate)
- **Safe:** Terminate `idle in transaction` connections older than 5 minutes.
- **High-Risk (Approval Required):** Restart `checkout-api` deployment or scale pool limit (`DB_POOL_MAX`) from `50` to `80`.
