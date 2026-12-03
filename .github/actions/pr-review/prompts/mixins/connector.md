## Connector Review Mixin

Apply these extra criteria when reviewing Baton connector implementation repositories.
Baton connectors are Go projects that sync identity data from SaaS APIs into ConductorOne.

When provisioning files change, inspect the full file content from the local checkout if the
diff does not contain enough context. Exclude `vendor/`, `conf.gen.go`, and generated files
from connector-specific content review. Do NOT exclude `go.mod` or `go.sum`: if they
changed, apply the Dependency Checks section below. They are dependency manifests, not
excluded lockfiles.

### File Context

These file patterns indicate what kind of connector code you are reviewing:

| File Pattern | Area |
|-|-|
| `pkg/connector/client*.go`, `pkg/client/*.go` | HTTP Client |
| `pkg/connector/connector.go` | Connector Core |
| `pkg/connector/resource_types.go` | Resource Types |
| `pkg/connector/<resource>.go` | Resource Builders |
| `pkg/connector/*_actions.go`, `pkg/connector/actions.go` | Provisioning |
| `pkg/config/config.go` | Config |
| `go.mod`, `go.sum` | Dependencies |
| `docs/connector.mdx` | Documentation |

### Client

- C1: API endpoints documented at top of client.go, including endpoints, docs links, and required scopes
- C2: Must use `uhttp.BaseHttpClient`, not raw `http.Client`
- C3: Rate limits: return annotations with `v2.RateLimitDescription` from response headers
- C4: All list functions must paginate unless the API genuinely returns all results in one response
- C5: Shared request helper and `WithQueryParam` patterns where appropriate
- C6: URL construction via `url.JoinPath` or `url.Parse`, never string concatenation
- C7: Endpoint paths as constants, not inline strings
- C8: Connector List methods should pass raw page tokens to client methods. Client code owns
  token parsing, default values, and next-page calculation. Connector-side chunking of an
  already in-memory list is fine.

### Resource

- R1: List methods return pointer slices
- R2: No unused function parameters
- R3: Clear variable names
- R4: Errors use `%w` and include the baton service prefix with `uhttp.WrapErrors` where appropriate
- R5: Use static entitlements for uniform entitlements
- R6: Use skip annotations appropriately
- R7: Missing API permissions in a resource-producing method → **return the error**. A full
  sync is authoritative current state: C1 buckets whatever the sync does not emit as deleted,
  for grants as well as resources, so a `List`, `Entitlements` or `Grants` that swallows a
  401 or 403 and returns an empty result deletes what the customer had — an empty `Grants()`
  revokes every principal's access to that resource, an empty `List` deletes every resource
  of its type. Return the error and the sync typically fails with prior state intact.
  "Degrade gracefully", "skip if 403", "return empty if the account lacks permission" and
  "log a warning and continue past a failed page" are the same data loss under different
  names — there is no partial-sync signal in C1's model.

  A 404 is the one error that may be skipped with `continue` — a per-item fetch 404ing
  because the resource was deleted between `List` and the child call, where emitting without
  it is the correct state, and failing the sync on that race is the opposite failure mode.
  **That skip is allowed only when the 404 is proven to mean absence**, because GitHub,
  GitLab and several SCIM APIs answer 404 for permission denial, and there the same skip
  drops every item a missing scope touches. Proven means the client method that makes the
  call carries a doc comment saying which this vendor's 404 is. No comment, no skip: return
  the error. This applies to the race above as well — from inside the loop the two are
  indistinguishable.

  For a feature not every customer has (paid tier, add-on), annotate the resource type
  `&v2.OptInRequired{}`. That is a **design-time** decision — a static annotation on the
  resource type, not something to reach for when a call comes back 403 mid-sync.
- R8: Pagination uses SDK pagination bags and never hardcodes tokens or buffers all pages
- R9: User resources include status, email, profile, and login when available
- R10: Resource IDs are stable immutable API IDs, never emails or mutable fields
- R11: API calls receive `ctx`; long or expensive I/O loops check cancellation
- R12: Service accounts and non-human identities should still be user resources with service-account
  account type. In hand-coded connectors, check for the SDK service-account option. In
  baton-http configs, check for the equivalent service account type under user traits. Do not
  model identities as app resources unless they are actually access targets.
- R13: `WithExternalID` is deprecated in the SDK. Do not require it unless the connector's own
  Grant/Revoke code explicitly depends on `GetExternalId()`. Do not flag missing external ID
  in baton-http connectors unless the generated or custom provisioning path reads it.

### Connector

- N1: `ResourceSyncers()` returns all implemented builders
- N2: `Metadata()` has accurate display name and description
- N3: `Validate()` exercises API credentials
- N4: `New()` accepts config and creates the client correctly

### HTTP Safety

- H1: `defer resp.Body.Close()` only after the error check
- H2: No `resp.StatusCode` or `resp.Body` access when `resp` might be nil
- H3: Type assertions use the two-value form
- H4: No error swallowing
- H5: No secrets in logs

### Provisioning

Only apply this section when `*_actions.go` or `actions.go` files change.

Entity source rules:
- WHO: `principal.Id.Resource`
- WHAT: `entitlement.Resource.Id.Resource`
- WHERE: `principal.ParentResourceId.Resource`
- Never get context from `entitlement.Resource.ParentResourceId`

In Revoke:
- Principal: `grant.Principal.Id.Resource`
- Entitlement: `grant.Entitlement.Resource.Id.Resource`
- Context: `grant.Principal.ParentResourceId.Resource`

Criteria:
- P1: Entity source correctness follows the rules above
- P2: Revoke uses grant principal and entitlement correctly
- P3: Grant handles already-exists as success; Revoke handles not-found as success when the API returns distinguishable errors
- P4: Validate params before API calls and wrap errors with gRPC status codes
- P5: API argument order is correct
- P6: ParentResourceId nil checks happen before access

### Breaking Changes

- B1: Resource type ID field changes
- B2: Entitlement slug changes
- B3: Resource ID derivation changes to a mutable field
- B4: Parent hierarchy changes
- B5: Removed resource types or entitlements
- B6: Trait type changes
- B7: New required OAuth scopes
- B8: New endpoints added to existing sync paths can be breaking when they require new scopes or permissions
- B9: Safe changes: display name changes, adding new resource types, adding trait options, adding pagination
- B10: API spec drift. Trigger this rule only when the diff changes or adds an API endpoint
  (endpoint constants, request paths, base URL, or the request/response structs bound to a call).
  Do not raise it for unrelated changes.
  - Endpoint changed: compare the new request and response shape against the checked-in
    `spec/openapi.json`. If the schema differs — path or version changed, fields added,
    removed, renamed, or retyped, ID field changed, or pagination style changed — report it as
    a `blocking-correctness` breaking change. If `spec/openapi.json` was not updated in this
    PR, it is now stale: report that as well, at `suggestion` severity when the schema looks
    unchanged. In every changed-endpoint case, tell the author to regenerate
    `spec/openapi.json` by running the `build-openapi-spec.md` skill. If no
    `spec/openapi.json` exists, treat it as the added-endpoint case below.
  - Endpoint added: not a breaking change. Report a `suggestion` asking the author to run the
    `build-openapi-spec.md` skill so `spec/openapi.json` covers the new endpoint.

Breaking connector changes should be gated behind opt-in config where possible, called out in
the PR description, and paired with documentation updates.

### Forbidden Patterns

- F1: Do not conditionally register resource builders from startup API probes. If a paid-feature
  endpoint temporarily returns 403/404, conditional registration can make previously synced
  resource types disappear and be interpreted as deletions. Always register supported builders.
  Inside the builder, **return the error** (R7) — "handle it" never means returning an empty
  result, which is the same deletion by a slower route. If the feature is genuinely not
  available to every customer, mark the resource type `&v2.OptInRequired{}` rather than probing
  for it or emitting nothing.
- F2: Do not fetch all pages inside a connector List, Entitlements, Grants, or HTTP client method.
  The SDK should drive pagination one page at a time for checkpointing, rate limits, and cancellation.
  Client methods should accept a token or cursor and return one page.
- F3: Do not silently continue after API or parsing errors that affect synced data.
- F4: Do not work around baton-sdk behavior in the connector. baton-sdk is the source of truth
  for how sync, provisioning and errors behave. When the SDK gets something wrong, fix the SDK
  and bump connectors to it. F4 covers the diff, any fix you would suggest, and changes that
  earlier reviews asked for. Typical cases:
  - Re-coding or wrapping an error only to change how the SDK classifies it (fail or warn,
    retry or stop).
  - Rewriting an SDK check, retry, pagination guard or annotation merge in the connector.
  - Re-validating what the SDK or C1 already validates or reports, such as
    `AccountCreationSchema` field types, or filtering emitted data so that an SDK
    ingest-invariant warning never fires.

  Before you flag or suggest such a change, check baton-sdk releases:
  1. Read the pinned version from `go.mod`, or from its `replace`.
  2. List newer releases with `gh api repos/ConductorOne/baton-sdk/releases`.
  3. See what changed with `gh api repos/ConductorOne/baton-sdk/compare/<pinned>...<latest>`.
  4. Read the code at the tag with `gh api "repos/ConductorOne/baton-sdk/contents/<path>?ref=<tag>"`.

  What to report:
  - If the pinned SDK already handles the case, the workaround is redundant: say so.
  - If a later release handles it, the fix is the baton-sdk bump.
  - If no release handles it, the fix is a baton-sdk issue or PR. A connector stopgap is
    acceptable only if it links that issue or PR.

  Name the pinned version, the release and the SDK change in your comment. Never suggest a
  connector-side workaround of SDK behavior without this check. F4 does not cover vendor
  facts the SDK cannot know, such as what a vendor's status code means (R7) or how it
  paginates.

### Config And Dependencies

- G1: `conf.gen.go` must never be manually edited
- G2: Fields use SDK field helpers
- G3: Required fields use `WithRequired(true)`; secrets use `WithIsSecret(true)`
- G4: No hardcoded credentials or URLs; base URL is configurable

### Documentation Staleness

If `docs/connector.mdx` exists but is not in the changed files, check for stale docs:

- D1: Capabilities table: resource types added, removed, or changed sync/provision support
- D2: Connector actions: action schemas added or modified
- D3: Credential requirements: required API scopes or permissions changed
- D4: Configuration fields: config fields added, removed, or renamed

### Known Safe Patterns

Do not flag these patterns without clear repo-specific evidence:

| Pattern | Why It Is Safe |
|-|-|
| No nil check before `connectorbuilder.NewConnector` | The SDK validates internally |
| No status code check after `uhttp.BaseHttpClient.Do()` | The SDK maps non-2xx responses to gRPC errors |
| No guard for principal types *outside* `WithGrantableTo` | The C1 UI only offers the Grant task for the listed types, so a guard for the rest is optional. **This does not extend to the listed types:** `builder.Grant` picks the provisioner from the *entitlement's* resource type and passes the principal through unchanged, so nothing validates it — a Grant that sends a user-shaped call for a group principal is a real finding |
| No ActiveSync annotations in List calls | Middleware adds them automatically |
| `StaticEntitlements` passing nil resource | The SDK associates them with resources at sync time |
| `GrantAlreadyExists`/`GrantAlreadyRevoked` without merging other annotations | This is standard convention |
| A root `List` (no parent resource) returning the client's `NotFound` unchanged | From baton-sdk v0.48.0 the SDK fails the sync on it (`isActionWarning` in `pkg/sync/parallel_syncer.go`). Do not ask for a re-code; on an older SDK the fix is the bump (F4) |

### Top Bug Detection Patterns

1. Pagination: returning an empty next token unconditionally stops after page 1.
2. Pagination: returning a hardcoded next token can create an infinite loop.
3. HTTP: deferring `resp.Body.Close()` before checking `err` can panic.
4. HTTP: reading `resp.StatusCode` in an error path without checking `resp != nil` can panic.
5. Type assertion: `.(Type)` without `, ok :=` can panic.
6. Error: logging and continuing can silently drop data.
7. Error: `fmt.Errorf("...%v", err)` should usually be `%w`.
8. IDs: using email as a user resource ID can create unstable identities when a stable API ID exists.
9. ParentResourceId access without a nil check can panic.
10. New endpoints in existing sync paths can require new scopes for existing installs.
11. baton-http sections without their own pagination block may inherit global pagination config;
    only flag missing pagination after checking the effective config.

### Dependency Checks

If `go.mod` or `go.sum` changed, you must run these checks against the manifest diff from
the full `gh pr diff`, not only the incremental artifact:

- Every added, updated, or removed module matches the code changes; flag unexplained or
  unrelated additions.
- New dependencies are justified by the changed code; removed dependencies are no longer needed.
- The connector is on a recent enough baton-sdk version for the behavior it relies on or works
  around (F4).
- SDK version bumps do not unintentionally widen or narrow connector behavior; treat
  behavior-changing bumps as a correctness finding, not a silent pass.
