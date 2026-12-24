import argparse
import asyncio
from getpass import getpass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import configure_logging
from app.core.security import get_password_hash
from app.db.session import AsyncSessionLocal
from app.models.user import User, UserRole
from app.services.auth import delete_expired_refresh_tokens
from app.services.orders import delete_old_idempotency_keys, expire_pending_orders

MIN_PASSWORD_LENGTH = 8
# An explicit name: under python -m app.cli this module's __name__ is "__main__".
logger = configure_logging("app.cli")


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {value!r}")
    return number


async def create_admin(email: str, password: str | None, promote: bool, session: AsyncSession) -> User:
    result = await session.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()

    if promote:
        if user is None:
            raise ValueError(f"{email} does not exist. Nothing was created.")
        user.role = UserRole.ADMIN
    else:
        if user is not None:
            raise ValueError(f"{email} already exists. Use --promote to make that user an admin.")
        if password is None or len(password) < MIN_PASSWORD_LENGTH:
            raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
        user = User(email=email, hashed_password=get_password_hash(password), role=UserRole.ADMIN)
        session.add(user)

    await session.commit()
    return user


def _ask_password() -> str:
    password = getpass("Password: ")
    if password != getpass("Repeat password: "):
        raise ValueError("Passwords do not match.")
    return password


async def _run_create_admin(args: argparse.Namespace) -> None:
    password = None if args.promote else _ask_password()
    async with AsyncSessionLocal() as session:
        user = await create_admin(args.email, password, args.promote, session)
    print(f"{user.email} is now an admin.")


async def _run_expire_orders(args: argparse.Namespace) -> int:
    """Expire old PENDING orders, then delete old Idempotency-Keys (also when orders failed), then delete expired
    refresh tokens (also when orders or the key cleanup failed). Returns the exit code: 1 when an order, the key
    cleanup or the token cleanup failed, else 0."""
    expired, skipped, failed = await expire_pending_orders(AsyncSessionLocal, minutes=args.minutes)
    try:
        keys_deleted = await delete_old_idempotency_keys(AsyncSessionLocal)
    except Exception:
        logger.exception("Could not delete old idempotency keys")
        keys_deleted = "error"
    try:
        tokens_deleted = await delete_expired_refresh_tokens(AsyncSessionLocal)
    except Exception:
        logger.exception("Could not delete expired refresh tokens")
        tokens_deleted = "error"
    print(
        f"expired={expired} skipped={skipped} failed={failed} "
        f"keys_deleted={keys_deleted} tokens_deleted={tokens_deleted}"
    )
    return 1 if failed or keys_deleted == "error" or tokens_deleted == "error" else 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    admin = commands.add_parser("create_admin", help="Create an admin user.")
    admin.add_argument("email")
    admin.add_argument("--promote", action="store_true", help="Make an existing user an admin.")
    expire = commands.add_parser(
        "expire_orders",
        help="Cancel PENDING orders older than --minutes, delete old Idempotency-Keys and expired refresh tokens.",
    )
    expire.add_argument("--minutes", type=_positive_int, default=30, help="Age in minutes (default 30).")

    args = parser.parse_args()
    if args.command == "expire_orders":
        raise SystemExit(asyncio.run(_run_expire_orders(args)))
    try:
        asyncio.run(_run_create_admin(args))
    except ValueError as exc:
        raise SystemExit(str(exc))


if __name__ == "__main__":
    main()
