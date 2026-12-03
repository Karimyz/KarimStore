import hashlib
import json
import os
import secrets
import sqlite3
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from getpass import getpass
from pathlib import Path


APP_DATA_DIRECTORY = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "KarimStore"
DATABASE_FILE = APP_DATA_DIRECTORY / "store.db"
OLD_STOCK_FILE = Path(__file__).with_name("stock.json")
PASSWORD_ITERATIONS = 600_000

PRODUCTS = {
    "water": ("drinks", 1000),
    "juice": ("drinks", 2000),
    "soda": ("drinks", 1500),
    "tea": ("drinks", 1500),
    "coffee": ("drinks", 2500),
    "chips": ("snacks", 500),
    "cookies": ("snacks", 1000),
    "chocolate": ("snacks", 2000),
    "candy": ("snacks", 1500),
    "biscuits": ("snacks", 1000),
}


class StockChangedError(Exception):
    pass


def connect_database():
    APP_DATA_DIRECTORY.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DATABASE_FILE, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def load_initial_stock():
    if not OLD_STOCK_FILE.exists():
        return {}

    with OLD_STOCK_FILE.open("r", encoding="utf-8") as file:
        saved_stock = json.load(file)

    if not isinstance(saved_stock, dict):
        raise ValueError("stock.json must contain a JSON object.")

    unknown_products = set(saved_stock) - set(PRODUCTS)
    if unknown_products:
        raise ValueError(
            "Unknown products in stock.json: "
            + ", ".join(sorted(unknown_products))
        )

    for product_name, quantity in saved_stock.items():
        if type(quantity) is not int or quantity < 0:
            raise ValueError(
                f"Stock for {product_name} must be a non-negative whole number."
            )

    return saved_stock


def initialize_database(connection):
    with connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS products (
                name TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                price_cents INTEGER NOT NULL CHECK (price_cents >= 0),
                stock INTEGER NOT NULL CHECK (stock >= 0)
            );

            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                salt TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('admin', 'cashier')),
                is_active INTEGER NOT NULL DEFAULT 1
                    CHECK (is_active IN (0, 1))
            );

            CREATE TABLE IF NOT EXISTS sales (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id),
                subtotal_cents INTEGER NOT NULL,
                discount_cents INTEGER NOT NULL,
                total_cents INTEGER NOT NULL,
                paid_cents INTEGER NOT NULL,
                change_cents INTEGER NOT NULL,
                payment_method TEXT NOT NULL DEFAULT 'cash',
                cash_paid_cents INTEGER NOT NULL DEFAULT 0,
                card_paid_cents INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS sale_items (
                id INTEGER PRIMARY KEY,
                sale_id INTEGER NOT NULL REFERENCES sales(id),
                product_name TEXT NOT NULL,
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                unit_price_cents INTEGER NOT NULL,
                total_cents INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sale_payments (
                id INTEGER PRIMARY KEY,
                sale_id INTEGER NOT NULL REFERENCES sales(id),
                method TEXT NOT NULL CHECK (method IN ('cash', 'visa')),
                amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
                card_last4 TEXT
            );
            """
        )

        user_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(users)")
        }
        if "is_active" not in user_columns:
            connection.execute(
                "ALTER TABLE users ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1"
            )

        sales_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(sales)")
        }
        for column_name, definition in (
            ("payment_method", "TEXT NOT NULL DEFAULT 'cash'"),
            ("cash_paid_cents", "INTEGER NOT NULL DEFAULT 0"),
            ("card_paid_cents", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column_name not in sales_columns:
                connection.execute(
                    f"ALTER TABLE sales ADD COLUMN {column_name} {definition}"
                )

        connection.execute(
            """
            UPDATE sales
            SET cash_paid_cents = paid_cents
            WHERE payment_method = 'cash'
              AND cash_paid_cents = 0
              AND card_paid_cents = 0
            """
        )

        product_count = connection.execute(
            "SELECT COUNT(*) FROM products"
        ).fetchone()[0]

        if product_count == 0:
            saved_stock = load_initial_stock()
            connection.executemany(
                """
                INSERT INTO products (name, category, price_cents, stock)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (
                        name,
                        category,
                        price_cents,
                        saved_stock.get(name, 0),
                    )
                    for name, (category, price_cents) in PRODUCTS.items()
                ],
            )


def password_digest(password, salt):
    return hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        PASSWORD_ITERATIONS,
    ).hex()


def create_user(connection, username, role):
    salt, digest = get_new_password_hash()

    with connection:
        connection.execute(
            """
            INSERT INTO users (username, salt, password_hash, role)
            VALUES (?, ?, ?, ?)
            """,
            (username, salt, digest, role),
        )


def get_new_password_hash():
    while True:
        password = getpass("Password (at least 8 characters): ")
        if len(password) < 8:
            print("Password must contain at least 8 characters.")
            continue

        confirmation = getpass("Confirm password: ")
        if password != confirmation:
            print("Passwords do not match. Try again.")
            continue

        break

    salt = secrets.token_bytes(16)
    digest = password_digest(password, salt)
    return salt.hex(), digest


def setup_first_admin(connection):
    print("No administrator exists. Create the first admin account.")

    while True:
        username = input("Admin username: ").strip()
        if username:
            break
        print("Username cannot be empty.")

    create_user(connection, username, "admin")
    print("Admin account created. Please log in.")


def login(connection):
    for _ in range(3):
        username = input("Username (or 'exit' to quit): ").strip()
        if username.lower() == "exit":
            return "exit"

        password = getpass("Password: ")

        user = connection.execute(
            "SELECT id, username, salt, password_hash, role "
            "FROM users WHERE username = ? AND is_active = 1",
            (username,),
        ).fetchone()

        if user is not None:
            salt = bytes.fromhex(user["salt"])
            digest = password_digest(password, salt)
            if secrets.compare_digest(digest, user["password_hash"]):
                return user

        print("Incorrect username or password.")

    return None


def manage_users(connection, current_user):
    while True:
        users = connection.execute(
            """
            SELECT id, username, role, is_active
            FROM users
            ORDER BY username
            """
        ).fetchall()

        print("\n== User Accounts ==")
        for account in users:
            status = "active" if account["is_active"] else "disabled"
            print(
                f"{account['username']} | {account['role']} | {status}"
            )

        username = input(
            "Enter username to manage, or 'back' to return: "
        ).strip()
        if username.lower() == "back":
            return

        account = connection.execute(
            """
            SELECT id, username, role, is_active
            FROM users
            WHERE username = ?
            """,
            (username,),
        ).fetchone()
        if account is None:
            print("User not found.")
            continue

        if not account["is_active"]:
            print("This account is disabled and cannot be changed here.")
            continue

        print("1 - Change username")
        print("2 - Reset password")
        print("3 - Remove account access")
        print("4 - Back")
        action = input("Choose an option: ").strip()

        if action == "1":
            new_username = input("New username: ").strip()
            if not new_username:
                print("Username cannot be empty.")
                continue
            try:
                with connection:
                    connection.execute(
                        "UPDATE users SET username = ? WHERE id = ?",
                        (new_username, account["id"]),
                    )
            except sqlite3.IntegrityError:
                print("That username already exists.")
            else:
                print("Username changed.")
        elif action == "2":
            salt, digest = get_new_password_hash()
            with connection:
                connection.execute(
                    """
                    UPDATE users
                    SET salt = ?, password_hash = ?
                    WHERE id = ?
                    """,
                    (salt, digest, account["id"]),
                )
            print("Password reset successfully.")
        elif action == "3":
            if account["id"] == current_user["id"]:
                print("You cannot remove access from your own account.")
                continue

            if account["role"] == "admin":
                active_admins = connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM users
                    WHERE role = 'admin' AND is_active = 1
                    """
                ).fetchone()[0]
                if active_admins <= 1:
                    print("You cannot remove access from the last active admin.")
                    continue

            confirmation = input(
                f"Remove login access for {account['username']}? (y/n): "
            ).strip().lower()
            if confirmation != "y":
                print("Account was not changed.")
                continue

            with connection:
                connection.execute(
                    "UPDATE users SET is_active = 0 WHERE id = ?",
                    (account["id"],),
                )
            print(
                "Account access removed. Its sales history is preserved."
            )
        elif action != "4":
            print("Choose 1, 2, 3, or 4.")


def display_menu(connection):
    print("\n== Products ==")
    for category in ("drinks", "snacks"):
        print(f"-- {category.title()} --")
        rows = connection.execute(
            """
            SELECT name, price_cents, stock
            FROM products
            WHERE category = ?
            ORDER BY name
            """,
            (category,),
        )
        for product in rows:
            price = product["price_cents"] / 100
            print(
                f"{product['name']} - ${price:.2f} "
                f"(stock: {product['stock']})"
            )


def replenish_stock(connection):
    product_name = input("Product to replenish: ").strip().lower()
    product = connection.execute(
        "SELECT stock FROM products WHERE name = ?",
        (product_name,),
    ).fetchone()

    if product is None:
        print("That product is not on the menu.")
        return

    while True:
        try:
            added_quantity = int(input("Quantity to add: "))
        except ValueError:
            print("Enter a whole number.")
            continue

        if added_quantity <= 0:
            print("Quantity must be greater than zero.")
            continue
        break

    with connection:
        connection.execute(
            "UPDATE products SET stock = stock + ? WHERE name = ?",
            (added_quantity, product_name),
        )

    new_stock = product["stock"] + added_quantity
    print(f"Added {added_quantity} {product_name}. New stock: {new_stock}.")


def get_quantity(prompt):
    while True:
        try:
            quantity = int(input(prompt))
        except ValueError:
            print("Enter a whole number.")
            continue

        if quantity <= 0:
            print("Quantity must be greater than zero.")
            continue
        return quantity


def remove_cart_quantity(cart):
    print("Items in the order:")
    for product_name, item in cart.items():
        print(f"{product_name} - quantity: {item['quantity']}")

    product_name = input(
        "Enter the product name to reduce: "
    ).strip().lower()
    if product_name not in cart:
        print("That product is not in the order.")
        return

    current_quantity = cart[product_name]["quantity"]
    while True:
        quantity_to_remove = get_quantity(
            f"How many {product_name} do you want to remove? "
            f"(1-{current_quantity}): "
        )
        if quantity_to_remove <= current_quantity:
            break
        print(f"You can remove up to {current_quantity}.")

    remaining_quantity = current_quantity - quantity_to_remove
    if remaining_quantity == 0:
        del cart[product_name]
        print(f"Removed {product_name} from the order.")
    else:
        cart[product_name]["quantity"] = remaining_quantity
        print(
            f"Removed {quantity_to_remove} {product_name}. "
            f"{remaining_quantity} remain in the order."
        )


def get_discount_percent():
    while True:
        try:
            percent = int(input("Discount percentage (0-100): "))
        except ValueError:
            print("Enter a whole-number percentage.")
            continue

        if 0 <= percent <= 100:
            return percent
        print("Discount must be between 0 and 100.")


def get_cash_amount(prompt):
    while True:
        try:
            amount = Decimal(input(prompt).strip())
            if not amount.is_finite() or amount < 0:
                raise InvalidOperation
            return int(
                (amount * 100).quantize(
                    Decimal("1"),
                    rounding=ROUND_HALF_UP,
                )
            )
        except (InvalidOperation, ValueError):
            print("Enter a valid non-negative amount, for example 12.50.")


def get_card_amount(max_amount_cents):
    while True:
        amount_cents = get_cash_amount(
            f"Visa amount (up to ${max_amount_cents / 100:.2f}): $"
        )
        if 0 < amount_cents <= max_amount_cents:
            return amount_cents
        print(
            f"Visa amount must be greater than zero and no more than "
            f"${max_amount_cents / 100:.2f}."
        )


def get_positive_cash_amount(prompt):
    while True:
        amount_cents = get_cash_amount(prompt)
        if amount_cents > 0:
            return amount_cents
        print("Payment amount must be greater than zero.")


def get_card_last4():
    while True:
        last4 = input("Enter the last 4 digits of the card: ").strip()
        if len(last4) == 4 and last4.isdigit():
            return last4
        print("Enter exactly 4 digits.")


def print_receipt(connection, sale_id):
    sale = connection.execute(
        """
        SELECT subtotal_cents, discount_cents, total_cents,
               paid_cents, change_cents, payment_method, created_at
        FROM sales
        WHERE id = ?
        """,
        (sale_id,),
    ).fetchone()
    items = connection.execute(
        """
        SELECT product_name, quantity, unit_price_cents, total_cents
        FROM sale_items
        WHERE sale_id = ?
        ORDER BY id
        """,
        (sale_id,),
    )
    payments = connection.execute(
        """
        SELECT method, amount_cents, card_last4
        FROM sale_payments
        WHERE sale_id = ?
        ORDER BY id
        """,
        (sale_id,),
    )

    print("\n========== RECEIPT ==========")
    print(f"Sale: #{sale_id}")
    print(f"Date: {sale['created_at']}")
    print("-----------------------------")
    for item in items:
        print(
            f"{item['product_name']} x {item['quantity']} "
            f"@ ${item['unit_price_cents'] / 100:.2f}"
            f" = ${item['total_cents'] / 100:.2f}"
        )
    print("-----------------------------")
    print(f"Subtotal: ${sale['subtotal_cents'] / 100:.2f}")
    print(f"Discount: ${sale['discount_cents'] / 100:.2f}")
    print(f"Total due: ${sale['total_cents'] / 100:.2f}")
    print("Payments:")
    for payment in payments:
        if payment["method"] == "visa":
            print(
                f"  Visa ****{payment['card_last4']}: "
                f"${payment['amount_cents'] / 100:.2f}"
            )
        else:
            print(f"  Cash: ${payment['amount_cents'] / 100:.2f}")
    print(f"Paid: ${sale['paid_cents'] / 100:.2f}")
    print(f"Change due: ${sale['change_cents'] / 100:.2f}")
    print(f"Payment method: {sale['payment_method']}")
    print("=============================")


def create_sale(connection, user):
    cart = {}

    while True:
        product_name = input(
            "Product name, 'remove' to cancel an item, or 'done' to finish: "
        ).strip().lower()

        if product_name == "done":
            break

        if product_name == "remove":
            if not cart:
                print("There are no items in the order to remove.")
                continue

            remove_cart_quantity(cart)
            continue

        product = connection.execute(
            """
            SELECT price_cents, stock
            FROM products
            WHERE name = ?
            """,
            (product_name,),
        ).fetchone()

        if product is None:
            print("That product is not on the menu.")
            continue

        already_added = cart.get(product_name, {}).get("quantity", 0)
        available = product["stock"] - already_added
        if available <= 0:
            print("This product is out of stock.")
            continue

        while True:
            quantity = get_quantity("Quantity: ")
            if quantity <= available:
                break
            print(f"Only {available} available. Enter the quantity again.")

        cart[product_name] = {
            "quantity": already_added + quantity,
            "price_cents": product["price_cents"],
        }

    if not cart:
        print("No products were ordered.")
        return

    while True:
        print("\n== Review Order ==")
        for product_name, item in cart.items():
            line_total = item["quantity"] * item["price_cents"]
            print(
                f"{product_name} | quantity: {item['quantity']} "
                f"| total: ${line_total / 100:.2f}"
            )

        print("1 - Continue to payment")
        print("2 - Remove a product")
        review_choice = input("Choose an option: ").strip()

        if review_choice == "1":
            break
        if review_choice == "2":
            remove_cart_quantity(cart)
            if not cart:
                print("No products were ordered.")
                return
            continue

        print("Choose 1 or 2.")

    subtotal_cents = sum(
        item["quantity"] * item["price_cents"]
        for item in cart.values()
    )

    print("\n== Order ==")
    for product_name, item in cart.items():
        line_total = item["quantity"] * item["price_cents"]
        print(
            f"{product_name} | quantity: {item['quantity']} "
            f"| total: ${line_total / 100:.2f}"
        )

    discount_percent = 0
    if user["role"] == "admin":
        discount_percent = get_discount_percent()

    discount_cents = round(subtotal_cents * discount_percent / 100)
    total_cents = subtotal_cents - discount_cents
    print(f"Subtotal: ${subtotal_cents / 100:.2f}")
    print(f"Discount: ${discount_cents / 100:.2f}")
    print(f"Amount due: ${total_cents / 100:.2f}")

    cash_paid_cents = 0
    card_paid_cents = 0
    card_payments = []

    while cash_paid_cents + card_paid_cents < total_cents:
        remaining_cents = total_cents - cash_paid_cents - card_paid_cents
        print(
            f"Amount still due: ${remaining_cents / 100:.2f}"
        )
        print("1 - Pay by cash")
        print("2 - Pay by Visa")
        print("3 - Cancel sale")
        payment_choice = input("Choose a payment option: ").strip()

        if payment_choice == "1":
            cash_amount_cents = get_positive_cash_amount("Cash amount: $")
            confirmation = input(
                f"Confirm cash payment of "
                f"${cash_amount_cents / 100:.2f}? (y/n): "
            ).strip().lower()
            if confirmation != "y":
                print("Cash payment not accepted.")
                continue

            cash_paid_cents += cash_amount_cents
            if cash_amount_cents > remaining_cents:
                change_for_payment = cash_amount_cents - remaining_cents
                print(f"Change due: ${change_for_payment / 100:.2f}")
        elif payment_choice == "2":
            visa_amount_cents = get_card_amount(remaining_cents)
            card_last4 = get_card_last4()
            confirmation = input(
                f"Confirm Visa payment of "
                f"${visa_amount_cents / 100:.2f} "
                f"on card ending in {card_last4}? (y/n): "
            ).strip().lower()
            if confirmation != "y":
                print("Visa payment not accepted.")
                continue

            approved = input(
                "Simulate Visa payment approval? (y/n): "
            ).strip().lower()
            if approved == "y":
                card_paid_cents += visa_amount_cents
                card_payments.append((visa_amount_cents, card_last4))
                print(
                    f"Visa payment of ${visa_amount_cents / 100:.2f} "
                    "approved (simulation only)."
                )
            else:
                print("Visa payment was not approved.")
        elif payment_choice == "3":
            print("Sale cancelled. Stock was not changed.")
            return
        else:
            print("Choose 1, 2, or 3.")

    paid_cents = cash_paid_cents + card_paid_cents
    payment_method = (
        "mixed"
        if card_paid_cents and cash_paid_cents
        else "visa"
        if card_paid_cents
        else "cash"
    )
    change_cents = max(0, paid_cents - total_cents)
    print(f"Payment method: {payment_method}")

    confirmation = input("Confirm sale? (y/n): ").strip().lower()
    if confirmation != "y":
        print("Sale cancelled. Stock was not changed.")
        return

    try:
        with connection:
            cursor = connection.execute(
                """
                INSERT INTO sales (
                    user_id, subtotal_cents, discount_cents, total_cents,
                    paid_cents, change_cents, payment_method,
                    cash_paid_cents, card_paid_cents
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user["id"],
                    subtotal_cents,
                    discount_cents,
                    total_cents,
                    paid_cents,
                    change_cents,
                    payment_method,
                    cash_paid_cents,
                    card_paid_cents,
                ),
            )
            sale_id = cursor.lastrowid

            if cash_paid_cents > 0:
                connection.execute(
                    """
                    INSERT INTO sale_payments (
                        sale_id, method, amount_cents
                    )
                    VALUES (?, 'cash', ?)
                    """,
                    (sale_id, cash_paid_cents),
                )

            for amount_cents, card_last4 in card_payments:
                connection.execute(
                    """
                    INSERT INTO sale_payments (
                        sale_id, method, amount_cents, card_last4
                    )
                    VALUES (?, 'visa', ?, ?)
                    """,
                    (sale_id, amount_cents, card_last4),
                )

            for product_name, item in cart.items():
                quantity = item["quantity"]
                update = connection.execute(
                    """
                    UPDATE products
                    SET stock = stock - ?
                    WHERE name = ? AND stock >= ?
                    """,
                    (quantity, product_name, quantity),
                )

                if update.rowcount != 1:
                    raise StockChangedError

                line_total = quantity * item["price_cents"]
                connection.execute(
                    """
                    INSERT INTO sale_items (
                        sale_id, product_name, quantity,
                        unit_price_cents, total_cents
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        sale_id,
                        product_name,
                        quantity,
                        item["price_cents"],
                        line_total,
                    ),
                )
    except StockChangedError:
        print("Stock changed before checkout. No sale was saved; try again.")
        return

    print(f"Sale #{sale_id} saved successfully.")
    print_receipt(connection, sale_id)


def admin_menu(connection, user):
    while True:
        print("\n1 - New sale")
        print("2 - Replenish stock")
        print("3 - Add cashier account")
        print("4 - Manage users (username, password, remove access)")
        print("5 - Log out")
        choice = input("Choose an option: ").strip()

        if choice == "1":
            display_menu(connection)
            create_sale(connection, user)
        elif choice == "2":
            replenish_stock(connection)
        elif choice == "3":
            username = input("New cashier username: ").strip()
            if not username:
                print("Username cannot be empty.")
                continue
            try:
                create_user(connection, username, "cashier")
            except sqlite3.IntegrityError:
                print("That username already exists.")
            else:
                print("Cashier account created.")
        elif choice == "4":
            manage_users(connection, user)
        elif choice == "5":
            return
        else:
            print("Choose 1, 2, 3, 4, or 5.")


def cashier_menu(connection, user):
    while True:
        print("\n1 - New sale")
        print("2 - Log out")
        choice = input("Choose an option: ").strip()

        if choice == "1":
            display_menu(connection)
            create_sale(connection, user)
        elif choice == "2":
            return
        else:
            print("Choose 1 or 2.")


def main():
    connection = connect_database()
    try:
        initialize_database(connection)

        user_count = connection.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]
        if user_count == 0:
            setup_first_admin(connection)

        while True:
            user = login(connection)
            if user == "exit":
                return
            if user is None:
                print("Too many failed login attempts.")
                return

            print(f"Welcome, {user['username']} ({user['role']}).")
            if user["role"] == "admin":
                admin_menu(connection, user)
            else:
                cashier_menu(connection, user)

            again = input("Log in as another user? (y/n): ").strip().lower()
            if again != "y":
                return
    finally:
        connection.close()


if __name__ == "__main__":
    main()
