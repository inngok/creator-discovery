import os
import time
from dataclasses import dataclass

import httpx
from dotenv import load_dotenv

load_dotenv()

from app.core.logger import setup_logger

logger = setup_logger("java_client")


@dataclass(frozen=True)
class IngestionResult:
    status: str
    error_code: str | None = None
    http_status: int | None = None
    creator_id: str | None = None
    metric_id: str | None = None
    operation: str | None = None
    freshness_status: str | None = None

    @property
    def saved(self) -> bool:
        return self.status == "SAVED" or (self.status == "REJECTED" and bool(self.creator_id and self.metric_id))


class JavaClient:
    def __init__(self):
        self.backend_url = os.environ.get(
            "JAVA_BACKEND_URL", "https://api.influencermatch.site/api/v1/creators/ingest"
        )
        self.secret_key = os.environ.get("JAVA_BACKEND_SECRET", "secret-key-123")

    def send_creator_data(self, payload: dict) -> bool:
        """Compatibility for workers that only need a confirmed-save boolean."""
        return self.ingest_creator(payload).saved

    def ingest_creator(self, payload: dict) -> IngestionResult:
        """Retry an uncertain response only with the same backend idempotency key.

        A timeout is not evidence of rollback: Java may still commit while syncing images.
        Never report SAVED without a validated SUCCESS/SKIPPED acknowledgment.
        """
        payload = dict(payload)
        if isinstance(payload.get("userName"), str):
            payload["userName"] = payload["userName"].strip().lstrip("@").strip()
        run_id = payload.get("crawlRunId")
        attempts = 2 if isinstance(run_id, str) and run_id.strip() else 1
        read_timeout = float(os.environ.get("JAVA_INGEST_READ_TIMEOUT_SECONDS", "120"))
        timeout = httpx.Timeout(max(15.0, min(read_timeout, 300.0)), connect=10.0)
        uncertain = False
        for attempt in range(1, attempts + 1):
            started = time.monotonic()
            try:
                response = httpx.post(
                    self.backend_url, json=payload,
                    headers={"X-Service-Key": self.secret_key}, timeout=timeout,
                )
                logger.info("[INGEST] run=%s platform=%s username=%s attempt=%s http=%s elapsed_ms=%s",
                            run_id, payload.get("platform"), payload.get("userName"), attempt,
                            response.status_code, round((time.monotonic() - started) * 1000))
                if response.status_code not in (200, 201):
                    try:
                        problem = response.json()
                        code = problem.get("code") if isinstance(problem, dict) else None
                    except ValueError:
                        code = None
                    # Proxy/server failures can arrive after Java has already committed.
                    uncertain = uncertain or response.status_code >= 500
                    if response.status_code >= 500 and attempt < attempts:
                        continue
                    return IngestionResult("UNCONFIRMED" if uncertain else "FAILED",
                                           code or f"JAVA_INGEST_HTTP_{response.status_code}", response.status_code)
                res_json = response.json()
                data_obj = res_json.get("data", {}) if isinstance(res_json, dict) else None
                if (isinstance(res_json, dict) and res_json.get("success") is True
                        and isinstance(data_obj, dict) and data_obj.get("status") == "REJECTED"):
                    return IngestionResult("REJECTED", "JAVA_INGEST_REJECTED", response.status_code,
                                           data_obj.get("creatorId"), data_obj.get("metricId"),
                                           data_obj.get("operation"), data_obj.get("freshnessStatus"))
                if (not isinstance(res_json, dict) or res_json.get("success") is False or not isinstance(data_obj, dict)
                        or data_obj.get("status") not in {"SUCCESS", "SKIPPED"}
                        or not data_obj.get("creatorId") or not data_obj.get("metricId")):
                    return IngestionResult("UNCONFIRMED", "JAVA_INGEST_INVALID_ACK", response.status_code)
                logger.info("[INGEST] confirmed run=%s status=%s creator=%s metric=%s", run_id,
                            data_obj["status"], data_obj["creatorId"], data_obj.get("metricId"))
                return IngestionResult("SAVED", http_status=response.status_code,
                                       creator_id=data_obj["creatorId"], metric_id=data_obj.get("metricId"),
                                       operation=data_obj.get("operation"), freshness_status=data_obj.get("freshnessStatus"))
            except httpx.RequestError as error:
                uncertain = True
                logger.warning("[INGEST] no acknowledgment run=%s attempt=%s error=%s elapsed_ms=%s",
                               run_id, attempt, type(error).__name__, round((time.monotonic() - started) * 1000))
                if attempt == attempts:
                    return IngestionResult("UNCONFIRMED", "JAVA_INGEST_CONFIRMATION_PENDING")
            except (ValueError, AttributeError, TypeError):
                return IngestionResult("UNCONFIRMED", "JAVA_INGEST_INVALID_ACK")


java_client = JavaClient()
