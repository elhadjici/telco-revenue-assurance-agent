# Detect Telco Revenue Losses with an AI Agent

Detect churn risk, billing fraud, and network QoE issues using a conversational AI agent backed by three ML models on OpenShift® AI.

## Table of Contents

- [Detailed description](#detailed-description)
- [Architecture diagrams](#architecture-diagrams)
  - [Agent tools](#agent-tools)
  - [AI/ML workflow](#aiml-workflow)
- [Requirements](#requirements)
  - [Hardware requirements](#hardware-requirements)
  - [Software requirements](#software-requirements)
  - [Permissions](#permissions)
  - [Prerequisites](#prerequisites)
- [Deploy](#deploy)
  - [Parameters](#parameters)
  - [Set deployment parameters](#set-deployment-parameters)
  - [Option A — Remote LLM](#option-a--remote-llm)
  - [Option B — Local LLM (GPU required)](#option-b--local-llm-gpu-required)
  - [What deploy-all does](#what-deploy-all-does)
  - [Verify the deployment](#verify-the-deployment)
  - [Usage](#usage)
  - [Example Queries](#example-queries)
  - [Optional components](#optional-components)
  - [Delete](#delete)
- [Troubleshooting](#troubleshooting)
  - [OGX agent returns "Internal server error"](#ogx-agent-returns-internal-server-error)
  - [KServe InferenceServices stuck in Unknown or Loading](#kserve-inferenceservices-stuck-in-unknown-or-loading)
  - [S4 connection or bucket errors from DSPA or pipelines](#s4-connection-or-bucket-errors-from-dspa-or-pipelines)
  - [Scoring job completes but dashboard shows no metrics](#scoring-job-completes-but-dashboard-shows-no-metrics)
- [Reference](#reference)
- [Tags](#tags)

## Detailed description

Telecom providers can lose recurring revenue when customers leave, transactions are fraudulent, or service quality deteriorates. Revenue assurance teams need to connect billing, usage, support, and network signals to decide which customers or regions need attention and whether to involve retention, fraud, or network operations teams. [TM Forum's business assurance overview](https://www.tmforum.org/oda/solutions/business-assurance/) describes how revenue protection, fraud management, and customer experience fit into this broader business problem.

This AI quickstart shows how a telecom revenue assurance team can use a conversational AI agent to investigate customer churn risk, billing fraud, and network Quality of Experience (QoE) across customer segments in real time. Rather than running manual SQL queries or switching between dashboards, an analyst asks the agent in plain language and receives model-backed insights in seconds — with the agent deciding autonomously which tools and models to call.

The agent runs on Red Hat® OpenShift AI using OGX with a Llama 3.1 8B Instruct model served by vLLM. Its ReAct loop runs in the FastAPI backend, using OGX's OpenAI-compatible API to request model responses and tool calls. The backend executes those calls to retrieve customer and transaction data or invoke the prediction models, then returns the results to the conversation. All three prediction models (churn, fraud/RAFM, and QoE) are served as KServe InferenceServices on Red Hat OpenShift AI, using LightGBM and ONNX runtimes.

A React dashboard gives analysts a high-level regional risk summary and surfaces the same AI agent through a floating chat panel. The FastAPI backend connects the UI, OGX inference API, data services, and a PostgreSQL database pre-seeded with synthetic telco customer, transaction, and network data.

At deployment, a scoring job pre-computes churn, fraud, and QoE predictions for all customers and writes them to the database. The dashboard reads these stored scores to display summary metrics — churn rate, fraud count, and average QoE by region — without hitting the models at runtime. The agent operates on-demand, filtering, slicing, and cross-referencing the same model APIs to answer analyst follow-up questions in real time.

## Architecture diagrams

```mermaid
flowchart TB
    User -->|HTTPS| Route[OpenShift Route]
    Route --> OAuth[OpenShift OAuth proxy]
    OAuth --> Frontend[React Dashboard / nginx]
    Frontend -->|HTTP / streaming chat| Backend[FastAPI backend: agent loop + Python tools]
    Backend -->|SQL: dashboard metrics| DB{{PostgreSQL}}
    Backend -->|OpenAI-compatible API| OGX{{ogx-ai / OGX}}
    OGX -->|OpenAI-compatible API| LLM{{Remote vLLM or local llm-service}}
    Backend -->|HTTP: customer IDs| PredTools[Predictor service]
    Backend -->|HTTP: data queries| DataFetch[Data-fetch service]
    PredTools -->|HTTP: fetch features| DataFetch
    DataFetch -->|SQL| DB
    PredTools -->|HTTPS: KServe v2| ChurnModel[KServe: Churn Model]
    PredTools -->|HTTPS: KServe v2| FraudModel[KServe: Fraud Model]
    PredTools -->|HTTPS: KServe v2| QoEModel[KServe: QoE Model]
    DataGen[Data Generator] -.->|SQL optional| DB
    Scoring[Scoring Job] -->|HTTP batch predict| PredTools
    Scoring -->|SQL: write scores| DB
```

| Component | Role |
|---|---|
| **React Dashboard** | Regional risk metrics + floating AI chat interface |
| **FastAPI Backend** | Chat and metrics API; hosts the agent's ReAct loop and Python tool functions |
| **ogx-ai / OGX** | OpenAI-compatible API connecting the agent to the configured LLM |
| **vLLM** | LLM inference through an existing remote endpoint or an on-cluster deployment |
| **Data-fetch service** | Queries PostgreSQL for customer and transaction data |
| **Predictor service** | Preprocesses customer features and wraps KServe Churn, Fraud, and QoE model endpoints |
| **PostgreSQL** | Customer, transaction, and regional QoE data store |
| **Data Generator** | Optional one-off job to regenerate the synthetic dataset — not required when using the pre-seeded pgvector image |
| **Scoring Job** | One-off batch job that runs churn, fraud, and QoE predictions for all customers and writes scores back to PostgreSQL |
| **KServe Models** | LightGBM (churn), ONNX (fraud/RAFM), ONNX (QoE) |

### Agent tools

The 12 tools are Python functions in `agent/tools.py`, executed by `agent/runner.py` inside the FastAPI backend pod. Their schemas in `agent/config.py` are passed to the model through OGX's OpenAI-compatible API. The runner dispatches the requested functions and returns their results to the model through OGX. The tools connect over internal HTTP to the separate **data-fetch** and **predictor** deployments in the application namespace: data-fetch connects to PostgreSQL, while predictor connects to data-fetch and the KServe model endpoints.

| Tool | Category | Purpose |
|---|---|---|
| `query_db` | Regional overview | Aggregates stored predictions through a predefined database query. Returns regional and network-wide customer counts, churn rates, fraud rates, average QoE, and revenue at risk, plus the best and worst regions for each risk metric. |
| `prioritize_regions` | Regional overview | Uses stored scores to select the region with the most revenue at risk among those whose churn rate is at or above the network average. Separately identifies a region needing network review and the region with the highest fraud rate, returning recommendations and suggested follow-ups. |
| `investigate_churn` | Regional overview | Investigates a specified region, or selects the worst region by churn rate or revenue at risk. Uses stored predictions to compare at-risk and stable customers, break down risk by segment, measure fraud overlap and revenue concentration, and return the top 10 customers by churn probability. |
| `count_customers` | Customer lists | Runs an exact database count for customers matching the supplied region, churn, fraud, and other supported filters, such as payment status. Returns the count and applied filters without fetching a customer list or running new predictions. |
| `list_customers` | Customer lists | Returns a page of customer IDs matching the filters, together with the total match count, offset, and whether more results remain. Optional sorting surfaces the highest churn probability or bill amounts, or the lowest QoE or satisfaction scores; sorted pages contain up to 200 customers. |
| `cross_metric_count` | Customer lists | Counts a base population and the subset also matching a second set of filters. Returns both counts and the overlap percentage, for example the share of fraud-flagged customers who are also at churn risk, using stored scores. |
| `compare_customer` | Single-customer | Compares one customer's stored billing, QoE, and support measures with stable customers in the same region and with network averages, ranking the largest differences. For a fraud-flagged customer, also highlights unusual inputs in the highest-ID scored transaction. An optional area focuses the summary on billing, QoE, or support. |
| `fetch_customer_data` | Single-customer | Retrieves raw customer records for supplied IDs, with an optional selection of allowed fields such as billing, usage, support, location, and network measurements. Returns the records and their count for details not included in the comparison tools; it does not run inference. |
| `fetch_transaction_data` | Single-customer | Retrieves transaction records for one or more customer IDs, with optional field selection and a per-customer row limit. Returns usage, cost, roaming, plan, and other transaction fields. When limited, it selects the lowest transaction IDs first; it does not select the latest transaction for fraud scoring. |
| `predict_churn` | Live scoring | Sends customer IDs to predictor, which fetches and preprocesses their stored customer features and calls the LightGBM churn model on KServe. Returns a churn probability, a binary label using a 0.5 threshold, and a Will Churn / Will Not Churn verdict for each customer. |
| `predict_fraud` | Live scoring | Sends customer IDs to predictor, which selects each customer's highest-ID transaction, preprocesses its usage and billing features, and calls the ONNX fraud model on KServe. Returns a binary label and a Fraud / Non-Fraud verdict for each customer. |
| `predict_qoe` | Live scoring | Sends customer IDs to predictor, which fetches location, satellite, season, and weather features and calls the ONNX QoE model on KServe. Returns a numeric QoE score and Poor / Fair / Good class, then makes a best-effort data-fetch call to add stored download, upload, and latency measurements. |

### AI/ML workflow

The three prediction models train on separate public Hugging Face datasets:

- **Churn — [Omer1234567/telco-churn-synthetic](https://huggingface.co/datasets/Omer1234567/telco-churn-synthetic):** synthetic telecom billing-cycle records, with multiple cycles per customer. Inputs include call minutes, data usage, bill amount, payment status, support interactions, and satisfaction scores. A LightGBM classifier learns the `HasChurned` label to predict customer churn risk.
- **Fraud / Revenue Assurance and Fraud Management (RAFM) — [fenar/revenue_assurance](https://huggingface.co/datasets/fenar/revenue_assurance):** 1 million synthetic telecom transaction records covering call duration, data and SMS usage, roaming, mobile-wallet use, plan type, costs, and related usage averages. A balanced random forest classifier learns the binary `Fraud` label to flag potentially fraudulent transactions; it is exported to ONNX for serving.
- **QoE — [fenar/starlink](https://huggingface.co/datasets/fenar/starlink):** satellite-internet samples. The model uses latitude, longitude, elevation, visible and serving satellite counts, signal loss, season, and weather to predict the numeric `qoe_score` on a 0–100 scale. A Transformer regression model is exported to ONNX for serving. This dataset represents Starlink satellite-internet conditions, so the QoE model demonstrates that domain rather than general mobile-network quality.

During `deploy-infra`, `demo/scripts/upload_datasets.py` downloads these datasets and uploads them to S4 (`aws-compatible-storage`), the in-cluster S3-compatible store. Three Kubeflow Pipelines v2 runs (churn, fraud/RAFM, QoE) read from S4, train their models, and write the artifacts back under `models/churn/1/`, `models/fraud/1/`, and `models/starlink-qoe/1/`. KServe loads each artifact at startup. The predictor service calls the inference endpoints, and both the agent tools and scoring job call predictor over HTTP. The DSPA pipeline server and KServe receive S4 credentials through `dashboard-dspa-secret` and `my-data-connection`.

The PostgreSQL demo database combines customer, transaction, and QoE records derived from these sources so the agent can investigate them together. Its customer-to-transaction links and regional risk patterns are constructed for the demo. Training uses the separate datasets in S4; changing the PostgreSQL demo data does not retrain the models. Customer records, transactions, and prediction scores remain in PostgreSQL, while S4 holds the training datasets and model artifacts.

## Requirements

### Hardware requirements

| Node Type | Qty | vCPU | Memory |
|---|---|---|---|
| Control Plane | 3 | 8 | 16 GB |
| Worker | 2 | 16 | 32 GB |
| GPU Worker (optional) | 1 | 16 | 64 GB + 1× NVIDIA A10 / A100 / L40S |

> **GPU note:** A GPU node is required only for local LLM deployment. Without one, use Option A (remote LLM) and point the stack at an existing OpenAI-compatible vLLM endpoint.

### Software requirements

| Software | Version / requirement |
|---|---|
| Red Hat OpenShift Container Platform | 4.22 (stable-4.22) |
| Red Hat OpenShift AI | 3.4.2 |
| Kubeflow Pipelines | 2.16.0 |
| KServe | 0.17.0 |
| Helm | 3.14+ |
| `oc` CLI | 4.22 |
| Python | 3.12 |

### Permissions

| Resource group | Required role |
|---|---|
| Helm charts (`pgvector`, `ogx-ai`, tools, frontend) | Namespace admin |
| KServe manifests (`deploy/serving/`) | Namespace admin + OpenShift AI project member |

These permissions assume the cluster operators are already installed and you have an application namespace, or permission to create one. The frontend OAuth proxy uses a namespaced ServiceAccount and OpenShift's built-in OAuth and serving-certificate services; deploying it requires no additional cluster role. Installing cluster operators remains a cluster administrator task.

### Prerequisites

Before deploying, ensure the following are in place:

- **OCP CLI login** — you are authenticated against the target cluster (`oc whoami` returns your username).
- **Storage class** — select a PVC storage class available on your cluster; the steps below show how to use the cluster default or choose another class for DSPA and object storage.
- **HuggingFace token** _(local LLM only)_ — create an access token at [huggingface.co/settings/tokens](https://huggingface.co/settings/tokens) and request access to [meta-llama/Llama-3.1-8B-Instruct](https://huggingface.co/meta-llama/Llama-3.1-8B-Instruct).

## Deploy

Clone the repo and change into the repo root:

```bash
git clone https://github.com/rh-ai-quickstart/telco-revenue-assurance-agent.git
cd telco-revenue-assurance-agent
```

The full stack deploys with a single command after setting the namespace and configuration below. Allow **around 30 minutes or more** for the first deployment: it downloads datasets and images, trains three models, starts model serving, and scores the demo data. Time varies with cluster capacity and download speed; a local LLM also needs time to download its weights.

### Parameters

| Parameter | Required for | Default | Description |
|-----------|--------------|---------|-------------|
| `NAMESPACE` | Optional | `telco-revenue-assurance-agent` | Target OpenShift project |
| `STORAGE_CLASS` | Always | Unset | PVC storage class for DSPA and object storage; use the discovered default or an explicit class name |
| `LLM_URL` | Remote LLM | Unset (deploys local LLM) | Base URL of an OpenAI-compatible vLLM endpoint (e.g. `https://my-vllm.apps.cluster/v1`) |
| `LLM_API_TOKEN` | Optional | Unset | **Remote LLM:** bearer token for the endpoint — omit if it has no auth. **Local LLM:** protects the in-cluster vLLM with an API key; stored in Secret `llm-api-token` and shared by vLLM and OGX-AI. Values containing `$` must be supplied via `LLM_API_TOKEN_SECRET` instead |
| `LLM_API_TOKEN_SECRET` | Optional | Unset | Name of an existing Secret with key `LLM_API_TOKEN`, used instead of `LLM_API_TOKEN` so the token never appears on the command line |
| `LLM_MODEL_NAME` | Optional | `meta-llama/Llama-3.1-8B-Instruct` | **Remote LLM:** the exact model name the endpoint serves, as listed by `<LLM_URL>/models`. **Local LLM:** normalized to a model entry key in `deploy/helm/llm-service/values.yaml`; the default resolves to `llama-3-1-8b-instruct`. You can also supply a chart key directly, e.g. `llama-3-2-3b-instruct`. See the notes under Option A and Option B |
| `LLM_MODEL_ID` | Local LLM, optional | Unset (uses selected chart entry’s model ID) | Overrides the entry's Hugging Face model ID, e.g. `RedHatAI/Llama-3.3-70B-Instruct-quantized.w8a8`. An unknown chart key gets generic settings without tool-calling arguments; see the compatibility note under Option B |
| `HF_TOKEN` | Local LLM with gated model | Unset | HuggingFace access token — required to pull gated models |
| `PGVECTOR_PASSWORD` | Optional | `change-me` | Password for the PostgreSQL instance |
| `S3_ACCESS_KEY` | Optional | `s4admin` | S3 access key for aws-compatible-storage |
| `S3_SECRET_KEY` | Optional | `s4secret` | S3 secret key for aws-compatible-storage |

### Set deployment parameters

Authenticate with `oc login`, or set `KUBECONFIG` to your cluster configuration file. Set the namespace once in the shell used for all remaining commands; both deployment options below use this value:

```bash
oc whoami
export NAMESPACE=telco-revenue-assurance-agent  # Change this for a different deployment.
```

To use the cluster's default storage class, discover its name:

```bash
export STORAGE_CLASS="$(oc get storageclass -o jsonpath='{.items[?(@.metadata.annotations.storageclass\.kubernetes\.io/is-default-class=="true")].metadata.name}')"
printf 'Storage class: %s\n' "$STORAGE_CLASS"
```

The output must contain exactly one class name. If there is no default, more than one is listed, or your account cannot list storage classes, obtain an available class name from your cluster administrator and set it explicitly, for example `export STORAGE_CLASS=gp3-csi`. The current Makefile requires a nonempty `STORAGE_CLASS`; it does not automatically select the cluster default.

The PostgreSQL and S3 defaults in the table are published demo credentials. Before the first deployment, choose your own PostgreSQL password and S3 credentials so another user cannot rely on those defaults to access your data. Export your choices in the same shell; `make deploy-all` passes them to the database, object storage, and application configuration.

For example, replace these placeholders with your own values before running either deployment option:

```bash
export PGVECTOR_PASSWORD='<your-database-password>'
export S3_ACCESS_KEY='<your-s3-access-key>'
export S3_SECRET_KEY='<your-s3-secret-key>'
```

### Option A — Remote LLM

Use this when you have an existing OpenAI-compatible vLLM endpoint (no GPU node required). Replace the endpoint, token, and model-name placeholders below with your own values.

```bash
make deploy-all \
  NAMESPACE="$NAMESPACE" \
  STORAGE_CLASS="$STORAGE_CLASS" \
  LLM_URL='https://your-vllm-endpoint/v1' \
  LLM_API_TOKEN='<token>' \
  LLM_MODEL_NAME='<remote-model-name>'
```

> `LLM_API_TOKEN` is optional — omit it if the endpoint requires no authentication.

**Model name (`LLM_MODEL_NAME`)** — must match, character for character, a model id returned by the endpoint:

```bash
curl -s 'https://your-vllm-endpoint/v1/models'  # Add -H 'Authorization: Bearer <token>' if needed.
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
  NAMESPACE="$NAMESPACE" \
  STORAGE_CLASS="$STORAGE_CLASS" \
  LLM_MODEL_NAME=llama-3-1-8b-instruct \
  HF_TOKEN='<token>'
```

> `deploy-all` automatically deploys vLLM in-cluster when `LLM_URL` is not set, waits for the `InferenceService` to be `Ready`, then proceeds with the rest of the stack.

**Model name (`LLM_MODEL_NAME`)** — use the **key** of a model entry in `deploy/helm/llm-service/values.yaml`. The entry provides the model's Hugging Face id, GPU, memory and tool-calling settings, so you never type the full model name:

```bash
# list the available keys
sed -n '/^models:/,/^[^ ]/p' deploy/helm/llm-service/values.yaml | grep -E '^  [a-z0-9.-]+:$'
```

An unknown key stops the deploy before anything is installed and prints the list of valid keys. A Hugging Face name (e.g. `meta-llama/Llama-3.2-3B-Instruct`) is also accepted for most entries, but not all — for example `meta-llama/Llama-3.3-70B-Instruct` selects `llama-3-3-70b-instruct`, never `llama-3-3-70b-instruct-quantization-fp8` — so prefer the key.

To serve a model that has no entry, pass the key of a similar entry (to reuse its settings) plus the model's Hugging Face id: `LLM_MODEL_NAME=llama-3-1-8b-instruct LLM_MODEL_ID=RedHatAI/Meta-Llama-3.1-8B-Instruct-quantized.w8a8`.

**Tool-calling compatibility:** the agent requires a model and vLLM configuration that support automatic tool choice and the model's tool-call parser. An unknown chart key with only `LLM_MODEL_ID` uses generic settings without these arguments, so successful model startup does not establish that the assistant's tools will work. Use a compatible chart entry or configure the model's parser and resources in `deploy/helm/llm-service/values.yaml` before deploying a custom model. A remote endpoint must also support tool calling.

### What deploy-all does

The command runs the following phases in order:

| Phase | What happens |
|-------|-------------|
| `deploy-infra` | Creates namespace → deploys object storage (S4) + pre-seeded PostgreSQL (synthetic customer data generated by the data generator tool and baked into the pgvector image) → uploads datasets to S4 → deploys and verifies the KFP pipeline server (DSPA) |
| `run-pipelines` + `verify-run-pipelines` | Submits three KFP training pipelines (churn, fraud, QoE), then waits for successful runs |
| `maybe-deploy-llm` | Local LLM only: deploys vLLM via `llm-service` Helm chart and waits for `InferenceService` Ready |
| `deploy-app` | Deploys model serving (KServe), scoring job, data-fetch, predictor, OGX-AI agent, backend, and frontend |

### Verify the deployment

Check that services and models become ready and the scoring job completes:

```bash
oc get pods,inferenceservices,jobs -n "$NAMESPACE"
oc logs job/scoring -n "$NAMESPACE"
```

In the resource listing, application pods should be `Running` with all containers ready, model `InferenceService` resources should report `READY=True`, and the `scoring` Job should show `1/1` completions. Completed pipeline and scoring pods are expected.

At the end of the scoring logs, look for `Scoring complete` and the churn, fraud, and QoE counts. Each model's scored count should match the total customer count, for example `churn: 10000/10000  fraud: 10000/10000  qoe: 10000/10000`. Check for failed-batch warnings if a count is lower: a completed Job alone does not guarantee every batch succeeded.

Then open the dashboard as described in [Usage](#usage). If the log counts are complete but the dashboard's summary cards or regional table remain empty or show zero values for scored data, see [Scoring job completes but dashboard shows no metrics](#scoring-job-completes-but-dashboard-shows-no-metrics).

### Usage

Use the `NAMESPACE` exported before deployment. If you opened a new terminal, authenticate again and set `NAMESPACE` to that deployment's namespace. Print the dashboard URL:

```bash
oc get route frontend -n "$NAMESPACE" -o jsonpath='https://{.spec.host}{"\n"}'
```

Open the printed URL in your browser to explore the app.

#### Sign in with OpenShift

Any user who can sign in to the cluster can use the dashboard and assistant. The frontend is their only public entry point; the backend and OGX-AI have no Routes. The frontend chart's `oauthProxy.enabled` setting controls sign-in and defaults to `true`.

The dashboard and AI assistant are protected by the OpenShift authentication portal. If you are not already signed in, opening the dashboard redirects you to the OpenShift login page. Enter your cluster username and password, then select **Log in**. After authentication, you are returned to the dashboard to begin exploring.

The screenshots below show the deployed app with synthetic data, captured on December 9, 2026. Metrics and the highest-risk region depend on the dataset and stored predictions; the figures in [Example Queries](#example-queries) are illustrative.

#### 1. Review the revenue assurance overview

Start with the summary cards to understand the current exposure:

- **Revenue at risk** shows customer billing exposed to churn.
- **Churn rate** shows the percentage and count of customers predicted to churn.
- **Fraud cases** shows the flagged count and percentage of transactions.
- **Avg QoE score** summarizes quality of experience on a 0–100 scale, where higher scores indicate better service quality.

The **Quality of experience** panel breaks customer sessions into Good, Fair, and Poor groups. The **Highest churn region** card highlights the region to investigate, including its churn rate, customers at risk, average QoE, and season.

![Dashboard overview showing the regional risk summary, revenue and risk metrics, QoE distribution, and North as the highest-churn region](docs/images/dashboard-overview.png)

*Dashboard overview with pre-computed predictions for 10,000 synthetic customers.*

#### 2. Compare regional risks

Use the buttons on the same line as **Regional risk summary** to change the table's sort order:

- **Churn** places the highest churn rate first (the default view).
- **Fraud** places the highest fraud rate first.
- **QoE** places the lowest quality score first, surfacing regions with the weakest service quality.

Compare customer counts, churn exposure, fraud rates, and QoE across the same rows to choose a follow-up question. In the captured snapshot, North has the highest churn rate and lowest QoE, while West has the highest fraud rate. This gives the analyst separate starting points for network-quality and billing investigations.

#### 3. Investigate with the AI assistant

1. Select **Ask AI** in the bottom-right corner to open the **Revenue assistant** panel.
2. Choose a suggested question, such as **Which region needs attention first?**, to fill the question field, or type your own question.
3. Select **Send**. The assistant displays **Thinking…** while it investigates and shows tool activity, such as **Called query_db**, alongside the conversation.
4. Read the response, then ask follow-up questions in the same panel to narrow the investigation. Select **Close assistant** to return to the unobstructed dashboard.

![Dashboard with the Revenue assistant showing database tool calls and a response highlighting North's 9.0% churn rate and 68.1 QoE score](docs/images/dashboard-assistant.png)

*A completed response to "Which region needs attention first for churn and QoE? Answer in two short sentences." using the deployed dataset.*

##### Continue with a suggested question

Suggested question buttons stay below the conversation, offering quick starting points for the next step in your investigation. Select one to fill the **Question** field, edit it if needed, then select **Send** to continue in the same conversation.

![Revenue assistant with suggested question buttons below a completed investigation response and "What is driving revenue risk?" selected in the question field](docs/images/dashboard-suggested-questions.png)

*Select a suggested question to prepare your next message.*

Try follow-ups such as:

- "Why is churn high in North?" — substitute the region highlighted in your dashboard.
- "Are fraud-flagged customers also churning?"
- "Which customers in North are at risk of churning?"

Use the findings to decide which coverage, retention, or billing investigation to pursue. The agent recommends actions; it does not apply retention offers or block accounts. Dashboard metrics come from stored scoring results, while the assistant can query the data and invoke prediction tools on demand.

### Example Queries

These illustrative responses show how the agent combines stored predictions from all three models. Actual numbers and wording depend on the deployed data and model results; they are not expected verification output.

#### "Why is churn so high in the West?"

The agent uses `query_db` and `investigate_churn` to compare stored churn predictions, QoE, and fraud signals by region. An illustrative response:

> *"Churn is concentrated in Region West — 34.8% of active customers there are predicted to churn vs 12% average elsewhere. Starlink QoE in that region is 34/100, significantly below the 72 average. Poor satellite coverage correlates with the high churn rate. Fraud rate is normal (~0.5%); this does not rule out other billing issues. 870 customers are at risk — consider investigating network coverage or targeting them with retention offers."*

#### "Are fraud-flagged customers also churning?"

The agent uses `cross_metric_count` to count the overlap between customers with fraud flags and customers at churn risk from stored predictions:

> *"66% of fraud-flagged customers are also at churn risk. These may be billing disputes rather than actual fraud — review before blocking accounts."*

#### "Which region needs attention first?"

The agent uses `prioritize_regions` to rank regional urgency from stored churn, QoE, fraud, and revenue-at-risk metrics:

> *"Region West is the clear priority: QoE of 34/100 and 34.8% churn (870 of 2,500 active customers), versus 12% churn elsewhere. Only 8 of those 870 also have fraud-flagged transactions. The low QoE score makes network quality a useful next investigation; these correlations do not establish a root cause."*

### Optional components

#### Data Generator

The `data-generator/` directory contains a Python generator deployed as a standalone Kubernetes Job through `deploy/helm/data-generator/`. It assembles demo customer and transaction records from the Hugging Face datasets described in [AI/ML workflow](#aiml-workflow) and writes them directly into PostgreSQL. It is **not needed for a standard deployment** — the pre-seeded pgvector image already includes a representative dataset — but it is useful if you want to:

- Regenerate the dataset with a different size or distribution.
- Experiment with how customers, transactions, and regional QoE conditions are combined.
- Understand how the demo data is assembled by inspecting `data-generator/generate.py`.

**How it works:** the Job samples customer billing-cycle records, attaches Starlink QoE features, assigns transactions to customers, and recreates the `customers` and `transactions` tables. The Helm chart exposes settings such as `generator.nCustomers`, `generator.nTransactions`, and `generator.seed`. These affect the demo database, not the datasets used to train the models.

**Running the Job replaces existing customer and transaction data, including stored predictions.** Use a demo namespace where replacing those tables is intended.

After deploying the stack, run the following from the repository root. PostgreSQL and the `database-secret` Secret (containing `DATABASE_URL`) must already exist in the namespace, and the Job must be able to download the Hugging Face datasets.

```bash
# Use the NAMESPACE exported before deployment.

# For a repeat run, remove the previous Job after it has finished.
oc delete job data-gen-data-generator -n "$NAMESPACE" --ignore-not-found

# Generate 10,000 customers and 10,000 transactions across four regions.
# This target installs the Helm release and waits for the Job to complete.
make deploy-data-gen NAMESPACE="$NAMESPACE"

oc logs job/data-gen-data-generator -n "$NAMESPACE"
```

The Make target sets `generator.nCustomers=10000` and `generator.nTransactions=10000`; the chart's standalone defaults are 10,000 and 1 million, respectively. In the current generator, `nTransactions` controls the source transaction pool, from which it assigns one transaction per customer when sufficient records are available. To change the customer count or pool size, adjust these overrides in the `deploy-data-gen` target in `deploy/Makefile`.

Once generation succeeds, rerun scoring with the deployed models:

```bash
oc delete job scoring -n "$NAMESPACE" --ignore-not-found
make deploy-scoring NAMESPACE="$NAMESPACE"
oc wait --for=condition=complete job/scoring -n "$NAMESPACE" --timeout=600s
oc logs job/scoring -n "$NAMESPACE"
```

Check the final scored counts as described in [Verify the deployment](#verify-the-deployment), then refresh the dashboard page to load the new metrics.

### Delete

The root `undeploy-all` target removes the application, S4, and the local LLM, and deletes **all PVCs in `$NAMESPACE`**. This removes persisted database and S4 data in the default configuration; the namespace itself is retained.

```bash
make undeploy-all NAMESPACE="$NAMESPACE"
```

## Troubleshooting

### OGX agent returns "Internal server error"

The model ID configured in the backend does not match what OGX registered. Verify the available models:

```bash
oc exec -n "$NAMESPACE" deploy/ogx-ai -- \
  curl -s http://localhost:8321/v1/models | python3 -m json.tool
```

The model ID must match the backend chart's `ogx.modelId`, which deployment sets from `OGX_MODEL_ID`. For the default model, it is `llama-3-1-8b-instruct/meta-llama/Llama-3.1-8B-Instruct`. Check that `LLM_MODEL_NAME` and `LLM_URL` match the model served by your endpoint.

---

### KServe InferenceServices stuck in `Unknown` or `Loading`

This is expected until the ML training pipelines have written model files to S4. Check the model-serving status:

```bash
oc get inferenceservice -n "$NAMESPACE"
```

If pipelines have completed and models are still not ready, check that the `my-data-connection` secret points to the correct S4 S3 API endpoint and bucket.

---

### S4 connection or bucket errors from DSPA or pipelines

Check the S4 deployment, its S3 service, and the bucket-bootstrap Job in the storage namespace:

```bash
S4_NAMESPACE="${S4_NAMESPACE:-$NAMESPACE}"
oc rollout status deployment/aws-compatible-storage -n "$S4_NAMESPACE" --timeout=120s
oc get service aws-compatible-storage -n "$S4_NAMESPACE"
oc logs job/aws-compatible-storage-bucket-bootstrap -n "$S4_NAMESPACE"
```

The service should expose the S3 API on port 7480, and the bootstrap logs should confirm `Verified: mybucket` (or your configured bucket). If the volume is pending, check the PVC and `STORAGE_CLASS`. If storage is ready but a client fails, check its endpoint and bucket configuration and ensure `dashboard-dspa-secret` and `my-data-connection` use the S4 credentials configured at deployment.

For local dataset-upload failures, retrieve the S3 API route:

```bash
oc get route aws-compatible-storage-api -n "$S4_NAMESPACE" -o jsonpath='https://{.spec.host}{"\n"}'
```

The uploader must be able to reach this URL from your workstation. Use `S3_EXTERNAL_ENDPOINT` to override route discovery; the web UI route is not an S3 API endpoint.

---

### Scoring job completes but dashboard shows no metrics

The backend reads stored predictions from PostgreSQL for each dashboard request. Refresh the dashboard page after scoring completes. If metrics are still empty, check the final scored counts and failed-batch warnings in the scoring logs, then inspect the backend and predictor logs:

```bash
oc logs job/scoring -n "$NAMESPACE"
oc logs deployment/backend -n "$NAMESPACE" --tail=100
oc logs deployment/predictor -n "$NAMESPACE" --tail=100
```

Confirm you opened the frontend Route in the same namespace as the scoring Job. Resolve any database or inference errors before deleting and rerunning the scoring Job as shown under [Data Generator](#data-generator).

## Reference

- [TM Forum business assurance](https://www.tmforum.org/oda/solutions/business-assurance/) — telecom revenue protection, fraud management, and customer experience context.
- [Training datasets](#aiml-workflow) — source dataset cards, features, and prediction targets for this quickstart.
- [From raw data to model serving with OpenShift AI](https://developers.redhat.com/articles/2025/07/29/raw-data-model-serving-openshift-ai) — Red Hat blog with a related fraud-detection pipeline covering feature preparation, model training and validation, ONNX export, S3-compatible artifact storage, and KServe deployment.
- [Red Hat OpenShift AI 3.4 documentation](https://docs.redhat.com/en/documentation/red_hat_openshift_ai_self-managed/3.4) — platform setup, data science pipelines, and model serving.
- [Kubeflow Pipelines: compile a pipeline](https://www.kubeflow.org/docs/components/pipelines/user-guides/core-functions/compile-a-pipeline/) — define and compile workflows with the Python SDK. The quickstart's training implementations are in `demo/pipelines/`.
- [OGX (Open GenAI Stack)](https://github.com/ogx-ai/ogx) — the inference API server used between the backend agent and vLLM.
- [KServe documentation](https://kserve.github.io/website/) — model serving, inference protocols, and model storage.

## Tags

- **Title:** Detect Telco Revenue Losses with an AI Agent
- **Description:** Detect churn risk, billing fraud, and network QoE issues using a conversational AI agent backed by three ML models on OpenShift AI.
- **Industry:** Telecommunications
- **Product:** Red Hat OpenShift AI
- **Use case:** Revenue assurance, churn prediction, fraud detection, network QoE monitoring
- **Contributor org:** Red Hat
