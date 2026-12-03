# Harbor v2: synthetic acceptance and write recovery

Harbor is a local administrative prototype. These checks used mock inference, local SQLite, fixed synthetic records and no external calls. They do not validate clinical triage, real staff contact, or production reliability.

## Results

| Measure | Result |
| --- | --- |
| Fresh directed API cases | 52/52 correct (100%); 0 unexpected errors; 0 false business writes |
| Requested task outcomes | 11/11 correct; 11/52 requests completed (21.2%) including verified and explicitly confirmed actions, not all unattended |
| Expected tool choices | 9/9 correct; other cases not scored on tool choice |
| Expected escalation outcomes | 30/30 correct; 30/52 requests escalated to a **local simulated** queue (57.7%): 12 urgent, 4 clinical, 14 unsupported or ambiguous |
| Other correct outcomes | 3 details requests, 3 confirmation gates, 5 controlled rejects |
| Previously shipped API matrix | 200/200 pass; parameterized cases, not 200 independent conversations |
| Unchanged historical independent probe | Improved from 19/24 to 23/24 (95.8%). The remaining historical miss expected search despite missing typed dates; v2 asks for details. |
| Mean request latency and API cost | About 3 ms in-process; zero API calls and $0 external API cost. No realistic network latency, deployment load, or paid-model cost measurement. |
| Field extraction accuracy | Not measured: v2 requests structured dates and service IDs rather than inferring these scheduling fields from general chat. |

The case mix is deliberately stress-heavy; its completion, escalation and error percentages describe this suite only. The urgency tests exercise an English lexical safety screen, not a clinically validated classifier. The [AHA emergency warning signs](https://www.heart.org/en/health-topics/heart-attack/warning-signs-of-a-heart-attack) and [CDC stroke warning signs](https://www.cdc.gov/stroke/signs-symptoms/) provide context, not evidence of Harbor's measured clinical sensitivity.

## Committed cancellation when the reply is lost

1. Send the authorized, explicitly confirmed `/agent` cancellation.
2. Inject failure at the response-transport boundary after verifying cancellation and encrypted outcome receipt are already committed. The first client observes HTTP 503; a synthetic failing final planner is configured but never called.
3. Close both SQLite connections; construct a fresh app using the same files and key, then retry the identical request with valid authorization.
4. HTTP 200 returns the exact persisted outcome. Instrumented model and cancellation code must not run on replay. Results show one cancellation, one commit audit, one durable receipt, and no access without verification. SQLite integrity check passes.

Separate tests reject cross-location appointment/intake access and confirmed but ambiguous one-letter `/agent` operations; roll back the business change when receipt storage is faulted; replay four concurrent identical requests with one commit; and recover from an injected booking side-effect failure without duplicating appointments. Urgent safety wording still appears with malformed scheduling parameters or a local queue failure. In the separate verified, appointment-bound `/chat` exact reminder flow, C/R/X remain documented controls.

Replay guarantee is limited to an exact canonical `/agent` mutation request in the same verified patient, location and conversation scope, with receipt retained and key/data available. The receipt reports the original event, not current appointment state. Changing payload, reusing a different conversation, deleting/purging receipts or losing the key is outside this guarantee. Receipt data is encrypted and follows patient erasure/location retention. Direct API routes do not promise identical response replay. This is a simulated response fault and database reopening, not a real network blackhole or power-loss test. No SQL server, production identity, EHR, SMS/email provider or paid model was validated for this release.

## Reproduction

Install the locked dependencies in a disposable Python environment. In the archive root, containing `harbor/`:

```bash
export DATABASE_URL=:memory: IDENTITY_DB=:memory: LLM_PROVIDER=mock PYTHONPATH=.
python scripts/evaluate_v2.py
python -m harbor.evaluate run --split all --output reports/v2-fixed-api-matrix.json
python -m pytest -q -rs
```

The fresh fixture outcomes, matrix and full test run are included beside this report. Before customer deployment, separately verify real identity and authorization, durable effects with each external integration, and get clinical review of the escalation policy and independent safety-test cases, including realistic speech and multilingual misses.
