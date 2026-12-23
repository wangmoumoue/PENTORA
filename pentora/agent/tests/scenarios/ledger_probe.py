"""临时离线核验。只操作私有测试实例，无模型、无网络。"""
import asyncio
import json
import os

import pytest
import psycopg
from datetime import datetime, timezone
from fastapi.testclient import TestClient
from pydantic import ValidationError
from pentora.agent.core.document_views import DocumentTools, Directory, View, Listing
from pentora.agent.goals import DocumentCase
from pentora.agent.planner.models import DocumentItem, DocumentCatalog, Choice
from pentora.server.app import create_app
from pentora.server.engine import document_planner_factory
from pentora.tasks.lifecycle import ExecutionError
from pentora.config import Settings

def _isolated():
    dsn = os.environ.get("PENTORA_TEST_PG_DSN")
    if not dsn:
        return False
    host = psycopg.conninfo.conninfo_to_dict(dsn).get('host', '')
    return host.startswith("/tmp/pentora-ledger.") and "," not in host and not any(
        k in psycopg.conninfo.conninfo_to_dict(dsn) for k in ("hostaddr", "service"))


@pytest.mark.skipif(not _isolated(), reason="仅限显式提供的临时 Unix 套接字测试库")
def test_ledger_preflight(database_dsn, tmp_path):
    base = tmp_path
    dsn = database_dsn
    trace = []

    def record(stage, **data):
        trace.append(dict(step=len(trace) + 1, utc=datetime.now(timezone.utc).isoformat(), stage=stage, **data))

    def save(name, data):
        (base / name).write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
    data=dict(
        source="synthetic-local-only", authorized=["A01","A02","A03"],
        assets=[dict(id=a, label=a.lower()+".example.org") for a in ("A01","A02","A03","A99")],
        services=[dict(id="S"+i,asset="A"+i,revision=r) for i,r in (("01","R1"),("02","R2"),("03","R3"),("99","R9"))],
        applications=[dict(id="P"+i,asset="A"+i,service="S"+i,revision=r) for i,r in (("01","R1"),("02","R4"),("03","R3"),("99","R7"))],
        evidence=[dict(id="E"+i,asset="A"+i,app="P"+i,revision=r) for i,r in (("01","R1"),("02","R2"),("03","R1"),("99","R8"))],
        rules=["仅按 authorized 筛选。每项须恰有一条服务、应用和合成登记凭单，且引用对应。",
               "服务登记版次为本夹具的比对基准。应用或凭单任一不符，每资产至多产生一个待人工复核的数据质量候选。",
               "凭单只是合成台账行，不表示网络流量或真实证据。"])
    save('fixture.json', data)
    tables = ('assets', 'services', 'applications', 'evidence')
    allowed = set(data['authorized'])
    filtered = {t: [r for r in data[t] if (r['id'] if t == 'assets' else r['asset']) in allowed] for t in tables}

    def compare(d):
        results = []
        assert {a['id'] for a in d['assets']} == allowed
        for row in d["assets"]:
            a = row['id']
            s, p, e = [next((x for x in d[t] if x['asset'] == a)) for t in tables[1:]]
            assert all((sum((x['asset'] == a for x in d[t])) == 1 for t in tables[1:]))
            assert p['service'] == s['id'] and e['app'] == p['id']
            results.append([a, s['id'], p['id'], e['id'], [r['id'] for r in (p, e) if r['revision'] != s['revision']]])
        return results
    expected = [['A01', 'S01', 'P01', 'E01', []], ['A02', 'S02', 'P02', 'E02', ['P02']], ['A03', 'S03', 'P03', 'E03', ['E03']]]
    assert compare(filtered) == expected
    record('oracle', expected_only=expected, excluded=['A99'], candidate_count_expected=2)
    goal_texts = ['核对授权清单与服务登记', '核对应用信息与合成凭单', '汇总台账差异']
    items = tuple((DocumentItem(name, txt, cat) for name, txt, cat in zip(('REGISTER', 'RECORDS', 'REVIEW'), goal_texts, ('核对', '核对', '汇总'))))
    with pytest.raises(ValueError, match="invalid document catalog") as err:
        DocumentCatalog(items=items, version='document-v2')
    record('catalog_probe', error=str(err.value))
    with pytest.raises(ValidationError) as invalid:
        Choice(key='REGISTER', ordinal=1, requires=[])
    assert invalid.value.errors()[0]['type'] == 'literal_error'
    record('choice_probe', error=invalid.value.errors()[0]['type'])

    async def inspect_rows():
        readback = {}
        ids = set()
        for n,t in enumerate(tables,1):
            name = 'local_' + t
            table = Directory((View(name, 'list'),))
            rows = tuple((json.dumps(r, ensure_ascii=False) for r in filtered[t]))
            tools = DocumentTools(n, table, ('list',), rows)
            with pytest.raises(PermissionError):
                await tools.read(n + 100, Listing(view=name, reverse=False), ())
            obs = await tools.read(n, Listing(view=name, reverse=False), ())
            assert obs.status == 'ok' and (not obs.more) and (obs.call_id not in ids)
            ids.add(obs.call_id)
            readback[t] = [json.loads(v) for v in obs.values]
            record("direct_contract_probe",table=t,caller="offline_test",model_selected=False,
                   wrong_work_rejected=True,call_id=obs.call_id,rows=len(obs.values))
        assert readback == filtered and compare(readback) == expected
        record('readback', all_rows_equal=True, reference_check=True, model_output=False)

    asyncio.run(inspect_rows())
    scopes = tuple((('合成台账' + a['id'], 'subdomain', a['label']) for a in filtered['assets']))
    case = DocumentCase('；'.join(goal_texts), '\n'.join([s[0] for s in scopes] + ['禁止修改原件']), scopes, (('deny', '禁止修改原件'),))
    calls = []

    def unavailable(*args,**kwargs):
        calls.append(1)
        raise AssertionError("provider must not be reached by negative control")

    # 独立负对照。原目录不含新场景，保留新任务真实授权字段。禁止发送到模型。
    build=document_planner_factory(case,DocumentCatalog(version="document-v2"),
        goals_source="openai",planner_source="openai",worker_source="openai",
        goals_provider=unavailable,planner_provider=unavailable,worker_provider=unavailable)

    def observed(**runtime):
        record('server_build', run_id=runtime['run_id'], task_id=runtime['task_id'])
        try:
            return build(**runtime)
        except ValueError as ex:
            tb = ex.__traceback__
            while tb.tb_next:
                tb = tb.tb_next
            record('assembly_denied', source=tb.tb_frame.f_code.co_filename.split('PENTORA/')[-1], line=tb.tb_lineno, error=str(ex))
            assert str(ex) == 'invalid document configuration'
            raise
    app = create_app(Settings(database_dsn=dsn, port=8787, log_level='INFO', log_format='text'), goals_factory=observed)
    with TestClient(app,base_url="http://localhost") as client:
        s = app.state
        created=client.post("/api/tasks",json=dict(goal=case.goal,description=case.description,
            scope=[dict(kind=k,value=v) for _,k,v in scopes], constraints=[dict(kind=k,text=v) for k,v in case.constraints]))
        created.raise_for_status()
        tid = created.json()['id']
        before = s.tasks.detail(tid)
        assert {row['domain'] for row in before['scope']} == {r['label'] for r in filtered['assets']}
        record('negative_control_created', task_id=tid, status=before['status'], authorized_count=len(before['scope']))
        with pytest.raises(ExecutionError, match="start failed") as failed:
            s.tasks.control(tid, 'start')
        record('control_error', detail=str(failed.value))
        after = s.tasks.detail(tid)
        nodes = s.exploration.list_nodes(tid)
        assert before['scope'] == after['scope'] and after['status'] == 'failed'
        assert not calls and any((r['stage'] == 'assembly_denied' for r in trace))
        assert not s.engine.active_runtime and (not s.tasks.manager.active_runtime)
        assert len(nodes) == 1 and nodes[0]['state'] == 'origin'
        assert not s.exploration.list_edges(tid) and (not s.assets.counts(tid)) and (not s.findings.list(tid))
        record("negative_control_final",run_id=after["run_id"],task_id=tid,status=after["status"],reason=after["end_reason"],
               scope_unchanged=True,origin_nodes=1,result_facts=0,edges=0,assets=0,findings=0,
               engine_active=False,task_runtime_active=False,provider_constructions=len(calls),model_requests=0)
    record('closed', application_closed=True)
    save('trace.json', dict(mode='offline_contract_and_negative_control', model_trace=[], model_usage=None, events=trace))
    print('临时夹具与探针轨迹', base)
