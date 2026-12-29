from pathlib import Path
from fastapi.testclient import TestClient

from app.main import app
from app.database import init_db, create_manual_job, get_manual_jobs, update_manual_job, delete_manual_job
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

    updated = update_manual_job(
        job_id=created["id"],
        title="Principal Platform Engineer",
        company_name="Acme Corp India",
        expected_compensation="₹45 – 60 LPA",
        apply_link="https://acme.example.com/jobs/principal-platform",
        location="Remote",
        employment_type="Full time",
        workplace_type="Remote",
        experience_level="Senior",
    )
    assert updated is not None
    assert updated["title"] == "Principal Platform Engineer"
    assert updated["expected_compensation"] == "₹45 – 60 LPA"
    assert updated["workplace_type"] == "Remote"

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

        # Update all fields
        upd_resp = client.put(f"/api/admin/manual-jobs/{job_id}", json={
            "title": "Staff Backend Engineer",
            "company_name": "FinTechX Global",
            "expected_compensation": "₹50 – 65 LPA",
            "apply_link": "https://fintechx.example.com/careers/456",
            "location": "Bengaluru",
            "employment_type": "Contract",
            "workplace_type": "Hybrid",
            "experience_level": "Director",
        })
        assert upd_resp.status_code == 200
        assert upd_resp.json()["job"]["title"] == "Staff Backend Engineer"
        assert upd_resp.json()["job"]["expected_compensation"] == "₹50 – 65 LPA"
        assert upd_resp.json()["job"]["employment_type"] == "Contract"

        # Invalid URL on update rejected
        bad_upd = client.put(f"/api/admin/manual-jobs/{job_id}", json={
            "title": "Staff Backend Engineer",
            "company_name": "FinTechX Global",
            "expected_compensation": "₹50 – 65 LPA",
            "apply_link": "not-a-url",
        })
        assert bad_upd.status_code == 400

        # Non-existent ID on update returns 404
        missing_upd = client.put("/api/admin/manual-jobs/99999999", json={
            "title": "Staff Backend Engineer",
            "company_name": "FinTechX Global",
            "expected_compensation": "₹50 – 65 LPA",
            "apply_link": "https://fintechx.example.com/careers/456",
        })
        assert missing_upd.status_code == 404

        # Delete
        del_resp = client.delete(f"/api/admin/manual-jobs/{job_id}")
        assert del_resp.status_code == 200
        assert client.delete(f"/api/admin/manual-jobs/{job_id}").status_code == 404
    finally:
        app.dependency_overrides.pop(verify_admin_session, None)


def test_manual_jobs_api_key_endpoint():
    init_db()
    client = TestClient(app)

    # Wrong API key rejected (401)
    bad_key_resp = client.get(
        "/api/admin/manual-jobs/add",
        params={
            "api_key": "wrongkey",
            "title": "Test API Job",
            "company_name": "Acme",
            "expected_compensation": "₹20 LPA",
            "apply_link": "https://acme.example.com/apply",
        },
    )
    assert bad_key_resp.status_code == 401

    # Missing API key rejected (422)
    missing_key_resp = client.get(
        "/api/admin/manual-jobs/add",
        params={
            "title": "Test API Job",
            "company_name": "Acme",
            "expected_compensation": "₹20 LPA",
            "apply_link": "https://acme.example.com/apply",
        },
    )
    assert missing_key_resp.status_code == 422

    # Valid GET with custom free-text employment_type, workplace_type, experience_level
    created_ids = []
    try:
        resp = client.get(
            "/api/admin/manual-jobs/add",
            params={
                "api_key": "jainraunak846",
                "title": "AI Solutions Architect",
                "company_name": "CloudNova",
                "expected_compensation": "₹45 – 60 LPA",
                "apply_link": "https://cloudnova.example.com/jobs/ai-arch",
                "location": "Bengaluru / Remote",
                "employment_type": "Contract-to-Hire",
                "workplace_type": "Hybrid (2 days/week)",
                "experience_level": "6-10 Years",
            },
        )
        assert resp.status_code == 200, resp.text
        job = resp.json()["job"]
        created_ids.append(job["id"])
        assert job["title"] == "AI Solutions Architect"
        assert job["company_name"] == "CloudNova"
        assert job["expected_compensation"] == "₹45 – 60 LPA"
        assert job["apply_link"] == "https://cloudnova.example.com/jobs/ai-arch"
        assert job["location"] == "Bengaluru / Remote"
        assert job["employment_type"] == "Contract-to-Hire"
        assert job["workplace_type"] == "Hybrid (2 days/week)"
        assert job["experience_level"] == "6-10 Years"

        # Valid POST with experience_type alias & whitespace defaults
        resp_post = client.post(
            "/api/admin/manual-jobs/add",
            params={
                "api_key": "jainraunak846",
                "title": "Graduate Trainee Engineer",
                "company_name": "NextGen Systems",
                "expected_compensation": "₹8 – 12 LPA",
                "apply_link": "https://nextgen.example.com/careers/gte",
                "location": "   ",
                "employment_type": "Apprenticeship",
                "workplace_type": "Onsite (5 days)",
                "experience_type": "Freshers (0-1 Yr)",
            },
        )
        assert resp_post.status_code == 200, resp_post.text
        job2 = resp_post.json()["job"]
        created_ids.append(job2["id"])
        assert job2["location"] == "India"
        assert job2["employment_type"] == "Apprenticeship"
        assert job2["workplace_type"] == "Onsite (5 days)"
        assert job2["experience_level"] == "Freshers (0-1 Yr)"

        # Verify invalid apply_link rejected (400)
        bad_url = client.get(
            "/api/admin/manual-jobs/add",
            params={
                "api_key": "jainraunak846",
                "title": "Bad URL Role",
                "company_name": "Acme",
                "expected_compensation": "₹10 LPA",
                "apply_link": "ftp://bad.example.com",
            },
        )
        assert bad_url.status_code == 400

        # Confirm both appear on public /api/jobs/manual
        pub = client.get("/api/jobs/manual")
        assert pub.status_code == 200
        pub_ids = {j["id"] for j in pub.json()["results"]}
        assert set(created_ids).issubset(pub_ids)
    finally:
        for jid in created_ids:
            delete_manual_job(jid)


def test_manual_jobs_api_key_delete_by_url_endpoint():
    init_db()
    client = TestClient(app)

    # Wrong / missing API key rejected
    assert client.delete(
        "/api/admin/manual-jobs/delete",
        params={"api_key": "wrongkey", "apply_link": "https://del.example.com/job/1"},
    ).status_code == 401
    assert client.delete(
        "/api/admin/manual-jobs/delete",
        params={"apply_link": "https://del.example.com/job/1"},
    ).status_code == 422

    # Missing / invalid URL rejected
    assert client.delete(
        "/api/admin/manual-jobs/delete",
        params={"api_key": "jainraunak846"},
    ).status_code == 400
    assert client.get(
        "/api/admin/manual-jobs/delete",
        params={"api_key": "jainraunak846", "apply_link": "ftp://bad.example.com/job"},
    ).status_code == 400

    # Non-existent URL returns 404
    assert client.delete(
        "/api/admin/manual-jobs/delete",
        params={"api_key": "jainraunak846", "apply_link": "https://del.example.com/does-not-exist"},
    ).status_code == 404

    created_ids = []
    try:
        # 1. Delete via DELETE with trailing slash normalization
        j1 = create_manual_job(
            title="Delete Test 1",
            company_name="DelCorp",
            expected_compensation="₹20 LPA",
            apply_link="https://del.example.com/jobs/role-1",
        )
        created_ids.append(j1["id"])
        r1 = client.delete(
            "/api/admin/manual-jobs/delete",
            params={"api_key": "jainraunak846", "apply_link": "https://del.example.com/jobs/role-1/"},
        )
        assert r1.status_code == 200, r1.text
        assert r1.json()["deleted_count"] == 1
        assert r1.json()["deleted_jobs"][0]["id"] == j1["id"]
        created_ids.remove(j1["id"])

        # 2. Delete via GET with case-insensitive fallback
        j2 = create_manual_job(
            title="Delete Test 2",
            company_name="DelCorp",
            expected_compensation="₹22 LPA",
            apply_link="https://del.example.com/Jobs/Role-2",
        )
        created_ids.append(j2["id"])
        r2 = client.get(
            "/api/admin/manual-jobs/delete",
            params={"api_key": "jainraunak846", "apply_link": "https://del.example.com/jobs/role-2"},
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["deleted_count"] == 1
        assert r2.json()["deleted_jobs"][0]["id"] == j2["id"]
        created_ids.remove(j2["id"])

        # 3. Delete duplicate URLs via POST using `url` alias
        j3a = create_manual_job(
            title="Delete Test 3a",
            company_name="DelCorp",
            expected_compensation="₹25 LPA",
            apply_link="https://del.example.com/jobs/role-3?gh_jid=123",
        )
        j3b = create_manual_job(
            title="Delete Test 3b",
            company_name="DelCorp",
            expected_compensation="₹25 LPA",
            apply_link="https://del.example.com/jobs/role-3?gh_jid=123",
        )
        created_ids.extend([j3a["id"], j3b["id"]])
        r3 = client.post(
            "/api/admin/manual-jobs/delete",
            params={"api_key": "jainraunak846", "url": "https://del.example.com/jobs/role-3?gh_jid=123"},
        )
        assert r3.status_code == 200, r3.text
        assert r3.json()["deleted_count"] == 2
        assert {j["id"] for j in r3.json()["deleted_jobs"]} == {j3a["id"], j3b["id"]}
        created_ids.remove(j3a["id"])
        created_ids.remove(j3b["id"])

        # Confirm none remain on public /api/jobs/manual
        pub_ids = {j["id"] for j in client.get("/api/jobs/manual").json()["results"]}
        assert not ({j1["id"], j2["id"], j3a["id"], j3b["id"]} & pub_ids)
    finally:
        for jid in created_ids:
            delete_manual_job(jid)

