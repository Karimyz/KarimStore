# KarimStore — Cashier & Inventory Management System

KarimStore is a Windows desktop Point of Sale (POS) and inventory management application built with Python, Tkinter, and SQLite. It supports cashier operations, product and stock management, payment recording, returns, user roles, and shift closing summaries.

## The problem it solves

Small shops usually track sales and stock on paper or in spreadsheets. Stock counts drift away from what is actually on the shelf, returns are hard to trace, and the cashier's shift total is hard to prove at closing time.

KarimStore keeps products, stock, sales, returns and shift totals in one local SQLite database on the shop's own Windows PC. The cashier records a sale once, and the stock quantity and revenue figures update from that record. It runs offline, with no server and no monthly subscription.

## Technology stack

- **Python** — application logic
- **Tkinter** — desktop graphical user interface
- **SQLite** — local persistent database
- **python-barcode** — barcode generation
- **PyInstaller** — packaging the application as a Windows executable

## Features

### Sales and payments

- Process sales through a graphical cashier interface.
- Record **Cash**, **Visa**, and **split Cash + Visa** payments.
- Remove an item from the current invoice when needed.
- Look up products using product codes or barcodes.

### Returns

- Process full or partial returns against a sale.
- Returned quantities are added back to saleable stock.
- **All refunds are paid in cash**, regardless of the payment method used for the original sale.

### Products and inventory

- Add and edit product records and selling prices.
- Manage product codes and barcodes.
- Automatically reduce stock after a completed sale.
- View current stock quantities and low-stock information.
- Disable a product from sale, hide it from the product list, and restore its visibility/availability.
- Set a product's stock quantity to zero while retaining its record.

### Users and shifts

- Admin and cashier account roles.
- Admin-level user management.
- Start and close cashier shifts.
- After a shift is closed, the dashboard shows the sales total for that shift and the shift's start and end times.

### Revenue reporting

- View total sales/revenue figures and return records.
- Review the shift closing summary.
- The current application reports **total revenue**, not net profit. Product purchase cost / Cost of Goods Sold (COGS) is not currently recorded or used to calculate profit.

## Run from source on Windows

1. Install Python 3.13 or a compatible Python version and ensure Python is available in the terminal.
2. Open Command Prompt in the project folder.
3. Install the required packages:

 \`\`\`bash
 py -m pip install -r requirements.txt
 \`\`\`

4. Start the graphical application:

 \`\`\`bash
 py store_gui.py
 \`\`\`

Tkinter is included with most standard Windows Python installations. If your Python installation does not include Tkinter, install a Python distribution that includes the Tcl/Tk components.

## Build a Windows executable

Run \`build_app.bat\` from the project folder. The script installs the listed requirements and builds \`dist/KarimStore.exe\` using PyInstaller.

## Local database and privacy

The application stores its SQLite database locally under the current Windows user's \`%LOCALAPPDATA%\KarimStore\` folder. The database is created/managed by the application. **Do not commit your live \`store.db\`, customer information, sales history, or other business records to a public GitHub repository.** The repository \`.gitignore\` excludes local database and generated files.

## Current scope and possible future work

- Purchase cost / COGS and profit calculations are not part of the current version.
- Data export (for example, CSV for Excel or Power BI) can be added in a future update.
- Automated tests for the POS sales, inventory, returns, and shift workflows would be a useful future improvement.

## Project files

- \`store_gui.py\` — Tkinter graphical application
- \`python.py\` — shared application logic and SQLite data functions used by the GUI
- \`requirements.txt\` — Python package requirements
- \`build_app.bat\` — Windows executable build script
- \`KarimStore.spec\` — PyInstaller build configuration

---

**Project:** KarimStore 
**Type:** Personal project 
**Developer:** Karim Yasser
