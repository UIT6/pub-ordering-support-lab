-- Provider side: one signed webhook per committed provider operation, written in the
-- same transaction as the operation (a provider-side outbox) and retried with backoff.
CREATE TABLE provider_webhook_deliveries (
    id uuid PRIMARY KEY,
    operation_id uuid NOT NULL UNIQUE REFERENCES provider_operations(id) ON DELETE CASCADE,
    event_type text NOT NULL,
    payload jsonb NOT NULL,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'delivered', 'failed')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    last_error text,
    delivered_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX provider_webhook_deliveries_due_idx
    ON provider_webhook_deliveries (next_attempt_at)
    WHERE status = 'pending';

-- Tabs side: every verified event ID is recorded once, so redelivery is a no-op.
CREATE TABLE received_webhook_events (
    event_id uuid PRIMARY KEY,
    event_type text NOT NULL,
    operation_id uuid NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now()
);
