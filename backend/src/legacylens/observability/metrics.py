"""Prometheus metrics. Labels hold identifiers and codes, never names, paths or source text."""

from prometheus_client import Counter, Histogram

_SLOW = (0.1, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 900)

HTTP_REQUESTS = Counter(
    "legacylens_http_requests_total", "HTTP requests", ["method", "route", "status"]
)
HTTP_LATENCY = Histogram("legacylens_http_request_seconds", "HTTP latency", ["route"])

JOBS = Counter("legacylens_jobs_total", "Finished job attempts", ["job_type", "final_state"])
JOB_DURATION = Histogram(
    "legacylens_job_duration_seconds",
    "Duration of one job attempt",
    ["job_type", "outcome"],
    buckets=_SLOW,
)

FILES_SCANNED = Counter("legacylens_files_scanned_total", "Scanned files", ["language", "status"])
PARSER_ERRORS = Counter(
    "legacylens_parser_errors_total", "Files that were not fully parsed", ["language", "code"]
)
CLAIMS = Counter(
    "legacylens_evidence_claims_total", "Generated claims", ["support_status", "artifact_type"]
)
ANSWERS = Counter("legacylens_questions_total", "Answered or declined questions", ["outcome"])
MODEL_REQUESTS = Counter(
    "legacylens_model_requests_total", "Model requests", ["model", "task", "status"]
)
MODEL_LATENCY = Histogram(
    "legacylens_model_latency_seconds", "Model latency", ["model", "task"], buckets=_SLOW
)
SQL_VALIDATIONS = Counter(
    "legacylens_sql_validation_total", "Validated scripts", ["dialects", "outcome", "comparison"]
)
SQL_SCRIPTS = Counter("legacylens_sql_scripts_total", "Converted scripts", ["mode"])
FINDINGS = Counter(
    "legacylens_quality_findings_total", "Recorded findings", ["tool", "severity", "rule_id"]
)
