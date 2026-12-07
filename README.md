# Detect Telco Revenue Losses with an AI Agent

Detect churn risk, billing fraud, and network QoE issues using a conversational AI agent backed by three ML models on OpenShift® AI.

## Requirements

### Hardware

| Node Type | Qty | vCPU | Memory |
|---|---|---|---|
| Control Plane | 3 | 8 | 16 GB |
| Worker | 2 | 16 | 32 GB |
| GPU Worker (optional) | 1 | 16 | 64 GB + 1× NVIDIA A10 / A100 / L40S |

> **GPU note:** A GPU node is required only for local LLM deployment. Without one, use Option A (remote LLM) and point the stack at an existing OpenAI-compatible vLLM endpoint.

### Software

| Software | Tested version |
|---|---|
| Red Hat OpenShift Container Platform | 4.22 (stable-4.22) |
| Red Hat OpenShift AI | 3.4.2 |
| Kubeflow Pipelines | 2.16.0 |
| KServe | 0.17.0 |
| Helm | 3.14+ |
| `oc` CLI | 4.22 |

### Permissions

| Resource group | Required role |
|---|---|
| Helm charts (`pgvector`, `ogx-ai`, tools, frontend) | Namespace admin |
| KServe manifests (`deploy/serving/`) | Namespace admin + OpenShift AI project member |
| OAuth proxy (frontend) | Cluster must have OpenShift's built-in OAuth server and service serving certificates enabled |

### Prerequisites

Before deploying, ensure the following are in place:

- **OCP CLI login** — you are authenticated against the target cluster (`oc whoami` returns your username).
- **Storage class** — know the PVC storage class name available on your cluster (e.g. `gp3-csi`); required by the DSPA pipeline server and object storage.
- **HuggingFace token** _(local LLM only)_ — create an access token at [huggingface.co/settings/tokens](https://huggingface.co/settings/tokens) and request access to [meta-llama/Llama-3.1-8B-Instruct](https://huggingface.co/meta-llama/Llama-3.1-8B-Instruct).

## Deploy

Clone the repo and change into the repo root:

```bash
git clone https://github.com/rh-ai-quickstart/telco-revenue-assurance-agent.git
cd telco-revenue-assurance-agent
```

The full stack deploys with a single command. Choose the option that matches your LLM setup.

### Required parameters

| Parameter | Required for | Description |
|-----------|-------------|-------------|
| `STORAGE_CLASS` | Always | PVC storage class for DSPA and object storage (e.g. `gp3-csi`) |
| `LLM_URL` | Remote LLM | Base URL of an OpenAI-compatible vLLM endpoint (e.g. `https://my-vllm.apps.cluster/v1`) |
| `LLM_API_TOKEN` | Optional | **Remote LLM:** bearer token for the endpoint — omit if it has no auth. **Local LLM:** protects the in-cluster vLLM with an API key; stored in Secret `llm-api-token` and shared by vLLM and OGX-AI. Values containing `$` must be supplied via `LLM_API_TOKEN_SECRET` instead |
| `LLM_API_TOKEN_SECRET` | Optional | Name of an existing Secret with key `LLM_API_TOKEN`, used instead of `LLM_API_TOKEN` so the token never appears on the command line |
| `LLM_MODEL_NAME` | Optional | **Remote LLM:** the exact model name the endpoint serves, as listed by `<LLM_URL>/models` (default `meta-llama/Llama-3.1-8B-Instruct`). **Local LLM:** the key of a model entry in `deploy/helm/llm-service/values.yaml`, e.g. `llama-3-2-3b-instruct` (default `llama-3-1-8b-instruct`). See the notes under Option A and Option B |
| `LLM_MODEL_ID` | Local LLM, optional | Overrides the entry's Hugging Face model ID, e.g. `RedHatAI/Llama-3.3-70B-Instruct-quantized.w8a8`. Required for a model not in the chart; such a model gets generic settings (1 GPU, no tool-calling arguments) |
| `HF_TOKEN` | Local LLM | HuggingFace access token — required to pull gated models |

### Option A — Remote LLM

Use this when you have an existing OpenAI-compatible vLLM endpoint (no GPU node required).

```bash
make deploy-all \
  NAMESPACE=telco-revenue-assurance-agent \
  STORAGE_CLASS=gp3-csi \
  LLM_URL=http://llama-3-1-8b-instruct-vllm-showcase.apps.xxx/v1 \
  LLM_API_TOKEN=<token>
```

> `LLM_API_TOKEN` is optional — omit it if the endpoint requires no authentication. In CI environments prefer `LLM_API_TOKEN_SECRET=<secret-name>` to keep the token out of command-line logs.

**Model name (`LLM_MODEL_NAME`)** — must match, character for character, a model id returned by the endpoint:

```bash
curl -s <LLM_URL>/models          # add: -H "Authorization: Bearer <token>" if the endpoint needs one
# {"data":[{"id":"meta-llama/Llama-3.1-8B-Instruct", ...}]}
```

Omit `LLM_MODEL_NAME` if the endpoint serves `meta-llama/Llama-3.1-8B-Instruct` (the default); otherwise pass the id exactly as listed, e.g. `LLM_MODEL_NAME=mistralai/Mistral-7B-Instruct-v0.3`. A shortened form such as `llama-3-1-8b-instruct` only works if the endpoint itself serves that name — otherwise the deploy succeeds but the AI assistant fails with "model does not exist".

### Option B — Local LLM (GPU required)

Use this to deploy vLLM in-cluster. A GPU node with at least 1× NVIDIA A10 / A100 / L40S is required.

**HuggingFace prerequisites:**
- Create an access token at [huggingface.co/settings/tokens](https://huggingface.co/settings/tokens)
- Request access to the model at [huggingface.co/meta-llama/Llama-3.1-8B-Instruct](https://huggingface.co/meta-llama/Llama-3.1-8B-Instruct)

```bash
make deploy-all \
  NAMESPACE=telco-local-llm \
  STORAGE_CLASS=gp3-csi \
  LLM_MODEL_NAME=llama-3-1-8b-instruct \
  HF_TOKEN=<token>
```

> `deploy-all` automatically deploys vLLM in-cluster when `LLM_URL` is not set, waits for the `InferenceService` to be `Ready`, then proceeds with the rest of the stack.

**Model name (`LLM_MODEL_NAME`)** — use the **key** of a model entry in `deploy/helm/llm-service/values.yaml`. The entry provides the model's Hugging Face id, GPU, memory and tool-calling settings, so you never type the full model name:

```bash
# list the available keys
sed -n '/^models:/,/^[^ ]/p' deploy/helm/llm-service/values.yaml | grep -E '^  [a-z0-9.-]+:$'
```

An unknown key stops the deploy before anything is installed and prints the list of valid keys. A Hugging Face name (e.g. `meta-llama/Llama-3.2-3B-Instruct`) is also accepted for most entries, but not all — for example `meta-llama/Llama-3.3-70B-Instruct` selects `llama-3-3-70b-instruct`, never `llama-3-3-70b-instruct-quantization-fp8` — so prefer the key.

To serve a model that has no entry, pass the key of a similar entry (to reuse its settings) plus the model's Hugging Face id:

```bash
make deploy-all \
  NAMESPACE=telco-local-llm \
  STORAGE_CLASS=gp3-csi \
  LLM_MODEL_NAME=llama-3-1-8b-instruct \
  LLM_MODEL_ID=RedHatAI/Meta-Llama-3.1-8B-Instruct-quantized.w8a8 \
  HF_TOKEN=<token>
```

### What deploy-all does

The command runs the following phases in order:

| Phase | What happens |
|-------|-------------|
| `deploy-infra` | Creates namespace → deploys object storage (S4) + PostgreSQL → uploads datasets → deploys and verifies the KFP pipeline server (DSPA) |
| `run-pipelines` | Submits three KFP training pipelines (churn, fraud, QoE) and waits for all to succeed |
| `maybe-deploy-llm` | Local LLM only: deploys vLLM via `llm-service` Helm chart and waits for `InferenceService` Ready |
| `deploy-app` | Deploys model serving (KServe), scoring job, data-fetch, predictor, OGX-AI agent, and backend (all internal — no routes exposed); then deploys the frontend with an OAuth proxy that requires OpenShift login and acts as the single public entry point |

### Portal authentication

The frontend is protected by an OpenShift OAuth proxy (`ose-oauth-proxy-rhel9:v4.22`). Any user who can log in to the cluster is granted access. The proxy requires OpenShift's built-in OAuth server and service serving certificates.

### Optional parameters

| Parameter | Default | Description |
|-----------|---------|-------------|
| `NAMESPACE` | `telco-revenue-assurance-agent` | Target OpenShift project |
| `PGVECTOR_PASSWORD` | `change-me` | Password for the PostgreSQL instance |
| `S3_ACCESS_KEY` | `s4admin` | S3 access key for aws-compatible-storage |
| `S3_SECRET_KEY` | `s4secret` | S3 secret key for aws-compatible-storage |

## Optional components

### Data Generator

The `data-generator/` directory contains a standalone Kubernetes Job that generates synthetic telco customer and transaction records and writes them directly into PostgreSQL. It is **not needed for a standard deployment** — the pre-seeded pgvector image already includes a representative dataset — but it is useful if you want to:

- Regenerate the dataset with a different size or distribution.
- Experiment with custom data schemas or fraud/churn ratios.
- Understand how the synthetic data is produced (Faker-based Python scripts with configurable customer profiles, billing records, and network QoE events).

**How it works:** the Job connects to the PostgreSQL instance, drops and recreates the schema, then inserts a configurable number of customers (`NUM_CUSTOMERS`, default 10,000) along with associated CDRs, invoices, and QoE measurements. Each customer is assigned a randomised risk profile that drives the churn, fraud, and QoE scores the ML pipelines are trained against.

## Undeploy

```bash
make undeploy-all NAMESPACE=<namespace>
```

This uninstalls all Helm releases, removes KServe resources, and deletes PVCs.
