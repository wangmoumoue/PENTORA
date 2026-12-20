"""资产清单的业务入口。单条登记可复用调用方事务。"""

from contextlib import nullcontext

from psycopg import errors
from pydantic import ValidationError, validate_call

from ..common import PositiveID
from .attribution import resolve_asset_company
from .dsl import compile_asset_dsl
from .models import AssetAttach, AssetBatch, AssetDelete, AssetRecord, AssetType, AssetWrite, public_label
from .scope import MANUAL_TASK_SCOPE_REASON, add_manual_task_scope, registrable_domain
from ...tasks.access import require_task
from .store import AssetNotFound, AssetStore


class AssetInUse(Exception):
    """资产仍有引用，禁止物理删除。"""


class InvalidAssetRequest(ValueError):
    """请求无法转换为有效的资产操作。"""


# 仅隔离能够确认由单条数据引起的错误；连接和事务错误必须向外传播。
ITEM_ERRORS = (errors.ForeignKeyViolation, errors.CheckViolation, errors.InvalidTextRepresentation,
               errors.UntranslatableCharacter, errors.NumericValueOutOfRange, errors.StringDataRightTruncation)


def _write_key(pair):
    # 按实际冲突键稳定排序，同一资产的多次修改保留输入顺序。
    _, a = pair
    if a.type == "service":
        if a.url:
            return (a.type, "http", a.url)
        return (a.type, "other", a.domain or "", a.ip or "", a.port, a.service_name)
    if a.type == "endpoint":
        return (a.type, a.url, a.method)
    if a.type == "app":
        return (a.type, bool(a.bundle_id), a.bundle_id or a.app_name)
    if a.type == "subdomain":
        return (a.type, a.domain, a.record_type or "")
    return (a.type, a.ip if a.type == "ip" else a.domain)


class AssetService:
    def __init__(self, db):
        self.db = db

    @validate_call
    def register(self, body: AssetBatch):
        """批量登记，单条输入错误只回滚该条及其派生记录。"""
        items, invalid = [], []
        for index, item in enumerate(body.assets):
            try:
                items.append((index, AssetWrite.model_validate(item)))
            except ValidationError:
                invalid.append({"index": index, "error": "invalid asset"})
        items.sort(key=_write_key)
        # 派生资产仍可能与其他事务交错。仅对数据库已确认回滚的死锁重试一次。
        for attempt in range(2):
            results, failures = [], invalid.copy()
            try:
                with self.db.connect() as conn, conn.transaction():
                    if body.task_id is not None:
                        require_task(conn, body.task_id, writable=True, missing=AssetNotFound)
                    for index, asset in items:
                        try:
                            with conn.transaction():
                                row = AssetStore.ingest(conn, asset, task_id=body.task_id)
                            results.append({"index": index, "id": row["id"], "type": row["type"]})
                        except ITEM_ERRORS:
                            failures.append({"index": index, "error": "invalid asset or reference"})
                break
            except errors.DeadlockDetected:
                if attempt:
                    raise
        results.sort(key=lambda entry: entry["index"])
        failures.sort(key=lambda entry: entry["index"])
        return {"results": results or None, "errors": failures or None}

    @validate_call
    def ingest(self, asset: AssetWrite, *, task_id: PositiveID | None = None,
               task_company_id: PositiveID | None = None, conn=None):
        """单条内部登记，返回主资产行，失败时回滚整个操作。"""
        try:
            with self.db.connect() if conn is None else nullcontext(conn) as conn:
                return AssetStore.ingest(conn, asset, task_id=task_id, task_company_id=task_company_id)
        except ITEM_ERRORS:
            raise InvalidAssetRequest("invalid asset or reference") from None

    @validate_call
    def list(self, *, asset_type: AssetType | None = None, company_id: PositiveID | None = None,
             task_id: PositiveID | None = None, offset: int = 0, limit: int = 50, dsl: str = ""):
        ids = {task_id} if task_id is not None else set()
        try:
            predicate = compile_asset_dsl(dsl, task_ids=ids) if dsl.strip() else None
        except ValueError:
            raise InvalidAssetRequest("invalid asset query") from None
        if not predicate and asset_type is None and company_id is None and task_id is None:
            asset_type = "root_domain"
        with self.db.connect() as conn:
            # 任务有效性、总数、分页明细使用同一个只读快照。
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            for referenced in sorted(ids):
                require_task(conn, referenced, missing=AssetNotFound)
            total, rows = AssetStore.search(
                conn, asset_type=asset_type, company_id=company_id, task_id=task_id,
                offset=max(offset, 0), limit=min(limit, 200) if limit > 0 else 50, predicate=predicate,
            )
        assets = [{**AssetRecord.from_row(row), "last_seen": row["last_seen_text"]} for row in rows]
        return {"count": len(assets), "total": total, "assets": assets}

    @validate_call
    def counts(self, task_id: PositiveID | None = None):
        with self.db.connect() as conn:
            if task_id is not None:
                require_task(conn, task_id, missing=AssetNotFound)
            return AssetStore.counts(conn, task_id)

    @validate_call
    def intent_assets(self, task_id: PositiveID):
        with self.db.connect() as conn:
            require_task(conn, task_id, missing=AssetNotFound)
            rows = AssetStore.intent_assets(conn, task_id)
        for row in rows:
            row["label"] = public_label(row["label"])
            row["source_summary"] = public_label(row["source_summary"])
        return {"assets": rows}

    @validate_call
    def attach(self, task_id: PositiveID, body: AssetAttach):
        """关联已有资产，或按范围登记资产并记录未批准的候选规则。"""
        with self.db.connect() as conn:
            require_task(conn, task_id, writable=True, missing=AssetNotFound)
            if body.scope is not None:
                try:
                    entries = body.scope_entries()
                    # 清单导入保留具体主机，不把它提升为根域候选。
                    for index, (_, rule) in enumerate(entries):
                        if rule["kind"] == "root_domain":
                            domain = rule["domain"]
                            if registrable_domain(domain) != domain:
                                entries[index] = (AssetWrite(type="subdomain", domain=domain),
                                                  {"kind": "subdomain", "domain": domain})
                except ValueError:
                    raise InvalidAssetRequest("invalid asset scope") from None
                linked = existing = added = reused = 0
                entries.sort(key=lambda pair: (pair[1]["kind"], str(pair[1])))
                for asset, rule in entries:
                    if asset is not None:
                        owner, source = resolve_asset_company(conn, asset)
                        row = AssetStore.upsert(conn, asset, company_id=owner, company_source=source)
                        if task_id in row["task_ids"]:
                            existing += 1
                        else:
                            linked += 1
                        AssetStore.link_task(conn, task_id, row["id"], source="manual",
                                             summary=MANUAL_TASK_SCOPE_REASON)
                    if add_manual_task_scope(conn, task_id, **rule):
                        added += 1
                    else:
                        reused += 1
                return {
                    "requested": len(entries), "assets_linked": linked, "assets_existing": existing,
                    "scopes_added": added, "scopes_existing": reused,
                }
            ids = sorted(set(body.asset_ids))
            rows = AssetStore.lock_assets(conn, ids)
            if len(rows) != len(ids):
                raise AssetNotFound("asset not found")
            existing = sum(task_id in row["task_ids"] for row in rows)
            for asset_id in ids:
                AssetStore.link_task(conn, task_id, asset_id, source="manual", summary=body.source_summary)
            return {"requested": len(ids), "existing": existing, "attached": len(ids) - existing}

    @validate_call
    def detach(self, task_id: PositiveID, asset_id: PositiveID):
        with self.db.connect() as conn:
            require_task(conn, task_id, writable=True, missing=AssetNotFound)
            if not AssetStore.unlink_task(conn, task_id, asset_id):
                raise AssetNotFound("asset not linked")
            return {"detached": asset_id}

    # 两种全局删除都只处理已锁定的资产，任一引用阻止整个批次。
    @staticmethod
    def _delete_locked(conn, ids):
        if AssetStore.has_references(conn, ids):
            raise AssetInUse("asset has task or historical references")
        return AssetStore.delete_assets(conn, ids)

    @validate_call
    def delete(self, body: AssetDelete):
        if not body.ids:
            raise InvalidAssetRequest("ids required")
        with self.db.connect() as conn:
            rows = AssetStore.lock_assets(conn, body.ids)
            return {"deleted": self._delete_locked(conn, [row["id"] for row in rows])}

    @validate_call
    def delete_company(self, company_id: PositiveID, *, delete_assets: bool = False):
        with self.db.connect() as conn:
            AssetStore.lock_company(conn, company_id)
            if AssetStore.company_in_use(conn, company_id):
                raise AssetInUse("company has task references")
            deleted = 0
            if delete_assets:
                rows = AssetStore.company_assets(conn, company_id)
                if any(row["company_source"] != "explicit" for row in rows):
                    raise AssetInUse("inferred ownership cannot authorize deletion")
                deleted = self._delete_locked(conn, [row["id"] for row in rows])
            AssetStore.delete_company(conn, company_id)
            return {"assets_deleted": deleted}
