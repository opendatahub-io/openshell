#!/usr/bin/env -S uv run --no-project --python 3.12 --script
# SPDX-FileCopyrightText: Copyright (c) 2026 OpenShell contributors
# SPDX-License-Identifier: Apache-2.0
# /// script
# requires-python = ">=3.12"
# dependencies = ["PyYAML==6.0.3"]
# ///
"""Install the gateway and dashboard as separate Helm releases on OpenShift."""

import argparse
import base64
import copy
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import agent_telemetry
import yaml

OWNER = "openshell.ai/installer"
OWNER_VALUE = "odh-dashboard"
INSTALL_STATE = "openshell-installer"
# Material the charts create once and reuse on later runs. The PKI secrets are
# reused by the certgen hook when all three exist; the key-encryption key is
# reused by a `lookup` in the credential-storage template.
PKI_SECRETS = ("openshell-server-tls", "openshell-client-tls", "openshell-jwt-keys")
CREDENTIAL_KEK_SECRET = "openshell-credential-storage-key-encryption-key"
OIDC_SECRET = "openshell-dashboard-oidc"
OIDC_CA = "openshell-oidc-ca"
DB_SECRET = "openshell-gateway-db"
DB_URI_FILE = "gateway-db-uri.txt"
MIN_DASHBOARD_USER_ROLE_CHART = (0, 1, 2)
CLI_CLIENT_ID = "openshell-cli"
CLI_INSTALL_URL = "https://raw.githubusercontent.com/NVIDIA/OpenShell/main/install.sh"
# System trust bundles in preference order; the installer prints the first that
# exists on its host and names the others for copy-paste on a different host.
SYSTEM_CA_BUNDLES = (
    ("Fedora/RHEL", "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem"),
    ("Debian/Ubuntu", "/etc/ssl/certs/ca-certificates.crt"),
    ("macOS", "/etc/ssl/cert.pem"),
)
# Releases from this version onward include the pre-5.19 legacy-kernel fixes
# (NVIDIA/OpenShell#4150). The gateway chart version tracks the OpenShell
# release, so downstream images must match it.
LEGACY_KERNEL_FIX_RELEASE = (0, 1, 3)
PLACEHOLDER_APPS_DOMAIN = "apps.example.com"
CONTEXT_ERROR = (
    "Cannot determine the current kubeconfig context; pass --context or "
    "select a context with kubectl config use-context"
)
VERSION = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?P<prerelease>-(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*))*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
DNS = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")

# Expose operational chart settings without allowing overlays to replace the
# installer's identity, TLS, service naming, or namespace contract.
COMMON_VALUES = dict.fromkeys(
    ("resources", "nodeSelector", "tolerations", "affinity", "imagePullSecrets")
)
EXTRA_VALUES = {
    "gateway": {
        **COMMON_VALUES,
        "server": dict.fromkeys(
            (
                "workspaceStorageClass",
                "workspaceDefaultStorageSize",
                "defaultRuntimeClassName",
                "sandboxImagePullSecrets",
            )
        ),
        "openshiftRoute": {"annotations": None},
    },
    "dashboard": {
        **COMMON_VALUES,
        "authProxy": {
            "resources": None,
            "cookie": {"refresh": None},
            "upstreamTimeout": None,
        },
        "networkPolicy": {"ingressNamespace": None, "ingressFrom": None},
        "openshiftRoute": {"annotations": None},
    },
}


def telemetry_enabled(config):
    """Return True/False/None for gateway.telemetry.agent.enabled.

    True  -> explicitly enabled
    False -> explicitly disabled
    None  -> absent (attempt setup using installer-provided defaults)
    """
    try:
        return config["gateway"]["telemetry"]["agent"]["enabled"]
    except (KeyError, TypeError):
        return None


def gateway_supports_agent_relay(config):
    return agent_telemetry.gateway_supports_agent_relay(config["gateway"]["version"])


def inject_telemetry_values(gateway_values, telemetry_values):
    """Merge the fixed installer-owned telemetry values into the gateway chart."""
    if not telemetry_values:
        return
    chart_values = gateway_values.setdefault("gatewayConfig", {})
    telemetry_values_config = telemetry_values["gatewayConfig"]
    require(
        set(telemetry_values_config) == {"openshell.gateway.otlp.agent"},
        "Unexpected installer-generated agent telemetry configuration",
    )
    chart_values.update(copy.deepcopy(telemetry_values_config))

    server_values = gateway_values.setdefault("server", {})
    for key in ("extraVolumes", "extraVolumeMounts"):
        existing = server_values.setdefault(key, [])
        for resource in telemetry_values["server"][key]:
            name = resource["name"]
            collision = next(
                (item for item in existing if item.get("name") == name), None
            )
            require(
                collision is None or collision == resource,
                f"Installer telemetry {key} conflicts with existing {name}",
            )
            if collision is None:
                existing.append(copy.deepcopy(resource))


def merge_values(target, overlay, allowed, prefix=""):
    require(isinstance(overlay, dict), f"{prefix or 'Values'} must be a mapping")
    for key, value in overlay.items():
        require(
            key in allowed, f"Unsupported or installer-owned Helm value: {prefix}{key}"
        )
        if allowed[key] is not None:
            merge_values(
                target.setdefault(key, {}), value, allowed[key], f"{prefix}{key}."
            )
        elif isinstance(value, dict) and isinstance(target.get(key), dict):
            # Helm's map merge semantics; arrays/scalars are replaced.
            merge_unrestricted(target[key], value)
        else:
            target[key] = copy.deepcopy(value)


def merge_unrestricted(target, overlay):
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            merge_unrestricted(target[key], value)
        else:
            target[key] = copy.deepcopy(value)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def colorize(text, code, stream=None):
    # Keep piped output, logs, and test captures free of ANSI escapes.
    stream = sys.stdout if stream is None else stream
    if (
        os.environ.get("NO_COLOR")
        or os.environ.get("TERM") == "dumb"
        or not getattr(stream, "isatty", lambda: False)()
    ):
        return text
    return f"\033[{code}m{text}\033[0m"


def step(index, total, title):
    label = f"Step {index}/{total}: " if total > 1 else ""
    print(f"\n{colorize(label + title, '1;36')}", flush=True)


def fields(obj, required, optional=()):
    require(isinstance(obj, dict), "Configuration sections must be JSON objects")
    require(
        not (set(obj) - set(required) - set(optional)),
        f"Unknown configuration fields: {set(obj) - set(required) - set(optional)}",
    )
    for key in required:
        require(key in obj and obj[key] != "", f"Missing configuration field: {key}")


def current_context():
    # Local kubeconfig read, not a cluster call. Keep it lazy so --check never
    # requires kubectl or a kubeconfig.
    result = subprocess.run(
        ["kubectl", "config", "current-context"],
        text=True,
        capture_output=True,
        check=False,
    )
    context = result.stdout.strip()
    require(result.returncode == 0 and context, CONTEXT_ERROR)
    return context


def version_at_least(version, minimum):
    match = VERSION.fullmatch(version)
    require(match, f"Invalid version: {version}")
    numbers = tuple(int(match.group(index)) for index in (1, 2, 3))
    if numbers != minimum:
        return numbers > minimum
    # A prerelease sorts before its release, even when it already carries the fix.
    return not match.group("prerelease")


def require_host(name, host):
    require(
        isinstance(host, str)
        and len(host) <= 253
        and DNS.fullmatch(host)
        and all(
            0 < len(label) <= 63
            and not label.startswith("-")
            and not label.endswith("-")
            for label in host.split(".")
        ),
        f"Invalid {name}.host",
    )


def resolve_hosts(config, apps_domain=None, distinct=True):
    domain = apps_domain.strip().rstrip(".").lower() if apps_domain else ""
    ns = config["namespace"]
    for name in ("gateway", "dashboard"):
        item = config[name]
        if item.get("host") is None:
            require(domain, f"An apps domain is required to derive {name}.host")
            label = f"{name}-{ns}"
            host = f"{label}.{domain}"
            # Name the derived label, since the namespace is otherwise valid.
            require(
                len(label) <= 63,
                f"Cannot derive {name}.host for namespace {ns!r}: the {label!r} "
                "label exceeds the 63-character DNS limit; set "
                f"{name}.host explicitly",
            )
            require(
                len(host) <= 253,
                f"Cannot derive {name}.host for namespace {ns!r}: {host!r} "
                "exceeds the 253-character DNS limit; set "
                f"{name}.host explicitly",
            )
            item["host"] = host
        require_host(name, item["host"])
    if distinct:
        require(
            config["gateway"]["host"] != config["dashboard"]["host"],
            "Gateway and dashboard need distinct hosts",
        )


def resolve_main_hosts(config, check, apps_domain, cluster_domain):
    """Resolve omitted hosts for the requested mode and report placeholders."""
    missing = [
        name for name in ("gateway", "dashboard") if config[name].get("host") is None
    ]
    if check:
        require(apps_domain != "", "--apps-domain must be a nonempty DNS name")
        placeholders = bool(missing) and apps_domain is None
        resolve_hosts(
            config,
            apps_domain or PLACEHOLDER_APPS_DOMAIN,
            distinct=not placeholders,
        )
        return placeholders
    resolve_hosts(config, cluster_domain() if missing else None)
    return False


def database_uri_from_file(path):
    """Read and validate the PostgreSQL URI shared by --check and install."""
    uri = Path(path).read_bytes().rstrip(b"\r\n")
    require(uri, "Database URI file contains no URI")
    try:
        text = uri.decode("ascii")
    except UnicodeDecodeError:
        raise ValueError("Database URI must be ASCII") from None
    # urlsplit() drops tab, CR, and LF before parsing, so an embedded separator
    # would pass validation while the Secret keeps the raw multi-line bytes.
    require(
        not any(separator in text for separator in "\t\r\n"),
        "Database URI must be a single line",
    )
    parsed = None
    try:
        parsed = urlsplit(text)
        hostname = parsed.hostname
    except ValueError:
        hostname = None
    require(
        parsed is not None
        and parsed.scheme in ("postgresql", "postgres")
        and hostname
        and not parsed.fragment,
        "Database URI must be a postgresql:// or postgres:// URL with a host",
    )
    return uri


def load_config(path, namespace=None):
    config = json.loads(path.read_text())
    if namespace is not None:
        require(isinstance(config, dict), "Configuration must be a JSON object")
        config["namespace"] = namespace
    fields(
        config,
        ("namespace", "gateway", "dashboard", "oidc"),
        ("agent_sandbox_namespace", "agent_sandbox_deployment"),
    )
    ns = config["namespace"]
    require(
        isinstance(ns, str)
        and len(ns) <= 63
        and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", ns),
        "Invalid namespace",
    )
    require(
        ns not in ("default", "openshift", "kube-system", "kube-public")
        and not ns.startswith(("kube-", "openshift-")),
        "Choose an application namespace, not a Kubernetes/OpenShift system namespace",
    )
    for key in ("agent_sandbox_namespace", "agent_sandbox_deployment"):
        if key in config:
            require(
                isinstance(config[key], str) and DNS.fullmatch(config[key]),
                f"Invalid {key}",
            )
    for name in ("gateway", "dashboard"):
        item = config[name]
        require(isinstance(item, dict), "Configuration sections must be JSON objects")
        # Explicitly reject installer-owned chart keys supplied via typed config.
        # Helm values_files are also restricted via EXTRA_VALUES, but typed config
        # must be rejected directly even if EXTRA_VALUES were to change.
        if name == "gateway" and "gatewayConfig" in item:
            raise ValueError(
                "gateway.gatewayConfig is managed by the installer and cannot be set by the user"
            )
        optional = ["host", "images", "values_files"]
        if name == "gateway":
            optional.append("database")
            optional.append("telemetry")
        fields(item, ("chart", "version"), tuple(optional))
        require(
            isinstance(item["chart"], str) and item["chart"].startswith("oci://"),
            f"{name}.chart must be an OCI chart reference",
        )
        version_match = (
            VERSION.fullmatch(item["version"])
            if isinstance(item["version"], str)
            else None
        )
        require(
            version_match,
            f"{name}.version must be exact SemVer (no latest or version ranges)",
        )
        require(
            item["version"] != "0.0.0",
            "Use a published release or pinned development version",
        )
        sources = item.get("values_files", [])
        require(
            isinstance(sources, list)
            and all(isinstance(p, str) and p for p in sources),
            f"{name}.values_files must be a list of file paths",
        )
        overrides = {}
        for source in sources:
            # SafeLoader does not construct Python objects. Do not include file
            # contents in diagnostics: user-supplied files may contain secrets.
            try:
                overlay = yaml.safe_load((path.parent / source).read_text())
            except yaml.YAMLError:
                raise ValueError(f"Invalid YAML in {name} values file") from None
            merge_values(overrides, overlay, EXTRA_VALUES[name])
        item["values"] = overrides
        if item.get("host") is not None:
            require_host(name, item["host"])
        components = (
            ("gateway", "supervisor", "sandboxRuntime", "sandbox")
            if name == "gateway"
            else ("dashboard", "authProxy")
        )
        fields(item.get("images", {}), (), components)
        for component, image in item.get("images", {}).items():
            keys = (
                ("repository", "tag", "digest")
                if component == "sandbox"
                else ("registry", "repository", "tag", "digest")
            )
            fields(image, (), keys)
            require(
                all(isinstance(value, str) for value in image.values()),
                "Image values must be strings",
            )
            if image.get("digest"):
                require(
                    DIGEST.fullmatch(image["digest"]),
                    f"{name}.images.{component}.digest must be sha256: followed by "
                    "64 lowercase hexadecimal characters",
                )
        if name == "gateway":
            database = item.get("database")
            if database is None:
                database = {"mode": "postgresql"}
            fields(database, (), ("mode", "uri_file"))
            mode = database.get("mode", "postgresql")
            require(
                mode in ("sqlite", "postgresql"),
                "gateway.database.mode must be sqlite or postgresql",
            )
            if mode == "sqlite":
                require(
                    "uri_file" not in database,
                    "gateway.database.uri_file is only valid for postgresql",
                )
            else:
                uri_file = database.get("uri_file", DB_URI_FILE)
                require(
                    isinstance(uri_file, str) and uri_file.strip(),
                    "gateway.database.uri_file must be a nonempty path",
                )
                source = (path.parent / uri_file).resolve()
                require(
                    source.is_file() and source.stat().st_size > 0,
                    "Missing or empty gateway.database.uri_file",
                )
                database_uri_from_file(source)
                database["uri_file"] = str(source)
            database["mode"] = mode
            item["database"] = database
            telemetry = item.get("telemetry", {})
            require(isinstance(telemetry, dict), "gateway.telemetry must be a mapping")
            fields(telemetry, (), ("agent",))
            agent = telemetry.get("agent", {})
            require(
                isinstance(agent, dict), "gateway.telemetry.agent must be a mapping"
            )
            fields(agent, (), ("enabled", "endpoint", "workspace", "experiment_name"))
            enabled = agent.get("enabled")
            require(
                enabled is None or isinstance(enabled, bool),
                "gateway.telemetry.agent.enabled must be a boolean",
            )
            require(
                enabled is not True or gateway_supports_agent_relay(config),
                "gateway.telemetry.agent.enabled requires OpenShell 0.1.6-rhaiv.3 "
                "or later, which supports the supervisor agent trace relay",
            )
            for key in ("endpoint", "workspace", "experiment_name"):
                if key in agent:
                    require(
                        isinstance(agent[key], str) and agent[key].strip(),
                        f"gateway.telemetry.agent.{key} must be a non-empty string",
                    )
            telemetry_settings = agent_telemetry.validate_settings(
                agent, config["namespace"]
            )
            normalized_agent = {
                "enabled": enabled,
                **{
                    key: telemetry_settings[key]
                    for key in ("endpoint", "workspace", "experiment_name")
                },
            }
            item["telemetry"] = {"agent": normalized_agent}
    oidc = config["oidc"]
    fields(
        oidc,
        ("issuer", "client_id", "audience", "roles_claim", "admin_role", "user_role"),
        (
            "provider",
            "allowed_groups",
            "allowed_roles",
            "client_secret_file",
            "ca_file",
            "scope",
            "cli_client_id",
        ),
    )
    for key in (
        "issuer",
        "client_id",
        "audience",
        "roles_claim",
        "admin_role",
        "user_role",
    ):
        require(
            isinstance(oidc[key], str) and oidc[key].strip(),
            f"oidc.{key} must be a nonempty string",
        )
    if "cli_client_id" in oidc:
        require(
            isinstance(oidc["cli_client_id"], str) and oidc["cli_client_id"].strip(),
            "oidc.cli_client_id must be a nonempty string",
        )
    issuer = urlsplit(oidc["issuer"])
    require(
        issuer.scheme == "https"
        and issuer.hostname
        and not issuer.username
        and not issuer.password
        and not issuer.query
        and not issuer.fragment,
        "OIDC issuer must be an HTTPS URL",
    )
    require(
        oidc["client_id"] != oidc["audience"],
        "Browser client ID and gateway audience must be distinct",
    )
    require(
        oidc["admin_role"] != oidc["user_role"], "Admin and user roles must be distinct"
    )
    require(
        oidc.get("provider", "oidc") in ("oidc", "keycloak-oidc"),
        "Unsupported OIDC provider",
    )
    for key in ("allowed_groups", "allowed_roles"):
        require(
            isinstance(oidc.get(key, []), list)
            and all(isinstance(v, str) and v for v in oidc.get(key, [])),
            f"oidc.{key} must be a list of strings",
        )
    require(
        not oidc.get("allowed_roles") or oidc.get("provider") == "keycloak-oidc",
        "allowed_roles requires keycloak-oidc; use allowed_groups for generic OIDC",
    )
    if "scope" in oidc:
        require(
            isinstance(oidc["scope"], str)
            and re.fullmatch(
                r"[\x21\x23-\x5B\x5D-\x7E]+(?: [\x21\x23-\x5B\x5D-\x7E]+)*",
                oidc["scope"],
            )
            and "openid" in oidc["scope"].split(),
            "oidc.scope must be space-separated OAuth scopes including openid",
        )
    for key in ("client_secret_file", "ca_file"):
        if oidc.get(key):
            source = (path.parent / oidc[key]).resolve()
            require(
                source.is_file() and source.stat().st_size > 0,
                f"Missing or empty oidc.{key}",
            )
            oidc[key] = str(source)
    return config


def warn_if_dashboard_user_role_missing(manifest, role, chart_version):
    """Warn from the rendered chart, since development versions do not imply features."""
    if role == "user":
        return
    try:
        for resource in yaml.safe_load_all(manifest):
            if not isinstance(resource, dict):
                continue
            if resource.get("kind") == "Pod":
                pod = resource
            elif resource.get("kind") in ("Deployment", "StatefulSet", "DaemonSet"):
                pod = resource.get("spec", {}).get("template", {})
            else:
                continue
            for container in pod.get("spec", {}).get("containers", []):
                if any(
                    env.get("name") == "USER_ROLE" and env.get("value") == role
                    for env in container.get("env", [])
                    if isinstance(env, dict)
                ):
                    return
    except yaml.YAMLError:
        # Helm output can include Secrets; do not include parser excerpts.
        raise ValueError("Cannot inspect dashboard chart manifest") from None
    minimum_chart = ".".join(str(part) for part in MIN_DASHBOARD_USER_ROLE_CHART)
    print(
        f"Warning: dashboard chart {chart_version} did not render USER_ROLE={role!r}. "
        "Dashboard builds with the entitlement page may deny users with only "
        f"that role. Pair chart {minimum_chart} or later with a matching image, "
        "or use a pre-entitlement dashboard build.",
        file=sys.stderr,
    )


# Image references in rendered manifests: container `image:` fields and the
# `*_image = "..."` settings of the gateway TOML ConfigMap.
RENDERED_IMAGE = re.compile(
    r"""^\s*(?:-\s+)?image:\s*["']?([^"'\s]+)|\b\w+_image\s*=\s*"([^"]+)\"""",
    re.MULTILINE,
)


def unpinned_images(manifest):
    """Return rendered image references that are not pinned by digest."""
    images = {a or b for a, b in RENDERED_IMAGE.findall(manifest)}
    return sorted(image for image in images if "@sha256:" not in image)


def warn_if_images_unpinned(images):
    if not images:
        return
    listed = "".join(f"\n  - {image}" for image in images)
    print(
        colorize(
            f"Warning: {len(images)} rendered image(s) are not pinned by digest:"
            f"{listed}\n"
            "On a disconnected cluster the installation may fail with "
            "ImagePullBackOff: an ImageDigestMirrorSet only redirects pulls by "
            "digest, so tag-only images are pulled from their original registry. "
            "Set images.<component>.digest in the configuration for each image "
            "(see Disconnected clusters in deploy/rhoai/README.md).",
            "33",
            sys.stderr,
        ),
        file=sys.stderr,
        flush=True,
    )


def chart_values(config, telemetry_overlay=None):
    """Build Helm values for gateway and dashboard.

    telemetry_overlay, when provided, is the installer-generated gateway
    telemetry overlay from agent_telemetry.gateway_telemetry_values. It is
    merged internally via inject_telemetry_values, bypassing the EXTRA_VALUES
    allowlist so user-supplied values_files cannot set mounts arbitrarily.
    The overlay contains only endpoint + fixed paths (no secret values); secrets
    stay in Secret/ConfigMap volumes.

    The installer does not enable content capture; that is controlled by the
    workload image/config. This installer configures the direct relay only. A
    collector is a separately deployed and explicitly configured optional
    intermediary, not an automatic fallback.
    """
    ns, oidc = config["namespace"], config["oidc"]
    require(
        config["gateway"].get("host") and config["dashboard"].get("host"),
        "Hosts must be resolved before rendering chart values",
    )
    ca = OIDC_CA if oidc.get("ca_file") else ""
    security = {"runAsUser": None, "seccompProfile": {"type": "RuntimeDefault"}}
    gateway = {
        "fullnameOverride": "openshell",
        "podSecurityContext": None,
        "securityContext": security,
        "replicaCount": 1,
        "server": {
            "disableTls": False,
            "sandboxNamespace": ns,
            "auth": {"allowUnauthenticatedUsers": False},
            "tls": {
                "enableMtls": False,
                "clientCaSecretName": "",
                "certSecretName": "openshell-server-tls",
                "clientTlsSecretName": "openshell-client-tls",
            },
            "oidc": {
                "issuer": oidc["issuer"],
                "audience": oidc["audience"],
                "rolesClaim": oidc["roles_claim"],
                "adminRole": oidc["admin_role"],
                "userRole": oidc["user_role"],
                "caConfigMapName": ca,
            },
        },
        "pkiInitJob": {
            "enabled": True,
            "serverDnsNames": [
                config["gateway"]["host"],
                f"openshell.{ns}.svc",
                f"openshell.{ns}.svc.cluster.local",
            ],
        },
        "openshiftRoute": {"enabled": True, "host": config["gateway"]["host"]},
    }
    if config["gateway"]["database"]["mode"] == "postgresql":
        gateway["workload"] = {"kind": "deployment"}
        gateway["server"]["externalDbSecret"] = DB_SECRET
    dashboard = {
        "fullnameOverride": "openshell-dashboard",
        "podSecurityContext": None,
        "securityContext": security,
        "gateway": {
            "url": f"grpcs://openshell.{ns}.svc.cluster.local:8080",
            "caSecretName": "openshell-client-tls",
        },
        "oidc": {
            "provider": oidc.get("provider", "oidc"),
            "issuer": oidc["issuer"],
            "clientId": oidc["client_id"],
            "existingSecret": OIDC_SECRET,
            "audience": oidc["audience"],
            "rolesClaim": oidc["roles_claim"],
            "adminRole": oidc["admin_role"],
            "userRole": oidc["user_role"],
            "codeChallengeMethod": "S256",
            "allowedGroups": oidc.get("allowed_groups", []),
            "allowedRoles": oidc.get("allowed_roles", []),
            "caConfigMapName": ca,
            "scope": oidc.get("scope", ""),
        },
        "openshiftRoute": {
            "enabled": True,
            "host": config["dashboard"]["host"],
            "termination": "edge",
        },
        "networkPolicy": {"ingressNamespace": "openshift-ingress"},
    }
    for name, values in (("gateway", gateway), ("dashboard", dashboard)):
        merge_values(values, config[name].get("values", {}), EXTRA_VALUES[name])
        for component, image in config[name].get("images", {}).items():
            values.setdefault(component, {})["image"] = image
    # Inject installer-generated telemetry overlay internally, bypassing the
    # user allowlist. The Helm _toml.tpl path renders gatewayConfig.* as TOML.
    # The dotted top-level key "openshell.gateway.otlp.agent" is rendered as
    # nested TOML tables by _toml.tpl, which splits dotted keys on ".".
    # Secret values are never injected here — only paths (headers_file/ca_file)
    # and endpoint/protocol. Headers/CA live in Secret/ConfigMap volumes mounted
    # via server.extraVolumes (readOnly, gateway container only) and are passed
    # to supervisors via the protected launch channel, never to workloads.
    if telemetry_overlay:
        inject_telemetry_values(gateway, telemetry_overlay)
    return gateway, dashboard


def system_ca_bundle():
    # The CLI normally runs on the workstation where the installer runs, so
    # prefer the bundle that exists on this host.
    for _label, candidate in SYSTEM_CA_BUNDLES:
        if Path(candidate).is_file():
            return candidate
    return None


def cli_client_id(config):
    """Return the public CLI client ID, namespace-qualified by default."""
    return (
        config["oidc"].get("cli_client_id") or f"{CLI_CLIENT_ID}-{config['namespace']}"
    )


def next_steps(config, context, config_dir):
    ns = config["namespace"]
    oidc = config["oidc"]
    cli_client = cli_client_id(config)
    gateway_dir = f"${{XDG_CONFIG_HOME:-$HOME/.config}}/openshell/gateways/{ns}/mtls"
    gateway_url = f"https://{config['gateway']['host']}:443"

    def heading(text):
        return colorize(text, "1;36")

    def command(*texts):
        return [colorize(text, "32") for text in texts]

    lines = [
        heading("Next steps:"),
        "",
        heading("1. Install the OpenShell CLI that matches this gateway release:"),
        *command(
            f"   curl -LsSf {CLI_INSTALL_URL} \\",
            f"     | OPENSHELL_VERSION=v{config['gateway']['version']} sh",
        ),
        "",
        "   Note: the upstream installer also deploys and starts a local",
        "   gateway on this workstation (a user service on Linux, a Homebrew",
        "   service on macOS). This is a limitation of the upstream installer;",
        "   this guide uses only the CLI. See the README for details.",
        "",
        heading("2. Register the gateway with the OpenShell CLI:"),
        *command(
            f'   mkdir -p "{gateway_dir}"',
            f"   kubectl --context {shlex.quote(context)} -n {ns} get secret openshell-client-tls \\",
            "     -o jsonpath='{.data.ca\\.crt}' | base64 -d \\",
            f'     > "{gateway_dir}/ca.crt"',
        ),
    ]
    if oidc.get("ca_file"):
        bundle = system_ca_bundle()
        bundle_file = Path(config_dir) / "ca-bundle.pem"
        lines += [
            "",
            "   The OIDC issuer uses a private CA; add it to the trust bundle:",
        ]
        if bundle is None:
            lines += [
                "   Could not detect a system CA bundle on this host; substitute",
                "   your platform's path below.",
            ]
        lines += [
            *command(
                f"   mkdir -p {shlex.quote(str(config_dir))}",
                f"   cat {bundle or '<system-ca-bundle>'} \\",
                f"     {shlex.quote(oidc['ca_file'])} \\",
                f"     > {shlex.quote(str(bundle_file))}.tmp",
                f"   mv {shlex.quote(str(bundle_file))}.tmp \\",
                f"     {shlex.quote(str(bundle_file))}",
                f"   export SSL_CERT_FILE={shlex.quote(str(bundle_file))}",
            ),
            "",
            "   Platform paths: "
            + ", ".join(f"{label} {path}" for label, path in SYSTEM_CA_BUNDLES)
            + ".",
        ]
    lines += [
        "",
        *command(
            "   openshell gateway add \\",
            f"     --name {ns} \\",
            f"     --oidc-issuer {shlex.quote(oidc['issuer'])} \\",
            f"     --oidc-client-id {shlex.quote(cli_client)} \\",
            f"     --oidc-audience {shlex.quote(oidc['audience'])} \\",
            f'     "{gateway_url}"',
        ),
        "",
        f"   Use your provider's CLI client ID if it is not {cli_client}.",
        "",
        "   The command opens a browser; sign in as a user that holds the",
        f"   gateway's admin role ({oidc['admin_role']}) or user role",
        f"   ({oidc['user_role']}). The gateway rejects API calls from a",
        "   user with neither role.",
        "",
        heading("3. Check the connection:"),
        *command("   openshell status"),
        "",
        heading("4. Create a sandbox:"),
        *command("   openshell sandbox create"),
        "",
        "An administrator must add users to a workspace before they can work there.",
        "The CLI targets the default workspace; pass --workspace <name> or export",
        "OPENSHELL_WORKSPACE=<name> to use the workspace you were added to.",
        "See deploy/rhoai/README.md#after-installation-install-the-cli-and-create-a-sandbox for details.",
    ]
    return "\n".join(lines)


class Installer:
    def __init__(
        self, config, timeout, context=None, config_dir=None, adopt_existing=False
    ):
        self.config = config
        self.timeout = timeout
        self.config_dir = Path(config_dir) if config_dir is not None else Path.cwd()
        self.adopt_existing = adopt_existing
        self._context = context
        require(
            self._context is None
            or (isinstance(self._context, str) and self._context.strip()),
            "context must be a nonempty string",
        )
        self.ns = config["namespace"]
        self.agent_telemetry_gateway_rollout_permissions_available = True
        self.agent_telemetry_inventory_available = True
        self.agent_telemetry_install_lock_available = True

    @property
    def context(self):
        # Resolved lazily so --check never reads the kubeconfig or runs kubectl.
        if self._context is None:
            self._context = current_context()
        return self._context

    @property
    def kube(self):
        return ["kubectl", "--context", self.context, "--request-timeout=30s"]

    def run(self, args, payload=None):
        # Never log stdin: it can contain Secret data. Do not echo commands.
        result = subprocess.run(
            args, input=payload, text=True, capture_output=True, check=False
        )
        if result.returncode:
            raise RuntimeError(f"{args[0]} failed: {result.stderr.strip()}")
        return result.stdout

    def get(self, kind, name, namespaced=True):
        args = self.kube + (["-n", self.ns] if namespaced else [])
        output = self.run(
            [*args, "get", kind, name, "--ignore-not-found", "-o", "json"]
        )
        return json.loads(output) if output.strip() else None

    def apps_domain(self):
        ingress = self.get("ingresses.config.openshift.io", "cluster", False)
        domain = ((ingress or {}).get("spec") or {}).get("domain")
        require(
            isinstance(domain, str) and domain.strip(),
            "Could not resolve the OpenShift apps domain from "
            "ingresses.config.openshift.io/cluster; set gateway.host and "
            "dashboard.host explicitly",
        )
        return domain.strip().rstrip(".").lower()

    def create(self, resource):
        self.run([*self.kube, "create", "-f", "-"], json.dumps(resource))

    def release_has_gateway(self, release):
        # Chart names and images can change in downstream packages. Inspect the
        # stored workload instead, including failed releases with no running pod.
        manifest = self.run(
            [
                "helm",
                "get",
                "manifest",
                release,
                "--kube-context",
                self.context,
                "--namespace",
                self.ns,
            ]
        )
        try:
            for resource in yaml.safe_load_all(manifest):
                if not isinstance(resource, dict):
                    continue
                if resource.get("kind") == "Pod":
                    pod = resource
                elif resource.get("kind") in ("Deployment", "StatefulSet", "DaemonSet"):
                    pod = resource.get("spec", {}).get("template", {})
                else:
                    continue
                for container in pod.get("spec", {}).get("containers", []):
                    if container.get("name") == "openshell-gateway" or any(
                        Path(arg).name == "openshell-gateway"
                        for arg in container.get("command", [])
                    ):
                        return True
        except yaml.YAMLError:
            # Helm manifests can contain Secrets; never include parser excerpts.
            raise ValueError(f"Cannot inspect manifest for release {release}") from None
        return False

    def check_releases(self, managed):
        # Explicit status flags work with both Helm 3 and Helm 4. Paginate so a
        # busy administrator-managed namespace cannot hide a conflicting release.
        offset = 0
        while True:
            releases = json.loads(
                self.run(
                    [
                        "helm",
                        "list",
                        "--kube-context",
                        self.context,
                        "--namespace",
                        self.ns,
                        "--output",
                        "json",
                        "--max",
                        "256",
                        "--offset",
                        str(offset),
                        "--deployed",
                        "--failed",
                        "--pending",
                        "--uninstalling",
                        "--uninstalled",
                        "--superseded",
                    ]
                )
            )
            for release in releases:
                name = release["name"]
                # --keep-history leaves an uninstalled record, not a gateway.
                # Keep fixed-name ownership checks: Helm still owns that history.
                if release.get("status") == "uninstalled" and name not in (
                    "openshell",
                    "openshell-dashboard",
                ):
                    continue
                require(
                    managed or name not in ("openshell", "openshell-dashboard"),
                    f"Release {name} already exists outside this installer; migrate it explicitly",
                )
                if name != "openshell":
                    gateway = release.get("chart", "").startswith(
                        "helm-chart-"
                    ) or self.release_has_gateway(name)
                    require(
                        not gateway,
                        f"Namespace {self.ns} already has gateway release {name}; use one gateway per namespace",
                    )
            if len(releases) < 256:
                break
            offset += len(releases)

    def cluster_checks(self, namespace):
        version = self.get("clusterversion.config.openshift.io", "version", False)
        print(
            f"{colorize('OpenShift version:', '1')} "
            f"{(version or {}).get('status', {}).get('desired', {}).get('version', 'unknown')}"
        )
        storage = json.loads(
            self.run([*self.kube, "get", "storageclasses", "-o", "json"])
        )
        defaults = [
            item["metadata"]["name"]
            for item in storage["items"]
            if any(
                item["metadata"].get("annotations", {}).get(key) == "true"
                for key in (
                    "storageclass.kubernetes.io/is-default-class",
                    "storageclass.beta.kubernetes.io/is-default-class",
                )
            )
        ]
        mode = self.config["gateway"]["database"]["mode"]
        custom = (
            self.config["gateway"]
            .get("values", {})
            .get("server", {})
            .get("workspaceStorageClass")
        )
        if mode == "sqlite":
            require(
                defaults,
                "No default StorageClass; the gateway's SQLite database needs one "
                "that provisions block storage",
            )
            print(
                f"{colorize('Default StorageClass:', '1')} {', '.join(defaults)}\n"
                "  SQLite mode stores the gateway database on a PersistentVolumeClaim,\n"
                "  so the default StorageClass must provision block volumes. The\n"
                "  installer cannot detect the volume type; verify the default class is\n"
                "  block-backed (not NFS or a shared filesystem) before installing."
            )
        else:
            require(
                defaults or custom,
                "No default StorageClass and no server.workspaceStorageClass; "
                "sandbox workspace volumes require one",
            )
            line = (
                f"{colorize('Default StorageClass:', '1')} "
                f"{', '.join(defaults) or 'none'}"
            )
            if custom:
                print(
                    f"{line}\n"
                    "  Sandbox workspace volumes use the configured "
                    f"server.workspaceStorageClass: {custom}"
                )
            else:
                print(line)
        if custom:
            require(
                any(item["metadata"]["name"] == custom for item in storage["items"]),
                "Configured workspaceStorageClass does not exist",
            )
        nodes = json.loads(self.run([*self.kube, "get", "nodes", "-o", "json"]))
        arches = sorted(
            {
                item.get("status", {})
                .get("nodeInfo", {})
                .get("architecture", "unknown")
                for item in nodes["items"]
            }
        )
        print(
            f"{colorize('Node architectures:', '1')} {', '.join(arches) or 'none reported'}"
        )
        require(
            arches == ["amd64"],
            "This installer supports amd64 clusters only. Mixed amd64/arm64 "
            "clusters are not supported because the Red Hat Build of Agent "
            "Sandbox Operator is not available on arm64. This cluster reports "
            f"node architectures: {', '.join(arches) or 'none'}. Run the "
            "installer against an amd64-only cluster.",
        )
        kernels = sorted(
            {
                item.get("status", {})
                .get("nodeInfo", {})
                .get("kernelVersion", "unknown")
                for item in nodes["items"]
            }
        )
        print(
            f"{colorize('Node kernels:', '1')} {', '.join(kernels) or 'none reported'}"
        )
        legacy = [
            kernel
            for kernel in kernels
            if (match := re.match(r"(\d+)\.(\d+)", kernel))
            and tuple(map(int, match.groups())) < (5, 19)
        ]
        if legacy:
            fixes = ".".join(str(part) for part in LEGACY_KERNEL_FIX_RELEASE)
            version = self.config["gateway"]["version"]
            fixed = version_at_least(version, LEGACY_KERNEL_FIX_RELEASE)
            print(
                colorize(
                    f"{'Note' if fixed else 'Warning'}: node kernel(s) below 5.19: "
                    f"{', '.join(legacy)}",
                    "33",
                )
            )
            if fixed:
                print(
                    f"  The legacy-kernel fixes are included in OpenShell {fixes} and later.\n"
                    "  No action is required if gateway.version and the images match this release."
                )
            else:
                print(
                    "  The default OpenShell network path requires kernel 5.19 or later.\n"
                    f"  The legacy-kernel fixes are included in OpenShell {fixes} and later, but gateway.version is {version}.\n"
                    f"  Pin a chart version of {fixes} or newer with matching images, then verify sandbox networking after the install.\n"
                    "  This warning does not stop preflight."
                )
        # Check actual installation operations instead of requiring wildcard
        # cluster-admin. These checks cannot prove RBAC bind/escalate or SCC admission.
        scoped = [
            "secrets",
            "configmaps",
            "services",
            "serviceaccounts",
            "deployments.apps",
            "statefulsets.apps",
            "jobs.batch",
            "roles.rbac.authorization.k8s.io",
            "rolebindings.rbac.authorization.k8s.io",
            "routes.route.openshift.io",
            "networkpolicies.networking.k8s.io",
        ]
        operations = [
            (verb, resource, True)
            for resource in scoped
            for verb in ("create", "patch")
        ]
        operations += [
            (verb, resource, False)
            for resource in (
                "clusterroles.rbac.authorization.k8s.io",
                "clusterrolebindings.rbac.authorization.k8s.io",
            )
            for verb in ("create", "patch")
        ]
        if not namespace:
            operations.append(("create", "namespaces", False))
        for verb, resource, namespaced in operations:
            try:
                answer = self.run(
                    [
                        *self.kube,
                        "auth",
                        "can-i",
                        verb,
                        resource,
                        *(["-n", self.ns] if namespaced else []),
                    ]
                )
                require(answer.strip() == "yes", "denied")
            except (RuntimeError, ValueError):
                raise ValueError(
                    f"Preflight permission check failed: {verb} {resource}"
                    + (f" in {self.ns}" if namespaced else " cluster-wide")
                ) from None
        self.check_agent_telemetry_permissions()

    def check_agent_telemetry_permissions(self):
        """Warn when optional agent trace bootstrap permissions are missing."""
        trace_lock_resource = "leases.coordination.k8s.io"
        trace_lock_checks = {
            (verb, trace_lock_resource, self.ns) for verb in ("get", "create", "patch")
        }
        delegated_permission_checks = set()
        checks = [
            (verb, resource, None, self.ns)
            for resource in (
                "roles",
                "rolebindings",
                "serviceaccounts",
                "secrets",
                "configmaps",
            )
            for verb in ("get", "delete")
        ]
        checks.extend(
            (verb, trace_lock_resource, None, self.ns)
            for verb in ("get", "create", "patch")
        )
        gateway_rollout_checks = set()
        if telemetry_enabled(self.config) is not False and gateway_supports_agent_relay(
            self.config
        ):
            delegated_permission_checks = {
                (verb, "experiments.mlflow.kubeflow.org", self.ns)
                for verb in ("get", "create", "update")
            } | {
                (verb, "roles.rbac.authorization.k8s.io", self.ns)
                for verb in ("bind", "escalate")
            }
            checks.extend(
                (verb, resource, None, namespace)
                for verb, resource, namespace in delegated_permission_checks
            )
            gateway_resource = f"{agent_telemetry.gateway_workload_kind(self)}s.apps"
            gateway_rollout_checks = {
                (verb, gateway_resource, self.ns) for verb in ("get", "list", "watch")
            }
            checks.extend(
                (verb, gateway_resource, None, self.ns)
                for verb in ("get", "list", "watch")
            )
            checks.extend(
                (
                    ("create", "serviceaccounts", "token", self.ns),
                    ("get", "services", None, agent_telemetry.MLFLOW_NAMESPACE),
                    ("get", "endpoints", None, agent_telemetry.MLFLOW_NAMESPACE),
                    ("get", "pods", None, agent_telemetry.MLFLOW_NAMESPACE),
                    ("list", "pods", None, agent_telemetry.MLFLOW_NAMESPACE),
                    ("create", "pods", "portforward", agent_telemetry.MLFLOW_NAMESPACE),
                )
            )
        missing = []
        gateway_rollout_permissions_available = True
        trace_lock_permissions_available = True
        delegation_answers = {}
        for verb, resource, subresource, namespace in checks:
            command = [*self.kube, "auth", "can-i", verb, resource]
            if subresource:
                command.extend(["--subresource", subresource])
            command.extend(["-n", namespace])
            try:
                answer = self.run(command)
            except RuntimeError:
                answer = ""
            if answer.strip() != "yes":
                if (verb, resource, namespace) in gateway_rollout_checks:
                    gateway_rollout_permissions_available = False
                if (verb, resource, namespace) in trace_lock_checks:
                    trace_lock_permissions_available = False
                if (verb, resource, namespace) in delegated_permission_checks:
                    delegation_answers[(verb, resource, namespace)] = False
                permission = f"{verb} {resource}"
                if subresource:
                    permission += f"/{subresource}"
                if (verb, resource, namespace) not in delegated_permission_checks:
                    missing.append(f"{permission} in {namespace}")
            elif (verb, resource, namespace) in delegated_permission_checks:
                delegation_answers[(verb, resource, namespace)] = True

        if delegated_permission_checks:
            direct_permissions = {
                (verb, "experiments.mlflow.kubeflow.org", self.ns)
                for verb in ("get", "create", "update")
            }
            rbac_delegation = {
                (verb, "roles.rbac.authorization.k8s.io", self.ns)
                for verb in ("bind", "escalate")
            }
            if not (
                all(
                    delegation_answers.get(permission, False)
                    for permission in direct_permissions
                )
                or all(
                    delegation_answers.get(permission, False)
                    for permission in rbac_delegation
                )
            ):
                missing.append(
                    "authority to grant the tenant-scoped MLflow experiment "
                    "permissions (get/create/update), via those permissions or "
                    "explicit Role bind/escalate delegation"
                )

        self.agent_telemetry_gateway_rollout_permissions_available = (
            gateway_rollout_permissions_available
        )
        self.agent_telemetry_install_lock_available = trace_lock_permissions_available
        if missing:
            details = "; ".join(missing)
            print(
                colorize(
                    "Agent trace relay preflight warning: missing permission(s): "
                    f"{details}. Installation will continue; missing permissions "
                    "may prevent trace setup or cleanup.",
                    "33",
                ),
                file=sys.stderr,
                flush=True,
            )

    def namespace_owned(self, namespace):
        """Whether the installer can prove it owns this namespace.

        A namespace editor cannot patch the Namespace object, so a marker on
        it cannot be planted from inside the namespace. The ConfigMap label
        alone can be, because any editor can create ConfigMaps.
        """
        metadata = (namespace or {}).get("metadata") or {}
        return (metadata.get("labels") or {}).get(OWNER) == OWNER_VALUE

    def identity_state(self):
        return {
            "gateway-host": self.config["gateway"]["host"],
            "database-mode": self.config["gateway"]["database"]["mode"],
            **{
                f"oidc-{key.replace('_', '-')}": self.config["oidc"][key]
                for key in ("issuer", "audience", "client_id")
            },
        }

    def check_identity(self, state):
        desired = self.identity_state()
        if state is not None:
            data = state.get("data", {})
            missing = sorted(key for key in desired if key not in data)
            require(
                not missing,
                f"ConfigMap {INSTALL_STATE} does not record {', '.join(missing)}; "
                "it was not written by this installer version. Reinstall into a "
                "new namespace, or delete the gateway and its state before "
                "installing again",
            )
            recorded = data["database-mode"]
            require(
                recorded == desired["database-mode"],
                "Database backend differs from the installer state "
                f"({recorded!r} recorded, {desired['database-mode']!r} "
                "configured); set gateway.database.mode to the recorded "
                "backend, or migrate the data explicitly before changing the "
                "backend",
            )
            for key, value in desired.items():
                require(
                    data[key] == value,
                    f"Installer identity {key} changed; explicit identity/certificate migration is required",
                )
        states = json.loads(
            self.run(
                [
                    *self.kube,
                    "get",
                    "configmaps",
                    "--all-namespaces",
                    "-l",
                    f"{OWNER}={OWNER_VALUE}",
                    "-o",
                    "json",
                ]
            )
        )
        for other in states["items"]:
            if (
                other["metadata"]["name"] != INSTALL_STATE
                or other["metadata"].get("namespace") == self.ns
            ):
                continue
            data = other.get("data", {})
            if "oidc-issuer" not in data:
                print(
                    colorize(
                        f"Note: installer state in {other['metadata']['namespace']} "
                        "has no identity metadata; verify audience isolation manually.",
                        "33",
                    )
                )
                continue
            if data["oidc-issuer"].rstrip("/") == desired["oidc-issuer"].rstrip("/"):
                require(
                    data.get("oidc-audience") != desired["oidc-audience"]
                    and data.get("oidc-client-id") != desired["oidc-client-id"],
                    f"OIDC audience/browser client already used by namespace {other['metadata']['namespace']}; provision distinct per-gateway registrations",
                )

    def preflight(self):
        print(
            f"{colorize('Target:', '1')}\n"
            f"  kube context: {self.context}\n"
            f"  namespace:    {self.ns}",
            flush=True,
        )
        self.run([*self.kube, "get", "--raw", "/apis/route.openshift.io/v1"])
        crd = self.get("crd", "sandboxes.agents.x-k8s.io", False)
        require(
            crd
            and any(
                v["served"] and v["name"] in ("v1alpha1", "v1beta1")
                for v in crd["spec"]["versions"]
            ),
            "Install the Agent Sandbox CRDs and controller first",
        )
        self.run(
            [
                *self.kube,
                "-n",
                self.config.get("agent_sandbox_namespace", "agent-sandbox-system"),
                "rollout",
                "status",
                "deployment/"
                + self.config.get(
                    "agent_sandbox_deployment", "agent-sandbox-controller"
                ),
                "--timeout",
                self.timeout,
            ]
        )
        namespace = self.get("namespace", self.ns, False)
        require(
            not namespace or namespace.get("status", {}).get("phase") != "Terminating",
            "Namespace is terminating",
        )
        self.cluster_checks(namespace)
        state = self.get("configmap", INSTALL_STATE) if namespace else None
        require(
            not state or state["metadata"].get("labels", {}).get(OWNER) == OWNER_VALUE,
            f"ConfigMap {INSTALL_STATE} already exists outside this installer",
        )
        require(
            not state
            or state.get("data", {}).get("gateway-host")
            == self.config["gateway"]["host"],
            "Gateway hostname differs from the original install; certificate migration is required",
        )
        # The ConfigMap label is not proof of ownership: it is writable from
        # inside the namespace. Collect every object the chart would otherwise
        # reuse and make the administrator vouch for them when this installer
        # cannot prove it created the namespace.
        pre_existing = []
        inventory_error = None
        if namespace:
            if state:
                pre_existing.append(f"configmap/{INSTALL_STATE}")
            for secret in (*PKI_SECRETS, CREDENTIAL_KEK_SECRET, OIDC_SECRET):
                if self.get("secret", secret):
                    pre_existing.append(f"secret/{secret}")
            try:
                for kind, name in (
                    *agent_telemetry.TRACE_RESOURCES,
                    ("lease", agent_telemetry.INSTALL_LOCK_LEASE),
                ):
                    if self.get(kind, name):
                        pre_existing.append(f"{kind}/{name}")
            except (RuntimeError, ValueError) as error:
                inventory_error = error
        self.agent_telemetry_inventory_available = inventory_error is None
        if inventory_error:
            print(
                colorize(
                    "Agent trace resources could not be inspected: "
                    f"{inventory_error}. Trace setup and cleanup "
                    "will be skipped; core installation will continue.",
                    "33",
                    sys.stderr,
                ),
                file=sys.stderr,
                flush=True,
            )
        # The namespace marker alone is not enough: require the state record it
        # should accompany, so a deleted state ConfigMap cannot leave orphaned
        # key material that a rerun would silently reuse.
        trusted = self.namespace_owned(namespace) and bool(state)
        if pre_existing and not trusted:
            require(
                self.adopt_existing,
                f"Namespace {self.ns} already contains installer state or "
                f"gateway key material ({', '.join(pre_existing)}), and this "
                "installer did not create the namespace, so it cannot tell a "
                "previous installation of this gateway from objects created by "
                "someone else. If you created them in an earlier installation, "
                "re-run with --adopt-existing. Otherwise inspect them "
                f"(kubectl -n {self.ns} get <kind> <name> -o yaml) and delete "
                "them before installing: the gateway reuses existing TLS, "
                "JWT, and credential-storage key material instead of "
                "generating new keys.",
            )
        self.check_identity(state)
        if namespace:
            self.check_releases(managed=bool(state))
        require(
            state or self.config["oidc"].get("client_secret_file"),
            "oidc.client_secret_file is required for the first install",
        )
        self.database(check_only=True, namespace_exists=bool(namespace))
        self.credentials(check_only=True, namespace_exists=bool(namespace))
        return namespace

    def database_uri(self):
        database = self.config["gateway"]["database"]
        if database["mode"] != "postgresql":
            return None
        return database_uri_from_file(database["uri_file"])

    def database(self, check_only=False, *, namespace_exists=True):
        require(
            namespace_exists or check_only,
            "Create the namespace before the database Secret",
        )
        uri = self.database_uri()
        if uri is None:
            return
        if check_only:
            print(
                f"{colorize('Database:', '1')} external PostgreSQL via Secret {DB_SECRET}"
            )
        if not namespace_exists:
            return
        existing = self.get("secret", DB_SECRET)
        if existing is None:
            if check_only:
                print(f"  Secret {DB_SECRET} will be created during the install.")
                return
            self.create(
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "type": "Opaque",
                    "metadata": {
                        "name": DB_SECRET,
                        "namespace": self.ns,
                        "labels": {OWNER: OWNER_VALUE},
                    },
                    "data": {"uri": base64.b64encode(uri).decode()},
                }
            )
            return
        data = existing.get("data", {})
        require(
            data.get("uri"),
            f"Existing Secret {DB_SECRET} is missing the uri key",
        )
        require(
            base64.b64decode(data["uri"]) == uri,
            f"Database URI differs from Secret {DB_SECRET}; rotate the Secret "
            "explicitly, restart the gateway workload so it reads the new URI, "
            "then rerun the installer",
        )

    def credentials(self, check_only=False, *, namespace_exists=True):
        require(
            namespace_exists or check_only, "Create the namespace before credentials"
        )
        oidc = self.config["oidc"]
        existing = self.get("secret", OIDC_SECRET) if namespace_exists else None
        supplied = (
            Path(oidc["client_secret_file"]).read_bytes().rstrip(b"\r\n")
            if oidc.get("client_secret_file")
            else None
        )
        if supplied is not None:
            require(supplied, "Client secret file contains no secret")
        if existing:
            data = existing.get("data", {})
            require(
                data.get("client-secret") and data.get("cookie-secret"),
                "Existing OIDC Secret is missing required keys",
            )
            require(
                supplied is None or base64.b64decode(data["client-secret"]) == supplied,
                "OIDC Secret differs from file; rotate it explicitly before rerunning",
            )
        else:
            require(supplied, "Client secret file is required")
            if not check_only:
                self.create(
                    {
                        "apiVersion": "v1",
                        "kind": "Secret",
                        "type": "Opaque",
                        "metadata": {"name": OIDC_SECRET, "namespace": self.ns},
                        "data": {
                            "client-secret": base64.b64encode(supplied).decode(),
                            "cookie-secret": base64.b64encode(
                                secrets.token_urlsafe(32).encode()
                            ).decode(),
                        },
                    }
                )
        if oidc.get("ca_file"):
            ca = Path(oidc["ca_file"]).read_text()
            existing_ca = self.get("configmap", OIDC_CA) if namespace_exists else None
            require(
                not existing_ca or existing_ca.get("data", {}).get("ca.crt") == ca,
                "OIDC CA differs; rotate the ConfigMap and restart both releases explicitly",
            )
            if not existing_ca and not check_only:
                self.create(
                    {
                        "apiVersion": "v1",
                        "kind": "ConfigMap",
                        "metadata": {"name": OIDC_CA, "namespace": self.ns},
                        "data": {"ca.crt": ca},
                    }
                )

    def wait_for_route(self, release):
        seconds = (
            int(self.timeout[:-1]) * {"s": 1, "m": 60, "h": 3600}[self.timeout[-1]]
        )
        deadline = time.monotonic() + seconds
        while True:
            route = self.get("route", release)
            if route and any(
                condition.get("type") == "Admitted"
                and condition.get("status") == "True"
                for ingress in route.get("status", {}).get("ingress", [])
                for condition in ingress.get("conditions", [])
            ):
                return
            require(
                time.monotonic() < deadline,
                f"Route {release} is not admitted; inspect it and rerun",
            )
            time.sleep(min(2, max(0, deadline - time.monotonic())))

    def install(self, charts, values, total_steps=3):
        step(2, total_steps, "Running cluster preflight")
        namespace = self.preflight()
        print(colorize("Cluster preflight passed.", "32"), flush=True)
        step(3, total_steps, "Installing the gateway and dashboard")
        if not namespace:
            self.create(
                {
                    "apiVersion": "v1",
                    "kind": "Namespace",
                    "metadata": {
                        "name": self.ns,
                        "labels": {OWNER: OWNER_VALUE},
                    },
                }
            )
        if not self.get("configmap", INSTALL_STATE):
            self.create(
                {
                    "apiVersion": "v1",
                    "kind": "ConfigMap",
                    "metadata": {
                        "name": INSTALL_STATE,
                        "namespace": self.ns,
                        "labels": {OWNER: OWNER_VALUE},
                    },
                    "data": self.identity_state(),
                }
            )
        if (
            self.agent_telemetry_install_lock_available
            and self.agent_telemetry_inventory_available
        ):
            with agent_telemetry.trace_install_lock(self) as trace_lock:
                self._install_releases(charts, values, trace_lock)
        else:
            print(
                colorize(
                    "Agent trace setup and cleanup are skipped because the "
                    "installer cannot safely coordinate or inspect tenant trace "
                    "resources. Core installation will continue.",
                    "33",
                    sys.stderr,
                ),
                file=sys.stderr,
                flush=True,
            )
            self._install_releases(charts, values, None)

    def _install_releases(self, charts, values, trace_lock):
        telemetry_overlay = None
        gateway_restart_required = False
        gateway_restart_pending = False
        gateway_token_fingerprint = None
        gateway_ca_fingerprint = None
        if telemetry_enabled(self.config) is not False and trace_lock is not None:
            if not gateway_supports_agent_relay(self.config):
                print(
                    colorize(
                        "Agent trace relay skipped: Gateway "
                        f"{self.config['gateway']['version']} does not support "
                        "the agent relay configuration; no trace resources were "
                        "provisioned.",
                        "33",
                        sys.stderr,
                    ),
                    file=sys.stderr,
                    flush=True,
                )
            elif not self.agent_telemetry_inventory_available:
                print(
                    colorize(
                        "Agent trace relay skipped because existing trace resources "
                        "could not be inspected safely.",
                        "33",
                        sys.stderr,
                    ),
                    file=sys.stderr,
                    flush=True,
                )
            elif not self.agent_telemetry_gateway_rollout_permissions_available:
                print(
                    colorize(
                        "Agent trace relay disabled before bootstrap: the installer "
                        "identity lacks get, list, or watch permission for the "
                        "configured Gateway workload; no trace credentials were "
                        "provisioned.",
                        "33",
                        sys.stderr,
                    ),
                    file=sys.stderr,
                    flush=True,
                )
            else:
                try:
                    trace_lock.assert_held()
                    (
                        telemetry_overlay,
                        gateway_restart_required,
                        gateway_token_fingerprint,
                        gateway_ca_fingerprint,
                    ) = agent_telemetry.bootstrap_agent_telemetry(self)
                except (
                    RuntimeError,
                    ValueError,
                    OSError,
                    KeyError,
                    TypeError,
                ) as error:
                    print(
                        colorize(
                            f"Agent trace relay disabled: {error}", "33", sys.stderr
                        ),
                        file=sys.stderr,
                        flush=True,
                    )
        gateway_was_installed = False
        if telemetry_overlay is not None and gateway_restart_required:
            gateway_was_installed = bool(
                self.get(agent_telemetry.gateway_workload_kind(self), "openshell")
            )

        temporary_values = None
        try:
            if telemetry_overlay is not None:
                gateway_values, _ = chart_values(self.config, telemetry_overlay)
                target = Path(values[0])
                if target.is_file():
                    target.write_text(json.dumps(gateway_values))
                else:
                    with tempfile.NamedTemporaryFile(
                        mode="w",
                        suffix=".json",
                        prefix="openshell-gateway-values-",
                        delete=False,
                    ) as value_file:
                        json.dump(gateway_values, value_file)
                        temporary_values = Path(value_file.name)
                    values = [str(temporary_values), *values[1:]]
            self.database()
            self.credentials()
            for index, release in enumerate(("openshell", "openshell-dashboard")):
                if trace_lock is not None:
                    trace_lock.assert_held()
                print(
                    f"{colorize(f'Installing {release}', '1')} in {self.ns}...",
                    flush=True,
                )
                self.run(
                    [
                        "helm",
                        "upgrade",
                        "--install",
                        release,
                        str(charts[index]),
                        "--kube-context",
                        self.context,
                        "--namespace",
                        self.ns,
                        "--values",
                        str(values[index]),
                        "--reset-values",
                        "--wait",
                        "--wait-for-jobs",
                        "--timeout",
                        self.timeout,
                        "--history-max",
                        "5",
                    ]
                )
                if index == 0:
                    if trace_lock is not None:
                        trace_lock.assert_held()
                    if (
                        telemetry_overlay is None
                        and self.agent_telemetry_inventory_available
                        and trace_lock is not None
                    ):
                        try:
                            agent_telemetry.cleanup_trace_resources(self)
                        except (RuntimeError, ValueError) as error:
                            print(
                                colorize(
                                    "Could not remove all disabled agent trace "
                                    f"resources: {error}",
                                    "33",
                                    sys.stderr,
                                ),
                                file=sys.stderr,
                                flush=True,
                            )
                    ca = self.get("secret", "openshell-client-tls")
                    require(
                        ca and ca.get("data", {}).get("ca.crt"),
                        "Gateway did not create its CA Secret",
                    )
                if index == 0 and gateway_restart_required and gateway_was_installed:
                    try:
                        if trace_lock is not None:
                            trace_lock.assert_held()
                        agent_telemetry.restart_gateway(self)
                    except agent_telemetry.GatewayRestartRequestError as error:
                        gateway_restart_pending = True
                        print(
                            colorize(
                                "Gateway rollout restart was rejected; continuing "
                                "the installation with tracing degraded. The loaded "
                                "credential fingerprint was not updated; rerun the "
                                f"installer to retry. {error}",
                                "33",
                                sys.stderr,
                            ),
                            file=sys.stderr,
                            flush=True,
                        )
                self.wait_for_route(release)
            if telemetry_overlay is not None and not gateway_restart_pending:
                try:
                    if trace_lock is not None:
                        trace_lock.assert_held()
                    refreshed_fingerprint, token_refreshed = (
                        agent_telemetry.refresh_gateway_token_if_expiring(self)
                    )
                    if (
                        token_refreshed
                        or refreshed_fingerprint != gateway_token_fingerprint
                    ):
                        agent_telemetry.restart_gateway(self)
                        gateway_token_fingerprint = refreshed_fingerprint
                    # When no refresh occurred, keep the fingerprint that this
                    # install actually rendered and rolled out. A concurrent
                    # writer Secret update must remain a mismatch for the next
                    # rerun rather than being recorded as already loaded.
                    agent_telemetry.mark_gateway_token_loaded(
                        self, gateway_token_fingerprint, gateway_ca_fingerprint
                    )
                except (
                    RuntimeError,
                    ValueError,
                    OSError,
                    KeyError,
                    TypeError,
                ) as error:
                    print(
                        colorize(
                            "Agent trace relay degraded after installation: "
                            f"{error}. The OpenShell releases were installed, but "
                            "trace delivery may need repair; rerun the installer "
                            "after resolving the issue.",
                            "33",
                            sys.stderr,
                        ),
                        file=sys.stderr,
                        flush=True,
                    )
        finally:
            if temporary_values:
                temporary_values.unlink(missing_ok=True)
        print(
            f"{colorize('Dashboard:', '1')} https://{self.config['dashboard']['host']}"
        )
        print(f"{colorize('Gateway:  ', '1')} https://{self.config['gateway']['host']}")
        print()
        print(next_steps(self.config, self.context, self.config_dir))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument(
        "--namespace",
        help="Administrator-selected namespace; overrides config.namespace (created if missing)",
    )
    parser.add_argument(
        "--context",
        help="Kube context; defaults to the current kubeconfig context",
    )
    parser.add_argument(
        "--apps-domain",
        help="Apps domain used to derive omitted hosts during --check",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="Validate and render charts without accessing the cluster",
    )
    mode.add_argument(
        "--preflight",
        action="store_true",
        help="Render charts and check cluster prerequisites without installing",
    )
    mode.add_argument(
        "--rotate-agent-trace-token",
        action="store_true",
        help="Rotate the agent trace writer token: emit a new bounded token, update the Secret, restart the gateway Deployment/StatefulSet and wait until ready. Active supervisors retain the old token; check renewal or restart/recreate sandboxes before expiry. Does not delete sandboxes.",
    )
    parser.add_argument(
        "--gateway-chart-directory",
        type=Path,
        help="Local source chart for --check only",
    )
    parser.add_argument(
        "--dashboard-chart-directory",
        type=Path,
        help="Local source chart for --check only",
    )
    parser.add_argument(
        "--adopt-existing",
        action="store_true",
        help="Adopt an existing installer state ConfigMap and gateway key "
        "material in a namespace this installer did not create",
    )
    parser.add_argument(
        "--timeout", default="10m", help="Helm/controller wait timeout (default: 10m)"
    )
    args = parser.parse_args()
    require(
        args.check
        or not (args.gateway_chart_directory or args.dashboard_chart_directory),
        "Local source charts are only supported with --check; install versioned OCI artifacts",
    )
    require(
        args.apps_domain is None or args.check,
        "--apps-domain is only supported with --check",
    )
    require(
        re.fullmatch(r"[1-9][0-9]*[smh]", args.timeout),
        "Timeout must be a positive duration such as 10m",
    )
    required_tools = (
        ["helm"]
        if args.check
        else ["kubectl"]
        if args.rotate_agent_trace_token
        else ["helm", "kubectl"]
    )
    for tool in required_tools:
        require(shutil.which(tool), f"Required tool not found: {tool}")
    config = load_config(args.config.resolve(), args.namespace)
    installer = Installer(
        config,
        args.timeout,
        args.context,
        args.config.resolve().parent,
        adopt_existing=args.adopt_existing,
    )
    if args.rotate_agent_trace_token:
        # Rotate the bounded writer token and restart the gateway workload.
        os.umask(0o077)
        agent_telemetry.rotate_agent_trace_token(installer)
        return
    placeholders = resolve_main_hosts(
        config, args.check, args.apps_domain, installer.apps_domain
    )
    if placeholders:
        print(
            colorize(
                "Note: the rendered hosts are derived from "
                f"{PLACEHOLDER_APPS_DOMAIN} for this offline check; the install "
                "derives them from the cluster ingress domain, or pass "
                "--apps-domain.",
                "33",
            ),
            flush=True,
        )
    os.umask(0o077)
    total_steps = 1 if args.check else 2 if args.preflight else 3
    step(1, total_steps, "Rendering the gateway and dashboard charts")
    # --check renders a structural template with configured/default values,
    # without touching Kubernetes. During install, the installer validates the
    # managed MLflow Service and bootstraps its experiment before the final render.
    check_overlay = None
    if (
        args.check
        and telemetry_enabled(config) is not False
        and gateway_supports_agent_relay(config)
    ):
        check_overlay = agent_telemetry.fake_telemetry_values(
            config["gateway"]["telemetry"]["agent"]
        )
    # Structural render for validation (Phase 1). Final values are generated in
    # Installer.install after preflight and namespace/state creation.
    _gateway_render, _dashboard_render = chart_values(config, check_overlay)
    with tempfile.TemporaryDirectory(prefix="openshell-install-") as temporary:
        root = Path(temporary)
        charts, files, unpinned = [], [], set()
        for index, (name, values, local) in enumerate(
            zip(
                ("gateway", "dashboard"),
                (_gateway_render, _dashboard_render),
                (args.gateway_chart_directory, args.dashboard_chart_directory),
                strict=True,
            )
        ):
            if local:
                chart = local.resolve()
                require((chart / "Chart.yaml").is_file(), f"Missing chart: {chart}")
                # Source charts carry 0.0.0; render with the requested release image tag.
                values.setdefault("global", {})["image"] = {
                    "tag": config[name]["version"]
                }
            else:
                destination = root / name
                destination.mkdir()
                installer.run(
                    [
                        "helm",
                        "pull",
                        config[name]["chart"],
                        "--version",
                        config[name]["version"],
                        "--destination",
                        str(destination),
                    ]
                )
                packages = list(destination.glob("*.tgz"))
                require(len(packages) == 1, f"Expected one downloaded {name} chart")
                chart = packages[0]
            value_file = root / f"{name}.json"
            value_file.write_text(json.dumps(values))
            release = ("openshell", "openshell-dashboard")[index]
            manifest = installer.run(
                [
                    "helm",
                    "template",
                    release,
                    str(chart),
                    "--namespace",
                    config["namespace"],
                    "--values",
                    str(value_file),
                    "--api-versions",
                    "route.openshift.io/v1",
                    "--api-versions",
                    "agents.x-k8s.io/v1beta1",
                ]
            )
            if name == "dashboard":
                warn_if_dashboard_user_role_missing(
                    manifest, config["oidc"]["user_role"], config[name]["version"]
                )
            unpinned.update(unpinned_images(manifest))
            charts.append(chart)
            files.append(value_file)
        print(
            f"{colorize('Both charts rendered successfully.', '32')} "
            "This does not verify cluster or API compatibility.",
            flush=True,
        )
        warn_if_images_unpinned(sorted(unpinned))
        if args.preflight:
            step(2, total_steps, "Running cluster preflight")
            installer.preflight()
            print(
                colorize(
                    "Cluster preflight passed; no installation resources were changed.",
                    "32",
                ),
                flush=True,
            )
        elif not args.check:
            installer.install(charts, files, total_steps)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, KeyError, TypeError) as error:
        stopped = colorize("Installation stopped:", "1;31", sys.stderr)
        print(
            f"{stopped} {error}\nCluster resources were not rolled back or deleted.",
            file=sys.stderr,
        )
        sys.exit(1)
