from conftest import create_company, create_task


def test_asset_dsl_keeps_filters_outside_or_and_counts_before_paging(client):
    company = create_company(client)
    other = create_company(client)
    task = create_task(client)
    response = client.post("/api/assets", json={
        "task_id": task["id"],
        "assets": [
            {
                "type": "service", "url": "https://dsl-one.example.org",
                "page_title": "Admin Console", "technologies": ["Nginx"], "status_code": 200,
                "company_id": company["id"],
            },
            {
                "type": "service", "url": "https://dsl-two.example.org",
                "page_title": "Other Console", "technologies": ["Nginx"],
                "company_id": other["id"],
            },
        ],
    })
    assert response.is_success, response.text
    assert response.json()["errors"] is None
    target, _ = [item["id"] for item in response.json()["results"]]
    response = client.post("/api/assets", json={"assets": [
        {
            "type": "service", "url": "https://dsl-unattached.example.org",
            "page_title": "Admin Console", "company_id": company["id"],
        },
    ]})
    assert response.is_success and response.json()["errors"] is None

    params = {
        "type": "service",
        "task_id": task["id"],
        "company_id": company["id"],
        "dsl": 'title="Admin Console" OR tech==Nginx AND port>=443',
    }
    response = client.get("/api/assets", params=params)
    assert response.is_success, response.text
    page = response.json()
    assert page["total"] == page["count"] == 1
    assert page["assets"][0]["id"] == target
    assert page["assets"][0]["task_source"] == "api"
    assert client.get("/api/assets", params={**params, "offset": 1}).json() == {
        "total": 1, "count": 0, "assets": [],
    }

    excluded = client.get("/api/assets", params={
        "type": "service", "task_id": task["id"], "dsl": "status!=200 AND tech=nginx",
    }).json()
    assert [asset["company_id"] for asset in excluded["assets"]] == [other["id"]]
    bare = client.get("/api/assets", params={
        "type": "service", "task_id": task["id"], "dsl": '"Admin Console"',
    }).json()
    assert [asset["id"] for asset in bare["assets"]] == [target]


def test_asset_dsl_reports_invalid_queries_before_database_execution(client):
    for query in ("port=abc", "title>test", "(port=443 OR", "a" * 4097, "(" * 33 + "a" + ")" * 33):
        response = client.get("/api/assets", params={"dsl": query})
        assert response.status_code == 400, response.text
