# Done Today — 08 June 2026

## 401 "Authentication required" on invite POST (root cause fixed)

- **Root cause:** FastAPI's async resolver could run `get_access_claims` and `get_current_user` concurrently. `get_access_claims` reads `request.state.access_claims`, which is set as a side-effect by `get_current_user` — if `get_access_claims` ran first, it read `None` and raised 401.
- **Fix — `app/core/dependencies.py`:** `get_access_claims` now explicitly `Depends(get_current_user)`, creating a hard ordering in FastAPI's dependency graph. `get_current_user` is guaranteed to run first and set `request.state.access_claims` before `get_access_claims` reads it. FastAPI deduplicates the dependency so `get_current_user` still only runs once per request.
- **Fix — `app/core/permissions.py`:** Simplified `require()` — the explicit `Depends(get_current_user)` inside `_check` was removed since it is now implied by `get_access_claims`.

## RBAC — role list endpoint + frontend wiring

- **Backend:**
  - `app/modules/organization/schemas.py` — added `RoleOut` schema.
  - `app/modules/role/repository.py` — added `list_assignable()`: returns all built-in roles (except owner) plus org-scoped custom roles.
  - `app/modules/organization/membership_service.py` — added `list_assignable_roles()`.
  - `app/modules/organization/api/internal.py` — added `GET /workspaces/{workspace_id}/roles` endpoint.
- **Frontend:**
  - `lib/workspace/types.ts` — added `RoleItem` type.
  - `lib/workspace/api.ts` — added `listRoles(workspaceId)`.
  - `InviteMemberModal.tsx` — rewrote to fetch real roles from API on modal open; select uses UUID values (not hardcoded strings).
  - `MembersRow.tsx` — rewrote with dropdown actions: **Change Role** (dialog + Select), **Remove Member** (confirm dialog), **Resend Invite**, **Revoke Invite**.
  - `SettingsMemberComponent.tsx` — loads roles separately, passes `availableRoles`, `workspaceId`, `onRefresh` as row props.

## Invite accept flow — new user redirect fix

- **Problem:** Accept-invite page linked to `/login?redirect=...` but `LoginComponent` reads `?next=`. After login, users landed at `/` instead of back on the invite page; the invite was never accepted.
- **Fix — accept-invite page:** Changed `?redirect=` → `?next=` in both the "Sign In to Accept" and "Create New Account" links.
- **Fix — `SignupComponent.tsx`:** Added `useSearchParams`; reads `?next=` after signup and redirects there instead of always pushing to `/`.
- **Email pre-fill:** Accept-invite page now passes `?email={invited_email}` in the signup URL. `SignupForm` accepts `defaultValues` prop; `SignupComponent` reads `?email=` and pre-fills the form so users sign up with the correct address.

## Invite accept — `email` exposed in preview

- **Backend — `app/modules/invite/schemas.py`:** Added `email` field to `InvitePreviewOut`.
- **Backend — `app/modules/invite/service.py`:** `get_preview()` now includes `invite.email` in the response.
- **Frontend — `lib/workspace/types.ts`:** Added `email` to `InvitePreview` type.
- **Accept-invite page:** Added "Invited email" row to the invite card so users clearly see which email address the invite was sent to.

## Invite accept — auto-accept after signup

- **Problem:** New users had to sign up, then return to the invite page, then click "Accept & Join Workspace" — three steps.
- **Fix — `SignupComponent.tsx`:** After successful signup, if `?next=` matches `/accept-invite/{token}`, the token is extracted and `acceptInvite(token)` is called automatically. The workspace-scoped access token is stored (overwriting the signup token), `saveActiveWorkspaceId` is updated, and the user is redirected to `/`. If auto-accept fails for any reason, it falls back to the invite page gracefully.
- The `document.cookie` is set client-side before calling `acceptInvite` to ensure the token is immediately readable by `apiFetch` (which reads from `document.cookie` via `getClientAccessToken`).

## Email verified on invite acceptance

- **Problem:** After signing up via an invite link, the "Your email address is not verified" banner still showed because the account was created with `status: "pending_verification"`.
- **Logic:** If a user received an invite email and clicked the link, they've proven ownership of that address — no separate email verification should be required.
- **Fix — `app/modules/invite/service.py`:** In `accept()`, after the email-match check, `user.email_verified_at` is set to `NOW()` and `user.status` is changed to `"active"` if it was `"pending_verification"`.
- **Fix — `SignupComponent.tsx`:** After successful auto-accept, reads the user profile from localStorage and patches `status: "active"` so the banner does not appear on the first page load.

## Create New Workspace — two-step modal (workspace + invite)

- **Problem:** After creating a workspace from the sidebar dropdown, there was no way to immediately invite team members.
- **Fix — `CreateNewWorkspaceModal.tsx`:** Converted the single-step form into a two-step wizard:
  - **Step 1** (unchanged form): name, timezone, currency, locale, date format, working hours. Button now reads "Create & Continue".
  - After creation, calls `switchWorkspace(newId)` to scope the token to the new workspace and updates `localStorage` active workspace, then advances to step 2.
  - **Step 2** (new): invite team members — email inputs + role selector (Admin / Manager / Member / Viewer), "Add another" row, "Send Invites" (`Promise.allSettled`), "Skip for now".
  - A two-pill step indicator at the top shows current progress.
  - Modal resets state after close animation so reopening starts clean.

## Token auto-refresh on 401 (expired JWT)

- **Problem:** The JWT has a 15-minute TTL. The `accessToken` cookie has no browser expiry, so after 15 minutes the cookie is still present but the JWT inside is expired. Every API call — including workspace switching — returned 401 "Invalid or expired token".
- **Fix — `lib/workspace/api.ts`:** Extracted a `doFetch` helper. `apiFetch` now catches any `401` response, calls the `getNewAccessToken()` server action (which reads the HTTP-only `refreshToken` cookie and hits `/auth/refresh`), writes the new token to `document.cookie`, and retries the original request once. If refresh itself fails the original 401 propagates normally.

## Workspace General Settings page

- **Problem:** `app/(secure)/settings/general/page.tsx` was a placeholder (`<h1>Settings General Page</h1>`).
- **Created `SettingsGeneralComponent.tsx`:**
  - On mount, calls `listWorkspaces()` and finds the active workspace via `getActiveWorkspaceId()`.
  - Pre-fills a form with current values: workspace name, timezone, currency, locale, date format.
  - On submit, calls `updateWorkspace(id, payload)` → `PATCH /workspaces/{workspace_id}`.
  - Timezone (22 options), currency (13 options), locale (12 options), date format (5 options) — all as labelled selects.
  - Save Changes button with loading state; success/error toasts.
- **Updated `settings/general/page.tsx`** to render `<SettingsGeneralComponent />`.
