CREATE TABLE tabs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    table_id text NOT NULL,
    status text NOT NULL DEFAULT 'open',
    created_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,

    CONSTRAINT tabs_status_valid
        CHECK (status IN ('open', 'settling', 'settled')),

    CONSTRAINT tabs_closed_at_valid
        CHECK (
            (status = 'settled' AND closed_at IS NOT NULL)
            OR
            (status IN ('open', 'settling') AND closed_at IS NULL)
        )
);

CREATE UNIQUE INDEX tabs_one_active_per_table
    ON tabs (table_id)
    WHERE status IN ('open', 'settling');
