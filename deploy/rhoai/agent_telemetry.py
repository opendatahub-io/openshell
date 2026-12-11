# SPDX-License-Identifier: Apache-2.0
"""Configure the OpenShell agent trace relay to managed MLflow."""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import http.client
import json
import queue
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlsplit
from uuid import uuid4

EXPERIMENT_NAME = "openshell-agent-traces"
DEFAULT_MLFLOW_ENDPOINT = "https://mlflow.redhat-ods-applications.svc:8443/mlflow"
MLFLOW_NAMESPACE = "redhat-ods-applications"
BOOTSTRAP_SA = "openshell-agent-trace-bootstrap"
BOOTSTRAP_ROLE = "openshell-agent-trace-bootstrap"
INSTALL_LOCK_LEASE = "openshell-agent-trace-install-lock"
INSTALL_LOCK_MIN_DURATION_SECONDS = 60
AGENT_RELAY_MIN_RELEASE = (0, 1, 6)
AGENT_RELAY_MIN_RHAIV = 3
WRITER_SA = "openshell-agent-trace-writer"
WRITER_ROLE = "openshell-agent-trace-writer"
HEADERS_SECRET = "openshell-agent-trace-headers"
CA_CONFIGMAP = "openshell-agent-trace-ca"
HEADERS_FILE = "/etc/openshell/otlp/mlflow-headers"
CA_FILE = "/etc/openshell/otlp/service-ca.crt"
INSTALL_STATE = "openshell-installer"
OWNER = "openshell.ai/installer"
OWNER_VALUE = "odh-dashboard"
EXPERIMENT_ID_KEY = "mlflow-experiment-id"
MLFLOW_ENDPOINT_KEY = "mlflow-endpoint"
WRITER_TOKEN_FINGERPRINT_KEY = "mlflow-writer-token-fingerprint"
GATEWAY_TOKEN_FINGERPRINT_KEY = "mlflow-gateway-token-fingerprint"
CA_BUNDLE_FINGERPRINT_KEY = "mlflow-ca-fingerprint"
GATEWAY_CA_FINGERPRINT_KEY = "mlflow-gateway-ca-fingerprint"
TOKEN_RENEWAL_MARGIN_SECONDS = 300
WRITER_TOKEN_MAX_SECONDS = 24 * 60 * 60
TOKEN_ROLLOUT_TIMEOUT_MULTIPLIER = 5
TRACE_RESOURCES = (
    ("serviceaccount", WRITER_SA),
    ("role", WRITER_ROLE),
    ("rolebinding", WRITER_ROLE),
    ("secret", HEADERS_SECRET),
    ("configmap", CA_CONFIGMAP),
    # Clean up fixed-name identities left by earlier installer versions.
    ("rolebinding", BOOTSTRAP_ROLE),
    ("role", BOOTSTRAP_ROLE),
    ("serviceaccount", BOOTSTRAP_SA),
)


def gateway_supports_agent_relay(version):
    """Return whether this gateway release understands the agent relay config."""
    if not isinstance(version, str):
        return False
    match = re.fullmatch(
        r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
        r"(?P<prerelease>-(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)"
        r"(?:\.(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*))*)?"
        r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?",
        version,
    )
    if not match:
        return False
    numbers = tuple(int(match.group(index)) for index in (1, 2, 3))
    if numbers != AGENT_RELAY_MIN_RELEASE:
        return numbers > AGENT_RELAY_MIN_RELEASE
    prerelease = match.group("prerelease")
    if not prerelease:
        return True
    rhaiv = re.fullmatch(r"-rhaiv\.([0-9]+)", prerelease)
    return bool(rhaiv and int(rhaiv.group(1)) >= AGENT_RELAY_MIN_RHAIV)


def gateway_workload_kind(installer):
    """Return the Gateway workload kind selected by its database mode."""
    return (
        "statefulset"
        if installer.config["gateway"]["database"]["mode"] == "sqlite"
        else "deployment"
    )


class MLflowAPIError(RuntimeError):
    """An MLflow request failed without exposing its authorization header."""

    def __init__(self, status: int, path: str):
        super().__init__(f"MLflow API returned HTTP {status} for {path}")
        self.status = status


class GatewayRestartRequestError(RuntimeError):
    """The API rejected a restart request before readiness was checked."""


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def validate_settings(agent_config, namespace):
    """Return validated, tenant-scoped MLflow settings."""
    endpoint = agent_config.get("endpoint") or DEFAULT_MLFLOW_ENDPOINT
    _require(
        isinstance(endpoint, str), "gateway.telemetry.agent.endpoint must be a string"
    )
    parsed = urlsplit(endpoint)
    _require(
        parsed.scheme == "https"
        and parsed.hostname
        and not parsed.username
        and not parsed.password
        and not parsed.query
        and not parsed.fragment,
        "gateway.telemetry.agent.endpoint must be an HTTPS MLflow base URL without credentials, query, or fragment",
    )
    host = parsed.hostname.lower()
    suffixes = (
        f".{MLFLOW_NAMESPACE}.svc",
        f".{MLFLOW_NAMESPACE}.svc.cluster.local",
    )
    suffix = next((value for value in suffixes if host.endswith(value)), None)
    _require(
        suffix is not None and host[: -len(suffix)],
        f"gateway.telemetry.agent.endpoint must target a service in {MLFLOW_NAMESPACE}",
    )
    service = host[: -len(suffix)]
    _require(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", service),
        "gateway.telemetry.agent.endpoint must use a single Kubernetes Service name",
    )
    workspace = agent_config.get("workspace", namespace)
    _require(
        workspace == namespace,
        "gateway.telemetry.agent.workspace must match the OpenShell tenant namespace",
    )
    experiment_name = agent_config.get("experiment_name", EXPERIMENT_NAME)
    _require(
        isinstance(experiment_name, str)
        and experiment_name.strip()
        and len(experiment_name) <= 255,
        "gateway.telemetry.agent.experiment_name must be a non-empty string of at most 255 characters",
    )
    try:
        port = 443 if parsed.port is None else parsed.port
    except ValueError:
        raise ValueError(
            "gateway.telemetry.agent.endpoint has an invalid port"
        ) from None
    _require(1 <= port <= 65535, "gateway.telemetry.agent.endpoint has an invalid port")
    # OpenShift service-serving certificates cover <service>.<namespace>.svc,
    # not the optional cluster.local alias.
    canonical_host = (
        host.removesuffix(".cluster.local")
        if host.endswith(".svc.cluster.local")
        else host
    )
    authority = canonical_host if port == 443 else f"{canonical_host}:{port}"
    normalized_endpoint = f"https://{authority}{parsed.path.rstrip('/')}"
    return {
        "endpoint": normalized_endpoint,
        "service": service,
        "port": port,
        "workspace": workspace,
        "experiment_name": experiment_name,
    }


def _is_owned(resource):
    return (((resource or {}).get("metadata") or {}).get("labels") or {}).get(
        OWNER
    ) == OWNER_VALUE


def _require_owned(resource, kind, name):
    _require(
        _is_owned(resource),
        f"Refusing to modify {kind}/{name}: it is not labelled as installer-owned",
    )


def _require_trace_adoption(installer, kind, name):
    is_install_lock = kind == "lease" and name == INSTALL_LOCK_LEASE
    if (kind, name) not in TRACE_RESOURCES and not is_install_lock:
        return
    namespace = installer.get("namespace", installer.ns, False)
    state = installer.get("configmap", INSTALL_STATE)
    trusted = installer.namespace_owned(namespace) and _is_owned(state)
    _require(
        trusted or installer.adopt_existing,
        f"Refusing to reuse or remove {kind}/{name} in namespace "
        f"{installer.ns} without --adopt-existing; inspect the namespace first",
    )


def _apply_owned(installer, resource):
    kind = resource["kind"].lower()
    name = resource["metadata"]["name"]
    existing = installer.get(kind, name)
    if existing:
        _require_trace_adoption(installer, kind, name)
        _require_owned(existing, kind, name)
    installer.run([*installer.kube, "apply", "-f", "-"], json.dumps(resource))


def _delete_owned(installer, kind, name):
    existing = installer.get(kind, name)
    if not existing:
        return
    _require_trace_adoption(installer, kind, name)
    _require_owned(existing, kind, name)
    installer.run(
        [
            *installer.kube,
            "-n",
            installer.ns,
            "delete",
            kind,
            name,
            "--ignore-not-found",
        ]
    )


def _trace_install_lock_duration(installer):
    return max(
        INSTALL_LOCK_MIN_DURATION_SECONDS,
        _token_reuse_lifetime(installer) + TOKEN_RENEWAL_MARGIN_SECONDS,
    )


def _lease_spec(holder, duration, transitions=0):
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    return {
        "holderIdentity": holder,
        "leaseDurationSeconds": duration,
        "acquireTime": now,
        "renewTime": now,
        "leaseTransitions": transitions,
    }


def _lease_resource(installer, holder):
    return {
        "apiVersion": "coordination.k8s.io/v1",
        "kind": "Lease",
        "metadata": {
            "name": INSTALL_LOCK_LEASE,
            "namespace": installer.ns,
            "labels": {OWNER: OWNER_VALUE},
        },
        "spec": _lease_spec(holder, _trace_install_lock_duration(installer)),
    }


def _apply_install_lock_patch(installer, operations):
    installer.run(
        [
            *installer.kube,
            "-n",
            installer.ns,
            "patch",
            "lease",
            INSTALL_LOCK_LEASE,
            "--type=json",
            "--patch-file",
            "/dev/stdin",
        ],
        json.dumps(operations),
    )


def _lease_is_expired(lease):
    spec = (lease or {}).get("spec") or {}
    holder = spec.get("holderIdentity")
    if not holder:
        return True
    try:
        duration = spec["leaseDurationSeconds"]
        renewed = datetime.fromisoformat(spec["renewTime"].replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError("Agent trace install lock is invalid; inspect it") from None
    _require(
        type(duration) is int and duration > 0 and renewed.tzinfo is not None,
        "Agent trace install lock is invalid; inspect it",
    )
    return datetime.now(UTC) >= renewed + timedelta(seconds=duration)


def _patch_install_lock(installer, lease, holder, duration):
    metadata = (lease or {}).get("metadata") or {}
    resource_version = metadata.get("resourceVersion")
    _require(
        isinstance(resource_version, str) and resource_version,
        "Agent trace install lock has no resourceVersion; inspect it",
    )
    spec = (lease or {}).get("spec") or {}
    try:
        transitions = int(spec.get("leaseTransitions", 0)) + 1
    except (TypeError, ValueError):
        raise ValueError("Agent trace install lock is invalid; inspect it") from None
    patch = [
        {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": resource_version,
        },
        {
            "op": "replace",
            "path": "/spec",
            "value": _lease_spec(holder, duration, transitions),
        },
    ]
    _apply_install_lock_patch(installer, patch)


def _acquire_trace_install_lock(installer, wait=True):
    holder = uuid4().hex
    duration = _trace_install_lock_duration(installer)
    deadline = time.monotonic() + _token_reuse_lifetime(installer)
    while True:
        lease = installer.get("lease", INSTALL_LOCK_LEASE)
        if lease is None:
            try:
                installer.create(_lease_resource(installer, holder))
                return holder, duration
            except RuntimeError as error:
                if "already exists" not in str(error).lower():
                    raise
                continue
        _require_trace_adoption(installer, "lease", INSTALL_LOCK_LEASE)
        _require_owned(lease, "lease", INSTALL_LOCK_LEASE)
        if _lease_is_expired(lease):
            try:
                _patch_install_lock(installer, lease, holder, duration)
                return holder, duration
            except RuntimeError as error:
                # Another installer may have claimed the Lease after our read.
                message = str(error).lower()
                if any(
                    marker in message
                    for marker in (
                        "conflict",
                        "test failed",
                        "modified",
                        "resourceversion",
                    )
                ):
                    continue
                raise
        if not wait:
            raise RuntimeError(
                f"Another installer is changing agent tracing in namespace {installer.ns}"
            )
        _require(
            time.monotonic() < deadline,
            f"Timed out waiting for the agent trace install lock in namespace {installer.ns}; rerun after the other install completes",
        )
        time.sleep(1)


def _renew_trace_install_lock(installer, holder, duration):
    lease = installer.get("lease", INSTALL_LOCK_LEASE)
    _require_owned(lease, "lease", INSTALL_LOCK_LEASE)
    _require(
        ((lease or {}).get("spec") or {}).get("holderIdentity") == holder,
        "Agent trace install lock was lost",
    )
    metadata = (lease or {}).get("metadata") or {}
    resource_version = metadata.get("resourceVersion")
    _require(
        isinstance(resource_version, str) and resource_version,
        "Agent trace install lock has no resourceVersion; inspect it",
    )
    spec = dict((lease or {}).get("spec") or {})
    spec["renewTime"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    spec["leaseDurationSeconds"] = duration
    patch = [
        {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": resource_version,
        },
        {"op": "test", "path": "/spec/holderIdentity", "value": holder},
        {"op": "replace", "path": "/spec", "value": spec},
    ]
    _apply_install_lock_patch(installer, patch)


def _release_trace_install_lock(installer, holder):
    lease = installer.get("lease", INSTALL_LOCK_LEASE)
    if lease is None or ((lease.get("spec") or {}).get("holderIdentity") != holder):
        return
    metadata = (lease or {}).get("metadata") or {}
    resource_version = metadata.get("resourceVersion")
    _require(
        isinstance(resource_version, str) and resource_version,
        "Agent trace install lock has no resourceVersion; inspect it",
    )
    spec = dict(lease.get("spec") or {})
    spec["holderIdentity"] = ""
    spec["renewTime"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    patch = [
        {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": resource_version,
        },
        {"op": "test", "path": "/spec/holderIdentity", "value": holder},
        {"op": "replace", "path": "/spec", "value": spec},
    ]
    _apply_install_lock_patch(installer, patch)


class TraceInstallLock:
    """Lease-backed namespace lock with renewal for the telemetry rollout."""

    def __init__(self, installer, wait=True):
        self.installer = installer
        self.holder, self.duration = _acquire_trace_install_lock(installer, wait)
        self.stop = threading.Event()
        self.failure = []
        interval = max(1, min(30, self.duration // 3))

        def renew():
            while not self.stop.wait(interval):
                try:
                    _renew_trace_install_lock(
                        self.installer, self.holder, self.duration
                    )
                except Exception as error:
                    self.failure.append(error)
                    return

        self.thread = threading.Thread(target=renew, daemon=True)
        self.thread.start()

    def assert_held(self):
        if self.failure:
            raise RuntimeError(
                "Agent trace install lock renewal failed; stopping before another rollout step"
            ) from self.failure[0]
        lease = self.installer.get("lease", INSTALL_LOCK_LEASE)
        _require_owned(lease, "lease", INSTALL_LOCK_LEASE)
        _require(
            ((lease or {}).get("spec") or {}).get("holderIdentity") == self.holder
            and not _lease_is_expired(lease),
            "Agent trace install lock was lost; stopping before another rollout step",
        )

    def release(self):
        self.stop.set()
        self.thread.join(timeout=1)
        try:
            _release_trace_install_lock(self.installer, self.holder)
        except (OSError, RuntimeError, ValueError) as error:
            print(
                "Could not release the agent trace install lock; it will expire "
                f"after its bounded lease: {error}",
                file=sys.stderr,
                flush=True,
            )


@contextlib.contextmanager
def trace_install_lock(installer, wait=True):
    lock = TraceInstallLock(installer, wait)
    try:
        yield lock
    finally:
        lock.release()


def ensure_ca_configmap(installer, timeout_seconds=60):
    """Create the gateway-only service CA mount and wait for injection."""
    existing = installer.get("configmap", CA_CONFIGMAP)
    if existing:
        _require_trace_adoption(installer, "configmap", CA_CONFIGMAP)
        _require_owned(existing, "configmap", CA_CONFIGMAP)
        annotations = (existing.get("metadata") or {}).get("annotations") or {}
        _require(
            annotations.get("service.beta.openshift.io/inject-cabundle") == "true",
            f"ConfigMap {CA_CONFIGMAP} is missing OpenShift service CA injection",
        )
    else:
        installer.create(
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {
                    "name": CA_CONFIGMAP,
                    "namespace": installer.ns,
                    "labels": {OWNER: OWNER_VALUE},
                    "annotations": {
                        "service.beta.openshift.io/inject-cabundle": "true"
                    },
                },
                "data": {},
            }
        )
    deadline = time.monotonic() + timeout_seconds
    while True:
        configmap = installer.get("configmap", CA_CONFIGMAP)
        ca_bundle = (configmap or {}).get("data", {}).get("service-ca.crt")
        if ca_bundle and "-----BEGIN CERTIFICATE-----" in ca_bundle:
            return ca_bundle
        if time.monotonic() >= deadline:
            raise ValueError(
                f"ConfigMap {CA_CONFIGMAP} did not receive a service CA bundle; check OpenShift service CA injection"
            )
        time.sleep(1)


def ensure_writer_identity(installer):
    """Create the tenant-local identity used for trace writes."""
    _apply_owned(
        installer,
        {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": {
                "name": WRITER_SA,
                "namespace": installer.ns,
                "labels": {OWNER: OWNER_VALUE},
            },
            "automountServiceAccountToken": False,
        },
    )
    _apply_owned(
        installer,
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "Role",
            "metadata": {
                "name": WRITER_ROLE,
                "namespace": installer.ns,
                "labels": {OWNER: OWNER_VALUE},
            },
            "rules": [
                {
                    "apiGroups": ["mlflow.kubeflow.org"],
                    "resources": ["experiments"],
                    "verbs": ["update"],
                }
            ],
        },
    )
    _apply_owned(
        installer,
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "RoleBinding",
            "metadata": {
                "name": WRITER_ROLE,
                "namespace": installer.ns,
                "labels": {OWNER: OWNER_VALUE},
            },
            "subjects": [
                {"kind": "ServiceAccount", "name": WRITER_SA, "namespace": installer.ns}
            ],
            "roleRef": {
                "kind": "Role",
                "name": WRITER_ROLE,
                "apiGroup": "rbac.authorization.k8s.io",
            },
        },
    )


def ensure_bootstrap_identity(installer):
    """Create a temporary identity for finding or creating the experiment."""
    _apply_owned(
        installer,
        {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": {
                "name": BOOTSTRAP_SA,
                "namespace": installer.ns,
                "labels": {OWNER: OWNER_VALUE},
            },
            "automountServiceAccountToken": False,
        },
    )
    _apply_owned(
        installer,
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "Role",
            "metadata": {
                "name": BOOTSTRAP_ROLE,
                "namespace": installer.ns,
                "labels": {OWNER: OWNER_VALUE},
            },
            "rules": [
                {
                    "apiGroups": ["mlflow.kubeflow.org"],
                    "resources": ["experiments"],
                    "verbs": ["get", "create"],
                }
            ],
        },
    )
    _apply_owned(
        installer,
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "RoleBinding",
            "metadata": {
                "name": BOOTSTRAP_ROLE,
                "namespace": installer.ns,
                "labels": {OWNER: OWNER_VALUE},
            },
            "subjects": [
                {
                    "kind": "ServiceAccount",
                    "name": BOOTSTRAP_SA,
                    "namespace": installer.ns,
                }
            ],
            "roleRef": {
                "kind": "Role",
                "name": BOOTSTRAP_ROLE,
                "apiGroup": "rbac.authorization.k8s.io",
            },
        },
    )


def _delete_owned_resources(installer, resources):
    """Attempt every owned-resource deletion and report failures together."""
    errors = []
    for kind, name in resources:
        try:
            _delete_owned(installer, kind, name)
        except (OSError, RuntimeError, ValueError) as error:
            errors.append(f"{kind}/{name}: {error}")
    if errors:
        raise RuntimeError(
            "Could not remove installer-owned trace resources: " + "; ".join(errors)
        )


def cleanup_bootstrap_identity(installer):
    """Remove the temporary experiment-provisioning identity."""
    _delete_owned_resources(
        installer,
        (
            ("rolebinding", BOOTSTRAP_ROLE),
            ("role", BOOTSTRAP_ROLE),
            ("serviceaccount", BOOTSTRAP_SA),
        ),
    )


def cleanup_trace_resources(installer):
    """Remove installer-owned credentials and authorization after relay disable."""
    _delete_owned_resources(
        installer,
        (
            ("rolebinding", WRITER_ROLE),
            ("role", WRITER_ROLE),
            ("serviceaccount", WRITER_SA),
            ("secret", HEADERS_SECRET),
            ("configmap", CA_CONFIGMAP),
            ("rolebinding", BOOTSTRAP_ROLE),
            ("role", BOOTSTRAP_ROLE),
            ("serviceaccount", BOOTSTRAP_SA),
        ),
    )


def request_token(installer, service_account, duration, minimum_lifetime=0):
    """Request a bounded ServiceAccount token and return its verified expiry."""
    _require(
        duration in ("1h", "24h"),
        "ServiceAccount token duration must be one hour or 24 hours",
    )
    requested_seconds = {"1h": 3600, "24h": WRITER_TOKEN_MAX_SECONDS}[duration]
    token = installer.run(
        [
            *installer.kube,
            "-n",
            installer.ns,
            "create",
            "token",
            service_account,
            "--duration",
            duration,
        ]
    ).strip()
    expiry = token_expiry(token)
    _require(
        expiry is not None,
        f"TokenRequest for {service_account} returned a token without an expiry",
    )
    _require(
        expiry <= int(time.time()) + requested_seconds + TOKEN_RENEWAL_MARGIN_SECONDS,
        f"TokenRequest for {service_account} returned a token longer-lived than requested",
    )
    _require(
        expiry > int(time.time()) + minimum_lifetime,
        f"TokenRequest for {service_account} returned a token that expires before "
        "the operation can complete",
    )
    return token, expiry


def token_expiry(token):
    """Read the expiry claim from a Kubernetes-issued JWT without logging it."""
    claims = _token_claims(token)
    try:
        expiry = int(claims["exp"])
    except (KeyError, TypeError, ValueError):
        return None
    return expiry if expiry > int(time.time()) else None


def _token_claims(token):
    """Decode JWT claims for local cache validation; Kubernetes issued the token."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload).decode())
    except (
        IndexError,
        ValueError,
        TypeError,
        binascii.Error,
    ):
        return {}
    return claims if isinstance(claims, dict) else {}


def token_service_account_uid(token):
    """Return the bound ServiceAccount UID claim when present."""
    kubernetes_claims = _token_claims(token).get("kubernetes.io")
    if not isinstance(kubernetes_claims, dict):
        return None
    service_account_claims = kubernetes_claims.get("serviceaccount")
    if not isinstance(service_account_claims, dict):
        return None
    uid = service_account_claims.get("uid")
    return uid if isinstance(uid, str) and uid else None


def _format_expiry(expiry):
    return datetime.fromtimestamp(expiry, UTC).isoformat()


def _token_fingerprint(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _ca_bundle_fingerprint(ca_bundle):
    return hashlib.sha256(ca_bundle.encode()).hexdigest()


def _token_reuse_lifetime(installer):
    """Keep a reused token valid for the bounded installer rollout window."""
    match = re.fullmatch(r"([1-9][0-9]*)([smh])", getattr(installer, "timeout", ""))
    if not match:
        return TOKEN_RENEWAL_MARGIN_SECONDS
    timeout_seconds = int(match.group(1)) * {"s": 1, "m": 60, "h": 3600}[match.group(2)]
    # Cover both Helm waits, both route waits, and a gateway restart.
    return (
        TOKEN_RENEWAL_MARGIN_SECONDS
        + TOKEN_ROLLOUT_TIMEOUT_MULTIPLIER * timeout_seconds
    )


def record_token_fingerprint(installer, token, ca_bundle=None):
    """Record token synchronization state without persisting the credential."""
    state = installer.get("configmap", INSTALL_STATE)
    _require_owned(state, "configmap", INSTALL_STATE)
    fingerprint = _token_fingerprint(token)
    data = {WRITER_TOKEN_FINGERPRINT_KEY: fingerprint}
    ca_fingerprint = (
        _ca_bundle_fingerprint(ca_bundle) if ca_bundle is not None else None
    )
    if ca_fingerprint is not None:
        data[CA_BUNDLE_FINGERPRINT_KEY] = ca_fingerprint
    installer.run(
        [
            *installer.kube,
            "-n",
            installer.ns,
            "patch",
            "configmap",
            INSTALL_STATE,
            "--type",
            "merge",
            "-p",
            json.dumps({"data": data}),
        ]
    )


def mark_gateway_token_loaded(installer, token_fingerprint, ca_fingerprint=None):
    """Mark the relay credentials and trust bundle loaded by the gateway."""
    state = installer.get("configmap", INSTALL_STATE)
    _require_owned(state, "configmap", INSTALL_STATE)
    _require(
        isinstance(token_fingerprint, str)
        and re.fullmatch(r"[0-9a-f]{64}", token_fingerprint),
        "No valid trace-writer token fingerprint was supplied",
    )
    secret = installer.get("secret", HEADERS_SECRET)
    _require_owned(secret, "secret", HEADERS_SECRET)
    headers = _decode_headers_secret(secret) or {}
    token = (headers.get("authorization") or "").removeprefix("Bearer ")
    _require(
        token and _token_fingerprint(token) == token_fingerprint,
        "Gateway did not load the token currently stored in the headers Secret",
    )
    expiry = token_expiry(token)
    _require(
        expiry and expiry > int(time.time()) + _token_reuse_lifetime(installer),
        "Trace-writer token expires before the configured safety window after "
        "gateway rollout",
    )
    data = {
        GATEWAY_TOKEN_FINGERPRINT_KEY: token_fingerprint,
    }
    if ca_fingerprint is not None:
        _require(
            isinstance(ca_fingerprint, str)
            and re.fullmatch(r"[0-9a-f]{64}", ca_fingerprint),
            "No valid service CA fingerprint was supplied",
        )
        data[GATEWAY_CA_FINGERPRINT_KEY] = ca_fingerprint
    installer.run(
        [
            *installer.kube,
            "-n",
            installer.ns,
            "patch",
            "configmap",
            INSTALL_STATE,
            "--type",
            "merge",
            "-p",
            json.dumps({"data": data}),
        ]
    )


def _decode_headers_secret(secret):
    try:
        raw = base64.b64decode(secret["data"]["headers"], validate=True).decode()
    except (KeyError, ValueError, UnicodeDecodeError, TypeError):
        return None
    return dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)


def _headers_text(token, workspace, experiment_id):
    return (
        "\n".join(
            (
                f"authorization=Bearer {token}",
                f"x-mlflow-workspace={workspace}",
                f"x-mlflow-experiment-id={experiment_id}",
            )
        )
        + "\n"
    )


def current_writer_token(installer, workspace, experiment_id, minimum_lifetime=None):
    """Return the existing token when its scope and lifetime are still valid."""
    secret = installer.get("secret", HEADERS_SECRET)
    if not secret:
        return None
    _require_owned(secret, "secret", HEADERS_SECRET)
    headers = _decode_headers_secret(secret)
    if not headers or headers.get("x-mlflow-workspace") != workspace:
        return None
    if headers.get("x-mlflow-experiment-id") != str(experiment_id):
        return None
    authorization = headers.get("authorization", "")
    if not authorization.startswith("Bearer "):
        return None
    token = authorization.removeprefix("Bearer ")
    writer = installer.get("serviceaccount", WRITER_SA)
    writer_uid = ((writer or {}).get("metadata") or {}).get("uid")
    if (
        not isinstance(writer_uid, str)
        or not writer_uid
        or token_service_account_uid(token) != writer_uid
    ):
        return None
    expiry = token_expiry(token)
    now = int(time.time())
    lifetime = (
        _token_reuse_lifetime(installer)
        if minimum_lifetime is None
        else minimum_lifetime
    )
    if (
        not expiry
        or expiry <= now + lifetime
        or expiry > now + WRITER_TOKEN_MAX_SECONDS + TOKEN_RENEWAL_MARGIN_SECONDS
    ):
        return None
    return token


def ensure_headers_secret(installer, token, workspace, experiment_id):
    """Apply a Secret containing the gateway's protected header file."""
    content = _headers_text(token, workspace, experiment_id)
    try:
        _apply_owned(
            installer,
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "type": "Opaque",
                "metadata": {
                    "name": HEADERS_SECRET,
                    "namespace": installer.ns,
                    "labels": {OWNER: OWNER_VALUE},
                },
                "data": {"headers": base64.b64encode(content.encode()).decode()},
            },
        )
    except RuntimeError:
        raise RuntimeError("Could not apply the MLflow trace headers Secret") from None


def _replace_headers_secret_token(installer, token, force=False):
    """Refresh the writer token without overwriting a concurrent Secret update."""
    _require_trace_adoption(installer, "secret", HEADERS_SECRET)
    secret = installer.get("secret", HEADERS_SECRET)
    _require(secret, f"Writer Secret {HEADERS_SECRET} was not found")
    _require_owned(secret, "secret", HEADERS_SECRET)
    headers = _decode_headers_secret(secret) or {}
    workspace = headers.get("x-mlflow-workspace")
    experiment_id = headers.get("x-mlflow-experiment-id")
    _require(
        workspace == installer.ns and experiment_id,
        "Writer Secret scope does not match the tenant namespace",
    )
    if not force:
        existing_token = current_writer_token(
            installer,
            workspace,
            experiment_id,
            minimum_lifetime=TOKEN_RENEWAL_MARGIN_SECONDS,
        )
        if existing_token is not None:
            return existing_token, False

    metadata = secret.get("metadata") or {}
    resource_version = metadata.get("resourceVersion")
    _require(
        isinstance(resource_version, str) and resource_version,
        "Writer Secret has no resource version; refusing to refresh its token",
    )

    headers_value = (secret.get("data") or {}).get("headers")
    _require(
        isinstance(headers_value, str),
        "Writer Secret has no encoded headers; refusing to refresh its token",
    )
    updated_headers = base64.b64encode(
        _headers_text(token, workspace, experiment_id).encode()
    ).decode()
    patch = [
        {"op": "test", "path": "/metadata/resourceVersion", "value": resource_version},
        {"op": "test", "path": "/data/headers", "value": headers_value},
        {"op": "replace", "path": "/data/headers", "value": updated_headers},
    ]
    # The JSON Patch tests are atomic with the replacement. If another
    # installer updates the experiment ID after this read, Kubernetes rejects
    # the stale write instead of restoring the older ID. Send the patch on
    # stdin so the encoded bearer token never appears in the process arguments.
    try:
        installer.run(
            [
                *installer.kube,
                "-n",
                installer.ns,
                "patch",
                "secret",
                HEADERS_SECRET,
                "--type=json",
                "--patch-file",
                "/dev/stdin",
            ],
            json.dumps(patch),
        )
    except RuntimeError:
        raise RuntimeError("Could not update the MLflow trace headers Secret") from None
    return token, True


def _validate_mlflow_service(installer, settings):
    # Query the configured Service in the managed-MLflow namespace.
    service_output = installer.run(
        [
            *installer.kube,
            "-n",
            MLFLOW_NAMESPACE,
            "get",
            "service",
            settings["service"],
            "-o",
            "json",
        ]
    )
    _require(service_output.strip(), "Managed MLflow Service was not found")
    service = json.loads(service_output)
    _require(
        service.get("spec", {}).get("clusterIP") not in (None, ""),
        "Managed MLflow Service has no cluster IP",
    )
    ports = service.get("spec", {}).get("ports", [])
    _require(
        any(port.get("port") == settings["port"] for port in ports),
        "Configured MLflow endpoint port does not match the managed Service",
    )
    endpoints_output = installer.run(
        [
            *installer.kube,
            "-n",
            MLFLOW_NAMESPACE,
            "get",
            "endpoints",
            settings["service"],
            "-o",
            "json",
        ]
    )
    _require(endpoints_output.strip(), "Managed MLflow Endpoints were not found")
    endpoints = json.loads(endpoints_output)
    _require(
        any(subset.get("addresses") for subset in endpoints.get("subsets", [])),
        "Managed MLflow Service has no ready endpoints",
    )


@contextlib.contextmanager
def _port_forward(installer, service_name, remote_port, timeout=15):
    """Forward a managed Service to loopback for installer-side MLflow setup."""
    command = [
        *installer.kube,
        "-n",
        MLFLOW_NAMESPACE,
        "port-forward",
        f"service/{service_name}",
        f":{remote_port}",
        "--address=127.0.0.1",
    ]
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    output_lines = []
    output_queue = queue.Queue()

    def read_output():
        for line in process.stdout:
            output_lines.append(line)
            output_queue.put(line)
        output_queue.put(None)

    output_reader = threading.Thread(target=read_output, daemon=True)
    output_reader.start()
    try:
        deadline = time.monotonic() + timeout
        local_port = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                output_reader.join(timeout=1)
                output = "".join(output_lines).strip()
                raise ValueError(
                    f"Could not port-forward to managed MLflow: {output or 'kubectl exited'}"
                )
            try:
                line = output_queue.get(
                    timeout=min(0.1, max(0, deadline - time.monotonic()))
                )
            except queue.Empty:
                continue
            if line is None:
                break
            match = re.search(r"Forwarding from 127\.0\.0\.1:(\d+)\s+->", line)
            if match:
                local_port = int(match.group(1))
                break
        if local_port is None:
            raise ValueError("Timed out waiting for the managed MLflow port-forward")
        yield local_port
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        if process.stdout:
            process.stdout.close()
        output_reader.join(timeout=1)


class _ForwardedHTTPSConnection(http.client.HTTPSConnection):
    """Connect through loopback while validating the Service DNS certificate."""

    def connect(self):
        raw_socket = socket.create_connection(("127.0.0.1", self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw_socket, server_hostname=self.host)


def _mlflow_request(settings, local_port, ca_bundle, method, path, token, body=None):
    parsed = urlsplit(settings["endpoint"])
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=ca_bundle)
    connection = _ForwardedHTTPSConnection(
        parsed.hostname,
        local_port,
        timeout=10,
        context=context,
    )
    headers = {
        "Host": parsed.netloc,
        "Authorization": f"Bearer {token}",
        "x-mlflow-workspace": settings["workspace"],
        "Accept": "application/json",
    }
    encoded_body = None
    if body is not None:
        encoded_body = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    full_path = f"{parsed.path.rstrip('/')}{path}"
    try:
        connection.request(method, full_path, body=encoded_body, headers=headers)
        response = connection.getresponse()
        response_body = response.read()
        if response.status < 200 or response.status >= 300:
            raise MLflowAPIError(response.status, path)
        if not response_body:
            return {}
        return json.loads(response_body)
    except (ssl.SSLError, OSError, http.client.HTTPException) as error:
        raise ValueError(
            f"MLflow TLS or HTTP request failed for {path}: {error}"
        ) from None
    except json.JSONDecodeError:
        raise ValueError(f"MLflow API returned invalid JSON for {path}") from None
    finally:
        connection.close()


def _experiment_id(response):
    _require(
        isinstance(response, dict), "MLflow returned an invalid experiment response"
    )
    experiment = response.get("experiment", response)
    _require(
        isinstance(experiment, dict), "MLflow returned an invalid experiment object"
    )
    value = experiment.get("experiment_id") or experiment.get("experimentId")
    _require(
        isinstance(value, str) and re.fullmatch(r"[1-9][0-9]*", value),
        "MLflow returned no valid numeric experiment ID",
    )
    return value


def get_or_create_experiment(installer, settings, ca_bundle, token):
    """Find or create the configured experiment through the MLflow API."""
    experiment = quote(settings["experiment_name"], safe="")
    query = f"?experiment_name={experiment}"
    get_path = f"/api/2.0/mlflow/experiments/get-by-name{query}"
    create_path = "/api/2.0/mlflow/experiments/create"
    with _port_forward(installer, settings["service"], settings["port"]) as local_port:
        try:
            result = _mlflow_request(
                settings, local_port, ca_bundle, "GET", get_path, token
            )
            return _experiment_id(result)
        except MLflowAPIError as error:
            if error.status != 404:
                raise
        try:
            result = _mlflow_request(
                settings,
                local_port,
                ca_bundle,
                "POST",
                create_path,
                token,
                {"name": settings["experiment_name"]},
            )
            return _experiment_id(result)
        except MLflowAPIError as error:
            if error.status != 409:
                raise
            result = _mlflow_request(
                settings, local_port, ca_bundle, "GET", get_path, token
            )
            return _experiment_id(result)


def store_experiment_id(installer, settings, experiment_id):
    state = installer.get("configmap", INSTALL_STATE)
    _require_owned(state, "configmap", INSTALL_STATE)
    patch = json.dumps(
        {
            "data": {
                "mlflow-workspace": settings["workspace"],
                "mlflow-experiment-name": settings["experiment_name"],
                MLFLOW_ENDPOINT_KEY: settings["endpoint"],
                EXPERIMENT_ID_KEY: str(experiment_id),
            }
        }
    )
    installer.run(
        [
            *installer.kube,
            "-n",
            installer.ns,
            "patch",
            "configmap",
            INSTALL_STATE,
            "--type",
            "merge",
            "-p",
            patch,
        ]
    )


def _bootstrap_experiment(installer, settings, ca_bundle):
    try:
        ensure_bootstrap_identity(installer)
        token, _ = request_token(installer, BOOTSTRAP_SA, "1h")
        experiment_id = get_or_create_experiment(installer, settings, ca_bundle, token)
        store_experiment_id(installer, settings, experiment_id)
    except BaseException as original_error:
        try:
            cleanup_bootstrap_identity(installer)
        except Exception as cleanup_error:
            raise RuntimeError(
                f"{original_error}; bootstrap cleanup also failed for "
                f"ServiceAccount {BOOTSTRAP_SA}, Role {BOOTSTRAP_ROLE}, and "
                f"RoleBinding {BOOTSTRAP_ROLE}: {cleanup_error}"
            ) from original_error
        raise
    else:
        cleanup_bootstrap_identity(installer)
        return experiment_id


def gateway_telemetry_values(settings):
    """Build the protected gateway configuration and read-only file mounts."""
    # OpenShell's OTLP exporter appends the signal path (for example,
    # /v1/traces), so keep the configured MLflow base path here.
    endpoint = settings["endpoint"].rstrip("/")
    return {
        "gatewayConfig": {
            "openshell.gateway.otlp.agent": {
                "enabled": True,
                "endpoint": endpoint,
                "protocol": "http/protobuf",
                "headers_file": HEADERS_FILE,
                "ca_file": CA_FILE,
            }
        },
        "server": {
            "extraVolumes": [
                {"name": "mlflow-headers", "secret": {"secretName": HEADERS_SECRET}},
                {"name": "mlflow-ca", "configMap": {"name": CA_CONFIGMAP}},
            ],
            "extraVolumeMounts": [
                {
                    "name": "mlflow-headers",
                    "mountPath": HEADERS_FILE,
                    "subPath": "headers",
                    "readOnly": True,
                },
                {
                    "name": "mlflow-ca",
                    "mountPath": CA_FILE,
                    "subPath": "service-ca.crt",
                    "readOnly": True,
                },
            ],
        },
    }


def fake_telemetry_values(settings=None):
    """Return a non-secret overlay for offline Helm rendering."""
    if settings is None:
        settings = {
            "endpoint": DEFAULT_MLFLOW_ENDPOINT,
            "workspace": "tenant",
        }
    return gateway_telemetry_values(settings)


def bootstrap_agent_telemetry(installer):
    """Prepare MLflow identity and return the generated Helm overlay."""
    agent_config = installer.config["gateway"]["telemetry"]["agent"]
    if agent_config.get("enabled") is False:
        return None, False, None
    settings = validate_settings(agent_config, installer.ns)
    _validate_mlflow_service(installer, settings)
    ca_bundle = ensure_ca_configmap(installer)
    ensure_writer_identity(installer)
    experiment_id = _bootstrap_experiment(installer, settings, ca_bundle)

    token = current_writer_token(installer, settings["workspace"], experiment_id)
    if token is None:
        token, expiry = request_token(
            installer,
            WRITER_SA,
            "24h",
            minimum_lifetime=_token_reuse_lifetime(installer),
        )
        print(
            f"Issued bounded trace-writer token; expires at {_format_expiry(expiry)}."
        )
    ensure_headers_secret(installer, token, settings["workspace"], experiment_id)
    record_token_fingerprint(installer, token, ca_bundle=ca_bundle)
    token_fingerprint = _token_fingerprint(token)
    ca_fingerprint = _ca_bundle_fingerprint(ca_bundle)
    state = installer.get("configmap", INSTALL_STATE)
    data = (state or {}).get("data") or {}
    restart_required = (
        data.get(GATEWAY_TOKEN_FINGERPRINT_KEY) != token_fingerprint
        or data.get(GATEWAY_CA_FINGERPRINT_KEY) != ca_fingerprint
    )
    return (
        gateway_telemetry_values(settings),
        restart_required,
        token_fingerprint,
        ca_fingerprint,
    )


def refresh_gateway_token_if_expiring(installer):
    """Renew a relay token consumed by a long-running install before success."""
    secret = installer.get("secret", HEADERS_SECRET)
    _require(secret, f"Writer Secret {HEADERS_SECRET} was not found")
    _require_owned(secret, "secret", HEADERS_SECRET)
    headers = _decode_headers_secret(secret) or {}
    workspace = headers.get("x-mlflow-workspace")
    experiment_id = headers.get("x-mlflow-experiment-id")
    _require(
        workspace == installer.ns and experiment_id,
        "Writer Secret scope does not match the tenant namespace",
    )
    token = current_writer_token(
        installer,
        workspace,
        experiment_id,
        minimum_lifetime=_token_reuse_lifetime(installer),
    )
    if token is not None:
        return _token_fingerprint(token), False

    token, expiry = request_token(
        installer,
        WRITER_SA,
        "24h",
        minimum_lifetime=_token_reuse_lifetime(installer),
    )
    # The experiment can be re-resolved while TokenRequest is in flight. Read
    # the Secret again and replace it with its resourceVersion so we preserve a
    # newer experiment ID and reject a concurrent update after the read.
    token, token_refreshed = _replace_headers_secret_token(installer, token)
    if not token_refreshed:
        return _token_fingerprint(token), False
    record_token_fingerprint(installer, token)
    print(
        f"Refreshed trace-writer token after the install rollout; expires at {_format_expiry(expiry)}."
    )
    return _token_fingerprint(token), True


def restart_gateway(installer):
    """Restart the installed gateway so it reloads the protected header file."""
    kind = gateway_workload_kind(installer)
    if not installer.get(kind, "openshell"):
        raise ValueError("Could not find the OpenShell gateway workload to restart")
    resource = f"{kind}/openshell"
    try:
        installer.run(
            [*installer.kube, "-n", installer.ns, "rollout", "restart", resource]
        )
    except (OSError, RuntimeError) as error:
        raise GatewayRestartRequestError(
            "Kubernetes rejected the OpenShell gateway rollout restart request"
        ) from error
    installer.run(
        [
            *installer.kube,
            "-n",
            installer.ns,
            "rollout",
            "status",
            resource,
            "--timeout",
            installer.timeout,
        ]
    )
    return True


def rotate_agent_trace_token(installer):
    _require_trace_adoption(installer, "serviceaccount", WRITER_SA)
    _require_trace_adoption(installer, "secret", HEADERS_SECRET)
    with trace_install_lock(installer):
        return _rotate_agent_trace_token_locked(installer)


def _rotate_agent_trace_token_locked(installer):
    """Rotate the writer token and restart the gateway to load it."""
    _require_trace_adoption(installer, "serviceaccount", WRITER_SA)
    _require_trace_adoption(installer, "secret", HEADERS_SECRET)
    writer = installer.get("serviceaccount", WRITER_SA)
    _require(
        writer and _is_owned(writer), f"Writer ServiceAccount {WRITER_SA} was not found"
    )
    secret = installer.get("secret", HEADERS_SECRET)
    _require(secret, f"Writer Secret {HEADERS_SECRET} was not found")
    _require_owned(secret, "secret", HEADERS_SECRET)
    ensure_writer_identity(installer)
    existing_headers = _decode_headers_secret(secret) or {}
    workspace = existing_headers.get("x-mlflow-workspace")
    experiment_id = existing_headers.get("x-mlflow-experiment-id")
    _require(
        workspace == installer.ns,
        "Writer Secret workspace does not match the tenant namespace",
    )
    _require(experiment_id, "Writer Secret has no experiment ID")
    workload_exists = bool(installer.get(gateway_workload_kind(installer), "openshell"))
    _require(
        workload_exists, "Could not find the OpenShell gateway workload to restart"
    )
    token, expiry = request_token(
        installer,
        WRITER_SA,
        "24h",
        minimum_lifetime=_token_reuse_lifetime(installer),
    )
    token, refreshed = _replace_headers_secret_token(installer, token, force=True)
    _require(refreshed, "Could not rotate the MLflow trace-writer token")
    record_token_fingerprint(installer, token)
    restart_gateway(installer)
    mark_gateway_token_loaded(installer, _token_fingerprint(token))
    print(
        "Trace-writer token rotated and the gateway restarted; the new token "
        f"expires at {_format_expiry(expiry)}. Existing supervisors may retain "
        "the previous token; restart or recreate them before it expires."
    )
    return expiry
