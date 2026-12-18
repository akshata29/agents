# FinAgent temporary builder: preview only

The [manual workflow](../.github/workflows/finagent-builder-preview.yml) previews the reviewed, temporary **dev** builder. It does not provision infrastructure, install software, stage source, build or push an image, deploy an application, or clean up resources. It has no push or pull-request trigger and no apply mode.

## Run the preview

After this workflow is reviewed and merged to the default branch:

1. Confirm the existing GitHub `dev` environment still has its required reviewer and that the existing `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, and `AZURE_SUBSCRIPTION_ID` repository variables and OIDC federation remain valid. The workflow checks the approved Caldova client, tenant and subscription; it does not create credentials, change RBAC or alter environment protection.
2. Dispatch **FinAgent private builder preview** in `akshata29/agents` on the default branch. Supply only the public key for the retained, appropriately protected administrator key pair. RSA keys must be at least 2048 bits; Ed25519 is also supported. Never paste the private key. The helper strips the comment from the template parameter, but GitHub may retain or display the original public input; omit identifying comments. The workflow cannot prove that the private key is retained or protected.
3. A configured human reviewer must approve the existing `dev` environment; the workflow does not approve or bypass that gate. The protected job checks the environment's required-reviewer rule again before Azure login.
4. Inspect the run result. Failures are stops, not permission to change protection or broaden Azure access. Azure CLI error details are not printed to avoid disclosing data; diagnose failures in an approved protected session.

The job reads the target account, registry and subnet, queries for a conflicting named OS disk, and performs a provider-level **incremental what-if** using the reviewed compiled template. An empty inventory does not by itself prove complete permissions or absence. Azure what-if requires deployment permissions even though this workflow does not deploy resources; GitHub and Azure may still record workflow, deployment-environment and control-plane audit metadata. The preview checks the visible five named creates, the two intended subnet property changes and no other visible changes. It verifies the subnet ETag and writable properties again after the preview.

The log contains a bounded summary, not the full Azure response or a retained restore snapshot. `Ignore` results are counted but **not verified**; masked SSH fields, unresolved identity values and fields omitted from what-if are not proof of their eventual values. A successful preview is neither a fresh pre-apply safety clearance nor a guarantee of capacity, connectivity, a push, or restoration. The before/after ETag read detects some drift but is not a lock or an atomic conditional write.

## Reviewed template identity

The source is [finagent-private-builder.bicep](../infra/bicep/finagent-builder/finagent-private-builder.bicep); the workflow uses its [compiled ARM JSON](../infra/bicep/finagent-builder/finagent-private-builder.json), avoiding a runtime Bicep installation. The independent bounded source-and-historical-preview review passed but did not clear apply.

| Artifact | Reviewed original SHA-256 | Derivative and deviations |
|---|---|---|
| Bicep | `44F78054A04D61CEBC7E90D4EF0BA584B3E26E3CD9CA9CDA2F31EC3C96470F3C` | Byte-identical in the implementation's Windows worktree; line endings may change on checkout. |
| Compiled JSON | `3FEC174715BF0C6DC89B936F1624CA98E48BC1C8D721443210D726ACD8176BD4` | JSON-equivalent; only line endings and the final newline differ in that worktree. |

The helper verifies SHA-256 after normalizing CRLF to LF and removing trailing newlines: Bicep `3f987cb8d50219002cc5c297216e832667639b6461897cc99c44eaf0b313f4f9`; JSON `3fec174715bf0c6dc89b936f1624ca98e48bc1c8d721443210d726acd8176bd4`. Any substantive template change requires a new review and updated fingerprints. The original template's proposal wording predates the later conditional approval; it does not waive any stated gate or imply another approval beyond the applicable human and environment gates.

The template names `vm-finagent-build-dev-eus2`, `nic-finagent-build-dev-eus2`, `disk-finagent-build-dev-eus2-os`, `nat-finagent-build-dev-eus2` and `pip-finagent-build-dev-eus2`, with a registry-scoped `AcrPush` assignment for the new VM's system identity. The IP is attached to the outbound NAT, not to the VM NIC. The VM uses Ubuntu image `24.04.202612110`, `Standard_D2as_v6`, zone 2 and a 32-GiB Standard SSD disk. Boot diagnostics are enabled; their runtime data and lifecycle require review.

## Gates before any later Azure write

The coordinator and Deployer own these gates. This workflow does not implement an apply path.

* Freshly verify the subscription, region and resource group; policy and permissions; registry private/admin-disabled posture and `LegacyRegistryPermissions` mode; network, NSG, routes, peerings and attachments; resource-name and role-assignment conflicts; exact SKU, zone, image and family/regional quota. Capacity is not guaranteed by quota.
* Capture **all** original writable subnet fields, their presence or absence, and the ETag in an approved protected store. Before apply, establish a supported way to restore that exact state and enforce exclusive or equivalently conflict-aware control from the final baseline through cleanup. Recheck before each write and stop on drift. The previously observed subnet omitted `defaultOutboundAccess`; omission was not proven equivalent to `true`, and what-if does not prove that the omitted state can be restored.
* Use the actual public key for the retained, protected private key. Immediately before apply, obtain a fresh incremental what-if with that key and fresh subnet properties: exactly the five approved creates, only the approved NAT/default-outbound subnet changes, zero deletes and no other changes. Inspect ignored or unresolvable results rather than treating them as proof. Account separately for the VM-created OS disk.
* Establish and approve an encrypted administrative/source route, host authentication, private registry DNS and reachability without adding unapproved infrastructure. Stop if exact restoration, concurrency control, the route, or any other required gate remains unresolved.

## Later build and cleanup prerequisites

The migrated FinAgent source must first be published as an explicitly reviewed, immutable commit. This workflow PR does not include that source; never build the legacy/default branch as a substitute or claim an image exists. A future build must use only the authorized FinAgent inputs and required shared inputs from that commit.

Before any transfer, enforce the **actual Docker context and Dockerfile-specific ignore rules**, including their precedence, against a clean source tree and verify the resulting file manifest. Do not send an entire repository, worktree, virtual environment, credential, unrelated app or history and assume a later `.dockerignore` will remove it. One possible later approach is a Docker client sending its already-filtered local context over an approved, host-authenticated SSH connection to the private builder; this route and the effective manifest are not yet proven. See Docker's [build context and ignore rules](https://docs.docker.com/build/concepts/context/#dockerignore-files) and [SSH daemon access](https://docs.docker.com/engine/security/protect-access/#use-ssh-to-protect-the-docker-daemon-socket). Install Docker only by the separately authorized official method. A one-off image build would not by itself satisfy the broader migrated deploy-script and multi-app gate.

After the separately authorized build, push and dependent verification, compare live state with the protected baseline. Stop on changed ownership, dependencies or subnet state. Restore the exact prior subnet configuration and remove only resources and the registry role assignment proven newly created by that run; account for automatic NIC and OS-disk deletion. Verify the restoration and removal, preserving the existing registry, unrelated resources and the intended pushed image.

The indicative fixed subtotal is approximately **USD 0.145/hour**, not a cap or contracted quote; usage, disk operations, bandwidth and taxes are additional. The NAT rate was not regionally verified. Disk, NAT and public-IP charges continue after VM deallocation until the applicable resources are removed.
