import asyncio
import os
from datetime import datetime
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict

from maintenance.controller import BACKUP_DIR


def database_env(url):
    settings = conninfo_to_dict(url)

    if "-pooler" in settings["host"]:
        raise ValueError("Use a direct Neon connection URL")

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PG")
    }

    env.update({
        "PGHOST": settings["host"],
        "PGPORT": settings.get("port", "5432"),
        "PGUSER": settings["user"],
        "PGPASSWORD": settings["password"],
        "PGDATABASE": settings["dbname"],
        "PGSSLMODE": settings.get("sslmode", "require"),
        "PGCHANNELBINDING": settings.get(
            "channel_binding", "require"
        )
    })

    return env


async def run_command(*args, env):
    process = await asyncio.create_subprocess_exec(
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )

    try:
        _, error = await asyncio.wait_for(
            process.communicate(), timeout=120
        )
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        raise

    if process.returncode != 0:
        raise RuntimeError(error.decode())


async def create_backup():
    """Create a backup of the Neon database."""

    url = os.environ["NEON_BACKUP_URL"]

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)

    filename = datetime.now().strftime(
        "meals_%Y%m%d_%H%M%S_%f.dump"
    )

    backup_path = BACKUP_DIR / filename
    temporary_path = backup_path.with_suffix(".part")

    try:
        await run_command(
            "pg_dump",
            "--format=custom",
            "--no-owner",
            "--no-acl",
            "--no-password",
            "--file", str(temporary_path),
            env=database_env(url)
        )

        temporary_path.replace(backup_path)

    finally:
        temporary_path.unlink(missing_ok=True)

    return filename


async def restore_backup(backup_filename):
    """Restore a backup into a separate Neon test database."""

    if Path(backup_filename).name != backup_filename:
        raise ValueError("Invalid filename")

    backup_path = BACKUP_DIR / backup_filename

    if not backup_path.is_file():
        raise FileNotFoundError("Backup file not found")

    if backup_path.suffix != ".dump":
        raise ValueError("Invalid PostgreSQL backup")

    source_env = database_env(
        os.environ["NEON_BACKUP_URL"]
    )

    restore_url = os.environ["NEON_RESTORE_URL"]
    target_env = database_env(restore_url)

    if (
        source_env["PGHOST"] == target_env["PGHOST"]
        and source_env["PGDATABASE"] == target_env["PGDATABASE"]
    ):
        raise ValueError("Cannot restore into production")

    async with await psycopg.AsyncConnection.connect(
        restore_url
    ) as connection:
        result = await connection.execute(
            "SELECT to_regclass('public.recipes')"
        )
        if (await result.fetchone())[0] is not None:
            raise ValueError("Restore database must be empty")

    await run_command(
        "pg_restore",
        "--dbname", target_env["PGDATABASE"],
        "--no-owner",
        "--no-acl",
        "--single-transaction",
        "--no-password",
        str(backup_path),
        env=target_env
    )

    async with await psycopg.AsyncConnection.connect(
        restore_url
    ) as connection:

        result = await connection.execute(
            "SELECT COUNT(*) FROM public.recipes"
        )

        count = (await result.fetchone())[0]

    return {
        "status": "restored",
        "database": target_env["PGDATABASE"],
        "recipes": count
    }
