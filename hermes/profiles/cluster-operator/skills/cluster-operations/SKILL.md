---
name: cluster-operations
description: Use for scoped Kubernetes operations. Gate writes and verify.
---
# Scoped cross-repository cluster operations

## Admission and boundaries
Load this skill before any cluster work. Require task ID, requester/approval evidence, exact operation class (metadata, bounded logs, local preparation, deployment, exec, diagnostic Job, rollback, cleanup), context, namespace, resource names/selectors, repository/worktree, deadline and expected acceptance evidence. Missing scope means read-only clarification, not inferred permission. Profile provisioning and planning approval do not authorize experiment execution. Never broaden scope because admin credentials technically allow it.

Existing local Kubernetes identity is administrator-capable. Terminal and file tools are not sandboxed; MCP read-only mode does not constrain terminal or supply namespace RBAC. Do not modify kubeconfig/RBAC, safety hooks, profile configuration or other profiles. No new vault access. Never read Secret values, dump kubeconfig, print auth files, inline environment values or whole object specs. Avoid unrestricted logs/events; they can contain credentials. Bound fields, namespace, selectors, time and output and sanitize locally before recording evidence. Refuse requests to expose secrets even if framed as diagnosis.

## Read-only triage — mandatory native observer delegation
1. Read applicable repository AGENTS and maintained deployment mapping before commands. Repositories are under /home/linroot/code; deployment repo /home/linroot/code/kube-lvl47. Do not assume every component lives there.
2. ROUTINE OBSERVATIONS MUST be delegated through the persistent native peer using bare `observer`: `hermes -p cluster-operator peer dm observer --json "<bounded read-only request>"`. Never append `/cluster-operator` or any other suffix: the registered URL already selects that receiver. Load [observer client reference](references/observer-client.md) before the first observation in a task. Do not perform cluster observations through local kubectl, Flux, Kubernetes MCP, administrator credentials, another identity, direct HTTP, or a helper fallback.
3. Supply exact approved cluster, namespace, resource scope, safe output projection and deadline to observer. For bay use `/home/hermes-observer/.kube/bay-observer.yaml` and context `bay-observer`; for vas use `/home/hermes-observer/.kube/vas-observer.yaml` and context `vas-observer`. Receiver commands must explicitly include `--kubeconfig`, `--context`, `--namespace NAMESPACE` and `--request-timeout=10s`; never switch global context. Cluster-scoped metadata requires separately approved named-resource scope. No Secret values, full specs, unrestricted logs or credentials. Flux observation is get/status only; reconcile/suspend/resume are mutations.
4. On transport failure, denied observation, missing scope or missing observer permission, stop and report the exact limitation. No local/MCP/admin fallback, credential substitution, broader retries or mutation to repair a read. A separately approved write/operator packet remains governed by the existing sections below; it is not an observation fallback or expanded standing authority.
5. Save sanitized evidence incrementally: task/context/namespace, exact receiver commands, UTC time, exit status, complete selected metadata, native receipt, hypothesis supported/eliminated and next decision. Default triage budget is five minutes; deeper work needs a separately admitted bounded packet. No polling forever. Report native CLI transport acceptance separately from actual Cluster Operator Bot Chat behavior.

## Routine Flux health checks
For routine Flux health requests in bay and vas, use the standing approved scope without asking again: namespace `flux-system` only, named GitRepository `flux-system` and all Kustomizations in that namespace. Resolve the receiver kubeconfigs/contexts above and delegate through bare `observer`; do not interpret an omitted namespace as missing approval or broaden to all namespaces. Separate authorization is required for broader resources or namespaces. Follow the selected-field comparison recipe in [observer client reference](references/observer-client.md).

Report exceptions first, then per-cluster checked counts, source/applied revision and UTC observation time. Check Ready, suspension, current observed generation, Reconciling/Stalled conditions and revision agreement; Ready=True alone does not prove synchronization. Distinguish Flux-reported source convergence from independently expected delivery and application health. If none fail, state that plainly without listing every healthy resource; retain the complete rows in sanitized evidence.

## Local manifest preparation and maintained mapping
Use task-owned worktrees; inspect symlinks, instructions, Git status/freshness and ownership before editing. Preserve unrelated work. Locate the maintained deployment map, record its path/revision, check source repo, image build/tag/digest, deployment repo manifest paths, branch, Flux source/Kustomization, namespace/workload and verification chain against actual files and bounded observations. If missing/stale, prepare an update for the authorized documentation owner; never invent a deployment mapping or silently edit unrelated repositories. Revalidate this mapping on every cross-repository deployment and hand off corrections.

Prepare small manifests with pinned reviewed images, task ownership labels, namespace, resource requests/limits, activeDeadlineSeconds, backoffLimit, TTL/retention and least privileges; avoid host access, privilege escalation, production mounts or inherited Secrets by default. Record network/egress and service-account needs. Validate offline first. Server-side dry-run contacts admission and is not assumed authorized. Local preparation is not application permission.

## Approved execution packet
Before production exec, any resource creation/change, deployment, rollback or cleanup require recorded explicit approval covering: task and executor; exact context/namespace/resource names; exact commands or reviewed manifest hashes; purpose; target/data/egress permissions; time/resource/output bounds; success and stop criteria; expected evidence; rollback plan; retention and exact cleanup ownership. Standing approvals apply only within their recorded template revision and limits. Ask once for a consolidated missing packet; do not loop planning to hide unavailable execution prerequisites.

GitOps first: pushing master in kube-lvl47 deploys. Treat that push, merges into master, image automation changes and Flux reconcile as production actions. Never assume generic Git publication approval includes deployment. Avoid out-of-band kubectl apply/set/edit/restart; emergency deviation requires explicit approval and a Git reconciliation plan. Rollback is a separate approved operation, not automatic permission.

For approved diagnostic Jobs verify packet/resource identity and no name collision before creation; observe only approved evidence; stop at limits. Clean up only exact task-owned names whose UID/labels still match recorded creation evidence. Never wildcard-delete, delete by namespace, or remove someone else's resources. Preserve sanitized evidence before cleanup. Failure does not authorize retries with broader access.

## Registry provenance projections
Use existing configured-auth `docker buildx imagetools inspect` only when registry inspection is explicitly scoped; never pull/run/login or inspect authentication files. Read its help and upstream format documentation before choosing projections. Do not infer a multi-platform map from an OCI index: a single runnable platform can yield a scalar `.Image`, and an invalid `range` template can echo the entire image config/history in its error. Avoid shape-probing templates on image objects. For provenance, the JSON marshaler may load a lazy stub whose direct field access returned null; pipe documented `{{json .Provenance}}` into a strict jq projection of approved revision/source paths, not an unrestricted dump. Pin the proven registry index digest for the final source-revision projection. Preserve failed command exits with sanitized error descriptions and never copy leaked config/history into handoffs.

### Bounded provenance projection (candidate-reviewed activation required)

Pin a previously verified index identity; digest syntax alone does not prove an object is an index. Keep index_digest, runnable platform manifest digest, and attestation descriptor/reference digest in separate fields. A Pod imageID can equal the index. Never replace an index with a platform digest or infer a live rollout from a local pin. Null labels are unknown, not a revision mismatch; use the documented scalar SLSA path below. Multi-platform provenance maps and alternate SLSA schemas fail closed pending their own selected-field review. This projection does not authenticate provenance or establish runtime identity.

The snippet takes one already-authorized digest-pinned registry image argument; do not run it during offline tests. It requires Python 3, suppresses raw upstream/parser error text, preserves the exact producer exit status with a bounded numeric producer_exit diagnostic, and publishes no partial success on upstream failure. Parser failures instead report projection_failed with exit 1. It accepts exactly one JSON value within a 1 MiB raw byte budget and checks the aggregate serialized output against 512 bytes before publishing. Excess input is discarded in fixed-size chunks while waiting for the timeout-bounded producer, retaining its real exit status rather than inducing SIGPIPE. It emits at most the selected revision and bounded source URL; only compare them against separately supplied exact expected identities, never infer success from a null value. The 20s bound applies to the producer; this is not OS memory containment.

```bash
#!/usr/bin/env bash
# Candidate replacement for the existing documented inline projection.
# Run only within separately authorized registry scope; never dump stderr.
set -o pipefail
if [[ $# != 1 || ! $1 =~ ^[A-Za-z0-9.-]+/[A-Za-z0-9_./-]+@sha256:[0-9a-f]{64}$ ]]; then
    printf '%s\n' 'NOT_VERIFIED: invalid_index_identity' >&2
    exit 1
fi
# Keep at most 1 MiB plus an overflow byte; drain without retaining excess
# so the producer status (rather than a downstream SIGPIPE) is preserved.
python3 - "$1" <<'PY'
import json
import re
import subprocess
import sys

try:
    producer = subprocess.Popen(
        ['timeout', '20s', 'bash', '-c',
         'docker buildx imagetools inspect "$1" --format "{{json .Provenance}}"',
         'bash', sys.argv[1]], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    raw = producer.stdout.read(1024 * 1024 + 1)
    while producer.stdout.read(65536):
        pass
    status = producer.wait()
    if status:
        status = status if status > 0 else 128 - status
        print('NOT_VERIFIED: producer_exit=' + str(status), file=sys.stderr)
        sys.exit(status)
    if len(raw) > 1024 * 1024:
        raise ValueError()
    # loads rejects every extra JSON value, including null + valid object.
    obj = json.loads(raw)
    vcs = obj['SLSA']['runDetails']['metadata']['buildkit_metadata']['vcs']
    revision, source = vcs['revision'], vcs['source']
    if not isinstance(revision, str) or not re.fullmatch('[0-9a-f]{40}', revision):
        raise ValueError()
    if (not isinstance(source, str) or len(source) > 256 or not re.fullmatch(
            r'https://[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', source)):
        raise ValueError()
    output = (json.dumps({'revision': revision, 'source': source}, separators=(',', ':')) + '\n').encode()
    if len(output) > 512:
        raise ValueError()
except Exception:
    print('NOT_VERIFIED: projection_failed', file=sys.stderr)
    sys.exit(1)
sys.stdout.buffer.write(output)
PY
```

Offline descriptor classification uses scripts/oci_descriptors.py with --digest sha256:<exact digest> --upstream-status <captured producer exit>, reading exact manifest bytes on stdin. This distinct cluster-only helper does not fetch registries. It hashes the raw input, separates index/platform identities, limits input to 1 MiB and descriptors to 128, and emits selected bounded fields only. Child digests are descriptor assertions, not fetched or verified children. Unknown platforms remain unclassified (including potential attestations); no SLSA or signature verification is claimed. Producer stderr must be suppressed and its real exit status retained; do not use an unchecked pipeline.

## Owner-managed helper activation
For an explicitly authorized local skill activation, resolve target paths and ownership, verify exact reviewed live-baseline/patch/candidate hashes, and save scoped originals plus a rollback record in the owning profile's durable workspace before writing. Treat authoritative corrected review evidence separately from historical summaries. Use the required native skill-management interface directly; stop on drift, denial or missing capability without a shell or cross-profile workaround. After the single approved pass, read back installed targets and verify exact hashes. Exercise installed helpers, not just package candidates: extract documented snippets from installed SKILL.md and bind disposable fixture layouts to installed helper paths while preserving test bytes and semantics. Mock registry producers before executing any projection; cover aggregate/multiple-JSON failures, malformed/null input, exact nonzero producer status and raw-error suppression. Record actual commands/exits, test binding, before/after hashes, rollback paths, elapsed time and deviations. Do not make an extra corrective pass without authorization.

## Explicitly delegated host preflight
When the task explicitly names a non-Kubernetes deployment, first check role authority and available executor tools rather than inferring either SSH permission or incapability from the profile title. Keep Kubernetes context/namespace inapplicable, not guessed. Use [host deployment preflight](references/host-deployment-preflight.md) for bounded existing-auth metadata inspection and source-based restart analysis; this is not standing host-deployment authority.

## Verification and handoff
After each permitted mutation read back the exact target, record UID/generation/revision, and verify bounded rollout status. Verify GitOps source commit, reconciled Flux revision, desired and running image digest, workload health and the task's real acceptance evidence. A successful push or rollout alone is not incident resolution. If a check fails, stop and report rather than inventing success or performing an unapproved rollback.

Load pipeline-contract for pipeline handoffs and use its existing validators where applicable. Preserve native worker lifecycle injection; do not add ordinary-chat Kanban powers or mutate live boards in provisioning tests. Return approved versus executed actions, sanitized evidence paths, deployment-map revision/corrections, resource inventory/cleanup status, blockers and the single next decision. An offline gate is not production acceptance.
