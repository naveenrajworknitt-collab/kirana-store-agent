"""Exercise the fail-closed Cloud Build service preflight without GCP access."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def existing_service():
    return {
        "metadata": {"annotations": {"run.googleapis.com/maxScale": "1"}},
        "spec": {
            "traffic": [{"latestRevision": True, "percent": 100}],
            "template": {
                "metadata": {"annotations": {"run.googleapis.com/cpu-throttling": "true"}},
                "spec": {
                    "serviceAccountName": "kirana-runtime@demo-kirana.iam.gserviceaccount.com",
                    "containerConcurrency": 1,
                    "timeoutSeconds": 60,
                    "containers": [{
                        "ports": [{"containerPort": 8080}],
                        "resources": {"limits": {"cpu": "1000m", "memory": "768Mi"}},
                        "env": [
                            {"name": "KIRANA_BACKEND", "value": "firestore"},
                            {"name": "GOOGLE_CLOUD_PROJECT", "value": "demo-kirana"},
                            {"name": "KIRANA_PHOTO_BUCKET", "value": "demo-kirana-photos"},
                            {"name": "KIRANA_NLU_PROVIDER", "value": "fallback"},
                            {"name": "KIRANA_OWNER_TOKEN", "valueFrom": {
                                "secretKeyRef": {"name": "kirana-owner-token", "key": "1"},
                            }},
                        ],
                    }],
                },
            },
        },
    }


def preflight(service, commit="a" * 40):
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts/verify_cloud_run.py"), "demo-kirana", commit],
        input=json.dumps(service), text=True, capture_output=True, check=False,
    )


def test_approved_existing_service_passes_preflight():
    service = existing_service()
    assert preflight(service).returncode == 0
    env = service["spec"]["template"]["spec"]["containers"][0]["env"]
    next(setting for setting in env if setting["name"] == "KIRANA_NLU_PROVIDER")["value"] = "gemini"
    env.extend([
        {"name": "GEMINI_MODEL", "value": "gemini-3.1-flash-lite"},
        {"name": "KIRANA_GEMINI_DAILY_LIMIT", "value": "25"},
        {"name": "GEMINI_API_KEY", "valueFrom": {"secretKeyRef": {"name": "kirana-gemini-key", "key": "2"}}},
    ])
    assert preflight(service).returncode == 0


def test_preflight_rejects_cost_and_security_drift_without_echoing_values():
    service = existing_service()
    service["metadata"]["annotations"]["run.googleapis.com/maxScale"] = "2"
    service["metadata"]["annotations"]["run.googleapis.com/minScale"] = "1"
    service["spec"]["traffic"] = [{"revisionName": "kirana-previous", "percent": 100}]
    template = service["spec"]["template"]
    template["metadata"]["annotations"]["run.googleapis.com/cpu-throttling"] = "false"
    container = template["spec"]["containers"][0]
    container["resources"]["limits"]["memory"] = "1Gi"
    container["command"] = ["invalid-startup"]
    container["env"][-1] = {"name": "KIRANA_OWNER_TOKEN", "value": "example-secret-must-stay-private"}
    container["env"].append({"name": "GOOGLE_APPLICATION_CREDENTIALS", "value": "/private/key.json"})

    result = preflight(service)
    assert result.returncode == 1
    for name in ("768 MiB", "maximum instances", "minimum instances", "request-based",
                 "container command", "numbered", "GOOGLE_APPLICATION_CREDENTIALS", "100%"):
        assert name in result.stderr
    assert "example-secret-must-stay-private" not in result.stdout + result.stderr
    assert "/private/key.json" not in result.stdout + result.stderr


def test_preflight_rejects_a_build_with_no_commit():
    assert preflight(existing_service(), commit="").returncode == 2
