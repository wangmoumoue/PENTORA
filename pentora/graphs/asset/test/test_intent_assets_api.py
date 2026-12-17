from pentora.database import Database


def test_intent_assets_reads_local_and_direct_source_anchors(client, database_dsn, artex_task):
    task = artex_task
    path = f"/api/tasks/{task['id']}/intent-assets"
    assert client.get(path).json() == {"assets": []}
    with Database(database_dsn).connect() as conn:
        source_ids = []
        for _ in range(2):
            exploration = conn.execute(
                "INSERT INTO explorations(goal) VALUES ('inventory fixture') RETURNING id",
            ).fetchone()["id"]
            source = conn.execute(
                "INSERT INTO tasks(description, goal, exploration_id) VALUES ('','inventory fixture',%s) RETURNING id",
                (exploration,),
            ).fetchone()["id"]
            source_ids.append((source, exploration))
        (source, source_exp), (indirect, indirect_exp) = source_ids
        conn.execute(
            "INSERT INTO task_relations(task_id, source_task_id) VALUES (%s,%s), (%s,%s)",
            (task["id"], source, source, indirect),
        )
        asset = conn.execute(
            """
            INSERT INTO assets(type, service_type, ip, port, service_name)
            VALUES ('service', 'other', '192.0.2.20', 443, 'inventory') RETURNING id
            """,
        ).fetchone()["id"]
        local_id, inherited_id, _, _ = [
            row["id"] for row in conn.execute(
                """
                INSERT INTO exploration_nodes(exploration_id, kind, state)
                VALUES (%s,'intent','open'), (%s,'intent','done'),
                       (%s,'intent','open'), (%s,'intent','done') RETURNING id
                """,
                (task["exploration_id"], source_exp, source_exp, indirect_exp),
            )
        ]
        conn.execute(
            """
            INSERT INTO exploration_anchors(node_id, asset_id)
            SELECT id, %s FROM exploration_nodes WHERE exploration_id = ANY(%s)
                AND kind = 'intent'
            """,
            (asset, [task["exploration_id"], source_exp, indirect_exp]),
        )
        conn.execute(
            "UPDATE assets SET task_ids = ARRAY[%s]::bigint[] WHERE id = %s",
            (source, asset),
        )
        conn.execute(
            """
            UPDATE task_asset_links SET source = 'manual', source_summary = 'Source inventory',
                source_node_id = %s WHERE task_id = %s AND asset_id = %s
            """,
            (inherited_id, source, asset),
        )

    response = client.get(path)
    assert response.status_code == 200, response.text
    assert response.json() == {"assets": [
        {
            "intent_id": local_id, "asset_id": asset, "type": "service", "label": "192.0.2.20:443",
            "source": "anchor", "source_summary": "intent anchored this asset on the blackboard",
            "source_task_id": int(task["id"]), "inherited": False,
        },
        {
            "intent_id": inherited_id, "asset_id": asset, "type": "service", "label": "192.0.2.20:443",
            "source": "manual", "source_summary": "Source inventory", "source_node_id": inherited_id,
            "source_task_id": source, "inherited": True,
        },
    ]}
    assert client.get("/api/tasks/9223372036854775807/intent-assets").status_code == 404
