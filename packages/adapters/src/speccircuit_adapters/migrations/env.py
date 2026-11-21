"""Alembic environment: online mode only, over a connection the runner already owns.

The runner (``speccircuit_adapters.migrations.runner``) opens the SQLAlchemy connection with
transactional DDL enabled and passes it in ``config.attributes``. Each revision runs in its
own ``BEGIN IMMEDIATE`` transaction together with its ``alembic_version`` update, so an
interrupted revision leaves no partial schema and a re-run resumes at that revision.
"""

from __future__ import annotations

from alembic import context

config = context.config
connection = config.attributes.get("connection")
if connection is None:
    raise RuntimeError(
        "SpecCircuit migrations run only through speccircuit_adapters.migrations "
        "(speccircuit-db upgrade)"
    )
after_revision = config.attributes.get("after_revision")


def _on_version_apply(*, ctx, step, heads, run_args) -> None:
    del ctx, heads, run_args
    if after_revision is not None:
        after_revision(step.up_revision_id)


context.configure(
    connection=connection,
    target_metadata=None,
    transaction_per_migration=True,
    on_version_apply=_on_version_apply,
)

with context.begin_transaction():
    context.run_migrations()
