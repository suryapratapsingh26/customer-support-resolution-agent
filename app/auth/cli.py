"""Create application users without exposing password values in shell history."""

import argparse
from getpass import getpass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.passwords import hash_password, normalize_email, validate_role
from app.db.engine import engine
from app.db.models import Customer, User, UserCustomerAccess


def _create_user(
    db: Session, email: str, name: str, password: str, role: str,
    customer_ids: list[int],
) -> User:
    normalized_email = normalize_email(email)
    display_name = name.strip()
    if not display_name or len(display_name) > 255:
        raise ValueError("Name must contain between 1 and 255 characters.")
    role = validate_role(role)
    if role == "admin" and customer_ids:
        raise ValueError("Administrators have access to all customers; do not assign customer IDs.")
    if len(set(customer_ids)) != len(customer_ids) or any(customer_id < 1 for customer_id in customer_ids):
        raise ValueError("Customer IDs must be unique positive integers.")
    existing_customers = set(db.scalars(
        select(Customer.id).where(Customer.id.in_(customer_ids))
    ).all()) if customer_ids else set()
    if existing_customers != set(customer_ids):
        raise ValueError("One or more customer IDs do not exist.")

    user = User(
        email=normalized_email,
        display_name=display_name,
        password_hash=hash_password(password),
        role=role,
    )
    user.customer_access = [
        UserCustomerAccess(customer_id=customer_id) for customer_id in customer_ids
    ]
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _customer_ids(value: str) -> list[int]:
    if not value.strip():
        return []
    try:
        return [int(item.strip()) for item in value.split(",")]
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use a comma-separated list of positive customer IDs.") from exc


def main() -> None:
    parser = argparse.ArgumentParser(description="Provision application-managed support accounts.")
    commands = parser.add_subparsers(dest="command", required=True)
    admin = commands.add_parser("create-admin", help="Create the first administrator account.")
    admin.add_argument("--email", required=True)
    admin.add_argument("--name", required=True)
    account = commands.add_parser("create-user", help="Create a support agent or reviewer account.")
    account.add_argument("--email", required=True)
    account.add_argument("--name", required=True)
    account.add_argument("--role", required=True, choices=("admin", "support_agent", "support_reviewer"))
    account.add_argument("--customer-ids", type=_customer_ids, default=[])
    args = parser.parse_args()

    with Session(engine) as db:
        if args.command == "create-admin":
            if db.scalar(select(User.id).where(User.role == "admin").limit(1)) is not None:
                parser.error("An administrator already exists; use create-user from an authorized operator shell.")
            role, customer_ids = "admin", []
        else:
            role, customer_ids = args.role, args.customer_ids

        password = getpass("Password (minimum 12 characters): ")
        confirmation = getpass("Confirm password: ")
        if password != confirmation:
            parser.error("Passwords do not match.")
        try:
            user = _create_user(db, args.email, args.name, password, role, customer_ids)
        except ValueError as exc:
            parser.error(str(exc))
        except IntegrityError:
            db.rollback()
            parser.error("A user with this email already exists.")
    print(f"Created {user.role} account {user.email} (user ID {user.id}).")


if __name__ == "__main__":
    main()
