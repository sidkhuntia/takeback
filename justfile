# Everything that needs no cluster
test:
    uv run ruff check .
    uv run ruff format --check .
    uv run pytest -q
    cd gateway && go vet ./... && go test ./...

# The images a cluster needs: just images REGISTRY, such as localhost:5000
images registry:
    docker build -t {{registry}}/takeback-gateway:1 gateway
    docker build -t {{registry}}/takeback-odoo:1 apps/odoo
    docker push {{registry}}/takeback-gateway:1
    docker push {{registry}}/takeback-odoo:1

# A mail server for trying things out: it keeps what arrives, and sends nothing on
outside mail="127.0.0.1:2525":
    cd gateway && go run ./cmd/outside -mail {{mail}} -web 127.0.0.1:2580 -key-header Resend-Idempotency-Key -file ../outside.jsonl

# The screen
serve *args:
    uv run takeback serve {{args}}
