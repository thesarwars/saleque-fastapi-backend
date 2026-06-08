# Done Today — 07 June 2026

## Permissions API (401 fix)
- `lib/permissions/api.ts` — `fetchMyPermissions()` was sending no auth headers, causing 401.
- Added `Authorization: Bearer <token>` and `credentials: "include"` to the fetch call.

## Workspace name in sidebar (was "A Workspace")
- `SidebarPresenter.tsx` — name was hardcoded as `"A Workspace"`.
- Replaced with a `useEffect` that fetches organizations on mount, finds the active workspace from localStorage, and displays its real name.
- Also re-fetches on `workspace-switched` event so it stays in sync after switching.

## "Name's Workspace" display format
- Same file — sidebar now appends `'s Workspace` to the workspace name.
- e.g. `"Sarwar Alam"` (stored in DB) → `"Sarwar Alam's Workspace"` (displayed).
- Backend was not changed; formatting is done entirely in the frontend.

## WorkspaceDropdown section label
- Was showing the org name as the section header under the workspace list.
- Changed to a static `"WORKSPACE"` label so users understand what the section is.

## WorkspaceDropdown lint fix
- `setActiveId` was called synchronously inside `useEffect`, causing a cascading renders ESLint warning.
- Fixed by passing `getActiveWorkspaceId` as a lazy initializer directly to `useState`.

## Email verification banner
- Created `components/shared/EmailVerificationBanner.tsx`.
- Shows an amber warning banner below the topbar when `userProfile.status === "pending_verification"`.
- Has a **Resend verification email** button (calls existing `/verify-email/resend` API) and a dismiss `✕` button.
- Added to `app/(secure)/layout.tsx` so it appears across all authenticated pages.

## Cross-tab verification sync
- `VerifyEmailComponent.tsx` — the pending-verification page had no way to know when another tab completed verification.
- Added a native `storage` event listener that watches the `saleque_user_profile` key.
- When status changes away from `pending_verification` in another tab, this tab auto-redirects to `/`.

## `react-big-calendar` build error
- Build was failing with `Module not found: Can't resolve 'react-big-calendar'`.
- Installed `react-big-calendar` and `@types/react-big-calendar` via pnpm.

## Middleware auth guard
- `middleware.ts` — authenticated users visiting `/login`, `/signup`, `/forgot-password`, `/reset-password` were shown those pages instead of being sent to the dashboard.
- Split routes into two categories:
  - `GUEST_ONLY_PREFIXES` — redirects to `/` if user has an `accessToken` cookie.
  - `PUBLIC_PREFIXES` (`/verify-email`, `/oauth/callback`, `/accept-invite`) — accessible to anyone regardless of auth state.

## Middleware redirect loop fix + rename to `proxy.ts`
- My earlier middleware change caused `ERR_TOO_MANY_REDIRECTS` — unauthenticated users on `/login` were falling into the "no token → redirect to `/login?next=/login`" branch and looping.
- Fixed by checking `isGuestOnly` separately: guest-only routes always pass through when unauthenticated; only authenticated users on those routes get bounced to `/`.
- Next.js 16 deprecated `middleware.ts` in favour of `proxy.ts` with a `proxy` named export. Renamed the file and the exported function accordingly.

## Create Workspace modal — API connected
- `CreateNewWorkspaceModal.tsx` had a stubbed `handleSubmit` that only `console.log`-ged the form data.
- Wired to `createWorkspace()` from `lib/workspace/api.ts`. On success shows a toast with the new workspace name; on error shows the API error message.
- Backend `WorkspaceCreateIn` schema was expanded to also accept `timezone`, `currency`, `locale`, `date_format` (all optional) so the full form payload is persisted on creation.
- Frontend `createWorkspace()` API helper updated to accept the full payload object instead of just `name`.
