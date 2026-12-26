# Runbook: Payment Gateway Timeout Storm (`PAYMENT_TIMEOUT`)

- **Runbook ID:** `RB-PAY-TIMEOUT-002`
- **Services:** `payment-service`
- **Severity:** `Sev-2 / High`

## Symptoms
- Repeated `Upstream payment gateway timed out after 5000ms` alerts
- High alert volume from retry loops (collapse alerts before paging on-call)

## Immediate Triage Steps
1. Check upstream payment provider status page and circuit-breaker state.
2. Confirm whether retries are amplifying load (`exponential backoff` enabled?).
3. Route non-critical webhooks to async retry queue.

## Remediation (Requires HITL Approval Gate)
- Fail over traffic to secondary payment gateway processor if error rate stays above 15% for 5 minutes.
