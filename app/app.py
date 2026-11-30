"""SIS 3 orders API: a tiny HTTP service that runs on ECS Fargate behind an ALB.

GET  /          -> service info (version = image tag)
GET  /health    -> 200, used by the ALB health check (does not touch AWS)
POST /payments  -> publishes a PaymentReceived domain event to SNS, returns 202
"""
import json
import os
import signal
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import boto3

PORT = int(os.environ.get("PORT", "8080"))
VERSION = os.environ.get("APP_VERSION", "dev")
TOPIC_ARN = os.environ.get("TOPIC_ARN", "")
STARTED = time.time()

# credentials come from the ECS task role automatically - no keys in the image
sns = boto3.client("sns") if TOPIC_ARN else None


def log(level="INFO", message="", **fields):
    """Structured log: one JSON object per line (level, time, service + any fields)."""
    print(json.dumps({"level": level, "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                      "service": "orders-api", "version": VERSION, "message": message, **fields}),
          flush=True)


class Handler(BaseHTTPRequestHandler):
    correlation_id = "none"

    def _start(self):
        # reuse the caller's id if given, otherwise create one; it travels API -> SNS -> SQS -> Lambda
        self.correlation_id = self.headers.get("X-Correlation-Id") or str(uuid.uuid4())

    def _send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Correlation-Id", self.correlation_id)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._start()
        if self.path == "/health":
            self._send(200, {"status": "ok"})
        elif self.path == "/":
            self._send(200, {
                "service": "sis3-orders-api",
                "version": VERSION,
                "host": os.uname().nodename,
                "uptime_s": round(time.time() - STARTED),
            })
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        self._start()
        if self.path != "/payments":
            self._send(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payment = json.loads(self.rfile.read(length) or b"{}")
            for field in ("paymentId", "account", "amount"):
                if field not in payment:
                    log("WARN", "validation failed", correlationId=self.correlation_id, missing=field)
                    self._send(400, {"error": f"missing field: {field}"})
                    return
        except (ValueError, json.JSONDecodeError):
            log("WARN", "invalid JSON body", correlationId=self.correlation_id)
            self._send(400, {"error": "body must be JSON"})
            return

        if sns is None:
            self._send(503, {"error": "TOPIC_ARN is not configured"})
            return

        try:
            resp = sns.publish(
                TopicArn=TOPIC_ARN, Message=json.dumps(payment),
                MessageAttributes={"correlationId": {"DataType": "String",
                                                     "StringValue": self.correlation_id}})
        except Exception as err:  # SNS down / no permission -> 502, not a crashed thread
            log("ERROR", "publish to SNS failed", correlationId=self.correlation_id,
                paymentId=payment["paymentId"], error=str(err))
            self._send(502, {"error": "could not publish event"})
            return
        log("INFO", "PaymentReceived published", correlationId=self.correlation_id,
            paymentId=payment["paymentId"], snsMessageId=resp["MessageId"])
        self._send(202, {"published": True, "paymentId": payment["paymentId"],
                         "snsMessageId": resp["MessageId"]})

    def log_message(self, fmt, *args):
        # one JSON line per request to stdout -> CloudWatch Logs
        if self.path == "/health":
            return  # ALB health checks every 15 s would drown the useful logs
        log("INFO", "request", correlationId=self.correlation_id, method=self.command,
            path=self.path, status=args[1] if len(args) > 1 else None)


def shutdown(signum, frame):
    log("INFO", "SIGTERM received, shutting down")
    sys.exit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, shutdown)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log("INFO", "started", port=PORT)
    server.serve_forever()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, shutdown)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log(event="started", port=PORT, version=VERSION)
    server.serve_forever()
