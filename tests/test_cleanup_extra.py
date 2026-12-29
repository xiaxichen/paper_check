"""Independent regression cases for shared revision data, retry and storage rollback."""
import json
from pathlib import Path
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_archive_integration import api, docs, REPORT, SHARED, SHEET, word, contents, wire
from test_trash_contract import move, apply, reviews, project_body, listed, history, chosen, PURGE, RESTORE, start
import test_comparison_contract as groups
from test_comparison_recovery import wait_until
from server.material_batches import reference_sources
from server import workspace_archive
from server.store import Store


def test_shared_group_purge_removes_only_unreferenced_attachments(api,docs):
    api.bind()
    first,second = groups.MAIN[:2]
    data={first:groups.report(118,"A"),second:groups.report(108,"B"),SHARED:docs[SHARED],
          SHEET:docs[SHEET],"同内容说明.docx":docs[SHARED],"乙专属.docx":word("附录",["专属乙。"])}
    post=groups.request(api.upload(data),[first,second],[first,second])
    post["plans"][0]["references"]=[SHARED,SHEET]
    post["plans"][1]["references"]=["同内容说明.docx","乙专属.docx"]
    jobs=api.send(wire.SUBMIT,post,status=201)
    (a,b),result=groups.finish(api,jobs,archive="saved")
    refs_a={name:path for path,name in reference_sources(api.store,a)}
    refs_b={name:path for path,name in reference_sources(api.store,b)}
    assert refs_a[SHARED]==refs_b["同内容说明.docx"]
    saved=(contents(api.materials),contents(api.results))
    wait_until(lambda: not groups.group(api,a["comparisonId"])["archive"]["status"]=="pending")
    x,=move(api,reviews(a))
    y,=move(api,reviews(b))
    apply(api,PURGE,x)
    assert not refs_a[SHEET].exists() and all(p.is_file() for p in refs_b.values())
    api.restart()
    apply(api,RESTORE,y)
    assert len(list(reference_sources(api.store,b)))==2
    assert api.result(b)["status"]=="completed"
    newer,=move(api,reviews(b))
    apply(api,PURGE,newer)
    assert not refs_a[SHARED].parent.exists()
    assert (contents(api.materials),contents(api.results))==saved


def test_purged_request_can_never_recreate_old_review(api,docs):
    source=api.root/"合成.docx"
    source.write_bytes(docs[REPORT])
    record=start(api,source,"record-a")
    entry,=move(api,reviews(record))
    apply(api,PURGE,entry)
    api.restart()
    api.reject("/api/reviews",dict(projectId="alpha",requestId="record-a",modelConfigId="rules-only",
                                    file=str(source)),codes=(409,))
    assert history(api)==[]
    assert start(api,source,"record-b")["taskId"]!=record["taskId"]


def test_mixed_purge_is_rolled_back_on_last_catalog_write(api,docs,monkeypatch):
    from test_trash_contract import materials
    api.bind()
    source=api.root/"回退.docx"
    source.write_bytes(docs[REPORT])
    t=start(api,source,"rollback")
    x,=move(api,reviews(t))
    y,=move(api,materials(api.current(),"项目资料/"+source.name))
    z,=move(api,project_body(api,"beta"))
    trash_entries=listed(api)
    def fail(*args,**kwargs):
        raise OSError(28,"synthetic disk full")
    with monkeypatch.context() as m:
        m.setattr(workspace_archive,"change_trashed_materials",fail)
        api.reject(PURGE,dict(chosen(x,y,z),confirm=True),codes=(400,409,500,507))
    api.restart()
    assert listed(api)==trash_entries
    assert Path(t["snapshotPath"]).is_file()
    apply(api,RESTORE,x,y,z)
    assert api.result(t)["status"]=="completed"
    assert api.send("/api/projects/beta")["projectId"]=="beta"
    assert not api.store.retired_requests("alpha") and not api.store.retired_projects()
    assert not list(api.store.root.glob(".trash-purge-*"))



@pytest.mark.parametrize("scope",["project","member"])
def test_late_comparison_resume_does_not_recreate_private_files(api,docs,monkeypatch,scope):
    from server.comparisons import Comparisons
    from threading import Event
    from concurrent.futures import ThreadPoolExecutor
    a,b=groups.MAIN[:2]
    api.bind()
    items={a:groups.report(118,"A"),b:groups.report(108,"B")}
    with monkeypatch.context() as m:
        m.setattr(Comparisons,"after_review",lambda *_:None)
        job=api.send(wire.SUBMIT,groups.request(api.upload(items),[a,b],[a,b]),status=201)
        current=job["tasks"][0]
        api.start(current)
        wait_until(lambda: all(r["status"]=="completed" for r in api.store.load_tasks("alpha")))
        wait_until(lambda: len(api.send("/api/reviews/activity")["unread"])==2)
    original=Comparisons.start
    started,allowed=Event(),Event()
    def pause(service,record):
        started.set()
        assert allowed.wait(12)
        return original(service,record)
    monkeypatch.setattr(Comparisons,"start",pause)
    folder=api.store.resolve_project_dir("alpha")
    cid=current["comparisonId"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending=pool.submit(api.send,groups.route(cid)+"/resume",{"projectId":"alpha"},status=None)
        try:
            assert started.wait(10)
            gone,=move(api,project_body(api) if scope=="project" else reviews(current))
            apply(api,PURGE,gone,project="beta" if scope=="project" else "alpha")
        finally:
            allowed.set()
        assert pending.result(timeout=10)[0] in (400,404,409)
    assert not Comparisons(api.store).busy()
    assert not (folder/"results"/cid).exists()
    assert folder.exists()==(scope=="member")


@pytest.mark.parametrize("whole",[False,True])
def test_read_only_private_storage_refuses_to_retire_before_mutation(api,docs,whole):
    src=api.root/"合成报告.docx"
    src.write_bytes(docs[REPORT])
    task=start(api,src,"private")
    folder=Path(task["snapshotPath"]).parent
    choice="beta" if whole else "alpha"
    item,=move(api,project_body(api) if whole else reviews(task))
    original=folder.stat().st_mode
    folder.chmod(0o500)
    try:
        api.reject(PURGE,dict(chosen(item,project=choice),confirm=True),codes=(403,409))
        assert listed(api,choice)==[item]
        assert Path(task["snapshotPath"]).is_file()
        assert not list(api.store.root.glob(".trash-purge-*"))
    finally:
        folder.chmod(original)
    apply(api,PURGE,item,project=choice)
    assert not folder.exists() and src.is_file()


def test_recovered_group_link_returned_even_for_review_completed_without_peer(api):
    a,b=groups.MAIN[:2]
    data={a:groups.report(118,"one"),b:groups.report(108,"two")}
    post=groups.request(api.upload(data),[a,b],[a,b])
    first,second=api.send(wire.SUBMIT,post,status=201)["tasks"]
    x,=move(api,reviews(first))
    done=api.start(second)
    assert api.result(done)["comparisonUnavailable"] is True
    apply(api,RESTORE,x)
    api.start(first)
    cid=first["comparisonId"]
    wait_until(lambda:groups.group(api,cid)["status"]=="completed")
    api.restart()
    for section in ("header",None):
        response=api.result(done)
        visible=response if section is None else response[section]
        assert visible["comparisonId"]==cid and "comparisonUnavailable" not in visible


def test_single_upload_cannot_reinstate_material_after_its_removal(api,docs,monkeypatch):
    from threading import Event
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import quote
    from server.docxparse import DocxParseEngine
    from test_trash_contract import materials
    api.bind()
    name="资料.docx"
    view=api.commit(api.upload({name:docs[REPORT]}),name)
    hold=Event()
    resume=Event()
    original=DocxParseEngine.validate_snapshot
    def paused(self,*args,**kwargs):
        actual=original(self,*args,**kwargs)
        hold.set()
        assert resume.wait(12)
        return actual
    monkeypatch.setattr(DocxParseEngine,"validate_snapshot",paused)
    headers={"X-Papercheck-Project":"alpha","X-Papercheck-Request":"pending",
            "X-Papercheck-Name":quote(name),"X-Papercheck-Model":"rules-only"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        job=pool.submit(api.send,"/api/reviews/upload",docs[REPORT],headers=headers,status=None)
        try:
            assert hold.wait(8)
            row,=move(api,materials(view,"项目资料/"+name))
        finally:
            resume.set()
        assert job.result(timeout=8)[0]==409
    assert listed(api)==[row] and api.current()["files"]==[] and not history(api)


@pytest.mark.parametrize("kind",["report","comparison"])
def test_republish_reserves_data_until_both_files_committed(api,monkeypatch,kind):
    from threading import Event
    from concurrent.futures import ThreadPoolExecutor
    from server import exporter
    from server.comparisons import Comparisons
    from test_trash_contract import MOVE
    a,b=groups.MAIN[:2]
    api.bind()
    data={a:groups.report(118,"one"),b:groups.report(108,"two")}
    post=groups.request(api.upload(data),[a,b],[a,b])
    bundle=api.send(wire.SUBMIT,post,status=201)
    (first,second),result=groups.finish(api,bundle,archive="saved")
    wait_until(lambda: not Comparisons(api.store).busy())
    original=exporter._build_xlsx
    started,go=Event(),Event()
    def wait_write(d):
        started.set()
        assert go.wait(12)
        return original(d)
    monkeypatch.setattr(exporter,"_build_xlsx",wait_write)
    route=(groups.route(first["comparisonId"]) if kind=="comparison" else "/api/reviews/"+first["taskId"])+"/archive"
    rid=result["resultId"] if kind=="comparison" else first["resultId"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending=pool.submit(api.send,route,{"projectId":"alpha","resultId":rid})
        try:
            assert started.wait(10)
            api.reject(MOVE,project_body(api),codes=(409,))
            api.reject(MOVE,reviews(first),codes=(409,))
            assert not listed(api)
        finally:
            go.set()
        archive=pending.result(timeout=8)["archive"]
        assert (archive["results"] if kind=="report" else archive)["status"]=="saved"
    assert len(move(api,reviews(first)))==1
