"""The checkout's trace context on each PaymentIntent (T084, SC-005, research R9).

Stripe reports a payment through a webhook that carries no trace context, so without this the
payment and everything after it (Orders, Listings, the email) start a trace of their own. The
inbox worker continues this saved context instead. Rows from before this migration have none and
keep today's behaviour.

Revision ID: 0003_traceparent
"""

import sqlalchemy as sa
from alembic import op

revision = "0003_traceparent"
down_revision = "0002_charges"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payment_intent", sa.Column("traceparent", sa.Text))


def downgrade() -> None:
    op.drop_column("payment_intent", "traceparent")
