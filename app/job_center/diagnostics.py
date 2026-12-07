"""Read the durable records owned by one job or media task."""

import sqlite3
from typing import Any

from app.contracts.diagnostics import DiagnosticEntry, DiagnosticReport


def job_diagnostics(conn: sqlite3.Connection, job: dict[str, Any]) -> DiagnosticReport:
    job_id = job["id"]
    task_id = job.get("domainTaskId")
    report = DiagnosticReport(id=job_id, taskId=task_id, entries=[
        DiagnosticEntry(source="job", id=job_id, at=job["updatedAt"], state=job["state"],
                        stage=job.get("stage"), code=(job.get("error") or {}).get("code")),
    ])
    if not task_id:
        report.entries.extend(
            DiagnosticEntry(source="job", id=event["id"], at=event["createdAt"],
                            state=event.get("toState"), stage=event.get("stage"))
            for event in job["events"][-200:]
        )
    else:
        for event in conn.execute(
            """SELECT id, created_at, to_state, stage FROM pipeline_event WHERE task_id=?
                ORDER BY created_at DESC, id DESC LIMIT 200""", (task_id,),
        ):
            report.entries.append(DiagnosticEntry(source="task", id=event["id"], at=event["created_at"],
                                                  state=event["to_state"], stage=event["stage"]))
        task = conn.execute(
            "SELECT delivery_held_at, delivery_hold_reason, delivery_receipt_id FROM pipeline_task WHERE id=?",
            (task_id,),
        ).fetchone()
        if task and task["delivery_hold_reason"]:
            report.entries.append(DiagnosticEntry(source="task", id=task_id, at=task["delivery_held_at"],
                                                  stage="hold", code=task["delivery_hold_reason"]))
        for row in conn.execute(
            """SELECT id, created_at, submitted_at, provider_checked_at, provider_terminal_at,
                      last_receive_checked_at, updated_at, state, receive_phase, guard.authorized_at
                 FROM transfer_job LEFT JOIN delivery_transfer_submit_guard guard ON guard.transfer_job_id=transfer_job.id
                WHERE id IN (
                    SELECT transfer_job_id FROM pipeline_task WHERE id=?
                    UNION SELECT transfer_job_id FROM transfer_job_task WHERE task_id=?
                    UNION SELECT transfer_id FROM episode_cutover_owner WHERE task_id=?
                ) ORDER BY created_at, id""",
            (task_id, task_id, task_id),
        ):
            for field, stage in (
                ("created_at", "created"), ("authorized_at", "submit_authorized"), ("submitted_at", "submitted"),
                ("provider_checked_at", "provider_check"), ("last_receive_checked_at", "receive_check"),
                ("provider_terminal_at", "provider_terminal"),
            ):
                if row[field]:
                    report.entries.append(DiagnosticEntry(source="transfer", id=row["id"], at=row[field], stage=stage))
            report.entries.append(DiagnosticEntry(source="transfer", id=row["id"], at=row["updated_at"],
                                                  state=row["state"], stage=row["receive_phase"]))
            for callback in conn.execute(
                """SELECT outcome, recorded_at FROM delivery_reservation_callback WHERE transfer_job_id=?
                    ORDER BY recorded_at DESC LIMIT 30""", (row["id"],),
            ):
                report.entries.append(DiagnosticEntry(source="transfer", id=row["id"], at=callback["recorded_at"],
                                                      state=callback["outcome"], stage="provider_receipt"))
        if task and task["delivery_receipt_id"]:
            receipt = conn.execute(
                "SELECT id, committed_at FROM asset_delivery_receipt WHERE id=? AND task_id=?",
                (task["delivery_receipt_id"], task_id),
            ).fetchone()
            if receipt:
                report.entries.append(DiagnosticEntry(source="delivery", id=receipt["id"],
                                                      at=receipt["committed_at"], state="delivered"))
    report.entries.sort(key=lambda item: item.at or "")
    return report
