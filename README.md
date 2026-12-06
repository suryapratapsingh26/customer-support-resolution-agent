# Customer Support Resolution Agent

An AI-assisted support application for validating customer complaints, investigating tickets, retrieving relevant policies, and managing human-reviewed resolutions.

## Key capabilities

- Public complaint intake verifies the customer's email and order ID against the existing customer/order relationship before creating a ticket.
- Customers can continue the conversation through a session-scoped, HttpOnly cookie.
- Staff sign in with application-managed accounts and role-based, customer-scoped permissions.
- LangGraph workflows combine ticket, order, payment, and shipment context with policy retrieval to produce structured recommendations.
- Refund requests are validated in application code and require an authorized human review before execution.
- Ticket, message, execution, and approval state is persisted in PostgreSQL. Payment and shipping integrations are repository mocks.

## How it works

1. A customer submits an email, order ID, and complaint. The backend verifies ownership before creating a ticket and agent session.
2. The agent workflow gathers authorized support context, retrieves relevant policy excerpts, and generates a recommendation.
3. The customer can read the initial response, view workflow status, and send follow-up messages.
4. Staff manage tickets and review refund requests. Refund execution is separate from the AI recommendation and requires approval.

## Architecture

```mermaid
flowchart LR
  Browser[Customer or staff] --> Frontend[React application]
  Frontend -->|same-origin /api/bff| BFF[FastAPI BFF]
  BFF --> DB[(PostgreSQL)]
  BFF --> Workflow[LangGraph resolution workflow]
  Workflow --> RAG[Knowledge retrieval]
  RAG --> Chroma[(ChromaDB)]
  Workflow --> LLM[OpenAI-compatible LLM]
  BFF --> Services[Mock payment and shipping services]
  Reviewer[Authorized staff reviewer] --> BFF
```

The browser uses the BFF for authenticated staff operations and public customer conversations. The backend enforces customer ownership and staff permissions.

## Technology stack

- **Frontend:** React, TypeScript, Vite
- **Backend:** Python, FastAPI, SQLAlchemy, Alembic
- **Data:** PostgreSQL; ChromaDB for knowledge vectors
- **AI:** LangGraph and `sentence-transformers/all-MiniLM-L6-v2`; configurable OpenAI-compatible LLM
- **Local deployment:** Docker Compose, Nginx
- **Production deployment:** Vercel frontend, Render API and PostgreSQL

## Knowledge retrieval (RAG)

Document ingestion supports Markdown, plain text, and text-based PDFs. The knowledge service extracts and normalizes text, splits it into overlapping chunks, and embeds each chunk locally with `sentence-transformers/all-MiniLM-L6-v2`. ChromaDB persists the vectors and source metadata. Queries use the same embedding model; similarity retrieval returns matching excerpts and metadata, and context assembly labels each excerpt with its source document and category for grounded agent responses.

```mermaid
flowchart LR
  A[Policy files] --> B[Load and normalize]
  B --> C[Chunk with source metadata]
  C --> D[Local sentence-transformer]
  D --> E[(Persistent ChromaDB)]
  Q[Search query] --> D
  E --> F[Filtered top-k retrieval]
  F --> G[Source-labelled context]
```

Place `.md`, `.txt`, or text-based `.pdf` files under `knowledge_base/`, preferably in category subdirectories such as `refunds/` or `shipping/`. Scanned PDFs require OCR, which is not included. Index the configured directory with:

```sh
docker compose exec backend python scripts/ingest_knowledge_base.py
```

The first embedding run may download the model. Knowledge settings are configurable with `KNOWLEDGE_BASE_DIR`, `CHROMA_PERSIST_DIR`, `CHROMA_COLLECTION_NAME`, `EMBEDDING_MODEL_NAME`, `EMBEDDING_DEVICE`, `KNOWLEDGE_CHUNK_SIZE`, `KNOWLEDGE_CHUNK_OVERLAP`, `KNOWLEDGE_TOP_K`, and `KNOWLEDGE_CONTEXT_MAX_CHARS`.

## Getting started

### Docker Compose

Prerequisite: Docker Engine with Docker Compose v2.

```sh
cp .env.example .env
# Replace every REPLACE_* value with a distinct local secret; set LLM_API_KEY for AI resolutions.
docker compose up --build -d
docker compose exec backend python -m app.auth.cli create-admin --email admin@example.com --name "Support Admin"
```

Enter the administrator password at the prompt, then open <http://localhost:8080>. Compose starts PostgreSQL, runs `alembic upgrade head` through its one-shot migration service, and starts the API and frontend. Local Compose data is stored in named volumes.

### Host development

For a host-run backend, use Python 3.11 or newer and a reachable PostgreSQL database. Copy `.env.example` to `.env` and set `DATABASE_URL` for that database.

```sh
python -m pip install -e ".[dev]"
alembic upgrade head
uvicorn app.main:app --reload
```

Run the frontend in a second terminal:

```sh
cd frontend
npm ci
npm run dev
```

The Vite proxy uses the deployed Render API by default. To use the local API, set `BFF_TARGET=http://127.0.0.1:8000` before starting Vite and include `http://localhost:5173` in `BFF_TRUSTED_ORIGINS`.

Use the interactive `python -m app.auth.cli create-admin --email admin@example.com --name "Support Admin"` command to provision the first administrator; there is no public registration flow. Create scoped staff accounts with:

```sh
python -m app.auth.cli create-user --email agent@example.com --name "Support Agent" --role support_agent --customer-ids 1,2
```

## Testing

```sh
python -m pytest
cd frontend
npm ci
npm test
npm run build
```

Backend tests use isolated test databases and mock external AI/payment/shipping services where appropriate. The frontend build runs the TypeScript project checks before Vite builds production assets.

## Deployment

The Vercel frontend rewrites `/api/bff/*` to the Render FastAPI service; browser requests remain same-origin. The production frontend uses `/api/bff` as its API base, so Vercel needs no backend credentials.

Configure Render with its PostgreSQL `DATABASE_URL`, `ENVIRONMENT=production`, the exact Vercel origin in `BFF_TRUSTED_ORIGINS`, `BFF_SESSION_COOKIE_SECURE=true`, and the backend service, signing, approval, and LLM settings documented in `.env.example`. Production startup requires distinct server-side credentials and an `LLM_API_KEY`; never put these values in `VITE_*` variables. Run `alembic upgrade head` once during a controlled release before creating the initial administrator.

ChromaDB data is local to the configured persistence directory; retain that directory on persistent storage or re-ingest documents after an instance replacement. Payment and shipping integrations remain mocks.
