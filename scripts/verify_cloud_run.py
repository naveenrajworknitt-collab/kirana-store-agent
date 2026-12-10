"""Validate existing Cloud Run settings before a GitHub build can deploy."""

import json
import re
import sys
from typing import Any

_PINNED_VERSION = re.compile(r"[1-9][0-9]*")
_BUCKET_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]")


def deployment_errors(service: dict[str, Any], project: str) -> list[str]:
    """Return operator-facing errors without printing environment values."""
    errors = []

    def require(condition: bool, message: str) -> None:
        if not condition:
            errors.append(message)

    annotations = service.get("metadata", {}).get("annotations", {})
    spec = service.get("spec", {})
    template = spec.get("template", {})
    revision_annotations = template.get("metadata", {}).get("annotations", {})
    revision = template.get("spec", {})
    containers = revision.get("containers", [])
    require(len(containers) == 1, "Use one application container.")
    container = containers[0] if containers else {}
    limits = container.get("resources", {}).get("limits", {})

    require(str(limits.get("cpu")) in {"1", "1000m"}, "Set the container CPU limit to 1.")
    require(limits.get("memory") == "768Mi", "Set the container memory limit to 768 MiB.")
    require(str(revision.get("containerConcurrency")) == "1", "Set container concurrency to 1.")
    require(str(revision.get("timeoutSeconds")) == "60", "Set the request timeout to 60 seconds.")
    require(
        str(annotations.get("run.googleapis.com/minScale", 0)) == "0"
        and str(revision_annotations.get("autoscaling.knative.dev/minScale", 0)) == "0",
        "Set both service and revision minimum instances to 0.",
    )
    require(str(annotations.get("run.googleapis.com/maxScale")) == "1", "Set the service maximum instances to 1.")
    require(annotations.get("run.googleapis.com/scalingMode", "automatic") != "manual", "Use automatic scaling.")
    require(
        str(revision_annotations.get("run.googleapis.com/cpu-throttling", "true")).lower() == "true",
        "Select request-based billing.",
    )
    require(
        revision.get("serviceAccountName") == f"kirana-runtime@{project}.iam.gserviceaccount.com",
        "Use the kirana-runtime service account.",
    )
    ports = container.get("ports", [])
    require(len(ports) == 1 and ports[0].get("containerPort") == 8080, "Set the container port to 8080.")
    require(not container.get("command") and not container.get("args"), "Clear the container command and arguments.")
    traffic = spec.get("traffic") or [{"latestRevision": True, "percent": 100}]
    require(
        len(traffic) == 1 and traffic[0].get("latestRevision") is True and traffic[0].get("percent") == 100,
        "Send 100% of traffic to the latest revision before enabling continuous deployment.",
    )
    env = {entry["name"]: entry for entry in container.get("env", [])}

    def value(name: str, default: str = "") -> str:
        return env.get(name, {}).get("value", default)

    def pinned_secret(name: str, secret_name: str | None = None) -> bool:
        entry = env.get(name, {})
        ref = entry.get("valueFrom", {}).get("secretKeyRef", {})
        name_matches = ref.get("name") == secret_name if secret_name else bool(ref.get("name"))
        return "value" not in entry and name_matches and bool(_PINNED_VERSION.fullmatch(str(ref.get("key", ""))))

    require(value("KIRANA_BACKEND") == "firestore", "Set KIRANA_BACKEND=firestore.")
    require(value("GOOGLE_CLOUD_PROJECT") == project, "Set GOOGLE_CLOUD_PROJECT to the deployment project.")
    require(
        bool(_BUCKET_NAME.fullmatch(value("KIRANA_PHOTO_BUCKET"))),
        "Set KIRANA_PHOTO_BUCKET to the private bucket name without gs://.",
    )
    require(
        bool(value("KIRANA_FIRESTORE_DATABASE", "(default)").strip())
        and bool(value("KIRANA_FIRESTORE_STORE", "kirana").strip()),
        "Set nonempty Firestore database and store IDs.",
    )
    require(
        pinned_secret("KIRANA_OWNER_TOKEN", "kirana-owner-token"),
        "Map KIRANA_OWNER_TOKEN to a numbered kirana-owner-token secret version.",
    )
    for name in ("PORT", "GOOGLE_APPLICATION_CREDENTIALS", "FIRESTORE_EMULATOR_HOST", "STORAGE_EMULATOR_HOST"):
        require(name not in env, f"Remove the {name} override from the service.")

    provider = value("KIRANA_NLU_PROVIDER", "fallback")
    require(provider in {"fallback", "gemini"}, "Use fallback or gemini for KIRANA_NLU_PROVIDER.")
    if provider == "gemini" or "GEMINI_API_KEY" in env:
        require(
            pinned_secret("GEMINI_API_KEY", "kirana-gemini-key"),
            "Map GEMINI_API_KEY to a numbered kirana-gemini-key secret version.",
        )
    if provider == "gemini":
        require(value("GEMINI_MODEL") == "gemini-3.1-flash-lite", "Use the budgeted model gemini-3.1-flash-lite.")
        limit = value("KIRANA_GEMINI_DAILY_LIMIT")
        require(
            limit.isascii() and limit.isdecimal() and len(limit) <= 2 and int(limit) <= 25,
            "Set KIRANA_GEMINI_DAILY_LIMIT to an integer from 0 to 25 for the initial credit-limited release.",
        )
    if "KIRANA_INVENTREE_TOKEN" in env:
        require(pinned_secret("KIRANA_INVENTREE_TOKEN"), "Use a numbered Secret Manager version for KIRANA_INVENTREE_TOKEN.")
    return errors


def main() -> int:
    if len(sys.argv) != 3 or not re.fullmatch(r"[a-f0-9]{40}", sys.argv[2]):
        print("Run this pipeline from a GitHub commit with a full COMMIT_SHA.", file=sys.stderr)
        return 2
    try:
        errors = deployment_errors(json.load(sys.stdin), sys.argv[1])
    except (ValueError, AttributeError, TypeError, KeyError, IndexError):
        print("Cloud Run did not return the expected service configuration.", file=sys.stderr)
        return 2
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        return 1
    print("Cloud Run settings passed preflight.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
