# SPDX-FileCopyrightText: Copyright (c) 2026 OpenShell contributors
# SPDX-License-Identifier: Apache-2.0
# /// script
# requires-python = ">=3.12"
# dependencies = ["PyYAML==6.0.3"]
# ///
"""Behavioral tests with a simulated cluster; no network or cluster access."""

import base64
import contextlib
import copy
import importlib.util
import io
import json
import re
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location(
    "installer", Path(__file__).with_name("install.py")
)
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)
agent_telemetry = installer.agent_telemetry


def configuration(with_hosts=True):
    config_path = (
        Path(__file__).with_name("config-examples") / "config.example-sqlite.json"
    )
    config = json.loads(config_path.read_text())
    if with_hosts:
        # Keep the existing suite deterministic; the examples omit these.
        config["gateway"]["host"] = "gateway-openshell-team.apps.example.com"
        config["dashboard"]["host"] = "dashboard-openshell-team.apps.example.com"
    config["gateway"]["version"] = "0.1.6-rhaiv.3"
    config["dashboard"]["version"] = "0.1.7"
    for section in ("gateway", "dashboard"):
        for image in config[section].get("images", {}).values():
            if "digest" in image:
                image["digest"] = f"sha256:{'a' * 64}"
    config["oidc"].pop("client_secret_file")
    return config


class FakeCluster(installer.Installer):
    def __init__(self, config):
        super().__init__(config, "10m", "test-context")
        self.objects = {
            ("crd", "sandboxes.agents.x-k8s.io"): {
                "spec": {"versions": [{"name": "v1beta1", "served": True}]}
            },
            ("ingresses.config.openshift.io", "cluster"): {
                "spec": {"domain": "apps.test.example.com"}
            },
            ("namespace", "redhat-ods-applications"): {
                "metadata": {"name": "redhat-ods-applications"}
            },
        }
        self.calls = []
        self.releases = []
        self.manifests = {}
        self.fail_dashboard = False
        self.omit_gateway_tls_secret = False
        self.storage = [
            {
                "metadata": {
                    "name": "block",
                    "annotations": {
                        "storageclass.kubernetes.io/is-default-class": "true"
                    },
                }
            }
        ]
        self.other_states = []
        self.denied_permission = None
        self.service_account_uid_counter = 0
        self.nodes = [
            {
                "status": {
                    "nodeInfo": {"architecture": "amd64", "kernelVersion": "6.1.0"}
                }
            }
        ]

    def run(self, args, payload=None):
        self.calls.append((args, payload))
        if "can-i" in args:
            denied = self.denied_permission
            denied = (
                all(part in args for part in denied)
                if isinstance(denied, tuple)
                else denied in args
            )
            return "no" if self.denied_permission and denied else "yes"
        if (
            args[0] == "kubectl"
            and "-n" in args
            and "get" in args
            and ("namespace", args[args.index("-n") + 1]) not in self.objects
        ):
            raise RuntimeError("namespace not found")
        if "storageclasses" in args:
            return json.dumps({"items": self.storage})
        if "nodes" in args:
            return json.dumps({"items": self.nodes})
        if "--all-namespaces" in args:
            return json.dumps({"items": self.other_states})
        if args[:2] == ["helm", "pull"]:
            destination = Path(args[args.index("--destination") + 1])
            (destination / "chart.tgz").write_bytes(b"fake")
            return ""
        if args[:2] == ["helm", "list"]:
            offset = int(args[args.index("--offset") + 1])
            return json.dumps(self.releases[offset : offset + 256])
        if args[:3] == ["helm", "get", "manifest"]:
            return self.manifests.get(args[3], "")
        if args[:2] == ["helm", "upgrade"]:
            if self.fail_dashboard and "openshell-dashboard" in args:
                raise RuntimeError("dashboard failed")
            if args[3] == "openshell":
                workload_kind = agent_telemetry.gateway_workload_kind(self)
                self.objects[(workload_kind, "openshell")] = {
                    "metadata": {"name": "openshell"}
                }
            if args[3] == "openshell" and self.omit_gateway_tls_secret:
                self.objects.pop(("secret", "openshell-client-tls"), None)
            else:
                self.objects[("secret", "openshell-client-tls")] = {
                    "data": {"ca.crt": "Y2E="}
                }
            self.objects[("route", args[3])] = {
                "status": {
                    "ingress": [
                        {"conditions": [{"type": "Admitted", "status": "True"}]}
                    ]
                }
            }
            if not any(r["name"] == args[3] for r in self.releases):
                self.releases.append(
                    {
                        "name": args[3],
                        "chart": "helm-chart-0.1.3"
                        if args[3] == "openshell"
                        else "openshell-dashboard-0.1.0",
                    }
                )
        elif "create" in args and "token" in args:
            # TokenRequest: simulate the bounded identity claims from Kubernetes.
            service_account_name = args[args.index("token") + 1]
            service_account = self.objects.get(
                ("serviceaccount", service_account_name), {}
            )
            service_account_uid = (service_account.get("metadata") or {}).get("uid", "")
            _duration = args[args.index("--duration") + 1]
            _seconds = {"1h": 3600, "24h": 24 * 3600}[_duration]
            _exp = int(time.time()) + _seconds
            _payload = (
                base64.urlsafe_b64encode(
                    json.dumps(
                        {
                            "exp": _exp,
                            "sub": f"system:serviceaccount:{self.ns}:{service_account_name}",
                            "kubernetes.io": {
                                "namespace": self.ns,
                                "serviceaccount": {
                                    "name": service_account_name,
                                    "uid": service_account_uid,
                                },
                            },
                        }
                    ).encode()
                )
                .decode()
                .rstrip("=")
            )
            return f"eyJhbGciOiJSUzI1NiJ9.{_payload}.fake-signature"
        elif "apply" in args and payload:
            resource = json.loads(payload)
            key = (resource["kind"].lower(), resource["metadata"]["name"])
            if key[0] == "serviceaccount":
                metadata = resource["metadata"]
                existing = self.objects.get(key, {}).get("metadata", {})
                if existing.get("uid"):
                    metadata["uid"] = existing["uid"]
                elif not metadata.get("uid"):
                    self.service_account_uid_counter += 1
                    metadata["uid"] = (
                        f"fake-service-account-{self.service_account_uid_counter}"
                    )
            if key == ("secret", agent_telemetry.HEADERS_SECRET):
                existing = self.objects.get(key, {}).get("metadata", {})
                metadata = resource["metadata"]
                metadata["resourceVersion"] = str(
                    int(existing.get("resourceVersion", "0")) + 1
                )
            if key[0] == "lease":
                resource["metadata"]["resourceVersion"] = "1"
            self.objects[key] = resource
        elif "patch" in args:
            p_idx = args.index("patch")
            kind, name = args[p_idx + 1 : p_idx + 3]
            obj = self.objects.get((kind.lower(), name))
            if "--type=json" in args and payload:
                for operation in json.loads(payload):
                    path = operation["path"]
                    if operation["op"] == "test":
                        actual = (
                            obj.get("metadata", {}).get("resourceVersion")
                            if path == "/metadata/resourceVersion"
                            else obj.get("spec", {}).get("holderIdentity")
                            if path == "/spec/holderIdentity"
                            else obj.get("data", {}).get("headers")
                        )
                        if actual != operation["value"]:
                            raise RuntimeError(
                                "kubectl patch failed: resourceVersion conflict"
                            )
                    elif operation["op"] == "replace" and path == "/data/headers":
                        obj.setdefault("data", {})["headers"] = operation["value"]
                    elif operation["op"] == "replace" and path == "/spec":
                        obj["spec"] = operation["value"]
                obj.setdefault("metadata", {})["resourceVersion"] = str(
                    int(obj["metadata"].get("resourceVersion", "0")) + 1
                )
            elif obj is not None:
                patch_data = json.loads(args[args.index("-p") + 1])
                obj.setdefault("data", {}).update(patch_data.get("data", {}))
            return ""
        elif "delete" in args:
            d_idx = args.index("delete")
            kind, name = args[d_idx + 1 : d_idx + 3]
            self.objects.pop((kind.lower(), name), None)
            return ""
        elif "rollout" in args and ("restart" in args or "status" in args):
            return ""
        elif "get" in args and "--raw" not in args:
            start = args.index("get")
            obj = self.objects.get(tuple(args[start + 1 : start + 3]))
            return json.dumps(obj) if obj is not None else ""
        elif "create" in args:
            obj = json.loads(payload)
            key = (obj["kind"].lower(), obj["metadata"]["name"])
            if key in self.objects:
                raise RuntimeError("already exists")
            if key[0] == "lease":
                obj["metadata"]["resourceVersion"] = "1"
            # Simulate the OpenShift service CA injector.
            if key == ("configmap", "openshell-agent-trace-ca"):
                obj.setdefault("data", {})["service-ca.crt"] = (
                    "-----BEGIN CERTIFICATE-----\nfake-ca-bundle\n-----END CERTIFICATE-----\n"
                )
            self.objects[key] = obj
        return ""


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = configuration()
        self.mlflow_experiments = {}
        self.mlflow_requests = []
        self.mlflow_error_status = None
        port_forward_patch = patch.object(
            agent_telemetry,
            "_port_forward",
            return_value=contextlib.nullcontext(43123),
        )
        self.mlflow_request_patch = patch.object(
            agent_telemetry,
            "_mlflow_request",
            side_effect=self.fake_mlflow_request,
        )
        port_forward_patch.start()
        self.mlflow_request_patch.start()
        self.addCleanup(port_forward_patch.stop)
        self.addCleanup(self.mlflow_request_patch.stop)

    def load(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        return installer.load_config(path)

    @staticmethod
    def token_with_expiry(token, expiry):
        header, _, signature = token.split(".")
        claims = agent_telemetry._token_claims(token)
        claims["exp"] = expiry
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
        return f"{header}.{payload.rstrip('=')}.{signature}"

    def cluster(self):
        secret = self.root / "client.txt"
        secret.write_text("a-secret-that-must-not-appear-in-argv\n")
        config = copy.deepcopy(self.config)
        config["oidc"]["client_secret_file"] = str(secret)
        config["gateway"].setdefault("telemetry", {}).setdefault(
            "agent", {}
        ).setdefault("enabled", False)
        path = self.root / "config.json"
        path.write_text(json.dumps(config))
        return FakeCluster(installer.load_config(path))

    def database_config(self, mode="postgresql", uri=None):
        if mode == "postgresql":
            value = (
                uri
                if uri is not None
                else "postgresql://openshell:secret@db.example.com:5432/openshell"
            )
            (self.root / "gateway-db-uri.txt").write_text(value + "\n")
        self.config["gateway"]["database"] = {"mode": mode}
        if mode == "postgresql":
            self.config["gateway"]["database"]["uri_file"] = "gateway-db-uri.txt"
        return self.config

    def test_rejects_unpinned_versions_and_unknown_keys(self):
        for version in (
            "latest",
            "0.0.0",
            "01.2.3",
            "1.2.3-01",
            ">=0.1.0",
            "REPLACE_ME",
        ):
            with self.subTest(version=version):
                self.config["gateway"]["version"] = version
                with self.assertRaises(ValueError):
                    self.load()
        self.config = configuration()
        self.config["oidc"]["client_secret"] = "never-inline"
        with self.assertRaisesRegex(ValueError, "Unknown"):
            self.load()

    def test_pinned_downstream_and_new_release_versions(self):
        for version in ("0.0.0-dev.e7fdd6b", "0.2.1", "1.2.3+rhaiv.5"):
            self.config["gateway"]["version"] = version
            self.assertEqual(self.load()["gateway"]["version"], version)

    def test_rejects_invalid_image_digests(self):
        for section, component in (
            ("gateway", "gateway"),
            ("gateway", "supervisor"),
            ("gateway", "sandboxRuntime"),
            ("gateway", "sandbox"),
            ("dashboard", "dashboard"),
        ):
            with self.subTest(section=section, component=component):
                self.config[section]["images"].setdefault(component, {})["digest"] = (
                    "REPLACE_WITH_VERIFIED_IMAGE_DIGEST"
                )
                with self.assertRaisesRegex(ValueError, "digest must be sha256"):
                    self.load()
                self.config = configuration()
        for digest in (
            "sha256:abc123",
            f"sha256:{'g' * 64}",
            f"sha256:{'A' * 64}",
            f"sha512:{'a' * 64}",
        ):
            with self.subTest(digest=digest):
                self.config["gateway"]["images"]["gateway"]["digest"] = digest
                with self.assertRaisesRegex(ValueError, "digest must be sha256"):
                    self.load()

    def test_empty_image_digest_is_accepted_and_passed_to_chart_values(self):
        image = self.config["gateway"]["images"]["gateway"]
        image["digest"] = ""
        image["tag"] = "v0.1.3-rhaiv.3"
        gateway, _ = installer.chart_values(self.load())
        self.assertEqual(gateway["gateway"]["image"], image)

    def test_dashboard_role_warning_uses_rendered_chart_capability(self):
        def manifest(role=None):
            env = [{"name": "ADMIN_ROLE", "value": "openshell-admin"}]
            if role is not None:
                env.append({"name": "USER_ROLE", "value": role})
            return json.dumps(
                {
                    "kind": "Deployment",
                    "spec": {"template": {"spec": {"containers": [{"env": env}]}}},
                }
            )

        for version in ("0.1.1", "0.0.0-dev.03995be"):
            with self.subTest(version=version):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    installer.warn_if_dashboard_user_role_missing(
                        manifest(), "openshell-user", version
                    )
                self.assertIn(version, stderr.getvalue())
                self.assertIn(
                    "did not render USER_ROLE='openshell-user'", stderr.getvalue()
                )

        for version in ("0.1.2", "0.0.0-dev.e7fdd6b"):
            with self.subTest(version=version):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    installer.warn_if_dashboard_user_role_missing(
                        manifest("openshell-user"), "openshell-user", version
                    )
                self.assertEqual(stderr.getvalue(), "")

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            installer.warn_if_dashboard_user_role_missing(manifest(), "user", "0.1.1")
        self.assertEqual(stderr.getvalue(), "")

    def test_yaml_overlays_merge_in_order_and_preserve_managed_values(self):
        (self.root / "base.yaml").write_text(
            "resources:\n  requests:\n    cpu: 100m\n    memory: 256Mi\n"
        )
        (self.root / "site.yaml").write_text(
            "resources:\n  requests:\n    cpu: 200m\nimagePullSecrets:\n  - name: registry-creds\n"
        )
        self.config["gateway"]["values_files"] = ["base.yaml", "site.yaml"]
        self.config["oidc"]["scope"] = "openid email profile offline_access"
        gateway, dashboard = installer.chart_values(self.load())
        self.assertEqual(
            gateway["resources"]["requests"], {"cpu": "200m", "memory": "256Mi"}
        )
        self.assertEqual(gateway["imagePullSecrets"], [{"name": "registry-creds"}])
        self.assertEqual(
            gateway["server"]["sandboxNamespace"], self.config["namespace"]
        )
        self.assertEqual(
            dashboard["oidc"]["scope"], "openid email profile offline_access"
        )

    def test_overlays_cannot_replace_authentication_or_namespace_contract(self):
        for name, overlay in (
            ("gateway", "server:\n  auth:\n    allowUnauthenticatedUsers: true"),
            ("gateway", "server: null"),
            ("gateway", "fullnameOverride: foreign"),
            ("dashboard", "authProxy:\n  extraArgs: [--skip-auth-regex=.*]"),
            ("dashboard", "networkPolicy:\n  enabled: false"),
            ("dashboard", "oidc:\n  existingSecret: foreign"),
        ):
            with self.subTest(overlay=overlay):
                self.config = configuration()
                (self.root / "site.yaml").write_text(overlay)
                self.config[name]["values_files"] = ["site.yaml"]
                with self.assertRaises(ValueError):
                    self.load()

    def test_scope_and_system_namespace_validation(self):
        for scope in (None, [], "profile email", "openid\nemail"):
            self.config["oidc"]["scope"] = scope
            with self.assertRaises(ValueError):
                self.load()
        self.config = configuration()
        for ns in ("default", "openshift", "openshift-ingress", "kube-system"):
            self.config["namespace"] = ns
            with self.assertRaisesRegex(ValueError, "system namespace"):
                self.load()

    def test_preflight_storage_and_permissions_fail_before_mutation(self):
        for issue in ("storage", "permission", "workspace-storage"):
            cluster = self.cluster()
            if issue == "storage":
                cluster.storage = []
            elif issue == "permission":
                cluster.denied_permission = "deployments.apps"
            else:
                cluster.config["gateway"]["values"] = {
                    "server": {"workspaceStorageClass": "missing"}
                }
            with self.subTest(issue=issue), self.assertRaises(ValueError):
                cluster.install([], [])
            self.assertFalse(
                any(
                    "create" in args and "can-i" not in args
                    for args, _ in cluster.calls
                )
            )
            self.assertFalse(
                any(args[:2] == ["helm", "upgrade"] for args, _ in cluster.calls)
            )

    def test_postgresql_is_the_default_and_renders_a_deployment(self):
        (self.root / installer.DB_URI_FILE).write_text(
            "postgresql://openshell:secret@db.example.com:5432/openshell\n"
        )
        self.config["gateway"].pop("database")
        config = self.load()
        self.assertEqual(config["gateway"]["database"]["mode"], "postgresql")
        self.assertEqual(
            config["gateway"]["database"]["uri_file"],
            # load_config() resolves the path, which differs from the TMPDIR
            # alias on macOS (/var/folders -> /private/var/folders).
            str((self.root / installer.DB_URI_FILE).resolve()),
        )
        gateway, _ = installer.chart_values(config)
        self.assertEqual(gateway["workload"], {"kind": "deployment"})
        self.assertEqual(gateway["server"]["externalDbSecret"], installer.DB_SECRET)
        self.assertNotIn("dbUrl", gateway["server"])
        self.assertEqual(gateway["replicaCount"], 1)

    def test_sqlite_mode_keeps_chart_defaults_and_needs_no_uri_file(self):
        config = self.load()
        self.assertEqual(config["gateway"]["database"], {"mode": "sqlite"})
        gateway, _ = installer.chart_values(config)
        self.assertNotIn("workload", gateway)
        self.assertNotIn("externalDbSecret", gateway["server"])
        cluster = self.cluster()
        self.assertIsNone(cluster.database_uri())
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.assertNotIn(("secret", installer.DB_SECRET), cluster.objects)

    def test_database_configuration_validation(self):
        (self.root / installer.DB_URI_FILE).write_text(
            "postgresql://openshell:secret@db.example.com:5432/openshell\n"
        )
        cases = (
            ({"mode": "mysql"}, "must be sqlite or postgresql"),
            (
                {"mode": "sqlite", "uri_file": installer.DB_URI_FILE},
                "only valid for postgresql",
            ),
            (
                {
                    "mode": "postgresql",
                    "uri": "postgresql://openshell:secret@db.example.com/db",
                },
                "Unknown configuration fields",
            ),
            (
                {"mode": "postgresql", "uri_file": "missing.txt"},
                "Missing or empty",
            ),
            ({"mode": None}, "must be sqlite or postgresql"),
        )
        for database, message in cases:
            with self.subTest(database=database):
                self.config = configuration()
                self.config["gateway"]["database"] = database
                with self.assertRaisesRegex(ValueError, message):
                    self.load()
        # `database` is optional for gateway alone; keep it rejected elsewhere.
        with self.subTest(database="dashboard"):
            self.config = configuration()
            self.config["dashboard"]["database"] = {"mode": "sqlite"}
            with self.assertRaisesRegex(ValueError, "Unknown configuration fields"):
                self.load()

    def test_database_uri_validation(self):
        accepted = (
            "postgres://openshell:secret@db.example.com:5432/openshell",
            "postgresql://openshell:secret@db.example.com/openshell?sslmode=require",
        )
        url_error = "must be a postgresql:// or postgres:// URL with a host"
        rejected = {
            "mysql://openshell:secret@db.example.com/openshell": url_error,
            "": "contains no URI",
            "\n": "contains no URI",
            "postgresql://openshell:secret@db.example.com/openshell#fragment": url_error,
            "postgresql://openshell:sécrét@db.example.com/openshell": "must be ASCII",
            "postgresql:///openshell": url_error,
            "postgresql://": url_error,
            "postgresql://[::1/openshell": url_error,
            "postgresql://openshell:secret@db.example.com/openshell\nsecond line": (
                "must be a single line"
            ),
            "postgresql://openshell:secret@db.example.com/openshell\rsecond": (
                "must be a single line"
            ),
            "postgresql://openshell:secret@db.example.com/openshell\tsecond": (
                "must be a single line"
            ),
        }
        for uri in accepted:
            with self.subTest(uri=uri):
                self.config = configuration()
                self.database_config(uri=uri)
                self.assertEqual(self.cluster().database_uri(), uri.encode())
        # --check renders charts without calling preflight, so load_config must
        # reject a bad URI before the install would.
        for uri, message in rejected.items():
            with self.subTest(uri=uri):
                self.config = configuration()
                self.database_config(uri=uri)
                with self.assertRaisesRegex(ValueError, re.escape(message)):
                    self.load()
        # The file can change between load and install; the install path
        # validates it again.
        self.config = configuration()
        self.database_config()
        cluster = self.cluster()
        uri_path = Path(cluster.config["gateway"]["database"]["uri_file"])
        for uri, message in rejected.items():
            with self.subTest(phase="install", uri=uri):
                uri_path.write_text(uri)
                with self.assertRaisesRegex(ValueError, re.escape(message)):
                    cluster.database_uri()

    def test_database_secret_is_stdin_only_and_rotation_is_explicit(self):
        self.database_config()
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {}}
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        secret = cluster.objects[("secret", installer.DB_SECRET)]
        uri = "postgresql://openshell:secret@db.example.com:5432/openshell"
        self.assertEqual(base64.b64decode(secret["data"]["uri"]), uri.encode())
        self.assertEqual(
            secret["metadata"]["labels"][installer.OWNER], installer.OWNER_VALUE
        )
        self.assertEqual(
            cluster.objects[("configmap", installer.INSTALL_STATE)]["data"][
                "database-mode"
            ],
            "postgresql",
        )
        for args, _payload in cluster.calls:
            self.assertNotIn("openshell:secret", " ".join(args))
            self.assertNotIn("db.example.com", " ".join(args))

        cluster.calls.clear()
        cluster.adopt_existing = True
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.assertFalse(
            any("create" in args and "can-i" not in args for args, _ in cluster.calls)
        )

        Path(cluster.config["gateway"]["database"]["uri_file"]).write_text(
            "postgresql://openshell:other@db.example.com:5432/openshell\n"
        )
        before = copy.deepcopy(cluster.objects)
        with self.assertRaisesRegex(ValueError, "differs"):
            cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.assertEqual(cluster.objects, before)

    def test_existing_database_secret_without_uri_key_is_rejected(self):
        self.database_config()
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {}}
        cluster.objects[("secret", installer.DB_SECRET)] = {"data": {}}
        before = copy.deepcopy(cluster.objects)
        with self.assertRaisesRegex(ValueError, "missing the uri key"):
            cluster.preflight()
        self.assertEqual(cluster.objects, before)

    def test_postgresql_install_into_new_namespace_creates_the_secret(self):
        self.database_config()
        cluster = self.cluster()
        output = io.StringIO()
        with redirect_stdout(output):
            cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        secret = cluster.objects[("secret", installer.DB_SECRET)]
        self.assertEqual(
            base64.b64decode(secret["data"]["uri"]),
            b"postgresql://openshell:secret@db.example.com:5432/openshell",
        )
        self.assertEqual(
            secret["metadata"]["labels"][installer.OWNER], installer.OWNER_VALUE
        )
        self.assertEqual(output.getvalue().count("Database:"), 1)

    def test_postgresql_storage_requirements(self):
        self.database_config()
        cluster = self.cluster()
        cluster.storage = []
        with self.assertRaisesRegex(ValueError, "workspaceStorageClass"):
            cluster.preflight()
        cluster.config["gateway"]["values"] = {
            "server": {"workspaceStorageClass": "nfs"}
        }
        cluster.storage = [{"metadata": {"name": "nfs"}}]
        cluster.preflight()

        self.config = configuration()
        cluster = self.cluster()
        cluster.config["gateway"]["values"] = {
            "server": {"workspaceStorageClass": "nfs"}
        }
        cluster.storage = [{"metadata": {"name": "nfs"}}]
        with self.assertRaisesRegex(ValueError, "SQLite"):
            cluster.preflight()

    def test_postgresql_preflight_reports_storage_class_without_explaining(self):
        self.database_config()
        cluster = self.cluster()
        output = io.StringIO()
        with redirect_stdout(output):
            cluster.cluster_checks(None)
        self.assertIn("Default StorageClass: block\n", output.getvalue())
        self.assertNotIn("workspace", output.getvalue().lower())

        cluster.storage = [{"metadata": {"name": "custom"}}]
        cluster.config["gateway"]["values"] = {
            "server": {"workspaceStorageClass": "custom"}
        }
        output = io.StringIO()
        with redirect_stdout(output):
            cluster.cluster_checks(None)
        self.assertIn("Default StorageClass: none\n", output.getvalue())
        self.assertIn("server.workspaceStorageClass: custom", output.getvalue())

    def test_database_state_blocks_switching(self):
        cluster = self.cluster()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.database_config()
        cluster.config = self.load()
        with self.assertRaisesRegex(ValueError, "Database backend differs"):
            cluster.preflight()

    def test_incomplete_installer_state_is_rejected(self):
        # State without the full identity (for example from a pre-release
        # installer) must not pass as a match: a missing database-mode would
        # otherwise let a rerun switch backends without the guard.
        self.config["gateway"].pop("database")
        (self.root / installer.DB_URI_FILE).write_text(
            "postgresql://openshell:secret@db.example.com:5432/openshell\n"
        )
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {
            "metadata": {"labels": {installer.OWNER: installer.OWNER_VALUE}}
        }
        cluster.objects[("configmap", installer.INSTALL_STATE)] = {
            "metadata": {"labels": {installer.OWNER: installer.OWNER_VALUE}},
            "data": {"gateway-host": cluster.config["gateway"]["host"]},
        }
        before = copy.deepcopy(cluster.objects)
        with self.assertRaisesRegex(ValueError, "does not record database-mode"):
            cluster.preflight()
        self.assertEqual(cluster.objects, before)
        for key in cluster.identity_state():
            if key == "gateway-host":
                continue  # checked earlier, as the hostname guard
            data = cluster.identity_state()
            del data[key]
            cluster.objects[("configmap", installer.INSTALL_STATE)]["data"] = data
            before = copy.deepcopy(cluster.objects)
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(ValueError, f"does not record {key}"),
            ):
                cluster.preflight()
            self.assertEqual(cluster.objects, before)

    def test_database_preflight_reports_without_creating_the_secret(self):
        self.database_config()
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {}}
        output = io.StringIO()
        with redirect_stdout(output):
            cluster.preflight()
        self.assertIn("will be created", output.getvalue())
        self.assertNotIn(("secret", installer.DB_SECRET), cluster.objects)

    def test_cross_namespace_identity_reuse_is_rejected(self):
        for field in ("oidc-audience", "oidc-client-id"):
            cluster = self.cluster()
            other = {
                **cluster.identity_state(),
                "oidc-audience": "other-api",
                "oidc-client-id": "other-browser",
            }
            other[field] = cluster.identity_state()[field]
            cluster.other_states = [
                {
                    "metadata": {"name": installer.INSTALL_STATE, "namespace": "other"},
                    "data": other,
                }
            ]
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValueError, "distinct per-gateway"),
            ):
                cluster.preflight()
        cluster.other_states[0]["data"]["oidc-issuer"] = (
            "https://another-issuer.example"
        )
        cluster.preflight()

    def test_identity_change_requires_migration(self):
        cluster = self.cluster()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        cluster.config["oidc"]["audience"] = "different-api"
        with self.assertRaisesRegex(ValueError, "identity.*changed"):
            cluster.preflight()

    def test_uninstalled_other_release_history_does_not_block_install(self):
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {}}
        cluster.releases = [
            {
                "name": "retired-gateway",
                "chart": "helm-chart-0.1.3",
                "status": "uninstalled",
            }
        ]
        cluster.manifests["retired-gateway"] = self.gateway_manifest()
        cluster.preflight()
        self.assertFalse(
            any(args[:3] == ["helm", "get", "manifest"] for args, _ in cluster.calls)
        )
        cluster.objects[("secret", "openshell-server-tls")] = {"data": {}}
        with self.assertRaisesRegex(ValueError, "--adopt-existing"):
            cluster.preflight()

    def test_preflight_rejects_credential_drift_without_changing_state(self):
        cluster = self.cluster()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        before = copy.deepcopy(cluster.objects)
        Path(cluster.config["oidc"]["client_secret_file"]).write_text("changed")
        cluster.calls.clear()
        with self.assertRaisesRegex(ValueError, "rotate"):
            cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.assertEqual(cluster.objects, before)
        self.assertFalse(
            any("patch" in args and "can-i" not in args for args, _ in cluster.calls)
        )

    def test_preflight_mode_renders_and_checks_without_installing(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))

        def run(_instance, args, payload=None):
            self.assertIsNone(payload)
            if args[:2] == ["helm", "pull"]:
                (Path(args[args.index("--destination") + 1]) / "chart.tgz").write_bytes(
                    b"fake"
                )
            return ""

        output = io.StringIO()
        with (
            patch("sys.argv", ["install.py", "--config", str(path), "--preflight"]),
            patch.object(installer.shutil, "which", return_value="tool"),
            patch.object(installer.Installer, "run", run),
            patch.object(installer.Installer, "preflight") as preflight,
            patch.object(installer.Installer, "install") as install,
            redirect_stdout(output),
        ):
            installer.main()
        preflight.assert_called_once()
        install.assert_not_called()
        self.assertIn("Step 2/2: Running cluster preflight", output.getvalue())
        self.assertIn(
            "Cluster preflight passed; no installation resources were changed.",
            output.getvalue(),
        )

    def test_rejects_invalid_oidc_and_namespace(self):
        for section, key, value in (
            ("oidc", "issuer", "http://issuer.example"),
            ("oidc", "issuer", "https://user:password@issuer.example"),
            ("oidc", "audience", configuration()["oidc"]["client_id"]),
            ("oidc", "allowed_roles", ["admin"]),
            ("gateway", "host", "gateway..example"),
        ):
            self.config = configuration()
            self.config[section][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.load()
        self.config = configuration()
        self.config["namespace"] = "openshell/another"
        with self.assertRaises(ValueError):
            self.load()

    def test_generated_connection_and_identity_contract(self):
        gateway, dashboard = installer.chart_values(self.load())
        self.assertIn(
            "openshell.openshell-team.svc.cluster.local",
            gateway["pkiInitJob"]["serverDnsNames"],
        )
        self.assertEqual(
            dashboard["gateway"]["url"],
            "grpcs://openshell.openshell-team.svc.cluster.local:8080",
        )
        self.assertEqual(
            gateway["server"]["oidc"]["issuer"], dashboard["oidc"]["issuer"]
        )
        # The dashboard decides who is entitled from the same two role names
        # the gateway enforces.
        for role in ("adminRole", "userRole"):
            self.assertEqual(dashboard["oidc"][role], gateway["server"]["oidc"][role])
        self.assertFalse(gateway["server"]["tls"]["enableMtls"])
        self.assertIsNone(gateway["securityContext"]["runAsUser"])

    def test_image_overrides_project_into_chart_values(self):
        for name, component, digit in (
            ("gateway", "gateway", "a"),
            ("gateway", "supervisor", "b"),
            ("gateway", "sandboxRuntime", "c"),
            ("dashboard", "dashboard", "d"),
        ):
            self.config[name]["images"][component] = {
                "registry": "registry.example.com",
                "repository": f"team/{component.lower()}",
                "digest": f"sha256:{digit * 64}",
            }
        self.config["gateway"]["images"]["sandbox"] = {
            "repository": "team/base-sandbox",
            "tag": "24.04",
        }
        gateway, dashboard = installer.chart_values(self.load())
        for name, component, values in (
            ("gateway", "gateway", gateway),
            ("gateway", "supervisor", gateway),
            ("gateway", "sandboxRuntime", gateway),
            ("gateway", "sandbox", gateway),
            ("dashboard", "dashboard", dashboard),
        ):
            self.assertEqual(
                values[component]["image"], self.config[name]["images"][component]
            )

    def test_sandbox_image_rejects_registry(self):
        self.config["gateway"]["images"]["sandbox"] = {
            "registry": "registry.example.com",
            "repository": "team/base-sandbox",
        }
        with self.assertRaisesRegex(ValueError, "Unknown"):
            self.load()

    def test_existing_admin_namespace_preserves_metadata_and_targets_releases(self):
        self.config["namespace"] = "research-team"
        cluster = self.cluster()
        namespace = {
            "metadata": {
                "name": cluster.ns,
                "labels": {"team": "research"},
                "annotations": {"openshift.io/sa.scc.uid-range": "1000100000/10000"},
            },
            "status": {"phase": "Active"},
        }
        cluster.objects[("namespace", cluster.ns)] = copy.deepcopy(namespace)
        cluster.install(["gateway.tgz", "dashboard.tgz"], ["g.json", "d.json"])
        # The admin namespace carries no installer marker, so reruns adopt it.
        cluster.adopt_existing = True
        cluster.install(["gateway.tgz", "dashboard.tgz"], ["g.json", "d.json"])
        self.assertEqual(cluster.objects[("namespace", cluster.ns)], namespace)
        self.assertEqual(
            {r["name"] for r in cluster.releases}, {"openshell", "openshell-dashboard"}
        )
        for args, payload in cluster.calls:
            if args[:2] == ["helm", "upgrade"]:
                self.assertEqual(args[args.index("--namespace") + 1], "research-team")
            if "create" in args and "can-i" not in args:
                resource = json.loads(payload)
                self.assertNotEqual(resource["kind"], "Namespace")
                self.assertEqual(resource["metadata"]["namespace"], "research-team")
        gateway, dashboard = installer.chart_values(cluster.config)
        self.assertEqual(gateway["server"]["sandboxNamespace"], "research-team")
        self.assertIn(
            "openshell.research-team.svc", gateway["pkiInitJob"]["serverDnsNames"]
        )
        self.assertEqual(
            dashboard["gateway"]["url"],
            "grpcs://openshell.research-team.svc.cluster.local:8080",
        )

    def test_namespace_override_validated_and_config_namespace_optional_with_override(
        self,
    ):
        self.config.pop("namespace")
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        self.assertEqual(
            installer.load_config(path, "admin-project")["namespace"], "admin-project"
        )
        with self.assertRaisesRegex(ValueError, "Invalid namespace"):
            installer.load_config(path, "invalid/namespace")
        with self.assertRaisesRegex(ValueError, "namespace"):
            installer.load_config(path)

    def test_existing_gateway_or_foreign_release_rejected_before_mutation(self):
        for release in (
            {"name": "another-gateway", "chart": "helm-chart-0.1.3"},
            {"name": "openshell", "chart": "helm-chart-0.1.3"},
            {"name": "openshell-dashboard", "chart": "other-chart-1.0.0"},
        ):
            with self.subTest(release=release):
                cluster = self.cluster()
                cluster.objects[("namespace", cluster.ns)] = {"metadata": {}}
                cluster.releases = [release]
                with self.assertRaises(ValueError):
                    cluster.install([], [])
                self.assertFalse(
                    any(
                        ("create" in args and "can-i" not in args)
                        or args[:2] == ["helm", "upgrade"]
                        for args, _ in cluster.calls
                    )
                )

    @staticmethod
    def gateway_manifest(kind="StatefulSet", container=None):
        return json.dumps(
            {
                "apiVersion": "apps/v1",
                "kind": kind,
                "metadata": {"name": "renamed-gateway"},
                "spec": {
                    "replicas": 0,
                    "template": {
                        "spec": {
                            "containers": [
                                container
                                or {
                                    "name": "openshell-gateway",
                                    "image": "registry.example/custom/runtime:1.0",
                                }
                            ]
                        }
                    },
                },
            }
        )

    def test_repackaged_gateway_rejected_before_mutation(self):
        for kind, status in (("StatefulSet", "deployed"), ("Deployment", "failed")):
            with self.subTest(kind=kind, status=status):
                cluster = self.cluster()
                cluster.objects[("namespace", cluster.ns)] = {"metadata": {}}
                cluster.releases = [
                    {"name": "team-gateway", "chart": "custom-1.0.0", "status": status}
                ]
                cluster.manifests["team-gateway"] = self.gateway_manifest(kind)
                before = copy.deepcopy(cluster.objects)
                with self.assertRaisesRegex(ValueError, "one gateway per namespace"):
                    cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
                self.assertEqual(cluster.objects, before)
                self.assertFalse(
                    any(args[:2] == ["helm", "upgrade"] for args, _ in cluster.calls)
                )

    def test_gateway_executable_detected_with_renamed_container(self):
        cluster = self.cluster()
        cluster.manifests["custom"] = self.gateway_manifest(
            container={
                "name": "server",
                "command": ["/usr/local/bin/openshell-gateway"],
            }
        )
        self.assertTrue(cluster.release_has_gateway("custom"))

    def test_unrelated_release_with_workload_is_preserved(self):
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {}}
        cluster.releases = [{"name": "other-app", "chart": "custom-1.0.0"}]
        cluster.manifests["other-app"] = self.gateway_manifest(
            "Deployment", {"name": "web", "image": "registry.example/web:1.0"}
        )
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.assertIn("other-app", [release["name"] for release in cluster.releases])

    def test_invalid_release_manifest_stops_without_echoing_content(self):
        cluster = self.cluster()
        cluster.manifests["custom"] = "secret: [do-not-print-this"
        with self.assertRaisesRegex(ValueError, "Cannot inspect manifest") as caught:
            cluster.release_has_gateway("custom")
        self.assertNotIn("do-not-print-this", str(caught.exception))

    def test_conflict_on_later_release_page_is_detected(self):
        cluster = self.cluster()
        cluster.releases = [
            {"name": f"other-{i}", "chart": "unrelated-1.0.0"} for i in range(256)
        ]
        cluster.releases.append(
            {"name": "another-gateway", "chart": "helm-chart-0.1.3"}
        )
        with self.assertRaisesRegex(ValueError, "one gateway"):
            cluster.check_releases(managed=True)

    def test_terminating_namespace_is_rejected(self):
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {
            "metadata": {},
            "status": {"phase": "Terminating"},
        }
        with self.assertRaisesRegex(ValueError, "terminating"):
            cluster.install([], [])

    def test_preexisting_gateway_certificate_is_not_reused(self):
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {}}
        cluster.objects[("secret", "openshell-server-tls")] = {
            "data": {"tls.crt": "old"}
        }
        with self.assertRaisesRegex(ValueError, "--adopt-existing"):
            cluster.install([], [])

    def test_forged_installer_state_in_preexisting_namespace_requires_adoption(self):
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {}}
        cluster.objects[("configmap", installer.INSTALL_STATE)] = {
            "metadata": {"labels": {installer.OWNER: installer.OWNER_VALUE}},
            "data": cluster.identity_state(),
        }
        reusable = (*installer.PKI_SECRETS, installer.CREDENTIAL_KEK_SECRET)
        for name in reusable:
            cluster.objects[("secret", name)] = {"data": {"planted": "MQ=="}}
        before = copy.deepcopy(cluster.objects)
        with self.assertRaisesRegex(ValueError, "--adopt-existing") as raised:
            cluster.preflight()
        self.assertIn(f"configmap/{installer.INSTALL_STATE}", str(raised.exception))
        for name in reusable:
            self.assertIn(f"secret/{name}", str(raised.exception))
        self.assertEqual(cluster.objects, before)
        # The explicit flag is the administrator's assertion of ownership.
        cluster.adopt_existing = True
        cluster.preflight()

    def test_preexisting_dashboard_oidc_secret_alone_requires_adoption(self):
        # A planted cookie secret would otherwise be reused by the dashboard.
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {}}
        cluster.objects[("secret", installer.OIDC_SECRET)] = {
            "data": {"planted": "MQ=="}
        }
        before = copy.deepcopy(cluster.objects)
        with self.assertRaisesRegex(ValueError, "--adopt-existing") as raised:
            cluster.preflight()
        self.assertIn(f"secret/{installer.OIDC_SECRET}", str(raised.exception))
        self.assertEqual(cluster.objects, before)

    def test_preexisting_trace_ca_requires_namespace_adoption(self):
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {}}
        cluster.objects[("configmap", agent_telemetry.CA_CONFIGMAP)] = {
            "metadata": {
                "name": agent_telemetry.CA_CONFIGMAP,
                "labels": {installer.OWNER: installer.OWNER_VALUE},
                "annotations": {"service.beta.openshift.io/inject-cabundle": "true"},
            },
            "data": {"service-ca.crt": "planted certificate"},
        }

        with self.assertRaisesRegex(ValueError, "--adopt-existing"):
            cluster.preflight()

        cluster.adopt_existing = True
        cluster.preflight()

    def test_trace_cleanup_requires_the_same_namespace_adoption(self):
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {}}
        cluster.objects[("configmap", installer.INSTALL_STATE)] = {
            "metadata": {"labels": {installer.OWNER: installer.OWNER_VALUE}},
            "data": cluster.identity_state(),
        }
        cluster.objects[("configmap", agent_telemetry.CA_CONFIGMAP)] = {
            "metadata": {
                "name": agent_telemetry.CA_CONFIGMAP,
                "labels": {installer.OWNER: installer.OWNER_VALUE},
            }
        }

        with self.assertRaisesRegex(RuntimeError, "--adopt-existing"):
            agent_telemetry.cleanup_trace_resources(cluster)

        self.assertIn(("configmap", agent_telemetry.CA_CONFIGMAP), cluster.objects)
        cluster.adopt_existing = True
        agent_telemetry.cleanup_trace_resources(cluster)
        self.assertNotIn(("configmap", agent_telemetry.CA_CONFIGMAP), cluster.objects)

    def test_namespace_owner_label_grants_ownership_without_adoption(self):
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {
            "metadata": {"labels": {installer.OWNER: installer.OWNER_VALUE}}
        }
        cluster.objects[("configmap", installer.INSTALL_STATE)] = {
            "metadata": {"labels": {installer.OWNER: installer.OWNER_VALUE}},
            "data": cluster.identity_state(),
        }
        cluster.preflight()

    def test_namespace_annotation_does_not_grant_ownership(self):
        # Only the owner label on the Namespace proves the installer created it.
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {
            "metadata": {
                "annotations": {
                    "openshell.ai/installer-gateway-host": cluster.config["gateway"][
                        "host"
                    ]
                }
            }
        }
        cluster.objects[("configmap", installer.INSTALL_STATE)] = {
            "metadata": {"labels": {installer.OWNER: installer.OWNER_VALUE}},
            "data": cluster.identity_state(),
        }
        with self.assertRaisesRegex(ValueError, "--adopt-existing"):
            cluster.preflight()

    def test_owned_namespace_without_state_requires_adoption(self):
        # A deleted state ConfigMap must not let a rerun reuse orphaned certs.
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {
            "metadata": {"labels": {installer.OWNER: installer.OWNER_VALUE}}
        }
        cluster.objects[("secret", "openshell-server-tls")] = {"data": {"old": "MQ=="}}
        with self.assertRaisesRegex(ValueError, "--adopt-existing"):
            cluster.preflight()
        cluster.adopt_existing = True
        cluster.preflight()

    def test_installer_created_namespace_carries_the_ownership_label(self):
        cluster = self.cluster()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        namespace = cluster.objects[("namespace", cluster.ns)]
        self.assertEqual(
            namespace["metadata"]["labels"][installer.OWNER], installer.OWNER_VALUE
        )
        # The rerun finds reusable objects, which would require adoption in an
        # unowned namespace; the label proves ownership, so no flag is needed.
        self.assertIn(("configmap", installer.INSTALL_STATE), cluster.objects)
        self.assertIn(("secret", installer.OIDC_SECRET), cluster.objects)
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])

    def test_adopt_existing_flag_is_forwarded_to_preflight(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        seen = []

        def run(_instance, args, _payload=None):
            if args[:2] == ["helm", "pull"]:
                (Path(args[args.index("--destination") + 1]) / "chart.tgz").write_bytes(
                    b"fake"
                )
            return ""

        def preflight(instance):
            seen.append(instance.adopt_existing)

        with (
            patch(
                "sys.argv",
                [
                    "install.py",
                    "--config",
                    str(path),
                    "--preflight",
                    "--adopt-existing",
                ],
            ),
            patch.object(installer.shutil, "which", return_value="tool"),
            patch.object(installer.Installer, "run", run),
            patch.object(installer.Installer, "preflight", preflight),
            redirect_stdout(io.StringIO()),
        ):
            installer.main()
        self.assertEqual(seen, [True])

    def test_missing_prerequisite_stops_before_mutation(self):
        cluster = self.cluster()
        cluster.objects.clear()
        with self.assertRaisesRegex(ValueError, "Agent Sandbox"):
            cluster.install([], [])
        self.assertFalse(
            any("create" in args and "can-i" not in args for args, _ in cluster.calls)
        )

    def test_install_order_context_and_secret_transport(self):
        cluster = self.cluster()
        cluster.install(["gateway.tgz", "dashboard.tgz"], ["g.json", "d.json"])
        helm = [args for args, _ in cluster.calls if args[0] == "helm"]
        self.assertEqual(
            [args[3] for args in helm], ["openshell", "openshell-dashboard"]
        )
        for args, _ in cluster.calls:
            self.assertNotIn("a-secret-that", " ".join(args))
            self.assertIn("test-context", args)
            self.assertNotIn("--atomic", args)
            if "can-i" not in args:
                self.assertNotIn("delete", args)
        data = cluster.objects[("secret", installer.OIDC_SECRET)]["data"]
        self.assertEqual(
            base64.b64decode(data["client-secret"]),
            b"a-secret-that-must-not-appear-in-argv",
        )
        cookie = base64.b64decode(data["cookie-secret"]).decode()
        self.assertEqual(len(base64.urlsafe_b64decode(cookie + "=")), 32)

    def test_rerun_preserves_secrets_without_input_file(self):
        cluster = self.cluster()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        before = copy.deepcopy(cluster.objects[("secret", installer.OIDC_SECRET)])
        cluster.config["oidc"].pop("client_secret_file")
        cluster.calls.clear()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.assertEqual(cluster.objects[("secret", installer.OIDC_SECRET)], before)
        self.assertFalse(
            any("create" in args and "can-i" not in args for args, _ in cluster.calls)
        )

    def test_first_install_requires_supplied_secret_even_with_existing_secret(self):
        for supplied in (None, "different", "matching"):
            with self.subTest(supplied=supplied):
                cluster = self.cluster()
                cluster.objects[("namespace", cluster.ns)] = {"metadata": {}}
                existing = {
                    "data": {
                        "client-secret": base64.b64encode(b"matching").decode(),
                        "cookie-secret": base64.b64encode(b"existing-cookie").decode(),
                    }
                }
                cluster.objects[("secret", installer.OIDC_SECRET)] = copy.deepcopy(
                    existing
                )
                cluster.adopt_existing = True
                path = Path(cluster.config["oidc"]["client_secret_file"])
                if supplied is None:
                    cluster.config["oidc"].pop("client_secret_file")
                else:
                    path.write_text(supplied)
                before = copy.deepcopy(cluster.objects)
                if supplied == "matching":
                    cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
                    self.assertEqual(
                        cluster.objects[("secret", installer.OIDC_SECRET)], existing
                    )
                else:
                    expected = (
                        "required for the first install"
                        if supplied is None
                        else "rotate"
                    )
                    with self.assertRaisesRegex(ValueError, expected):
                        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
                    self.assertEqual(cluster.objects, before)

    def test_new_namespace_preflight_checks_files_without_namespaced_reads(self):
        (self.root / "issuer.pem").write_text("test CA")
        self.config["oidc"]["ca_file"] = "issuer.pem"
        cluster = self.cluster()
        before = copy.deepcopy(cluster.objects)
        self.assertIsNone(cluster.preflight())
        self.assertEqual(cluster.objects, before)
        self.assertFalse(
            any(
                "-n" in args and "get" in args and "can-i" not in args
                for args, _ in cluster.calls
            )
        )
        path = Path(cluster.config["oidc"]["client_secret_file"])
        secret = path.read_text()
        path.write_text("\n")
        with self.assertRaisesRegex(ValueError, "contains no secret"):
            cluster.preflight()
        self.assertEqual(cluster.objects, before)
        path.write_text(secret)
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.assertIn(("namespace", cluster.ns), cluster.objects)
        self.assertIn(("secret", installer.OIDC_SECRET), cluster.objects)
        self.assertIn(("configmap", installer.OIDC_CA), cluster.objects)

    def test_changed_gateway_host_requires_certificate_migration(self):
        cluster = self.cluster()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        cluster.config["gateway"]["host"] = "other.apps.example.com"
        cluster.calls.clear()
        with self.assertRaisesRegex(ValueError, "certificate migration"):
            cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.assertFalse(
            any(
                args[0] == "helm" or ("create" in args and "can-i" not in args)
                for args, _ in cluster.calls
            )
        )

    def test_different_secret_is_not_silently_rotated(self):
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {}}
        cluster.credentials()
        before = copy.deepcopy(cluster.objects)
        Path(cluster.config["oidc"]["client_secret_file"]).write_text("changed")
        with self.assertRaisesRegex(ValueError, "rotate"):
            cluster.credentials()
        self.assertEqual(cluster.objects, before)

    def test_private_ca_and_relative_path(self):
        (self.root / "issuer.pem").write_text("test CA")
        self.config["oidc"]["ca_file"] = "issuer.pem"
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {}}
        cluster.credentials()
        gateway, dashboard = installer.chart_values(cluster.config)
        self.assertEqual(
            gateway["server"]["oidc"]["caConfigMapName"], installer.OIDC_CA
        )
        self.assertEqual(dashboard["oidc"]["caConfigMapName"], installer.OIDC_CA)
        self.assertEqual(
            cluster.objects[("configmap", installer.OIDC_CA)]["data"]["ca.crt"],
            "test CA",
        )

    def test_dashboard_failure_keeps_gateway_and_credentials(self):
        cluster = self.cluster()
        cluster.fail_dashboard = True
        with self.assertRaisesRegex(RuntimeError, "dashboard failed"):
            cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.assertIn(("namespace", cluster.ns), cluster.objects)
        self.assertIn(("secret", installer.OIDC_SECRET), cluster.objects)
        self.assertIn(("secret", "openshell-client-tls"), cluster.objects)
        self.assertFalse(
            any(
                ("delete" in args and "can-i" not in args) or "uninstall" in args
                for args, _ in cluster.calls
            )
        )

    def test_trace_token_restart_happens_before_dashboard_upgrade(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        state = cluster.objects[("configmap", installer.INSTALL_STATE)]
        state["data"][agent_telemetry.GATEWAY_TOKEN_FINGERPRINT_KEY] = "0" * 64
        cluster.calls.clear()
        cluster.fail_dashboard = True

        with self.assertRaisesRegex(RuntimeError, "dashboard failed"):
            cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])

        commands = [args for args, _ in cluster.calls]
        gateway_upgrade = next(
            i
            for i, args in enumerate(commands)
            if args[:2] == ["helm", "upgrade"] and args[3] == "openshell"
        )
        gateway_restart = next(
            i
            for i, args in enumerate(commands)
            if "rollout" in args and "restart" in args
        )
        dashboard_upgrade = next(
            i
            for i, args in enumerate(commands)
            if args[:2] == ["helm", "upgrade"] and args[3] == "openshell-dashboard"
        )
        self.assertLess(gateway_upgrade, gateway_restart)
        self.assertLess(gateway_restart, dashboard_upgrade)
        self.assertIn("statefulset/openshell", commands[gateway_restart])
        self.assertFalse(
            any(
                "get" in args and "deployment" in args and "openshell" in args
                for args in commands
            )
        )
        self.assertEqual(
            state["data"][agent_telemetry.GATEWAY_TOKEN_FINGERPRINT_KEY], "0" * 64
        )

    def test_disabled_trace_cleanup_runs_when_gateway_tls_secret_is_missing(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        agent_telemetry.ensure_bootstrap_identity(cluster)
        cluster.config["gateway"]["telemetry"]["agent"]["enabled"] = False
        cluster.omit_gateway_tls_secret = True
        cluster.calls.clear()

        with self.assertRaisesRegex(ValueError, "Gateway did not create its CA Secret"):
            cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])

        commands = [args for args, _ in cluster.calls]
        gateway_upgrade = next(
            i
            for i, args in enumerate(commands)
            if args[:2] == ["helm", "upgrade"] and args[3] == "openshell"
        )
        trace_deletes = [
            i
            for i, args in enumerate(commands)
            if "delete" in args
            and args[args.index("delete") + 1] in {"secret", "configmap", "role"}
        ]
        tls_check = next(
            i
            for i, args in enumerate(commands)
            if "get" in args
            and args[args.index("get") + 1 : args.index("get") + 3]
            == ["secret", "openshell-client-tls"]
            and i > gateway_upgrade
        )
        self.assertTrue(trace_deletes)
        self.assertLess(gateway_upgrade, min(trace_deletes))
        self.assertLess(max(trace_deletes), tls_check)
        self.assertNotIn(("secret", agent_telemetry.HEADERS_SECRET), cluster.objects)
        self.assertNotIn(("configmap", agent_telemetry.CA_CONFIGMAP), cluster.objects)
        self.assertNotIn(
            ("serviceaccount", agent_telemetry.BOOTSTRAP_SA), cluster.objects
        )
        self.assertFalse(
            any(
                args[:2] == ["helm", "upgrade"] and args[3] == "openshell-dashboard"
                for args in commands
            )
        )

    def test_gateway_restart_happens_before_route_admission_failure(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        state = cluster.objects[("configmap", installer.INSTALL_STATE)]
        state["data"][agent_telemetry.GATEWAY_TOKEN_FINGERPRINT_KEY] = "0" * 64
        cluster.calls.clear()

        events = []
        restart_gateway = agent_telemetry.restart_gateway

        def record_restart(installer_instance):
            events.append("gateway restart")
            restart_gateway(installer_instance)

        def fail_route_admission(release):
            events.append(f"route wait: {release}")
            raise ValueError(f"Route {release} is not admitted; inspect it and rerun")

        with (
            patch.object(
                agent_telemetry, "restart_gateway", side_effect=record_restart
            ),
            patch.object(cluster, "wait_for_route", side_effect=fail_route_admission),
            self.assertRaisesRegex(ValueError, "Route openshell is not admitted"),
        ):
            cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])

        self.assertEqual(events, ["gateway restart", "route wait: openshell"])

    def test_rejected_gateway_restart_does_not_block_dashboard_or_mark_token_loaded(
        self,
    ):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        state = cluster.objects[("configmap", installer.INSTALL_STATE)]
        state["data"][agent_telemetry.GATEWAY_TOKEN_FINGERPRINT_KEY] = "0" * 64
        cluster.calls.clear()
        run = cluster.run

        def reject_restart(args, payload=None):
            if "rollout" in args and "restart" in args:
                raise RuntimeError("forbidden")
            return run(args, payload)

        errors = io.StringIO()
        with (
            patch.object(cluster, "run", side_effect=reject_restart),
            redirect_stderr(errors),
        ):
            cluster.install(["g-v2.tgz", "d-v2.tgz"], ["g.json", "d.json"])

        self.assertIn(
            "continuing the installation with tracing degraded", errors.getvalue()
        )
        self.assertEqual(
            state["data"][agent_telemetry.GATEWAY_TOKEN_FINGERPRINT_KEY], "0" * 64
        )
        self.assertTrue(
            any(
                args[:2] == ["helm", "upgrade"] and args[3] == "openshell-dashboard"
                for args, _ in cluster.calls
            )
        )

    def test_route_admission_waits_and_times_out(self):
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {}}
        admitted = {
            "status": {
                "ingress": [{"conditions": [{"type": "Admitted", "status": "True"}]}]
            }
        }
        with (
            patch.object(cluster, "get", side_effect=[{}, admitted]),
            patch.object(installer.time, "sleep") as sleep,
        ):
            cluster.wait_for_route("openshell")
            sleep.assert_called_once()
        with (
            patch.object(installer.time, "monotonic", side_effect=[0, 601]),
            self.assertRaisesRegex(ValueError, "not admitted"),
        ):
            cluster.wait_for_route("openshell")

    def test_render_failure_prevents_cluster_access(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        commands = []

        def run(_instance, args, payload=None):
            self.assertIsNone(payload)
            commands.append(args)
            if args[:2] == ["helm", "pull"]:
                destination = Path(args[args.index("--destination") + 1])
                (destination / "chart.tgz").write_bytes(b"fake")
                return ""
            raise RuntimeError("invalid chart values")

        with (
            patch("sys.argv", ["install.py", "--config", str(path)]),
            patch.object(installer.shutil, "which", return_value="tool"),
            patch.object(installer.Installer, "run", run),
            self.assertRaisesRegex(RuntimeError, "invalid chart values"),
        ):
            installer.main()
        self.assertTrue(all(args[0] == "helm" for args in commands))

    def test_check_only_never_calls_kubectl(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        for chart in ("gateway", "dashboard"):
            (self.root / chart).mkdir()
            (self.root / chart / "Chart.yaml").write_text("version: 0.0.0\n")
        argv = [
            "install.py",
            "--config",
            str(path),
            "--check",
            "--namespace",
            "render-project",
            "--gateway-chart-directory",
            str(self.root / "gateway"),
            "--dashboard-chart-directory",
            str(self.root / "dashboard"),
        ]
        with (
            patch("sys.argv", argv),
            patch.object(installer.shutil, "which", return_value="helm"),
            patch.object(installer.Installer, "run", return_value="") as run,
        ):
            installer.main()
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(call.args[0][:2], ["helm", "template"])
            args = call.args[0]
            self.assertEqual(args[args.index("--namespace") + 1], "render-project")

    def check_render(self, extra=(), manifest=""):
        """Run --check with local source charts and return rendered value files.

        Each chart renders as ``manifest``; stderr is kept in self.check_errors.
        """
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        for chart in ("gateway", "dashboard"):
            (self.root / chart).mkdir()
            (self.root / chart / "Chart.yaml").write_text("version: 0.0.0\n")
        rendered = []

        def run(_instance, args, payload=None):
            self.assertEqual(args[:2], ["helm", "template"])
            self.assertIsNone(payload)
            rendered.append(
                json.loads(Path(args[args.index("--values") + 1]).read_text())
            )
            return manifest

        argv = [
            "install.py",
            "--config",
            str(path),
            "--check",
            "--gateway-chart-directory",
            str(self.root / "gateway"),
            "--dashboard-chart-directory",
            str(self.root / "dashboard"),
            *extra,
        ]
        output, errors = io.StringIO(), io.StringIO()
        with (
            patch("sys.argv", argv),
            patch.object(installer.shutil, "which", return_value="helm"),
            patch.object(installer.Installer, "run", run),
            patch.object(
                installer,
                "current_context",
                side_effect=AssertionError("--check resolved a kube context"),
            ),
            patch.object(
                installer.Installer,
                "apps_domain",
                side_effect=AssertionError("--check accessed the cluster"),
            ),
            redirect_stdout(output),
            redirect_stderr(errors),
        ):
            installer.main()
        self.check_errors = errors.getvalue()
        return rendered, output.getvalue()

    def test_example_configs_omit_context_and_hosts(self):
        examples = Path(__file__).with_name("config-examples")
        for path in sorted(examples.glob("config.example*.json")):
            raw = json.loads(path.read_text())
            with self.subTest(path=path.name):
                self.assertNotIn("context", raw)
                self.assertNotIn("host", raw["gateway"])
                self.assertNotIn("host", raw["dashboard"])

    def test_pinned_example_configs_load(self):
        examples = Path(__file__).with_name("config-examples")
        for path in sorted(examples.glob("config.example-*.json")):
            # The generic example keeps placeholders; only pinned examples load.
            if "REPLACE_WITH" in path.read_text():
                continue
            with self.subTest(path=path.name):
                target = self.root / path.name
                target.write_text(path.read_text())
                (self.root / "dashboard-client-secret.txt").write_text("secret\n")
                (self.root / "ingress-ca.crt").write_text("test CA\n")
                (self.root / "gateway-db-uri.txt").write_text(
                    "postgresql://openshell:secret@db.example.com:5432/openshell\n"
                )
                config = installer.load_config(target)
                installer.resolve_hosts(config, "apps.example.com")
                self.assertNotEqual(
                    config["gateway"]["host"], config["dashboard"]["host"]
                )

    def test_example_filenames_name_the_database_mode(self):
        examples = Path(__file__).with_name("config-examples")
        for path in sorted(examples.glob("config.example*.json")):
            database = json.loads(path.read_text())["gateway"]["database"]
            expected = "sqlite" if "sqlite" in path.name else "postgresql"
            with self.subTest(path=path.name):
                self.assertEqual(database["mode"], expected)

    def test_resolve_hosts_derives_namespace_qualified_hosts(self):
        self.config = configuration(with_hosts=False)
        config = self.load()
        installer.resolve_hosts(config, "apps.cluster.example.com")
        self.assertEqual(
            config["gateway"]["host"],
            "gateway-openshell-team.apps.cluster.example.com",
        )
        self.assertEqual(
            config["dashboard"]["host"],
            "dashboard-openshell-team.apps.cluster.example.com",
        )
        gateway, dashboard = installer.chart_values(config)
        self.assertEqual(gateway["openshiftRoute"]["host"], config["gateway"]["host"])
        self.assertEqual(
            gateway["pkiInitJob"]["serverDnsNames"][0], config["gateway"]["host"]
        )
        self.assertEqual(
            dashboard["openshiftRoute"]["host"], config["dashboard"]["host"]
        )

    def test_resolve_hosts_keeps_explicit_host_and_derives_other(self):
        config = self.load()
        config["dashboard"].pop("host")
        installer.resolve_hosts(config, "apps.cluster.example.com")
        self.assertEqual(
            config["gateway"]["host"], "gateway-openshell-team.apps.example.com"
        )
        self.assertEqual(
            config["dashboard"]["host"],
            "dashboard-openshell-team.apps.cluster.example.com",
        )

    def test_resolve_hosts_enforces_distinctness_after_derivation(self):
        config = self.load()
        config["dashboard"]["host"] = config["gateway"]["host"]
        with self.assertRaisesRegex(ValueError, "distinct hosts"):
            installer.resolve_hosts(config)

    def test_resolve_main_hosts_uses_the_cluster_domain(self):
        config = configuration(with_hosts=False)
        placeholders = installer.resolve_main_hosts(
            config, False, None, lambda: "apps.test.example.com"
        )
        self.assertFalse(placeholders)
        self.assertEqual(
            config["gateway"]["host"],
            "gateway-openshell-team.apps.test.example.com",
        )
        self.assertEqual(
            config["dashboard"]["host"],
            "dashboard-openshell-team.apps.test.example.com",
        )

    def test_resolve_main_hosts_skips_the_cluster_with_explicit_hosts(self):
        config = configuration()
        installer.resolve_main_hosts(
            config, False, None, lambda: self.fail("looked up the cluster")
        )

    def test_resolve_main_hosts_uses_placeholders_for_check(self):
        config = configuration(with_hosts=False)
        self.assertTrue(installer.resolve_main_hosts(config, True, None, None))
        self.assertEqual(
            config["gateway"]["host"],
            "gateway-openshell-team.apps.example.com",
        )

    def test_resolve_main_hosts_uses_apps_domain_for_check(self):
        config = configuration(with_hosts=False)
        self.assertFalse(
            installer.resolve_main_hosts(config, True, "apps.cluster.example.com", None)
        )
        self.assertEqual(
            config["gateway"]["host"],
            "gateway-openshell-team.apps.cluster.example.com",
        )

    def test_main_install_derives_hosts_and_passes_cli_context(self):
        self.config = configuration(with_hosts=False)
        secret = self.root / "client.txt"
        secret.write_text("a-secret-that-must-not-appear-in-argv\n")
        self.config["oidc"]["client_secret_file"] = str(secret)
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        clusters = []

        def factory(
            config, _timeout, context=None, _config_dir=None, adopt_existing=False
        ):
            cluster = FakeCluster(config)
            cluster._context = context
            cluster.adopt_existing = adopt_existing
            clusters.append(cluster)
            return cluster

        argv = [
            "install.py",
            "--config",
            str(path),
            "--context",
            "cli-ctx",
        ]
        with (
            patch("sys.argv", argv),
            patch.object(installer.shutil, "which", return_value="tool"),
            patch.object(installer, "Installer", side_effect=factory),
            redirect_stdout(io.StringIO()),
        ):
            installer.main()
        cluster = clusters[0]
        self.assertEqual(
            cluster.config["gateway"]["host"],
            "gateway-openshell-team.apps.test.example.com",
        )
        self.assertEqual(
            cluster.config["dashboard"]["host"],
            "dashboard-openshell-team.apps.test.example.com",
        )
        for args, _ in cluster.calls:
            if args[0] == "kubectl":
                self.assertIn("cli-ctx", args)
            if args[0] == "helm" and args[1] in ("upgrade", "list", "get"):
                self.assertIn("cli-ctx", args)

    def test_resolve_hosts_rejects_invalid_derived_host(self):
        self.config = configuration(with_hosts=False)
        config = self.load()
        with self.assertRaisesRegex(ValueError, "Invalid gateway.host"):
            installer.resolve_hosts(config, "apps_bad.example.com")

    def test_namespace_override_changes_derived_hosts(self):
        self.config = configuration(with_hosts=False)
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        config = installer.load_config(path, "research-team")
        installer.resolve_hosts(config, "apps.cluster.example.com")
        self.assertEqual(
            config["gateway"]["host"],
            "gateway-research-team.apps.cluster.example.com",
        )
        self.assertEqual(
            config["dashboard"]["host"],
            "dashboard-research-team.apps.cluster.example.com",
        )

    def test_derived_host_rejects_namespace_beyond_the_label_limit(self):
        self.config = configuration(with_hosts=False)
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        namespace = "n" * 54
        config = installer.load_config(path, namespace)
        with self.assertRaisesRegex(
            ValueError,
            r"63-character DNS limit; set dashboard\.host explicitly",
        ):
            installer.resolve_hosts(config, "apps.cluster.example.com")

    def test_derived_host_allows_namespace_at_the_label_limit(self):
        self.config = configuration(with_hosts=False)
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        namespace = "n" * 53
        config = installer.load_config(path, namespace)
        installer.resolve_hosts(config, "apps.cluster.example.com")
        self.assertEqual(
            config["dashboard"]["host"],
            f"dashboard-{namespace}.apps.cluster.example.com",
        )

    def test_derived_host_rejects_host_beyond_the_total_length_limit(self):
        self.config = configuration(with_hosts=False)
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        config = installer.load_config(path, "team")
        domain = ".".join(["d" * 60] * 4)
        with self.assertRaisesRegex(
            ValueError,
            r"253-character DNS limit; set gateway\.host explicitly",
        ):
            installer.resolve_hosts(config, domain)

    def test_apps_domain_reads_openshift_ingress(self):
        self.assertEqual(self.cluster().apps_domain(), "apps.test.example.com")

    def test_apps_domain_missing_is_rejected(self):
        cluster = self.cluster()
        cluster.objects[("ingresses.config.openshift.io", "cluster")] = {"spec": {}}
        with self.assertRaisesRegex(ValueError, "apps domain"):
            cluster.apps_domain()

    def test_installer_does_not_resolve_context_on_construction(self):
        config = self.load()
        with patch.object(
            installer,
            "current_context",
            side_effect=AssertionError("resolved eagerly"),
        ):
            cluster = installer.Installer(config, "10m")
        self.assertIsNone(cluster._context)

    def test_default_context_is_resolved_once_and_used_for_kubectl_and_helm(self):
        self.config = configuration(with_hosts=False)
        with patch.object(
            installer, "current_context", return_value="current-context"
        ) as current:
            cluster = self.cluster()
            cluster._context = None
            installer.resolve_hosts(cluster.config, cluster.apps_domain())
            cluster.install(["gateway.tgz", "dashboard.tgz"], ["g.json", "d.json"])
        self.assertEqual(current.call_count, 1)
        for args, _ in cluster.calls:
            self.assertIn("current-context", args)

    def test_cli_context_is_used_without_lookup(self):
        with patch.object(
            installer,
            "current_context",
            side_effect=AssertionError("looked up the current context"),
        ):
            self.assertEqual(
                installer.Installer(self.load(), "10m", "cli-context").context,
                "cli-context",
            )

    def test_current_context_reads_kubectl_stdout(self):
        result = Mock(returncode=0, stdout="ctx\n")
        with patch.object(installer.subprocess, "run", return_value=result):
            self.assertEqual(installer.current_context(), "ctx")

    def test_current_context_failure_is_clear(self):
        for result in (
            Mock(returncode=1, stdout="ctx\n"),
            Mock(returncode=0, stdout="\n"),
        ):
            with (
                self.subTest(returncode=result.returncode, stdout=result.stdout),
                patch.object(installer.subprocess, "run", return_value=result),
                self.assertRaisesRegex(ValueError, "current kubeconfig context"),
            ):
                installer.current_context()

    def test_check_without_context_or_hosts_never_resolves_cluster(self):
        self.config = configuration(with_hosts=False)
        rendered, _ = self.check_render()
        self.assertEqual(
            rendered[0]["openshiftRoute"]["host"],
            "gateway-openshell-team.apps.example.com",
        )
        self.assertEqual(
            rendered[1]["openshiftRoute"]["host"],
            "dashboard-openshell-team.apps.example.com",
        )

    def test_check_with_apps_domain_derives_hosts_offline(self):
        self.config = configuration(with_hosts=False)
        rendered, _ = self.check_render(["--apps-domain", "apps.cluster.example.com"])
        self.assertEqual(
            rendered[0]["openshiftRoute"]["host"],
            "gateway-openshell-team.apps.cluster.example.com",
        )
        self.assertEqual(
            rendered[1]["openshiftRoute"]["host"],
            "dashboard-openshell-team.apps.cluster.example.com",
        )

    def test_check_skips_distinctness_for_placeholder_derived_hosts(self):
        self.config = configuration(with_hosts=False)
        self.config["gateway"]["host"] = "dashboard-openshell-team.apps.example.com"
        rendered, _ = self.check_render()
        self.assertEqual(
            rendered[1]["openshiftRoute"]["host"],
            "dashboard-openshell-team.apps.example.com",
        )

    def test_check_rejects_distinctness_with_apps_domain(self):
        self.config = configuration(with_hosts=False)
        self.config["gateway"]["host"] = (
            "dashboard-openshell-team.apps.cluster.example.com"
        )
        with self.assertRaisesRegex(ValueError, "distinct hosts"):
            self.check_render(["--apps-domain", "apps.cluster.example.com"])

    def test_check_placeholder_hosts_follow_namespace_override(self):
        self.config = configuration(with_hosts=False)
        rendered, _ = self.check_render(["--namespace", "render-project"])
        self.assertEqual(
            rendered[0]["openshiftRoute"]["host"],
            "gateway-render-project.apps.example.com",
        )
        self.assertEqual(
            rendered[1]["openshiftRoute"]["host"],
            "dashboard-render-project.apps.example.com",
        )

    def test_check_prints_render_step_and_success(self):
        _, output = self.check_render()
        self.assertIn("Rendering the gateway and dashboard charts", output)
        self.assertIn("Both charts rendered successfully.", output)

    def test_check_prints_placeholder_note_for_derived_hosts(self):
        self.config = configuration(with_hosts=False)
        _, output = self.check_render()
        self.assertIn("rendered hosts are derived from apps.example.com", output)

    def test_check_omits_placeholder_note_for_explicit_hosts(self):
        self.config = configuration()
        _, output = self.check_render()
        self.assertNotIn("rendered hosts are derived from", output)

    def test_check_omits_placeholder_note_with_apps_domain(self):
        self.config = configuration(with_hosts=False)
        _, output = self.check_render(["--apps-domain", "apps.cluster.example.com"])
        self.assertNotIn("rendered hosts are derived from", output)

    def test_unpinned_images_reads_container_and_gateway_config_images(self):
        pinned = "registry.example.com/rhoai/gateway@sha256:" + "a" * 64
        manifest = (
            "kind: ConfigMap\n"
            "data:\n"
            "  gateway.toml: |\n"
            f'    supervisor_image = "{pinned}"\n'
            '    default_image = "quay.io/example/sandbox:v1"\n'
            '    supervisor_image_pull_policy = "if_not_present"\n'
            "---\n"
            "kind: Deployment\n"
            "spec:\n"
            "  template:\n"
            "    spec:\n"
            "      containers:\n"
            f'        - image: "{pinned}"\n'
            "          imagePullPolicy: IfNotPresent\n"
            "        - name: proxy\n"
            "          image: quay.io/oauth2-proxy/oauth2-proxy:v7.6.0\n"
        )
        self.assertEqual(
            installer.unpinned_images(manifest),
            [
                "quay.io/example/sandbox:v1",
                "quay.io/oauth2-proxy/oauth2-proxy:v7.6.0",
            ],
        )

    def test_check_warns_about_images_without_digest(self):
        manifest = (
            "kind: Deployment\n"
            "spec:\n"
            "  template:\n"
            "    spec:\n"
            "      containers:\n"
            "        - image: quay.io/opendatahub/odh-openshell-gateway:v0.1.7\n"
        )
        _, output = self.check_render(manifest=manifest)
        self.assertIn("Both charts rendered successfully.", output)
        self.assertIn("1 rendered image(s) are not pinned by digest", self.check_errors)
        self.assertIn(
            "- quay.io/opendatahub/odh-openshell-gateway:v0.1.7", self.check_errors
        )
        self.assertIn("disconnected cluster", self.check_errors)

    def test_check_does_not_warn_when_every_image_has_a_digest(self):
        manifest = (
            "kind: Deployment\n"
            "spec:\n"
            "  template:\n"
            "    spec:\n"
            "      containers:\n"
            "        - image: registry.example.com/gateway@sha256:" + "b" * 64 + "\n"
        )
        self.check_render(manifest=manifest)
        self.assertNotIn("not pinned by digest", self.check_errors)

    def test_colorize_keeps_ansi_out_of_non_tty_output(self):
        class Tty(io.StringIO):
            def isatty(self):
                return True

        with patch.dict(installer.os.environ, {}, clear=True):
            self.assertEqual(
                installer.colorize("text", "32", Tty()), "\033[32mtext\033[0m"
            )
            self.assertEqual(installer.colorize("text", "32", io.StringIO()), "text")
        with patch.dict(installer.os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(installer.colorize("text", "32", Tty()), "text")

    def test_apps_domain_flag_requires_check(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        with (
            patch(
                "sys.argv",
                [
                    "install.py",
                    "--config",
                    str(path),
                    "--preflight",
                    "--apps-domain",
                    "apps.example.com",
                ],
            ),
            self.assertRaisesRegex(ValueError, "only supported with --check"),
        ):
            installer.main()

    def test_derived_gateway_host_change_requires_migration(self):
        self.config = configuration(with_hosts=False)
        cluster = self.cluster()
        installer.resolve_hosts(cluster.config, cluster.apps_domain())
        cluster.install(["gateway.tgz", "dashboard.tgz"], ["g.json", "d.json"])
        cluster.config["gateway"]["host"] = "other.apps.test.example.com"
        with self.assertRaisesRegex(ValueError, "certificate migration"):
            cluster.preflight()

    def test_version_at_least_treats_prerelease_as_older(self):
        self.assertTrue(installer.version_at_least("0.1.3", (0, 1, 3)))
        self.assertTrue(installer.version_at_least("0.1.10", (0, 1, 3)))
        self.assertTrue(installer.version_at_least("0.2.0", (0, 1, 3)))
        self.assertFalse(installer.version_at_least("0.1.2", (0, 1, 3)))
        # Prereleases sort before the release; warn conservatively.
        self.assertFalse(installer.version_at_least("0.1.3-pre.5", (0, 1, 3)))

    def legacy_kernel_output(self, version):
        self.config["gateway"]["version"] = version
        cluster = FakeCluster(self.load())
        cluster.nodes = [
            {
                "status": {
                    "nodeInfo": {
                        "architecture": "amd64",
                        "kernelVersion": "5.14.0-687.el9.x86_64",
                    }
                }
            }
        ]
        output = io.StringIO()
        with redirect_stdout(output):
            cluster.cluster_checks(None)
        return output.getvalue()

    def test_legacy_kernel_note_for_fixed_release(self):
        output = self.legacy_kernel_output("0.1.3")
        self.assertIn("Note: node kernel(s) below 5.19", output)
        self.assertIn(
            "The legacy-kernel fixes are included in OpenShell 0.1.3 and later.",
            output,
        )
        self.assertNotIn("Warning: node kernel(s) below 5.19", output)

    def test_legacy_kernel_warning_names_configured_version(self):
        output = self.legacy_kernel_output("0.1.2")
        self.assertIn("Warning: node kernel(s) below 5.19", output)
        self.assertIn("OpenShell 0.1.3 and later", output)
        self.assertIn("gateway.version is 0.1.2", output)

    def test_preflight_prints_and_accepts_amd64_cluster(self):
        cluster = self.cluster()
        output = io.StringIO()
        with redirect_stdout(output):
            cluster.cluster_checks(None)
        self.assertIn("Node architectures: amd64", output.getvalue())

    def test_preflight_rejects_non_amd64_clusters(self):
        for arch in ("arm64", "unknown", None):
            cluster = self.cluster()
            node = {"status": {"nodeInfo": {"kernelVersion": "6.1.0"}}}
            if arch is not None:
                node["status"]["nodeInfo"]["architecture"] = arch
            cluster.nodes = [
                {
                    "status": {
                        "nodeInfo": {"architecture": "amd64", "kernelVersion": "6.1.0"}
                    }
                },
                node,
            ]
            with (
                self.subTest(arch=arch or "missing"),
                self.assertRaisesRegex(ValueError, "amd64 clusters only"),
                redirect_stdout(io.StringIO()),
            ):
                cluster.cluster_checks(None)

    def test_next_steps_include_registration_and_sandbox_commands(self):
        config = self.load()
        steps = installer.next_steps(
            config, "install-context", Path("/tmp/rhoai-config")
        )
        self.assertIn("1. Install the OpenShell CLI", steps)
        self.assertIn(f"OPENSHELL_VERSION=v{config['gateway']['version']} sh", steps)
        self.assertIn("local", steps)
        self.assertIn("limitation of the upstream installer", steps)
        self.assertIn("2. Register the gateway", steps)
        self.assertLess(
            steps.index("1. Install the OpenShell CLI"),
            steps.index("openshell gateway add"),
        )
        self.assertIn(
            "kubectl --context install-context -n openshell-team "
            "get secret openshell-client-tls",
            steps,
        )
        self.assertIn(
            "${XDG_CONFIG_HOME:-$HOME/.config}/openshell/gateways/openshell-team/mtls",
            steps,
        )
        self.assertIn("openshell gateway add", steps)
        self.assertIn("--name openshell-team", steps)
        self.assertIn(f"--oidc-issuer {config['oidc']['issuer']}", steps)
        self.assertIn("--oidc-client-id openshell-cli-openshell-team", steps)
        self.assertIn("--oidc-audience openshell-api-openshell-team", steps)
        self.assertIn("https://gateway-openshell-team.apps.example.com:443", steps)
        self.assertIn("openshell status", steps)
        self.assertIn("openshell sandbox create", steps)
        self.assertIn("sign in as a user that holds the", steps)
        self.assertIn(
            f"admin role ({config['oidc']['admin_role']}) or user role", steps
        )
        self.assertIn(f"({config['oidc']['user_role']})", steps)
        self.assertIn("The gateway rejects API calls from a", steps)
        self.assertIn("user with neither role.", steps)
        self.assertIn(
            "An administrator must add users to a workspace before they can work there.",
            steps,
        )
        self.assertIn("--workspace <name> or export", steps)
        self.assertIn("OPENSHELL_WORKSPACE=<name>", steps)
        self.assertNotIn("SSL_CERT_FILE", steps)

    def test_next_steps_use_the_configured_cli_client_id(self):
        config = self.load()
        config["oidc"]["cli_client_id"] = "custom-cli-client"
        steps = installer.next_steps(
            config, "install-context", Path("/tmp/rhoai-config")
        )
        self.assertIn("--oidc-client-id custom-cli-client", steps)

    def test_next_steps_shell_quote_untrusted_values(self):
        config = self.load()
        config["oidc"]["issuer"] = "https://issuer.example.com/$(id)"
        config["oidc"]["audience"] = "aud with space"
        config["oidc"]["ca_file"] = "/tmp/ca;touch /tmp/x"
        steps = installer.next_steps(
            config, "ctx;touch /tmp/x", Path("/tmp/rhoai-config")
        )
        self.assertIn("kubectl --context 'ctx;touch /tmp/x'", steps)
        self.assertIn("--oidc-issuer 'https://issuer.example.com/$(id)'", steps)
        self.assertIn("--oidc-audience 'aud with space'", steps)
        self.assertIn("'/tmp/ca;touch /tmp/x'", steps)

    def test_next_steps_add_private_ca_bundle_when_configured(self):
        config = self.load()
        config["oidc"]["ca_file"] = "/tmp/ingress-ca.crt"
        steps = installer.next_steps(
            config, "install-context", Path("/tmp/rhoai-config")
        )
        self.assertIn("/tmp/ingress-ca.crt", steps)
        self.assertIn("mkdir -p /tmp/rhoai-config", steps)
        self.assertIn("export SSL_CERT_FILE=/tmp/rhoai-config/ca-bundle.pem", steps)

    def test_system_ca_bundle_prefers_first_existing_candidate(self):
        def exists(candidate):
            return str(candidate) in (
                "/etc/ssl/certs/ca-certificates.crt",
                "/etc/ssl/cert.pem",
            )

        with patch.object(installer.Path, "is_file", exists):
            self.assertEqual(
                installer.system_ca_bundle(), "/etc/ssl/certs/ca-certificates.crt"
            )

    def test_system_ca_bundle_is_none_when_no_candidate_exists(self):
        with patch.object(installer.Path, "is_file", lambda _candidate: False):
            self.assertIsNone(installer.system_ca_bundle())

    def test_next_steps_use_the_detected_system_bundle(self):
        config = self.load()
        config["oidc"]["ca_file"] = "/tmp/ingress-ca.crt"
        with patch.object(
            installer, "system_ca_bundle", return_value="/etc/ssl/cert.pem"
        ):
            steps = installer.next_steps(
                config, "install-context", Path("/tmp/rhoai-config")
            )
        self.assertIn("cat /etc/ssl/cert.pem \\", steps)
        self.assertNotIn("Could not detect a system CA bundle", steps)

    def test_next_steps_name_debian_and_macos_bundle_paths(self):
        config = self.load()
        config["oidc"]["ca_file"] = "/tmp/ingress-ca.crt"
        with patch.object(
            installer, "system_ca_bundle", return_value="/etc/ssl/cert.pem"
        ):
            steps = installer.next_steps(
                config, "install-context", Path("/tmp/rhoai-config")
            )
        for label, path in installer.SYSTEM_CA_BUNDLES:
            with self.subTest(label=label):
                self.assertIn(path, steps)

    def test_next_steps_use_placeholder_when_no_bundle_is_detected(self):
        config = self.load()
        config["oidc"]["ca_file"] = "/tmp/ingress-ca.crt"
        with patch.object(installer, "system_ca_bundle", return_value=None):
            steps = installer.next_steps(
                config, "install-context", Path("/tmp/rhoai-config")
            )
        self.assertIn("Could not detect a system CA bundle", steps)
        self.assertIn("cat <system-ca-bundle> \\", steps)

    # Agent trace relay configuration and bootstrap.

    def fake_mlflow_request(
        self, settings, local_port, ca_bundle, method, path, token, body=None
    ):
        self.mlflow_requests.append((method, path, token, body))
        if self.mlflow_error_status is not None:
            raise agent_telemetry.MLflowAPIError(self.mlflow_error_status, path)
        self.assertEqual(local_port, 43123)
        self.assertIn("BEGIN CERTIFICATE", ca_bundle)
        self.assertEqual(settings["workspace"], self.config["namespace"])
        experiment_key = (settings["endpoint"], settings["experiment_name"])
        if method == "GET":
            if experiment_key not in self.mlflow_experiments:
                raise agent_telemetry.MLflowAPIError(404, path)
            return {
                "experiment": {"experiment_id": self.mlflow_experiments[experiment_key]}
            }
        experiment_id = str(42 + len(self.mlflow_experiments))
        self.mlflow_experiments[experiment_key] = experiment_id
        return {"experiment_id": experiment_id}

    def _mlflow_service(self):
        return {
            "metadata": {"name": "mlflow"},
            "spec": {
                "clusterIP": "10.0.0.5",
                "ports": [{"name": "https", "port": 8443, "targetPort": 8443}],
            },
        }

    def _mlflow_endpoints(self):
        return {"subsets": [{"addresses": [{"ip": "10.0.0.5"}]}]}

    def _cluster_with_mlflow(self):
        original_config = self.config
        self.config = copy.deepcopy(self.config)
        self.config["gateway"].setdefault("telemetry", {}).setdefault("agent", {})[
            "enabled"
        ] = True
        try:
            cluster = self.cluster()
        finally:
            self.config = original_config
        cluster.objects[("service", "mlflow")] = self._mlflow_service()
        cluster.objects[("endpoints", "mlflow")] = self._mlflow_endpoints()
        return cluster

    def _gateway_values(self, config=None):
        config = config or self.load()
        settings = agent_telemetry.validate_settings(
            config["gateway"]["telemetry"]["agent"], config["namespace"]
        )
        return installer.chart_values(
            config, agent_telemetry.fake_telemetry_values(settings)
        )

    def test_agent_telemetry_config_has_tenant_scoped_defaults(self):
        config = self.load()
        agent = config["gateway"]["telemetry"]["agent"]
        self.assertIsNone(agent["enabled"])
        self.assertEqual(agent["endpoint"], agent_telemetry.DEFAULT_MLFLOW_ENDPOINT)
        self.assertEqual(agent["workspace"], config["namespace"])
        self.assertEqual(agent["experiment_name"], agent_telemetry.EXPERIMENT_NAME)

    def test_agent_relay_version_gate_matches_first_supported_release(self):
        for version, supported in (
            ("0.1.3", False),
            ("0.1.6-rhaiv.2", False),
            ("0.1.6-rhaiv.3", True),
            ("0.1.6-rhaiv.4", True),
            ("0.1.6", True),
            ("0.1.7-beta.1", True),
            ("0.1.5-rhaiv.99", False),
            ("not-a-version", False),
        ):
            with self.subTest(version=version):
                self.assertEqual(
                    agent_telemetry.gateway_supports_agent_relay(version), supported
                )

    def test_explicit_relay_enable_requires_supported_gateway_version(self):
        self.config["gateway"]["version"] = "0.1.3"
        self.config["gateway"]["telemetry"] = {"agent": {"enabled": True}}
        with self.assertRaisesRegex(ValueError, "requires OpenShell 0.1.6-rhaiv.3"):
            self.load()

    def test_omitted_relay_setting_skips_legacy_gateway_without_bootstrap(self):
        self.config["gateway"]["version"] = "0.1.3"
        rendered, _ = self.check_render()
        self.assertNotIn("gatewayConfig", rendered[0])

        cluster = self.cluster()
        cluster.config["gateway"]["version"] = "0.1.3"
        cluster.config["gateway"]["telemetry"]["agent"].pop("enabled")
        errors = io.StringIO()

        with redirect_stderr(errors):
            cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])

        self.assertIn(
            "does not support the agent relay configuration", errors.getvalue()
        )
        self.assertFalse(
            any("create" in args and "token" in args for args, _ in cluster.calls)
        )
        for kind, name in (
            ("serviceaccount", agent_telemetry.WRITER_SA),
            ("secret", agent_telemetry.HEADERS_SECRET),
            ("configmap", agent_telemetry.CA_CONFIGMAP),
        ):
            self.assertNotIn((kind, name), cluster.objects)
        self.assertEqual(self.mlflow_requests, [])

    def test_omitted_relay_setting_bootstraps_on_supported_gateway(self):
        cluster = self._cluster_with_mlflow()
        cluster.config["gateway"]["telemetry"]["agent"].pop("enabled")

        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])

        self.assertEqual(
            [method for method, *_ in self.mlflow_requests], ["GET", "POST"]
        )
        self.assertIn(("secret", agent_telemetry.HEADERS_SECRET), cluster.objects)

    def test_telemetry_preflight_checks_subresources_and_cleanup_permissions(self):
        cluster = self._cluster_with_mlflow()
        cluster.check_agent_telemetry_permissions()
        commands = [args for args, _ in cluster.calls if "can-i" in args]
        normalized = [args[args.index("can-i") + 1 :] for args in commands]
        self.assertIn(
            [
                "create",
                "serviceaccounts",
                "--subresource",
                "token",
                "-n",
                cluster.ns,
            ],
            normalized,
        )
        self.assertIn(
            [
                "create",
                "pods",
                "--subresource",
                "portforward",
                "-n",
                agent_telemetry.MLFLOW_NAMESPACE,
            ],
            normalized,
        )
        for verb, resource in (
            ("get", "leases.coordination.k8s.io"),
            ("create", "leases.coordination.k8s.io"),
            ("patch", "leases.coordination.k8s.io"),
            ("get", "roles"),
            ("delete", "roles"),
            ("get", "rolebindings"),
            ("delete", "rolebindings"),
            ("get", "serviceaccounts"),
            ("delete", "serviceaccounts"),
            ("get", "secrets"),
            ("delete", "secrets"),
            ("get", "configmaps"),
            ("delete", "configmaps"),
        ):
            self.assertIn([verb, resource, "-n", cluster.ns], normalized)
        for verb in ("get", "list", "watch"):
            self.assertIn([verb, "statefulsets.apps", "-n", cluster.ns], normalized)
        for verb in ("get", "create", "update"):
            self.assertIn(
                [verb, "experiments.mlflow.kubeflow.org", "-n", cluster.ns],
                normalized,
            )
        for verb in ("bind", "escalate"):
            self.assertIn(
                [verb, "roles.rbac.authorization.k8s.io", "-n", cluster.ns],
                normalized,
            )

    def test_preflight_warns_when_installer_cannot_delegate_trace_roles(self):
        cluster = self._cluster_with_mlflow()
        run = cluster.run

        def deny_delegation(args, payload=None):
            if "can-i" in args and (
                "experiments.mlflow.kubeflow.org" in args
                or any(verb in args for verb in ("bind", "escalate"))
            ):
                return "no"
            return run(args, payload)

        errors = io.StringIO()
        with (
            patch.object(cluster, "run", side_effect=deny_delegation),
            redirect_stderr(errors),
        ):
            cluster.check_agent_telemetry_permissions()

        self.assertIn(
            "authority to grant the tenant-scoped MLflow experiment", errors.getvalue()
        )

    def test_denied_trace_inventory_skips_telemetry_but_completes_core_install(self):
        cluster = self._cluster_with_mlflow()
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {"name": cluster.ns}}
        original_get = cluster.get

        def deny_trace_role(kind, name, namespaced=True):
            if kind == "role" and name == agent_telemetry.WRITER_ROLE:
                raise RuntimeError("Forbidden")
            return original_get(kind, name, namespaced)

        errors = io.StringIO()
        with (
            patch.object(cluster, "get", side_effect=deny_trace_role),
            redirect_stderr(errors),
        ):
            cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])

        self.assertIn("could not be inspected", errors.getvalue())
        self.assertEqual(
            sum(args[:2] == ["helm", "upgrade"] for args, _ in cluster.calls), 2
        )
        self.assertEqual(self.mlflow_requests, [])
        self.assertNotIn(("secret", agent_telemetry.HEADERS_SECRET), cluster.objects)

    def test_denied_trace_inventory_does_not_block_disabled_core_install(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        cluster.config["gateway"]["telemetry"]["agent"]["enabled"] = False
        original_get = cluster.get

        def deny_trace_role(kind, name, namespaced=True):
            if kind == "role" and name == agent_telemetry.WRITER_ROLE:
                raise RuntimeError("Forbidden")
            return original_get(kind, name, namespaced)

        cluster.calls.clear()
        errors = io.StringIO()
        with (
            patch.object(cluster, "get", side_effect=deny_trace_role),
            redirect_stderr(errors),
        ):
            cluster.install(["g-v2.tgz", "d-v2.tgz"], ["g.json", "d.json"])

        self.assertIn("Trace setup and cleanup will be skipped", errors.getvalue())
        self.assertIn(("secret", agent_telemetry.HEADERS_SECRET), cluster.objects)
        self.assertFalse(
            any("delete" in args and "can-i" not in args for args, _ in cluster.calls)
        )
        self.assertEqual(
            sum(args[:2] == ["helm", "upgrade"] for args, _ in cluster.calls), 2
        )

    def test_missing_gateway_rollout_permission_skips_telemetry_bootstrap(self):
        cluster = self._cluster_with_mlflow()
        cluster.denied_permission = ("watch", "statefulsets.apps")
        output = io.StringIO()
        errors = io.StringIO()

        with redirect_stdout(output), redirect_stderr(errors):
            cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])

        self.assertIn("disabled before bootstrap", errors.getvalue())
        self.assertIn("no trace credentials were provisioned", errors.getvalue())
        self.assertEqual(self.mlflow_requests, [])
        for kind, name in (
            ("serviceaccount", agent_telemetry.WRITER_SA),
            ("serviceaccount", agent_telemetry.BOOTSTRAP_SA),
            ("role", agent_telemetry.WRITER_ROLE),
            ("rolebinding", agent_telemetry.WRITER_ROLE),
            ("secret", agent_telemetry.HEADERS_SECRET),
            ("configmap", agent_telemetry.CA_CONFIGMAP),
        ):
            self.assertNotIn((kind, name), cluster.objects)
        upgrades = [
            args for args, _ in cluster.calls if args[:2] == ["helm", "upgrade"]
        ]
        self.assertEqual(len(upgrades), 2)

    def test_opt_out_preflight_still_checks_trace_resource_cleanup(self):
        cluster = self.cluster()
        cluster.check_agent_telemetry_permissions()
        normalized = [
            args[args.index("can-i") + 1 :]
            for args, _ in cluster.calls
            if "can-i" in args
        ]
        self.assertIn(["delete", "secrets", "-n", cluster.ns], normalized)
        self.assertIn(["delete", "configmaps", "-n", cluster.ns], normalized)
        self.assertFalse(
            any(
                args[:2] == ["create", "serviceaccounts"] and "--subresource" in args
                for args in normalized
            )
        )
        self.assertFalse(
            any(agent_telemetry.MLFLOW_NAMESPACE in args for args in normalized)
        )

    def test_rejects_cross_tenant_workspace_and_untrusted_endpoint(self):
        for agent in (
            {"workspace": "another-tenant"},
            {"endpoint": "http://mlflow.redhat-ods-applications.svc:8443/mlflow"},
            {
                "endpoint": "https://user:password@mlflow.redhat-ods-applications.svc/mlflow"
            },
            {"endpoint": "https://mlflow.redhat-ods-applications.svc/mlflow?x=y"},
            {"endpoint": "https://mlflow.other-namespace.svc/mlflow"},
        ):
            self.config["gateway"]["telemetry"] = {"agent": agent}
            with self.subTest(agent=agent), self.assertRaises(ValueError):
                self.load()

    def test_rejects_invalid_mlflow_service_port(self):
        self.config["gateway"]["telemetry"] = {
            "agent": {"endpoint": "https://mlflow.redhat-ods-applications.svc:0/mlflow"}
        }
        with self.assertRaisesRegex(ValueError, "invalid port"):
            self.load()

    def test_rejects_unmanaged_telemetry_fields(self):
        for key, value in (
            ("gatewayConfig", {}),
            ("headers", {}),
            ("headers_file", "/tmp/headers"),
            ("ca_file", "/tmp/ca.crt"),
            ("extraVolumes", []),
            ("mounts", []),
        ):
            self.config["gateway"]["telemetry"] = {
                "agent": {"enabled": True, key: value}
            }
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(ValueError, "Unknown configuration fields"),
            ):
                self.load()

    def test_enabled_must_be_boolean(self):
        for value in ("true", 1, 0):
            self.config["gateway"]["telemetry"] = {"agent": {"enabled": value}}
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ValueError, "must be a boolean"),
            ):
                self.load()

    def test_gateway_config_remains_installer_owned(self):
        self.config["gateway"]["gatewayConfig"] = {
            "openshell.gateway.otlp.agent": {"enabled": True}
        }
        with self.assertRaisesRegex(ValueError, "gatewayConfig is managed"):
            self.load()

    def test_gateway_must_be_an_object_before_managed_field_validation(self):
        self.config["gateway"] = None
        with self.assertRaisesRegex(
            ValueError, "Configuration sections must be JSON objects"
        ):
            self.load()

    def test_disabled_relay_is_not_bootstrapped(self):
        self.config["gateway"]["telemetry"] = {"agent": {"enabled": False}}
        cluster = self.cluster()
        cluster.objects[("service", "mlflow")] = self._mlflow_service()
        cluster.objects[("endpoints", "mlflow")] = self._mlflow_endpoints()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.assertEqual(self.mlflow_requests, [])
        self.assertNotIn(("serviceaccount", agent_telemetry.WRITER_SA), cluster.objects)
        self.assertNotIn(("secret", agent_telemetry.HEADERS_SECRET), cluster.objects)
        self.assertIn(("secret", "openshell-client-tls"), cluster.objects)
        self.assertFalse(
            any(
                "get" in args and ("deployment" in args or "statefulset" in args)
                for args, _ in cluster.calls
            )
        )

    def test_mlflow_bootstrap_uses_configured_service_authority(self):
        settings = agent_telemetry.validate_settings(
            {
                "endpoint": "https://mlflow.redhat-ods-applications.svc.cluster.local:8443/mlflow"
            },
            self.config["namespace"],
        )
        with (
            patch.object(agent_telemetry.ssl, "SSLContext") as ssl_context,
            patch.object(
                agent_telemetry, "_ForwardedHTTPSConnection"
            ) as connection_class,
        ):
            response = connection_class.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b"{}"

            self.mlflow_request_patch.stop()
            agent_telemetry._mlflow_request(
                settings,
                43123,
                "-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----",
                "GET",
                "/api/2.0/mlflow/experiments/get-by-name",
                "bootstrap-token",
            )

        self.assertEqual(
            connection_class.call_args.args[:2],
            ("mlflow.redhat-ods-applications.svc", 43123),
        )
        self.assertEqual(
            connection_class.return_value.request.call_args.kwargs["headers"]["Host"],
            "mlflow.redhat-ods-applications.svc:8443",
        )
        ssl_context.return_value.load_verify_locations.assert_called_once()

    def test_check_renders_fixed_gateway_config_and_gateway_only_mounts(self):
        self.config["gateway"]["telemetry"] = {"agent": {"enabled": True}}
        rendered, _ = self.check_render()
        gateway, dashboard = rendered
        agent_config = gateway["gatewayConfig"]["openshell.gateway.otlp.agent"]
        self.assertEqual(
            agent_config["endpoint"],
            "https://mlflow.redhat-ods-applications.svc:8443/mlflow",
        )
        self.assertEqual(agent_config["protocol"], "http/protobuf")
        self.assertIs(agent_config["enabled"], True)
        volumes = {item["name"]: item for item in gateway["server"]["extraVolumes"]}
        mounts = {item["name"]: item for item in gateway["server"]["extraVolumeMounts"]}
        self.assertEqual(
            volumes["mlflow-headers"]["secret"]["secretName"],
            agent_telemetry.HEADERS_SECRET,
        )
        self.assertEqual(mounts["mlflow-headers"]["subPath"], "headers")
        self.assertTrue(mounts["mlflow-headers"]["readOnly"])
        self.assertTrue(mounts["mlflow-ca"]["readOnly"])
        self.assertNotIn("extraVolumes", dashboard.get("server", {}))

    def test_bootstrap_uses_mlflow_api_and_persists_actual_experiment_id(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.assertEqual(
            cluster.objects[("configmap", installer.INSTALL_STATE)]["data"][
                "mlflow-experiment-id"
            ],
            "42",
        )
        self.assertEqual(
            [method for method, *_ in self.mlflow_requests], ["GET", "POST"]
        )
        self.assertTrue(
            all(
                "/api/2.0/mlflow/experiments/" in path
                for _, path, *_ in self.mlflow_requests
            )
        )
        self.assertFalse(
            any(
                "experiments.mlflow.kubeflow.org" in args and "can-i" not in args
                for args, _ in cluster.calls
            )
        )
        bootstrap_resources = [
            json.loads(payload)
            for args, payload in cluster.calls
            if "apply" in args
            and payload
            and json.loads(payload)["metadata"]["name"]
            in {agent_telemetry.BOOTSTRAP_SA, agent_telemetry.BOOTSTRAP_ROLE}
        ]
        bootstrap_names = {
            (resource["kind"].lower(), resource["metadata"]["name"])
            for resource in bootstrap_resources
        }
        self.assertEqual(
            {kind for kind, _ in bootstrap_names},
            {"serviceaccount", "role", "rolebinding"},
        )
        for resource in bootstrap_names:
            self.assertNotIn(resource, cluster.objects)
        bootstrap_role = json.loads(
            next(
                payload
                for args, payload in cluster.calls
                if "apply" in args
                and payload
                and f'"name": "{agent_telemetry.BOOTSTRAP_ROLE}"' in payload
                and '"kind": "Role"' in payload
            )
        )
        self.assertEqual(bootstrap_role["rules"][0]["verbs"], ["get", "create"])

    def test_trace_install_lock_covers_both_releases_and_is_released(self):
        cluster = self._cluster_with_mlflow()

        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])

        lock = cluster.objects[("lease", agent_telemetry.INSTALL_LOCK_LEASE)]
        self.assertEqual(lock["spec"]["holderIdentity"], "")
        commands = [args for args, _ in cluster.calls]
        lock_create = next(
            i
            for i, (args, payload) in enumerate(cluster.calls)
            if "create" in args
            and payload
            and agent_telemetry.INSTALL_LOCK_LEASE in payload
        )
        bootstrap_identity_apply = next(
            i
            for i, (args, payload) in enumerate(cluster.calls)
            if "apply" in args
            and payload
            and f'"name": "{agent_telemetry.BOOTSTRAP_SA}"' in payload
        )
        gateway_upgrade = next(
            i
            for i, args in enumerate(commands)
            if args[:2] == ["helm", "upgrade"] and args[3] == "openshell"
        )
        dashboard_upgrade = next(
            i
            for i, args in enumerate(commands)
            if args[:2] == ["helm", "upgrade"] and args[3] == "openshell-dashboard"
        )
        lock_release = max(
            i
            for i, (args, payload) in enumerate(cluster.calls)
            if "patch" in args
            and "lease" in args
            and agent_telemetry.INSTALL_LOCK_LEASE in args
            and payload
        )
        self.assertLess(lock_create, gateway_upgrade)
        self.assertLess(lock_create, bootstrap_identity_apply)
        self.assertLess(bootstrap_identity_apply, gateway_upgrade)
        self.assertLess(dashboard_upgrade, lock_release)

    def test_trace_install_lock_rejects_active_and_reclaims_expired_lease(self):
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {
            "metadata": {
                "name": cluster.ns,
                "labels": {installer.OWNER: installer.OWNER_VALUE},
            }
        }
        cluster.objects[("configmap", installer.INSTALL_STATE)] = {
            "metadata": {"labels": {installer.OWNER: installer.OWNER_VALUE}}
        }
        holder, duration = "active-run", 600
        lock = agent_telemetry._lease_resource(cluster, holder)
        lock["spec"]["leaseDurationSeconds"] = duration
        cluster.create(lock)

        with (
            self.assertRaisesRegex(RuntimeError, "Another installer is changing"),
            agent_telemetry.trace_install_lock(cluster, wait=False),
        ):
            pass

        self.assertEqual(
            cluster.objects[("lease", agent_telemetry.INSTALL_LOCK_LEASE)]["spec"][
                "holderIdentity"
            ],
            holder,
        )
        lease = cluster.objects[("lease", agent_telemetry.INSTALL_LOCK_LEASE)]
        lease["spec"]["renewTime"] = (
            datetime.now(UTC) - timedelta(seconds=120)
        ).isoformat()
        lease["spec"]["leaseDurationSeconds"] = 60

        with agent_telemetry.trace_install_lock(cluster, wait=False) as lock:
            self.assertEqual(
                cluster.objects[("lease", agent_telemetry.INSTALL_LOCK_LEASE)]["spec"][
                    "holderIdentity"
                ],
                lock.holder,
            )

        self.assertEqual(
            cluster.objects[("lease", agent_telemetry.INSTALL_LOCK_LEASE)]["spec"][
                "holderIdentity"
            ],
            "",
        )
        lease_patch = next(
            payload
            for args, payload in cluster.calls
            if "patch" in args and agent_telemetry.INSTALL_LOCK_LEASE in args
        )
        self.assertEqual(json.loads(lease_patch)[0]["op"], "test")

    def test_bootstrap_reports_exact_resources_when_cleanup_fails(self):
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {
            "metadata": {
                "name": cluster.ns,
                "labels": {installer.OWNER: installer.OWNER_VALUE},
            }
        }
        cluster.objects[("configmap", agent_telemetry.INSTALL_STATE)] = {
            "metadata": {"labels": {installer.OWNER: installer.OWNER_VALUE}}
        }
        original_run = cluster.run
        rolebinding_delete_failed = False

        def fail_rolebinding_delete_once(args, payload=None):
            nonlocal rolebinding_delete_failed
            if (
                "delete" in args
                and args[args.index("delete") + 1 : args.index("delete") + 3]
                == ["rolebinding", agent_telemetry.BOOTSTRAP_ROLE]
                and not rolebinding_delete_failed
            ):
                rolebinding_delete_failed = True
                raise RuntimeError("forbidden")
            return original_run(args, payload)

        with (
            patch.object(
                agent_telemetry,
                "get_or_create_experiment",
                side_effect=agent_telemetry.MLflowAPIError(503, "/experiments"),
            ),
            patch.object(cluster, "run", side_effect=fail_rolebinding_delete_once),
            self.assertRaisesRegex(
                RuntimeError, "bootstrap cleanup also failed"
            ) as raised,
        ):
            agent_telemetry._bootstrap_experiment(
                cluster,
                {"endpoint": "https://mlflow.test.svc/mlflow", "workspace": cluster.ns},
                "-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----",
            )

        message = str(raised.exception)
        self.assertIn("HTTP 503", message)
        self.assertIn("RoleBinding openshell-agent-trace-bootstrap", message)
        self.assertIn("forbidden", message)
        self.assertIn(("rolebinding", agent_telemetry.BOOTSTRAP_ROLE), cluster.objects)
        self.assertNotIn(("role", agent_telemetry.BOOTSTRAP_ROLE), cluster.objects)
        self.assertNotIn(
            ("serviceaccount", agent_telemetry.BOOTSTRAP_SA), cluster.objects
        )
        agent_telemetry.cleanup_bootstrap_identity(cluster)
        self.assertNotIn(
            ("rolebinding", agent_telemetry.BOOTSTRAP_ROLE), cluster.objects
        )

    def test_rerun_upgrade_reuses_experiment_without_creating_a_duplicate(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["gateway-v1.tgz", "dashboard-v1.tgz"], ["g.json", "d.json"])

        state_key = ("configmap", installer.INSTALL_STATE)
        first_experiment_id = cluster.objects[state_key]["data"]["mlflow-experiment-id"]
        self.assertEqual(first_experiment_id, "42")
        self.assertEqual(
            [method for method, *_ in self.mlflow_requests], ["GET", "POST"]
        )

        first_helm_upgrade_count = sum(
            args[:2] == ["helm", "upgrade"] for args, _ in cluster.calls
        )
        # A rerun re-resolves the experiment by name; GET must reuse it without
        # another create while exercising the normal Helm upgrade path.
        cluster.install(["gateway-v2.tgz", "dashboard-v2.tgz"], ["g.json", "d.json"])

        self.assertEqual(
            cluster.objects[state_key]["data"]["mlflow-experiment-id"],
            first_experiment_id,
        )
        self.assertEqual(
            [method for method, *_ in self.mlflow_requests], ["GET", "POST", "GET"]
        )
        self.assertEqual(len(self.mlflow_experiments), 1)

        upgrade_calls = [
            args for args, _ in cluster.calls if args[:2] == ["helm", "upgrade"]
        ][first_helm_upgrade_count:]
        self.assertEqual(len(upgrade_calls), 2)
        self.assertTrue(all("--reset-values" in args for args in upgrade_calls))
        self.assertTrue(any("gateway-v2.tgz" in args for args in upgrade_calls))
        self.assertTrue(any("dashboard-v2.tgz" in args for args in upgrade_calls))

    def test_rerun_resolves_recreated_experiment_id_without_creating_duplicate(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["gateway-v1.tgz", "dashboard-v1.tgz"], ["g.json", "d.json"])

        endpoint = agent_telemetry.DEFAULT_MLFLOW_ENDPOINT
        experiment_key = (endpoint, agent_telemetry.EXPERIMENT_NAME)
        self.assertEqual(self.mlflow_experiments[experiment_key], "42")

        # Simulate the managed MLflow backend replacing the experiment while
        # retaining the same endpoint, workspace, and name.
        self.mlflow_experiments[experiment_key] = "73"
        cluster.install(["gateway-v2.tgz", "dashboard-v2.tgz"], ["g.json", "d.json"])

        state = cluster.objects[("configmap", installer.INSTALL_STATE)]["data"]
        self.assertEqual(state[agent_telemetry.EXPERIMENT_ID_KEY], "73")
        headers = agent_telemetry._decode_headers_secret(
            cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)]
        )
        self.assertEqual(headers["x-mlflow-experiment-id"], "73")
        self.assertEqual(
            [method for method, *_ in self.mlflow_requests], ["GET", "POST", "GET"]
        )
        self.assertEqual(len(self.mlflow_experiments), 1)

    def test_service_ca_rotation_restarts_gateway_without_rotating_writer_token(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        state = cluster.objects[("configmap", agent_telemetry.INSTALL_STATE)]["data"]
        original_token_fingerprint = state[agent_telemetry.WRITER_TOKEN_FINGERPRINT_KEY]
        rotated_ca = (
            "-----BEGIN CERTIFICATE-----\nreplacement-ca\n-----END CERTIFICATE-----\n"
        )
        cluster.objects[("configmap", agent_telemetry.CA_CONFIGMAP)]["data"][
            "service-ca.crt"
        ] = rotated_ca
        cluster.calls.clear()

        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])

        self.assertEqual(
            state[agent_telemetry.WRITER_TOKEN_FINGERPRINT_KEY],
            original_token_fingerprint,
        )
        self.assertEqual(
            state[agent_telemetry.CA_BUNDLE_FINGERPRINT_KEY],
            agent_telemetry._ca_bundle_fingerprint(rotated_ca),
        )
        self.assertEqual(
            state[agent_telemetry.GATEWAY_CA_FINGERPRINT_KEY],
            agent_telemetry._ca_bundle_fingerprint(rotated_ca),
        )
        self.assertFalse(
            any(
                "create" in args
                and "token" in args
                and agent_telemetry.WRITER_SA in args
                for args, _ in cluster.calls
            )
        )
        self.assertTrue(
            any("rollout" in args and "restart" in args for args, _ in cluster.calls)
        )

    def test_changed_mlflow_endpoint_resolves_experiment_again(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["gateway-v1.tgz", "dashboard-v1.tgz"], ["g.json", "d.json"])

        endpoint = "https://mlflow-alt.redhat-ods-applications.svc:8443/mlflow"
        service = self._mlflow_service()
        service["metadata"]["name"] = "mlflow-alt"
        endpoints = self._mlflow_endpoints()
        endpoints["metadata"] = {"name": "mlflow-alt"}
        cluster.objects[("service", "mlflow-alt")] = service
        cluster.objects[("endpoints", "mlflow-alt")] = endpoints
        cluster.config["gateway"]["telemetry"]["agent"]["endpoint"] = endpoint + "/"
        self.mlflow_experiments[(endpoint, agent_telemetry.EXPERIMENT_NAME)] = "73"

        cluster.install(["gateway-v2.tgz", "dashboard-v2.tgz"], ["g.json", "d.json"])

        state = cluster.objects[("configmap", installer.INSTALL_STATE)]["data"]
        self.assertEqual(state[agent_telemetry.MLFLOW_ENDPOINT_KEY], endpoint)
        self.assertEqual(state[agent_telemetry.EXPERIMENT_ID_KEY], "73")
        self.assertEqual(
            [method for method, *_ in self.mlflow_requests], ["GET", "POST", "GET"]
        )
        headers = agent_telemetry._decode_headers_secret(
            cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)]
        )
        self.assertEqual(headers["x-mlflow-experiment-id"], "73")

    def test_cleanup_attempts_all_resources_and_revokes_writer_first(self):
        cluster = self.cluster()
        cluster.objects[("namespace", cluster.ns)] = {
            "metadata": {
                "name": cluster.ns,
                "labels": {installer.OWNER: installer.OWNER_VALUE},
            }
        }
        cluster.objects[("configmap", installer.INSTALL_STATE)] = {
            "metadata": {
                "name": installer.INSTALL_STATE,
                "labels": {installer.OWNER: installer.OWNER_VALUE},
            },
            "data": cluster.identity_state(),
        }
        owned = installer.OWNER_VALUE
        for kind, name in (
            ("rolebinding", agent_telemetry.WRITER_ROLE),
            ("role", agent_telemetry.WRITER_ROLE),
            ("serviceaccount", agent_telemetry.WRITER_SA),
            ("secret", agent_telemetry.HEADERS_SECRET),
            ("configmap", agent_telemetry.CA_CONFIGMAP),
            ("role", agent_telemetry.BOOTSTRAP_ROLE),
            ("serviceaccount", agent_telemetry.BOOTSTRAP_SA),
        ):
            cluster.objects[(kind, name)] = {
                "metadata": {"name": name, "labels": {installer.OWNER: owned}}
            }
        cluster.objects[("rolebinding", agent_telemetry.BOOTSTRAP_ROLE)] = {
            "metadata": {"name": agent_telemetry.BOOTSTRAP_ROLE, "labels": {}}
        }

        with self.assertRaisesRegex(
            RuntimeError, "rolebinding/openshell-agent-trace-bootstrap"
        ):
            agent_telemetry.cleanup_trace_resources(cluster)

        self.assertNotIn(("rolebinding", agent_telemetry.WRITER_ROLE), cluster.objects)
        self.assertNotIn(("role", agent_telemetry.WRITER_ROLE), cluster.objects)
        self.assertNotIn(("serviceaccount", agent_telemetry.WRITER_SA), cluster.objects)
        self.assertNotIn(("secret", agent_telemetry.HEADERS_SECRET), cluster.objects)
        self.assertNotIn(("configmap", agent_telemetry.CA_CONFIGMAP), cluster.objects)
        self.assertNotIn(("role", agent_telemetry.BOOTSTRAP_ROLE), cluster.objects)
        self.assertNotIn(
            ("serviceaccount", agent_telemetry.BOOTSTRAP_SA), cluster.objects
        )
        self.assertIn(("rolebinding", agent_telemetry.BOOTSTRAP_ROLE), cluster.objects)
        deletions = [
            args[args.index("delete") + 1 : args.index("delete") + 3]
            for args, _ in cluster.calls
            if "delete" in args
        ]
        self.assertEqual(deletions[0], ["rolebinding", agent_telemetry.WRITER_ROLE])

    def test_writer_role_has_only_tenant_scoped_update_permission(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        role = cluster.objects[("role", agent_telemetry.WRITER_ROLE)]
        self.assertEqual(role["metadata"]["namespace"], cluster.ns)
        self.assertEqual(
            role["rules"],
            [
                {
                    "apiGroups": ["mlflow.kubeflow.org"],
                    "resources": ["experiments"],
                    "verbs": ["update"],
                }
            ],
        )
        self.assertEqual(
            cluster.objects[("rolebinding", agent_telemetry.WRITER_ROLE)]["subjects"][
                0
            ]["namespace"],
            cluster.ns,
        )
        binding = cluster.objects[("rolebinding", agent_telemetry.WRITER_ROLE)]
        self.assertEqual(binding["metadata"]["namespace"], cluster.ns)
        writer = cluster.objects[("serviceaccount", agent_telemetry.WRITER_SA)]
        self.assertFalse(writer["automountServiceAccountToken"])
        self.assertNotIn(("clusterrole", agent_telemetry.WRITER_ROLE), cluster.objects)
        self.assertNotIn(
            ("clusterrolebinding", agent_telemetry.WRITER_ROLE), cluster.objects
        )

    def test_secret_is_one_header_file_and_token_never_appears_in_argv(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        secret = cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)]
        self.assertEqual(set(secret["data"]), {"headers"})
        headers_text = base64.b64decode(secret["data"]["headers"]).decode()
        self.assertIn("authorization=Bearer ", headers_text)
        self.assertIn(f"x-mlflow-workspace={cluster.ns}", headers_text)
        self.assertIn("x-mlflow-experiment-id=42", headers_text)
        self.assertTrue(
            all("fake-signature" not in " ".join(args) for args, _ in cluster.calls)
        )
        secret_apply = next(
            payload
            for args, payload in cluster.calls
            if "apply" in args and payload and '"kind": "Secret"' in payload
        )
        self.assertNotIn(
            "fake-signature",
            " ".join(arg for args, _ in cluster.calls for arg in args),
        )
        applied_secret = json.loads(secret_apply)
        headers = base64.b64decode(applied_secret["data"]["headers"]).decode()
        self.assertIn("fake-signature", headers)

    def test_existing_writer_token_is_reused_until_near_expiry(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        first_token_requests = sum(
            "create" in args and "token" in args and agent_telemetry.WRITER_SA in args
            for args, _ in cluster.calls
        )
        cluster.calls.clear()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        second_token_requests = sum(
            "create" in args and "token" in args and agent_telemetry.WRITER_SA in args
            for args, _ in cluster.calls
        )
        self.assertEqual(first_token_requests, 1)
        self.assertEqual(second_token_requests, 0)

    def test_existing_writer_token_is_renewed_for_the_rollout_window(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        secret = cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)]
        headers = agent_telemetry._decode_headers_secret(secret)
        old_token = headers["authorization"].removeprefix("Bearer ")
        short_lived_token = self.token_with_expiry(
            old_token, int(time.time()) + 15 * 60
        )
        short_lived_expiry = agent_telemetry.token_expiry(short_lived_token)
        state = cluster.objects[("configmap", agent_telemetry.INSTALL_STATE)]
        state["data"][agent_telemetry.GATEWAY_TOKEN_FINGERPRINT_KEY] = (
            agent_telemetry._token_fingerprint(short_lived_token)
        )
        headers["authorization"] = "Bearer " + short_lived_token
        secret["data"]["headers"] = base64.b64encode(
            "\n".join(f"{key}={value}" for key, value in headers.items()).encode()
        ).decode()
        cluster.calls.clear()

        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])

        new_secret = cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)]
        new_token = agent_telemetry._decode_headers_secret(new_secret)[
            "authorization"
        ].removeprefix("Bearer ")
        token_requests = sum(
            "create" in args and "token" in args and agent_telemetry.WRITER_SA in args
            for args, _ in cluster.calls
        )
        self.assertEqual(token_requests, 1)
        self.assertGreater(agent_telemetry.token_expiry(new_token), short_lived_expiry)
        self.assertTrue(
            any("rollout" in args and "restart" in args for args, _ in cluster.calls)
        )

    def test_install_refreshes_and_restarts_if_rollout_consumes_token_lifetime(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        cluster.calls.clear()
        refresh = agent_telemetry.refresh_gateway_token_if_expiring

        def expire_before_final_check(installer_instance):
            secret = installer_instance.get("secret", agent_telemetry.HEADERS_SECRET)
            headers = agent_telemetry._decode_headers_secret(secret)
            token = headers["authorization"].removeprefix("Bearer ")
            expired_during_rollout = self.token_with_expiry(token, int(time.time()) + 1)
            agent_telemetry.ensure_headers_secret(
                installer_instance,
                expired_during_rollout,
                headers["x-mlflow-workspace"],
                headers["x-mlflow-experiment-id"],
            )
            return refresh(installer_instance)

        with patch.object(
            agent_telemetry,
            "refresh_gateway_token_if_expiring",
            side_effect=expire_before_final_check,
        ):
            cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])

        self.assertTrue(
            any("rollout" in args and "restart" in args for args, _ in cluster.calls)
        )
        state = cluster.objects[("configmap", agent_telemetry.INSTALL_STATE)]["data"]
        self.assertEqual(
            state[agent_telemetry.GATEWAY_TOKEN_FINGERPRINT_KEY],
            state[agent_telemetry.WRITER_TOKEN_FINGERPRINT_KEY],
        )

    def test_final_token_refresh_uses_newer_experiment_id(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        secret = cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)]
        headers = agent_telemetry._decode_headers_secret(secret)
        expired_token = self.token_with_expiry(
            headers["authorization"].removeprefix("Bearer "), int(time.time()) - 1
        )
        agent_telemetry.ensure_headers_secret(
            cluster,
            expired_token,
            headers["x-mlflow-workspace"],
            headers["x-mlflow-experiment-id"],
        )
        request_token = agent_telemetry.request_token

        def update_experiment_during_token_request(installer_instance, *args, **kwargs):
            agent_telemetry.ensure_headers_secret(
                installer_instance,
                expired_token,
                headers["x-mlflow-workspace"],
                "81",
            )
            return request_token(installer_instance, *args, **kwargs)

        with patch.object(
            agent_telemetry,
            "request_token",
            side_effect=update_experiment_during_token_request,
        ):
            fingerprint, refreshed = agent_telemetry.refresh_gateway_token_if_expiring(
                cluster
            )

        updated_headers = agent_telemetry._decode_headers_secret(
            cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)]
        )
        self.assertTrue(refreshed)
        self.assertEqual(updated_headers["x-mlflow-experiment-id"], "81")
        self.assertEqual(
            fingerprint,
            agent_telemetry._token_fingerprint(
                updated_headers["authorization"].removeprefix("Bearer ")
            ),
        )

    def test_final_token_refresh_rejects_concurrent_experiment_update(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        state = cluster.objects[("configmap", installer.INSTALL_STATE)]["data"]
        recorded_writer_fingerprint = state[
            agent_telemetry.WRITER_TOKEN_FINGERPRINT_KEY
        ]
        secret = cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)]
        headers = agent_telemetry._decode_headers_secret(secret)
        expired_token = self.token_with_expiry(
            headers["authorization"].removeprefix("Bearer "), int(time.time()) - 1
        )
        agent_telemetry.ensure_headers_secret(
            cluster,
            expired_token,
            headers["x-mlflow-workspace"],
            headers["x-mlflow-experiment-id"],
        )
        run = cluster.run
        concurrent_update = False

        def update_before_patch(args, payload=None):
            nonlocal concurrent_update
            if "--type=json" in args and not concurrent_update:
                concurrent_update = True
                current_secret = cluster.get("secret", agent_telemetry.HEADERS_SECRET)
                current_headers = agent_telemetry._decode_headers_secret(current_secret)
                agent_telemetry.ensure_headers_secret(
                    cluster,
                    expired_token,
                    current_headers["x-mlflow-workspace"],
                    "91",
                )
            return run(args, payload)

        with (
            patch.object(cluster, "run", side_effect=update_before_patch),
            self.assertRaisesRegex(
                RuntimeError, "Could not update the MLflow trace headers Secret"
            ),
        ):
            agent_telemetry.refresh_gateway_token_if_expiring(cluster)

        updated_headers = agent_telemetry._decode_headers_secret(
            cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)]
        )
        self.assertTrue(concurrent_update)
        self.assertEqual(updated_headers["x-mlflow-experiment-id"], "91")
        self.assertEqual(
            state[agent_telemetry.WRITER_TOKEN_FINGERPRINT_KEY],
            recorded_writer_fingerprint,
        )

    def test_install_restarts_gateway_for_token_updated_during_final_check(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        state = cluster.objects[("configmap", agent_telemetry.INSTALL_STATE)]["data"]
        loaded_fingerprint = state[agent_telemetry.GATEWAY_TOKEN_FINGERPRINT_KEY]
        secret = cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)]
        headers = agent_telemetry._decode_headers_secret(secret)
        current_token = headers["authorization"].removeprefix("Bearer ")
        concurrent_token = self.token_with_expiry(
            current_token, agent_telemetry.token_expiry(current_token) + 3600
        )

        def concurrent_update(installer_instance):
            agent_telemetry.ensure_headers_secret(
                installer_instance,
                concurrent_token,
                headers["x-mlflow-workspace"],
                headers["x-mlflow-experiment-id"],
            )
            agent_telemetry.record_token_fingerprint(
                installer_instance, concurrent_token
            )
            return agent_telemetry._token_fingerprint(concurrent_token), False

        with patch.object(
            agent_telemetry,
            "refresh_gateway_token_if_expiring",
            side_effect=concurrent_update,
        ):
            cluster.install(["g-v2.tgz", "d-v2.tgz"], ["g.json", "d.json"])

        state = cluster.objects[("configmap", agent_telemetry.INSTALL_STATE)]["data"]
        token_fingerprint = agent_telemetry._token_fingerprint(concurrent_token)
        self.assertNotEqual(
            state[agent_telemetry.GATEWAY_TOKEN_FINGERPRINT_KEY], loaded_fingerprint
        )
        self.assertEqual(
            state[agent_telemetry.GATEWAY_TOKEN_FINGERPRINT_KEY], token_fingerprint
        )
        self.assertEqual(
            state[agent_telemetry.WRITER_TOKEN_FINGERPRINT_KEY], token_fingerprint
        )
        self.assertTrue(
            any("rollout" in args and "restart" in args for args, _ in cluster.calls)
        )

    def test_final_token_refresh_failure_does_not_fail_completed_install(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        cluster.calls.clear()
        errors = io.StringIO()

        with (
            patch.object(
                agent_telemetry,
                "refresh_gateway_token_if_expiring",
                side_effect=RuntimeError("temporary token refresh failure"),
            ),
            redirect_stderr(errors),
        ):
            cluster.install(["g-v2.tgz", "d-v2.tgz"], ["g.json", "d.json"])

        self.assertIn("releases were installed", errors.getvalue())
        self.assertIn("temporary token refresh failure", errors.getvalue())
        upgrades = [
            args for args, _ in cluster.calls if args[:2] == ["helm", "upgrade"]
        ]
        self.assertEqual(len(upgrades), 2)

    def test_final_gateway_restart_failure_does_not_mark_token_as_loaded(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        state = cluster.objects[("configmap", agent_telemetry.INSTALL_STATE)]["data"]
        original_loaded_fingerprint = state[
            agent_telemetry.GATEWAY_TOKEN_FINGERPRINT_KEY
        ]
        errors = io.StringIO()

        with (
            patch.object(
                agent_telemetry,
                "refresh_gateway_token_if_expiring",
                return_value=("f" * 64, True),
            ),
            patch.object(
                agent_telemetry,
                "restart_gateway",
                side_effect=RuntimeError("temporary rollout failure"),
            ),
            redirect_stderr(errors),
        ):
            cluster.install(["g-v2.tgz", "d-v2.tgz"], ["g.json", "d.json"])

        self.assertIn("temporary rollout failure", errors.getvalue())
        state = cluster.objects[("configmap", agent_telemetry.INSTALL_STATE)]["data"]
        self.assertEqual(
            state[agent_telemetry.GATEWAY_TOKEN_FINGERPRINT_KEY],
            original_loaded_fingerprint,
        )

    def test_writer_token_without_service_account_uid_is_renewed(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        legacy_token = (
            "header."
            + base64.urlsafe_b64encode(
                json.dumps({"exp": int(time.time()) + 60 * 60}).encode()
            )
            .decode()
            .rstrip("=")
            + ".signature"
        )
        secret = cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)]
        content = agent_telemetry._headers_text(legacy_token, cluster.ns, "42").encode()
        secret["data"]["headers"] = base64.b64encode(content).decode()
        cluster.calls.clear()

        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])

        self.assertEqual(
            sum(
                "create" in args
                and "token" in args
                and agent_telemetry.WRITER_SA in args
                for args, _ in cluster.calls
            ),
            1,
        )

    def test_recreated_writer_service_account_renews_bound_token(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        old_secret = cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)]
        old_token = agent_telemetry._decode_headers_secret(old_secret)[
            "authorization"
        ].removeprefix("Bearer ")
        old_uid = agent_telemetry.token_service_account_uid(old_token)

        cluster.objects.pop(("serviceaccount", agent_telemetry.WRITER_SA))
        cluster.calls.clear()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])

        new_secret = cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)]
        new_token = agent_telemetry._decode_headers_secret(new_secret)[
            "authorization"
        ].removeprefix("Bearer ")
        new_uid = cluster.objects[("serviceaccount", agent_telemetry.WRITER_SA)][
            "metadata"
        ]["uid"]
        token_requests = sum(
            "create" in args and "token" in args and agent_telemetry.WRITER_SA in args
            for args, _ in cluster.calls
        )
        self.assertEqual(token_requests, 1)
        self.assertNotEqual(old_uid, new_uid)
        self.assertEqual(agent_telemetry.token_service_account_uid(new_token), new_uid)
        self.assertNotEqual(new_token, old_token)

    def test_gateway_token_marker_rejects_token_near_expiry(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        secret = cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)]
        headers = agent_telemetry._decode_headers_secret(secret)
        token = self.token_with_expiry(
            headers["authorization"].removeprefix("Bearer "), int(time.time()) + 60
        )
        agent_telemetry.ensure_headers_secret(
            cluster,
            token,
            headers["x-mlflow-workspace"],
            headers["x-mlflow-experiment-id"],
        )

        with self.assertRaisesRegex(
            ValueError, "expires before the configured safety window"
        ):
            agent_telemetry.mark_gateway_token_loaded(
                cluster, agent_telemetry._token_fingerprint(token)
            )

    def test_token_request_rejects_grant_too_short_for_rollout_before_use(self):
        cluster = self.cluster()
        with (
            patch.object(
                agent_telemetry,
                "token_expiry",
                return_value=int(time.time()) + 30,
            ),
            self.assertRaisesRegex(
                ValueError, "expires before the operation can complete"
            ),
        ):
            agent_telemetry.request_token(
                cluster,
                agent_telemetry.WRITER_SA,
                "24h",
                minimum_lifetime=60,
            )

    def test_retry_restarts_gateway_when_token_was_not_marked_loaded(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        state = cluster.objects[("configmap", installer.INSTALL_STATE)]
        state["data"].pop(agent_telemetry.GATEWAY_TOKEN_FINGERPRINT_KEY)

        with (
            patch.object(
                agent_telemetry,
                "restart_gateway",
                side_effect=RuntimeError("gateway restart failed"),
            ),
            self.assertRaisesRegex(RuntimeError, "gateway restart failed"),
        ):
            cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])

        self.assertNotIn(
            agent_telemetry.GATEWAY_TOKEN_FINGERPRINT_KEY,
            state["data"],
        )
        cluster.calls.clear()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.assertTrue(
            any("rollout" in args and "restart" in args for args, _ in cluster.calls)
        )
        self.assertEqual(
            state["data"][agent_telemetry.GATEWAY_TOKEN_FINGERPRINT_KEY],
            state["data"][agent_telemetry.WRITER_TOKEN_FINGERPRINT_KEY],
        )

    def test_existing_writer_token_above_max_lifetime_is_replaced(self):
        cluster = self._cluster_with_mlflow()
        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        secret = cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)]
        headers = agent_telemetry._decode_headers_secret(secret)
        valid_token = headers["authorization"].removeprefix("Bearer ")
        self.assertEqual(
            agent_telemetry.current_writer_token(
                cluster, cluster.ns, "42", minimum_lifetime=300
            ),
            valid_token,
        )
        headers["authorization"] = "Bearer " + self.token_with_expiry(
            valid_token, int(time.time()) + 3 * 24 * 60 * 60
        )
        secret["data"]["headers"] = base64.b64encode(
            "\n".join(f"{key}={value}" for key, value in headers.items()).encode()
        ).decode()
        self.assertIsNone(
            agent_telemetry.current_writer_token(
                cluster, cluster.ns, "42", minimum_lifetime=300
            )
        )
        cluster.calls.clear()

        cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.assertEqual(
            sum(
                "create" in args
                and "token" in args
                and agent_telemetry.WRITER_SA in args
                for args, _ in cluster.calls
            ),
            1,
        )

    def test_token_request_rejects_lifetime_longer_than_requested(self):
        cluster = self.cluster()
        long_lived_token = (
            "header."
            + base64.urlsafe_b64encode(
                json.dumps({"exp": int(time.time()) + 3 * 24 * 60 * 60}).encode()
            )
            .decode()
            .rstrip("=")
            + ".signature"
        )
        with (
            patch.object(cluster, "run", return_value=long_lived_token),
            self.assertRaisesRegex(ValueError, "longer-lived than requested"),
        ):
            agent_telemetry.request_token(cluster, agent_telemetry.WRITER_SA, "24h")

    def test_mlflow_auth_failure_disables_relay_without_blocking_install(self):
        self.mlflow_error_status = 403
        cluster = self._cluster_with_mlflow()
        output = io.StringIO()
        with redirect_stderr(output):
            cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.assertTrue(cluster.releases)
        self.assertIn("Agent trace relay disabled", output.getvalue())
        self.assertNotIn(("secret", agent_telemetry.HEADERS_SECRET), cluster.objects)
        self.assertNotIn(("serviceaccount", agent_telemetry.WRITER_SA), cluster.objects)

    def test_missing_mlflow_service_disables_relay_without_creating_credentials(self):
        cluster = self._cluster_with_mlflow()
        cluster.objects.pop(("service", "mlflow"))
        cluster.objects.pop(("endpoints", "mlflow"))
        output = io.StringIO()
        with redirect_stderr(output):
            cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.assertTrue(cluster.releases)
        self.assertIn("Managed MLflow Service was not found", output.getvalue())
        self.assertNotIn(("configmap", agent_telemetry.CA_CONFIGMAP), cluster.objects)
        self.assertNotIn(("secret", agent_telemetry.HEADERS_SECRET), cluster.objects)
        self.assertNotIn(("serviceaccount", agent_telemetry.WRITER_SA), cluster.objects)

    def test_ca_failure_disables_relay_without_blocking_install(self):
        cluster = self._cluster_with_mlflow()
        output = io.StringIO()
        with (
            patch.object(
                agent_telemetry,
                "ensure_ca_configmap",
                side_effect=ValueError("CA unavailable"),
            ),
            redirect_stderr(output),
        ):
            cluster.install(["g.tgz", "d.tgz"], ["g.json", "d.json"])
        self.assertTrue(cluster.releases)
        self.assertIn("Agent trace relay disabled", output.getvalue())
        self.assertNotIn(("secret", agent_telemetry.HEADERS_SECRET), cluster.objects)

    def test_secret_update_refuses_unowned_resource(self):
        cluster = self.cluster()
        cluster.adopt_existing = True
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {"name": cluster.ns}}
        cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)] = {
            "metadata": {"name": agent_telemetry.HEADERS_SECRET, "labels": {}},
            "data": {},
        }
        with self.assertRaisesRegex(ValueError, "not labelled as installer-owned"):
            agent_telemetry.ensure_headers_secret(
                cluster, "some-token", cluster.ns, "42"
            )

    def test_headers_secret_apply_error_does_not_expose_encoded_token(self):
        cluster = self.cluster()
        token = "sensitive-test-bearer-token"
        encoded_headers = base64.b64encode(
            agent_telemetry._headers_text(token, cluster.ns, "42").encode()
        ).decode()
        original_run = cluster.run

        def reject_secret_apply(args, payload=None):
            if "apply" in args:
                raise RuntimeError(f"rejected patch: {encoded_headers}")
            return original_run(args, payload)

        with (
            patch.object(cluster, "run", side_effect=reject_secret_apply),
            self.assertRaisesRegex(
                RuntimeError, "Could not apply the MLflow trace headers Secret"
            ) as error,
        ):
            agent_telemetry.ensure_headers_secret(cluster, token, cluster.ns, "42")

        self.assertNotIn(token, str(error.exception))
        self.assertNotIn(encoded_headers, str(error.exception))

    def test_headers_secret_patch_error_does_not_expose_encoded_token(self):
        cluster = self.cluster()
        cluster.adopt_existing = True
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {"name": cluster.ns}}
        old_headers = agent_telemetry._headers_text("old-token", cluster.ns, "42")
        cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)] = {
            "metadata": {
                "name": agent_telemetry.HEADERS_SECRET,
                "labels": {installer.OWNER: installer.OWNER_VALUE},
                "resourceVersion": "1",
            },
            "data": {"headers": base64.b64encode(old_headers.encode()).decode()},
        }
        token = "sensitive-new-bearer-token"
        encoded_headers = base64.b64encode(
            agent_telemetry._headers_text(token, cluster.ns, "42").encode()
        ).decode()
        original_run = cluster.run

        def reject_patch(args, payload=None):
            if "patch" in args:
                raise RuntimeError(f"rejected patch: {encoded_headers}")
            return original_run(args, payload)

        with (
            patch.object(cluster, "run", side_effect=reject_patch),
            self.assertRaisesRegex(
                RuntimeError, "Could not update the MLflow trace headers Secret"
            ) as error,
        ):
            agent_telemetry._replace_headers_secret_token(cluster, token, force=True)

        self.assertNotIn(token, str(error.exception))
        self.assertNotIn(encoded_headers, str(error.exception))

    def test_gateway_config_contains_no_secret_material(self):
        gateway, _ = self._gateway_values()
        rendered = json.dumps(gateway)
        self.assertNotIn("Bearer", rendered)
        self.assertNotIn("fake-signature", rendered)
        self.assertEqual(
            set(gateway["gatewayConfig"]["openshell.gateway.otlp.agent"]),
            {"enabled", "endpoint", "protocol", "headers_file", "ca_file"},
        )

    def test_rotation_updates_secret_and_restarts_gateway(self):
        cluster = self.cluster()
        cluster.config["gateway"]["database"] = {"mode": "postgresql"}
        cluster.objects[("namespace", cluster.ns)] = {
            "metadata": {
                "name": cluster.ns,
                "labels": {installer.OWNER: installer.OWNER_VALUE},
            }
        }
        cluster.objects[("configmap", installer.INSTALL_STATE)] = {
            "metadata": {
                "name": installer.INSTALL_STATE,
                "labels": {installer.OWNER: installer.OWNER_VALUE},
            },
            "data": {},
        }
        cluster.objects[("serviceaccount", agent_telemetry.WRITER_SA)] = {
            "metadata": {
                "name": agent_telemetry.WRITER_SA,
                "labels": {installer.OWNER: installer.OWNER_VALUE},
            }
        }
        workload_kind = agent_telemetry.gateway_workload_kind(cluster)
        cluster.objects[(workload_kind, "openshell")] = {
            "metadata": {"name": "openshell"}
        }
        old_token = "old-token"
        content = agent_telemetry._headers_text(old_token, cluster.ns, "42")
        cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)] = {
            "metadata": {
                "name": agent_telemetry.HEADERS_SECRET,
                "labels": {installer.OWNER: installer.OWNER_VALUE},
                "resourceVersion": "1",
            },
            "data": {"headers": base64.b64encode(content.encode()).decode()},
        }
        agent_telemetry.rotate_agent_trace_token(cluster)
        commands = [args for args, _ in cluster.calls]
        restart = next(
            i
            for i, args in enumerate(commands)
            if "rollout" in args and "restart" in args
        )
        update = next(i for i, args in enumerate(commands) if "patch" in args)
        self.assertGreater(restart, update)
        self.assertIn("deployment/openshell", commands[restart])
        self.assertTrue(
            any("rollout" in args and "status" in args for args in commands)
        )

    def test_manual_rotation_requires_trusted_namespace_or_explicit_adoption(self):
        cluster = self.cluster()
        # In-namespace labels alone are not evidence that this installer owns
        # the namespace or its existing trace credentials.
        cluster.objects[("namespace", cluster.ns)] = {"metadata": {"name": cluster.ns}}
        cluster.objects[("configmap", agent_telemetry.INSTALL_STATE)] = {
            "metadata": {
                "name": agent_telemetry.INSTALL_STATE,
                "labels": {installer.OWNER: installer.OWNER_VALUE},
            }
        }
        cluster.objects[("serviceaccount", agent_telemetry.WRITER_SA)] = {
            "metadata": {
                "name": agent_telemetry.WRITER_SA,
                "labels": {installer.OWNER: installer.OWNER_VALUE},
            }
        }
        content = agent_telemetry._headers_text("existing-token", cluster.ns, "42")
        cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)] = {
            "metadata": {
                "name": agent_telemetry.HEADERS_SECRET,
                "labels": {installer.OWNER: installer.OWNER_VALUE},
                "resourceVersion": "1",
            },
            "data": {"headers": base64.b64encode(content.encode()).decode()},
        }
        original_secret = copy.deepcopy(
            cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)]
        )

        with self.assertRaisesRegex(ValueError, "--adopt-existing"):
            agent_telemetry.rotate_agent_trace_token(cluster)

        self.assertEqual(
            cluster.objects[("secret", agent_telemetry.HEADERS_SECRET)],
            original_secret,
        )
        self.assertFalse(
            any("create" in args and "token" in args for args, _ in cluster.calls)
        )
        self.assertFalse(any("patch" in args for args, _ in cluster.calls))

    def test_gateway_reset_values_keeps_generated_overlay(self):
        cluster = self._cluster_with_mlflow()
        gateway_file = self.root / "gateway.json"
        dashboard_file = self.root / "dashboard.json"
        gateway_file.write_text("{}")
        dashboard_file.write_text("{}")
        cluster.install(
            [str(self.root / "g.tgz"), str(self.root / "d.tgz")],
            [str(gateway_file), str(dashboard_file)],
        )
        helm_calls = [
            args for args, _ in cluster.calls if args[:2] == ["helm", "upgrade"]
        ]
        self.assertEqual(len(helm_calls), 2)
        self.assertTrue(all("--reset-values" in args for args in helm_calls))
        values = json.loads(gateway_file.read_text())
        self.assertIn("openshell.gateway.otlp.agent", values["gatewayConfig"])
        self.assertIn("extraVolumes", values["server"])


if __name__ == "__main__":
    unittest.main()
