CREATE TABLE accounts (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email      text NOT NULL,
    plan       text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
