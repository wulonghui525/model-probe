"""Small local monitoring backend: read-only inventory, bounded requests, history and schedules."""

from __future__ import annotations

import argparse
import base64
import binascii
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from importlib.metadata import PackageNotFoundError, version
import json
import logging
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid

from provider_inventory import DEFAULT_DB, REASONING_EFFORTS, Provider, api_base_url, endpoint_reason, load_providers, local_provider, model_choices
from assessment import reference_members
from reply_artifacts import extract_html
from assessment import assess_fingerprint

PELICAN_PROMPT = "创建一个HTML，内容是SVG绘制一个鹈鹕骑自行车的2D动画，你不需要任何测试，不用任何技能"
KINDS = {"fingerprint", "pelican"}
ACTIVE = {"queued", "running"}
WINDOWS = sys.platform == "win32"
DEFAULT_DATA = (Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "模型监测台" / "data"
                if WINDOWS else Path.home() / ".local" / "share" / "lm-monitor")
REQUEST_TIMEOUT = 240.0
# Detailed SVG/HTML output can take longer than numeric fingerprint samples.
PELICAN_REQUEST_TIMEOUT = 600.0
REFERENCE_CHECK_INTERVAL = 3600
logger = logging.getLogger(__name__)


def monitor_options(params):
    """Validate optional overrides before saving a plan or creating paid work."""
    model = params.get("model_override")
    if model is not None:
        if not isinstance(model, str) or len(model) > 200 or any(ord(char) < 32 for char in model):
            raise ValueError("监测模型名称无效")
        model = model.strip() or None
    effort = params.get("reasoning_effort", "inherit")
    if not isinstance(effort, str) or effort not in REASONING_EFFORTS | {"inherit", "default"}:
        raise ValueError("请选择有效的推理强度")
    return {"model_override": model, "reasoning_effort": effort}


def now():
    """Use explicit local offsets in persisted records and UI dates."""
    return datetime.now().astimezone().isoformat()


def event_time(value):
    """Compare UTC imports and local timestamps by time, with unknown dates last in descending lists."""
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError, OverflowError):
        return 0


def summarize_token_usage(jobs):
    """Sum reported request usage, including retries, without guessing missing values.

    Totals prefer the upstream total or a valid input/output sum. Cached and reasoning
    tokens are subsets, never extra charges added to that total. Partial sums describe
    only known usage; coverage counts let callers distinguish them from complete usage.
    Deriving this from attempts also makes existing saved records available unchanged.
    """
    totals = dict.fromkeys(("input_tokens", "output_tokens", "total_tokens", "cached_tokens", "reasoning_tokens"))
    requests = 0
    reported = 0
    for job in jobs:
        attempted = 0
        for attempt in job.get("attempts", []):
            count = attempt.get("request_count")
            if type(count) is not int or count <= 0:
                continue
            attempted += count
            usage = attempt.get("usage")
            if not isinstance(usage, dict):
                continue
            inputs = usage.get("input_tokens_details")
            outputs = usage.get("output_tokens_details")
            values = {"input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
                      "total_tokens": usage.get("total_tokens"),
                      "cached_tokens": inputs.get("cached_tokens") if isinstance(inputs, dict) else None,
                      "reasoning_tokens": outputs.get("reasoning_tokens") if isinstance(outputs, dict) else None}
            values = {key: value if type(value) is int and value >= 0 else None for key, value in values.items()}
            if values["total_tokens"] is None and values["input_tokens"] is not None and values["output_tokens"] is not None:
                values["total_tokens"] = values["input_tokens"] + values["output_tokens"]
            if values["total_tokens"] is not None:
                reported += 1
            for key, value in values.items():
                if value is not None:
                    totals[key] = (totals[key] or 0) + value
        recorded = job.get("request_count")
        # A saved request count can include an attempt whose final metadata was lost.
        requests += max(attempted, recorded if type(recorded) is int and recorded >= 0 else 0)
    return {**totals, "request_count": requests, "reported_requests": reported,
            "complete": requests > 0 and reported == requests}


def write_text(path, text):
    """Publish a complete artifact before a database record refers to it."""
    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)


class Backend:
    """Own the app database and request queue; secrets remain in private Python memory."""

    def __init__(self, data_dir=DEFAULT_DATA, source_db=DEFAULT_DB, *, collector=None,
                 detector_factory=None, challenge_factory=None, start_scheduler=True, source_locked=False):
        self.root = Path(data_dir).expanduser().resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        (self.root / "runs").mkdir(mode=0o700, exist_ok=True)
        self.source_db = Path(source_db).expanduser()
        self.lock = threading.RLock()
        self.engine_lock = threading.Lock()
        self.stop = threading.Event()
        self.connection = sqlite3.connect(self.root / "monitor.db", check_same_thread=False)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS enabled (id TEXT PRIMARY KEY, enabled INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS plans (id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS provider_settings (id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS providers (id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS settings (id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS jobs_history_round ON jobs (
                json_extract(data, '$.provider_id'),
                COALESCE(NULLIF(json_extract(data, '$.batch_id'), ''), id),
                julianday(json_extract(data, '$.created_at')) DESC
            );
            CREATE INDEX IF NOT EXISTS jobs_history_filter ON jobs (
                json_extract(data, '$.kind'), json_extract(data, '$.status'),
                substr(json_extract(data, '$.created_at'), 1, 10)
            );
        """)
        self.connection.commit()
        for name in ("monitor.db", "monitor.db-wal", "monitor.db-shm"):
            path = self.root / name
            if path.exists():
                os.chmod(path, 0o600)
        self.jobs = self._load("jobs")
        self.plans = self._load("plans")
        self.provider_settings = self._load("provider_settings")
        self.providers = self._load("providers")
        self.settings = self._load("settings")
        self.source_locked = source_locked
        self.ccswitch_settings = self.settings.get("ccswitch", {"id": "ccswitch", "enabled": True, "path": str(self.source_db)})
        if not source_locked:
            self.source_db = Path(self.ccswitch_settings["path"]).expanduser()
        self.runtime_keys = {}
        self.credential_errors = {}
        self.sync_status = {"last_synced_at": None, "added": 0, "updated": 0, "removed": 0}
        self.cancelled = {}
        self.provider_locks = {}
        self.endpoint_locks = {}
        self.processes = {}
        self.blocked = set()
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="monitor")
        self.collector = collector or self._collect_process
        self.detector_factory = detector_factory
        self.challenge_factory = challenge_factory
        self.detector = None
        self.reference_next_check = 0.0
        self.analysis_cache = {}
        self.inventory_error = ""
        self._closed = False
        try:
            self.engine = {"ready": True, "version": version("lmfpd"), "message": "本地指纹引擎已安装"}
        except PackageNotFoundError:
            self.engine = {"ready": bool(detector_factory), "version": "", "message": "尚未安装 lmfpd，请运行安装脚本"}
        self.engine["reference"] = self.reference_status()
        # Never replay a request after restart; an interrupted upstream request may have been billed.
        for job in self.jobs.values():
            if job["status"] in ACTIVE:
                job.update(status="interrupted", progress="应用退出中断，未自动重发", finished_at=now())
                self._save("jobs", job)
        for plan in self.plans.values():
            plan["next_run"] = self._next_run(plan) if plan["enabled"] else None
            self._save("plans", plan)
        self.scheduler = None
        if start_scheduler:
            self.scheduler = threading.Thread(target=self._schedule_loop, name="scheduler", daemon=True)
            self.scheduler.start()

    def _load(self, table):
        """Read app-owned JSON records without touching the source database."""
        return {row[0]: json.loads(row[1]) for row in self.connection.execute(f"SELECT id,data FROM {table}")}

    def _save(self, table, record):
        """Serialize all app database writes under one small shared lock."""
        with self.lock:
            self.connection.execute(f"INSERT OR REPLACE INTO {table}(id,data) VALUES (?,?)",
                                    (record["id"], json.dumps(record, ensure_ascii=False)))
            self.connection.commit()

    def _update(self, job_id, **fields):
        """Commit an observable state transition for one detection item."""
        with self.lock:
            self.jobs[job_id].update(fields)
            self._save("jobs", self.jobs[job_id])

    def _job_snapshot(self, job):
        """Overlay active capture evidence without changing the worker's saved state.

        The capture process publishes request metadata before returning its final result.
        Reading that metadata keeps in-flight requests visible; saved attempts remain
        authoritative so completed validation and request counts are never duplicated.
        """
        result = json.loads(json.dumps(job))
        if job["status"] not in ACTIVE:
            return result
        attempts = result.setdefault("attempts", [])
        replies = result.setdefault("replies", [])
        saved_dirs = {attempt.get("relative_dir") for attempt in attempts}
        saved_samples = {(attempt.get("sample"), attempt.get("attempt")) for attempt in attempts}
        reply_paths = {reply.get("path") for reply in replies}
        try:
            folder = self._inside(Path("runs") / job["id"])
            evidence_files = sorted(folder.glob("sample-*-attempt-*/attempt.json"))
        except (OSError, ValueError):
            return result
        for candidate in evidence_files:
            match = re.fullmatch(r"sample-([1-9]\d*)-attempt-([1-9]\d*)", candidate.parent.name)
            if not match:
                continue
            sample, attempt_number = map(int, match.groups())
            relative_dir = str(candidate.parent.relative_to(self.root))
            if relative_dir in saved_dirs or (sample, attempt_number) in saved_samples:
                continue
            try:
                evidence = self._inside(candidate.relative_to(self.root))
                captured = json.loads(evidence.read_text(encoding="utf-8"))
                if not isinstance(captured, dict):
                    continue
                count = captured.get("request_count")
                if type(count) is not int or count < 0:
                    continue
                reply_path = self._inside(candidate.parent.relative_to(self.root) / "reply.raw.txt")
            except (OSError, ValueError, UnicodeError):
                # A capture rewrites this small JSON snapshot; retry a partial write on the next poll.
                continue
            captured.update(sample=sample, attempt=attempt_number,
                            label=f"样本 {sample} · 尝试 {attempt_number}", relative_dir=relative_dir)
            attempts.append(captured)
            result["request_count"] = result.get("request_count", 0) + count
            result["retry_count"] = result.get("retry_count", 0) + int(attempt_number > 1 and count > 0)
            relative_reply = str(reply_path.relative_to(self.root))
            if reply_path.is_file() and relative_reply not in reply_paths:
                replies.append({"label": captured["label"], "path": relative_reply})
                reply_paths.add(relative_reply)
        return result

    def _inventory(self):
        """Merge local entries and live CCSwitch config; cached source metadata never authorizes requests."""
        with self.lock:
            providers = []
            self.inventory_error = ""
            if self.ccswitch_settings["enabled"]:
                try:
                    providers = load_providers(self.source_db)
                    if any(p.id in self.providers and self.providers[p.id]["provider_source"] == "local" for p in providers):
                        raise ValueError("Provider ID collision")
                except (OSError, sqlite3.Error, ValueError):
                    providers = []
                    self.inventory_error = "CCSwitch 同步失败，来源监测已暂停；手工供应商仍可使用"
                else:
                    # Only a successful source snapshot can confirm removal; read failures preserve identity.
                    changes = {"added": 0, "updated": 0, "removed": 0}
                    present = {p.id for p in providers}
                    for order, provider in enumerate(providers):
                        record = {"id": provider.id, "provider_source": "ccswitch", "metadata": provider.metadata(),
                                  "order": order, "source_status": "available"}
                        old = self.providers.get(provider.id)
                        if old != record:
                            changes["updated" if old else "added"] += 1
                            self._save("providers", record)
                            self.providers[provider.id] = record
                    # Leave restored and newly discovered identities off unless the user already enabled them.
                    for record in self.providers.values():
                        if record["provider_source"] == "ccswitch" and record["id"] not in present and record["source_status"] != "missing":
                            record["source_status"] = "missing"
                            self._save("providers", record)
                            self.connection.execute("INSERT OR REPLACE INTO enabled VALUES (?,0)", (record["id"],))
                            self.connection.commit()
                            changes["removed"] += 1
                    self.sync_status = {"last_synced_at": now(), **changes}
            if self.inventory_error or not self.ccswitch_settings["enabled"]:
                reason = self.inventory_error or "CCSwitch 接入已关闭"
                providers = [Provider(record["id"], record["metadata"]["name"], False,
                                      record["metadata"].get("base_url", ""), record["metadata"].get("model", ""),
                                      record["metadata"].get("api", ""), reason=reason,
                                      reasoning_effort=record["metadata"].get("reasoning_effort"))
                             for record in sorted(self.providers.values(), key=lambda row: row.get("order", 0))
                             if record["provider_source"] == "ccswitch" and record["source_status"] != "missing"]
            for record in sorted(self.providers.values(), key=lambda row: (row.get("created_at", ""), row["id"])):
                if record["provider_source"] != "local" or record.get("archived"):
                    continue
                key = self.runtime_keys.get(record["id"], "")
                provider = local_provider(record, record["id"], key, record.get("config_revision", 0))
                if not key:
                    provider.reason = self.credential_errors.get(record["id"], "本地凭据尚未解锁，请重新打开应用或编辑 Key")
                providers.append(provider)
            return providers

    def sync_ccswitch(self, params=None):
        """Read source config only; never copy local entries or credentials into CCSwitch."""
        self._inventory()
        return {**self.sync_status, "enabled": self.ccswitch_settings["enabled"], "error": self.inventory_error}

    def configure_ccswitch(self, params):
        """Persist source access preferences; switching databases cannot enable a different account implicitly."""
        with self.lock:
            settings = dict(self.ccswitch_settings)
            if "enabled" in params:
                if type(params["enabled"]) is not bool:
                    raise ValueError("接入开关无效")
                settings["enabled"] = params["enabled"]
            if "path" in params:
                if self.source_locked:
                    raise ValueError("数据库位置由 LM_MONITOR_SOURCE_DB 指定")
                value = params["path"]
                if not isinstance(value, str) or not value or len(value) > 4000:
                    raise ValueError("数据库位置无效")
                path = Path(value).expanduser().resolve()
                if any(j["status"] in ACTIVE and j.get("provider_source", "ccswitch") == "ccswitch" for j in self.jobs.values()):
                    raise ValueError("请先取消或等待 CCSwitch 任务完成，再更换数据库")
                if path != self.source_db.resolve():
                    for record in self.providers.values():
                        if record["provider_source"] == "ccswitch":
                            self.connection.execute("INSERT OR REPLACE INTO enabled VALUES (?,0)", (record["id"],))
                    self.connection.commit()
                settings["path"] = str(path)
                self.source_db = path
            self._save("settings", settings)
            self.ccswitch_settings = settings
        return self.sync_ccswitch()

    def local_credentials(self, params=None):
        """Internal desktop-only ciphertext transfer; never include this method in renderer IPC."""
        with self.lock:
            return [{"id": row["id"], "encrypted_key": row["encrypted_key"]} for row in self.providers.values()
                    if row["provider_source"] == "local" and not row.get("archived")]

    def load_local_credentials(self, params):
        """Install startup credentials in memory only, before local sampling becomes available."""
        with self.lock:
            keys = params.get("keys", {})
            errors = params.get("errors", {})
            valid = {r["id"] for r in self.providers.values() if r["provider_source"] == "local" and not r.get("archived")}
            if not isinstance(keys, dict) or not isinstance(errors, dict) or set(keys) - valid or set(errors) - valid:
                raise ValueError("本地凭据记录无效")
            if any(not isinstance(key, str) or not key or len(key) > 8192 or any(ord(c) < 32 for c in key) for key in keys.values()):
                raise ValueError("本地凭据无效")
            self.runtime_keys = dict(keys)
            self.credential_errors = {identifier: "本地 Key 无法解密，请编辑并重新填写" for identifier in errors}
        return {"loaded": len(keys)}

    def save_provider(self, params):
        """Save only allowlisted local config and encrypted Key; plaintext is memory-only."""
        with self.lock:
            identifier = params.get("id")
            old = self.providers.get(identifier) if isinstance(identifier, str) else None
            if identifier and (not old or old["provider_source"] != "local" or old.get("archived")):
                raise ValueError("只能编辑现有手工供应商")
            identifier = identifier or "local:" + uuid.uuid4().hex
            if not old and identifier in self.providers:
                raise ValueError("供应商 ID 冲突，请重试")
            if any(j["provider_id"] == identifier and j["status"] in ACTIVE for j in self.jobs.values()):
                raise ValueError("请先取消或等待该供应商的任务完成，再编辑连接配置")
            key = params.get("runtime_key")
            encrypted = params.get("encrypted_key")
            if key is not None:
                if not isinstance(key, str) or not key or len(key) > 8192 or any(ord(c) < 32 for c in key):
                    raise ValueError("API Key 无效")
                try:
                    if not isinstance(encrypted, str) or len(encrypted) > 32768 or len(base64.b64decode(encrypted, validate=True)) < 8:
                        raise ValueError("Invalid ciphertext")
                except (ValueError, binascii.Error):
                    raise ValueError("Key 必须通过桌面加密保存") from None
            elif not old:
                raise ValueError("请填写 API Key")
            else:
                key = self.runtime_keys.get(identifier, "")
                encrypted = old["encrypted_key"]
            changed = not old or params.get("runtime_key") is not None or any(
                params.get(name) != old.get(name) for name in ("base_url", "model", "api", "reasoning_effort"))
            revision = (old or {}).get("config_revision", 0) + int(changed)
            provider = local_provider(params, identifier, key, revision)
            record = {name: value for name, value in provider.metadata().items()
                      if name in {"id", "name", "base_url", "model", "api", "reasoning_effort", "provider_source", "config_revision"}}
            record.update(encrypted_key=encrypted, archived=False, created_at=(old or {}).get("created_at", now()))
            self._save("providers", record)
            self.providers[identifier] = record
            if key:
                self.runtime_keys[identifier] = key
                self.credential_errors.pop(identifier, None)
            if "enabled" in params:
                self.connection.execute("INSERT OR REPLACE INTO enabled VALUES (?,?)", (identifier, int(bool(params["enabled"]))))
                self.connection.commit()
            return {"id": identifier}

    def archive_provider(self, params):
        """Retain identity/history while removing local credentials and future monitoring."""
        with self.lock:
            identifier = params.get("id")
            record = self.providers.get(identifier)
            if not record or record["provider_source"] != "local":
                raise ValueError("只能移除手工供应商")
            if any(j["provider_id"] == identifier and j["status"] in ACTIVE for j in self.jobs.values()):
                raise ValueError("请先取消或等待该供应商的任务完成，再移除")
            record = {**record, "archived": True, "encrypted_key": None}
            self._save("providers", record)
            self.providers[identifier] = record
            self.runtime_keys.pop(identifier, None)
            self.credential_errors.pop(identifier, None)
            self.connection.execute("INSERT OR REPLACE INTO enabled VALUES (?,0)", (identifier,))
            self.connection.commit()
        return {"archived": True}

    def _enabled(self):
        """Get persisted monitoring switches, separate from CCSwitch's current marker."""
        with self.lock:
            return {row[0] for row in self.connection.execute("SELECT id FROM enabled WHERE enabled=1")}

    @staticmethod
    def _stats(items):
        """Stream matching records once for complete counts and usage without retaining another history copy."""
        stats = dict.fromkeys(("total", "completed", "failed", "running", "request_count"), 0)

        def counted():
            """Feed the existing usage rules while counting the same complete filtered stream."""
            for job in items:
                stats["total"] += 1
                stats["completed"] += job["status"] == "completed"
                stats["failed"] += job["status"] == "failed"
                stats["running"] += job["status"] in ACTIVE
                stats["request_count"] += job.get("request_count", 0)
                yield job

        stats["usage"] = summarize_token_usage(counted())
        return stats

    def snapshot(self, params=None):
        """Return a small inventory/dashboard snapshot without any provider request."""
        with self.lock:
            inventory = self._inventory()
            enabled = self._enabled()
            jobs = sorted((self._job_snapshot(job) for job in self.jobs.values()),
                          key=lambda j: event_time(j.get("created_at")), reverse=True)
            plans = list(self.plans.values())
            providers = []
            for provider in inventory:
                item = provider.metadata()
                item["monitor_settings"] = self._provider_settings(provider)
                item["enabled"] = provider.id in enabled
                previous = [j for j in jobs if j["provider_id"] == provider.id]
                fingerprint = next((j for j in previous if j["kind"] == "fingerprint"), None)
                pelican = next((j for j in previous if j["kind"] == "pelican"), None)
                if fingerprint:
                    item["latest_fingerprint"] = self._compact_job(fingerprint, item)
                if pelican:
                    item["latest_pelican"] = self._compact_job(pelican, item)
                item["latest_round"] = self._provider_round(previous, item)
                latest_test = item["latest_round"] or {}
                recent = [j for j in previous if j["kind"] == "fingerprint" and j["status"] not in ACTIVE
                          and self._same_config(j, item) and j.get("model") == latest_test.get("model")
                          and ("reasoning_effort" in j) == ("reasoning_effort" in latest_test)
                          and j.get("reasoning_effort") == latest_test.get("reasoning_effort")][:5]
                item["fingerprint_recent"] = [assess_fingerprint(j, self._saved_analysis(j)) for j in recent]
                item["assessment"] = item["latest_round"]["assessment"] if item["latest_round"] else {
                    **assess_fingerprint(None), "label": "尚未监测", "reason": "此供应商尚无监测记录。"}
                providers.append(item)
            visible_jobs = [{**job, "usage": summarize_token_usage([job])} for job in jobs[:100]]
            choices = {p["id"]: {"id": p["id"], "name": p["name"], "provider_source": p["provider_source"]} for p in providers}
            for job in jobs:
                choices.setdefault(job["provider_id"], {"id": job["provider_id"], "name": job["provider_name"],
                                                       "provider_source": job.get("provider_source", "ccswitch")})
            return json.loads(json.dumps({"providers": providers, "jobs": visible_jobs, "plans": plans,
                                          "history_providers": list(choices.values()),
                                          "ccswitch": {"enabled": self.ccswitch_settings["enabled"], "path": str(self.source_db),
                                                       "path_locked": self.source_locked, **self.sync_status},
                                          "stats": self._stats(jobs), "engine": self.engine,
                                          "inventory_error": self.inventory_error, "data_dir": str(self.root)}))

    @staticmethod
    def _same_config(job, provider):
        """Compare source snapshots; an intentional test override is not a source change."""
        return (str(job.get("base_url") or "").rstrip("/") == str(provider.get("base_url") or "").rstrip("/")
                and ("configured_revision" not in job or job["configured_revision"] == provider.get("config_revision", 0))
                and job.get("configured_model", job.get("model")) == provider.get("model")
                and job.get("api") == provider.get("api")
                and ("configured_reasoning_effort" not in job
                     or job["configured_reasoning_effort"] == provider.get("reasoning_effort")))

    def _saved_analysis(self, job):
        """Read immutable local evidence once per file version, never rescore or mutate history."""
        relative = job.get("analysis_path")
        if not relative:
            return job.get("analysis")
        try:
            path = self._inside(relative)
            stat = path.stat()
            signature = (str(path), stat.st_mtime_ns, stat.st_size)
            cached = self.analysis_cache.get(job["id"])
            if cached and cached[0] == signature:
                return cached[1]
            analysis = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(analysis, dict):
                return job.get("analysis")
            self.analysis_cache[job["id"]] = (signature, analysis)
            return analysis
        except (OSError, ValueError, TypeError):
            return job.get("analysis")

    def _compact_job(self, job, provider=None):
        """Expose one result's metadata without replies, credentials or the full reference ranking."""
        fields = ("id", "batch_id", "kind", "status", "has_html", "model", "base_url", "api", "created_at",
                  "started_at", "finished_at", "elapsed_seconds", "error", "progress", "request_count")
        result = {key: job.get(key) for key in fields}
        result.update({key: job[key] for key in ("reasoning_effort", "configured_model", "configured_reasoning_effort",
                                               "model_source", "reasoning_source", "provider_source", "configured_revision") if key in job})
        result.update(job_id=job["id"], checked_at=job.get("finished_at") or job.get("started_at") or job.get("created_at"))
        summary = job.get("analysis") or {}
        result.update(prediction_name=summary.get("prediction_name") or summary.get("prediction"),
                      probability=summary.get("probability"))
        if provider is not None:
            result["config_current"] = self._same_config(job, provider)
        if job["kind"] == "fingerprint":
            result["assessment"] = assess_fingerprint(job, self._saved_analysis(job))
            result.update(prediction_name=result["assessment"]["prediction_name"], probability=result["assessment"]["probability"])
        result["analysis"] = {key: result[key] for key in ("prediction_name", "probability")} if summary else None
        result["usage"] = summarize_token_usage([job])
        return result

    def _provider_round(self, previous, provider):
        """Combine only results explicitly sharing a supplier and batch; never mix separate rounds."""
        if not previous:
            return None
        latest = previous[0]
        batch_id = latest.get("batch_id") or latest["id"]
        same_round = [j for j in previous if (j.get("batch_id") or j["id"]) == batch_id]
        fingerprint = next((j for j in same_round if j["kind"] == "fingerprint"), None)
        pelican = next((j for j in same_round if j["kind"] == "pelican"), None)
        current = all(self._same_config(j, provider) for j in same_round)
        assessment = assess_fingerprint(fingerprint, self._saved_analysis(fingerprint) if fingerprint else None)
        if not current:
            assessment = {**assessment, "code": "config_changed", "label": "配置已变更", "tone": "warning", "score": None,
                          "model_mismatch_score": None, "adherence_score": None, "evidence_source": "旧配置记录",
                          "reason": "本轮来源端点、配置模型、推理强度或协议与当前配置不同，请按当前配置重新监测。"}
        return {"id": batch_id, "batch_id": batch_id, "provider_id": latest["provider_id"],
                "provider_name": latest["provider_name"], "base_url": latest.get("base_url"),
                "model": latest.get("model"), "api": latest.get("api"), "config_current": current,
                "provider_source": latest.get("provider_source", "ccswitch"),
                **({"reasoning_effort": latest["reasoning_effort"]} if "reasoning_effort" in latest else {}),
                "created_at": min((j.get("created_at") for j in same_round), key=event_time),
                "started_at": min((j["started_at"] for j in same_round if j.get("started_at")), key=event_time, default=None),
                "finished_at": max((j["finished_at"] for j in same_round if j.get("finished_at")), key=event_time, default=None)
                if all(j["status"] not in ACTIVE for j in same_round) else None,
                "fingerprint": self._compact_job(fingerprint, provider) if fingerprint else None,
                "pelican": self._compact_job(pelican, provider) if pelican else None,
                "assessment": assessment, "usage": summarize_token_usage(same_round)}

    def history(self, params=None):
        """Page 20 filtered provider rounds in SQLite; keep matching round members together.

        Kind/status/date filters retain their item-level meaning. Counts and usage cover all
        matching items, including active attempt evidence, regardless of the requested page.
        Legacy jobs without a batch ID form independent rounds using their own job ID.
        """
        params = params or {}
        page = params.get("page", 1)
        if type(page) is not int or not 1 <= page <= 2147483647:
            raise ValueError("历史页码必须是正整数")
        conditions = []
        values = []
        for field in ("provider_id", "kind", "status"):
            if params.get(field):
                if not isinstance(params[field], str):
                    raise ValueError("历史筛选条件无效")
                conditions.append(f"json_extract(data, '$.{field}') = ?")
                values.append(params[field])
        for field, operator in (("date_from", ">="), ("date_to", "<=")):
            if params.get(field):
                if not isinstance(params[field], str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", params[field]):
                    raise ValueError("历史日期格式须为 YYYY-MM-DD")
                conditions.append(f"substr(json_extract(data, '$.created_at'), 1, 10) {operator} ?")
                values.append(params[field])
        where = " AND ".join(conditions) or "1"
        provider = "json_extract(data, '$.provider_id')"
        batch = "COALESCE(NULLIF(json_extract(data, '$.batch_id'), ''), id)"
        created = "COALESCE(julianday(json_extract(data, '$.created_at')), 2440587.5)"
        with self.lock:
            total_rounds = self.connection.execute(
                f"SELECT COUNT(*) FROM (SELECT 1 FROM jobs WHERE {where} GROUP BY {provider}, {batch})", values).fetchone()[0]
            total_pages = max(1, (total_rounds + 19) // 20)
            page = min(page, total_pages)
            # Select round identities before fetching bodies; LIMIT on jobs would split paired tests.
            rows = self.connection.execute(f"""
                WITH page_rounds AS (
                    SELECT {provider} AS provider_id, {batch} AS round_id, MAX({created}) AS sort_time
                    FROM jobs WHERE {where}
                    GROUP BY {provider}, {batch}
                    ORDER BY sort_time DESC, provider_id, round_id
                    LIMIT ? OFFSET ?
                )
                SELECT data FROM jobs JOIN page_rounds
                  ON {provider} = page_rounds.provider_id AND {batch} = page_rounds.round_id
                WHERE {where}
                ORDER BY page_rounds.sort_time DESC, page_rounds.provider_id, page_rounds.round_id,
                         {created} DESC, id DESC
                """, [*values, 20, (page - 1) * 20, *values])
            items = [self._job_snapshot(json.loads(row[0])) for row in rows]
            visible = [{**j, "usage": summarize_token_usage([j]),
                        **({"assessment": assess_fingerprint(j, self._saved_analysis(j))}
                           if j["kind"] == "fingerprint" else {})} for j in items]
            stats = self._stats(self._job_snapshot(json.loads(row[0])) for row in
                                self.connection.execute(f"SELECT data FROM jobs WHERE {where}", values))
            return {"items": visible, "stats": stats,
                    "pagination": {"page": page, "page_size": 20, "total_rounds": total_rounds, "total_pages": total_pages}}

    def set_enabled(self, params):
        """Persist user-selected monitoring switches; turning off stops future dispatch."""
        ids = params.get("ids", [])
        valid = {p.id for p in self._inventory()}
        if not isinstance(ids, list) or any(i not in valid for i in ids):
            raise ValueError("供应商不存在，请刷新列表")
        with self.lock:
            for provider_id in ids:
                self.connection.execute("INSERT OR REPLACE INTO enabled VALUES (?,?)",
                                        (provider_id, int(bool(params.get("enabled")))))
            self.connection.commit()
        return {"updated": len(ids)}

    def _get_detector(self):
        """Load/reference-cache before paid sampling, retaining the official engine unchanged."""
        with self.engine_lock:
            if self.detector is None:
                if self.detector_factory:
                    self.detector = self.detector_factory()
                else:
                    import lmfpd
                    self.detector = lmfpd.load()
            return self.detector

    def refresh_reference(self, params=None):
        """Queue one reference-only update; repeated clicks never start duplicate downloads."""
        with self.engine_lock:
            if self.engine.get("reference_updating"):
                return {"updating": True}
            self.engine.update(reference_updating=True, reference_error=False,
                               reference_message="正在检查指纹库更新…")
            self.reference_next_check = time.monotonic() + REFERENCE_CHECK_INTERVAL
            self.pool.submit(self._refresh_reference)
        return {"updating": True}

    def _refresh_reference(self):
        """Use the pinned SDK's version check and atomic cache writer, retaining valid data on failure."""
        logger.info("Reference bank update started")
        try:
            import lmfpd
            from lmfpd._data import _read_cache, _refresh, default_cache
            cache = default_cache()
            cached = _read_cache(cache)
            # The SDK only downloads detector chunks when the official manifest version changed.
            data = _refresh(lmfpd.DEFAULT_DATA_URLS, cache, cached[1] if cached else None)
            changed = data is not None
            detector = lmfpd.Detector(*(data if changed else cached[0]))
            with self.engine_lock:
                self.detector = detector
                reference = self.reference_status()
                reference["checked_at"] = now()
                self.engine.update(reference=reference, reference_updating=False, reference_error=False,
                                   reference_message="指纹库已更新" if changed else "指纹库已是最新版本")
            logger.info("Reference bank update completed: changed=%s built_at=%s models=%s",
                        changed, detector.built_at, len(reference["models"]))
        except Exception:
            # Never replace a loaded detector or delete the last usable cache after a failed check.
            with self.engine_lock:
                self.reference_next_check = time.monotonic() + 900
                self.engine.update(reference_updating=False, reference_error=True,
                                   reference_message="指纹库更新失败，保留本地版本；15 分钟后自动重试。")
            logger.exception("Reference bank update failed; keeping the previous version")

    def _provider_settings(self, provider):
        """Restore only this supplier's last manual choices, falling back to its own history/config."""
        if provider.id in self.provider_settings:
            return monitor_options(self.provider_settings[provider.id])
        previous = sorted((j for j in self.jobs.values() if j["provider_id"] == provider.id),
                          key=lambda j: event_time(j.get("created_at")), reverse=True)
        if previous:
            job = previous[0]
            effort = job.get("reasoning_effort")
            if "reasoning_effort" not in job:
                effort = "inherit"
            elif effort is None:
                effort = "default"
            elif effort not in REASONING_EFFORTS:
                effort = "inherit"
            return {"model_override": job.get("model") or None, "reasoning_effort": effort}
        return {"model_override": None, "reasoning_effort": "inherit"}

    def provider_models(self, params):
        """Read only the selected supplier's catalog; credentials never leave the backend."""
        import httpx
        provider = next((p for p in self._inventory() if p.id == params.get("provider_id")), None)
        if not provider:
            raise ValueError("供应商不存在，请刷新列表")
        models = provider.model_catalog
        source = "ccswitch" if models else "local"
        message = "来自该供应商的 CCSwitch 模型目录。"
        if not models or params.get("refresh"):
            base = api_base_url(provider.base_url)
            try:
                if provider.reason or endpoint_reason(provider.base_url):
                    raise ValueError("Provider is not ready")
                with httpx.Client(timeout=8, follow_redirects=False) as client:
                    response = client.get(base + "/models", headers={"Authorization": "Bearer " + provider.api_key})
                    response.raise_for_status()
                    models = model_choices(response.json().get("data"), provider.api_key)
                    if not models:
                        raise ValueError("Empty provider model list")
                source = "api"
                message = "来自该供应商的 /models 列表；可选择或输入其支持的模型。"
            except (httpx.HTTPError, ValueError, TypeError, AttributeError):
                models = provider.model_catalog
                source = "ccswitch" if models else "local"
                message = "接口模型列表不可用，使用该家的本地配置和历史；也可输入模型名。"
        if not models:
            ids = [provider.metadata()["model"]]
            with self.lock:
                ids += [j.get("model") for j in sorted(self.jobs.values(), key=lambda j: event_time(j.get("created_at")), reverse=True)
                        if j["provider_id"] == provider.id]
            models = model_choices([{"id": model} for model in ids if model], provider.api_key)
        reference = self.reference_status()
        for model in models:
            model["reference"] = reference.get("models", {}).get(model["id"].strip().lower(), "unlisted" if reference["ready"] else "unknown")
        return {"provider_id": provider.id, "models": models, "source": source, "message": message,
                "reference_ready": reference["ready"], "reference_models": reference["models"]}

    def reference_status(self, params=None):
        """Read existing reference metadata only; opening a model chooser never downloads a bank."""
        detector = self.detector
        built_at = getattr(detector, "built_at", None)
        if detector is None:
            try:
                from lmfpd._data import default_cache, _read_cache
                cached = _read_cache(default_cache())
                if cached is None:
                    return {"ready": False, "models": {}}
                built_at, scorer = cached[0]
            except Exception:
                return {"ready": False, "models": {}}
        else:
            scorer = getattr(detector, "_scorer", None)
        rows = getattr(scorer, "models", None)
        if rows is None:
            return {"ready": False, "models": {}}
        models = {}
        for model, label, family, family_name in rows:
            names = reference_members({"model": model, "display_name": label})
            for name in names:
                models[name] = "grouped" if len(names) > 1 else "listed"
        return {"ready": True, "models": models, "model_count": len(rows), "built_at": built_at}

    def start(self, params, source="manual"):
        """Freeze source and effective test settings for every queued item in this round."""
        options_by_provider = params.get("provider_options", {})
        if not isinstance(options_by_provider, dict) or any(not isinstance(value, dict) for value in options_by_provider.values()):
            raise ValueError("供应商监测参数无效")
        options_by_provider = {key: monitor_options(value) for key, value in options_by_provider.items()}
        uniform = monitor_options(params) if "model_override" in params or "reasoning_effort" in params else None
        ids = params.get("provider_ids", [])
        kinds = params.get("kinds", [])
        if (not isinstance(ids, list) or not ids or any(not isinstance(identifier, str) for identifier in ids)
                or not isinstance(kinds, list) or not kinds or set(kinds) - KINDS):
            raise ValueError("请选择供应商和检测类型")
        inventory = {p.id: p for p in self._inventory()}
        enabled = self._enabled()
        selected = [p for p in inventory.values() if p.id in ids and p.id in enabled and not p.reason]
        planned = source.startswith("plan:")
        if not selected and not planned:
            raise ValueError("没有可执行的已启用供应商")
        challenges = []
        detector = None
        if selected and "fingerprint" in kinds:
            try:
                detector = self._get_detector()
                if self.challenge_factory:
                    challenges = self.challenge_factory()
                else:
                    import lmfpd
                    challenges = lmfpd.generate_challenges(3)
            except Exception:
                raise ValueError("本地指纹引擎或参考库不可用；未发送采样请求") from None
        batch_id = uuid.uuid4().hex
        job_ids = []
        groups = []
        with self.lock:
            if planned:
                # A fixed plan keeps zero-request evidence for unavailable entries while dispatching healthy peers.
                for identifier in dict.fromkeys(ids):
                    provider = inventory.get(identifier)
                    if provider and identifier in enabled and not provider.reason:
                        continue
                    record = self.providers.get(identifier, {})
                    metadata = provider.metadata() if provider else record.get("metadata", record)
                    previous = next((j for j in self.jobs.values() if j["provider_id"] == identifier), {})
                    reason = provider.reason if provider and provider.reason else "供应商监测已停用" if provider else "来源供应商已移除或不可用"
                    for kind in dict.fromkeys(kinds):
                        job_id = uuid.uuid4().hex
                        skipped = {"id": job_id, "batch_id": batch_id, "provider_id": identifier,
                                   "provider_name": metadata.get("name") or previous.get("provider_name") or "已移除供应商",
                                   "base_url": metadata.get("base_url", ""), "model": metadata.get("model", ""),
                                   "api": metadata.get("api", ""), "provider_source": metadata.get("provider_source", "ccswitch"),
                                   "kind": kind, "source": source, "status": "skipped", "created_at": now(),
                                   "started_at": None, "finished_at": now(), "elapsed_seconds": 0, "progress": reason,
                                   "error": reason, "request_count": 0, "retry_count": 0, "analysis": None,
                                   "has_html": False, "attempts": [], "replies": []}
                        self.jobs[job_id] = skipped
                        self._save("jobs", skipped)
                        job_ids.append(job_id)
            for provider in selected:
                if provider.provider_source == "local" and self.providers[provider.id]["config_revision"] != provider.config_revision:
                    raise ValueError("供应商配置已变更，请刷新后重新监测")
                settings = options_by_provider.get(provider.id) or uniform or self._provider_settings(provider)
                configured = provider.metadata()
                effort = settings["reasoning_effort"]
                resolved_effort = provider.reasoning_effort
                reasoning_source = provider.provider_source
                if effort == "default":
                    resolved_effort = None
                    reasoning_source = "default"
                elif effort != "inherit":
                    resolved_effort = effort
                    reasoning_source = "override"
                provider = replace(provider, model=settings["model_override"] or provider.model,
                                   reasoning_effort=resolved_effort)
                created = []
                for kind in dict.fromkeys(kinds):
                    if any(j["provider_id"] == provider.id and j["kind"] == kind and j["status"] in ACTIVE
                           for j in self.jobs.values()):
                        continue
                    job_id = uuid.uuid4().hex
                    metadata = provider.metadata()
                    item = {"id": job_id, "batch_id": batch_id, "provider_id": metadata["id"],
                            "provider_name": metadata["name"], "base_url": metadata["base_url"],
                            "model": metadata["model"], "api": provider.api, "kind": kind, "source": source,
                            "provider_source": provider.provider_source, "configured_revision": provider.config_revision,
                            "reasoning_effort": metadata["reasoning_effort"],
                            "configured_model": configured["model"],
                            "configured_reasoning_effort": configured["reasoning_effort"],
                            "model_source": "override" if settings["model_override"] else provider.provider_source,
                            "reasoning_source": reasoning_source,
                            "status": "queued", "created_at": now(), "started_at": None, "finished_at": None,
                            "elapsed_seconds": 0, "progress": "等待执行", "error": "", "request_count": 0,
                            "retry_count": 0, "analysis": None, "has_html": False, "attempts": [], "replies": []}
                    self.jobs[job_id] = item
                    self.cancelled[job_id] = threading.Event()
                    self._save("jobs", item)
                    created.append(job_id)
                    job_ids.append(job_id)
                if created:
                    if source == "manual" and (provider.id in options_by_provider or uniform is not None):
                        saved = {"id": provider.id, **settings}
                        self.provider_settings[provider.id] = saved
                        self._save("provider_settings", saved)
                    groups.append((provider, created))
            for provider, created in groups:
                self.pool.submit(self._run_provider, provider, created, challenges, detector)
        if not job_ids:
            raise ValueError("所选供应商已有相同检测任务正在执行")
        return {"batch_id": batch_id, "job_ids": job_ids}

    def _can_dispatch(self, job, provider):
        """Honor cancellation, monitoring switches and source removal without changing the snapshot."""
        if self.stop.is_set() or self.cancelled[job["id"]].is_set():
            return False, "任务已取消"
        if provider.id not in self._enabled():
            return False, "供应商监测已停用"
        current = next((p for p in self._inventory() if p.id == provider.id), None)
        if not current:
            return False, "来源供应商已移除或不可读"
        if current.reason:
            return False, current.reason
        if (job["batch_id"], provider.id) in self.blocked:
            return False, "同轮接入失败，后续请求已停止"
        return True, ""

    def _run_provider(self, provider, job_ids, challenges, detector):
        """Serialize suppliers and keep the reference version captured before this round's sampling."""
        with self.lock:
            provider_lock = self.provider_locks.setdefault(provider.id, threading.Lock())
            endpoint_lock = self.endpoint_locks.setdefault(provider.base_url.rstrip("/"), threading.Semaphore(2))
        with provider_lock:
            for job_id in job_ids:
                try:
                    self._run_job(provider, job_id, challenges, endpoint_lock, detector)
                except Exception:
                    self._update(job_id, status="failed", error="本地执行失败，请查看已保存记录", progress="执行失败", finished_at=now())

    def _run_job(self, provider, job_id, challenges, endpoint_lock, detector):
        """Collect raw replies with the frozen settings; retry only recoverable request failures."""
        job = self.jobs[job_id]
        allowed, reason = self._can_dispatch(job, provider)
        if not allowed:
            self._update(job_id, status="cancelled" if self.cancelled[job_id].is_set() else "skipped",
                         progress=reason, finished_at=now())
            return
        started = time.monotonic()
        self._update(job_id, status="running", started_at=now(), progress="准备采集")
        folder = self.root / "runs" / job_id
        folder.mkdir(mode=0o700, exist_ok=True)
        samples = challenges if job["kind"] == "fingerprint" else [{"prompt": PELICAN_PROMPT, "expected_count": None}]
        accepted = []
        for sample_number, challenge in enumerate(samples, 1):
            good = False
            for attempt_number in (1, 2):
                allowed, reason = self._can_dispatch(job, provider)
                if not allowed:
                    self._update(job_id, status="cancelled" if self.cancelled[job_id].is_set() else "skipped",
                                 error=reason, progress=reason, finished_at=now())
                    return
                self._update(job_id, progress=f"采样 {sample_number}/{len(samples)} · 第 {attempt_number} 次")
                out_dir = folder / f"sample-{sample_number}-attempt-{attempt_number}"
                with endpoint_lock:
                    allowed, reason = self._can_dispatch(job, provider)
                    if not allowed:
                        self._update(job_id, status="cancelled", progress=reason, finished_at=now())
                        return
                    result = self.collector(provider, challenge["prompt"], out_dir, self.cancelled[job_id], job_id)
                result = dict(result)
                result["sample"] = sample_number
                result["attempt"] = attempt_number
                result["label"] = f"样本 {sample_number} · 尝试 {attempt_number}"
                result["relative_dir"] = str(out_dir.relative_to(self.root))
                reply_path = out_dir / "reply.raw.txt"
                raw = reply_path.read_text(encoding="utf-8") if reply_path.exists() else ""
                good = result.get("status") == "completed"
                expected = challenge.get("expected_count")
                with self.lock:
                    job["attempts"].append(result)
                    job["replies"].append({"label": result["label"], "path": str(reply_path.relative_to(self.root))})
                    job["request_count"] += result.get("request_count", 0)
                    job["retry_count"] += int(attempt_number > 1 and bool(result.get("request_count")))
                    self._save("jobs", job)
                if self.cancelled[job_id].is_set() or self.stop.is_set():
                    self._update(job_id, status="cancelled", progress="已取消", finished_at=now())
                    return
                if result.get("http_status") in (401, 403, 404):
                    self.blocked.add((job["batch_id"], provider.id))
                if good:
                    if expected:
                        accepted.append({"text": raw, "expected_count": expected})
                    else:
                        candidates = extract_html(raw)
                        for index, html in enumerate(candidates, 1):
                            write_text(folder / f"candidate-{index}.html", html)
                        self._update(job_id, has_html=len(candidates) == 1,
                                     html_path=str((folder / "candidate-1.html").relative_to(self.root)) if len(candidates) == 1 else None,
                                     html_candidates=len(candidates))
                    break
                retryable = result.get("retryable", False)
                if attempt_number == 2 or not retryable or (job["batch_id"], provider.id) in self.blocked:
                    break
                delay = max(0, result.get("retry_after_seconds") or 0)
                if delay > 120:
                    result["retry_skipped"] = "Retry-After 超过本轮等待上限"
                    break
                self._update(job_id, progress=f"等待重试 {int(delay)} 秒")
                if self.cancelled[job_id].wait(delay) or self.stop.is_set():
                    self._update(job_id, status="cancelled", progress="已取消", finished_at=now())
                    return
            if not good:
                error = result.get("error") or result.get("error_code") or "请求失败"
                self._update(job_id, status="failed", error=str(error), progress="未取得完整有效结果",
                             elapsed_seconds=round(time.monotonic() - started, 2), finished_at=now())
                return
        if job["kind"] == "fingerprint":
            self._update(job_id, progress="本地指纹分析")
            with self.engine_lock:
                analysis = detector.analyze(accepted, strict=True)
            write_text(folder / "analysis.json", json.dumps(analysis, ensure_ascii=False, indent=2))
            if analysis.get("decision") != "scored":
                self._update(job_id, status="failed", error="官方引擎未给出有效评分", progress="无有效评分", finished_at=now())
                return
            self._update(job_id, analysis={"prediction_name": analysis.get("prediction_name") or analysis.get("prediction"),
                                         "probability": analysis.get("probability")}, analysis_path=str((folder / "analysis.json").relative_to(self.root)))
        progress = "检测完成" if job["kind"] == "fingerprint" else "生成完成 · HTML 已保存" if job["has_html"] else "生成完成 · 未返回唯一完整 HTML，请查看原文"
        self._update(job_id, status="completed", progress=progress, elapsed_seconds=round(time.monotonic() - started, 2), finished_at=now())

    def _collect_process(self, provider, prompt, out_dir, cancelled, job_id):
        """Give HTML generation ten minutes; enforce the same deadline in parent and worker."""
        timeout = PELICAN_REQUEST_TIMEOUT if self.jobs.get(job_id, {}).get("kind") == "pelican" else REQUEST_TIMEOUT
        snapshot = {"id": provider.id, "name": provider.name, "current": provider.current,
                    "base_url": provider.base_url, "model": provider.model, "api": provider.api,
                    "provider_source": provider.provider_source, "config_revision": provider.config_revision,
                    "reasoning_effort": provider.reasoning_effort,
                    "reason": provider.reason, "api_key": provider.api_key, "_known_key": provider.api_key}
        started = time.monotonic()
        process = subprocess.Popen([sys.executable, "-X", "utf8", str(Path(__file__).with_name("worker.py"))],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   text=True, encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0)
        with self.lock:
            self.processes[job_id] = process
        payload = json.dumps({"provider": snapshot, "prompt": prompt, "out_dir": str(out_dir), "timeout": timeout}, ensure_ascii=False)
        interrupted = None
        try:
            try:
                output, _ = process.communicate(payload, timeout=0.25)
            except subprocess.TimeoutExpired:
                while True:
                    if cancelled.is_set() or self.stop.is_set() or time.monotonic() - started >= timeout:
                        interrupted = "cancelled" if cancelled.is_set() or self.stop.is_set() else "total_timeout"
                        try:
                            if WINDOWS:
                                process.terminate()
                            else:
                                process.send_signal(signal.SIGINT)
                        except ProcessLookupError:
                            pass  # The child may have just completed as cancellation arrived.
                        try:
                            output, _ = process.communicate(timeout=3)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            output, _ = process.communicate()
                        break
                    try:
                        output, _ = process.communicate(timeout=0.25)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            evidence = out_dir / "attempt.json"
            try:
                result = json.loads(evidence.read_text(encoding="utf-8")) if evidence.exists() else json.loads(output)
            except (OSError, ValueError, TypeError):
                result = {"status": "failed", "request_count": 0, "error_code": "worker_stopped", "error": "采集进程未返回完整记录"}
            if interrupted:
                # A killed Windows process cannot run finally. Its flushed text remains authoritative;
                # never infer a successful response or a paid request when no evidence was saved.
                reply = out_dir / "reply.raw.txt"
                partial = reply.read_text(encoding="utf-8", errors="replace") if reply.exists() else ""
                result.update(status="cancelled" if interrupted == "cancelled" else "failed", error_code=interrupted,
                              error="采集已取消" if interrupted == "cancelled" else "采集超过总时限",
                              retryable=interrupted == "total_timeout", finished_at=now(),
                              elapsed_seconds=round(time.monotonic() - started, 3),
                              partial_reply=bool(partial), reply_characters=len(partial))
                if interrupted == "total_timeout" and result.get("http_status") in (401, 403, 404):
                    result.update(error_code="http_error", retryable=False)
                if out_dir.is_dir():
                    write_text(evidence, json.dumps(result, ensure_ascii=False, indent=2))
            return result
        finally:
            # Also reap a child when local I/O fails so it cannot continue a paid request unseen.
            if process.poll() is None:
                process.kill()
                process.communicate()
            with self.lock:
                self.processes.pop(job_id, None)

    def cancel(self, params=None):
        """Stop all future dispatch for selected work; completed work is retained."""
        selected = (params or {}).get("job_id")
        count = 0
        with self.lock:
            for job_id, job in self.jobs.items():
                if job["status"] in ACTIVE and (not selected or selected == job_id):
                    self.cancelled[job_id].set()
                    count += 1
                    if job["status"] == "queued":
                        self._update(job_id, status="cancelled", progress="已取消", finished_at=now())
        return {"cancelled": count}

    def detail(self, params):
        """Read saved redacted text as data; the UI must render it as plain text."""
        job_id = params.get("id")
        with self.lock:
            if job_id not in self.jobs:
                raise ValueError("记录不存在")
            job = self._job_snapshot(self.jobs[job_id])
        replies = []
        for item in job.get("replies", []):
            path = self._inside(item["path"])
            try:
                text = path.read_text(encoding="utf-8") if path.is_file() else "未保存回复"
            except (OSError, UnicodeError):
                if job["status"] not in ACTIVE:
                    raise
                text = "回复正在写入，请稍后查看"
            replies.append({"label": item["label"], "text": text})
        analysis = None
        if job.get("analysis_path"):
            analysis = json.loads(self._inside(job["analysis_path"]).read_text(encoding="utf-8"))
        assessment = assess_fingerprint(job, analysis) if job["kind"] == "fingerprint" else None
        if assessment:
            job["assessment"] = assessment
        job["usage"] = summarize_token_usage([job])
        return {"job": job, "attempts": job.get("attempts", []), "replies": replies, "analysis": analysis,
                "assessment": assessment, "usage": job["usage"]}

    def _inside(self, relative):
        """Only serve files below app-owned data; reject path traversal and symlink escapes."""
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("文件不在应用数据目录")
        return path

    def artifact(self, params):
        """Return only an explicitly completed saved HTML artifact for isolated preview."""
        with self.lock:
            job = self.jobs.get(params.get("job_id"))
            if not job or job["status"] != "completed" or not job.get("has_html"):
                raise ValueError("没有可预览的完整 HTML")
            path = self._inside(job["html_path"])
        if not path.is_file() or path.suffix != ".html":
            raise ValueError("HTML 文件不存在")
        return {"path": str(path)}

    @staticmethod
    def _next_run(plan):
        """Schedule only a future local occurrence; there is no startup catch-up in v0.1."""
        current = datetime.now().astimezone()
        if plan["mode"] == "interval":
            target = current + timedelta(minutes=plan["interval_minutes"])
        else:
            hour, minute = map(int, plan["at"].split(":"))
            target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= current:
                target += timedelta(days=1)
        return target.timestamp()

    def save_plan(self, params):
        """Save a paused/enabled plan without generating model traffic."""
        settings = monitor_options(params)
        name = str(params.get("name", "")).strip()
        mode = params.get("mode", "interval")
        kinds = params.get("kinds", [])
        ids = params.get("provider_ids", [])
        if not name or len(name) > 100 or mode not in {"interval", "daily"} or not isinstance(kinds, list) or not kinds or set(kinds) - KINDS or not isinstance(ids, list):
            raise ValueError("计划名称、周期、供应商或检测类型无效")
        interval = int(params.get("interval_minutes", 60))
        at = str(params.get("at", "09:00"))
        if interval < 15 or interval > 10080 or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", at):
            raise ValueError("间隔至少 15 分钟，时间格式为 HH:MM")
        plan_id = params.get("id") or uuid.uuid4().hex
        plan = {"id": plan_id, "name": name, "enabled": bool(params.get("enabled", False)), "mode": mode,
                "interval_minutes": interval, "at": at, "provider_ids": list(dict.fromkeys(ids)),
                "kinds": list(dict.fromkeys(kinds)), "last_run": self.plans.get(plan_id, {}).get("last_run"), "last_error": ""}
        plan.update(settings)
        plan["use_provider_settings"] = bool(params.get("use_provider_settings", False))
        plan["next_run"] = self._next_run(plan) if plan["enabled"] else None
        with self.lock:
            self.plans[plan_id] = plan
            self._save("plans", plan)
        return plan

    def delete_plan(self, params):
        """Remove only the future plan, retaining its independent execution history."""
        with self.lock:
            plan_id = params.get("id")
            self.plans.pop(plan_id, None)
            self.connection.execute("DELETE FROM plans WHERE id=?", (plan_id,))
            self.connection.commit()
        return {"deleted": True}

    def run_plan(self, params):
        """Run one plan manually without changing its next scheduled time."""
        with self.lock:
            if params.get("id") not in self.plans:
                raise ValueError("计划不存在")
            plan = dict(self.plans[params["id"]])
        self._inventory()  # Apply confirmed source removals before evaluating the plan's enabled scope.
        ids = plan["provider_ids"] or list(self._enabled())
        if not ids:
            raise ValueError("没有已启用供应商")
        settings = {} if plan.get("use_provider_settings") else monitor_options(plan)
        result = self.start({"provider_ids": ids, "kinds": plan["kinds"], **settings}, source="plan:" + plan["id"])
        with self.lock:
            if plan["id"] in self.plans:
                skipped = sum(self.jobs[identifier]["status"] == "skipped" for identifier in result["job_ids"])
                self.plans[plan["id"]].update(last_run=now(), last_error=f"{skipped} 项跳过，请查看历史" if skipped else "",
                                               last_status="skipped" if skipped == len(result["job_ids"]) else "triggered")
                self._save("plans", self.plans[plan["id"]])
        return result

    def _schedule_loop(self):
        """Check reference updates hourly and advance due plans without replaying missed runs."""
        while not self.stop.wait(1):
            if (not self.detector_factory and os.environ.get("LM_MONITOR_REFERENCE_AUTO_UPDATE") != "0"
                    and time.monotonic() >= self.reference_next_check):
                self.refresh_reference()
            due = []
            with self.lock:
                current = time.time()
                for plan in self.plans.values():
                    if plan["enabled"] and plan.get("next_run") and plan["next_run"] <= current:
                        if current - plan["next_run"] <= 60:
                            due.append(plan["id"])
                        else:
                            plan["last_error"] = "错过，未补跑"
                            plan["last_status"] = "missed"
                        plan["next_run"] = self._next_run(plan)
                        self._save("plans", plan)
            for plan_id in due:
                try:
                    self.run_plan({"id": plan_id})
                except Exception:
                    with self.lock:
                        if plan_id in self.plans:
                            self.plans[plan_id]["last_error"] = "未执行：无可用对象或已有任务，请查看供应商和历史"
                            self.plans[plan_id]["last_run"] = now()
                            self._save("plans", self.plans[plan_id])

    def close(self):
        """End schedules and workers without deleting any saved result."""
        if self._closed:
            return
        self._closed = True
        self.stop.set()
        self.cancel()
        self.pool.shutdown(wait=True, cancel_futures=True)
        if self.scheduler and self.scheduler is not threading.current_thread():
            self.scheduler.join(timeout=3)
        self.connection.close()


def main():
    """Serve a finite JSONL command surface over the desktop parent's private pipes."""
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--source-locked", action="store_true")
    args = parser.parse_args()
    backend = Backend(args.data_dir, args.db, source_locked=args.source_locked)
    def terminate(signum, frame):
        """Enter the same finally/close path on desktop shutdown instead of orphaning workers."""
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, terminate)
    methods = {name: getattr(backend, name) for name in ("snapshot", "history", "set_enabled", "provider_models", "refresh_reference", "start", "cancel", "save_plan", "delete_plan", "run_plan", "detail", "artifact",
                                                       "sync_ccswitch", "configure_ccswitch", "save_provider", "archive_provider", "local_credentials", "load_local_credentials")}
    try:
        for line in sys.stdin:
            request_id = None
            try:
                request = json.loads(line)
                request_id = request.get("id")
                method = request.get("method")
                params = request.get("params") or {}
                if method not in methods or not isinstance(params, dict):
                    raise ValueError("不支持的操作")
                result = methods[method](params)
                response = {"id": request_id, "result": result}
            except ValueError as error:
                response = {"id": request_id, "error": {"message": str(error)}}
            except Exception:
                response = {"id": request_id, "error": {"message": "本地操作失败，请刷新后重试"}}
            print(json.dumps(response, ensure_ascii=False), flush=True)
    finally:
        backend.close()


if __name__ == "__main__":
    main()
