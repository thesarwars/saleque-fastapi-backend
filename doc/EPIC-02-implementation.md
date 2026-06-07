# EPIC-02 Implementation — Organizations, Workspaces & Invites

**Date:** 2026-06-07  
**Branch:** `epic-01-auth-related-stories-03-06-2026`  
**Covers:** STORY-008 through STORY-013

---

## Summary

Full implementation of EPIC-02 multi-tenancy primitives across the backend (FastAPI) and frontend (Next.js 16). The schema was refactored from workspace-scoped memberships to org-level memberships with optional workspace restriction rows, matching the spec.

---

## Database Changes

### Migration: `002_epic02_orgs_workspaces_invites`

**File:** `alembic/versions/002_epic02_orgs_workspaces_invites.py`

#### Schema changes

| Table | Change |
|---|---|
| `organizations` | Added `plan_id`, `default_currency`, `stripe_customer_id`, `deleted_at` |
| `workspaces` | Added `timezone`, `currency`, `locale`, `date_format`, `working_hours_start`, `working_hours_end`, `deleted_at` |
| `memberships` | **Breaking**: dropped `workspace_id`; changed unique key to `(user_id, organization_id)`; added `status`, `joined_at`, `last_seen_at` |
| `workspace_members` | **New table**: optional per-workspace scoping for a membership |
| `invites` | **New table**: email-token invitations with 7-day TTL |

#### RLS policies updated / added

- `memberships_isolation` — now scopes by `organization_id` only (not workspace-scoped)
- `workspace_members_isolation` — new policy scoped by `workspace_id` or `organization_id`
- `invites_isolation` — scoped by `organization_id`

---

## Backend

### New / Modified Files

#### Organization module (`app/modules/organization/`)

| File | Change |
|---|---|
| `models.py` | Updated `Organization`, `Workspace`, `Membership` to match new schema; added `WorkspaceMember` model |
| `repository.py` | Rewritten: org-level membership methods, workspace listing, workspace_members CRUD |
| `service.py` | `bootstrap_for_user` now creates org-level membership (no `workspace_id`); idempotent |
| `context.py` | `resolve_active_context` respects `last_active_workspace_id` with workspace-restriction checks |
| `schemas.py` | **New**: `MemberOut`, `PendingInviteOut`, `MemberListOut`, `RoleChangeIn` |
| `membership_service.py` | **New**: `MembershipService` — list members, change role, remove member with owner/last-admin guards |
| `api/internal.py` | **New**: `GET/PATCH/DELETE /workspaces/{id}/members` routes |

#### Workspace module (`app/modules/workspace/`)

| File | What it does |
|---|---|
| `schemas.py` | `WorkspaceCreateIn`, `WorkspaceUpdateIn`, `WorkspaceOut`, `SwitchWorkspaceIn/Out`, `OrgWithWorkspacesOut` |
| `repository.py` | CRUD + `list_accessible_workspaces(user_id)` (respects workspace restrictions) |
| `service.py` | `create`, `update`, `list_accessible`, `get_workspace` |
| `api/internal.py` | `GET /organizations`, `GET /workspaces`, `POST /workspaces`, `PATCH /workspaces/{id}`, `POST /workspaces/switch` |

#### Invite module (`app/modules/invite/`)

| File | What it does |
|---|---|
| `models.py` | `Invite` ORM model |
| `repository.py` | CRUD: create, get_by_token_hash, get_pending_by_email_and_org, list_pending_for_org, update_token, set_status |
| `schemas.py` | `InviteCreateIn`, `InviteOut`, `InvitePreviewOut`, `AcceptInviteOut` |
| `service.py` | `create`, `resend`, `revoke`, `get_preview` (unauthenticated), `accept` (creates membership + workspace_member row, issues new token) |
| `api/internal.py` | `POST /workspaces/{id}/members/invite`, `POST /resend`, `DELETE /revoke`, `GET /invites/{token}`, `POST /invites/{token}/accept` |

#### Email tasks (`app/workers/tasks/email.py`)

Added `send_invite_email` Celery task — sends HTML + plaintext invite email with the accept link.

#### Router registration (`app/api/internal.py`)

All new routers (`workspace_router`, `invite_router`, `member_router`) are registered under `/api/internal`.

#### ORM model index (`app/db/models.py`)

Added imports for `Invite` and `WorkspaceMember` so Alembic autogenerate sees them.

---

## API Endpoints Added

| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/api/internal/organizations` | ✓ | List orgs the user belongs to |
| `GET` | `/api/internal/workspaces` | ✓ | List accessible (org, workspace) pairs |
| `POST` | `/api/internal/workspaces` | ✓ admin | Create a workspace |
| `PATCH` | `/api/internal/workspaces/{id}` | ✓ admin | Update workspace settings |
| `POST` | `/api/internal/workspaces/switch` | ✓ | Switch active workspace; issues new access token |
| `GET` | `/api/internal/workspaces/{id}/members` | ✓ | List members + pending invites |
| `PATCH` | `/api/internal/workspaces/{id}/members/{mid}` | ✓ admin | Change member role |
| `DELETE` | `/api/internal/workspaces/{id}/members/{mid}` | ✓ admin | Remove member |
| `POST` | `/api/internal/workspaces/{id}/members/invite` | ✓ admin | Send invite email |
| `POST` | `/api/internal/workspaces/{id}/members/invites/{id}/resend` | ✓ admin | Resend invite (new token) |
| `DELETE` | `/api/internal/workspaces/{id}/members/invites/{id}` | ✓ admin | Revoke invite |
| `GET` | `/api/internal/invites/{token}` | optional | Preview invite (unauthenticated) |
| `POST` | `/api/internal/invites/{token}/accept` | ✓ | Accept invite, create membership |

---

## Frontend

### New / Modified Files

#### Workspace API layer (`webapp/lib/workspace/`)

| File | What it does |
|---|---|
| `types.ts` | TypeScript types for all workspace/invite/member API shapes |
| `api.ts` | `listOrganizations`, `listWorkspaces`, `createWorkspace`, `updateWorkspace`, `switchWorkspace`, `listMembers`, `inviteMember`, `changeMemberRole`, `removeMember`, `resendInvite`, `revokeInvite`, `getInvitePreview`, `acceptInvite` |

#### Updated components

| File | What changed |
|---|---|
| `components/modules/dashboard/sidebar/WorkspaceDropdown.tsx` | Now fetches real org + workspace list; handles workspace switching (updates cookie + fires `workspace-switched` event) |
| `components/modules/dashboard/SettingsComponent/Members/InviteMemberModal.tsx` | Now calls `inviteMember` API; shows loading state + toast on success/error; accepts `workspaceId` prop |
| `components/modules/dashboard/SettingsComponent/Members/SettingsMemberComponent.tsx` | Now loads live member + invite data; handles loading state; passes `workspaceId` and `onSuccess` to modal |

#### New pages

| File | Description |
|---|---|
| `app/(auth)/accept-invite/[token]/page.tsx` | Invite accept landing page; shows invite preview card; handles accept (authenticated) or sign-in/sign-up redirect (unauthenticated); handles expired and mismatch error states |

---

## How to Apply

```bash
# 1. Apply DB migration
cd backend
alembic upgrade head

# 2. Restart backend
uvicorn app.main:app --reload

# 3. Restart frontend
cd ../webapp
npm run dev
```

---

## Verification Checklist

- [ ] `POST /api/internal/auth/signup` → org + workspace + membership rows created under new schema
- [ ] `GET /api/internal/workspaces` → returns user's workspaces
- [ ] `POST /api/internal/workspaces/switch` → new access token with updated `org_id` + `workspace_id`
- [ ] `POST /api/internal/workspaces/{id}/members/invite` → invite row created, email queued
- [ ] `GET /api/internal/invites/{token}` (no auth) → preview returned
- [ ] `POST /api/internal/invites/{token}/accept` → membership created, invite marked `accepted`
- [ ] `DELETE /api/internal/workspaces/{id}/members/{mid}` → user loses access on next request
- [ ] WorkspaceDropdown lists real workspaces; switch updates token without page reload
- [ ] InviteMemberModal sends invite and shows success toast
- [ ] `/settings/members` shows live member list
- [ ] `/accept-invite/[token]` shows preview; accepting redirects to dashboard

---

## Known Gaps / Next Steps

- **EPIC-03 RBAC**: `manage:members:org` permission check is currently a simple role-name check (`owner`/`admin`). Proper permission registry from EPIC-03 should replace this.
- **Pipeline seeding**: `bootstrap_for_user` and workspace creation stubs the seed step — full default pipeline seeding is deferred to the pipeline epic.
- **Workspace general settings page** (`/settings/general`): `PATCH /workspaces/{id}` endpoint is ready; frontend form page is not yet wired (follow-on task).
- **Soft-delete cascade**: workspace `deleted_at` field exists but no UI-facing delete endpoint is implemented (per spec, deletion flows through Trash — EPIC-16).
