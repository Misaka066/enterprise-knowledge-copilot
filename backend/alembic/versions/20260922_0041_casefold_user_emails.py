"""Casefold the e-mail addresses of existing accounts.

Revision ID: 20260922_0041
Revises: 20260922_0040

Login casefolds the submitted username before looking the account up, and
since batch C2 ``POST /users`` stores addresses casefolded, but accounts
created earlier kept the mixed-case spelling and could never log in. This
folds them in place. An address whose folded form already belongs to another
account is left untouched and reported, because merging two accounts is an
operator decision, not a migration.
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "20260922_0041"
down_revision: str | None = "20260922_0040"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    # Deterministic order: on a case-only collision the older account keeps
    # its address and the newer one is the one reported.
    rows = bind.execute(sa.text("SELECT id, email FROM users ORDER BY created_at, id")).all()
    taken = {str(email) for _, email in rows}
    skipped: list[str] = []
    for user_id, email in rows:
        folded = str(email).strip().casefold()
        if folded == email:
            continue
        if folded in taken:
            skipped.append(str(user_id))
            continue
        bind.execute(
            sa.text("UPDATE users SET email = :email WHERE id = :id"),
            {"email": folded, "id": user_id},
        )
        taken.discard(str(email))
        taken.add(folded)
    if skipped:
        # Only ids: addresses are personal data and this goes to the migration log.
        print(
            "casefold_user_emails: left %d account(s) unchanged because the folded "
            "address already exists: %s" % (len(skipped), ", ".join(skipped))
        )


def downgrade() -> None:
    # The original spelling is not kept; folded addresses stay folded.
    pass
