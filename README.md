# AI Cloud Cost Detective

Scan an Azure resource group, price every resource against **live Azure retail
prices**, and get **evidence-based** cost-optimization recommendations powered by
an LLM and grounded in real usage signals (VM CPU, power state, disk attachment)
and **Azure Advisor**.

- **Backend:** FastAPI + Azure CLI + Ollama (LLM) + Azure Monitor/Advisor + PostgreSQL
- **Frontend:** React + Vite + TypeScript + Tailwind CSS
- **Auth:** JWT (bcrypt-hashed passwords)
- **Live progress:** WebSockets during analysis

---

## Features

- Per-resource and total monthly cost from the **Azure Retail Prices API** (dynamic, no hardcoding).
- Evidence-based issues: idle/over-provisioned VMs (14-day CPU), stopped-but-allocated VMs, orphaned disks.
- **Azure Advisor** cost recommendations merged into the report.
- A runnable `az` fix command for every actionable recommendation.
- Analysis history persisted per user.

---

## Prerequisites

- **Python 3.11+**
- **Node.js 18+** and npm
- **Azure CLI** (`az`) — installed and logged in: `az login`
- An **Ollama** endpoint — Ollama Cloud (API key) or a local `ollama serve`
- **PostgreSQL** — Azure Managed PostgreSQL or any Postgres (optional; required for login & history)

---

## 1. Backend setup

```bash
cd backend

# (recommended) create a virtual environment
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS/Linux
source .venv/bin/activate

pip install -r requirements.txt

# configure environment
cp .env.example .env      # Windows: copy .env.example .env
# then edit .env with your real values
```

### Configure `backend/.env`

| Variable | Description |
| --- | --- |
| `OLLAMA_MODEL` | Model name, e.g. `gpt-oss:120b` or `llama3.1`. |
| `OLLAMA_HOST` | `https://ollama.com` (cloud) or `http://localhost:11434` (local). |
| `OLLAMA_API_KEY` | Required for Ollama Cloud; leave blank for local. |
| `DATABASE_URL` | `postgresql://user:pass@host:5432/dbname` (URL-encode `@` as `%40`). |
| `DATABASE_SSL` | `require` for Azure Postgres, `disable` for local. |
| `JWT_SECRET` | A long random string. |
| `JWT_EXPIRY_HOURS` | Token lifetime (e.g. `24`). |

> If `DATABASE_URL` is unset, the app still runs but login/signup and history are disabled.

### Run the backend

```bash
uvicorn main:app --host 127.0.0.1 --port 8000 --reload
```

API: <http://127.0.0.1:8000> · Health check: <http://127.0.0.1:8000/api/health>

---

## 2. Frontend setup

```bash
cd frontend
npm install
npm run dev
```

App: <http://localhost:5173>

The frontend talks to `http://localhost:8000` by default. To point at another
backend, set `VITE_API_BASE_URL` (e.g. create `frontend/.env` with
`VITE_API_BASE_URL=http://127.0.0.1:8000`).

---

## 3. Use it

1. Make sure you're logged in to Azure: `az login` (and `az account set --subscription <id>` if needed).
2. Open <http://localhost:5173>, sign up / log in.
3. Pick a resource group and run the analysis.
4. Review costs, issues, fix commands, and Azure Advisor recommendations.

---

## Azure permissions used

The Azure CLI account needs read access to the target subscription/resource group:

- `az resource list`, `az disk list`, `az vm list`, `az storage account list`, etc. (Reader)
- `az monitor metrics list` (Monitoring Reader) for VM CPU & storage usage
- `az advisor recommendation list` for Advisor recommendations

> **Tip:** Azure Managed PostgreSQL is firewalled. Allow your client IP:
> `az postgres flexible-server firewall-rule create -g <rg> -n <server> --rule-name my-ip --start-ip-address <ip> --end-ip-address <ip>`

---

## Project structure

```
.
├── backend/            FastAPI app
│   ├── main.py         API routes, models, WebSocket progress
│   ├── azure_scanner.py  Azure CLI scanning + enrichment (metrics, advisor)
│   ├── ai_analyzer.py  LLM analysis + deterministic savings/commands
│   ├── pricing.py      Azure Retail Prices integration
│   ├── db.py           PostgreSQL (asyncpg)
│   ├── auth.py         JWT + bcrypt
│   └── requirements.txt
└── frontend/           React + Vite + Tailwind
    └── src/
```

---

## Notes

- Storage cost relies on the Azure Monitor `UsedCapacity` metric, which updates
  roughly once per day — newly created/empty accounts may show `$0` until it populates.
- Analysis results are cached per resource-group fingerprint so repeated runs on
  unchanged resources stay consistent.
