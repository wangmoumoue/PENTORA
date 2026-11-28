"""Referential integrity across the asset graph, exploration graph and tasks."""

GRAPH_INTEGRITY_SCHEMA = (
    """
    UPDATE task_asset_links l SET source_node_id = NULL
    FROM exploration_nodes n JOIN explorations e ON e.id = n.exploration_id
    WHERE l.source_node_id = n.id AND l.task_id <> e.task_id
    """,
    """
    UPDATE assets a SET task_ids = ARRAY(
        SELECT item.task_id FROM unnest(a.task_ids) WITH ORDINALITY AS item(task_id, position)
        JOIN tasks t ON t.id = item.task_id ORDER BY item.position
    )
    WHERE EXISTS (
        SELECT 1 FROM unnest(a.task_ids) AS item(task_id)
        WHERE NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id = item.task_id)
    )
    """,
    """
    UPDATE assets a SET task_ids = a.task_ids || missing.task_ids
    FROM (
        SELECT l.asset_id, array_agg(l.task_id ORDER BY l.task_id) AS task_ids
        FROM task_asset_links l JOIN assets a ON a.id = l.asset_id
        WHERE NOT (l.task_id = ANY(a.task_ids))
        GROUP BY l.asset_id
    ) missing
    WHERE a.id = missing.asset_id
    """,
    """
    CREATE FUNCTION validate_task_asset_source_node() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.source_node_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM exploration_nodes n
            JOIN explorations e ON e.id = n.exploration_id
            WHERE n.id = NEW.source_node_id AND e.task_id = NEW.task_id
        ) THEN
            RAISE EXCEPTION 'source node must belong to the task linked to the asset'
                USING ERRCODE = 'foreign_key_violation',
                      CONSTRAINT = 'task_asset_source_node_same_task';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    """
    CREATE TRIGGER task_asset_source_node_same_task
    BEFORE INSERT OR UPDATE OF task_id, source_node_id ON task_asset_links
    FOR EACH ROW EXECUTE FUNCTION validate_task_asset_source_node()
    """,
    """
    CREATE FUNCTION prevent_graph_reparenting() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'the parent of an exploration or node cannot be changed'
            USING ERRCODE = 'foreign_key_violation';
    END;
    $$
    """,
    """
    CREATE TRIGGER exploration_task_immutable
    BEFORE UPDATE OF task_id ON explorations FOR EACH ROW
    WHEN (OLD.task_id IS DISTINCT FROM NEW.task_id)
    EXECUTE FUNCTION prevent_graph_reparenting()
    """,
    """
    CREATE TRIGGER exploration_node_parent_immutable
    BEFORE UPDATE OF exploration_id ON exploration_nodes FOR EACH ROW
    WHEN (OLD.exploration_id IS DISTINCT FROM NEW.exploration_id)
    EXECUTE FUNCTION prevent_graph_reparenting()
    """,
    """
    CREATE FUNCTION validate_asset_task_ids() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE task_ref BIGINT;
    BEGIN
        FOR task_ref IN SELECT DISTINCT id FROM unnest(NEW.task_ids) AS ids(id) ORDER BY id
        LOOP
            PERFORM 1 FROM tasks WHERE id = task_ref FOR KEY SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'asset task_ids refers to a missing task: %', task_ref
                    USING ERRCODE = 'foreign_key_violation',
                          CONSTRAINT = 'asset_task_ids_existing_tasks';
            END IF;
        END LOOP;
        RETURN NEW;
    END;
    $$
    """,
    """
    CREATE TRIGGER asset_task_ids_existing_tasks
    BEFORE INSERT OR UPDATE OF task_ids ON assets
    FOR EACH ROW EXECUTE FUNCTION validate_asset_task_ids()
    """,
    """
    CREATE FUNCTION remove_deleted_task_from_assets() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        UPDATE assets SET task_ids = array_remove(task_ids, OLD.id)
        WHERE task_ids @> ARRAY[OLD.id];
        RETURN OLD;
    END;
    $$
    """,
    """
    CREATE TRIGGER tasks_remove_asset_references
    BEFORE DELETE ON tasks
    FOR EACH ROW EXECUTE FUNCTION remove_deleted_task_from_assets()
    """,
)
