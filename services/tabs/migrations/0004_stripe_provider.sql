-- Stripe test-mode provider (PAYMENT_PROVIDER=stripe).
-- provider_ref keeps the Stripe object ID (pi_... / re_...) so a retry reads the
-- existing object instead of relying only on Stripe's 24-hour idempotency cache.
ALTER TABLE payments ADD COLUMN provider_ref text UNIQUE;
ALTER TABLE refunds ADD COLUMN provider_ref text UNIQUE;

-- Stripe event IDs (evt_...) are text, so they get their own dedupe table.
CREATE TABLE stripe_webhook_events (
    event_id text PRIMARY KEY,
    event_type text NOT NULL,
    operation_id uuid NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now()
);
