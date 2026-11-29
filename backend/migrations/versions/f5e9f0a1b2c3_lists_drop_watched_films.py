"""lists: a list can drop films once they're watched, like the watchlist

A list with drop_watched set loses a film as soon as a watch of it is
recorded, by the same trigger that takes films off the watchlist. Off for
every list unless switched on.

Revision ID: f5e9f0a1b2c3
Revises: e4d8e9f0a1b2
Create Date: 2026-11-29
"""

import sqlalchemy as sa
from alembic import op


revision = "f5e9f0a1b2c3"
down_revision = "e4d8e9f0a1b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("lists", sa.Column("drop_watched", sa.Boolean(), nullable=False, server_default="false"))
    op.execute("""
        CREATE OR REPLACE FUNCTION watchlist_drop_watched() RETURNS trigger AS $$
        BEGIN
            DELETE FROM movie_watchlist w
            USING media m
            WHERE m.id = NEW.media_id
              AND m.media_type = 'movie'
              AND w.user_id = NEW.user_id
              AND w.tmdb_id = m.tmdb_id;
            -- The same film on the watcher's drop-watched lists, under any
            -- of its media rows.
            DELETE FROM list_items li
            USING lists l, media m, media listed
            WHERE m.id = NEW.media_id
              AND m.media_type = 'movie'
              AND l.id = li.list_id
              AND l.user_id = NEW.user_id
              AND l.drop_watched
              AND listed.id = li.media_id
              AND listed.media_type = 'movie'
              AND listed.tmdb_id = m.tmdb_id;
            RETURN NEW;
        END
        $$ LANGUAGE plpgsql
    """)


def downgrade() -> None:
    op.execute("""
        CREATE OR REPLACE FUNCTION watchlist_drop_watched() RETURNS trigger AS $$
        BEGIN
            DELETE FROM movie_watchlist w
            USING media m
            WHERE m.id = NEW.media_id
              AND m.media_type = 'movie'
              AND w.user_id = NEW.user_id
              AND w.tmdb_id = m.tmdb_id;
            RETURN NEW;
        END
        $$ LANGUAGE plpgsql
    """)
    op.drop_column("lists", "drop_watched")
