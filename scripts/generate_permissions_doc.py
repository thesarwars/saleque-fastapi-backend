"""Generate backend/docs/permissions.md from the permission registry.

Usage:
    python -m scripts.generate_permissions_doc
"""

from __future__ import annotations

import pathlib

from app.core.permissions import PERMISSIONS, ROLE_PERMISSIONS

OUT = pathlib.Path(__file__).resolve().parent.parent / "docs" / "permissions.md"


def main() -> None:
    roles = sorted(ROLE_PERMISSIONS.keys())
    lines = [
        "# Permission Catalog",
        "",
        "Auto-generated from `app/core/permissions.py` — do not edit by hand.",
        "Regenerate with `python -m scripts.generate_permissions_doc`.",
        "",
        "| Permission | " + " | ".join(roles) + " |",
        "|---|" + "|".join(["---"] * len(roles)) + "|",
    ]
    for perm in sorted(PERMISSIONS):
        row = [f"`{perm}`"]
        for role in roles:
            row.append("✓" if perm in ROLE_PERMISSIONS[role] else "")
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")
    lines.append(f"Total: {len(PERMISSIONS)} permissions, {len(roles)} built-in roles.")
    lines.append("")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines))
    print(f"Wrote {OUT} ({len(PERMISSIONS)} permissions × {len(roles)} roles)")


if __name__ == "__main__":
    main()
