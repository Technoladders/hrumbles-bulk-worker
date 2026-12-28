"""
tests/test_expired_batches.py
An expired or cancelled OpenAI batch still returns (and bills) the requests it
finished. Poll used to mark every file in it failed without reading them.

Run:
    python -m unittest tests.test_expired_batches -v
"""
import json
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault(
    "SUPABASE_SERVICE_KEY",
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJyb2xlIjoic2VydmljZV9yb2xlIn0.fake",
)
os.environ.setdefault("OPENAI_API_KEY", "sk-dummy")
os.environ.setdefault("YOHR_ALLOW_SHARED_KEY", "true")

import bulk_tasks  # noqa: E402

F1 = "11111111-1111-1111-1111-111111111111"   # finished before the batch ended
F2 = "22222222-2222-2222-2222-222222222222"   # never processed
F3 = "33333333-3333-3333-3333-333333333333"   # belongs to another batch


class _Query:
    """Applies filters to in-memory rows, so tests can assert on end state."""

    def __init__(self, db, name):
        self.db, self.name, self.filters, self.verb, self.payload = db, name, [], "select", None

    def insert(self, payload):
        self.verb, self.payload = "insert", payload
        return self

    def update(self, payload):
        self.verb, self.payload = "update", payload
        return self

    def eq(self, key, value):
        self.filters.append(lambda r: r.get(key) == value)
        return self

    def neq(self, key, value):
        self.filters.append(lambda r: r.get(key) != value)
        return self

    def in_(self, key, values):
        self.filters.append(lambda r: r.get(key) in set(values))
        return self

    def execute(self):
        table = self.db[self.name]
        if self.verb == "insert":
            table.extend(self.payload if isinstance(self.payload, list) else [self.payload])
        elif self.verb == "update":
            for row in [r for r in table if all(f(r) for f in self.filters)]:
                row.update(self.payload)

        class Result:
            data = []
        return Result()


class _DB:
    def __init__(self):
        self.tables = {
            "hr_resume_files": [
                {"id": F1, "ai_status": "queued", "ai_batch_job_id": "job-1"},
                {"id": F2, "ai_status": "queued", "ai_batch_job_id": "job-1"},
                {"id": F3, "ai_status": "queued", "ai_batch_job_id": "job-2"},
            ],
            "hr_resume_batch_jobs": [{"id": "job-1", "status": "processing"}],
            "hr_resume_ai_results": [],
        }

    def table(self, name):
        return _Query(self.tables, name)

    def file(self, file_id):
        return next(r for r in self.tables["hr_resume_files"] if r["id"] == file_id)

    @property
    def job(self):
        return self.tables["hr_resume_batch_jobs"][0]


def _line(file_id):
    body = {"choices": [{"message": {"content": json.dumps({"email": "A@b.com"})}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
    return json.dumps({"custom_id": "f" + file_id.replace("-", ""), "error": None,
                       "response": {"body": body}})


class _OpenAI:
    def __init__(self, status, output_file_id="out-1", lines=(), download_error=None):
        text = "\n".join(lines)

        class Batch:
            pass
        batch = Batch()
        batch.status, batch.output_file_id = status, output_file_id

        class Batches:
            def retrieve(self_inner, _id):
                return batch

        class Content:
            pass
        content = Content()
        content.text = text

        class Files:
            def content(self_inner, _id):
                if download_error:
                    raise download_error
                return content

            def delete(self_inner, _id):
                pass

        self.batches, self.files = Batches(), Files()


def _poll(db, openai):
    job = {"id": "job-1", "openai_batch_id": "batch-1", "organization_id": "org-1",
           "updated_at": datetime.now(timezone.utc).isoformat()}
    with patch.object(bulk_tasks, "supabase", db), patch.object(bulk_tasks, "openai_client", openai):
        return bulk_tasks._check_one_batch(job)


class TestEndedBatchKeepsFinishedResults(unittest.TestCase):
    def _assert_partial_saved(self, status):
        db = _DB()
        self.assertEqual(_poll(db, _OpenAI(status, lines=[_line(F1)])), "failed")

        results = db.tables["hr_resume_ai_results"]
        self.assertEqual([r["resume_file_id"] for r in results], [F1])
        self.assertEqual(results[0]["candidate_email"], "a@b.com")
        self.assertEqual(db.file(F1)["ai_status"], "done")
        self.assertEqual(db.file(F2)["ai_status"], "failed")
        self.assertEqual(db.file(F3)["ai_status"], "queued")
        self.assertEqual(db.job["status"], "failed")
        # still starts with 'OpenAI:' - the recovery script selects on that
        self.assertEqual(db.job["error_message"], f"OpenAI: {status} (1 results saved)")

    def test_expired_batch(self):
        self._assert_partial_saved("expired")

    def test_cancelled_batch(self):
        self._assert_partial_saved("cancelled")

    def test_no_output_file_fails_every_file_as_before(self):
        db = _DB()
        self.assertEqual(_poll(db, _OpenAI("failed", output_file_id=None)), "failed")
        self.assertEqual(db.tables["hr_resume_ai_results"], [])
        self.assertEqual(db.file(F1)["ai_status"], "failed")
        self.assertEqual(db.file(F2)["ai_status"], "failed")
        self.assertEqual(db.job["error_message"], "OpenAI: failed")

    def test_download_error_keeps_the_batch_for_the_next_poll(self):
        db = _DB()
        openai = _OpenAI("expired", download_error=RuntimeError("network"))
        self.assertEqual(_poll(db, openai), "in_progress")
        self.assertEqual(db.job["status"], "processing")
        self.assertEqual(db.file(F1)["ai_status"], "queued")
        self.assertEqual(db.file(F2)["ai_status"], "queued")

    def test_completed_batch_is_unchanged(self):
        db = _DB()
        self.assertEqual(_poll(db, _OpenAI("completed", lines=[_line(F1), _line(F2)])), "completed")
        self.assertEqual(db.file(F1)["ai_status"], "done")
        self.assertEqual(db.file(F2)["ai_status"], "done")
        self.assertEqual(db.job["status"], "completed")


if __name__ == "__main__":
    unittest.main()
