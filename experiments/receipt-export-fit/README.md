# MLflow fit experiment (ADR-041)

Checks that a self-hosted MLflow 3 server can take Cardea receipts as plain OpenTelemetry spans and score them with an asynchronous LLM judge. It is an observation harness, not Cardea's exporter; that lives in `apps/api/src/cardea/service/receipt_export.py`. See [ADR-041](../../docs/decisions/041-receipt-trace-export-and-gate-judges.md) and the recorded [evidence](../../docs/decisions/mlflow-fit-evidence-2026-12-08.json).

- `stub_llm.py`: an OpenAI-compatible chat-completions stub on loopback. It answers every request with a fixed verdict (`result` 4) and appends each request body to a JSONL file, so the test needs no model key and shows exactly what the judge sent.
- `fit.py`: creates an AI Gateway endpoint `cardea-judge` that points at the stub, registers and starts a judge on experiment `cardea-gates`, exports one `invoke_agent` root with two `execute_tool` children, waits for the assessment and tries two search filters.
- `fit2.py`: reuses the gateway endpoint. Exports one trace per receipt (root `execute_tool` span) with `mlflow.traceTag.*` attributes on experiment `cardea-gates-2`, starts a judge filtered on `tags.\`cardea.operation.effect\` = 'effect'`, and checks that only the effect trace is scored.

All data is fictional.

## Reproduce

Python 3.12 or later, in a fresh virtual environment outside the repository:

```sh
uv venv /tmp/mlflow-fit/.venv && . /tmp/mlflow-fit/.venv/bin/activate
uv pip install mlflow==3.18.0 opentelemetry-sdk==1.45.2 opentelemetry-exporter-otlp-proto-http==1.45.2
```

These pins resolve together. The recorded run used `opentelemetry-sdk` 1.46.1, which MLflow pulled in unpinned; see the evidence file.

1. Start the stub (any free port):

   ```sh
   python -I experiments/receipt-export-fit/stub_llm.py 18081 /tmp/mlflow-fit/stub-requests.jsonl &
   ```

2. Start MLflow with a SQLite store. The two gateway variables let the gateway call the `http` loopback stub; by default it refuses `http` and private-address `api_base` values. Use them only for this test. The trace-completion buffer defaults to 300 s; 5 s keeps the run short.

   ```sh
   MLFLOW_GATEWAY_API_BASE_ALLOWED_SCHEMES=http,https \
   MLFLOW_GATEWAY_API_BASE_ALLOW_PRIVATE_IPS=true \
   MLFLOW_ONLINE_SCORING_DEFAULT_TRACE_COMPLETION_BUFFER_SECONDS=5 \
   mlflow server --host 127.0.0.1 --port 18080 \
     --backend-store-uri sqlite:////tmp/mlflow-fit/mlflow.db \
     --default-artifact-root /tmp/mlflow-fit/artifacts &
   ```

   Without `MLFLOW_CRYPTO_KEK_PASSPHRASE` the server warns that it encrypts gateway secrets with a default passphrase. That is acceptable for this loopback test only.

3. Run the two scripts in order (`fit.py` creates the gateway endpoint that `fit2.py` uses):

   ```sh
   python -I experiments/receipt-export-fit/fit.py http://127.0.0.1:18080 http://127.0.0.1:18081/v1
   python -I experiments/receipt-export-fit/fit2.py http://127.0.0.1:18080
   ```

   Each waits up to five minutes for the judge, which runs once a minute in the server's job runner. `fit2.py` then waits one more tick to show that the read trace stays unscored.

4. Stop the two background processes by their PIDs (`kill <pid>`) and delete `/tmp/mlflow-fit`.

Expected output: `fit.py` prints one trace whose request and response are the run's objective and final message, with assessment `tool_call_quality` 4; `fit2.py` prints two traces with `cardea.*` tags, an `effect_quality` assessment on the push only, and the tag filters matching 2 and 1 traces. `stub-requests.jsonl` holds the two judge requests.
