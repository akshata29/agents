"""Run a bounded, read-only what-if for the reviewed FinAgent builder."""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import cast

LOG = logging.getLogger("finagent_builder_preview")
ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_DIR = ROOT / "infra" / "bicep" / "finagent-builder"
TEMPLATE_HASHES = {
    "finagent-private-builder.bicep": "3f987cb8d50219002cc5c297216e832667639b6461897cc99c44eaf0b313f4f9",
    "finagent-private-builder.json": "3fec174715bf0c6dc89b936f1624ca98e48bc1c8d721443210d726acd8176bd4",
}

SUBSCRIPTION = "70f564fd-50b0-429b-b9ef-45b4eb923071"
TENANT = "383601bd-db78-410c-b140-e9419c1445e6"
CLIENT = "da5534af-12ec-4a0f-be15-fb80570eab53"
RESOURCE_GROUP = "rg-ai-accel-dev-eus2"
RESOURCE_ROOT = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/{RESOURCE_GROUP}"
SUBNET_ID = (
    f"{RESOURCE_ROOT}/providers/Microsoft.Network/virtualNetworks/"
    "vnet-accel-dev-eus2/subnets/snet-cicd-runners"
)
NSG_ID = f"{RESOURCE_ROOT}/providers/Microsoft.Network/networkSecurityGroups/nsg-runners-accel-dev-eus2"
REGISTRY_ID = f"{RESOURCE_ROOT}/providers/Microsoft.ContainerRegistry/registries/acracceldeveus2nxlsqv"
VM_ID = f"{RESOURCE_ROOT}/providers/Microsoft.Compute/virtualMachines/vm-finagent-build-dev-eus2"
NIC_ID = f"{RESOURCE_ROOT}/providers/Microsoft.Network/networkInterfaces/nic-finagent-build-dev-eus2"
NAT_ID = f"{RESOURCE_ROOT}/providers/Microsoft.Network/natGateways/nat-finagent-build-dev-eus2"
IP_ID = f"{RESOURCE_ROOT}/providers/Microsoft.Network/publicIPAddresses/pip-finagent-build-dev-eus2"
ROLE_ID = (
    f"{REGISTRY_ID}/providers/Microsoft.Authorization/roleAssignments/"
    "5e9957da-33e6-5940-bbe8-edec75d8227a"
)
ROLE_DEFINITION_ID = (
    f"/subscriptions/{SUBSCRIPTION}/providers/Microsoft.Authorization/"
    "roleDefinitions/8311e382-0749-4cb8-b61a-304f252e45ec"
)
DISK_NAME = "disk-finagent-build-dev-eus2-os"
EXPECTED_CREATES = frozenset(value.lower() for value in (VM_ID, NIC_ID, NAT_ID, IP_ID, ROLE_ID))

# An unclassified property is a stop, not permission to drop it from the PUT.
WRITABLE_SUBNET_PROPERTIES = frozenset(
    {
        "addressPrefix",
        "addressPrefixes",
        "networkSecurityGroup",
        "routeTable",
        "serviceEndpoints",
        "serviceEndpointPolicies",
        "privateEndpointNetworkPolicies",
        "privateLinkServiceNetworkPolicies",
        "delegations",
        "natGateway",
        "defaultOutboundAccess",
        "ipAllocations",
        "sharingScope",
    }
)
READONLY_SUBNET_PROPERTIES = frozenset(
    {
        "provisioningState",
        "ipConfigurations",
        "privateEndpoints",
        "applicationGatewayIPConfigurations",
        "resourceNavigationLinks",
        "serviceAssociationLinks",
        "purpose",
    }
)
ATTACHMENT_PROPERTIES = READONLY_SUBNET_PROPERTIES - {"provisioningState", "purpose"}


class PreviewError(RuntimeError):
    """A condition that prevents a trustworthy preview."""


@dataclass(frozen=True)
class SubnetSnapshot:
    """The preview's transient ETag and presence-preserving writable properties."""

    etag: str
    writable: dict[str, object]


def _object(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise PreviewError(f"{label} is not a JSON object; stop and inspect the response.")
    return cast(dict[str, object], value)


def _same_id(value: object, expected: str) -> bool:
    return isinstance(value, str) and value.casefold() == expected.casefold()


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise PreviewError(message)


def _ssh_field(blob: bytes, offset: int) -> tuple[bytes, int]:
    _require(offset + 4 <= len(blob), "SSH public key is truncated.")
    length = int.from_bytes(blob[offset : offset + 4], "big")
    offset += 4
    _require(0 < length <= len(blob) - offset, "SSH public key has an invalid field length.")
    return blob[offset : offset + length], offset + length


def validate_public_key(raw: str) -> str:
    """Validate an Azure-supported public key without logging or retaining its comment."""
    _require(
        bool(raw) and len(raw) <= 16384 and "\n" not in raw and "\r" not in raw,
        "Supply one SSH public-key line, never a private key or multiline value.",
    )
    parts = raw.strip().split(maxsplit=2)
    _require(len(parts) >= 2 and parts[0] in {"ssh-rsa", "ssh-ed25519"}, "Unsupported SSH public-key format.")
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise PreviewError("SSH public key is not valid base64.") from exc
    algorithm, offset = _ssh_field(blob, 0)
    _require(algorithm == parts[0].encode("ascii"), "SSH public-key type does not match its payload.")
    first, offset = _ssh_field(blob, offset)
    if parts[0] == "ssh-rsa":
        modulus, offset = _ssh_field(blob, offset)
        _require(
            not (first[0] & 0x80) and not (modulus[0] & 0x80),
            "RSA public-key integers must be positive.",
        )
        exponent_value = int.from_bytes(first, "big")
        modulus_value = int.from_bytes(modulus, "big")
        _require(
            exponent_value >= 3
            and exponent_value % 2 == 1
            and modulus_value.bit_length() >= 2048
            and modulus_value % 2 == 1,
            "RSA public keys must have a valid exponent and at least 2048 bits.",
        )
    else:
        _require(len(first) == 32 and any(first), "An Ed25519 public key must contain 32 nonzero bytes.")
    _require(offset == len(blob), "SSH public-key payload has unexpected trailing data.")
    return f"{parts[0]} {parts[1]}"


def validate_template_hashes() -> None:
    """Reject template edits until both reviewed fingerprints are updated."""
    for name, expected in TEMPLATE_HASHES.items():
        try:
            data = (TEMPLATE_DIR / name).read_bytes()
        except OSError as exc:
            raise PreviewError(f"Reviewed template {name} is unavailable.") from exc
        normalized = data.replace(b"\r\n", b"\n").rstrip(b"\n")
        _require(
            hashlib.sha256(normalized).hexdigest() == expected,
            f"Reviewed template {name} differs; stop for a new review.",
        )


def validate_account(account: object) -> None:
    """Ensure Azure CLI is using the approved OIDC principal and target."""
    value = _object(account, "Azure account")
    user = _object(value.get("user"), "Azure account user")
    _require(
        _same_id(value.get("id"), SUBSCRIPTION)
        and _same_id(value.get("tenantId"), TENANT)
        and _same_id(user.get("name"), CLIENT)
        and user.get("type") == "servicePrincipal",
        "Azure CLI is not using the approved subscription, tenant and service principal.",
    )


def validate_registry(registry: object) -> None:
    """Reject a registry with public or administrator access enabled."""
    value = _object(registry, "Registry")
    properties = _object(value.get("properties"), "Registry properties")
    _require(_same_id(value.get("id"), REGISTRY_ID), "Azure returned a different registry.")
    _require(
        properties.get("publicNetworkAccess") == "Disabled" and properties.get("adminUserEnabled") is False,
        "Registry public-network and admin access must both be disabled.",
    )


def snapshot_subnet(subnet: object) -> SubnetSnapshot:
    """Classify every returned subnet property and retain writable field presence."""
    value = _object(subnet, "Subnet")
    properties = _object(value.get("properties"), "Subnet properties")
    _require(_same_id(value.get("id"), SUBNET_ID), "Azure returned a different runner subnet.")
    etag = value.get("etag")
    _require(isinstance(etag, str) and bool(etag), "Subnet ETag is unavailable; stop.")
    unknown = set(properties) - WRITABLE_SUBNET_PROPERTIES - READONLY_SUBNET_PROPERTIES
    _require(not unknown, f"Subnet has {len(unknown)} unclassified properties; inspect the protected Azure response.")
    _require(properties.get("provisioningState") == "Succeeded", "Subnet is not in Succeeded state.")
    prefixes = properties.get("addressPrefixes")
    prefix = properties.get("addressPrefix")
    _require(
        (prefix == "10.20.5.0/27" and prefixes in (None, []))
        or (prefix is None and prefixes == ["10.20.5.0/27"]),
        "Runner subnet address prefixes differ from the reviewed target.",
    )
    nsg = _object(properties.get("networkSecurityGroup"), "Subnet network security group")
    _require(_same_id(nsg.get("id"), NSG_ID), "Runner subnet network security group differs from the reviewed target.")
    _require(not properties.get("natGateway"), "Runner subnet already has a NAT gateway.")
    _require(
        not any(properties.get(name) for name in ATTACHMENT_PROPERTIES),
        "Runner subnet has an attachment; refresh the safety review.",
    )
    if "defaultOutboundAccess" in properties:
        _require(
            properties["defaultOutboundAccess"] is True,
            "The existing defaultOutboundAccess value differs from the expected preview.",
        )
    writable = {key: copy.deepcopy(item) for key, item in properties.items() if key in WRITABLE_SUBNET_PROPERTIES}
    return SubnetSnapshot(etag=cast(str, etag), writable=writable)


def _properties(value: object, label: str) -> dict[str, object]:
    return _object(_object(value, label).get("properties"), f"{label} properties")


def _only_item(value: object, label: str) -> dict[str, object]:
    _require(isinstance(value, list) and len(value) == 1, f"{label} must contain exactly one entry.")
    return _object(cast(list[object], value)[0], label)


def _is_masked(value: object) -> bool:
    return isinstance(value, str) and len(value) >= 3 and set(value) == {"*"}


def _validate_create_payloads(creates: dict[str, dict[str, object]], public_key: str) -> None:
    vm = _object(creates[VM_ID.lower()].get("after"), "VM after")
    vm_properties = _properties(vm, "VM after")
    _require(vm.get("location") == "eastus2" and vm.get("zones") == ["2"], "VM location or zone differs.")
    identity = _object(vm.get("identity"), "VM identity")
    _require(
        identity.get("type") == "SystemAssigned" and not identity.get("userAssignedIdentities"),
        "VM identity differs from the approved system-assigned identity.",
    )
    hardware = _object(vm_properties.get("hardwareProfile"), "VM hardware")
    storage = _object(vm_properties.get("storageProfile"), "VM storage")
    image = _object(storage.get("imageReference"), "VM image")
    disk = _object(storage.get("osDisk"), "VM OS disk")
    _require(hardware.get("vmSize") == "Standard_D2as_v6", "VM size differs from the approved size.")
    _require(
        all(
            image.get(key) == value
            for key, value in {
                "publisher": "Canonical",
                "offer": "ubuntu-24_04-lts",
                "sku": "server",
                "version": "24.04.202612110",
            }.items()
        ),
        "VM image differs from the approved image.",
    )
    _require(
        disk.get("name") == DISK_NAME
        and type(disk.get("diskSizeGB")) is int
        and disk.get("diskSizeGB") == 32
        and disk.get("createOption") == "FromImage"
        and disk.get("deleteOption") == "Delete",
        "VM OS disk properties differ from the approved disk.",
    )
    if "managedDisk" in disk:
        managed_disk = _object(disk["managedDisk"], "VM managed disk")
        _require(managed_disk.get("storageAccountType") == "StandardSSD_LRS", "VM disk SKU differs.")
    linux = _object(_object(vm_properties.get("osProfile"), "VM OS profile").get("linuxConfiguration"), "Linux config")
    _require(linux.get("disablePasswordAuthentication") is True, "VM password authentication is not disabled.")
    ssh = _object(linux.get("ssh"), "VM SSH configuration")
    ssh_key = _only_item(ssh.get("publicKeys"), "VM SSH public keys")
    ssh_path = ssh_key.get("path")
    key_data = ssh_key.get("keyData")
    _require(
        (ssh_path == "/home/finagentbuilder/.ssh/authorized_keys" or _is_masked(ssh_path))
        and (key_data == public_key or _is_masked(key_data)),
        "VM SSH public-key configuration differs from the approved form.",
    )
    security = _object(vm_properties.get("securityProfile"), "VM security")
    uefi = _object(security.get("uefiSettings"), "VM UEFI")
    _require(
        security.get("securityType") == "TrustedLaunch"
        and uefi.get("secureBootEnabled") is True
        and uefi.get("vTpmEnabled") is True,
        "VM Trusted Launch, Secure Boot or vTPM differs.",
    )
    network = _object(vm_properties.get("networkProfile"), "VM network")
    vm_nic = _only_item(network.get("networkInterfaces"), "VM network interfaces")
    _require(_same_id(vm_nic.get("id"), NIC_ID), "VM network interface differs.")
    _require(_object(vm_nic.get("properties"), "VM NIC properties").get("deleteOption") == "Delete", "VM NIC deletion option differs.")

    nic = _properties(creates[NIC_ID.lower()].get("after"), "NIC after")
    ip_config = _properties(_only_item(nic.get("ipConfigurations"), "NIC IP configurations"), "NIC IP configuration")
    subnet_ref = _object(ip_config.get("subnet"), "NIC subnet")
    _require(
        _same_id(subnet_ref.get("id"), SUBNET_ID)
        and ip_config.get("privateIPAllocationMethod") == "Dynamic"
        and not ip_config.get("publicIPAddress"),
        "NIC must have one dynamic private-only IP in the approved subnet.",
    )
    nat = _object(creates[NAT_ID.lower()].get("after"), "NAT after")
    nat_properties = _properties(nat, "NAT after")
    nat_ip = _only_item(nat_properties.get("publicIpAddresses"), "NAT public IPs")
    _require(
        nat.get("location") == "eastus2"
        and _object(nat.get("sku"), "NAT SKU").get("name") == "Standard"
        and type(nat_properties.get("idleTimeoutInMinutes")) is int
        and nat_properties.get("idleTimeoutInMinutes") == 4
        and _same_id(nat_ip.get("id"), IP_ID),
        "NAT properties differ from the approved outbound-only NAT.",
    )
    ip = _object(creates[IP_ID.lower()].get("after"), "Public IP after")
    ip_properties = _properties(ip, "Public IP after")
    _require(
        ip.get("location") == "eastus2"
        and _object(ip.get("sku"), "Public IP SKU").get("name") == "Standard"
        and ip_properties.get("publicIPAllocationMethod") == "Static"
        and ip_properties.get("publicIPAddressVersion") == "IPv4",
        "NAT public IP properties differ.",
    )
    role = _properties(creates[ROLE_ID.lower()].get("after"), "Role assignment after")
    principal = role.get("principalId")
    _require(
        _same_id(role.get("roleDefinitionId"), ROLE_DEFINITION_ID)
        and isinstance(principal, str)
        and VM_ID.casefold() in principal.casefold()
        and ".identity.principalid" in principal.casefold()
        and role.get("principalType") in (None, "ServicePrincipal"),
        "Registry role must be AcrPush for the new VM's unresolved system identity.",
    )


def _without_resource_group_hints(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: _without_resource_group_hints(item)
            for key, item in value.items()
            if not (key == "resourceGroup" and "id" in value)
        }
    if isinstance(value, list):
        return [_without_resource_group_hints(item) for item in value]
    return value


def _validate_subnet_delta(change: dict[str, object], snapshot: SubnetSnapshot) -> None:
    before = _properties(change.get("before"), "Subnet before")
    after = _properties(change.get("after"), "Subnet after")
    _require(
        ("defaultOutboundAccess" in before) == ("defaultOutboundAccess" in snapshot.writable)
        and before.get("defaultOutboundAccess") == snapshot.writable.get("defaultOutboundAccess"),
        "What-if did not preserve the observed defaultOutboundAccess presence and value.",
    )
    _require(not before.get("natGateway"), "What-if shows a pre-existing subnet NAT gateway.")
    nat = _object(after.get("natGateway"), "Subnet NAT after")
    _require(
        after.get("defaultOutboundAccess") is False and _same_id(nat.get("id"), NAT_ID),
        "Subnet what-if does not attach the approved NAT and disable default outbound.",
    )
    ignored = {"natGateway", "defaultOutboundAccess"}
    _require(
        _without_resource_group_hints(
            {key: value for key, value in before.items() if key in WRITABLE_SUBNET_PROPERTIES and key not in ignored}
        )
        == _without_resource_group_hints(
            {key: value for key, value in snapshot.writable.items() if key not in ignored}
        ),
        "What-if subnet baseline does not match the fresh writable properties.",
    )
    _require(
        {key: value for key, value in before.items() if key not in ignored}
        == {key: value for key, value in after.items() if key not in ignored},
        "Subnet what-if changes properties beyond NAT and default outbound.",
    )
    delta = change.get("delta")
    _require(isinstance(delta, list) and len(delta) == 2, "Subnet what-if must contain exactly two property deltas.")
    entries = [_object(item, "Subnet property delta") for item in cast(list[object], delta)]
    paths = [item.get("path") for item in entries]
    _require(
        all(isinstance(path, str) for path in paths)
        and set(paths) == {"properties.natGateway", "properties.defaultOutboundAccess"}
        and len(set(paths)) == len(paths)
        and all(not item.get("children") for item in entries),
        "Subnet what-if has unexpected or nested property deltas.",
    )
    by_path = {cast(str, item["path"]): item for item in entries}
    outbound = by_path["properties.defaultOutboundAccess"]
    nat_delta = by_path["properties.natGateway"]
    nat_after = _object(nat_delta.get("after"), "Subnet NAT delta")
    _require(
        outbound.get("propertyChangeType") == ("Modify" if "defaultOutboundAccess" in before else "Create")
        and outbound.get("before") == before.get("defaultOutboundAccess")
        and outbound.get("after") is False
        and nat_delta.get("propertyChangeType") in ("Create", "Modify")
        and nat_delta.get("before") is None
        and _same_id(nat_after.get("id"), NAT_ID),
        "Subnet what-if delta values differ from the approved change.",
    )


def validate_what_if(result: object, snapshot: SubnetSnapshot, public_key: str) -> int:
    """Validate visible changes; return the number of unverified ignored resources."""
    value = _object(result, "What-if result")
    _require(value.get("status") == "Succeeded", "What-if did not succeed.")
    _require(
        all(value.get(key) in (None, [], {}) for key in ("error", "diagnostics", "potentialChanges")),
        "What-if reported an error, diagnostics or potential changes; stop.",
    )
    changes = value.get("changes")
    _require(isinstance(changes, list), "What-if changes are missing.")
    creates: dict[str, dict[str, object]] = {}
    subnet_change: dict[str, object] | None = None
    seen: set[str] = set()
    ignored_count = 0
    for item in cast(list[object], changes):
        change = _object(item, "What-if change")
        resource_id = change.get("resourceId")
        _require(isinstance(resource_id, str) and bool(resource_id), "What-if change has no resource ID.")
        resource_id = cast(str, resource_id).lower()
        _require(resource_id not in seen, "What-if returned duplicate resource changes.")
        seen.add(resource_id)
        kind = change.get("changeType")
        _require(isinstance(kind, str), "What-if change type is missing or malformed.")
        if kind in {"Create", "Modify"}:
            _require(not change.get("unsupportedReason"), "What-if could not fully evaluate a proposed change.")
        if kind in {"Ignore", "NoChange"}:
            _require(
                resource_id not in EXPECTED_CREATES and resource_id != SUBNET_ID.lower(),
                "An expected builder change is ignored or unchanged.",
            )
            ignored_count += kind == "Ignore"
        elif kind == "Create" and resource_id in EXPECTED_CREATES:
            creates[resource_id] = change
        elif kind == "Modify" and resource_id == SUBNET_ID.lower():
            subnet_change = change
        else:
            raise PreviewError("What-if contains an unexpected create, modify, delete or unsupported change.")
    _require(set(creates) == EXPECTED_CREATES and subnet_change is not None, "What-if lacks the five creates or subnet modification.")
    for resource_id, change in creates.items():
        after = _object(change.get("after"), "Created resource after")
        _require(_same_id(after.get("id"), resource_id), "What-if create payload has a mismatched resource ID.")
    _validate_create_payloads(creates, public_key)
    _validate_subnet_delta(cast(dict[str, object], subnet_change), snapshot)
    return ignored_count


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise PreviewError("Azure CLI returned a JSON object with duplicate keys.")
        result[key] = value
    return result


def _az_json(label: str, arguments: list[str], *, timeout: int = 120) -> object:
    try:
        result = subprocess.run(
            ["az", *arguments, "--output", "json", "--only-show-errors"],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PreviewError(f"Azure CLI {label} was unavailable or timed out; stop.") from exc
    if result.returncode:
        raise PreviewError(
            f"Azure CLI {label} failed with exit {result.returncode}; inspect target permissions and policy in a protected session."
        )
    try:
        return cast(object, json.loads(result.stdout, object_pairs_hook=_unique_json_object))
    except json.JSONDecodeError as exc:
        raise PreviewError(f"Azure CLI {label} did not return valid JSON.") from exc


def _get_resource(resource_id: str, api_version: str) -> object:
    uri = f"https://management.azure.com{resource_id}?api-version={api_version}"
    return _az_json("resource read", ["rest", "--method", "get", "--uri", uri, "--subscription", SUBSCRIPTION])


def _deployment_name() -> str:
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    _require(
        bool(re.fullmatch(r"[0-9]{1,20}", run_id)) and bool(re.fullmatch(r"[0-9]{1,5}", attempt)),
        "GitHub run identity is missing or malformed.",
    )
    return f"finagent-preview-{run_id}-{attempt}"


def run_preview() -> None:
    """Read Azure state and execute the provider-level incremental what-if."""
    validate_template_hashes()
    public_key = validate_public_key(os.environ.get("FINAGENT_BUILDER_SSH_PUBLIC_KEY", ""))
    name = _deployment_name()
    validate_account(_az_json("account read", ["account", "show"]))
    validate_registry(_get_resource(REGISTRY_ID, "2023-07-01"))
    snapshot = snapshot_subnet(_get_resource(SUBNET_ID, "2024-05-01"))
    disks = _az_json(
        "disk inventory",
        [
            "resource",
            "list",
            "--resource-group",
            RESOURCE_GROUP,
            "--resource-type",
            "Microsoft.Compute/disks",
            "--name",
            DISK_NAME,
            "--subscription",
            SUBSCRIPTION,
        ],
    )
    _require(isinstance(disks, list) and not disks, "The named OS disk already exists or could not be enumerated.")
    parameters = {
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#",
        "contentVersion": "1.0.0.0",
        "parameters": {
            "runnerSubnetProperties": {"value": snapshot.writable},
            "adminSshPublicKey": {"value": public_key},
        },
    }
    with tempfile.TemporaryDirectory(prefix="finagent-preview-", dir=os.environ.get("RUNNER_TEMP")) as directory:
        parameter_file = Path(directory) / "parameters.json"
        parameter_file.write_text(json.dumps(parameters), encoding="utf-8")
        parameter_file.chmod(0o600)
        result = _az_json(
            "incremental what-if",
            [
                "deployment",
                "group",
                "what-if",
                "--resource-group",
                RESOURCE_GROUP,
                "--subscription",
                SUBSCRIPTION,
                "--name",
                name,
                "--mode",
                "Incremental",
                "--validation-level",
                "Provider",
                "--template-file",
                str(TEMPLATE_DIR / "finagent-private-builder.json"),
                "--parameters",
                f"@{parameter_file}",
                "--result-format",
                "FullResourcePayloads",
                "--no-pretty-print",
                "--no-prompt",
                "true",
            ],
            timeout=900,
        )
    ignored = validate_what_if(result, snapshot, public_key)
    latest = snapshot_subnet(_get_resource(SUBNET_ID, "2024-05-01"))
    _require(latest == snapshot, "Subnet ETag or writable properties changed during what-if; stop.")
    LOG.info("Visible what-if: five named creates, the two approved subnet property changes, zero other changes.")
    LOG.warning(
        "%s ignored resource(s) were not evaluated. This preview is not permission to apply or proof of exact restoration.",
        ignored,
    )
    LOG.warning("No resource was deployed, image built, source staged, or application changed.")


def main() -> int:
    """Run the preview and return a nonzero status on any unmet condition."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        run_preview()
    except PreviewError as exc:
        LOG.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
