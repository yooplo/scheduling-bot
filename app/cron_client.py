from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from .models import ReminderSpec, ScheduledReminder
from .reminder_recovery import DIRECT_WINDOW, RECOVERY_HORIZON, RecoveryCandidate, in_catchup_window, occurrence_due


class CronJobClient:
    """Persist independent reminders as expiring cron-job.org jobs."""

    API_URL = "https://api.cron-job.org"
    TITLE_PREFIX = "SchedulingBot reminder:"
    RECOVERY_TITLE_PREFIX = "SchedulingBot reminder v2:"
    CATCHUP_TITLE_PREFIX = "SchedulingBot reminder v3:"
    RECOVERY_MINUTES = int(DIRECT_WINDOW.total_seconds() // 60)
    WEEKLY_TITLE_PREFIX = "SchedulingBot weekly:"

    def __init__(self, api_key: str, service_base_url: str, scheduler_secret: str, timezone_name: str) -> None:
        self._headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        self._callback_url = service_base_url.rstrip("/") + "/scheduled/standalone-reminder"
        self._scheduler_secret = scheduler_secret
        self._timezone = timezone_name

    async def create_reminder(self, telegram_user_id: int, message: str, due_at: datetime, *, recurrence: str | None = None) -> int:
        due_at = due_at.astimezone(ZoneInfo(self._timezone)).replace(microsecond=0)
        job = self._job_payload(telegram_user_id, message, due_at, recurrence=recurrence)
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.put(f"{self.API_URL}/jobs", headers=self._headers, json={"job": job})
            response.raise_for_status()
            job_id = int(response.json()["jobId"])
            extended_data = {
                **job["extendedData"],
                "body": json.dumps({"job_id": job_id, "telegram_user_id": telegram_user_id, "message": message, "due_at": due_at.isoformat(), **({"recurrence": recurrence} if recurrence else {})}),
            }
            try:
                response = await client.patch(
                    f"{self.API_URL}/jobs/{job_id}", headers=self._headers,
                    json={"job": {"extendedData": extended_data, "enabled": True}},
                )
                response.raise_for_status()
            except Exception:
                await client.delete(f"{self.API_URL}/jobs/{job_id}", headers=self._headers)
                raise
        return job_id

    def _job_payload(self, telegram_user_id: int, message: str, due_at: datetime, *, recurrence: str | None = None) -> dict:
        due_at = due_at.astimezone(ZoneInfo(self._timezone))
        attempts = [due_at + timedelta(minutes=offset) for offset in range(self.RECOVERY_MINUTES + 1)]
        schedule = {
            "timezone": self._timezone,
            "expiresAt": int((due_at.astimezone(timezone.utc) + RECOVERY_HORIZON).astimezone(due_at.tzinfo).strftime("%Y%m%d%H%M%S")),
            "hours": sorted({at.hour for at in attempts}),
            "mdays": sorted({at.day for at in attempts}),
            "minutes": sorted({at.minute for at in attempts}),
            "months": sorted({at.month for at in attempts}),
            "wdays": [-1],
        }
        prefix = self.CATCHUP_TITLE_PREFIX
        if recurrence == "weekly":
            prefix = self.WEEKLY_TITLE_PREFIX
            schedule.update(expiresAt=0, mdays=[-1], months=[-1],
                            wdays=sorted({(at.weekday() + 1) % 7 for at in attempts}))
        details = f"{due_at.weekday()},{due_at.hour},{due_at.minute}:" if recurrence == "weekly" else ""
        title = f"{prefix}{telegram_user_id}:{details}{message}"[:128]
        job = {
            "url": self._callback_url,
            "enabled": False,
            "title": title,
            "saveResponses": False,
            "requestMethod": 1,
            "requestTimeout": 60,
            "schedule": schedule,
            "extendedData": {
                "headers": {"Authorization": f"Bearer {self._scheduler_secret}", "Content-Type": "application/json"},
                "body": "{}",
            },
        }
        return job

    def _one_off_due(self, job, prefix):
        expiry = datetime.strptime(str(job["schedule"]["expiresAt"]), "%Y%m%d%H%M%S").replace(tzinfo=ZoneInfo(self._timezone))
        if prefix.startswith(self.CATCHUP_TITLE_PREFIX):
            return (expiry.astimezone(timezone.utc) - RECOVERY_HORIZON).astimezone(expiry.tzinfo)
        return expiry - DIRECT_WINDOW

    @staticmethod
    def _weekly_due(details, now, *, upcoming):
        slot, message = details.split(":", 1)
        weekday, hour, minute = map(int, slot.split(","))
        if not 0 <= weekday <= 6:
            raise ValueError("Invalid weekly reminder weekday")
        due = (now + timedelta(days=(weekday-now.weekday()) % 7)).replace(
            hour=hour, minute=minute, second=0, microsecond=0)
        if upcoming and due <= now:
            due += timedelta(weeks=1)
        elif not upcoming and due > now:
            due -= timedelta(weeks=1)
        return due, message

    async def _list_jobs(self):
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(f"{self.API_URL}/jobs", headers=self._headers)
            response.raise_for_status()
            return response.json().get("jobs", [])

    async def list_reminders(self, telegram_user_id: int, include_history: bool = False) -> list[ScheduledReminder]:
        jobs = await self._list_jobs()
        prefixes = tuple(f"{prefix}{telegram_user_id}:" for prefix in (
            self.CATCHUP_TITLE_PREFIX, self.RECOVERY_TITLE_PREFIX, self.TITLE_PREFIX, self.WEEKLY_TITLE_PREFIX))
        reminders: list[ScheduledReminder] = []
        now = datetime.now(ZoneInfo(self._timezone))
        for job in jobs:
            title = job.get("title")
            prefix = next((prefix for prefix in prefixes if isinstance(title, str) and title.startswith(prefix)), None)
            if prefix is None or (not job.get("enabled") and not include_history):
                continue
            schedule = job.get("schedule", {})
            reminder_message = title[len(prefix):]
            try:
                if prefix == prefixes[3]:
                    due_at, reminder_message = self._weekly_due(reminder_message, now, upcoming=True)
                elif prefix in prefixes[:2]:
                    due_at = self._one_off_due(job, prefix)
                    window = RECOVERY_HORIZON if prefix == prefixes[0] else DIRECT_WINDOW
                    if not include_history and now > due_at + window:
                        continue
                elif include_history and schedule.get("expiresAt"):
                    due_at = datetime.strptime(str(schedule["expiresAt"]), "%Y%m%d%H%M%S").replace(tzinfo=ZoneInfo(self._timezone)) - timedelta(days=1)
                elif job.get("nextExecution"):
                    due_at = datetime.fromtimestamp(job["nextExecution"], tz=ZoneInfo(self._timezone))
                else:
                    due_at = datetime(
                        now.year, int(schedule["months"][0]), int(schedule["mdays"][0]),
                        int(schedule["hours"][0]), int(schedule["minutes"][0]), tzinfo=ZoneInfo(self._timezone))
                if include_history and due_at < now - RECOVERY_HORIZON:
                    continue
                deadline = due_at + (RECOVERY_HORIZON if prefix == prefixes[0] else DIRECT_WINDOW) if prefix in prefixes[:2] else due_at
                catchup = prefix == prefixes[0] and in_catchup_window(due_at, now)
                status = "Scheduled"
                if job.get("lastStatus", 0) not in (0, 1):
                    status = "Failed scheduler attempt" + (
                        " (catch-up window open)" if catchup and job.get("enabled") else
                        " (retry window open)" if now <= deadline and job.get("enabled") else "")
                elif now > deadline:
                    status = "Expired (delivery unconfirmed)"
                elif not job.get("enabled"):
                    status = "Disabled"
                elif now >= due_at:
                    status = "Overdue (catch-up pending)" if catchup else "Overdue / retrying"
                reminders.append(ScheduledReminder(
                    event_id=f"cron:{int(job['jobId'])}", reminder=ReminderSpec(message=(reminder_message or "Reminder")),
                    due_at=due_at, standalone=True, status=status, recurrence="weekly" if prefix == prefixes[3] else None))
            except (KeyError, IndexError, TypeError, ValueError):
                continue
        return sorted(reminders, key=lambda item: item.due_at)

    async def recovery_candidates(self, owners: set[int], now: datetime) -> list[RecoveryCandidate]:
        """Inspect summaries; never use their truncated titles as reminder text."""
        now = now.astimezone(ZoneInfo(self._timezone))
        prefixes = {f"{prefix}{owner}:": owner for owner in owners
                    for prefix in (self.CATCHUP_TITLE_PREFIX, self.RECOVERY_TITLE_PREFIX, self.WEEKLY_TITLE_PREFIX)}
        candidates = []
        for job in await self._list_jobs():
            title = job.get("title")
            prefix = next((key for key in prefixes if isinstance(title, str) and title.startswith(key)), None)
            if prefix is None or job.get("enabled") is not True or job.get("url", self._callback_url) != self._callback_url:
                continue
            try:
                recurrence = "weekly" if prefix.startswith(self.WEEKLY_TITLE_PREFIX) else None
                due = (self._weekly_due(title[len(prefix):], now, upcoming=False)[0]
                       if recurrence else self._one_off_due(job, prefix))
                job_id = int(job["jobId"])
                if job_id > 0 and in_catchup_window(due, now):
                    candidates.append(RecoveryCandidate(job_id, prefixes[prefix], due, recurrence))
            except (KeyError, IndexError, TypeError, ValueError):
                continue
        return sorted(candidates, key=lambda item: (item.due_at, item.job_id))

    async def recovery_payload(self, candidate: RecoveryCandidate, now: datetime) -> dict | None:
        """Re-read current details and validate the exact authorized due occurrence."""
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(f"{self.API_URL}/jobs/{candidate.job_id}", headers=self._headers)
            if response.status_code == 404:
                return None
            response.raise_for_status()
        try:
            job = response.json()["jobDetails"]
            extended = job["extendedData"]
            body = json.loads(extended["body"])
            headers = {key.lower(): value for key, value in extended["headers"].items()}
            if not isinstance(body["message"], str) or not body["message"].strip() or len(body["message"]) > 1000:
                return None
            anchor = datetime.fromisoformat(body["due_at"])
            if anchor.utcoffset() is None:
                return None
            anchor = anchor.astimezone(ZoneInfo(self._timezone))
            actual_due = occurrence_due(anchor, now.astimezone(anchor.tzinfo), body.get("recurrence"))
            # The list API exposes the schedule only to whole seconds. The
            # canonical payload may retain microseconds from older requests.
            if actual_due.replace(microsecond=0) != candidate.due_at:
                return None
            prefix = next((f"{p}{candidate.owner}:" for p in
                           (self.CATCHUP_TITLE_PREFIX, self.RECOVERY_TITLE_PREFIX, self.WEEKLY_TITLE_PREFIX)
                           if job["title"].startswith(f"{p}{candidate.owner}:")), None)
            if prefix is None:
                return None
            expected = self._job_payload(candidate.owner, body["message"], anchor, recurrence=candidate.recurrence)["schedule"]
            summary_due = (self._weekly_due(job["title"][len(prefix):], now.astimezone(anchor.tzinfo), upcoming=False)[0]
                           if candidate.recurrence else self._one_off_due(job, prefix))
            schedule = job["schedule"]
            if (schedule["timezone"] != expected["timezone"] or summary_due != candidate.due_at
                    or any(set(schedule[k]) != set(expected[k]) for k in ("hours", "mdays", "minutes", "months", "wdays"))):
                return None
            if (job.get("enabled") is not True or job["url"] != self._callback_url
                    or headers.get("authorization") != f"Bearer {self._scheduler_secret}"
                    or body["job_id"] != candidate.job_id or body["telegram_user_id"] != candidate.owner
                    or body.get("recurrence") != candidate.recurrence
                    or not in_catchup_window(actual_due, now)
                    or not isinstance(body["message"], str) or not body["message"].strip()
                    or len(body["message"]) > 1000):
                return None
            return body
        except (KeyError, AttributeError, TypeError, ValueError):
            return None

    async def verified_removal_snapshot(self, owner: int, listed: ScheduledReminder) -> ScheduledReminder | None:
        """Read canonical callback contents instead of trusting a truncated list title."""
        job_id = int(listed.event_id.removeprefix("cron:"))
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(f"{self.API_URL}/jobs/{job_id}", headers=self._headers)
            if response.status_code == 404:
                return None
            response.raise_for_status()
        try:
            job = response.json()["jobDetails"]
            body = json.loads(job["extendedData"]["body"])
            message = body["message"]
            if (job["url"] != self._callback_url or not job.get("enabled", True)
                    or body["telegram_user_id"] != owner or body["job_id"] != job_id
                    or body.get("recurrence") != listed.recurrence
                    or not isinstance(message, str) or not 1 <= len(message) <= 1000
                    or not listed.reminder.message or not message.startswith(listed.reminder.message)):
                return None
            if not body.get("due_at"):
                # Legacy callbacks have no absolute timestamp; remove but do not
                # offer to reconstruct a time that cannot be verified.
                return listed.model_copy(update={"status": "Legacy timing unverified"})
            anchor = datetime.fromisoformat(body["due_at"])
            if anchor.utcoffset() is None:
                return None
            now = datetime.now(ZoneInfo(self._timezone))
            anchor = anchor.astimezone(now.tzinfo)
            due = anchor
            if listed.recurrence == "weekly" and due <= now:
                due = occurrence_due(anchor, now, "weekly") + timedelta(weeks=1)
            if due != listed.due_at:
                return None
            return listed.model_copy(update={"reminder": listed.reminder.model_copy(update={"message": message})})
        except (AttributeError, KeyError, ValueError, TypeError):
            return None

    async def is_current_reminder(self, job_id: int, telegram_user_id: int, message: str, due_at: str | None, *, recurrence: str | None = None) -> bool:
        """Reject callbacks queued before a job was changed or deleted."""
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(f"{self.API_URL}/jobs/{job_id}", headers=self._headers)
            if response.status_code == 404:
                return False
            response.raise_for_status()
            job = response.json()["jobDetails"]
            body = json.loads(job["extendedData"]["body"])
            return (
                job["url"] == self._callback_url
                and job.get("enabled", True)
                and body.get("job_id") == job_id
                and body.get("telegram_user_id") == telegram_user_id
                and body.get("message") == message
                and body.get("due_at") == due_at
                and body.get("recurrence") == recurrence
            )

    async def update_reminder(self, job_id: int, telegram_user_id: int, due_at: datetime) -> None:
        due_at = due_at.astimezone(ZoneInfo(self._timezone)).replace(microsecond=0)
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(f"{self.API_URL}/jobs/{job_id}", headers=self._headers)
            response.raise_for_status()
            job = response.json()["jobDetails"]
            extended = job["extendedData"]
            body = json.loads(extended["body"])
            if body.get("telegram_user_id") != telegram_user_id or body.get("job_id") != job_id:
                raise ValueError("Reminder ownership mismatch")
            message = body["message"]
            updated = self._job_payload(telegram_user_id, message, due_at, recurrence=body.get("recurrence"))
            response = await client.patch(f"{self.API_URL}/jobs/{job_id}", headers=self._headers, json={"job": {
                "schedule": updated["schedule"], "title": updated["title"], "enabled": True,
                "extendedData": {**extended, "body": json.dumps({**body, "due_at": due_at.isoformat()})},
            }})
            response.raise_for_status()

    async def delete_reminder(self, job_id: int) -> None:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.delete(f"{self.API_URL}/jobs/{job_id}", headers=self._headers)
            response.raise_for_status()
