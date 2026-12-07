-- Demo database for rawmcp.
--   createdb rawmcp_demo && psql -d rawmcp_demo -f examples/seed.sql
--
-- Two schemas on purpose:
--   public : a small shop (customers, products, orders), fine for anyone to read
--   hr     : employee salaries, which step 3's scoped tokens keep out of reach

DROP SCHEMA IF EXISTS hr CASCADE;
DROP TABLE IF EXISTS order_items, orders, products, customers CASCADE;

CREATE TABLE customers (
    id         serial PRIMARY KEY,
    name       text NOT NULL,
    email      text NOT NULL UNIQUE,
    country    text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE customers IS 'People who have an account in the shop';

CREATE TABLE products (
    id          serial PRIMARY KEY,
    name        text NOT NULL,
    category    text NOT NULL,
    price_cents integer NOT NULL CHECK (price_cents >= 0)
);

CREATE TABLE orders (
    id          serial PRIMARY KEY,
    customer_id integer NOT NULL REFERENCES customers(id),
    status      text NOT NULL CHECK (status IN ('pending', 'paid', 'shipped', 'refunded')),
    ordered_at  timestamptz NOT NULL
);

CREATE TABLE order_items (
    order_id   integer NOT NULL REFERENCES orders(id),
    product_id integer NOT NULL REFERENCES products(id),
    quantity   integer NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (order_id, product_id)
);

INSERT INTO customers (name, email, country) VALUES
    ('Asha Verma',     'asha@example.com',   'IN'),
    ('Liam Chen',      'liam@example.com',   'US'),
    ('Sofia Rossi',    'sofia@example.com',  'IT'),
    ('Kenji Tanaka',   'kenji@example.com',  'JP'),
    ('Maya Okafor',    'maya@example.com',   'NG');

INSERT INTO products (name, category, price_cents) VALUES
    ('Mechanical keyboard', 'hardware', 8900),
    ('USB-C hub',           'hardware', 3400),
    ('Desk lamp',           'office',   2500),
    ('Notebook (A5)',       'office',    600),
    ('Noise-cancelling headphones', 'hardware', 19900);

INSERT INTO orders (customer_id, status, ordered_at) VALUES
    (1, 'paid',     now() - interval '20 days'),
    (2, 'shipped',  now() - interval '15 days'),
    (1, 'pending',  now() - interval '2 days'),
    (3, 'refunded', now() - interval '30 days'),
    (4, 'paid',     now() - interval '5 days'),
    (5, 'shipped',  now() - interval '9 days');

INSERT INTO order_items (order_id, product_id, quantity) VALUES
    (1, 1, 1), (1, 4, 3),
    (2, 5, 1),
    (3, 2, 2),
    (4, 3, 1),
    (5, 1, 1), (5, 2, 1),
    (6, 4, 10);

CREATE SCHEMA hr;

CREATE TABLE hr.employees (
    id          serial PRIMARY KEY,
    name        text NOT NULL,
    title       text NOT NULL,
    salary_usd  integer NOT NULL
);
COMMENT ON TABLE hr.employees IS 'Confidential: salaries';

INSERT INTO hr.employees (name, title, salary_usd) VALUES
    ('Priya Nair',  'Engineering Manager', 185000),
    ('Tom Becker',  'Support Lead',         92000),
    ('Ana Lima',    'Data Analyst',        110000);
