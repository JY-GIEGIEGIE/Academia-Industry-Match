"""S-17 §3.7：管理员重试派生新 run_id，Worker 把 retry_of 保留在 pipeline_run.config。"""

import json
import re
from inspect import signature
from unittest import mock

import pytest

from backend import tasks
from backend.services.match_dispatch import submit_matching_job

# 在 mock 替换前快照原函数签名：用 bind 读参数，位置或关键字传参都能解出来。
_RUN_MATCH_SIG = signature(tasks._run_match)
_SET_STATUS_SIG = signature(tasks._set_status)


def _bound(call, sig):
    return sig.bind(*call.args, **call.kwargs).arguments


def _status_of(call):
    return _bound(call, _SET_STATUS_SIG)["status"]


def _config_of(call):
    return _bound(call, _SET_STATUS_SIG).get("config") or {}


def _config_json_in(params):
    return next(p for p in params if isinstance(p, str) and p.startswith("{"))


def test_step_config_includes_retry_of():
    cfg = tasks._step_config("demand", "dem_1", "v0.1.2", "disabled", "matching_b2", retry_of="run_orig")
    assert cfg["retry_of"] == "run_orig"


@pytest.mark.parametrize("value", [None, ""])
def test_step_config_omits_retry_of_when_absent(value):
    cfg = tasks._step_config("demand", "dem_1", "v0.1.2", "disabled", "matching_b2", retry_of=value)
    assert "retry_of" not in cfg


def test_set_status_merges_existing_config():
    with mock.patch.object(tasks, "_connect") as connect:
        conn = connect.return_value.__enter__.return_value
        tasks._set_status("run_new", "running", config={"retry_of": "run_orig"})

    cur = conn.cursor.return_value.__enter__.return_value
    sql = re.sub(r"\s+", " ", str(cur.execute.call_args.args[0]))
    params = cur.execute.call_args.args[1]
    assert "pipeline_run.config || EXCLUDED.config" in sql
    assert "running" in params
    assert json.loads(_config_json_in(params))["retry_of"] == "run_orig"


def _capture_statuses(
    retry_of=None,
    fail=False,
    reranker=False,
    p1_failed=False,
    object_type="demand",
):
    with mock.patch.object(tasks, "_set_status") as set_status:
        with mock.patch.object(tasks, "match_loader") as loader:
            # 目标已有向量 → 不进入在线抽取分支，专测 retry_of 透传。
            loader.load_matching_inputs.return_value = {
                "ach_vectors": {"obj_1": [0.0] * 1024},
                "demand_vectors": {"obj_1": [0.0] * 1024},
            }
            with mock.patch.object(
                tasks,
                "_compute_b2_matches",
                return_value=[],
                side_effect=RuntimeError("boom") if fail else None,
            ):
                with mock.patch.object(tasks, "_existing_match_ids", return_value=set()):
                    with mock.patch.object(tasks, "_p1_rerank", return_value=p1_failed):
                        with mock.patch.object(tasks, "reranker_enabled", return_value=reranker):
                            with mock.patch.object(tasks, "rerank_matches", return_value=([], "ok")):
                                with mock.patch.object(tasks, "_connect"):
                                    try:
                                        tasks._run_match(
                                            object_type,
                                            "obj_1",
                                            "run_new",
                                            "v0.1.2",
                                            retry_of=retry_of,
                                        )
                                    except RuntimeError:
                                        pass
    return set_status


@pytest.mark.parametrize("object_type", ["achievement", "demand"])
def test_run_match_keeps_retry_of_through_running_and_done(object_type):
    set_status = _capture_statuses(retry_of="run_orig", object_type=object_type)
    calls = [c for c in set_status.call_args_list if _status_of(c) != "failed"]
    assert {"running", "success"} <= {_status_of(c) for c in calls}
    assert {"matching_b2", "matching_p1", "done"} <= {_config_of(c)["step"] for c in calls}
    for call in calls:
        cfg = _config_of(call)
        assert cfg["retry_of"] == "run_orig"
        assert cfg["object_type"] == object_type
        assert cfg["object_id"] == "obj_1"
        assert cfg["version"] == "v0.1.2"


def test_run_match_without_retry_of_has_no_key():
    set_status = _capture_statuses()
    calls = [c for c in set_status.call_args_list if _status_of(c) != "failed"]
    assert calls, "expected status writes"
    for call in calls:
        cfg = _config_of(call)
        assert "retry_of" not in cfg
        assert cfg["object_type"] == "demand"
        assert cfg["object_id"] == "obj_1"
        assert cfg["version"] == "v0.1.2"
        assert cfg["step"] in {"queued", "matching_b2", "matching_p1", "done"}


def test_reranking_step_also_carries_retry_of():
    set_status = _capture_statuses(retry_of="run_orig", reranker=True)
    rerank = [c for c in set_status.call_args_list if _config_of(c).get("step") == "reranking"]
    assert rerank, "expected a reranking write"
    cfg = _config_of(rerank[0])
    assert cfg["retry_of"] == "run_orig"
    assert cfg["step"] == "reranking"
    assert cfg["object_type"] == "demand"


def test_partial_status_keeps_retry_of():
    set_status = _capture_statuses(retry_of="run_orig", p1_failed=True)
    partial = [c for c in set_status.call_args_list if _status_of(c) == "partial"]
    assert partial, "expected a partial write"
    cfg = _config_of(partial[0])
    assert cfg["retry_of"] == "run_orig"
    assert cfg["step"] == "done"
    assert cfg["object_type"] == "demand"


def test_failed_state_does_not_pass_a_config():
    """failed 不传 config；保留靠 SQL 的 JSONB 合并，而不是传一份空 dict。"""
    set_status = _capture_statuses(retry_of="run_orig", fail=True)
    failed = [c for c in set_status.call_args_list if _status_of(c) == "failed"]
    assert failed, "expected a failed status write"
    assert "config" not in failed[0].kwargs


def test_failed_status_without_config_writes_empty_json_object():
    """config=None 必须序列化成 '{}'；写成 'null' 会让 JSONB 合并把 config 变成数组。"""
    with mock.patch.object(tasks, "_connect") as connect:
        conn = connect.return_value.__enter__.return_value
        tasks._set_status("run_new", "failed")

    cur = conn.cursor.return_value.__enter__.return_value
    params = cur.execute.call_args.args[1]
    assert "failed" in params
    assert "{}" in params


@pytest.mark.parametrize(
    "task,task_kind",
    [
        (tasks.run_match_for_achievement, "achievement"),
        (tasks.run_match_for_demand, "demand"),
    ],
)
def test_task_wrapper_forwards_retry_of(task, task_kind):
    with mock.patch.object(tasks, "_run_match") as run:
        task.apply(args=["obj_1", "run_new", "v0.1.2"], kwargs={"retry_of": "run_orig"})

    bound = _bound(run.call_args, _RUN_MATCH_SIG)
    assert bound["object_type"] == task_kind
    assert bound["object_id"] == "obj_1"
    assert bound["run_id"] == "run_new"
    assert bound["version"] == "v0.1.2"
    assert bound["retry_of"] == "run_orig"


def _claimed_db(kind="demand"):
    db = mock.MagicMock()
    db.execute.return_value.mappings.return_value.first.return_value = {
        "object_type": kind,
        "object_id": "dem_test",
    }
    return db


@pytest.mark.parametrize(
    "kind,task_name",
    [
        ("demand", "run_match_for_demand"),
        ("achievement", "run_match_for_achievement"),
    ],
)
def test_submit_passes_retry_of_to_task_kwargs(kind, task_name):
    with mock.patch(f"backend.tasks.{task_name}.apply_async") as send:
        submit_matching_job(_claimed_db(kind), "run_new", retry_of="run_orig")

    assert send.call_args.kwargs.get("kwargs", {}).get("retry_of") == "run_orig"


@pytest.mark.parametrize("value", [None, ""])
def test_submit_without_retry_of_sends_no_kwargs(value):
    with mock.patch("backend.tasks.run_match_for_demand.apply_async") as send:
        submit_matching_job(_claimed_db(), "run_new", retry_of=value)

    kw = send.call_args.kwargs
    assert kw.get("kwargs") is None
    assert kw["args"] == ["dem_test", "run_new"]
    assert kw["task_id"] == "run_new"
