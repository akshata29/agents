"""Offline contract tests; these do not replace a live Azure what-if."""

from __future__ import annotations

import base64
import copy
import json
import os
import re
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import preview


def _ssh_field(value: bytes) -> bytes:
    return len(value).to_bytes(4, "big") + value


def _public_key(algorithm: str = "ssh-ed25519", *, bits: int = 2048) -> str:
    name = algorithm.encode("ascii")
    if algorithm == "ssh-rsa":
        modulus = b"\x00\x80" + b"\x11" * (bits // 8 - 2) + b"\x01"
        blob = _ssh_field(name) + _ssh_field(b"\x01\x00\x01") + _ssh_field(modulus)
    else:
        blob = _ssh_field(name) + _ssh_field(bytes(range(1, 33)))
    return f"{algorithm} {base64.b64encode(blob).decode('ascii')} synthetic-comment"


def _subnet(*, etag: str = '"test-etag"', default: object = None) -> dict[str, object]:
    properties: dict[str, object] = {
        "provisioningState": "Succeeded",
        "addressPrefix": "10.20.5.0/27",
        "networkSecurityGroup": {"id": preview.NSG_ID},
        "privateEndpointNetworkPolicies": "Disabled",
        "privateLinkServiceNetworkPolicies": "Enabled",
        "ipConfigurations": [],
    }
    if default is not None:
        properties["defaultOutboundAccess"] = default
    return {"id": preview.SUBNET_ID, "etag": etag, "properties": properties}


def _result(snapshot: preview.SubnetSnapshot) -> dict[str, object]:
    before = copy.deepcopy(snapshot.writable)
    after = copy.deepcopy(before)
    after["defaultOutboundAccess"] = False
    after["natGateway"] = {"id": preview.NAT_ID}
    vm = {
        "location": "eastus2",
        "zones": ["2"],
        "identity": {"type": "SystemAssigned"},
        "properties": {
            "hardwareProfile": {"vmSize": "Standard_D2as_v6"},
            "storageProfile": {
                "imageReference": {
                    "publisher": "Canonical",
                    "offer": "ubuntu-24_04-lts",
                    "sku": "server",
                    "version": "24.04.202612110",
                },
                "osDisk": {
                    "name": preview.DISK_NAME,
                    "diskSizeGB": 32,
                    "createOption": "FromImage",
                    "deleteOption": "Delete",
                },
            },
            "osProfile": {
                "linuxConfiguration": {
                    "disablePasswordAuthentication": True,
                    "ssh": {
                        "publicKeys": [
                            {
                                "path": "/home/finagentbuilder/.ssh/authorized_keys",
                                "keyData": "***",
                            }
                        ]
                    },
                }
            },
            "securityProfile": {
                "securityType": "TrustedLaunch",
                "uefiSettings": {"secureBootEnabled": True, "vTpmEnabled": True},
            },
            "networkProfile": {
                "networkInterfaces": [{"id": preview.NIC_ID, "properties": {"deleteOption": "Delete"}}]
            },
        },
    }
    nic = {
        "properties": {
            "ipConfigurations": [
                {"properties": {"privateIPAllocationMethod": "Dynamic", "subnet": {"id": preview.SUBNET_ID}}}
            ]
        }
    }
    nat = {
        "location": "eastus2",
        "sku": {"name": "Standard"},
        "properties": {"idleTimeoutInMinutes": 4, "publicIpAddresses": [{"id": preview.IP_ID}]},
    }
    address = {
        "location": "eastus2",
        "sku": {"name": "Standard"},
        "properties": {"publicIPAllocationMethod": "Static", "publicIPAddressVersion": "IPv4"},
    }
    role = {
        "properties": {
            "roleDefinitionId": preview.ROLE_DEFINITION_ID,
            "principalId": f"[reference('{preview.VM_ID}', '2024-07-01', 'full').identity.principalId]",
        }
    }
    creates = [
        {"changeType": "Create", "resourceId": resource_id, "after": {"id": resource_id, **payload}}
        for resource_id, payload in (
            (preview.VM_ID, vm),
            (preview.NIC_ID, nic),
            (preview.NAT_ID, nat),
            (preview.IP_ID, address),
            (preview.ROLE_ID, role),
        )
    ]
    default_present = "defaultOutboundAccess" in before
    subnet_change = {
        "changeType": "Modify",
        "resourceId": preview.SUBNET_ID,
        "before": {"properties": before},
        "after": {"properties": after},
        "delta": [
            {
                "path": "properties.defaultOutboundAccess",
                "propertyChangeType": "Modify" if default_present else "Create",
                "before": before.get("defaultOutboundAccess"),
                "after": False,
                "children": None,
            },
            {
                "path": "properties.natGateway",
                "propertyChangeType": "Create",
                "before": None,
                "after": {"id": preview.NAT_ID},
                "children": None,
            },
        ],
    }
    return {
        "status": "Succeeded",
        "error": None,
        "diagnostics": None,
        "potentialChanges": None,
        "changes": [
            *creates,
            subnet_change,
            {"changeType": "Ignore", "resourceId": f"{preview.RESOURCE_ROOT}/providers/Test/ignored"},
        ],
    }


class PublicKeyTests(unittest.TestCase):
    def test_supported_public_keys_discard_comments(self) -> None:
        for algorithm in ("ssh-ed25519", "ssh-rsa"):
            with self.subTest(algorithm=algorithm):
                supplied = _public_key(algorithm)
                self.assertEqual(preview.validate_public_key(supplied), " ".join(supplied.split()[:2]))

    def test_rejects_private_multiline_bad_base64_and_short_rsa(self) -> None:
        for supplied in (
            "",
            "-----BEGIN OPENSSH PRIVATE KEY-----\nprivate",
            "ssh-rsa !!!",
            _public_key("ssh-rsa", bits=1024),
            _public_key() + "\ncommand",
        ):
            with self.subTest(kind=supplied[:12]), self.assertRaises(preview.PreviewError):
                preview.validate_public_key(supplied)

    def test_rejects_algorithm_mismatch_and_trailing_payload(self) -> None:
        key = _public_key()
        with self.assertRaises(preview.PreviewError):
            preview.validate_public_key(key.replace("ssh-ed25519", "ssh-rsa", 1))
        parts = key.split()
        bad_blob = base64.b64decode(parts[1]) + b"extra"
        with self.assertRaises(preview.PreviewError):
            preview.validate_public_key(f"ssh-ed25519 {base64.b64encode(bad_blob).decode('ascii')}")


class BaselineTests(unittest.TestCase):
    def test_template_fingerprints_and_compiled_contract(self) -> None:
        preview.validate_template_hashes()
        template = json.loads((preview.TEMPLATE_DIR / "finagent-private-builder.json").read_text(encoding="utf-8"))
        resources = template["resources"]
        self.assertEqual(
            {item["type"] for item in resources},
            {
                "Microsoft.Network/publicIPAddresses",
                "Microsoft.Network/natGateways",
                "Microsoft.Network/virtualNetworks/subnets",
                "Microsoft.Network/networkInterfaces",
                "Microsoft.Compute/virtualMachines",
                "Microsoft.Authorization/roleAssignments",
            },
        )
        self.assertEqual(len(resources), 6)
        vm = next(item for item in resources if item["type"] == "Microsoft.Compute/virtualMachines")
        self.assertEqual(vm["properties"]["storageProfile"]["osDisk"]["managedDisk"]["storageAccountType"], "StandardSSD_LRS")
        namespace = uuid.UUID("11fb06fb-712d-4ddd-98c7-e71bbd588830")
        role_name = uuid.uuid5(namespace, f"{preview.REGISTRY_ID}-{preview.VM_ID}-AcrPush")
        self.assertTrue(preview.ROLE_ID.endswith(str(role_name)))

    def test_target_identity_and_registry_must_match(self) -> None:
        account = {
            "id": preview.SUBSCRIPTION,
            "tenantId": preview.TENANT,
            "user": {"name": preview.CLIENT, "type": "servicePrincipal"},
        }
        registry = {
            "id": preview.REGISTRY_ID,
            "properties": {"publicNetworkAccess": "Disabled", "adminUserEnabled": False},
        }
        preview.validate_account(account)
        preview.validate_registry(registry)
        for field in ("id", "tenantId"):
            changed = copy.deepcopy(account)
            changed[field] = "wrong"
            with self.subTest(field=field), self.assertRaises(preview.PreviewError):
                preview.validate_account(changed)
        changed_registry = copy.deepcopy(registry)
        changed_registry["properties"]["adminUserEnabled"] = True
        with self.assertRaises(preview.PreviewError):
            preview.validate_registry(changed_registry)

    def test_snapshot_preserves_absence_and_all_classified_writable_fields(self) -> None:
        source = _subnet()
        source["properties"]["serviceEndpoints"] = [{"service": "Microsoft.Storage"}]
        snapshot = preview.snapshot_subnet(source)
        self.assertNotIn("defaultOutboundAccess", snapshot.writable)
        self.assertNotIn("ipConfigurations", snapshot.writable)
        self.assertEqual(snapshot.writable["serviceEndpoints"], [{"service": "Microsoft.Storage"}])
        source["properties"]["serviceEndpoints"][0]["service"] = "changed"
        self.assertEqual(snapshot.writable["serviceEndpoints"][0]["service"], "Microsoft.Storage")
        self.assertIs(preview.snapshot_subnet(_subnet(default=True)).writable["defaultOutboundAccess"], True)

    def test_snapshot_rejects_drift_unknown_fields_attachments_and_missing_etag(self) -> None:
        changes = (
            ("defaultOutboundAccess", False),
            ("natGateway", {"id": preview.NAT_ID}),
            ("ipConfigurations", [{"id": "attached"}]),
            ("futureProperty", True),
            ("addressPrefix", "10.20.6.0/27"),
        )
        for name, value in changes:
            candidate = _subnet()
            candidate["properties"][name] = value
            with self.subTest(field=name), self.assertRaises(preview.PreviewError):
                preview.snapshot_subnet(candidate)
        candidate = _subnet()
        candidate.pop("etag")
        with self.assertRaises(preview.PreviewError):
            preview.snapshot_subnet(candidate)
        candidate = _subnet()
        candidate["properties"]["unknown\n::warning::untrusted"] = True
        with self.assertRaises(preview.PreviewError) as raised:
            preview.snapshot_subnet(candidate)
        self.assertNotIn("::warning::", str(raised.exception))


class WhatIfTests(unittest.TestCase):
    def setUp(self) -> None:
        self.snapshot = preview.snapshot_subnet(_subnet())
        self.result = _result(self.snapshot)
        self.public_key = preview.validate_public_key(_public_key())

    def test_accepts_visible_reviewed_delta_and_reports_ignored_resources(self) -> None:
        self.assertEqual(preview.validate_what_if(self.result, self.snapshot, self.public_key), 1)

    def test_allows_existing_true_without_assuming_an_absent_value(self) -> None:
        snapshot = preview.snapshot_subnet(_subnet(default=True))
        self.assertEqual(preview.validate_what_if(_result(snapshot), snapshot, self.public_key), 1)

    def test_accepts_masked_ssh_path_but_rejects_an_unexpected_visible_path(self) -> None:
        key = self.result["changes"][0]["after"]["properties"]["osProfile"]["linuxConfiguration"]["ssh"]["publicKeys"][0]
        key["path"] = "*******"
        self.assertEqual(preview.validate_what_if(self.result, self.snapshot, self.public_key), 1)
        key["path"] = "/wrong/authorized_keys"
        with self.assertRaises(preview.PreviewError):
            preview.validate_what_if(self.result, self.snapshot, self.public_key)

    def test_unmasked_ssh_key_must_match_the_supplied_public_key(self) -> None:
        key = self.result["changes"][0]["after"]["properties"]["osProfile"]["linuxConfiguration"]["ssh"]["publicKeys"][0]
        key["keyData"] = self.public_key
        self.assertEqual(preview.validate_what_if(self.result, self.snapshot, self.public_key), 1)
        key["keyData"] = "ssh-ed25519 different"
        with self.assertRaises(preview.PreviewError):
            preview.validate_what_if(self.result, self.snapshot, self.public_key)

    def test_rejects_extra_delete_create_duplicate_and_ignored_expected_resource(self) -> None:
        bad_changes = (
            {"changeType": "Delete", "resourceId": "/unexpected"},
            {"changeType": "Create", "resourceId": "/unexpected"},
            {"changeType": "Create", "resourceId": preview.VM_ID},
        )
        for bad in bad_changes:
            result = copy.deepcopy(self.result)
            result["changes"].append(bad)
            with self.subTest(kind=bad["changeType"]), self.assertRaises(preview.PreviewError):
                preview.validate_what_if(result, self.snapshot, self.public_key)
        result = copy.deepcopy(self.result)
        result["changes"][0]["changeType"] = "Ignore"
        with self.assertRaises(preview.PreviewError):
            preview.validate_what_if(result, self.snapshot, self.public_key)

    def test_rejects_changed_vm_network_role_and_subnet_properties(self) -> None:
        mutations = (
            lambda r: r["changes"][0]["after"].update(id="/wrong"),
            lambda r: r["changes"][0].update(unsupportedReason="unsupported"),
            lambda r: r["changes"][0]["after"]["properties"]["hardwareProfile"].update(vmSize="wrong"),
            lambda r: r["changes"][1]["after"]["properties"]["ipConfigurations"][0]["properties"].update(
                publicIPAddress={"id": preview.IP_ID}
            ),
            lambda r: r["changes"][4]["after"]["properties"].update(roleDefinitionId="/wrong"),
            lambda r: r["changes"][5]["after"]["properties"].update(addressPrefix="10.20.6.0/27"),
            lambda r: r["changes"][5]["delta"][0].update(after=True),
            lambda r: r["changes"][5]["delta"].append({"path": "properties.routeTable"}),
        )
        for mutation in mutations:
            result = copy.deepcopy(self.result)
            mutation(result)
            with self.subTest(mutation=mutation), self.assertRaises(preview.PreviewError):
                preview.validate_what_if(result, self.snapshot, self.public_key)

    def test_rejects_missing_details_and_what_if_diagnostics(self) -> None:
        for field, value in (("status", "Failed"), ("diagnostics", [{"message": "unknown"}]), ("changes", None)):
            result = copy.deepcopy(self.result)
            result[field] = value
            with self.subTest(field=field), self.assertRaises(preview.PreviewError):
                preview.validate_what_if(result, self.snapshot, self.public_key)


class ExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.snapshot = preview.snapshot_subnet(_subnet())
        self.account = {
            "id": preview.SUBSCRIPTION,
            "tenantId": preview.TENANT,
            "user": {"name": preview.CLIENT, "type": "servicePrincipal"},
        }
        self.registry = {
            "id": preview.REGISTRY_ID,
            "properties": {"publicNetworkAccess": "Disabled", "adminUserEnabled": False},
        }

    def _run_with_subnets(self, subnets: list[dict[str, object]]) -> list[list[str]]:
        commands: list[list[str]] = []

        def fake_az(label: str, arguments: list[str], *, timeout: int = 120) -> object:
            commands.append(arguments)
            if label == "account read":
                return self.account
            if label == "disk inventory":
                return []
            if label == "incremental what-if":
                self.assertEqual(arguments[:3], ["deployment", "group", "what-if"])
                self.assertIn("Incremental", arguments)
                self.assertIn("Provider", arguments)
                parameter_arg = arguments[arguments.index("--parameters") + 1]
                parameters = json.loads(Path(parameter_arg[1:]).read_text(encoding="utf-8"))
                self.assertEqual(parameters["parameters"]["runnerSubnetProperties"]["value"], self.snapshot.writable)
                self.assertEqual(parameters["parameters"]["adminSshPublicKey"]["value"], " ".join(_public_key().split()[:2]))
                return _result(self.snapshot)
            raise AssertionError(f"Unexpected Azure CLI call: {label}")

        def fake_get(resource_id: str, api_version: str) -> object:
            if resource_id == preview.REGISTRY_ID:
                self.assertEqual(api_version, "2023-07-01")
                return self.registry
            self.assertEqual((resource_id, api_version), (preview.SUBNET_ID, "2024-05-01"))
            return subnets.pop(0)

        with tempfile.TemporaryDirectory() as scratch:
            env = {
                "RUNNER_TEMP": scratch,
                "GITHUB_RUN_ID": "1234",
                "GITHUB_RUN_ATTEMPT": "1",
                "FINAGENT_BUILDER_SSH_PUBLIC_KEY": _public_key(),
            }
            with (
                mock.patch.dict(os.environ, env),
                mock.patch.object(preview, "_az_json", side_effect=fake_az),
                mock.patch.object(preview, "_get_resource", side_effect=fake_get),
                self.assertLogs(preview.LOG, level="INFO"),
            ):
                preview.run_preview()
            self.assertEqual(list(Path(scratch).iterdir()), [])
        return commands

    def test_real_path_constructs_only_read_calls_and_what_if(self) -> None:
        commands = self._run_with_subnets([_subnet(), _subnet()])
        self.assertEqual([command[:2] for command in commands], [["account", "show"], ["resource", "list"], ["deployment", "group"]])
        self.assertTrue(all("create" not in command and "run-command" not in command for command in commands))

    def test_etag_drift_fails_after_what_if(self) -> None:
        with self.assertRaisesRegex(preview.PreviewError, "changed during what-if"):
            self._run_with_subnets([_subnet(), _subnet(etag='"different"')])

    def test_az_json_fails_on_error_duplicate_keys_and_invalid_json(self) -> None:
        for returncode, output in ((1, "{}"), (0, '{"a":1,"a":2}'), (0, "not-json")):
            completed = subprocess.CompletedProcess(args=["az"], returncode=returncode, stdout=output, stderr="sensitive")
            with self.subTest(output=output), mock.patch.object(preview.subprocess, "run", return_value=completed):
                with self.assertRaises(preview.PreviewError) as raised:
                    preview._az_json("test read", ["account", "show"])
                self.assertNotIn("sensitive", str(raised.exception))

    def test_resource_reads_use_get_and_fixed_subscription(self) -> None:
        with mock.patch.object(preview, "_az_json", return_value={}) as az:
            preview._get_resource(preview.SUBNET_ID, "2024-05-01")
        args = az.call_args.args[1]
        self.assertEqual(args[:4], ["rest", "--method", "get", "--uri"])
        self.assertIn(preview.SUBSCRIPTION, args)

    def test_workflow_is_manual_and_has_no_mutation_step(self) -> None:
        workflow = (preview.ROOT / ".github" / "workflows" / "finagent-builder-preview.yml").read_text(encoding="utf-8")
        self.assertIn("  workflow_dispatch:", workflow)
        self.assertNotIn("  pull_request:", workflow)
        self.assertNotIn("  push:", workflow)
        self.assertIn("akshata29/agents", workflow)
        self.assertIn("    environment: dev", workflow)
        self.assertIn("id-token: write", workflow)
        self.assertNotIn("secrets.", workflow)
        self.assertNotIn("az deployment group create", workflow)
        actions = re.findall(r"(?m)^\s+uses:\s+([^@\s]+)@([^\s]+)", workflow)
        self.assertEqual({name for name, _ in actions}, {"actions/checkout", "azure/login"})
        self.assertTrue(all(re.fullmatch(r"[0-9a-f]{40}", revision) for _, revision in actions))


if __name__ == "__main__":
    unittest.main()
