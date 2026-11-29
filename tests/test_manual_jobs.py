from pathlib import Path
from fastapi.testclient import TestClient

from app.main import app
from app.database import init_db, create_manual_job, get_manual_jobs, delete_manual_job
from app.routers.admin import verify_admin_session


def test_manual_jobs_db_crud():
    init_db()
    created = create_manual_job(
        title="Staff Platform Engineer",
        company_name="Acme Corp",
        expected_compensation="₹35 – 48 LPA",
        apply_link="https://acme.example.com/jobs/staff-platform",
        location="Bengaluru",
        employment_type="Full time",
        workplace_type="Hybrid",
        experience_level="Senior",
    )
    assert created["id"] > 0
    assert created["title"] == "Staff Platform Engineer"
    assert created["company_name"] == "Acme Corp"
    assert created["expected_compensation"] == "₹35 – 48 LPA"

    jobs = get_manual_jobs(active_only=True)
    assert any(j["id"] == created["id"] for j in jobs)

    assert delete_manual_job(created["id"]) is True
    assert delete_manual_job(created["id"]) is False


def test_manual_jobs_api_and_pages():
    init_db()
    client = TestClient(app)

    # Public pages & sitemap
    assert client.get("/active-jobs").status_code == 200
    assert client.get("/active-jobs.html").status_code == 200

    sitemap_path = Path("frontend/static/sitemap.xml")
    assert "https://corporateguild.com/active-jobs.html" in sitemap_path.read_text(encoding="utf-8")

    # Unauthenticated admin endpoints must reject
    unauth_resp = client.post("/api/admin/manual-jobs", json={
        "title": "Test Role",
        "company_name": "Test Co",
        "expected_compensation": "₹20 LPA",
        "apply_link": "https://example.com/apply",
    })
    assert unauth_resp.status_code in (401, 403)

    # Override admin session for API CRUD test
    app.dependency_overrides[verify_admin_session] = lambda: {"username": "test_admin", "role": "admin"}
    try:
        # Invalid URL rejected
        bad_resp = client.post("/api/admin/manual-jobs", json={
            "title": "Test Role",
            "company_name": "Test Co",
            "expected_compensation": "₹20 LPA",
            "apply_link": "ftp://invalid.example.com",
        })
        assert bad_resp.status_code == 400

        # Valid create
        create_resp = client.post("/api/admin/manual-jobs", json={
            "title": "Principal Backend Engineer",
            "company_name": "FinTechX",
            "expected_compensation": "₹40 – 55 LPA",
            "apply_link": "https://fintechx.example.com/careers/123",
            "location": "Remote (India)",
        })
        assert create_resp.status_code == 200
        job_id = create_resp.json()["job"]["id"]

        # Admin list includes it
        list_resp = client.get("/api/admin/manual-jobs")
        assert list_resp.status_code == 200
        assert any(j["id"] == job_id for j in list_resp.json()["jobs"])

        # Public Active Jobs API includes it
        pub_resp = client.get("/api/jobs/manual")
        assert pub_resp.status_code == 200
        assert any(j["id"] == job_id for j in pub_resp.json()["results"])

        # Delete
        del_resp = client.delete(f"/api/admin/manual-jobs/{job_id}")
        assert del_resp.status_code == 200
        assert client.delete(f"/api/admin/manual-jobs/{job_id}").status_code == 404
    finally:
        app.dependency_overrides.pop(verify_admin_session, None)
