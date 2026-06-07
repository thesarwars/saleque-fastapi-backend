# EPIC-03 Implementation — Role-Based Access Control

**Date:** 2026-06-07  
**Branch:** `epic03-rbac-07-06-2026`  
**Covers:** STORY-014 through STORY-017

---

## Summary

EPIC-03 replaces ad-hoc `_require_admin()` checks with a central permission catalog, an in-memory resolver, and a `require(perm)` FastAPI dependency. The UI mirrors enforcement via a `usePermission` hook and a `<Can>` component.

---

## Database Changes

### Migration: `003_epic03_rbac`

**File:** `alembic/versions/003_epic03_rbac.py`

#### `roles` table changes

| Change | Detail |
|---|---|
| Add `organization_id UUID NULL` | FK to `organizations.id`; NULL = built-in role |
| Add `display_name TEXT NOT NULL` | Populated via `initcap(name)` during migration |
| Add `scope_kind VARCHAR(32)` | Default `'organization'` |
| Add `is_built_in BOOLEAN` | Replaces `is_system`; same semantics |
| Remove `is_system` | Renamed to `is_built_in` |
| Drop `UNIQUE (name)` | Replaced by two partial unique indexes |
| Add `uq_roles_builtin_name` | `UNIQUE (name) WHERE organization_id IS NULL` |
| Add `uq_roles_org_name` | `UNIQUE (organization_id, name) WHERE organization_id IS NOT NULL` |

#### New table: `role_permissions`

```sql
CREATE TABLE role_permissions (
  id          UUID PRIMARY KEY DEFAULT uuidv7(),
  role_id     UUID NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
  permission  TEXT NOT NULL,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (role_id, permission)
);
```

RLS policies:
- `role_permissions_read` — `FOR SELECT USING (true)` (public)
- `role_permissions_write` — `FOR INSERT WITH CHECK (bypass)`
- `role_permissions_delete` — `FOR DELETE USING (bypass)`

---

## Backend

### New / Modified Files

#### `app/core/permissions.py` (rewritten from placeholder)

| Export | Purpose |
|---|---|
| `PERMISSIONS: frozenset[str]` | Full permission catalog — 60+ strings in `verb:resource[:scope]` grammar |
| `ROLE_PERMISSIONS: dict[str, frozenset[str]]` | Maps each built-in role name → its granted permissions (source of truth) |
| `has_permission(roles, perm) -> bool` | In-memory resolver; < 1 µs per call; no DB hit |
| `get_permissions_for_roles(roles) -> list[str]` | Combined sorted permission list for a set of roles |
| `require(perm) -> Depends` | FastAPI dependency factory; validates at import time |

#### `app/modules/role/models.py`

Updated `Role` with `display_name`, `scope_kind`, `is_built_in`, `organization_id`. Added `RolePermission` model for the new table.

#### `app/modules/role/seed.py` (rewritten)

Seeds 5 built-in roles: `owner`, `admin`, `manager`, `member`, `viewer`. On every boot, deletes and re-inserts `role_permissions` rows from `ROLE_PERMISSIONS` dict so DB stays in sync with code.

#### `app/modules/auth/api/internal.py`

Added `GET /me/permissions` endpoint — returns `{"permissions": list[str]}` from the JWT roles, no DB hit.

#### API files — `_require_admin()` removed

| File | Old | New |
|---|---|---|
| `app/modules/workspace/api/internal.py` | `_require_admin(claims)` | `dependencies=[require("manage:workspace:org")]` |
| `app/modules/invite/api/internal.py` | `_require_admin(claims)` | `dependencies=[require("manage:invite:org")]` |
| `app/modules/organization/api/internal.py` | `_require_admin(claims)` | `dependencies=[require("manage:members:org")]` |

#### `app/db/models.py`

Added `RolePermission` import for Alembic model discovery.

---

## Permission Catalog

5 built-in roles, in-memory mapping (no DB query for enforcement):

| Role | Key permissions |
|---|---|
| `owner` | `*` (wildcard — all permissions) |
| `admin` | `manage:members:org`, `manage:invite:org`, `manage:workspace:org`, `manage:role:org`, full CRUD on all resources |
| `manager` | Workspace-level management (`manage:pipeline:workspace`, etc.), CRUD on domain objects, workspace read |
| `member` | Own-scoped CRUD on leads/deals/tasks/activities, workspace read |
| `viewer` | Read-only on all domain objects and analytics |

---

## API Endpoints Added

| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/api/internal/me/permissions` | ✓ | Returns caller's effective permission list |

---

## Frontend

### New / Modified Files

| File | What it does |
|---|---|
| `lib/permissions/types.ts` | `PermissionSet = string[]` type |
| `lib/permissions/api.ts` | `fetchMyPermissions()` — calls `GET /api/backend/me/permissions` |
| `lib/permissions/store.ts` | Module-level store: `setPermissions`, `hasPermission`, `clearPermissions`, `subscribePermissions` |
| `lib/permissions/usePermission.ts` | `usePermission(perm)` hook — `useSyncExternalStore` over the store |
| `components/shared/Can.tsx` | `<Can perm="...">` declarative gate component; renders `fallback` (default `null`) when denied |
| `components/shared/PermissionsLoader.tsx` | Client component mounted in `(secure)/layout.tsx`; loads permissions on boot and on `workspace-switched` event |
| `app/(secure)/layout.tsx` | Added `<PermissionsLoader />` |
| `SettingsMemberComponent.tsx` | Invite button gated with `<Can perm="manage:invite:org">` |
| `MembersRow.tsx` | Action menu button gated with `<Can perm="manage:members:org">` |

---

## How to Apply

```bash
# 1. Apply DB migration + restart backend
cd backend
alembic upgrade head
uvicorn app.main:app --reload

# 2. Start frontend
cd ../webapp
npm run dev
```

---

## Verification Checklist

- [ ] `alembic upgrade head` → `role_permissions` table created, 5 roles seeded with permission rows
- [ ] `GET /api/internal/me/permissions` as `admin` → includes `manage:members:org`
- [ ] `GET /api/internal/me/permissions` as `viewer` → only includes read permissions
- [ ] `POST /api/internal/workspaces` as `member` → 403 `E_PERM_DENIED`
- [ ] `POST /api/internal/workspaces` as `admin` → 201
- [ ] Frontend: log in as `member` → `/settings/members` Invite button hidden, member action menu hidden
- [ ] Frontend: log in as `admin` → Invite button visible, member action menu visible
- [ ] Frontend: switch workspace → permissions re-fetched and UI updates accordingly
- [ ] Unknown permission at import: add `require("fake:perm")` to any route → `ValueError` on startup

---

## Known Gaps / Next Steps

- **Workspace-level role override**: `WorkspaceMember.role_id` allows a user to have a different role in a specific workspace. Currently `has_permission` uses only the JWT-embedded org-level role. Resolving the workspace override requires a per-request DB lookup (the `get_current_membership` dependency is available for routes that need it).
- **Custom roles**: `organization_id IS NOT NULL` rows in `roles` + `role_permissions` are supported by the schema and model but there is no management API yet (EPIC-N).
- **Frontend role filter**: `SettingsMemberComponent` still shows `owner/admin/member/viewer` in the filter; the new `manager` role should be added in a follow-on.
