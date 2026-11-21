"""Restrained background sync service for Gmail thread polling & due pre-authorized follow-ups."""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any

from claim_ops.engine.workflow import DisputeWorkflow


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class BackgroundSyncService:
    """Periodically polls active case threads for new replies and runs due pre-authorized follow-ups.

    Design invariants:
    - Restrained polling interval (default 60s) to avoid excessive Gmail API traffic.
    - Non-overlapping cycles protected by a lock (manual sync & background tick serialize cleanly).
    - Resilient to transient errors: records last_error/last_error_at and recovers on subsequent cycles.
    - Clean shutdown via threading.Event without hanging server exit.
    - Never sends unauthorized follow-ups or follow-ups for cases that already received a reply.
    """

    def __init__(
        self,
        workflow: DisputeWorkflow,
        interval_seconds: float = 60.0,
    ) -> None:
        self.workflow = workflow
        self.interval_seconds = max(0.05, float(interval_seconds))
        self._stop_event = threading.Event()
        self._cycle_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None

        self._status: dict[str, Any] = {
            "running": False,
            "interval_seconds": self.interval_seconds,
            "cycles_completed": 0,
            "last_sync_at": None,
            "last_success_at": None,
            "last_trigger": None,
            "last_status": "idle",  # idle | ok | error | stopped
            "last_error": None,
            "last_error_at": None,
            "last_new_replies": 0,
            "last_followups_sent": 0,
            "last_cases_checked": 0,
        }

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._status["running"] = True
            if self._status["last_status"] == "stopped":
                self._status["last_status"] = "idle"
            self._thread = threading.Thread(
                target=self._loop,
                name="claim-ops-bg-sync",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._state_lock:
            self._status["running"] = False
            self._status["last_status"] = "stopped"

    def is_running(self) -> bool:
        with self._state_lock:
            return bool(
                self._status["running"]
                and self._thread is not None
                and self._thread.is_alive()
            )

    def get_status(self) -> dict[str, Any]:
        with self._state_lock:
            snap = dict(self._status)
            snap["running"] = bool(
                self._status["running"]
                and self._thread is not None
                and self._thread.is_alive()
            )
            return snap

    def record_manual_case_sync(self, report: dict[str, Any]) -> None:
        """Reflect a single-case manual sync in the shared status snapshot."""
        now_iso = _utc_now()
        err = report.get("error")
        with self._state_lock:
            self._status["last_sync_at"] = now_iso
            self._status["last_trigger"] = "manual_case"
            self._status["last_new_replies"] = int(report.get("new_replies_processed", 0))
            self._status["last_cases_checked"] = 1
            if err:
                self._status["last_status"] = "error"
                self._status["last_error"] = str(err)
                self._status["last_error_at"] = now_iso
            else:
                self._status["last_status"] = "ok"
                self._status["last_success_at"] = now_iso
                self._status["last_error"] = None

    def run_once(
        self,
        *,
        now: datetime | None = None,
        trigger: str = "manual",
        simulate_ai_failure: str | None = None,
    ) -> dict[str, Any]:
        """Execute a single sync + due pre-authorized follow-up cycle."""
        with self._cycle_lock:
            now_iso = _utc_now()
            errors: list[str] = []
            thread_reports: list[dict[str, Any]] = []
            followup_reports: list[dict[str, Any]] = []

            try:
                # 0. Snapshot already-authorized scheduled follow-ups BEFORE Step 1 sync starts.
                #    Any new follow-up authorized mid-cycle will wait for the next cycle's fresh sync.
                eligible_followup_ids: set[str] = set()
                for c in self.workflow.db.list_cases():
                    for fu in self.workflow.db.list_followups(c.id):
                        if fu.preauth_enabled and not fu.preauth_used and fu.status == "scheduled":
                            eligible_followup_ids.add(fu.id)

                # 1. Sync active threads first so any newly arrived reply is detected
                #    BEFORE evaluating due pre-authorized follow-ups.
                thread_reports = self.workflow.sync_all_active_threads(
                    simulate_ai_failure=simulate_ai_failure
                )
                failed_sync_case_ids: set[str] = set()
                synced_threads_by_case: dict[str, str] = {}
                for rep in thread_reports:
                    cid = rep.get("case_id")
                    tid = rep.get("thread_id")
                    if rep.get("error") or not rep.get("synced"):
                        if cid:
                            failed_sync_case_ids.add(str(cid))
                        if rep.get("error"):
                            errors.append(f"sync[{cid}]: {rep['error']}")
                    elif cid and tid:
                        synced_threads_by_case[str(cid)] = str(tid)

                # 2. Execute due, explicitly pre-authorized one-time follow-ups ONLY for
                #    follow-ups authorized before Step 1 AND cases whose CURRENT primary_thread_id
                #    was successfully synced in Step 1.
                followup_reports = self.workflow.execute_due_preauthorized_followups(
                    now=now,
                    skip_case_ids=failed_sync_case_ids,
                    synced_threads_by_case=synced_threads_by_case,
                    eligible_followup_ids=eligible_followup_ids,
                )
                for rep in followup_reports:
                    if rep.get("error"):
                        errors.append(f"followup[{rep.get('case_id')}]: {rep['error']}")
            except Exception as exc:
                errors.append(str(exc))

            new_replies = sum(int(r.get("new_replies_processed", 0)) for r in thread_reports)
            followups_sent = sum(1 for r in followup_reports if r.get("sent") is True)
            had_error = len(errors) > 0

            with self._state_lock:
                self._status["cycles_completed"] += 1
                self._status["last_sync_at"] = now_iso
                self._status["last_trigger"] = trigger
                self._status["last_new_replies"] = new_replies
                self._status["last_followups_sent"] = followups_sent
                self._status["last_cases_checked"] = len(thread_reports)
                if had_error:
                    self._status["last_status"] = "error"
                    self._status["last_error"] = "; ".join(errors)
                    self._status["last_error_at"] = now_iso
                else:
                    self._status["last_status"] = "ok"
                    self._status["last_success_at"] = now_iso
                    self._status["last_error"] = None

            return {
                "ok": not had_error,
                "trigger": trigger,
                "synced_at": now_iso,
                "cases_checked": len(thread_reports),
                "new_replies_processed": new_replies,
                "followups_sent": followups_sent,
                "errors": errors,
                "thread_reports": thread_reports,
                "followup_reports": followup_reports,
                "sync_status": self.get_status(),
            }

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            # Wait first or run cleanly with restrained cadence: wait between cycles
            # so startup is instant, while still polling promptly on the configured interval.
            if self._stop_event.wait(timeout=self.interval_seconds):
                break
            if self._stop_event.is_set():
                break
            try:
                self.run_once(trigger="background")
            except Exception as exc:  # Defensive catch so background thread never dies
                now_iso = _utc_now()
                with self._state_lock:
                    self._status["last_sync_at"] = now_iso
                    self._status["last_trigger"] = "background"
                    self._status["last_status"] = "error"
                    self._status["last_error"] = str(exc)
                    self._status["last_error_at"] = now_iso
