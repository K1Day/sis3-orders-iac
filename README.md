# SIS 3 — Orders system as code (AWS CloudFormation)

Everything from weeks 9–10 rebuilt as code: a container API on **ECS Fargate behind an ALB**
publishes a `PaymentReceived` event to **SNS** → **SQS** queue (with **DLQ**) →
**idempotent Lambda** consumer → **DynamoDB**. No console clicks, no secrets in the repo.

```
client ─HTTP─> ALB ─> ECS Fargate (api) ─sns:Publish─> SNS topic
                                                          │ raw delivery
                                                          ▼
                     DynamoDB <─ Lambda (idempotent) <─ SQS queue ──5 fails──> DLQ
```

## Deploy (one command)

Run in AWS CloudShell (it already has AWS CLI, Docker and git):

```bash
git clone <this-repo-url> sis3 && cd sis3
chmod +x deploy.sh destroy.sh
./deploy.sh dev
```

The script deploys 2 stacks: `sis3-<env>-ecr` (repository) and `sis3-<env>-app` (everything else).
The image tag is the git commit SHA. At the end it prints `ServiceUrl`.

A second, independent copy (reproducibility test): `./deploy.sh defence`

## Test

```bash
URL=<ServiceUrl from the outputs>
curl $URL                                   # service info + version (= git SHA)
curl -X POST $URL/payments -H 'Content-Type: application/json' \
  -d '{"paymentId":"p-1","account":"acc-1","amount":100}'
# send the same paymentId again -> balance does NOT change (DUPLICATE_SKIPPED in Lambda logs)
curl -X POST $URL/payments -H 'Content-Type: application/json' \
  -d '{"paymentId":"p-2","account":"acc-1","amount":5,"poison":true}'
# poison -> fails 5 times -> lands in the DLQ
```

## Clean up

```bash
./destroy.sh dev
./destroy.sh defence
```

## What is where

| Requirement | Where in code |
|---|---|
| SQS + DLQ, maxReceiveCount | `infra/app.yaml` → `PaymentsQueue`, `PaymentsDlq` (maxReceiveCount 5) |
| Domain event | `PaymentEventsTopic` (SNS), published by `app/app.py` on `POST /payments` |
| Idempotent consumer | `ConsumerFunction` — dedup key `paymentId`, conditional write in a transaction |
| ECR immutable tags + lifecycle | `infra/ecr.yaml` (IMMUTABLE, untagged expire 1 day, keep last 20) |
| ECS Fargate behind ALB | `Service`, `LoadBalancer`, `TargetGroup` (type ip), circuit breaker with rollback |
| Two roles | `ExecutionRole` (pull image, write logs) and `TaskRole` (only `sns:Publish` to this topic) |
| Logs with retention | `ApiLogGroup`, `ConsumerLogGroup` (`LogRetentionDays`, default 3) |
| Parameters, no secrets | `EnvName`, `ImageUri`, `DesiredCount`, `LogRetentionDays`; no keys in code |

## Prerequisites (one time)

The IAM user needs permissions for CloudFormation, IAM (create roles), EC2/VPC, ELB, ECS, ECR,
SNS, SQS, Lambda, DynamoDB and CloudWatch Logs (simplest for a lab account: `AdministratorAccess`).
Region: `us-east-1` (change with `export AWS_REGION=...`).

Cost: ~$0.03–0.05/hour while running (ALB + 1 small Fargate task). Run `destroy.sh` after the demo.

Practice 7: CI/CD test
## Observability (Practice 8)

### Custom metric
The consumer Lambda writes a log line in Embedded Metric Format (EMF) for every message it handles.
CloudWatch turns it into a metric:

- Namespace: `SIS3/Payments`
- Metric: `PaymentsHandled` (Count)
- Dimension: `Result` (`PROCESSED`, `DUPLICATE_SKIPPED` or `FAILED`)

I used only one dimension with three possible values, so there is no extra cost.
Payment IDs stay in the log line and are not used as dimensions.

### Logs Insights query
Saved in CloudWatch as `payments-by-result`. It counts how many payments ended with each result:

```
fields @timestamp, result, paymentId
| filter ispresent(result)
| stats count(*) as n by result
| sort n desc
```

### Alarm
`sis3-dlq-not-empty` watches the dead-letter queue (metric `ApproximateNumberOfMessagesVisible`, Maximum,
1 minute, 1 of 1 datapoints, threshold > 0). I chose it because a message in the DLQ means a payment
failed all retries and someone has to look at it. Missing data is treated as not breaching, because an empty
queue sends no data. The alarm sends an email through an SNS topic. I confirmed the email subscription and
tested the alarm with a poison message, which moved to ALARM and sent the email.

### Tracing
Active tracing (Lambda service traces) is turned on for the consumer function. The trace map shows
Client, the Lambda service and the Lambda function. The timeline of one trace shows the Init phase
(cold start) separately from the function itself.

### Dashboard
`dashboard.json` is the exported CloudWatch dashboard `sis3-dashboard`. It has the alarm status and one
widget for each signal:

- Traffic: payments processed
- Errors: failed payments
- Latency: Lambda Duration p99
- Saturation: age of the oldest message in the main queue
