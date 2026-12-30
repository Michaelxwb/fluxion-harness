"""压测前核对实际集群：按目标 profile 核验副本、进程和采样代次（design §4.1）。"""

from __future__ import annotations

import subprocess
from dataclasses import replace
from typing import Any

import pytest

from scripts import check_agent_capacity_deployment as preflight

TARGET = preflight.load_profile(preflight.DEFAULT_PROFILE.with_name("agent-loop-intranet.yml")).resources
assert TARGET


def _documents() -> list[dict[str, Any]]:
    documents: list[dict[str, Any]] = []
    for unit, replicas in {**TARGET.replica_counts, "nginx": TARGET.nginx_replicas}.items():
        name = f"muad-{unit}"
        documents.append({
            "kind": "Deployment", "metadata": {"name": name, "generation": 2},
            "spec": {"replicas": replicas},
            "status": {"observedGeneration": 2, "updatedReplicas": replicas,
                       "availableReplicas": replicas, "readyReplicas": replicas, "replicas": replicas},
        })
        if unit in TARGET.slots_per_process:
            documents.append({"kind": "HorizontalPodAutoscaler", "spec": {
                "scaleTargetRef": {"name": name}, "minReplicas": replicas, "maxReplicas": replicas}})
        for index in range(replicas):
            documents.append({
                "kind": "Pod", "metadata": {"name": f"{name}-{index}", "labels": {"app": name}},
                "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
            })
    return documents


def test_live_topology_allows_multiple_gateway_connector_and_runtime_pods() -> None:
    documents = _documents()
    assert preflight.check_live_topology(documents, TARGET) == []



@pytest.mark.parametrize("drift", (
    "desired", "actual", "extra_pod", "not_ready", "terminating", "missing", "hpa",
))
def test_live_topology_rejects_console_drift(drift: str) -> None:
    documents = _documents()
    name = "muad-console-platform"
    deployment = next(d for d in documents if d["kind"] == "Deployment" and d["metadata"]["name"] == name)
    pod = next(d for d in documents if d["kind"] == "Pod" and d["metadata"]["labels"]["app"] == name)
    if drift == "desired":
        deployment["spec"]["replicas"] = 1
    elif drift == "actual":
        deployment["status"]["replicas"] = 1
    elif drift == "extra_pod":
        documents.append({**pod, "metadata": {"name": f"{name}-extra", "labels": {"app": name}}})
    elif drift == "not_ready":
        pod["status"]["conditions"][0]["status"] = "False"
    elif drift == "terminating":
        pod["metadata"]["deletionTimestamp"] = "2026-10-21T11:00:00Z"
    elif drift == "missing":
        documents.remove(deployment)
    else:
        documents.append({
            "kind": "HorizontalPodAutoscaler", "metadata": {"name": "arbitrary-name"},
            "spec": {"scaleTargetRef": {"name": name}},
        })
    violations = preflight.check_live_topology(documents, TARGET)
    assert violations and all(v.check == "live-topology" for v in violations)
    assert all("console-platform" in v.message for v in violations)


@pytest.mark.parametrize("unit", ("im-gateway", "nginx", "agent-runtime", "agent-worker"))
def test_live_replica_check_rejects_unfinished_rollout(unit: str) -> None:
    documents = _documents()
    name = f"muad-{unit}"
    deployment = next(d for d in documents if d["kind"] == "Deployment" and d["metadata"]["name"] == name)
    deployment["status"]["readyReplicas"] = int(deployment["spec"]["replicas"]) - 1
    violations = preflight.check_live_topology(documents, TARGET)
    assert [v.check for v in violations] == ["live-topology"]
    assert unit in violations[0].message


@pytest.mark.parametrize("payload", ("not-json", "{}", '{"items":1}', '{"items":[null]}'))
def test_live_reader_rejects_malformed_cluster_output(
    monkeypatch: pytest.MonkeyPatch, payload: str,
) -> None:
    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv == ["kubectl", "--namespace", "muad-cap", "get", preflight.LIVE_KINDS, "-o", "json"]
        return subprocess.CompletedProcess(argv, 0, stdout=payload)

    monkeypatch.setattr(preflight.subprocess, "run", run)
    with pytest.raises(preflight.PreflightError, match="实时拓扑"):
        preflight._read_live_resources("muad-cap")


def test_live_reader_reports_kubectl_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(_argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired("kubectl", 30)

    monkeypatch.setattr(preflight.subprocess, "run", run)
    with pytest.raises(preflight.PreflightError, match="不能给出压测拓扑通过结论"):
        preflight._read_live_resources("muad-cap")

@pytest.mark.parametrize("drift", ["generation", "updated", "hpa", "worker", "missing_hpa"])
def test_partial_rollout_or_wrong_hpa_is_rejected(drift: str) -> None:
    documents = _documents()
    deployment = next(d for d in documents if d.get("metadata", {}).get("name") == "muad-agent-worker")
    hpa = next(d for d in documents if d["kind"] == "HorizontalPodAutoscaler")
    if drift == "generation":
        deployment["metadata"]["generation"] += 1
    elif drift == "updated":
        deployment["status"]["updatedReplicas"] -= 1
    elif drift == "hpa":
        hpa["spec"]["minReplicas"] -= 1
    elif drift == "worker":
        documents.remove(deployment)
    else:
        documents.remove(hpa)
    assert preflight.check_live_topology(documents, TARGET)


def test_process_and_container_identity_survive_only_a_stable_window() -> None:
    member = preflight.Member("uid", "container", 0, ((7, 10), (8, 15)), "config")
    assert preflight.window_identity({"pod": member}, {"pod": member})
    for changed in (replace(member, uid="replacement"), replace(member, restarts=1),
                    replace(member, processes=((7, 10),)), replace(member, config="changed"),
                    replace(member, processes=((7, 10), (8, 21)))):
        with pytest.raises(preflight.PreflightError, match="漂移"):
            preflight.window_identity({"pod": member}, {"pod": changed})
    with pytest.raises(preflight.PreflightError, match="进程"):
        preflight.check_processes("console-platform", ((7, 10), (8, 15)), [7], TARGET)


@pytest.mark.parametrize("helm", [True, False])
def test_console_multiprocess_metrics_use_a_writable_pod_volume(helm: bool) -> None:
    from tests.architecture.test_capacity_webchat_runtime_worker_deploy import _helm_pod_spec

    _, documents = preflight.render_manifests(preflight.DEFAULT_BASE)
    console, = preflight.build_units(documents, ("console-platform",))
    if helm:
        pod = _helm_pod_spec("muad-console-platform", ("console.workers=2",))
        console = replace(console, pod_spec=pod, container=pod["containers"][0])
    directory = console.env_value("PROMETHEUS_MULTIPROC_DIR")
    mount, = [m for m in console.container["volumeMounts"] if m["mountPath"] == directory]
    assert not mount.get("readOnly")
    assert any(v["name"] == mount["name"] and "emptyDir" in v for v in console.pod_spec["volumes"])
    assert not preflight.check_mounts((console,), documents)
    mount["readOnly"] = True
    assert any("PROMETHEUS_MULTIPROC_DIR" in v.message for v in preflight.check_mounts((console,), documents))
