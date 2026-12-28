"""
tests/test_ingest_org_scope.py
The bulk-resume ingest runs with the service role, so row-level security does
not protect other organizations. Guards:
  * a candidate "exists" only inside the organization that uploaded the file:
    another organization's profile is never read as a match, updated or patched;
  * one batch can hold several organizations' files;
  * the same email twice in one batch makes one profile, not a failed row;
  * if the batch lookup fails, the per-row lookup is used (not "insert all"),
    and '_' / '%' in an email are not treated as wildcards.

Run:
    python -m unittest tests.test_ingest_org_scope -v
"""
import copy
import os
import re
import unittest
from unittest.mock import patch

os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault(
    "SUPABASE_SERVICE_KEY",
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJyb2xlIjoic2VydmljZV9yb2xlIn0.fake",
)
os.environ.setdefault("OPENAI_API_KEY", "sk-dummy")
os.environ.setdefault("YOHR_ALLOW_SHARED_KEY", "true")

import bulk_tasks  # noqa: E402

OLD = "2026-01-01T00:00:00+00:00"          # older than the 30-day window
RECENT = "2999-01-01T00:00:00+00:00"       # inside it, whatever today is


class _Res:
    def __init__(self, data):
        self.data = data


def _ilike(value, pattern):
    """Postgres ILIKE: % any run, _ any one character, backslash escapes."""
    out, i = "", 0
    while i < len(pattern):
        c = pattern[i]
        if c == "\\" and i + 1 < len(pattern):
            out += re.escape(pattern[i + 1])
            i += 2
            continue
        out += ".*" if c == "%" else "." if c == "_" else re.escape(c)
        i += 1
    return re.fullmatch(out, value or "", re.IGNORECASE) is not None


class _Query:
    """A query that really applies its filters, so a missing one shows up."""

    def __init__(self, db, table):
        self.db, self.table = db, table
        self.verb, self.payload, self.filters, self.max = None, None, [], None

    def select(self, *a, **k):
        self.verb = "select"
        return self

    def insert(self, payload):
        self.verb, self.payload = "insert", payload
        return self

    def update(self, payload):
        self.verb, self.payload = "update", payload
        return self

    def eq(self, col, val):
        self.filters.append(lambda r: r.get(col) == val)
        return self

    def in_(self, col, vals):
        if self.table == "hr_talent_pool" and self.verb == "select" and self.db.fail_batch_lookup:
            self.db.batch_lookup_failed = True
            raise RuntimeError("simulated batch lookup failure")
        self.filters.append(lambda r: r.get(col) in vals)
        return self

    def ilike(self, col, pattern):
        self.filters.append(lambda r: _ilike(r.get(col), pattern))
        return self

    def limit(self, n):
        self.max = n
        return self

    def execute(self):
        rows = self.db.tables.setdefault(self.table, [])
        if self.verb == "insert":
            new = dict(self.payload)
            if self.table == "hr_talent_pool":
                if any(r["email"] == new["email"] and r["organization_id"] == new["organization_id"]
                       for r in rows):
                    raise RuntimeError("23505 duplicate key (email, organization_id)")
                new.setdefault("id", f"new-{len(rows)}")
                new.setdefault("updated_at", RECENT)
            rows.append(new)
            return _Res([new])
        hit = [r for r in rows if all(f(r) for f in self.filters)]
        if self.verb == "update":
            for r in hit:
                r.update(self.payload)
        return _Res([dict(r) for r in hit[: self.max]])


class _DB:
    def __init__(self, claimed, pool, fail_batch_lookup=False):
        self.claimed = claimed
        self.tables = {
            "hr_talent_pool": copy.deepcopy(pool),
            "hr_resume_files": [{"id": r["resume_file_id"]} for r in claimed],
        }
        self.fail_batch_lookup, self.batch_lookup_failed = fail_batch_lookup, False

    def table(self, name):
        return _Query(self, name)

    def rpc(self, name, params=None):
        db = self

        class _Rpc:
            def execute(self):
                return _Res(db.claimed)
        return _Rpc()

    def pool(self, org):
        return [r for r in self.tables["hr_talent_pool"] if r["organization_id"] == org]

    def result(self, file_id):
        return next(r for r in self.tables["hr_resume_files"] if r["id"] == file_id).get("ingest_result")


def _row(file_id, org, email, name="Uploaded Name"):
    return {
        "resume_file_id": file_id, "ai_result_id": "ai-" + file_id, "organization_id": org,
        "extracted_profile": {"email": email, "candidate_name": name},
        "candidate_email": email, "storage_path": f"bulk/{org}/{file_id}.pdf",
        "resume_text": "text of " + file_id, "uploaded_by": "user-of-" + org,
    }


def _profile(pid, org, email, updated_at=OLD, resume_path="kept.pdf"):
    return {"id": pid, "organization_id": org, "email": email, "updated_at": updated_at,
            "resume_path": resume_path, "candidate_name": "Original " + pid}


def _ingest(db):
    with patch.object(bulk_tasks, "supabase", db):
        return bulk_tasks.ingest_candidates_batch()


class TestOtherOrganizationsAreNeverTouched(unittest.TestCase):
    def test_old_profile_elsewhere_is_not_overwritten(self):
        theirs = _profile("p-a", "org-a", "x@mail.com")
        db = _DB([_row("f1", "org-b", "x@mail.com")], [theirs])
        _ingest(db)
        self.assertEqual(db.pool("org-a"), [theirs])
        self.assertEqual([p["email"] for p in db.pool("org-b")], ["x@mail.com"])
        self.assertEqual(db.result("f1"), "INSERTED")

    def test_recent_profile_elsewhere_is_not_patched(self):
        theirs = _profile("p-a", "org-a", "x@mail.com", updated_at=RECENT, resume_path=None)
        db = _DB([_row("f1", "org-b", "x@mail.com")], [theirs])
        _ingest(db)
        self.assertEqual(db.pool("org-a"), [theirs])
        self.assertEqual(db.result("f1"), "INSERTED")

    def test_own_profile_is_the_match_when_both_organizations_have_one(self):
        mine = _profile("p-b", "org-b", "x@mail.com")
        theirs = _profile("p-a", "org-a", "x@mail.com")
        db = _DB([_row("f1", "org-b", "x@mail.com")], [mine, theirs])   # theirs listed last
        _ingest(db)
        self.assertEqual(db.pool("org-a"), [theirs])
        self.assertEqual(db.pool("org-b")[0]["candidate_name"], "Uploaded Name")
        self.assertEqual(db.result("f1"), "UPDATED")

    def test_one_batch_with_two_organizations(self):
        db = _DB([_row("f1", "org-a", "x@mail.com"), _row("f2", "org-b", "x@mail.com")], [])
        _ingest(db)
        self.assertEqual(len(db.pool("org-a")), 1)
        self.assertEqual(len(db.pool("org-b")), 1)
        self.assertEqual((db.result("f1"), db.result("f2")), ("INSERTED", "INSERTED"))


class TestLookupWithinOneOrganization(unittest.TestCase):
    def test_same_email_twice_in_a_batch_makes_one_profile(self):
        db = _DB([_row("f1", "org-b", "x@mail.com"), _row("f2", "org-b", "X@mail.com ")], [])
        out = _ingest(db)
        self.assertEqual(len(db.pool("org-b")), 1)
        self.assertEqual((db.result("f1"), db.result("f2")), ("INSERTED", "SKIPPED_RECENT"))
        self.assertEqual(out["failed"], 0)

    def test_failed_batch_lookup_still_finds_the_existing_profile(self):
        mine = _profile("p-b", "org-b", "x@mail.com")
        db = _DB([_row("f1", "org-b", "x@mail.com")], [mine], fail_batch_lookup=True)
        out = _ingest(db)
        self.assertTrue(db.batch_lookup_failed)
        self.assertEqual(db.result("f1"), "UPDATED")
        self.assertEqual(out["failed"], 0)

    def test_fallback_lookup_does_not_treat_underscore_as_wildcard(self):
        other_person = _profile("p-1", "org-b", "johnxdoe@mail.com")
        db = _DB([_row("f1", "org-b", "john_doe@mail.com")], [other_person], fail_batch_lookup=True)
        _ingest(db)
        self.assertEqual(db.pool("org-b")[0], other_person)
        self.assertEqual(db.result("f1"), "INSERTED")


if __name__ == "__main__":
    unittest.main()
