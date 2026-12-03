import ctypes
import hashlib
import html
import hmac
import os
import secrets
import shutil
import sqlite3
import sys
import tkinter as tk
import webbrowser
import uuid
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from tkinter import font as tkfont
from tkinter import messagebox, simpledialog, ttk

import barcode
from barcode.writer import SVGWriter

import python as core


APP_NAME = "KarimStore"
PASSWORD_ITERATIONS = 600_000
DWM_SYSTEMBACKDROP_TYPE = 38
DWMSBT_MAINWINDOW = 2


def decimal_quantity(quantity_milli):
    return Decimal(quantity_milli) / Decimal(1000)


def stock_quantity_milli(stock):
    return int(
        (Decimal(str(stock)) * 1000).quantize(
            Decimal("1"),
            rounding=ROUND_HALF_UP,
        )
    )


def quantity_milli(value, unit):
    amount = Decimal(value.strip())
    if not amount.is_finite() or amount <= 0:
        raise InvalidOperation
    scaled = amount * 1000
    if scaled != scaled.to_integral_value():
        raise InvalidOperation
    if unit == "piece" and scaled % 1000:
        raise InvalidOperation
    return int(scaled)


def format_quantity(quantity, unit):
    if unit == "piece":
        return f"{quantity / 1000:.0f} pcs"
    return f"{quantity / 1000:.3f} kg"


def line_total_cents(price_cents, quantity_milli):
    amount = Decimal(price_cents) * Decimal(quantity_milli) / 1000
    return int(amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def partial_refund_cents(
    net_total_cents,
    original_quantity_milli,
    already_returned_milli,
    already_refunded_cents,
    quantity_milli_to_return,
):
    remaining = original_quantity_milli - already_returned_milli
    if (
        original_quantity_milli <= 0
        or quantity_milli_to_return <= 0
        or quantity_milli_to_return > remaining
    ):
        raise ValueError("Return quantity exceeds the remaining sold quantity.")
    cumulative_quantity = already_returned_milli + quantity_milli_to_return
    cumulative_refund = int(
        (
            Decimal(net_total_cents)
            * Decimal(cumulative_quantity)
            / Decimal(original_quantity_milli)
        ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )
    refund = cumulative_refund - already_refunded_cents
    if refund < 0:
        raise ValueError("Calculated return refund cannot be negative.")
    return refund


def invoice_return_status(returned_milli, sold_milli):
    if returned_milli <= 0:
        return "Not returned"
    if sold_milli > 0 and returned_milli >= sold_milli:
        return "Fully returned"
    return "Partially returned"


def allocate_net_amounts(gross_amounts, total_cents):
    subtotal = sum(gross_amounts)
    if not gross_amounts:
        return []
    if subtotal == 0:
        return [0] * len(gross_amounts)

    allocations = []
    remainders = []
    for index, gross in enumerate(gross_amounts):
        allocated, remainder = divmod(gross * total_cents, subtotal)
        allocations.append(allocated)
        remainders.append((remainder, index))

    remaining = total_cents - sum(allocations)
    for _remainder, index in sorted(remainders, reverse=True)[:remaining]:
        allocations[index] += 1
    return allocations


def ensure_gui_schema(connection):
    product_columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(products)")
    }
    with connection:
        if "barcode" not in product_columns:
            connection.execute("ALTER TABLE products ADD COLUMN barcode TEXT")
        if "is_active" not in product_columns:
            connection.execute(
                "ALTER TABLE products ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1"
            )
        if "unit" not in product_columns:
            connection.execute(
                "ALTER TABLE products ADD COLUMN unit TEXT NOT NULL DEFAULT 'piece'"
            )
        if "product_key" not in product_columns:
            connection.execute("ALTER TABLE products ADD COLUMN product_key TEXT")

        product_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(products)")
        }
        if "receipt_code" not in {
            row["name"] for row in connection.execute("PRAGMA table_info(sales)")
        }:
            connection.execute("ALTER TABLE sales ADD COLUMN receipt_code TEXT")
        sale_item_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(sale_items)")
        }
        for column_name, definition in (
            ("quantity_milli", "INTEGER NOT NULL DEFAULT 1000"),
            ("unit", "TEXT NOT NULL DEFAULT 'piece'"),
            ("product_key", "TEXT"),
            ("net_total_cents", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column_name not in sale_item_columns:
                connection.execute(
                    f"ALTER TABLE sale_items ADD COLUMN {column_name} {definition}"
                )

        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_products_active_barcode
            ON products(barcode)
            WHERE barcode IS NOT NULL AND barcode <> '' AND is_active = 1
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS categories (
                name TEXT PRIMARY KEY,
                is_active INTEGER NOT NULL DEFAULT 1
                    CHECK (is_active IN (0, 1))
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS shifts (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id),
                opened_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                closed_at TEXT
            )
            """
        )
        sales_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(sales)")
        }
        if "shift_id" not in sales_columns:
            connection.execute(
                "ALTER TABLE sales ADD COLUMN shift_id INTEGER REFERENCES shifts(id)"
            )
        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_shifts_one_open_per_user
            ON shifts(user_id) WHERE closed_at IS NULL
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_sales_shift_id ON sales(shift_id)"
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS sale_returns (
                id INTEGER PRIMARY KEY,
                return_code TEXT UNIQUE,
                sale_id INTEGER NOT NULL REFERENCES sales(id),
                user_id INTEGER NOT NULL REFERENCES users(id),
                refund_cents INTEGER NOT NULL CHECK (refund_cents >= 0),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        return_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(sale_returns)")
        }
        if "shift_id" not in return_columns:
            connection.execute(
                "ALTER TABLE sale_returns ADD COLUMN shift_id INTEGER REFERENCES shifts(id)"
            )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_sale_returns_shift_id "
            "ON sale_returns(shift_id)"
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS sale_return_items (
                id INTEGER PRIMARY KEY,
                return_id INTEGER NOT NULL REFERENCES sale_returns(id),
                sale_item_id INTEGER NOT NULL REFERENCES sale_items(id),
                quantity_milli INTEGER NOT NULL CHECK (quantity_milli > 0),
                refund_cents INTEGER NOT NULL CHECK (refund_cents >= 0),
                restocked INTEGER NOT NULL DEFAULT 1 CHECK (restocked IN (0, 1))
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_sale_returns_sale_id "
            "ON sale_returns(sale_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_sale_return_items_sale_item "
            "ON sale_return_items(sale_item_id)"
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_products_product_key "
            "ON products(product_key) WHERE product_key IS NOT NULL"
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_sales_receipt_code "
            "ON sales(receipt_code) WHERE receipt_code IS NOT NULL"
        )

        for product in connection.execute(
            "SELECT name FROM products WHERE product_key IS NULL"
        ).fetchall():
            connection.execute(
                "UPDATE products SET product_key = ? WHERE name = ?",
                (uuid.uuid4().hex, product["name"]),
            )
        for product in connection.execute(
            "SELECT DISTINCT category FROM products"
        ).fetchall():
            connection.execute(
                "INSERT OR IGNORE INTO categories (name, is_active) VALUES (?, 1)",
                (product["category"],),
            )

        connection.execute(
            """
            UPDATE sale_items
            SET quantity_milli = CAST(ROUND(quantity * 1000) AS INTEGER)
            WHERE quantity_milli = 1000 AND quantity <> 1
            """
        )
        connection.execute(
            """
            UPDATE sale_items
            SET product_key = (
                SELECT p.product_key FROM products p
                WHERE p.name = sale_items.product_name
            )
            WHERE product_key IS NULL
            """
        )

        for sale in connection.execute(
            "SELECT id, subtotal_cents, total_cents FROM sales WHERE receipt_code IS NULL"
        ).fetchall():
            sale_items = connection.execute(
                "SELECT id, total_cents FROM sale_items WHERE sale_id = ? ORDER BY id",
                (sale["id"],),
            ).fetchall()
            net_amounts = allocate_net_amounts(
                [item["total_cents"] for item in sale_items],
                sale["total_cents"],
            )
            for item, net_amount in zip(sale_items, net_amounts):
                connection.execute(
                    "UPDATE sale_items SET net_total_cents = ? WHERE id = ?",
                    (net_amount, item["id"]),
                )
            connection.execute(
                "UPDATE sales SET receipt_code = ? WHERE id = ?",
                (f"INV{sale['id']:010d}", sale["id"]),
            )

        connection.executemany(
            "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)",
            (("store_name", "Karim Store"), ("font_size", "14")),
        )


def configure_storage():
    data_root = Path(os.environ.get("LOCALAPPDATA", Path.home()))
    data_directory = data_root / APP_NAME
    data_directory.mkdir(parents=True, exist_ok=True)

    database_file = data_directory / "store.db"
    if getattr(sys, "frozen", False):
        legacy_database = Path(sys.executable).with_name("store.db")
        core.OLD_STOCK_FILE = Path(sys.executable).with_name("stock.json")
    else:
        legacy_database = Path(__file__).with_name("store.db")
        core.OLD_STOCK_FILE = Path(__file__).with_name("stock.json")

    if not database_file.exists() and legacy_database.exists():
        shutil.copy2(legacy_database, database_file)

    core.DATABASE_FILE = database_file


def money_text(amount_cents):
    if amount_cents < 0:
        return f"-${abs(amount_cents) / 100:.2f}"
    return f"${amount_cents / 100:.2f}"


def ask_password(parent, prompt):
    return simpledialog.askstring(
        "Password",
        prompt,
        parent=parent,
        show="*",
    )


class StoreApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Karim Store - Point of Sale")
        self.root.geometry("1020x680")
        self.root.minsize(820, 560)

        self.connection = core.connect_database()
        core.initialize_database(self.connection)
        ensure_gui_schema(self.connection)
        self.user = None
        self.cart = {}
        self.store_name = self.get_setting("store_name", "Karim Store")
        self.font_size = int(self.get_setting("font_size", "14"))

        self.style = ttk.Style()
        self.apply_glass_theme()
        self.apply_font_size()
        self.root.title(f"{self.store_name} - Point of Sale")
        self.root.geometry("1200x800")
        self.root.minsize(980, 680)
        self.apply_glass_backdrop()

        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.content = ttk.Frame(self.root, padding=18)
        self.content.pack(fill="both", expand=True)

        self.ensure_first_admin()
        self.show_login()

    def apply_glass_theme(self):
        self.colors = {
            "background": "#142231",
            "panel": "#192B3B",
            "panel_highlight": "#22394D",
            "field": "#10202E",
            "border": "#456177",
            "text": "#F2F7FC",
            "muted": "#C1D0DE",
            "accent": "#55C6C5",
            "accent_active": "#3AA7AA",
            "selection": "#286A82",
        }
        colors = self.colors
        self.root.configure(background=colors["background"])
        if "clam" in self.style.theme_names():
            self.style.theme_use("clam")

        self.style.configure(
            ".",
            background=colors["background"],
            foreground=colors["text"],
            bordercolor=colors["border"],
            lightcolor=colors["panel_highlight"],
            darkcolor=colors["background"],
            troughcolor=colors["field"],
            focuscolor=colors["accent"],
        )
        self.style.configure("TFrame", background=colors["background"])
        self.style.configure(
            "TLabelframe",
            background=colors["background"],
            bordercolor=colors["border"],
            relief="solid",
            borderwidth=1,
        )
        self.style.configure(
            "TLabelframe.Label",
            background=colors["background"],
            foreground=colors["accent"],
            font=("Segoe UI", 11, "bold"),
        )
        self.style.configure(
            "TLabel",
            background=colors["background"],
            foreground=colors["text"],
        )
        self.style.configure(
            "Title.TLabel",
            background=colors["background"],
            foreground=colors["text"],
        )
        self.style.configure(
            "Heading.TLabel",
            background=colors["background"],
            foreground=colors["accent"],
        )
        self.style.configure(
            "TButton",
            background=colors["panel_highlight"],
            foreground=colors["text"],
            bordercolor=colors["border"],
            focuscolor=colors["accent"],
            padding=(10, 7),
            relief="raised",
        )
        self.style.map(
            "TButton",
            background=[
                ("disabled", colors["panel"]),
                ("pressed", colors["accent_active"]),
                ("active", colors["accent_active"]),
            ],
            foreground=[
                ("disabled", colors["muted"]),
                ("active", "#FFFFFF"),
            ],
        )
        self.style.configure(
            "TEntry",
            fieldbackground=colors["field"],
            foreground=colors["text"],
            bordercolor=colors["border"],
            padding=6,
        )
        self.style.map(
            "TEntry",
            fieldbackground=[("disabled", colors["panel"])],
            foreground=[("disabled", colors["muted"])],
        )
        self.style.configure(
            "TCombobox",
            fieldbackground=colors["field"],
            background=colors["panel_highlight"],
            foreground=colors["text"],
            arrowcolor=colors["accent"],
            bordercolor=colors["border"],
            padding=5,
        )
        self.style.map(
            "TCombobox",
            fieldbackground=[
                ("readonly", colors["field"]),
                ("disabled", colors["panel"]),
            ],
            foreground=[
                ("readonly", colors["text"]),
                ("disabled", colors["muted"]),
            ],
            selectbackground=[("readonly", colors["field"])],
            selectforeground=[("readonly", colors["text"])],
        )
        self.style.configure(
            "TSpinbox",
            fieldbackground=colors["field"],
            background=colors["panel_highlight"],
            foreground=colors["text"],
            arrowcolor=colors["accent"],
            bordercolor=colors["border"],
            padding=5,
        )
        self.style.configure(
            "Treeview",
            background=colors["panel"],
            fieldbackground=colors["panel"],
            foreground=colors["text"],
            bordercolor=colors["border"],
            rowheight=self.font_size * 2 + 8,
        )
        self.style.map(
            "Treeview",
            background=[("selected", colors["selection"])],
            foreground=[("selected", "#FFFFFF")],
        )
        self.style.configure(
            "Treeview.Heading",
            background=colors["panel_highlight"],
            foreground=colors["text"],
            bordercolor=colors["border"],
            relief="flat",
        )
        self.style.map(
            "Treeview.Heading",
            background=[("active", colors["accent_active"])],
            foreground=[("active", "#FFFFFF")],
        )
        self.style.configure(
            "TSeparator",
            background=colors["border"],
        )
        self.style.configure(
            "TCheckbutton",
            background=colors["background"],
            foreground=colors["text"],
            indicatorcolor=colors["field"],
        )
        self.style.map(
            "TCheckbutton",
            background=[("active", colors["background"])],
            foreground=[("disabled", colors["muted"])],
            indicatorcolor=[
                ("selected", colors["accent"]),
                ("active", colors["panel_highlight"]),
            ],
        )

    def apply_glass_backdrop(self):
        self.glass_backdrop_enabled = False
        if sys.platform != "win32":
            return
        try:
            self.root.update_idletasks()
            backdrop_type = ctypes.c_int(DWMSBT_MAINWINDOW)
            set_window_attribute = (
                ctypes.windll.dwmapi.DwmSetWindowAttribute
            )
            set_window_attribute.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_void_p,
                ctypes.c_uint,
            ]
            set_window_attribute.restype = ctypes.c_long
            result = set_window_attribute(
                ctypes.c_void_p(int(self.root.wm_frame(), 0)),
                ctypes.c_uint(DWM_SYSTEMBACKDROP_TYPE),
                ctypes.byref(backdrop_type),
                ctypes.sizeof(backdrop_type),
            )
        except (AttributeError, OSError):
            return
        self.glass_backdrop_enabled = result == 0

    def get_setting(self, key, default=""):
        row = self.connection.execute(
            "SELECT value FROM app_settings WHERE key = ?",
            (key,),
        ).fetchone()
        return row["value"] if row is not None else default

    def save_setting(self, key, value):
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO app_settings (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def apply_font_size(self):
        for font_name in (
            "TkDefaultFont",
            "TkTextFont",
            "TkMenuFont",
            "TkHeadingFont",
            "TkCaptionFont",
        ):
            tkfont.nametofont(font_name).configure(
                family="Segoe UI",
                size=self.font_size,
            )
        self.style.configure(
            "Title.TLabel",
            font=("Segoe UI", self.font_size + 10, "bold"),
        )
        self.style.configure(
            "Heading.TLabel",
            font=("Segoe UI", self.font_size + 3, "bold"),
        )
        self.style.configure(
            "Treeview",
            font=("Segoe UI", self.font_size),
            rowheight=self.font_size * 2 + 8,
        )
        self.style.configure(
            "Treeview.Heading",
            font=("Segoe UI", self.font_size, "bold"),
        )
        self.style.configure(
            "TButton",
            font=("Segoe UI", self.font_size),
            padding=(10, 7),
        )

    def close(self):
        self.connection.close()
        self.root.destroy()

    def clear_content(self):
        for child in self.content.winfo_children():
            child.destroy()

    def ensure_first_admin(self):
        user_count = self.connection.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]
        if user_count:
            return

        while True:
            username = simpledialog.askstring(
                "Initial setup",
                "Create the first administrator username:",
                parent=self.root,
            )
            if username is None:
                self.root.destroy()
                raise SystemExit
            username = username.strip()
            if username:
                break
            messagebox.showerror(
                "Invalid username",
                "Username cannot be empty.",
                parent=self.root,
            )

        password = self.prompt_new_password()
        if password is None:
            self.root.destroy()
            raise SystemExit
        self.insert_user(username, password, "admin")
        messagebox.showinfo(
            "Setup complete",
            "Administrator account created. Please sign in.",
            parent=self.root,
        )

    def prompt_new_password(self):
        while True:
            password = ask_password(
                self.root,
                "Enter a password (at least 8 characters):",
            )
            if password is None:
                return None
            if len(password) < 8:
                messagebox.showerror(
                    "Invalid password",
                    "Password must contain at least 8 characters.",
                    parent=self.root,
                )
                continue

            confirmation = ask_password(
                self.root,
                "Confirm the password:",
            )
            if confirmation is None:
                return None
            if password != confirmation:
                messagebox.showerror(
                    "Passwords do not match",
                    "Enter the same password in both fields.",
                    parent=self.root,
                )
                continue
            return password

    def insert_user(self, username, password, role):
        salt = secrets.token_bytes(16)
        password_hash = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt,
            PASSWORD_ITERATIONS,
        ).hex()
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO users (username, salt, password_hash, role)
                VALUES (?, ?, ?, ?)
                """,
                (username, salt.hex(), password_hash, role),
            )

    def show_login(self):
        self.user = None
        self.root.deiconify()
        self.root.title(f"{self.store_name} - Sign in")
        self.clear_content()
        self.content.columnconfigure(0, weight=1)

        ttk.Label(
            self.content,
            text=self.store_name,
            style="Title.TLabel",
        ).grid(row=0, column=0, pady=(70, 8))
        ttk.Label(
            self.content,
            text="Sign in to continue",
        ).grid(row=1, column=0, pady=(0, 20))

        form = ttk.Frame(self.content)
        form.grid(row=2, column=0)
        ttk.Label(form, text="Username").grid(
            row=0, column=0, sticky="w", pady=6
        )
        username_entry = ttk.Entry(form, width=34)
        username_entry.grid(row=1, column=0, pady=(0, 10))
        ttk.Label(form, text="Password").grid(
            row=2, column=0, sticky="w", pady=6
        )
        password_entry = ttk.Entry(form, width=34, show="*")
        password_entry.grid(row=3, column=0, pady=(0, 14))

        def authenticate(event=None):
            username = username_entry.get().strip()
            password = password_entry.get()
            if not username or not password:
                messagebox.showerror(
                    "Sign in",
                    "Enter both username and password.",
                    parent=self.root,
                )
                return

            account = self.connection.execute(
                """
                SELECT id, username, salt, password_hash, role
                FROM users
                WHERE username = ? AND is_active = 1
                """,
                (username,),
            ).fetchone()

            is_valid = False
            if account is not None:
                salt = bytes.fromhex(account["salt"])
                candidate = hashlib.pbkdf2_hmac(
                    "sha256",
                    password.encode("utf-8"),
                    salt,
                    PASSWORD_ITERATIONS,
                ).hex()
                is_valid = hmac.compare_digest(
                    candidate,
                    account["password_hash"],
                )

            if not is_valid:
                messagebox.showerror(
                    "Sign in failed",
                    "Incorrect username or password, or the account is disabled.",
                    parent=self.root,
                )
                password_entry.delete(0, tk.END)
                password_entry.focus_set()
                return

            self.user = account
            self.show_home()

        def recover_username():
            password = ask_password(
                self.root,
                "Enter the password for the account you want to recover:",
            )
            if password is None:
                return
            if not password:
                messagebox.showerror(
                    "Username recovery",
                    "Enter the account password to find its username.",
                    parent=self.root,
                )
                return

            matches = []
            accounts = self.connection.execute(
                """
                SELECT id, username, salt, password_hash, role, is_active
                FROM users
                ORDER BY username
                """
            ).fetchall()
            for account in accounts:
                salt = bytes.fromhex(account["salt"])
                candidate = hashlib.pbkdf2_hmac(
                    "sha256",
                    password.encode("utf-8"),
                    salt,
                    PASSWORD_ITERATIONS,
                ).hex()
                if hmac.compare_digest(candidate, account["password_hash"]):
                    matches.append(account)

            active_matches = [
                account for account in matches if account["is_active"]
            ]
            if not active_matches:
                if matches:
                    disabled_usernames = ", ".join(
                        account["username"] for account in matches
                    )
                    messagebox.showinfo(
                        "Account disabled",
                        "The matching account is disabled: "
                        f"{disabled_usernames}. Contact an administrator "
                        "to reactivate it.",
                        parent=self.root,
                    )
                else:
                    messagebox.showerror(
                        "Username not found",
                        "No account matches that password. Check the password "
                        "or ask an administrator to reset it.",
                        parent=self.root,
                    )
                return

            if len(active_matches) == 1:
                account = active_matches[0]
            else:
                usernames = [account["username"] for account in active_matches]
                username = simpledialog.askstring(
                    "Choose your account",
                    "More than one account matches that password. "
                    "Enter your username:\n" + "\n".join(usernames),
                    parent=self.root,
                )
                if username is None:
                    return
                account = next(
                    (
                        match
                        for match in active_matches
                        if match["username"] == username.strip()
                    ),
                    None,
                )
                if account is None:
                    messagebox.showerror(
                        "Username not found",
                        "Choose one of the usernames shown.",
                        parent=self.root,
                    )
                    return

            self.user = account
            messagebox.showinfo(
                "Account recovered",
                f"Signed in as {account['username']}.",
                parent=self.root,
            )
            self.show_home()

        ttk.Button(
            form,
            text="Sign in",
            command=authenticate,
        ).grid(row=4, column=0, sticky="ew")
        ttk.Button(
            form,
            text="Forgot username? Recover using password",
            command=recover_username,
        ).grid(row=5, column=0, sticky="ew", pady=(8, 0))
        ttk.Label(
            form,
            text="Forgot your password? Ask an administrator to reset it.",
        ).grid(row=6, column=0, sticky="w", pady=(8, 0))
        password_entry.bind("<Return>", authenticate)
        username_entry.bind("<Return>", lambda event: password_entry.focus_set())
        username_entry.focus_set()

    def show_home(self):
        self.root.title(f"{self.store_name} - Point of Sale")
        self.clear_content()
        header = ttk.Frame(self.content)
        header.pack(fill="x", pady=(0, 20))
        ttk.Label(
            header,
            text=f"{self.store_name} — {self.user['username']}",
            style="Title.TLabel",
        ).pack(side="left")
        ttk.Button(
            header,
            text="Log out",
            command=self.show_login,
        ).pack(side="right")
        if self.user["role"] == "admin":
            ttk.Button(
                header,
                text="Store settings",
                command=self.show_settings,
            ).pack(side="right", padx=(0, 10))

        actions = ttk.Frame(self.content)
        actions.pack(fill="x", pady=8)
        actions.columnconfigure(0, weight=1)
        actions.columnconfigure(1, weight=1)
        ttk.Button(
            actions,
            text="New sale",
            command=self.show_sale,
        ).grid(row=0, column=0, sticky="ew", padx=5, pady=4, ipady=6)
        ttk.Button(
            actions,
            text="Invoice and return archive",
            command=self.show_archive,
        ).grid(row=0, column=1, sticky="ew", padx=5, pady=4, ipady=6)
        if self.user["role"] == "admin":
            ttk.Button(
                actions,
                text="Returns",
                command=self.show_returns,
            ).grid(row=1, column=0, sticky="ew", padx=5, pady=4, ipady=6)

        if self.user["role"] == "admin":
            ttk.Button(
                actions,
                text="Products and inventory",
                command=self.show_inventory,
            ).grid(row=1, column=1, sticky="ew", padx=5, pady=4, ipady=6)
            ttk.Button(
                actions,
                text="Manage user accounts",
                command=self.show_users,
            ).grid(row=2, column=0, sticky="ew", padx=5, pady=4, ipady=6)

        self.show_shift_status()
        self.show_product_summary()

    def show_shift_status(self):
        frame = ttk.LabelFrame(
            self.content,
            text="Current shift",
            padding=10,
        )
        frame.pack(fill="x", pady=(4, 8))
        shift = self.connection.execute(
            """
            SELECT id, opened_at
            FROM shifts
            WHERE user_id = ? AND closed_at IS NULL
            """,
            (self.user["id"],),
        ).fetchone()
        if shift is None:
            status_text = (
                "No open shift. Sales are still allowed and will be "
                "recorded as unassigned."
            )
        else:
            totals = self.get_shift_totals(shift["id"])
            status_text = (
                f"Shift #{shift['id']} opened {shift['opened_at']} | "
                f"Sales: {money_text(totals['gross_cents'])} | "
                f"Refunds: {money_text(totals['refund_cents'])} | "
                f"Net revenue: {money_text(totals['net_cents'])}"
            )
        ttk.Label(frame, text=status_text).pack(side="left", padx=(0, 10))
        if shift is None:
            ttk.Button(
                frame,
                text="Open shift",
                command=self.open_shift,
            ).pack(side="right", padx=4)
        else:
            ttk.Button(
                frame,
                text="Close shift",
                command=self.close_shift,
            ).pack(side="right", padx=4)
        ttk.Button(
            frame,
            text="Shift reports",
            command=self.show_shift_reports,
        ).pack(side="right", padx=4)

    def get_shift_totals(self, shift_id):
        totals = dict(
            self.connection.execute(
                """
                SELECT COUNT(s.id) AS invoice_count,
                       COALESCE(SUM(s.total_cents), 0) AS gross_cents,
                       COALESCE((
                           SELECT SUM(sr.refund_cents)
                           FROM sale_returns sr
                           WHERE sr.shift_id = ?
                       ), 0) AS refund_cents
                FROM sales s
                WHERE s.shift_id = ?
                """,
                (shift_id, shift_id),
            ).fetchone()
        )
        totals["net_cents"] = totals["gross_cents"] - totals["refund_cents"]
        return totals

    def open_shift(self):
        existing = self.connection.execute(
            "SELECT id FROM shifts WHERE user_id = ? AND closed_at IS NULL",
            (self.user["id"],),
        ).fetchone()
        if existing is not None:
            messagebox.showinfo(
                "Shift already open",
                f"Your shift #{existing['id']} is already open.",
                parent=self.root,
            )
            self.show_home()
            return
        if not messagebox.askyesno(
            "Open shift",
            "Open a new shift for your account?\n"
            "Sales after opening will be included in this shift.",
            parent=self.root,
        ):
            return
        try:
            with self.connection:
                self.connection.execute(
                    "INSERT INTO shifts (user_id) VALUES (?)",
                    (self.user["id"],),
                )
        except sqlite3.IntegrityError as error:
            messagebox.showerror(
                "Could not open shift",
                f"A shift may already be open for this user:\n{error}",
                parent=self.root,
            )
            return
        self.show_home()

    def close_shift(self):
        shift = self.connection.execute(
            """
            SELECT id, opened_at
            FROM shifts
            WHERE user_id = ? AND closed_at IS NULL
            """,
            (self.user["id"],),
        ).fetchone()
        if shift is None:
            messagebox.showinfo(
                "No open shift",
                "There is no open shift for your account.",
                parent=self.root,
            )
            self.show_home()
            return
        totals = self.get_shift_totals(shift["id"])
        if not messagebox.askyesno(
            "Close shift",
            f"Shift #{shift['id']}\n"
            f"Invoices: {totals['invoice_count']}\n"
            f"Sales after discounts: {money_text(totals['gross_cents'])}\n"
            f"Refunds: {money_text(totals['refund_cents'])}\n"
            f"Net revenue: {money_text(totals['net_cents'])}\n\n"
            "Close this shift?",
            parent=self.root,
        ):
            return
        with self.connection:
            cursor = self.connection.execute(
                """
                UPDATE shifts SET closed_at = CURRENT_TIMESTAMP
                WHERE id = ? AND closed_at IS NULL
                """,
                (shift["id"],),
            )
        if cursor.rowcount != 1:
            messagebox.showerror(
                "Shift was not closed",
                "The shift status changed. Refresh the screen and try again.",
                parent=self.root,
            )
            return
        self.show_home()

    def show_shift_reports(self):
        self.clear_content()
        self.add_page_header("Shift reports")
        columns = (
            "shift",
            "cashier",
            "opened",
            "closed",
            "invoices",
            "gross",
            "refunds",
            "net",
        )
        tree = ttk.Treeview(
            self.content,
            columns=columns,
            show="headings",
            height=14,
        )
        for key, title, width in (
            ("shift", "Shift", 75),
            ("cashier", "User", 140),
            ("opened", "Opened", 155),
            ("closed", "Closed", 155),
            ("invoices", "Invoices", 85),
            ("gross", "Sales", 120),
            ("refunds", "Refunds", 120),
            ("net", "Net revenue", 130),
        ):
            tree.heading(key, text=title)
            tree.column(key, width=width, anchor="center")
        tree.pack(fill="both", expand=True)
        if self.user["role"] == "admin":
            shifts = self.connection.execute(
                """
                SELECT sh.id, u.username, sh.opened_at, sh.closed_at,
                       COUNT(s.id) AS invoice_count,
                       COALESCE(SUM(s.total_cents), 0) AS gross_cents,
                       COALESCE((
                           SELECT SUM(sr.refund_cents)
                           FROM sale_returns sr
                           WHERE sr.shift_id = sh.id
                       ), 0) AS refund_cents
                FROM shifts sh
                JOIN users u ON u.id = sh.user_id
                LEFT JOIN sales s ON s.shift_id = sh.id
                GROUP BY sh.id
                ORDER BY sh.id DESC
                """
            )
        else:
            shifts = self.connection.execute(
                """
                SELECT sh.id, u.username, sh.opened_at, sh.closed_at,
                       COUNT(s.id) AS invoice_count,
                       COALESCE(SUM(s.total_cents), 0) AS gross_cents,
                       COALESCE((
                           SELECT SUM(sr.refund_cents)
                           FROM sale_returns sr
                           WHERE sr.shift_id = sh.id
                       ), 0) AS refund_cents
                FROM shifts sh
                JOIN users u ON u.id = sh.user_id
                LEFT JOIN sales s ON s.shift_id = sh.id
                WHERE sh.user_id = ?
                GROUP BY sh.id
                ORDER BY sh.id DESC
                """,
                (self.user["id"],),
            )
        shift_totals = {
            "invoice_count": 0,
            "gross_cents": 0,
            "refund_cents": 0,
        }
        for shift in shifts:
            shift_totals["invoice_count"] += shift["invoice_count"]
            shift_totals["gross_cents"] += shift["gross_cents"]
            shift_totals["refund_cents"] += shift["refund_cents"]
            tree.insert(
                "",
                "end",
                values=(
                    shift["id"],
                    shift["username"],
                    shift["opened_at"],
                    shift["closed_at"] or "Open",
                    shift["invoice_count"],
                    money_text(shift["gross_cents"]),
                    money_text(shift["refund_cents"]),
                    money_text(shift["gross_cents"] - shift["refund_cents"]),
                ),
            )

        shift_totals["net_cents"] = (
            shift_totals["gross_cents"] - shift_totals["refund_cents"]
        )
        ttk.Label(
            self.content,
            text=(
                f"Total for shifts shown: {shift_totals['invoice_count']} invoices | "
                f"Gross: {money_text(shift_totals['gross_cents'])} | "
                f"Refunds: {money_text(shift_totals['refund_cents'])} | "
                f"Net revenue: {money_text(shift_totals['net_cents'])}"
            ),
            style="Heading.TLabel",
        ).pack(anchor="w", pady=10)

        if self.user["role"] == "admin":
            unassigned = self.connection.execute(
                """
                SELECT COUNT(*) AS invoice_count,
                       COALESCE(SUM(s.total_cents), 0) AS gross_cents,
                       COALESCE((
                           SELECT SUM(sr.refund_cents)
                           FROM sale_returns sr
                           WHERE sr.shift_id IS NULL
                       ), 0) AS refund_cents
                FROM sales s
                WHERE s.shift_id IS NULL
                """
            ).fetchone()
            ttk.Label(
                self.content,
                text=(
                    f"Sales without an open shift: {unassigned['invoice_count']} "
                    f"invoices | Gross: {money_text(unassigned['gross_cents'])} | "
                    f"Refunds: {money_text(unassigned['refund_cents'])} | "
                    f"Net: {money_text(unassigned['gross_cents'] - unassigned['refund_cents'])}"
                ),
            ).pack(anchor="w", pady=10)
            ttk.Label(
                self.content,
                text=(
                    "Overall including unassigned: "
                    f"Gross: {money_text(shift_totals['gross_cents'] + unassigned['gross_cents'])} | "
                    f"Refunds: {money_text(shift_totals['refund_cents'] + unassigned['refund_cents'])} | "
                    f"Net revenue: {money_text(shift_totals['net_cents'] + unassigned['gross_cents'] - unassigned['refund_cents'])}"
                ),
                style="Heading.TLabel",
            ).pack(anchor="w", pady=(0, 10))

    def show_product_summary(self):
        summary = ttk.LabelFrame(
            self.content,
            text="Today's stock and sales by category",
            padding=10,
        )
        summary.pack(fill="both", expand=True, pady=(18, 0))

        tables = ttk.Frame(summary)
        tables.pack(fill="both", expand=True)
        stock_frame = ttk.LabelFrame(
            tables,
            text="Stock",
            padding=4,
        )
        stock_frame.pack(side="left", fill="both", expand=True, padx=(0, 4))
        sales_frame = ttk.LabelFrame(
            tables,
            text="Sales today",
            padding=4,
        )
        sales_frame.pack(side="left", fill="both", expand=True, padx=(4, 0))
        stock_tree = ttk.Treeview(
            stock_frame,
            columns=("category", "products", "pieces", "kilograms", "low"),
            show="headings",
            height=6,
        )
        for key, title, width in (
            ("category", "Category", 115),
            ("products", "Products", 70),
            ("pieces", "Pieces", 85),
            ("kilograms", "Kg", 75),
            ("low", "Low-stock", 85),
        ):
            stock_tree.heading(key, text=title)
            stock_tree.column(key, width=width, anchor="center")
        for tag, background, foreground in (
            ("stock-ok", "#174B3B", "#D1FAE5"),
            ("stock-warning", "#5A4316", "#FEF3C7"),
            ("stock-low", "#642E35", "#FEE2E2"),
            ("stock-empty", "#344454", "#E2E8F0"),
        ):
            stock_tree.tag_configure(
                tag,
                background=background,
                foreground=foreground,
            )
        stock_tree.pack(fill="both", expand=True)
        sales_tree = ttk.Treeview(
            sales_frame,
            columns=("category", "invoices", "revenue"),
            show="headings",
            height=6,
        )
        for key, title, width in (
            ("category", "Category", 115),
            ("invoices", "Invoices", 85),
            ("revenue", "Sales", 100),
        ):
            sales_tree.heading(key, text=title)
            sales_tree.column(key, width=width, anchor="center")
        for tag, background, foreground in (
            ("no-sales", "#344454", "#E2E8F0"),
            ("low-sales", "#174B3B", "#D1FAE5"),
            ("medium-sales", "#5A4316", "#FEF3C7"),
            ("high-sales", "#642E35", "#FEE2E2"),
        ):
            sales_tree.tag_configure(
                tag,
                background=background,
                foreground=foreground,
            )
        sales_tree.pack(fill="both", expand=True)

        rows = self.connection.execute(
            """
            SELECT c.name AS category,
                   COUNT(p.name) AS product_count,
                   COALESCE(SUM(
                       CASE WHEN p.unit = 'piece' THEN p.stock ELSE 0 END
                   ), 0) AS piece_stock,
                   COALESCE(SUM(
                       CASE WHEN p.unit = 'kg' THEN p.stock ELSE 0 END
                   ), 0) AS kg_stock,
                   COALESCE(SUM(
                       CASE
                           WHEN p.name IS NOT NULL AND (
                               (p.unit = 'piece' AND p.stock <= 3)
                               OR (p.unit = 'kg' AND p.stock <= 0.500)
                           ) THEN 1
                           ELSE 0
                       END
                   ), 0) AS low_stock_count,
                   COALESCE((
                       SELECT COUNT(DISTINCT s.id)
                       FROM sales s
                       JOIN sale_items si ON si.sale_id = s.id
                       JOIN products sold_product
                         ON sold_product.product_key = si.product_key
                       WHERE sold_product.category = c.name
                         AND date(s.created_at, 'localtime')
                             = date('now', 'localtime')
                   ), 0) AS invoice_count,
                   COALESCE((
                       SELECT SUM(si.net_total_cents)
                       FROM sales s
                       JOIN sale_items si ON si.sale_id = s.id
                       JOIN products sold_product
                         ON sold_product.product_key = si.product_key
                       WHERE sold_product.category = c.name
                         AND date(s.created_at, 'localtime')
                             = date('now', 'localtime')
                   ), 0) AS revenue_cents
            FROM categories c
            LEFT JOIN products p
              ON p.category = c.name AND p.is_active = 1
            WHERE c.is_active = 1
            GROUP BY c.name
            ORDER BY c.name
            """
        )
        for category in rows:
            sales_count = category["invoice_count"]
            sales_tag = (
                "no-sales"
                if sales_count == 0
                else "low-sales"
                if sales_count < 4
                else "medium-sales"
                if sales_count < 10
                else "high-sales"
            )
            low_stock_count = category["low_stock_count"]
            stock_tag = (
                "stock-empty"
                if category["product_count"] == 0
                else "stock-ok"
                if low_stock_count == 0
                else "stock-warning"
                if low_stock_count < 3
                else "stock-low"
            )
            stock_tree.insert(
                "",
                "end",
                iid=category["category"],
                values=(
                    category["category"].title(),
                    category["product_count"],
                    f"{category['piece_stock']:.0f}",
                    f"{category['kg_stock']:.3f}",
                    low_stock_count,
                ),
                tags=(stock_tag,),
            )
            sales_tree.insert(
                "",
                "end",
                iid=category["category"],
                values=(
                    category["category"].title(),
                    sales_count,
                    money_text(category["revenue_cents"] or 0),
                ),
                tags=(sales_tag,),
            )

        legend = ttk.Frame(summary)
        legend.pack(fill="x", pady=(8, 0))
        ttk.Label(
            legend,
            text=(
                "Stock color: green no low-stock items | yellow 1–2 | "
                "red 3+ (piece ≤3, kg ≤0.500)"
            ),
        ).pack(anchor="w")
        ttk.Label(
            legend,
            text=(
                "Sales color by invoices today: gray 0 | green 1–3 | "
                "yellow 4–9 | red 10+"
            ),
        ).pack(anchor="w")

    def show_settings(self):
        self.clear_content()
        self.add_page_header("Store settings")

        form = ttk.LabelFrame(
            self.content,
            text="Branding and readability",
            padding=18,
        )
        form.pack(fill="x", pady=16)

        ttk.Label(form, text="Store name").grid(
            row=0, column=0, sticky="w", pady=8
        )
        store_name_entry = ttk.Entry(form, width=48)
        store_name_entry.insert(0, self.store_name)
        store_name_entry.grid(row=0, column=1, sticky="ew", padx=12, pady=8)

        ttk.Label(form, text="Font size (12–22)").grid(
            row=1, column=0, sticky="w", pady=8
        )
        font_size_var = tk.StringVar(value=str(self.font_size))
        font_size_box = ttk.Spinbox(
            form,
            from_=12,
            to=22,
            increment=1,
            textvariable=font_size_var,
            width=8,
            state="readonly",
        )
        font_size_box.grid(row=1, column=1, sticky="w", padx=12, pady=8)
        form.columnconfigure(1, weight=1)

        def save_settings():
            store_name = store_name_entry.get().strip()
            if not store_name:
                messagebox.showerror(
                    "Invalid store name",
                    "Store name cannot be empty.",
                    parent=self.root,
                )
                return
            try:
                font_size = int(font_size_var.get())
            except ValueError:
                messagebox.showerror(
                    "Invalid font size",
                    "Choose a font size from 12 to 22.",
                    parent=self.root,
                )
                return
            if not 12 <= font_size <= 22:
                messagebox.showerror(
                    "Invalid font size",
                    "Choose a font size from 12 to 22.",
                    parent=self.root,
                )
                return

            self.save_setting("store_name", store_name)
            self.save_setting("font_size", str(font_size))
            self.store_name = store_name
            self.font_size = font_size
            self.apply_font_size()
            self.root.title(f"{self.store_name} - Point of Sale")
            messagebox.showinfo(
                "Settings saved",
                "Store name and font size were updated.",
                parent=self.root,
            )
            self.show_home()

        ttk.Button(
            form,
            text="Save settings",
            command=save_settings,
        ).grid(row=2, column=1, sticky="w", padx=12, pady=(14, 4))

    def show_inventory(self):
        self.clear_content()
        self.add_page_header("Products and inventory")

        list_frame = ttk.LabelFrame(
            self.content,
            text="Product catalog (inactive products remain in sales history)",
            padding=8,
        )
        list_frame.pack(fill="both", expand=True)
        columns = (
            "barcode",
            "name",
            "category",
            "unit",
            "price",
            "stock",
            "status",
        )
        tree = ttk.Treeview(
            list_frame,
            columns=columns,
            show="headings",
            height=8,
        )
        for key, title, width in (
            ("barcode", "Barcode", 170),
            ("name", "Product", 190),
            ("category", "Category", 130),
            ("unit", "Unit", 90),
            ("price", "Price", 110),
            ("stock", "Stock", 90),
            ("status", "Status", 110),
        ):
            tree.heading(key, text=title)
            tree.column(key, width=width, anchor="center")
        tree.pack(fill="both", expand=True)

        form = ttk.LabelFrame(
            self.content,
            text="Add or edit product",
            padding=12,
        )
        form.pack(fill="x", pady=(12, 8))
        self.inventory_product_fields = {}
        field_specs = (
            ("name", "Product name"),
            ("category", "Category"),
            ("unit", "Unit (piece/kg)"),
            ("price", "Price per unit"),
            ("stock", "Starting stock"),
            ("barcode", "Barcode (optional)"),
        )
        for column, (key, label) in enumerate(field_specs):
            ttk.Label(form, text=label).grid(
                row=0,
                column=column,
                padx=6,
                pady=(0, 4),
                sticky="w",
            )
            if key == "category":
                categories = [
                    row["name"]
                    for row in self.connection.execute(
                        """
                        SELECT name FROM categories
                        WHERE is_active = 1 ORDER BY name
                        """
                    )
                ]
                field = ttk.Combobox(
                    form,
                    values=categories,
                    state="normal",
                    width=15,
                )
            elif key == "unit":
                field = ttk.Combobox(
                    form,
                    values=("piece", "kg"),
                    state="readonly",
                    width=10,
                )
            else:
                field = ttk.Entry(form, width=16)
            field.grid(row=1, column=column, padx=6, pady=(0, 6), sticky="ew")
            self.inventory_product_fields[key] = field

        selected_name = {"value": None}

        def field_value(key):
            return self.inventory_product_fields[key].get().strip()

        def set_field_value(key, value):
            field = self.inventory_product_fields[key]
            field.delete(0, tk.END)
            field.insert(0, value)

        def category_options():
            return [
                row["name"]
                for row in self.connection.execute(
                    """
                    SELECT name FROM categories
                    WHERE is_active = 1 ORDER BY name
                    """
                )
            ]

        def clear_product_form():
            selected_name["value"] = None
            tree.selection_remove(*tree.selection())
            for key, _label in field_specs:
                set_field_value(key, "")
            self.inventory_product_fields["category"].configure(
                values=category_options()
            )
            set_field_value("unit", "piece")
            set_field_value(
                "category",
                category_options()[0] if category_options() else "",
            )
            set_field_value("stock", "0")

        def refresh_products():
            tree.delete(*tree.get_children())
            for product in self.connection.execute(
                """
                SELECT name, category, unit, price_cents, stock, barcode, is_active
                FROM products
                ORDER BY is_active DESC, category, name
                """
            ):
                tree.insert(
                    "",
                    "end",
                    iid=product["name"],
                    values=(
                        product["barcode"] or "",
                        product["name"],
                        product["category"],
                        product["unit"],
                        money_text(product["price_cents"]),
                        (
                            f"{product['stock']:.3f}"
                            if product["unit"] == "kg"
                            else f"{product['stock']:.0f}"
                        ),
                        "Active" if product["is_active"] else "Hidden",
                    ),
                )

        def load_selected_product(_event=None):
            selection = tree.selection()
            if not selection:
                return
            name = selection[0]
            product = self.connection.execute(
                """
                SELECT name, category, unit, price_cents, stock, barcode, is_active
                FROM products
                WHERE name = ?
                """,
                (name,),
            ).fetchone()
            if product is None:
                return
            selected_name["value"] = name
            set_field_value("name", product["name"])
            self.inventory_product_fields["category"].configure(
                values=category_options()
            )
            set_field_value("category", product["category"])
            set_field_value("unit", product["unit"])
            set_field_value("price", f"{product['price_cents'] / 100:.2f}")
            set_field_value(
                "stock",
                (
                    f"{product['stock']:.3f}"
                    if product["unit"] == "kg"
                    else f"{product['stock']:.0f}"
                ),
            )
            set_field_value("barcode", product["barcode"] or "")

        def save_product():
            name = field_value("name")
            category = field_value("category").lower()
            unit = field_value("unit")
            barcode = field_value("barcode") or None
            try:
                price = Decimal(field_value("price"))
                if not price.is_finite() or price < 0:
                    raise InvalidOperation
                price_cents = int(
                    (price * 100).quantize(
                        Decimal("1"),
                        rounding=ROUND_HALF_UP,
                    )
                )
                stock_value = Decimal(field_value("stock"))
                if not stock_value.is_finite() or stock_value < 0:
                    raise ValueError
                scaled_stock = stock_value * 1000
                if scaled_stock != scaled_stock.to_integral_value():
                    raise ValueError
                if unit == "piece" and scaled_stock % 1000:
                    raise ValueError
            except (InvalidOperation, ValueError):
                messagebox.showerror(
                    "Invalid product details",
                    "Enter a valid price and stock. Piece stock must be whole; "
                    "kg stock may have up to 3 decimal places.",
                    parent=self.root,
                )
                return
            if not name or not category or unit not in ("piece", "kg"):
                messagebox.showerror(
                    "Missing product details",
                    "Product name, category, and unit are required.",
                    parent=self.root,
                )
                return
            category_row = self.connection.execute(
                "SELECT is_active FROM categories WHERE name = ?",
                (category,),
            ).fetchone()
            if (
                category_row is None
                or (
                    not category_row["is_active"]
                    and (
                        selected_name["value"] is None
                        or category
                        != self.connection.execute(
                            "SELECT category FROM products WHERE name = ?",
                            (selected_name["value"],),
                        ).fetchone()["category"]
                    )
                )
            ):
                messagebox.showerror(
                    "Invalid category",
                    "Choose an active category for this product.",
                    parent=self.root,
                )
                return
            stock = float(stock_value) if unit == "kg" else int(stock_value)

            try:
                with self.connection:
                    if selected_name["value"] is None:
                        self.connection.execute(
                            """
                            INSERT INTO products (
                                name, category, price_cents, stock,
                                barcode, is_active, unit, product_key
                            )
                            VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                            """,
                            (
                                name,
                                category,
                                price_cents,
                                stock,
                                barcode,
                                unit,
                                uuid.uuid4().hex,
                            ),
                        )
                    else:
                        self.connection.execute(
                            """
                            UPDATE products
                            SET name = ?, category = ?, price_cents = ?,
                                stock = ?, barcode = ?, unit = ?
                            WHERE name = ?
                            """,
                            (
                                name,
                                category,
                                price_cents,
                                stock,
                                barcode,
                                unit,
                                selected_name["value"],
                            ),
                        )
            except sqlite3.IntegrityError as error:
                message = (
                    "Product name already exists."
                    if "products.name" in str(error)
                    else "This barcode is already assigned to an active product."
                )
                messagebox.showerror(
                    "Could not save product",
                    message,
                    parent=self.root,
                )
                return

            messagebox.showinfo(
                "Product saved",
                f"{name} was saved to the catalog.",
                parent=self.root,
            )
            refresh_products()
            clear_product_form()

        def toggle_product_status():
            name = selected_name["value"]
            if name is None:
                messagebox.showinfo(
                    "Select a product",
                    "Select a product from the catalog first.",
                    parent=self.root,
                )
                return
            product = self.connection.execute(
                "SELECT is_active FROM products WHERE name = ?",
                (name,),
            ).fetchone()
            new_status = 0 if product["is_active"] else 1
            action = "remove from the menu" if not new_status else "restore to the menu"
            if not messagebox.askyesno(
                "Confirm product change",
                f"Do you want to {action} {name}?",
                parent=self.root,
            ):
                return
            try:
                with self.connection:
                    self.connection.execute(
                        "UPDATE products SET is_active = ? WHERE name = ?",
                        (new_status, name),
                    )
            except sqlite3.IntegrityError:
                messagebox.showerror(
                    "Cannot restore product",
                    "Its barcode is already assigned to another active product.",
                    parent=self.root,
                )
                return
            refresh_products()
            clear_product_form()

        tree.bind("<<TreeviewSelect>>", load_selected_product)
        controls = ttk.Frame(self.content)
        controls.pack(fill="x", pady=(0, 8))
        ttk.Button(
            controls,
            text="Save product",
            command=save_product,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            controls,
            text="New product",
            command=clear_product_form,
        ).pack(side="left", padx=8)
        ttk.Button(
            controls,
            text="Remove/restore from menu",
            command=toggle_product_status,
        ).pack(side="left", padx=8)

        stock_form = ttk.LabelFrame(
            self.content,
            text="Add stock to selected product",
            padding=10,
        )
        stock_form.pack(fill="x", pady=(0, 8))
        stock_quantity = ttk.Entry(stock_form, width=14)
        stock_quantity.pack(side="left", padx=8)

        def add_stock():
            name = selected_name["value"]
            if name is None:
                messagebox.showinfo(
                    "Select a product",
                    "Select a product from the catalog first.",
                    parent=self.root,
                )
                return
            try:
                quantity = Decimal(stock_quantity.get().strip())
                product = self.connection.execute(
                    "SELECT unit FROM products WHERE name = ?",
                    (name,),
                ).fetchone()
                scaled_quantity = quantity * 1000
                if (
                    not quantity.is_finite()
                    or quantity <= 0
                    or scaled_quantity != scaled_quantity.to_integral_value()
                    or (
                        product["unit"] == "piece"
                        and scaled_quantity % 1000
                    )
                ):
                    raise ValueError
            except (InvalidOperation, ValueError):
                messagebox.showerror(
                    "Invalid quantity",
                    "Enter a positive quantity. Use whole pieces or up to "
                    "3 decimal places for kg.",
                    parent=self.root,
                )
                return
            with self.connection:
                self.connection.execute(
                    "UPDATE products SET stock = ROUND(stock + ?, 3) WHERE name = ?",
                    (float(quantity), name),
                )
            refresh_products()
            load_product_by_name(name)
            stock_quantity.delete(0, tk.END)
            messagebox.showinfo(
                "Inventory updated",
                f"Added {quantity} {name}.",
                parent=self.root,
            )

        def load_product_by_name(name):
            if tree.exists(name):
                tree.selection_set(name)
                tree.focus(name)
                load_selected_product()

        ttk.Label(stock_form, text="Quantity to add").pack(side="left")
        ttk.Button(
            stock_form,
            text="Add stock",
            command=add_stock,
        ).pack(side="left", padx=8)
        ttk.Button(
            stock_form,
            text="Manage categories",
            command=self.manage_categories,
        ).pack(side="left", padx=8)
        refresh_products()

    def manage_categories(self):
        categories = self.connection.execute(
            "SELECT name, is_active FROM categories ORDER BY name"
        ).fetchall()
        choices = [
            f"{row['name']} ({'active' if row['is_active'] else 'hidden'})"
            for row in categories
        ]
        action = messagebox.askyesnocancel(
            "Manage categories",
            "Yes: add a category\nNo: hide or restore a category\n"
            "Cancel: close",
            parent=self.root,
        )
        if action is None:
            return
        if action:
            name = simpledialog.askstring(
                "Add category",
                "Category name:",
                parent=self.root,
            )
            if name is None:
                return
            name = name.strip().lower()
            if not name:
                messagebox.showerror(
                    "Invalid category",
                    "Category name cannot be empty.",
                    parent=self.root,
                )
                return
            try:
                with self.connection:
                    self.connection.execute(
                        "INSERT INTO categories (name, is_active) VALUES (?, 1)",
                        (name,),
                    )
            except sqlite3.IntegrityError:
                messagebox.showerror(
                    "Category exists",
                    "That category already exists.",
                    parent=self.root,
                )
                return
            messagebox.showinfo(
                "Category added",
                f"{name.title()} is now available for products.",
                parent=self.root,
            )
            self.show_inventory()
            return
        if not choices:
            messagebox.showinfo(
                "No categories",
                "There are no categories to manage.",
                parent=self.root,
            )
            return
        selected = simpledialog.askstring(
            "Hide or restore category",
            "Enter a category exactly as shown:\n" + "\n".join(choices),
            parent=self.root,
        )
        if selected is None:
            return
        category_name = selected.split(" (", 1)[0].strip().lower()
        category = self.connection.execute(
            "SELECT name, is_active FROM categories WHERE name = ?",
            (category_name,),
        ).fetchone()
        if category is None:
            messagebox.showerror(
                "Category not found",
                "Choose a category from the list.",
                parent=self.root,
            )
            return
        with self.connection:
            self.connection.execute(
                "UPDATE categories SET is_active = ? WHERE name = ?",
                (0 if category["is_active"] else 1, category_name),
            )
        self.show_inventory()

    def show_returns(self):
        if self.user["role"] != "admin":
            messagebox.showerror(
                "Admin access required",
                "Only an admin can process returns.",
                parent=self.root,
            )
            self.show_home()
            return

        self.clear_content()
        self.add_page_header("Returns")
        lookup = ttk.LabelFrame(
            self.content,
            text="Find the original receipt",
            padding=10,
        )
        lookup.pack(fill="x", pady=(0, 10))
        ttk.Label(lookup, text="Scan or enter invoice serial/barcode").pack(
            side="left"
        )
        receipt_entry = ttk.Entry(lookup, width=30)
        receipt_entry.pack(side="left", padx=8)
        sale_info = ttk.Label(self.content, text="Scan a receipt to begin.")
        sale_info.pack(anchor="w", pady=6)

        columns = ("product", "unit", "sold", "returned", "remaining")
        tree = ttk.Treeview(
            self.content,
            columns=columns,
            show="headings",
            height=12,
        )
        for key, title, width in (
            ("product", "Product", 240),
            ("unit", "Unit", 90),
            ("sold", "Sold", 120),
            ("returned", "Returned", 120),
            ("remaining", "Returnable", 120),
        ):
            tree.heading(key, text=title)
            tree.column(key, width=width, anchor="center")
        tree.pack(fill="both", expand=True)
        selected_sale = {"id": None, "code": None}
        return_quantities = {}
        return_total = ttk.Label(
            self.content,
            text="Selected refund: $0.00",
            style="Heading.TLabel",
        )
        return_total.pack(anchor="e", pady=8)

        def display_selected_refund():
            total = sum(
                value["refund_cents"]
                for value in return_quantities.values()
            )
            return_total.configure(
                text=f"Selected refund: {money_text(total)}"
            )

        def lookup_sale(_event=None):
            code = receipt_entry.get().strip().upper()
            if not code:
                return
            selected_sale.update(id=None, code=None)
            return_quantities.clear()
            tree.delete(*tree.get_children())
            sale_info.configure(text="Scan a receipt to begin.")
            display_selected_refund()
            sale = self.connection.execute(
                """
                SELECT id, receipt_code, total_cents, created_at
                FROM sales
                WHERE receipt_code = ? OR CAST(id AS TEXT) = ?
                """,
                (code, code),
            ).fetchone()
            if sale is None:
                messagebox.showerror(
                    "Receipt not found",
                    f"No sale matches receipt {code}.",
                    parent=self.root,
                )
                return
            selected_sale.update(id=sale["id"], code=sale["receipt_code"])
            sale_info.configure(
                text=(
                    f"Invoice {sale['receipt_code']} | "
                    f"Date: {sale['created_at']} | "
                    f"Paid: {money_text(sale['total_cents'])}"
                )
            )
            items = self.connection.execute(
                """
                SELECT si.id, si.product_name, si.unit, si.quantity_milli,
                       COALESCE(SUM(sri.quantity_milli), 0) AS returned_milli
                FROM sale_items si
                LEFT JOIN sale_return_items sri ON sri.sale_item_id = si.id
                WHERE si.sale_id = ?
                GROUP BY si.id
                ORDER BY si.id
                """,
                (sale["id"],),
            )
            for item in items:
                remaining = item["quantity_milli"] - item["returned_milli"]
                tree.insert(
                    "",
                    "end",
                    iid=str(item["id"]),
                    values=(
                        item["product_name"],
                        item["unit"],
                        format_quantity(item["quantity_milli"], item["unit"]),
                        format_quantity(item["returned_milli"], item["unit"]),
                        format_quantity(remaining, item["unit"]),
                    ),
                )
            display_selected_refund()

        def select_return_quantity():
            selection = tree.selection()
            if not selection or selected_sale["id"] is None:
                messagebox.showinfo(
                    "Select a product",
                    "Choose a product from the invoice first.",
                    parent=self.root,
                )
                return
            sale_item_id = int(selection[0])
            item = self.connection.execute(
                """
                SELECT si.product_name, si.unit, si.quantity_milli,
                       si.net_total_cents,
                       COALESCE(SUM(sri.quantity_milli), 0) AS returned_milli,
                       COALESCE(SUM(sri.refund_cents), 0) AS refunded_cents
                FROM sale_items si
                LEFT JOIN sale_return_items sri ON sri.sale_item_id = si.id
                WHERE si.id = ?
                GROUP BY si.id
                """,
                (sale_item_id,),
            ).fetchone()
            remaining = (
                item["quantity_milli"]
                - item["returned_milli"]
                - return_quantities.get(sale_item_id, {}).get("quantity_milli", 0)
            )
            if remaining <= 0:
                messagebox.showinfo(
                    "Nothing to return",
                    "There is no remaining quantity available to return.",
                    parent=self.root,
                )
                return
            value = simpledialog.askstring(
                "Select return quantity",
                f"How much {item['product_name']} should be returned? "
                f"(up to {format_quantity(remaining, item['unit'])})",
                parent=self.root,
            )
            if value is None:
                return
            try:
                quantity = quantity_milli(value, item["unit"])
                if quantity > remaining:
                    raise InvalidOperation
            except (InvalidOperation, ValueError):
                messagebox.showerror(
                    "Invalid quantity",
                    "Enter a valid quantity not greater than the returnable amount.",
                    parent=self.root,
                )
                return
            current = return_quantities.get(
                sale_item_id,
                {"quantity_milli": 0},
            )["quantity_milli"]
            total_selected = current + quantity
            selected_refund = partial_refund_cents(
                item["net_total_cents"],
                item["quantity_milli"],
                item["returned_milli"],
                item["refunded_cents"],
                total_selected,
            )
            return_quantities[sale_item_id] = {
                "quantity_milli": total_selected,
                "refund_cents": selected_refund,
            }
            display_selected_refund()
            messagebox.showinfo(
                "Quantity selected",
                f"{format_quantity(current + quantity, item['unit'])} "
                f"{item['product_name']} selected for return.",
                parent=self.root,
            )

        def remove_return_selection():
            selection = tree.selection()
            if selection:
                return_quantities.pop(int(selection[0]), None)
                display_selected_refund()

        def complete_return():
            if selected_sale["id"] is None or not return_quantities:
                messagebox.showinfo(
                    "No return items",
                    "Find a receipt and select at least one quantity to return.",
                    parent=self.root,
                )
                return
            prepared = []
            total_refund = 0
            for sale_item_id, selected in return_quantities.items():
                item = self.connection.execute(
                    """
                    SELECT si.quantity_milli, si.net_total_cents,
                           COALESCE(SUM(sri.quantity_milli), 0) AS returned_milli,
                           COALESCE(SUM(sri.refund_cents), 0) AS refunded_cents
                    FROM sale_items si
                    LEFT JOIN sale_return_items sri ON sri.sale_item_id = si.id
                    WHERE si.id = ?
                    GROUP BY si.id
                    """,
                    (sale_item_id,),
                ).fetchone()
                quantity = selected["quantity_milli"]
                try:
                    refund = partial_refund_cents(
                        item["net_total_cents"],
                        item["quantity_milli"],
                        item["returned_milli"],
                        item["refunded_cents"],
                        quantity,
                    )
                except ValueError as error:
                    messagebox.showerror(
                        "Return no longer available",
                        f"{error}\nReload the invoice before trying again.",
                        parent=self.root,
                    )
                    lookup_sale()
                    return
                prepared.append((sale_item_id, quantity, refund))
                total_refund += refund
            if not messagebox.askyesno(
                "Confirm return",
                f"Return selected items from invoice "
                f"{selected_sale['code']}?\n"
                f"Cash refund: {money_text(total_refund)}\n"
                "Returned items will be added back to saleable stock.",
                parent=self.root,
            ):
                return
            try:
                with self.connection:
                    return_shift = self.connection.execute(
                        """
                        SELECT id FROM shifts
                        WHERE user_id = ? AND closed_at IS NULL
                        """,
                        (self.user["id"],),
                    ).fetchone()
                    return_shift_id = (
                        return_shift["id"] if return_shift is not None else None
                    )
                    cursor = self.connection.execute(
                        """
                        INSERT INTO sale_returns (
                            sale_id, user_id, refund_cents, shift_id
                        )
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            selected_sale["id"],
                            self.user["id"],
                            total_refund,
                            return_shift_id,
                        ),
                    )
                    return_id = cursor.lastrowid
                    return_code = f"RET{return_id:010d}"
                    self.connection.execute(
                        "UPDATE sale_returns SET return_code = ? WHERE id = ?",
                        (return_code, return_id),
                    )
                    for sale_item_id, quantity, refund in prepared:
                        current_item = self.connection.execute(
                            """
                            SELECT si.quantity_milli, si.net_total_cents,
                                   COALESCE(SUM(sri.quantity_milli), 0)
                                       AS returned_milli,
                                   COALESCE(SUM(sri.refund_cents), 0)
                                       AS refunded_cents
                            FROM sale_items si
                            LEFT JOIN sale_return_items sri
                                ON sri.sale_item_id = si.id
                            WHERE si.id = ?
                            GROUP BY si.id
                            """,
                            (sale_item_id,),
                        ).fetchone()
                        if quantity > (
                            current_item["quantity_milli"]
                            - current_item["returned_milli"]
                        ):
                            raise sqlite3.DatabaseError(
                                "The selected quantity is no longer available."
                            )
                        try:
                            current_refund = partial_refund_cents(
                                current_item["net_total_cents"],
                                current_item["quantity_milli"],
                                current_item["returned_milli"],
                                current_item["refunded_cents"],
                                quantity,
                            )
                        except ValueError as error:
                            raise sqlite3.DatabaseError(str(error)) from error
                        if current_refund != refund:
                            raise sqlite3.DatabaseError(
                                "The invoice return amount changed. "
                                "Please reload the invoice."
                            )
                        self.connection.execute(
                            """
                            INSERT INTO sale_return_items (
                                return_id, sale_item_id, quantity_milli,
                                refund_cents, restocked
                            )
                            VALUES (?, ?, ?, ?, 1)
                            """,
                            (return_id, sale_item_id, quantity, refund),
                        )
                        product = self.connection.execute(
                            """
                            SELECT si.product_key
                            FROM sale_items si WHERE si.id = ?
                            """,
                            (sale_item_id,),
                        ).fetchone()
                        updated = self.connection.execute(
                            """
                            UPDATE products
                            SET stock = ROUND(stock + (? / 1000.0), 3)
                            WHERE product_key = ?
                            """,
                            (quantity, product["product_key"]),
                        )
                        if updated.rowcount != 1:
                            raise sqlite3.DatabaseError(
                                "The original product could not be restocked."
                            )
            except sqlite3.Error as error:
                messagebox.showerror(
                    "Could not complete return",
                    f"No return was saved:\n{error}",
                    parent=self.root,
                )
                return
            self.print_return_receipt(return_id)
            lookup_sale()

        receipt_entry.bind("<Return>", lookup_sale)
        ttk.Button(
            lookup,
            text="Find invoice",
            command=lookup_sale,
        ).pack(side="left")
        controls = ttk.Frame(self.content)
        controls.pack(fill="x", pady=10)
        ttk.Button(
            controls,
            text="Select return quantity",
            command=select_return_quantity,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            controls,
            text="Remove selected quantity",
            command=remove_return_selection,
        ).pack(side="left", padx=8)
        ttk.Button(
            controls,
            text="Complete return",
            command=complete_return,
        ).pack(side="right")

    def add_page_header(self, title):
        self.root.title(f"{self.store_name} - {title}")
        header = ttk.Frame(self.content)
        header.pack(fill="x", pady=(0, 14))
        ttk.Label(
            header,
            text=title,
            style="Title.TLabel",
        ).pack(side="left")
        ttk.Button(
            header,
            text="Back",
            command=self.show_home,
        ).pack(side="right")

    def show_archive(self):
        self.clear_content()
        self.add_page_header("Invoice and return archive")

        search_frame = ttk.LabelFrame(
            self.content,
            text="Search saved invoices and returns",
            padding=10,
        )
        search_frame.pack(fill="x", pady=(0, 10))
        ttk.Label(search_frame, text="Type").pack(side="left")
        record_type = ttk.Combobox(
            search_frame,
            values=("All", "Invoices", "Returns"),
            state="readonly",
            width=12,
        )
        record_type.set("All")
        record_type.pack(side="left", padx=(6, 14))
        ttk.Label(search_frame, text="Serial, invoice number, or product").pack(
            side="left"
        )
        search_entry = ttk.Entry(search_frame, width=34)
        search_entry.pack(side="left", padx=8)

        columns = (
            "type",
            "serial",
            "invoice",
            "date",
            "amount",
            "status",
        )
        tree = ttk.Treeview(
            self.content,
            columns=columns,
            show="headings",
            height=9,
        )
        for key, title, width in (
            ("type", "Record", 100),
            ("serial", "Serial", 180),
            ("invoice", "Original invoice", 180),
            ("date", "Date", 170),
            ("amount", "Amount", 120),
            ("status", "Status", 170),
        ):
            tree.heading(key, text=title)
            tree.column(key, width=width, anchor="center")
        tree.pack(fill="both", expand=True)

        details_frame = ttk.LabelFrame(
            self.content,
            text="Record details",
            padding=8,
        )
        details_frame.pack(fill="both", expand=True, pady=(10, 0))
        details = tk.Text(
            details_frame,
            height=12,
            wrap="word",
            font=("Consolas", self.font_size),
            background=self.colors["field"],
            foreground=self.colors["text"],
            insertbackground=self.colors["text"],
            selectbackground=self.colors["selection"],
            selectforeground="#FFFFFF",
            relief="flat",
            padx=8,
            pady=8,
        )
        details.pack(fill="both", expand=True)
        details.insert("1.0", "Choose an invoice or return to see its details.")
        details.configure(state="disabled")

        def display_details(text):
            details.configure(state="normal")
            details.delete("1.0", tk.END)
            details.insert("1.0", text)
            details.configure(state="disabled")

        def show_invoice_details(sale_id):
            sale = self.connection.execute(
                """
                SELECT s.id, s.receipt_code, s.created_at, s.subtotal_cents,
                       s.discount_cents, s.total_cents, s.paid_cents,
                       s.change_cents, s.payment_method, s.shift_id,
                       s.cash_paid_cents,
                       s.card_paid_cents, u.username,
                       COALESCE((
                           SELECT SUM(sr.refund_cents)
                           FROM sale_returns sr WHERE sr.sale_id = s.id
                       ), 0) AS refunded_cents,
                       COALESCE((
                           SELECT SUM(sri.quantity_milli)
                           FROM sale_return_items sri
                           JOIN sale_items si ON si.id = sri.sale_item_id
                           WHERE si.sale_id = s.id
                       ), 0) AS returned_milli,
                       COALESCE((
                           SELECT SUM(si.quantity_milli)
                           FROM sale_items si WHERE si.sale_id = s.id
                       ), 0) AS sold_milli
                FROM sales s
                JOIN users u ON u.id = s.user_id
                WHERE s.id = ?
                """,
                (sale_id,),
            ).fetchone()
            if sale is None:
                display_details("The selected invoice could not be found.")
                return
            status = invoice_return_status(
                sale["returned_milli"],
                sale["sold_milli"],
            )
            lines = [
                f"Invoice: {sale['receipt_code']}",
                f"Status: {status}",
                f"Date: {sale['created_at']}",
                f"Cashier: {sale['username']}",
                (
                    f"Shift: #{sale['shift_id']}"
                    if sale["shift_id"] is not None
                    else "Shift: No open shift (unassigned)"
                ),
                f"Subtotal: {money_text(sale['subtotal_cents'])}",
                f"Discount: {money_text(sale['discount_cents'])}",
                f"Total: {money_text(sale['total_cents'])}",
                f"Paid: {money_text(sale['paid_cents'])}",
                f"Change: {money_text(sale['change_cents'])}",
                f"Payment method: {sale['payment_method']}",
                f"Cash paid: {money_text(sale['cash_paid_cents'])}",
                f"Visa paid: {money_text(sale['card_paid_cents'])}",
                f"Refunded: {money_text(sale['refunded_cents'])}",
                "",
                "PRODUCTS",
            ]
            items = self.connection.execute(
                """
                SELECT si.id, si.product_name, si.unit, si.quantity_milli,
                       si.unit_price_cents, si.total_cents, si.net_total_cents,
                       COALESCE((
                           SELECT SUM(sri.quantity_milli)
                           FROM sale_return_items sri
                           WHERE sri.sale_item_id = si.id
                       ), 0) AS returned_milli,
                       COALESCE((
                           SELECT SUM(sri.refund_cents)
                           FROM sale_return_items sri
                           WHERE sri.sale_item_id = si.id
                       ), 0) AS refunded_cents
                FROM sale_items si
                WHERE si.sale_id = ?
                ORDER BY si.id
                """,
                (sale_id,),
            )
            for item in items:
                lines.extend(
                    (
                        f"- {item['product_name']} | "
                        f"{format_quantity(item['quantity_milli'], item['unit'])} "
                        f"@ {money_text(item['unit_price_cents'])} each | "
                        f"line total {money_text(item['total_cents'])}",
                        f"  Returned: "
                        f"{format_quantity(item['returned_milli'], item['unit'])}"
                        f" | refund {money_text(item['refunded_cents'])}",
                    )
                )
            return_rows = self.connection.execute(
                """
                SELECT sr.id, sr.return_code, sr.created_at, sr.refund_cents,
                       u.username
                FROM sale_returns sr
                JOIN users u ON u.id = sr.user_id
                WHERE sr.sale_id = ?
                ORDER BY sr.id
                """,
                (sale_id,),
            )
            lines.extend(("", "RETURNS"))
            for returned in return_rows:
                lines.append(
                    f"- {returned['return_code']} | {returned['created_at']} | "
                    f"{money_text(returned['refund_cents'])} cash | "
                    f"processed by {returned['username']}"
                )
            display_details("\n".join(lines))

        def show_return_details(return_id):
            returned = self.connection.execute(
                """
                SELECT sr.id, sr.return_code, sr.created_at, sr.refund_cents,
                       sr.shift_id, s.receipt_code, u.username
                FROM sale_returns sr
                JOIN sales s ON s.id = sr.sale_id
                JOIN users u ON u.id = sr.user_id
                WHERE sr.id = ?
                """,
                (return_id,),
            ).fetchone()
            if returned is None:
                display_details("The selected return could not be found.")
                return
            lines = [
                f"Return: {returned['return_code']}",
                "Status: Completed",
                f"Original invoice: {returned['receipt_code']}",
                f"Date: {returned['created_at']}",
                f"Processed by: {returned['username']}",
                (
                    f"Shift: #{returned['shift_id']}"
                    if returned["shift_id"] is not None
                    else "Shift: No open shift (unassigned)"
                ),
                f"Cash refund: {money_text(returned['refund_cents'])}",
                "",
                "RETURNED PRODUCTS",
            ]
            items = self.connection.execute(
                """
                SELECT si.product_name, si.unit, si.unit_price_cents,
                       sri.quantity_milli,
                       sri.refund_cents, sri.restocked
                FROM sale_return_items sri
                JOIN sale_items si ON si.id = sri.sale_item_id
                WHERE sri.return_id = ?
                ORDER BY sri.id
                """,
                (return_id,),
            )
            for item in items:
                lines.append(
                    f"- {item['product_name']} | "
                    f"{format_quantity(item['quantity_milli'], item['unit'])} | "
                    f"unit price {money_text(item['unit_price_cents'])} | "
                    f"refund {money_text(item['refund_cents'])} | "
                    f"{'restocked' if item['restocked'] else 'not restocked'}"
                )
            display_details("\n".join(lines))

        def load_selected_details(_event=None):
            selection = tree.selection()
            if not selection:
                return
            record_id = selection[0]
            if record_id.startswith("invoice-"):
                show_invoice_details(int(record_id.removeprefix("invoice-")))
            else:
                show_return_details(int(record_id.removeprefix("return-")))

        def search_records(_event=None):
            tree.delete(*tree.get_children())
            term = search_entry.get().strip()
            pattern = f"%{term}%"
            mode = record_type.get()
            if mode in ("All", "Invoices"):
                invoices = self.connection.execute(
                    """
                    SELECT s.id, s.receipt_code, s.created_at, s.total_cents,
                           COALESCE((
                               SELECT SUM(sri.quantity_milli)
                               FROM sale_return_items sri
                               JOIN sale_items si ON si.id = sri.sale_item_id
                               WHERE si.sale_id = s.id
                           ), 0) AS returned_milli,
                           COALESCE((
                               SELECT SUM(si.quantity_milli)
                               FROM sale_items si WHERE si.sale_id = s.id
                           ), 0) AS sold_milli
                    FROM sales s
                    WHERE ? = ''
                       OR s.receipt_code LIKE ?
                       OR CAST(s.id AS TEXT) LIKE ?
                       OR EXISTS (
                           SELECT 1 FROM sale_items si
                           WHERE si.sale_id = s.id
                             AND si.product_name LIKE ?
                       )
                    ORDER BY s.id DESC
                    LIMIT 500
                    """,
                    (term, pattern, pattern, pattern),
                )
                for invoice in invoices:
                    status = invoice_return_status(
                        invoice["returned_milli"],
                        invoice["sold_milli"],
                    )
                    tree.insert(
                        "",
                        "end",
                        iid=f"invoice-{invoice['id']}",
                        values=(
                            "Invoice",
                            invoice["receipt_code"],
                            invoice["receipt_code"],
                            invoice["created_at"],
                            money_text(invoice["total_cents"]),
                            status,
                        ),
                    )
            if mode in ("All", "Returns"):
                returns = self.connection.execute(
                    """
                    SELECT sr.id, sr.return_code, sr.created_at,
                           sr.refund_cents, s.receipt_code
                    FROM sale_returns sr
                    JOIN sales s ON s.id = sr.sale_id
                    WHERE ? = ''
                       OR sr.return_code LIKE ?
                       OR s.receipt_code LIKE ?
                       OR EXISTS (
                           SELECT 1
                           FROM sale_return_items sri
                           JOIN sale_items si ON si.id = sri.sale_item_id
                           WHERE sri.return_id = sr.id
                             AND si.product_name LIKE ?
                       )
                    ORDER BY sr.id DESC
                    LIMIT 500
                    """,
                    (term, pattern, pattern, pattern),
                )
                for returned in returns:
                    tree.insert(
                        "",
                        "end",
                        iid=f"return-{returned['id']}",
                        values=(
                            "Return",
                            returned["return_code"],
                            returned["receipt_code"],
                            returned["created_at"],
                            money_text(returned["refund_cents"]),
                            "Completed",
                        ),
                    )
            if tree.get_children():
                tree.selection_set(tree.get_children()[0])
                tree.focus(tree.get_children()[0])
                load_selected_details()
            else:
                display_details("No saved records matched your search.")

        tree.bind("<<TreeviewSelect>>", load_selected_details)
        search_entry.bind("<Return>", search_records)
        record_type.bind("<<ComboboxSelected>>", search_records)
        ttk.Button(
            search_frame,
            text="Search",
            command=search_records,
        ).pack(side="left", padx=8)
        search_records()

    def show_users(self):
        self.clear_content()
        self.add_page_header("Manage user accounts")

        columns = ("username", "role", "status")
        tree = ttk.Treeview(
            self.content,
            columns=columns,
            show="headings",
            height=12,
        )
        for key, title, width in (
            ("username", "Username", 300),
            ("role", "Role", 180),
            ("status", "Status", 180),
        ):
            tree.heading(key, text=title)
            tree.column(key, width=width, anchor="center")
        tree.pack(fill="both", expand=True)

        def refresh_users():
            tree.delete(*tree.get_children())
            for account in self.connection.execute(
                """
                SELECT id, username, role, is_active
                FROM users
                ORDER BY username
                """
            ):
                tree.insert(
                    "",
                    "end",
                    iid=str(account["id"]),
                    values=(
                        account["username"],
                        account["role"],
                        "Active" if account["is_active"] else "Disabled",
                    ),
                )

        def selected_user():
            selection = tree.selection()
            if not selection:
                messagebox.showinfo(
                    "Select a user",
                    "Select a user account first.",
                    parent=self.root,
                )
                return None
            return self.connection.execute(
                """
                SELECT id, username, role, is_active
                FROM users
                WHERE id = ?
                """,
                (int(selection[0]),),
            ).fetchone()

        def add_user():
            role_choice = messagebox.askyesnocancel(
                "Add user account",
                "Yes: create an admin account\n"
                "No: create a cashier account\n"
                "Cancel: close",
                parent=self.root,
            )
            if role_choice is None:
                return
            role = "admin" if role_choice else "cashier"
            username = simpledialog.askstring(
                "Add user",
                f"{role.title()} username:",
                parent=self.root,
            )
            if username is None:
                return
            username = username.strip()
            if not username:
                messagebox.showerror(
                    "Invalid username",
                    "Username cannot be empty.",
                    parent=self.root,
                )
                return

            password = self.prompt_new_password()
            if password is None:
                return
            try:
                self.insert_user(username, password, role)
            except sqlite3.IntegrityError:
                messagebox.showerror(
                    "Username already exists",
                    "Choose a different username, or reactivate the existing account.",
                    parent=self.root,
                )
                return
            refresh_users()

        def change_username():
            account = selected_user()
            if account is None:
                return
            username = simpledialog.askstring(
                "Change username",
                "New username:",
                initialvalue=account["username"],
                parent=self.root,
            )
            if username is None:
                return
            username = username.strip()
            if not username:
                messagebox.showerror(
                    "Invalid username",
                    "Username cannot be empty.",
                    parent=self.root,
                )
                return
            try:
                with self.connection:
                    self.connection.execute(
                        "UPDATE users SET username = ? WHERE id = ?",
                        (username, account["id"]),
                    )
            except sqlite3.IntegrityError:
                messagebox.showerror(
                    "Username already exists",
                    "Choose a different username.",
                    parent=self.root,
                )
                return
            if account["id"] == self.user["id"]:
                self.user = self.connection.execute(
                    "SELECT id, username, role FROM users WHERE id = ?",
                    (account["id"],),
                ).fetchone()
            refresh_users()

        def reset_password():
            account = selected_user()
            if account is None:
                return
            password = self.prompt_new_password()
            if password is None:
                return
            salt = secrets.token_bytes(16)
            password_hash = hashlib.pbkdf2_hmac(
                "sha256",
                password.encode("utf-8"),
                salt,
                PASSWORD_ITERATIONS,
            ).hex()
            with self.connection:
                self.connection.execute(
                    """
                    UPDATE users
                    SET salt = ?, password_hash = ?
                    WHERE id = ?
                    """,
                    (salt.hex(), password_hash, account["id"]),
                )
            messagebox.showinfo(
                "Password updated",
                f"Password changed for {account['username']}.",
                parent=self.root,
            )

        def toggle_user_access():
            account = selected_user()
            if account is None:
                return
            new_status = 0 if account["is_active"] else 1
            if account["id"] == self.user["id"]:
                messagebox.showerror(
                    "Cannot change your own account",
                    "You cannot disable or reactivate your current account.",
                    parent=self.root,
                )
                return

            if account["role"] == "admin" and not new_status:
                active_admin_count = self.connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM users
                    WHERE role = 'admin' AND is_active = 1
                    """
                ).fetchone()[0]
                if active_admin_count <= 1:
                    messagebox.showerror(
                        "Cannot disable account",
                        "The last active admin cannot be disabled.",
                        parent=self.root,
                    )
                    return

            if not messagebox.askyesno(
                "Change account access",
                f"{'Enable' if new_status else 'Disable'} login access for "
                f"{account['username']}? Sales history will remain.",
                parent=self.root,
            ):
                return

            with self.connection:
                self.connection.execute(
                    "UPDATE users SET is_active = ? WHERE id = ?",
                    (new_status, account["id"]),
                )
            refresh_users()

        def delete_user():
            account = selected_user()
            if account is None:
                return
            if account["id"] == self.user["id"]:
                messagebox.showerror(
                    "Cannot delete account",
                    "You cannot delete the account you are currently using.",
                    parent=self.root,
                )
                return
            if account["role"] == "admin" and account["is_active"]:
                active_admin_count = self.connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM users
                    WHERE role = 'admin' AND is_active = 1
                    """
                ).fetchone()[0]
                if active_admin_count <= 1:
                    messagebox.showerror(
                        "Cannot delete account",
                        "The last active admin cannot be deleted.",
                        parent=self.root,
                    )
                    return

            history_count = self.connection.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM sales WHERE user_id = ?) +
                    (SELECT COUNT(*) FROM sale_returns WHERE user_id = ?)
                """,
                (account["id"], account["id"]),
            ).fetchone()[0]
            if history_count:
                messagebox.showerror(
                    "Account has history",
                    f"{account['username']} is linked to {history_count} "
                    "sale or return record(s). To preserve the audit history, "
                    "disable this account instead of deleting it.",
                    parent=self.root,
                )
                return
            if not messagebox.askyesno(
                "Delete user account",
                f"Permanently delete {account['username']}? This cannot be undone.",
                parent=self.root,
            ):
                return
            try:
                with self.connection:
                    self.connection.execute(
                        "DELETE FROM users WHERE id = ?",
                        (account["id"],),
                    )
            except sqlite3.IntegrityError as error:
                messagebox.showerror(
                    "Could not delete account",
                    f"The account is still referenced by saved records:\n{error}",
                    parent=self.root,
                )
                return
            refresh_users()

        buttons = ttk.Frame(self.content)
        buttons.pack(fill="x", pady=12)
        for title, action in (
            ("Add user", add_user),
            ("Change username", change_username),
            ("Reset password", reset_password),
            ("Enable/disable account", toggle_user_access),
            ("Delete account", delete_user),
        ):
            ttk.Button(
                buttons,
                text=title,
                command=action,
            ).pack(side="left", padx=(0, 8))

        refresh_users()

    def show_sale(self):
        self.cart = {}
        self.clear_content()
        self.add_page_header("New sale")

        body = ttk.Frame(self.content)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.columnconfigure(1, weight=2)
        body.rowconfigure(0, weight=1)

        products_frame = ttk.LabelFrame(
            body,
            text="Available products",
            padding=8,
        )
        products_frame.grid(
            row=0,
            column=0,
            sticky="nsew",
            padx=(0, 8),
        )
        scan_frame = ttk.Frame(products_frame)
        scan_frame.pack(fill="x", pady=(0, 8))
        ttk.Label(scan_frame, text="Scan barcode").pack(anchor="w")
        barcode_entry = ttk.Entry(scan_frame)
        barcode_entry.pack(fill="x")

        cart_frame = ttk.LabelFrame(
            body,
            text="Current order",
            padding=8,
        )
        cart_frame.grid(
            row=0,
            column=1,
            sticky="nsew",
            padx=(8, 0),
        )

        product_columns = ("name", "unit", "barcode", "price", "stock")
        product_tree = ttk.Treeview(
            products_frame,
            columns=product_columns,
            show="headings",
            height=14,
        )
        for key, title, width in (
            ("name", "Product", 130),
            ("unit", "Unit", 55),
            ("barcode", "Barcode", 110),
            ("price", "Price", 90),
            ("stock", "Stock", 55),
        ):
            product_tree.heading(key, text=title)
            product_tree.column(key, width=width, anchor="center")
        product_tree.pack(fill="both", expand=True)

        products = {}
        for product in self.connection.execute(
            """
            SELECT p.name, p.unit, p.barcode, p.price_cents, p.stock
            FROM products p
            JOIN categories c ON c.name = p.category AND c.is_active = 1
            WHERE p.is_active = 1
            ORDER BY p.name
            """
        ):
            products[product["name"]] = dict(product)
            product_tree.insert(
                "",
                "end",
                iid=product["name"],
                values=(
                    product["name"],
                    product["unit"],
                    product["barcode"] or "",
                    money_text(product["price_cents"]),
                    (
                        f"{product['stock']:.3f}"
                        if product["unit"] == "kg"
                        else f"{product['stock']:.0f}"
                    ),
                ),
            )

        quantity_row = ttk.Frame(products_frame)
        quantity_row.pack(fill="x", pady=8)
        quantity_entry = ttk.Entry(quantity_row, width=8)
        quantity_entry.insert(0, "1")
        quantity_entry.pack(side="left", padx=(0, 8))

        cart_columns = ("name", "quantity", "total")
        cart_tree = ttk.Treeview(
            cart_frame,
            columns=cart_columns,
            show="headings",
            height=14,
        )
        for key, title, width in (
            ("name", "Product", 170),
            ("quantity", "Quantity", 90),
            ("total", "Total", 120),
        ):
            cart_tree.heading(key, text=title)
            cart_tree.column(key, width=width, anchor="center")
        cart_tree.pack(fill="both", expand=True)
        subtotal_label = ttk.Label(
            cart_frame,
            text="Subtotal: $0.00",
            style="Heading.TLabel",
        )
        subtotal_label.pack(anchor="e", pady=8)

        def refresh_cart():
            cart_tree.delete(*cart_tree.get_children())
            subtotal_cents = 0
            for product_name, item in self.cart.items():
                line_total = line_total_cents(
                    item["price_cents"],
                    item["quantity"],
                )
                subtotal_cents += line_total
                cart_tree.insert(
                    "",
                    "end",
                    iid=product_name,
                    values=(
                        product_name,
                        format_quantity(item["quantity"], item["unit"]),
                        money_text(line_total),
                    ),
                )
            subtotal_label.configure(
                text=f"Subtotal: {money_text(subtotal_cents)}"
            )

        def add_to_cart(product_name):
            product = products[product_name]
            try:
                quantity = quantity_milli(
                    quantity_entry.get(),
                    product["unit"],
                )
            except (InvalidOperation, ValueError):
                messagebox.showerror(
                    "Invalid quantity",
                    (
                        "Enter a whole number of pieces."
                        if product["unit"] == "piece"
                        else "Enter a weight greater than zero with up to "
                        "3 decimal places."
                    ),
                    parent=self.root,
                )
                return

            current_quantity = self.cart.get(
                product_name,
                {"quantity": 0},
            )["quantity"]
            stock_milli = stock_quantity_milli(product["stock"])
            if current_quantity + quantity > stock_milli:
                available = stock_milli - current_quantity
                messagebox.showerror(
                    "Not enough stock",
                    f"Only {format_quantity(available, product['unit'])} "
                    f"of {product_name} available. "
                    "Enter a smaller quantity.",
                    parent=self.root,
                )
                quantity_entry.focus_set()
                quantity_entry.selection_range(0, tk.END)
                return False

            if product_name not in self.cart:
                self.cart[product_name] = {
                    "quantity": 0,
                    "price_cents": product["price_cents"],
                    "unit": product["unit"],
                }
            self.cart[product_name]["quantity"] += quantity
            quantity_entry.delete(0, tk.END)
            quantity_entry.insert(
                0,
                "1" if product["unit"] == "piece" else "1.000",
            )
            refresh_cart()
            return True

        def update_quantity_default(_event=None):
            selection = product_tree.selection()
            if not selection:
                return
            product = products[selection[0]]
            quantity_entry.delete(0, tk.END)
            quantity_entry.insert(
                0,
                "1" if product["unit"] == "piece" else "1.000",
            )

        def add_selected_product(event=None):
            selection = product_tree.selection()
            if not selection:
                messagebox.showinfo(
                    "Select a product",
                    "Select a product from the list.",
                    parent=self.root,
                )
                return
            add_to_cart(selection[0])

        def add_scanned_product(event=None):
            barcode = barcode_entry.get().strip()
            barcode_entry.delete(0, tk.END)
            if not barcode:
                return

            product = self.connection.execute(
                """
                SELECT p.name
                FROM products p
                JOIN categories c ON c.name = p.category AND c.is_active = 1
                WHERE p.barcode = ? AND p.is_active = 1
                """,
                (barcode,),
            ).fetchone()
            if product is None:
                messagebox.showerror(
                    "Barcode not found",
                    f"No active product is registered with barcode {barcode}.",
                    parent=self.root,
                )
                barcode_entry.focus_set()
                return

            product_tree.selection_set(product["name"])
            product_tree.focus(product["name"])
            product_unit = products[product["name"]]["unit"]
            quantity_entry.delete(0, tk.END)
            quantity_entry.insert(
                0,
                "1" if product_unit == "piece" else "1.000",
            )
            add_to_cart(product["name"])
            barcode_entry.focus_set()

        def remove_selected_quantity():
            selection = cart_tree.selection()
            if not selection:
                messagebox.showinfo(
                    "Select an item",
                    "Select an order item to remove.",
                    parent=self.root,
                )
                return
            product_name = selection[0]
            current_quantity = self.cart[product_name]["quantity"]
            quantity_value = simpledialog.askstring(
                "Remove quantity",
                f"How much {product_name} should be removed? "
                f"(up to {format_quantity(current_quantity, self.cart[product_name]['unit'])})",
                parent=self.root,
            )
            if quantity_value is None:
                return
            try:
                quantity = quantity_milli(
                    quantity_value,
                    self.cart[product_name]["unit"],
                )
            except (InvalidOperation, ValueError):
                messagebox.showerror(
                    "Invalid quantity",
                    "Enter a valid quantity using up to 3 decimal places.",
                    parent=self.root,
                )
                return
            if quantity > current_quantity:
                messagebox.showerror(
                    "Invalid quantity",
                    "You cannot remove more than the quantity in the order.",
                    parent=self.root,
                )
                return

            remaining = current_quantity - quantity
            if remaining:
                self.cart[product_name]["quantity"] = remaining
            else:
                del self.cart[product_name]
            refresh_cart()

        product_tree.bind("<Double-1>", add_selected_product)
        product_tree.bind("<<TreeviewSelect>>", update_quantity_default)
        quantity_entry.bind("<Return>", add_selected_product)
        barcode_entry.bind("<Return>", add_scanned_product)
        ttk.Button(
            quantity_row,
            text="Add selected",
            command=add_selected_product,
        ).pack(side="left")

        order_actions = ttk.Frame(cart_frame)
        order_actions.pack(fill="x")
        ttk.Button(
            order_actions,
            text="Remove quantity",
            command=remove_selected_quantity,
        ).pack(side="left")
        ttk.Button(
            order_actions,
            text="Clear order",
            command=self.clear_order,
        ).pack(side="left", padx=8)

        footer = ttk.Frame(self.content)
        footer.pack(fill="x", pady=(14, 0))
        ttk.Button(
            footer,
            text="Cancel",
            command=self.show_home,
        ).pack(side="left")
        ttk.Button(
            footer,
            text="Checkout",
            command=lambda: self.checkout(refresh_cart),
        ).pack(side="right")
        barcode_entry.focus_set()

    def clear_order(self):
        if not self.cart:
            return
        if messagebox.askyesno(
            "Clear order",
            "Remove all items from this order?",
            parent=self.root,
        ):
            self.cart.clear()
            self.show_sale()

    def checkout(self, refresh_cart):
        if not self.cart:
            messagebox.showinfo(
                "Empty order",
                "Add at least one product before checkout.",
                parent=self.root,
            )
            return

        subtotal_cents = sum(
            line_total_cents(item["price_cents"], item["quantity"])
            for item in self.cart.values()
        )
        discount_percent = 0
        if self.user["role"] == "admin":
            value = simpledialog.askinteger(
                "Discount",
                "Discount percentage (0-100):",
                minvalue=0,
                maxvalue=100,
                initialvalue=0,
                parent=self.root,
            )
            if value is None:
                return
            discount_percent = value

        discount_cents = round(subtotal_cents * discount_percent / 100)
        total_cents = subtotal_cents - discount_cents
        cash_paid_cents = 0
        card_payments = []
        card_paid_cents = 0

        while cash_paid_cents + card_paid_cents < total_cents:
            remaining_cents = total_cents - cash_paid_cents - card_paid_cents
            choice = messagebox.askyesnocancel(
                "Payment",
                f"Amount due: {money_text(remaining_cents)}\n\n"
                "Yes: pay by cash\n"
                "No: pay by Visa\n"
                "Cancel: cancel checkout",
                parent=self.root,
            )
            if choice is None:
                return

            if choice:
                amount = self.ask_money(
                    "Cash payment",
                    "Cash amount received:",
                )
                if amount is None:
                    return
                if amount <= 0:
                    messagebox.showerror(
                        "Invalid amount",
                        "Cash payment must be greater than zero.",
                        parent=self.root,
                    )
                    continue
                if not messagebox.askyesno(
                    "Confirm cash",
                    f"Confirm cash payment of {money_text(amount)}?",
                    parent=self.root,
                ):
                    continue
                cash_paid_cents += amount
                current_due = total_cents - (
                    cash_paid_cents - amount
                ) - card_paid_cents
                if amount > current_due:
                    messagebox.showinfo(
                        "Change",
                        f"Change due: {money_text(amount - current_due)}",
                        parent=self.root,
                    )
                continue

            amount = self.ask_money(
                "Visa payment",
                f"Visa amount (up to {money_text(remaining_cents)}):",
            )
            if amount is None:
                return
            if amount <= 0 or amount > remaining_cents:
                messagebox.showerror(
                    "Invalid Visa amount",
                    "Enter an amount greater than zero and no more than "
                    f"{money_text(remaining_cents)}.",
                    parent=self.root,
                )
                continue

            last4 = simpledialog.askstring(
                "Visa payment",
                "Last 4 digits of the card:",
                parent=self.root,
            )
            if last4 is None:
                return
            last4 = last4.strip()
            if len(last4) != 4 or not last4.isdigit():
                messagebox.showerror(
                    "Invalid card digits",
                    "Enter exactly 4 digits.",
                    parent=self.root,
                )
                continue

            if not messagebox.askyesno(
                "Confirm Visa payment",
                f"Confirm Visa payment of {money_text(amount)} "
                f"on card ending {last4}?",
                parent=self.root,
            ):
                continue
            if not messagebox.askyesno(
                "Visa approval",
                "Simulate Visa payment approval?\n"
                "(No real card charge is made.)",
                parent=self.root,
            ):
                messagebox.showerror(
                    "Payment declined",
                    "Visa payment was not approved.",
                    parent=self.root,
                )
                continue

            card_paid_cents += amount
            card_payments.append((amount, last4))

        paid_cents = cash_paid_cents + card_paid_cents
        change_cents = max(0, paid_cents - total_cents)
        payment_method = (
            "mixed"
            if cash_paid_cents and card_paid_cents
            else "visa"
            if card_paid_cents
            else "cash"
        )
        open_shift = self.connection.execute(
            "SELECT id FROM shifts WHERE user_id = ? AND closed_at IS NULL",
            (self.user["id"],),
        ).fetchone()
        shift_label = (
            f"Shift #{open_shift['id']}"
            if open_shift is not None
            else "No open shift (will be recorded as unassigned)"
        )

        confirmation = messagebox.askyesno(
            "Confirm sale",
            f"Total: {money_text(total_cents)}\n"
            f"Payment: {payment_method}\n"
            f"Shift: {shift_label}\n"
            f"Change: {money_text(change_cents)}\n\n"
            "Complete this sale?",
            parent=self.root,
        )
        if not confirmation:
            return

        try:
            sale_id = self.save_sale(
                subtotal_cents,
                discount_cents,
                total_cents,
                paid_cents,
                change_cents,
                payment_method,
                cash_paid_cents,
                card_paid_cents,
                card_payments,
            )
        except core.StockChangedError:
            messagebox.showerror(
                "Stock changed",
                "Inventory changed before checkout. No sale was saved. "
                "Please review the order.",
                parent=self.root,
            )
            self.show_sale()
            return
        except sqlite3.Error as error:
            messagebox.showerror(
                "Could not save sale",
                f"The sale was not saved:\n{error}",
                parent=self.root,
            )
            return

        self.cart.clear()
        self.show_receipt(sale_id)

    def ask_money(self, title, prompt):
        while True:
            value = simpledialog.askstring(
                title,
                prompt,
                parent=self.root,
            )
            if value is None:
                return None
            try:
                amount = Decimal(value.strip())
                if not amount.is_finite() or amount < 0:
                    raise InvalidOperation
                return int(
                    (amount * 100).quantize(
                        Decimal("1"),
                        rounding=ROUND_HALF_UP,
                    )
                )
            except (InvalidOperation, ValueError):
                messagebox.showerror(
                    "Invalid amount",
                    "Enter a valid amount, for example 12.50.",
                    parent=self.root,
                )

    def save_sale(
        self,
        subtotal_cents,
        discount_cents,
        total_cents,
        paid_cents,
        change_cents,
        payment_method,
        cash_paid_cents,
        card_paid_cents,
        card_payments,
    ):
        with self.connection:
            shift = self.connection.execute(
                """
                SELECT id FROM shifts
                WHERE user_id = ? AND closed_at IS NULL
                """,
                (self.user["id"],),
            ).fetchone()
            shift_id = shift["id"] if shift is not None else None
            cursor = self.connection.execute(
                """
                INSERT INTO sales (
                    user_id, subtotal_cents, discount_cents, total_cents,
                    paid_cents, change_cents, payment_method,
                    cash_paid_cents, card_paid_cents, shift_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.user["id"],
                    subtotal_cents,
                    discount_cents,
                    total_cents,
                    paid_cents,
                    change_cents,
                    payment_method,
                    cash_paid_cents,
                    card_paid_cents,
                    shift_id,
                ),
            )
            sale_id = cursor.lastrowid
            self.connection.execute(
                "UPDATE sales SET receipt_code = ? WHERE id = ?",
                (f"INV{sale_id:010d}", sale_id),
            )

            if cash_paid_cents:
                self.connection.execute(
                    """
                    INSERT INTO sale_payments (sale_id, method, amount_cents)
                    VALUES (?, 'cash', ?)
                    """,
                    (sale_id, cash_paid_cents),
                )
            for amount, last4 in card_payments:
                self.connection.execute(
                    """
                    INSERT INTO sale_payments (
                        sale_id, method, amount_cents, card_last4
                    )
                    VALUES (?, 'visa', ?, ?)
                    """,
                    (sale_id, amount, last4),
                )

            net_totals = allocate_net_amounts(
                [
                    line_total_cents(item["price_cents"], item["quantity"])
                    for item in self.cart.values()
                ],
                total_cents,
            )
            for (product_name, item), net_total in zip(
                self.cart.items(),
                net_totals,
            ):
                quantity = item["quantity"]
                update = self.connection.execute(
                    """
                    UPDATE products
                    SET stock = ROUND(stock - ?, 3)
                    WHERE name = ? AND stock >= ?
                    """,
                    (
                        quantity / 1000,
                        product_name,
                        quantity / 1000,
                    ),
                )
                if update.rowcount != 1:
                    raise core.StockChangedError

                line_total = line_total_cents(item["price_cents"], quantity)
                product = self.connection.execute(
                    """
                    SELECT unit, product_key FROM products WHERE name = ?
                    """,
                    (product_name,),
                ).fetchone()
                self.connection.execute(
                    """
                    INSERT INTO sale_items (
                        sale_id, product_name, quantity,
                        unit_price_cents, total_cents, quantity_milli,
                        unit, product_key, net_total_cents
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sale_id,
                        product_name,
                        quantity / 1000,
                        item["price_cents"],
                        line_total,
                        quantity,
                        item["unit"],
                        product["product_key"],
                        net_total,
                    ),
                )
        return sale_id

    def show_receipt(self, sale_id):
        receipt = self.connection.execute(
            """
            SELECT receipt_code, shift_id, subtotal_cents, discount_cents,
                   total_cents, paid_cents, change_cents, payment_method,
                   created_at
            FROM sales
            WHERE id = ?
            """,
            (sale_id,),
        ).fetchone()
        items = self.connection.execute(
            """
            SELECT product_name, quantity_milli, unit, unit_price_cents,
                   total_cents
            FROM sale_items
            WHERE sale_id = ?
            ORDER BY id
            """,
            (sale_id,),
        ).fetchall()
        payments = self.connection.execute(
            """
            SELECT method, amount_cents, card_last4
            FROM sale_payments
            WHERE sale_id = ?
            ORDER BY id
            """,
            (sale_id,),
        ).fetchall()

        self.clear_content()
        self.add_page_header(f"Receipt #{sale_id}")
        receipt_frame = ttk.Frame(self.content)
        receipt_frame.pack(fill="both", expand=True)
        text = tk.Text(
            receipt_frame,
            wrap="none",
            font=("Consolas", self.font_size),
            background=self.colors["field"],
            foreground=self.colors["text"],
            insertbackground=self.colors["text"],
            selectbackground=self.colors["selection"],
            selectforeground="#FFFFFF",
            relief="flat",
            padx=8,
            pady=8,
        )
        text.pack(fill="both", expand=True)

        lines = [
            f"             {self.store_name}",
            "=" * 40,
            f"Invoice: {receipt['receipt_code']}",
            f"Date: {receipt['created_at']}",
            (
                f"Shift: #{receipt['shift_id']}"
                if receipt["shift_id"] is not None
                else "Shift: Unassigned"
            ),
            "-" * 40,
        ]
        for item in items:
            lines.append(
                f"{item['product_name']} "
                f"{format_quantity(item['quantity_milli'], item['unit'])} @ "
                f"{money_text(item['unit_price_cents'])} = "
                f"{money_text(item['total_cents'])}"
            )
        lines.extend(
            [
                "-" * 40,
                f"Subtotal: {money_text(receipt['subtotal_cents'])}",
                f"Discount: {money_text(receipt['discount_cents'])}",
                f"Total: {money_text(receipt['total_cents'])}",
                "Payments:",
            ]
        )
        for payment in payments:
            if payment["method"] == "visa":
                lines.append(
                    f"  Visa ****{payment['card_last4']}: "
                    f"{money_text(payment['amount_cents'])}"
                )
            else:
                lines.append(
                    f"  Cash: {money_text(payment['amount_cents'])}"
                )
        lines.extend(
            [
                f"Paid: {money_text(receipt['paid_cents'])}",
                f"Change: {money_text(receipt['change_cents'])}",
                f"Method: {receipt['payment_method']}",
                "=" * 40,
            ]
        )
        text.insert("1.0", "\n".join(lines))
        text.configure(state="disabled")
        actions = ttk.Frame(self.content)
        actions.pack(fill="x", pady=12)
        ttk.Button(
            actions,
            text="Print receipt",
            command=lambda: self.print_receipt(sale_id),
        ).pack(side="left")
        ttk.Button(
            actions,
            text="Back to home",
            command=self.show_home,
        ).pack(side="right")

    def print_receipt(self, sale_id):
        receipt = self.connection.execute(
            """
            SELECT receipt_code, shift_id, subtotal_cents, discount_cents,
                   total_cents, paid_cents, change_cents, payment_method,
                   created_at
            FROM sales
            WHERE id = ?
            """,
            (sale_id,),
        ).fetchone()
        if receipt is None:
            messagebox.showerror(
                "Receipt not found",
                f"Sale #{sale_id} could not be found.",
                parent=self.root,
            )
            return

        items = self.connection.execute(
            """
            SELECT product_name, quantity_milli, unit, unit_price_cents,
                   total_cents
            FROM sale_items
            WHERE sale_id = ?
            ORDER BY id
            """,
            (sale_id,),
        ).fetchall()
        payments = self.connection.execute(
            """
            SELECT method, amount_cents, card_last4
            FROM sale_payments
            WHERE sale_id = ?
            ORDER BY id
            """,
            (sale_id,),
        ).fetchall()

        item_rows = "".join(
            "<tr>"
            f"<td>{html.escape(item['product_name'])}"
            f" × {format_quantity(item['quantity_milli'], item['unit'])}</td>"
            f"<td>{money_text(item['total_cents'])}</td>"
            "</tr>"
            for item in items
        )
        payment_rows = "".join(
            "<li>"
            + (
                "Visa ****" + html.escape(payment["card_last4"] or "")
                if payment["method"] == "visa"
                else "Cash"
            )
            + f": {money_text(payment['amount_cents'])}</li>"
            for payment in payments
        )
        try:
            barcode_path = self.write_barcode(
                receipt["receipt_code"],
                f"invoice-{sale_id}",
            )
        except (OSError, barcode.errors.BarcodeError) as error:
            messagebox.showerror(
                "Could not create receipt barcode",
                f"The receipt was not opened for printing:\n{error}",
                parent=self.root,
            )
            return
        shift_text = (
            f"#{receipt['shift_id']}"
            if receipt["shift_id"] is not None
            else "Unassigned"
        )
        receipt_html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{html.escape(self.store_name)} - Receipt #{sale_id}</title>
<style>
@page {{ size: 80mm auto; margin: 4mm; }}
body {{ font: 14px "Segoe UI", Arial, sans-serif; width: 72mm; margin: 0 auto; }}
h1 {{ text-align: center; font-size: 20px; }}
table {{ width: 100%; border-collapse: collapse; }}
td {{ padding: 5px 0; border-bottom: 1px dashed #888; }}
td:last-child {{ text-align: right; white-space: nowrap; }}
.total {{ font-weight: bold; font-size: 18px; }}
</style>
</head>
<body>
<h1>{html.escape(self.store_name)}</h1>
<p>Invoice: {html.escape(receipt['receipt_code'])}<br>
Shift: {shift_text}<br>
Date: {html.escape(receipt['created_at'])}</p>
<p style="text-align:center"><img alt="Invoice barcode" src="{barcode_path.as_uri()}" width="260"></p>
<table>{item_rows}</table>
<p>Subtotal: {money_text(receipt['subtotal_cents'])}<br>
Discount: {money_text(receipt['discount_cents'])}</p>
<p class="total">Total: {money_text(receipt['total_cents'])}</p>
<p>Payments:<ul>{payment_rows}</ul></p>
<p>Paid: {money_text(receipt['paid_cents'])}<br>
Change: {money_text(receipt['change_cents'])}<br>
Method: {html.escape(receipt['payment_method'])}</p>
<script>
window.addEventListener("load", () => setTimeout(() => window.print(), 300));
</script>
</body>
</html>
"""
        receipts_directory = core.DATABASE_FILE.parent / "receipts"
        receipts_directory.mkdir(parents=True, exist_ok=True)
        receipt_path = receipts_directory / f"receipt-{sale_id}.html"
        try:
            receipt_path.write_text(receipt_html, encoding="utf-8")
            if not webbrowser.open(receipt_path.as_uri(), new=2):
                raise OSError("Windows could not open the receipt in a browser.")
        except OSError as error:
            messagebox.showerror(
                "Could not print receipt",
                f"Could not open the receipt for printing:\n{error}",
                parent=self.root,
            )

    def write_barcode(self, value, filename):
        barcode_directory = core.DATABASE_FILE.parent / "receipts" / "barcodes"
        barcode_directory.mkdir(parents=True, exist_ok=True)
        code = barcode.get("code128", value, writer=SVGWriter())
        saved_path = code.save(
            str(barcode_directory / filename),
            options={"write_text": True},
        )
        return Path(saved_path)

    def print_return_receipt(self, return_id):
        receipt = self.connection.execute(
            """
            SELECT sr.return_code, sr.refund_cents, sr.created_at,
                   sr.shift_id,
                   s.receipt_code
            FROM sale_returns sr
            JOIN sales s ON s.id = sr.sale_id
            WHERE sr.id = ?
            """,
            (return_id,),
        ).fetchone()
        if receipt is None:
            messagebox.showerror(
                "Return receipt not found",
                f"Return #{return_id} could not be found.",
                parent=self.root,
            )
            return
        items = self.connection.execute(
            """
            SELECT si.product_name, si.unit, sri.quantity_milli,
                   sri.refund_cents
            FROM sale_return_items sri
            JOIN sale_items si ON si.id = sri.sale_item_id
            WHERE sri.return_id = ?
            ORDER BY sri.id
            """,
            (return_id,),
        ).fetchall()
        try:
            barcode_path = self.write_barcode(
                receipt["return_code"],
                f"return-{return_id}",
            )
        except (OSError, barcode.errors.BarcodeError) as error:
            messagebox.showerror(
                "Could not create return barcode",
                f"The return was saved, but its barcode could not be created:\n{error}",
                parent=self.root,
            )
            return
        item_rows = "".join(
            "<tr>"
            f"<td>{html.escape(item['product_name'])} × "
            f"{format_quantity(item['quantity_milli'], item['unit'])}</td>"
            f"<td>{money_text(item['refund_cents'])}</td>"
            "</tr>"
            for item in items
        )
        shift_text = (
            f"#{receipt['shift_id']}"
            if receipt["shift_id"] is not None
            else "Unassigned"
        )
        receipt_html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{html.escape(self.store_name)} - Return {html.escape(receipt['return_code'])}</title>
<style>
@page {{ size: 80mm auto; margin: 4mm; }}
body {{ font: 14px "Segoe UI", Arial, sans-serif; width: 72mm; margin: 0 auto; }}
h1 {{ text-align: center; font-size: 20px; }}
table {{ width: 100%; border-collapse: collapse; }}
td {{ padding: 5px 0; border-bottom: 1px dashed #888; }}
td:last-child {{ text-align: right; white-space: nowrap; }}
</style>
</head>
<body>
<h1>{html.escape(self.store_name)}</h1>
<p>Return: {html.escape(receipt['return_code'])}<br>
Original invoice: {html.escape(receipt['receipt_code'])}<br>
Shift: {shift_text}<br>
Date: {html.escape(receipt['created_at'])}</p>
<p style="text-align:center"><img alt="Return barcode" src="{barcode_path.as_uri()}" width="260"></p>
<table>{item_rows}</table>
<p><strong>Cash refund: {money_text(receipt['refund_cents'])}</strong></p>
<script>
window.addEventListener("load", () => setTimeout(() => window.print(), 300));
</script>
</body>
</html>
"""
        receipts_directory = core.DATABASE_FILE.parent / "receipts"
        receipts_directory.mkdir(parents=True, exist_ok=True)
        receipt_path = receipts_directory / f"return-{return_id}.html"
        try:
            receipt_path.write_text(receipt_html, encoding="utf-8")
            if not webbrowser.open(receipt_path.as_uri(), new=2):
                raise OSError("Windows could not open the return receipt.")
        except OSError as error:
            messagebox.showerror(
                "Could not print return receipt",
                f"The return was saved, but could not be opened for printing:\n{error}",
                parent=self.root,
            )


def main():
    configure_storage()
    root = tk.Tk()
    app = StoreApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
