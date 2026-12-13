CREATE TABLE tab_orders (
    order_id uuid PRIMARY KEY,
    tab_id uuid REFERENCES tabs(id),
    table_id text NOT NULL,
    amount bigint NOT NULL DEFAULT 0 CHECK (amount >= 0),
    items jsonb NOT NULL DEFAULT '[]',
    cancelled boolean NOT NULL DEFAULT false,
    reason text,
    placed_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX tab_orders_tab_idx ON tab_orders(tab_id);
CREATE TABLE processed_messages (
    message_id uuid PRIMARY KEY,
    processed_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE payments (
    id uuid PRIMARY KEY,
    tab_id uuid NOT NULL REFERENCES tabs(id),
    idempotency_key uuid NOT NULL UNIQUE,
    status text NOT NULL CHECK (status IN ('preparing','pending','captured','declined','succeeded','failed')),
    amount bigint NOT NULL DEFAULT 0 CHECK (amount >= 0),
    snapshot jsonb,
    simulate text NOT NULL DEFAULT 'success',
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX payments_active_tab_idx ON payments(tab_id)
    WHERE status IN ('preparing','pending','captured','declined');
CREATE TABLE refunds (
    id uuid PRIMARY KEY,
    payment_id uuid NOT NULL REFERENCES payments(id),
    idempotency_key uuid NOT NULL UNIQUE,
    amount bigint NOT NULL CHECK (amount > 0),
    reason text NOT NULL,
    status text NOT NULL CHECK (status IN ('pending','succeeded','failed')),
    simulate text NOT NULL DEFAULT 'success',
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE provider_operations (
    id uuid PRIMARY KEY,
    kind text NOT NULL,
    amount bigint NOT NULL CHECK (amount >= 0),
    reference uuid,
    status text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE outbox (
    id uuid PRIMARY KEY,
    event_type text NOT NULL,
    payload jsonb NOT NULL,
    correlation_id uuid NOT NULL,
    traceparent text,
    created_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);
CREATE TABLE worker_health (
    name text PRIMARY KEY,
    heartbeat_at timestamptz NOT NULL DEFAULT now()
);
