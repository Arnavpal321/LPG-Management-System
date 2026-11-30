from flask import (
    Flask, render_template, render_template_string, request, redirect,
    session, send_from_directory, jsonify, send_file
)
import random
import math
import re
import mysql.connector
import os
from io import BytesIO
from datetime import datetime
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash

# PDF receipt support
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle


# ============================================================
# SAFE AUTOMATIC MYSQL MIGRATION
# ============================================================
# This migration is intentionally non-destructive:
# - NEVER drops tables
# - NEVER truncates tables
# - NEVER deletes existing records
# - Adds only missing columns/indexes
# - Safe to run repeatedly
# ============================================================

def _mysql_table_exists(cursor, table_name):
    cursor.execute("""
        SELECT COUNT(*)
        FROM INFORMATION_SCHEMA.TABLES
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = %s
    """, (table_name,))
    return cursor.fetchone()[0] > 0


def _mysql_column_exists(cursor, table_name, column_name):
    cursor.execute("""
        SELECT COUNT(*)
        FROM INFORMATION_SCHEMA.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = %s
          AND COLUMN_NAME = %s
    """, (table_name, column_name))
    return cursor.fetchone()[0] > 0


def _mysql_index_exists(cursor, table_name, index_name):
    cursor.execute("""
        SELECT COUNT(*)
        FROM INFORMATION_SCHEMA.STATISTICS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = %s
          AND INDEX_NAME = %s
    """, (table_name, index_name))
    return cursor.fetchone()[0] > 0


def _safe_add_column(cursor, table_name, column_name, definition):
    if not _mysql_table_exists(cursor, table_name):
        print(f"[DB] Table not found, skipping column: {table_name}.{column_name}")
        return False

    if _mysql_column_exists(cursor, table_name, column_name):
        print(f"[DB] Column already exists: {table_name}.{column_name}")
        return False

    sql = f"ALTER TABLE `{table_name}` ADD COLUMN `{column_name}` {definition}"
    cursor.execute(sql)
    print(f"[DB] Added missing column: {table_name}.{column_name}")
    return True


def _safe_add_index(cursor, table_name, index_name, columns):
    if not _mysql_table_exists(cursor, table_name):
        return False

    if _mysql_index_exists(cursor, table_name, index_name):
        print(f"[DB] Index already exists: {table_name}.{index_name}")
        return False

    column_sql = ", ".join(f"`{c}`" for c in columns)
    sql = f"ALTER TABLE `{table_name}` ADD INDEX `{index_name}` ({column_sql})"
    cursor.execute(sql)
    print(f"[DB] Added missing index: {table_name}.{index_name}")
    return True


def run_safe_mysql_migration():
    """
    Run after the application's MySQL connection configuration is ready.

    This function deliberately does not assume that a table exists.
    Existing tables and records are preserved.
    """
    conn = None
    cursor = None

    try:
        # Try the project's existing Database class first.
       # if "Database" in globals():
        #    db = Database()
         #   if hasattr(db, "get_connection"):
          #      conn = db.get_connection()
           # elif hasattr(db, "connection"):
            #    conn = db.connection
            #elif hasattr(db, "conn"):
             #   conn = db.conn

        # If the project exposes a helper named get_db_connection(), use it.
        #if conn is None and "get_db_connection" in globals():
         #   conn = get_db_connection()

        if conn is None:
            print("[DB] Automatic migration skipped: existing MySQL connection helper could not be detected.")
            return False

        cursor = conn.cursor()

        # Existing users table: preserve existing registration data.
        _safe_add_column(
            cursor, "users", "customer_type",
            "VARCHAR(30) NULL"
        )

        # Existing connection applications table:
        # store Domestic/Commercial independently from process.
        _safe_add_column(
            cursor, "connection_applications", "customer_type",
            "VARCHAR(30) NULL"
        )

        # Useful connection/application fields if absent.
        _safe_add_column(
            cursor, "connection_applications", "connection_number",
            "VARCHAR(100) NULL"
        )

        _safe_add_column(
            cursor, "connection_applications", "approved_at",
            "DATETIME NULL"
        )

        # Existing connection documents table compatibility.
        # These are only added if that table already exists.
        _safe_add_column(
            cursor, "connection_documents", "document_type",
            "VARCHAR(100) NULL"
        )

        # Non-destructive indexes for common lookups.
        _safe_add_index(
            cursor, "connection_applications",
            "idx_connection_user_brand",
            ["user_id", "gas_brand"]
        )

        _safe_add_index(
            cursor, "connection_applications",
            "idx_connection_status",
            ["status"]
        )

        conn.commit()
        print("[DB] Safe automatic MySQL migration completed successfully.")
        return True

    except Exception as exc:
        try:
            if conn:
                conn.rollback()
        except Exception:
            pass

        print("[DB] Automatic migration failed safely.")
        print(f"[DB] Reason: {exc}")
        print("[DB] Existing records were not intentionally deleted or reset.")
        return False

    finally:
        try:
            if cursor:
                cursor.close()
        except Exception:
            pass



# =========================================================
# FLASK APP
# =========================================================

app = Flask(__name__)
app.secret_key = "lpg-management-secret-key"


# =========================================================
# UPLOAD SETTINGS
# =========================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

UPLOAD_FOLDER = os.path.join(
    BASE_DIR,
    "static",
    "uploads"
)

os.makedirs(UPLOAD_FOLDER, exist_ok=True)

app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 15 * 1024 * 1024

ALLOWED_EXTENSIONS = {
    "pdf",
    "jpg",
    "jpeg",
    "png"
}


def allowed_file(filename):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower()
        in ALLOWED_EXTENSIONS
    )


# =========================================================
# DATABASE
# =========================================================

db = mysql.connector.connect(
    host="localhost",
    user="root",
    password="0733",
    database="lpg_management"
)

cursor = db.cursor(buffered=True)


# =========================================================
# DATABASE HELPERS
# =========================================================

def ensure_column(table_name, column_name, column_definition):

    cursor.execute("""
        SELECT COUNT(*)
        FROM INFORMATION_SCHEMA.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
        AND TABLE_NAME = %s
        AND COLUMN_NAME = %s
    """, (
        table_name,
        column_name
    ))

    exists = cursor.fetchone()[0]

    if not exists:

        cursor.execute(
            f"ALTER TABLE `{table_name}` "
            f"ADD COLUMN `{column_name}` {column_definition}"
        )


# =========================================================
# DATABASE TABLE SETUP
# =========================================================

def create_tables():

    try:

        # -------------------------------------------------
        # USERS
        # -------------------------------------------------

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INT AUTO_INCREMENT PRIMARY KEY,
                name VARCHAR(100) NOT NULL,
                mobile VARCHAR(20) NOT NULL UNIQUE,
                email VARCHAR(150) UNIQUE,
                username VARCHAR(100) NOT NULL UNIQUE,
                dob DATE,
                address TEXT,
                lpg_brand VARCHAR(50),
                customer_type VARCHAR(20),
                id_type VARCHAR(50),
                id_number VARCHAR(100),
                password VARCHAR(255) NOT NULL,
                role VARCHAR(20) DEFAULT 'user'
            )
        """)

        # Keep existing databases compatible without rebuilding tables.
        ensure_column("users", "dob", "DATE")
        ensure_column("users", "lpg_brand", "VARCHAR(50)")
        ensure_column("users", "customer_type", "VARCHAR(20)")
        ensure_column("users", "id_type", "VARCHAR(50)")
        ensure_column("users", "id_number", "VARCHAR(100)")

        # -------------------------------------------------
        # BOOKINGS
        # -------------------------------------------------

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS bookings (
                id INT AUTO_INCREMENT PRIMARY KEY,
                booking_id VARCHAR(20) NOT NULL UNIQUE,
                username VARCHAR(100) NOT NULL,
                brand VARCHAR(50) NOT NULL,
                agency VARCHAR(150) NOT NULL,
                address TEXT,
                delivery_date VARCHAR(50),
                delivery_time VARCHAR(50),
                payment VARCHAR(50),
                status VARCHAR(50) DEFAULT 'Confirmed',
                connection_type VARCHAR(20),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # -------------------------------------------------
        # AGENCIES
        # -------------------------------------------------

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS agencies (
                id INT AUTO_INCREMENT PRIMARY KEY,
                name VARCHAR(150) NOT NULL UNIQUE,
                brand VARCHAR(50) NOT NULL,
                stock INT NOT NULL DEFAULT 0,
                distance VARCHAR(50),
                address TEXT,
                latitude DECIMAL(10,7),
                longitude DECIMAL(10,7)
            )
        """)

        ensure_column(
            "agencies",
            "latitude",
            "DECIMAL(10,7)"
        )

        ensure_column(
            "agencies",
            "longitude",
            "DECIMAL(10,7)"
        )

        # -------------------------------------------------
        # CONNECTION APPLICATIONS
        # -------------------------------------------------

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS connection_applications (
                id INT AUTO_INCREMENT PRIMARY KEY,
                application_id VARCHAR(20) NOT NULL UNIQUE,
                username VARCHAR(100) NOT NULL,
                name VARCHAR(100) NOT NULL,
                mobile VARCHAR(20) NOT NULL,
                email VARCHAR(150),
                gas_brand VARCHAR(50) NOT NULL,
                process VARCHAR(30) NOT NULL,
                customer_type VARCHAR(20),
                address TEXT NOT NULL,
                id_type VARCHAR(50) NOT NULL,
                id_number VARCHAR(100) NOT NULL,
                status VARCHAR(50) DEFAULT 'Under Review',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        ensure_column(
            "connection_applications",
            "customer_type",
            "VARCHAR(20)"
        )

        ensure_column(
            "bookings",
            "connection_type",
            "VARCHAR(20)"
        )

        # -------------------------------------------------
        # CONNECTION DOCUMENTS
        # -------------------------------------------------

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS connection_documents (
                id INT AUTO_INCREMENT PRIMARY KEY,
                application_id VARCHAR(20) NOT NULL,
                doc_type VARCHAR(50) NOT NULL,
                original_name VARCHAR(255) NOT NULL,
                saved_name VARCHAR(255) NOT NULL,
                uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (application_id)
                REFERENCES connection_applications(application_id)
                ON DELETE CASCADE
            )
        """)

        # -------------------------------------------------
        # DEFAULT AGENCIES
        # -------------------------------------------------

        default_agencies = [
            (
                "HP Gas Agency - Lucknow",
                "HP Gas",
                12,
                "1.2 km",
                "Main Road, Lucknow",
                26.8467000,
                80.9462000
            ),
            (
                "City LPG Agency",
                "Indane",
                0,
                "2.5 km",
                "Station Road, Lucknow",
                26.8500000,
                80.9500000
            ),
            (
                "Green Gas Agency",
                "Bharatgas",
                7,
                "3.1 km",
                "Market Road, Lucknow",
                26.8400000,
                80.9400000
            )
        ]

        for agency in default_agencies:

            cursor.execute("""
                INSERT IGNORE INTO agencies
                (
                    name,
                    brand,
                    stock,
                    distance,
                    address,
                    latitude,
                    longitude
                )
                VALUES
                (%s,%s,%s,%s,%s,%s,%s)
            """, agency)

        db.commit()

        print("Database tables checked successfully.")

    except mysql.connector.Error as e:

        db.rollback()

        print(
            "Database table setup error:",
            e
        )


create_tables()


# =========================================================
# DEFAULT ADMIN + AGENCY LOGIN SETUP (NON-DESTRUCTIVE)
# =========================================================
# Admin: admin / Admin@123
# Agency: generated username / Agency@123
def setup_default_login_accounts():
    """Create/reset known login credentials without deleting application data."""
    try:
        ensure_column("agencies", "username", "VARCHAR(100) NULL")
        ensure_column("agencies", "password", "VARCHAR(255) NULL")

        # Ensure the requested admin credentials work on every startup.
        cursor.execute("SELECT id FROM users WHERE username=%s LIMIT 1", ("admin",))
        admin_row = cursor.fetchone()
        admin_hash = generate_password_hash("Admin@123")

        if admin_row:
            cursor.execute(
                "UPDATE users SET password=%s, role='admin' WHERE id=%s",
                (admin_hash, admin_row[0])
            )
        else:
            # The mobile field is required/unique in the original schema.
            admin_mobile = "ADMIN-001"
            cursor.execute("SELECT id FROM users WHERE mobile=%s LIMIT 1", (admin_mobile,))
            if cursor.fetchone():
                admin_mobile = "ADMIN-" + str(int(datetime.now().timestamp()))[-10:]
            cursor.execute("""
                INSERT INTO users
                    (name, mobile, email, username, password, role)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (
                "Administrator", admin_mobile, None, "admin", admin_hash, "admin"
            ))

        # Give every existing agency a predictable login. Agency records and
        # their stock/address data are retained; only login fields are updated.
        cursor.execute("SELECT id, name FROM agencies ORDER BY id")
        agencies = cursor.fetchall()
        for agency_id, agency_name in agencies:
            agency_username = f"agency_{agency_id}"
            cursor.execute("""
                UPDATE agencies
                SET username=%s, password=%s
                WHERE id=%s
            """, (
                agency_username,
                generate_password_hash("Agency@123"),
                agency_id
            ))
            print(
                f"[AUTH] Agency login: {agency_name} | "
                f"username: {agency_username} | password: Agency@123"
            )

        db.commit()
        print("[AUTH] Admin login: username=admin | password=Admin@123")
    except Exception as exc:
        db.rollback()
        print("[AUTH] Login account setup failed:", exc)


setup_default_login_accounts()


# =========================================================
# AGENCY FUNCTIONS
# =========================================================

def get_agencies():

    cursor.execute("""
        SELECT id,
               name,
               brand,
               stock,
               distance,
               address,
               latitude,
               longitude
        FROM agencies
        ORDER BY id
    """)

    rows = cursor.fetchall()

    agencies = []

    for row in rows:

        agencies.append({
            "id": row[0],
            "name": row[1],
            "brand": row[2],
            "stock": row[3],
            "distance": row[4],
            "address": row[5],
            "latitude": float(row[6])
            if row[6] is not None else None,
            "longitude": float(row[7])
            if row[7] is not None else None
        })

    return agencies


def get_agency(agency_name):

    cursor.execute("""
        SELECT id,
               name,
               brand,
               stock,
               distance,
               address,
               latitude,
               longitude
        FROM agencies
        WHERE name=%s
    """, (
        agency_name,
    ))

    row = cursor.fetchone()

    if not row:
        return None

    return {
        "id": row[0],
        "name": row[1],
        "brand": row[2],
        "stock": row[3],
        "distance": row[4],
        "address": row[5],
        "latitude": float(row[6])
        if row[6] is not None else None,
        "longitude": float(row[7])
        if row[7] is not None else None
    }


# =========================================================
# DISTANCE CALCULATION
# =========================================================

def calculate_distance_km(
    lat1,
    lon1,
    lat2,
    lon2
):

    radius = 6371.0

    lat1 = math.radians(lat1)
    lon1 = math.radians(lon1)

    lat2 = math.radians(lat2)
    lon2 = math.radians(lon2)

    dlat = lat2 - lat1
    dlon = lon2 - lon1

    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1)
        * math.cos(lat2)
        * math.sin(dlon / 2) ** 2
    )

    c = 2 * math.atan2(
        math.sqrt(a),
        math.sqrt(1 - a)
    )

    return radius * c


def get_nearby_agencies(
    user_lat,
    user_lon,
    brand=None,
    max_distance_km=25
):

    agencies = get_agencies()

    nearby = []

    for agency in agencies:

        agency_lat = agency.get("latitude")
        agency_lon = agency.get("longitude")

        if agency_lat is None or agency_lon is None:
            continue

        if brand and agency["brand"] != brand:
            continue

        distance = calculate_distance_km(
            user_lat,
            user_lon,
            agency_lat,
            agency_lon
        )

        if distance <= max_distance_km:

            agency["calculated_distance_km"] = round(
                distance,
                2
            )

            agency["distance"] = (
                f"{distance:.2f} km"
            )

            nearby.append(agency)

    nearby.sort(
        key=lambda item:
        item["calculated_distance_km"]
    )

    return nearby


# =========================================================
# HOME
# =========================================================

@app.route("/")
def home():

    return render_template(
        "index.html"
    )


# =========================================================
# LOGIN
# =========================================================

@app.route(
    "/login",
    methods=["GET", "POST"]
)
def login():

    message = None

    if request.method == "POST":

        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()

        cursor.execute("""
            SELECT id,
                   name,
                   mobile,
                   email,
                   username,
                   password,
                   address,
                   role,
                   dob,
                   lpg_brand,
                   customer_type,
                   id_type,
                   id_number
            FROM users
            WHERE username=%s
        """, (username,))

        user = cursor.fetchone()

        # Agency accounts are authenticated against the agencies table.
        if not user:
            cursor.execute("""
                SELECT id, name, brand, username, password
                FROM agencies
                WHERE username=%s
            """, (username,))
            agency_user = cursor.fetchone()

            if agency_user:
                agency_password_valid = False
                try:
                    agency_password_valid = check_password_hash(
                        agency_user[4] or "", password
                    )
                except (ValueError, TypeError):
                    agency_password_valid = False

                if not agency_password_valid and agency_user[4] == password:
                    agency_password_valid = True
                    cursor.execute("""
                        UPDATE agencies SET password=%s WHERE id=%s
                    """, (generate_password_hash(password), agency_user[0]))
                    db.commit()

                if agency_password_valid:
                    session.clear()
                    session["user_id"] = agency_user[0]
                    session["name"] = agency_user[1]
                    session["username"] = agency_user[3]
                    session["role"] = "agency"
                    session["agency_id"] = agency_user[0]
                    session["agency_name"] = agency_user[1]
                    return redirect("/agency-dashboard")

            return render_template(
                "login.html",
                error="Invalid username or password"
            )

        stored_password = user[5] or ""
        password_valid = False

        try:
            password_valid = check_password_hash(
                stored_password,
                password
            )
        except (ValueError, TypeError):
            password_valid = False

        # Backward compatibility for accounts created before hashing.
        if not password_valid and stored_password == password:
            password_valid = True
            cursor.execute("""
                UPDATE users
                SET password=%s
                WHERE id=%s
            """, (
                generate_password_hash(password),
                user[0]
            ))
            db.commit()

        if not password_valid:
            return render_template(
                "login.html",
                error="Invalid username or password"
            )

        session["user_id"] = user[0]
        session["name"] = user[1]
        session["mobile"] = user[2]
        session["email"] = user[3]
        session["username"] = user[4]
        session["address"] = user[6]
        session["role"] = user[7]
        session["dob"] = user[8]
        session["lpg_brand"] = user[9]
        session["customer_type"] = user[10]
        session["id_type"] = user[11]
        session["id_number"] = user[12]

        if user[7] == "admin":
            return redirect("/admin-dashboard")

        if user[7] == "agency":
            return redirect("/agency-dashboard")

        return redirect("/user-dashboard")

        message = ""

    if request.args.get("registered") == "1":
        message = "Registration successful! Your account has been created. Please login to continue."

    return render_template(
        "login.html",
        message=message
    )


# =========================================================
# REGISTER
# =========================================================

@app.route("/register", methods=["GET", "POST"])
def register():

    if request.method == "POST":

        username = request.form.get("username", "").strip()
        name = request.form.get("name", "").strip()
        mobile = request.form.get("mobile", "").strip()
        email = request.form.get("email", "").strip().lower()
        address = request.form.get("address", "").strip()
        lpg_brand = request.form.get("lpg_brand", "").strip()
        customer_type = request.form.get("customer_type", "").strip()
        id_type = request.form.get("id_type", "").strip()
        id_number = request.form.get("id_number", "").strip()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        allowed_brands = ["HP Gas", "Indane", "Bharatgas"]
        allowed_types = ["Domestic", "Commercial"]

        # Required fields
        if not all([
            username,
            name,
            mobile,
            email,
            address,
            lpg_brand,
            customer_type,
            id_type,
            id_number,
            password,
            confirm_password
        ]):
            return render_template(
                "register.html",
                error="Please fill all required fields."
            )

        # Password match
        if password != confirm_password:
            return render_template(
                "register.html",
                error="Password and Confirm Password do not match."
            )

        # LPG brand validation
        if lpg_brand not in allowed_brands:
            return render_template(
                "register.html",
                error="Invalid LPG brand selected."
            )

        # Customer type validation
        if customer_type not in allowed_types:
            return render_template(
                "register.html",
                error="Please select Domestic or Commercial."
            )

        # Mobile validation
        if len(mobile) != 10 or not mobile.isdigit():
            return render_template(
                "register.html",
                error="Please enter a valid 10-digit mobile number."
            )

        try:

            # Check username
            cursor.execute(
                "SELECT id FROM users WHERE username=%s",
                (username,)
            )

            if cursor.fetchone():
                return render_template(
                    "register.html",
                    error="Username already exists."
                )

            # Check mobile
            cursor.execute(
                "SELECT id FROM users WHERE mobile=%s",
                (mobile,)
            )

            if cursor.fetchone():
                return render_template(
                    "register.html",
                    error="Mobile number already registered."
                )

            # Check email
            cursor.execute(
                "SELECT id FROM users WHERE email=%s",
                (email,)
            )

            if cursor.fetchone():
                return render_template(
                    "register.html",
                    error="Email already registered."
                )

            # Hash password
            password_hash = generate_password_hash(password)

            # Create account
            cursor.execute("""
                INSERT INTO users
                (
                    name,
                    mobile,
                    email,
                    username,
                    address,
                    lpg_brand,
                    customer_type,
                    id_type,
                    id_number,
                    password,
                    role
                )
                VALUES
                (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, (
                name,
                mobile,
                email,
                username,
                address,
                lpg_brand,
                customer_type,
                id_type,
                id_number,
                password_hash,
                "user"
            ))

            db.commit()

            # Go to login page after successful registration
            return redirect(
                "/login?registered=1"
            )

        except mysql.connector.Error as e:

            db.rollback()

            print("Registration database error:", e)

            return render_template(
                "register.html",
                error=f"Registration failed: {e}"
            )

        except Exception as e:

            db.rollback()

            print("Registration error:", e)

            return render_template(
                "register.html",
                error=f"Registration failed: {e}"
            )

    return render_template("register.html")

# =========================================================
# USER CONNECTION HELPERS
# =========================================================

ALLOWED_LPG_BRANDS = ["HP Gas", "Indane", "Bharatgas"]
ALLOWED_CONNECTION_TYPES = ["Domestic", "Commercial"]
COMPLETED_CONNECTION_STATUSES = ["Approved", "Connection Completed"]
PENDING_CONNECTION_STATUSES = [
    "Under Review",
    "Approved",
    "Documents Required"
]


def get_user_connections(username):
    """Return every active LPG connection belonging to a user.

    The registration-time brand is treated as the user's initial active
    connection. Additional brands become active only after an application
    reaches Approved/Connection Completed status.
    """
    connections = []
    seen = set()

    cursor.execute("""
        SELECT lpg_brand, customer_type
        FROM users
        WHERE username=%s
        LIMIT 1
    """, (username,))
    user_row = cursor.fetchone()

    if user_row and user_row[0]:
        brand = user_row[0]
        ctype = user_row[1] or "Domestic"
        connections.append({
            "brand": brand,
            "connection_type": ctype,
            "type": ctype,
            "status": "Connected",
            "source": "Registration"
        })
        seen.add(brand)

    cursor.execute("""
        SELECT gas_brand, customer_type, status, application_id
        FROM connection_applications
        WHERE username=%s
        AND status IN (%s, %s)
        ORDER BY id DESC
    """, (
        username,
        COMPLETED_CONNECTION_STATUSES[0],
        COMPLETED_CONNECTION_STATUSES[1]
    ))

    for brand, ctype, status, application_id in cursor.fetchall():
        if brand in seen:
            continue
        ctype = ctype or (user_row[1] if user_row and user_row[1] else "Domestic")
        connections.append({
            "brand": brand,
            "connection_type": ctype,
            "type": ctype,
            "status": "Connected",
            "application_id": application_id,
            "source": "New Connection"
        })
        seen.add(brand)

    return connections


def get_user_connected_brands(username):
    return [item["brand"] for item in get_user_connections(username)]


def get_user_pending_brands(username):
    cursor.execute("""
        SELECT gas_brand
        FROM connection_applications
        WHERE username=%s
        AND status IN (%s, %s, %s)
    """, (
        username,
        PENDING_CONNECTION_STATUSES[0],
        PENDING_CONNECTION_STATUSES[1],
        PENDING_CONNECTION_STATUSES[2]
    ))
    return {row[0] for row in cursor.fetchall()}


def get_user_connection_type(username, brand):
    for connection in get_user_connections(username):
        if connection["brand"] == brand:
            return connection["connection_type"]
    return None


def get_available_connection_brands(username):
    connected = set(get_user_connected_brands(username))
    pending = get_user_pending_brands(username)
    return [
        brand for brand in ALLOWED_LPG_BRANDS
        if brand not in connected and brand not in pending
    ]


# =========================================================
# USER DASHBOARD
# =========================================================

@app.route("/user-dashboard")
def user_dashboard():

    if "username" not in session:
        return redirect("/login")

    username = session["username"]

    cursor.execute("""
        SELECT booking_id,
               brand,
               agency,
               address,
               delivery_date,
               delivery_time,
               payment,
               status
        FROM bookings
        WHERE username=%s
        ORDER BY id DESC
        LIMIT 1
    """, (username,))

    row = cursor.fetchone()
    latest_booking = None

    if row:
        latest_booking = {
            "id": row[0],
            "brand": row[1],
            "agency": row[2],
            "address": row[3],
            "date": row[4],
            "time": row[5],
            "payment": row[6],
            "status": row[7]
        }

    user_data = {
        "name": session.get("name"),
        "mobile": session.get("mobile"),
        "email": session.get("email"),
        "username": username,
        "address": session.get("address"),
        "lpg_brand": session.get("lpg_brand"),
        "customer_type": session.get("customer_type")
    }

    connections = get_user_connections(username)
    connected_brands = [item["brand"] for item in connections]
    pending_brands = list(get_user_pending_brands(username))

    return render_template(
        "user_dashboard.html",
        latest_booking=latest_booking,
        user_data=user_data,
        connections=connections,
        connected_brands=connected_brands,
        pending_brands=pending_brands
    )


# =========================================================
# MY PROFILE
# =========================================================

@app.route("/my-profile")
def my_profile():

    if "username" not in session:
        return redirect("/login")

    user_data = {
        "name": session.get("name"),
        "mobile": session.get("mobile"),
        "email": session.get("email"),
        "username": session.get("username"),
        "address": session.get("address")
    }

    return render_template(
        "my_profile.html",
        user=user_data
    )


# =========================================================
# EDIT PROFILE
# =========================================================

@app.route(
    "/edit-profile",
    methods=["GET", "POST"]
)
def edit_profile():

    if "username" not in session:
        return redirect("/login")

    username = session["username"]

    if request.method == "POST":

        name = request.form.get(
            "name",
            ""
        ).strip()

        mobile = request.form.get(
            "mobile",
            ""
        ).strip()

        email = request.form.get(
            "email",
            ""
        ).strip()

        address = request.form.get(
            "address",
            ""
        ).strip()

        cursor.execute("""
            UPDATE users
            SET name=%s,
                mobile=%s,
                email=%s,
                address=%s
            WHERE username=%s
        """, (
            name,
            mobile,
            email,
            address,
            username
        ))

        db.commit()

        session["name"] = name
        session["mobile"] = mobile
        session["email"] = email
        session["address"] = address

        return redirect(
            "/my-profile"
        )

    user_data = {
        "name": session.get("name"),
        "mobile": session.get("mobile"),
        "email": session.get("email"),
        "username": session.get("username"),
        "address": session.get("address")
    }

    return render_template(
        "edit_profile.html",
        user=user_data
    )


# =========================================================
# CHANGE PASSWORD
# =========================================================

@app.route("/change-password", methods=["GET", "POST"])
def change_password():

    if "username" not in session:
        return redirect("/login")

    if request.method == "POST":
        current = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")

        if not current or not new_password or not confirm:
            return render_template_string("""
                <h2>Change Password</h2>
                <p>Please fill all fields.</p>
                <a href="/change-password">Go back</a>
            """)

        if new_password != confirm:
            return render_template_string("""
                <h2>Change Password</h2>
                <p>New password and confirm password do not match.</p>
                <a href="/change-password">Go back</a>
            """)

        if len(new_password) < 6:
            return render_template_string("""
                <h2>Change Password</h2>
                <p>Password must contain at least 6 characters.</p>
                <a href="/change-password">Go back</a>
            """)

        cursor.execute("""
            SELECT id, password
            FROM users
            WHERE username=%s
            LIMIT 1
        """, (session["username"],))
        user = cursor.fetchone()

        if not user:
            return redirect("/logout")

        valid = False
        try:
            valid = check_password_hash(user[1] or "", current)
        except (ValueError, TypeError):
            valid = False

        if not valid and user[1] == current:
            valid = True

        if not valid:
            return render_template_string("""
                <h2>Change Password</h2>
                <p>Current password is incorrect.</p>
                <a href="/change-password">Try again</a>
            """)

        cursor.execute("""
            UPDATE users
            SET password=%s
            WHERE id=%s
        """, (generate_password_hash(new_password), user[0]))
        db.commit()

        return render_template_string("""
            <h2>Password Changed Successfully</h2>
            <p>Your password has been updated.</p>
            <a href="/user-dashboard">Back to Dashboard</a>
        """)

    return render_template_string("""
        <!doctype html>
        <html><head><title>Change Password</title>
        <style>
        body{font-family:Segoe UI,Arial;background:#f4f7fb;padding:40px}
        .box{max-width:480px;margin:auto;background:white;padding:28px;border-radius:12px;box-shadow:0 3px 15px #0001}
        input{width:100%;padding:11px;margin:7px 0 15px;box-sizing:border-box}
        button{width:100%;padding:12px;background:#1565c0;color:white;border:0;border-radius:6px}
        a{display:block;text-align:center;margin-top:15px;color:#1565c0}
        </style></head><body><div class="box">
        <h2>🔐 Change Password</h2>
        <form method="post">
        <label>Current Password</label><input type="password" name="current_password" required>
        <label>New Password</label><input type="password" name="new_password" minlength="6" required>
        <label>Confirm New Password</label><input type="password" name="confirm_password" minlength="6" required>
        <button type="submit">Change Password</button>
        </form><a href="/user-dashboard">Back to Dashboard</a>
        </div></body></html>
    """)


# =========================================================
# FORGOT PASSWORD
# =========================================================

@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        mobile = request.form.get("mobile", "").strip()
        email = request.form.get("email", "").strip().lower()
        new_password = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")

        if new_password != confirm:
            return render_template_string("""
                <h2>Forgot Password</h2>
                <p>New password and confirm password do not match.</p>
                <a href="/forgot-password">Try again</a>
            """)

        if len(new_password) < 6:
            return render_template_string("""
                <h2>Forgot Password</h2>
                <p>Password must contain at least 6 characters.</p>
                <a href="/forgot-password">Try again</a>
            """)

        cursor.execute("""
            SELECT id
            FROM users
            WHERE username=%s
            AND mobile=%s
            AND email=%s
            LIMIT 1
        """, (username, mobile, email))
        user = cursor.fetchone()

        if not user:
            return render_template_string("""
                <h2>Forgot Password</h2>
                <p>The username, mobile number or email does not match.</p>
                <a href="/forgot-password">Try again</a>
            """)

        cursor.execute("""
            UPDATE users
            SET password=%s
            WHERE id=%s
        """, (generate_password_hash(new_password), user[0]))
        db.commit()

        return render_template_string("""
            <h2>Password Reset Successfully</h2>
            <p>You can now login with your new password.</p>
            <a href="/login">Go to Login</a>
        """)

    return render_template_string("""
        <!doctype html>
        <html><head><title>Forgot Password</title>
        <style>
        body{font-family:Segoe UI,Arial;background:#f4f7fb;padding:40px}
        .box{max-width:480px;margin:auto;background:white;padding:28px;border-radius:12px;box-shadow:0 3px 15px #0001}
        input{width:100%;padding:11px;margin:7px 0 15px;box-sizing:border-box}
        button{width:100%;padding:12px;background:#1565c0;color:white;border:0;border-radius:6px}
        a{display:block;text-align:center;margin-top:15px;color:#1565c0}
        </style></head><body><div class="box">
        <h2>🔑 Forgot Password</h2>
        <form method="post">
        <label>Username</label><input name="username" required>
        <label>Registered Mobile</label><input name="mobile" pattern="[0-9]{10}" maxlength="10" required>
        <label>Registered Email</label><input type="email" name="email" required>
        <label>New Password</label><input type="password" name="new_password" minlength="6" required>
        <label>Confirm Password</label><input type="password" name="confirm_password" minlength="6" required>
        <button type="submit">Reset Password</button>
        </form><a href="/login">Back to Login</a>
        </div></body></html>
    """)


# =========================================================
# LOGOUT
# =========================================================

@app.route("/logout")
def logout():

    session.clear()

    return redirect("/")


# =========================================================
# BOOKING PAGE
# =========================================================

@app.route("/booking")
def booking():

    if "username" not in session:
        return redirect("/login")

    if session.get("role") != "user":
        return redirect("/login")

    connections = get_user_connections(session["username"])

    return render_template(
        "booking.html",
        connections=connections,
        connected_brands=[item["brand"] for item in connections]
    )


# =========================================================
# NEARBY AGENCIES
# =========================================================

@app.route("/nearby-agencies")
def nearby_agencies():

    if "username" not in session:
        return redirect("/login")

    return render_template(
        "nearby_agencies.html",
        agencies=get_agencies()
    )


# =========================================================
# GPS NEARBY AGENCIES API
# =========================================================

@app.route(
    "/nearby-agencies-location",
    methods=["POST"]
)
def nearby_agencies_location():

    if "username" not in session:

        return jsonify({
            "success": False,
            "message": "Please login first."
        }), 401

    try:

        data = request.get_json(
            silent=True
        ) or {}

        user_lat = float(
            data.get("latitude")
        )

        user_lon = float(
            data.get("longitude")
        )

        brand = data.get(
            "brand",
            ""
        ).strip()

        radius = float(
            data.get(
                "radius",
                25
            )
        )

        if not -90 <= user_lat <= 90:
            raise ValueError

        if not -180 <= user_lon <= 180:
            raise ValueError

        if radius <= 0:
            raise ValueError

    except (
        TypeError,
        ValueError
    ):

        return jsonify({
            "success": False,
            "message": "Invalid location data."
        }), 400

    nearby = get_nearby_agencies(
        user_lat,
        user_lon,
        brand if brand else None,
        radius
    )

    return jsonify({
        "success": True,
        "count": len(nearby),
        "agencies": nearby
    })


# =========================================================
# CHECK AVAILABILITY
# =========================================================

@app.route(
    "/check-availability",
    methods=["POST"]
)
def check_availability():

    if "username" not in session:
        return redirect("/login")

    brand = request.form.get(
        "brand",
        ""
    ).strip()

    selected_agencies = [
        agency
        for agency in get_agencies()
        if agency["brand"] == brand
    ]

    return render_template(
        "nearby_agencies.html",
        brand=brand,
        agencies=selected_agencies
    )


# =========================================================
# CONFIRM BOOKING
# =========================================================

@app.route(
    "/confirm-booking/<path:agency>"
)
def confirm_booking(agency):

    if "username" not in session:
        return redirect("/login")

    brand = request.args.get(
        "brand",
        "Not Selected"
    ).strip()

    if brand not in get_user_connected_brands(session["username"]):
        return "You do not have an active connection for this LPG brand."

    selected_agency = get_agency(
        agency
    )

    if selected_agency is None:
        return "Agency not found."

    if selected_agency["stock"] <= 0:

        return (
            "Sorry, this agency is "
            "currently out of stock."
        )

    return render_template(
        "confirm_booking.html",
        brand=brand,
        agency=agency,
        stock=selected_agency["stock"]
    )


# =========================================================
# PLACE BOOKING - FINAL FIX
# =========================================================

@app.route(
    "/place-booking",
    methods=["POST"]
)
def place_booking():

    if "username" not in session:
        return redirect("/login")

    brand = request.form.get(
        "brand",
        ""
    ).strip()

    agency_name = request.form.get(
        "agency",
        ""
    ).strip()

    address = request.form.get(
        "address",
        ""
    ).strip()

    date = request.form.get(
        "date",
        ""
    ).strip()

    time = request.form.get(
        "time",
        ""
    ).strip()

    payment = request.form.get(
        "payment",
        ""
    ).strip()

    # -------------------------------------------------
    # BASIC VALIDATION
    # -------------------------------------------------

    if not brand:
        return "Please select gas brand."

    if not agency_name:
        return "Please select agency."

    if not address:
        return "Please enter delivery address."

    if not date:
        return "Please select delivery date."

    if not time:
        return "Please select delivery time."

    if not payment:
        return "Please select payment method."

    # A user can book only a brand for which an active connection exists.
    connected_type = get_user_connection_type(
        session["username"],
        brand
    )

    # =================================================
    # BOOKING LIMIT CHECK
    # 1 user = 1 active booking
    # 1 booking per calendar month
    # =================================================

    cursor.execute("""
        SELECT booking_id, status, created_at
        FROM bookings
        WHERE username=%s
        ORDER BY created_at DESC
    """, (
        session["username"],
    ))

    previous_bookings = cursor.fetchall()

    # -----------------------------------------------
    # CHECK ACTIVE BOOKING
    # -----------------------------------------------

    active_statuses = [
        "Confirmed",
        "Cylinder Prepared",
        "Out for Delivery"
    ]

    for previous_booking in previous_bookings:

        previous_status = previous_booking[1]

        if previous_status in active_statuses:

            return (
                "Booking denied. You already have an active "
                "cylinder booking. Please wait until it is delivered."
            )

    # -----------------------------------------------
    # CHECK MONTHLY LIMIT
    # -----------------------------------------------

    cursor.execute("""
        SELECT booking_id
        FROM bookings
        WHERE username=%s
        AND YEAR(created_at)=YEAR(CURDATE())
        AND MONTH(created_at)=MONTH(CURDATE())
        LIMIT 1
    """, (
        session["username"],
    ))

    monthly_booking = cursor.fetchone()

    if monthly_booking:

        return (
            "Booking denied. You can book only one LPG cylinder "
            "per month. Please try again next month."
        )
    
    if connected_type is None:
        return (
            "Booking denied. You do not have an active LPG connection "
            "for the selected brand."
        )

    try:

        # -------------------------------------------------
        # START TRANSACTION
        # -------------------------------------------------
        db.rollback()
        db.start_transaction()

        # -------------------------------------------------
        # CHECK AGENCY + LOCK STOCK ROW
        # -------------------------------------------------

        cursor.execute("""
            SELECT id,
                   name,
                   brand,
                   stock
            FROM agencies
            WHERE name=%s
            FOR UPDATE
        """, (
            agency_name,
        ))

        agency_row = cursor.fetchone()

        if agency_row is None:

            db.rollback()

            return "Agency not found."

        agency_id = agency_row[0]
        agency_brand = agency_row[2]
        current_stock = int(
            agency_row[3]
        )

        # -------------------------------------------------
        # CHECK BRAND
        # -------------------------------------------------

        if agency_brand != brand:

            db.rollback()

            return (
                "Selected gas brand does not "
                "match the selected agency."
            )

        # -------------------------------------------------
        # CHECK STOCK
        # -------------------------------------------------

        if current_stock <= 0:

            db.rollback()

            return (
                "Sorry, this agency is "
                "currently out of stock."
            )

        # -------------------------------------------------
        # GENERATE UNIQUE BOOKING ID
        # -------------------------------------------------

        booking_id = None

        for _ in range(20):

            new_booking_id = (
                "LPG"
                + str(
                    random.randint(
                        10000,
                        99999
                    )
                )
            )

            cursor.execute("""
                SELECT booking_id
                FROM bookings
                WHERE booking_id=%s
            """, (
                new_booking_id,
            ))

            existing = cursor.fetchone()

            if existing is None:

                booking_id = new_booking_id
                break

        if booking_id is None:

            db.rollback()

            return (
                "Unable to generate booking ID. "
                "Please try again."
            )

        # -------------------------------------------------
        # INSERT BOOKING
        # -------------------------------------------------

        cursor.execute("""
            INSERT INTO bookings
            (
                booking_id,
                username,
                brand,
                agency,
                address,
                delivery_date,
                delivery_time,
                payment,
                status,
                connection_type
            )
            VALUES
            (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (
            booking_id,
            session["username"],
            brand,
            agency_name,
            address,
            date,
            time,
            payment,
            "Confirmed",
            connected_type
        ))

        # -------------------------------------------------
        # DECREASE STOCK
        # -------------------------------------------------

        cursor.execute("""
            UPDATE agencies
            SET stock = stock - 1
            WHERE id=%s
            AND stock > 0
        """, (
            agency_id,
        ))

        if cursor.rowcount != 1:

            db.rollback()

            return (
                "Stock update failed. "
                "Please try again."
            )

        # -------------------------------------------------
        # COMMIT EVERYTHING
        # -------------------------------------------------

        db.commit()

        print(
            "======================================"
        )
        print(
            "BOOKING SUCCESS"
        )
        print(
            "Booking ID:",
            booking_id
        )
        print(
            "Username:",
            session["username"]
        )
        print(
            "Brand:",
            brand
        )
        print(
            "Agency:",
            agency_name
        )
        print(
            "Old Stock:",
            current_stock
        )
        print(
            "New Stock:",
            current_stock - 1
        )
        print(
            "======================================"
        )

    except mysql.connector.Error as e:

        db.rollback()

        print(
            "MYSQL BOOKING ERROR:",
            e
        )

        return (
            "Booking failed. Database error: "
            + str(e)
        )

    except Exception as e:

        db.rollback()

        print(
            "BOOKING ERROR:",
            e
        )

        return (
            "Booking failed. "
            "Please try again."
        )

    # -----------------------------------------------------
    # BOOKING SUCCESS PAGE
    # -----------------------------------------------------

    return render_template(
        "booking_success.html",
        booking_id=booking_id,
        brand=brand,
        agency=agency_name,
        address=address,
        date=date,
        time=time,
        payment=payment
    )
# =========================================================
# PDF BOOKING RECEIPT
# =========================================================

@app.route("/booking-receipt/<booking_id>")
def booking_receipt(booking_id):

    if "username" not in session:
        return redirect("/login")

    booking_id = booking_id.strip().upper()

    cursor.execute("""
        SELECT booking_id,
               username,
               brand,
               agency,
               address,
               delivery_date,
               delivery_time,
               payment,
               status,
               created_at
        FROM bookings
        WHERE booking_id=%s
        AND username=%s
    """, (
        booking_id,
        session["username"]
    ))

    row = cursor.fetchone()

    if not row:
        return "Booking receipt not found or access denied.", 404

    (
        booking_id,
        username,
        brand,
        agency,
        address,
        delivery_date,
        delivery_time,
        payment,
        status,
        created_at
    ) = row

    # Get agency address if available.
    agency_address = ""
    cursor.execute("""
        SELECT address
        FROM agencies
        WHERE name=%s
        LIMIT 1
    """, (agency,))
    agency_row = cursor.fetchone()

    if agency_row and agency_row[0]:
        agency_address = agency_row[0]

    # Build PDF in memory so no permanent receipt files are required.
    pdf_buffer = BytesIO()

    doc = SimpleDocTemplate(
        pdf_buffer,
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=f"LPG Booking Receipt - {booking_id}",
        author="LPG Management"
    )

    styles = getSampleStyleSheet()

    title_style = ParagraphStyle(
        "ReceiptTitle",
        parent=styles["Title"],
        alignment=TA_CENTER,
        fontSize=20,
        leading=24,
        spaceAfter=4
    )

    subtitle_style = ParagraphStyle(
        "ReceiptSubtitle",
        parent=styles["Normal"],
        alignment=TA_CENTER,
        fontSize=10,
        leading=14,
        spaceAfter=12
    )

    section_style = ParagraphStyle(
        "ReceiptSection",
        parent=styles["Heading2"],
        fontSize=12,
        leading=15,
        spaceBefore=8,
        spaceAfter=6
    )

    normal_style = ParagraphStyle(
        "ReceiptNormal",
        parent=styles["Normal"],
        fontSize=9.5,
        leading=13
    )

    small_style = ParagraphStyle(
        "ReceiptSmall",
        parent=styles["Normal"],
        fontSize=8,
        leading=11,
        textColor=colors.grey
    )

    story = []

    story.append(Paragraph("LPG MANAGEMENT", title_style))
    story.append(
        Paragraph(
            "LPG Cylinder Booking Receipt",
            subtitle_style
        )
    )

    receipt_info = [
        [
            Paragraph("<b>Receipt / Booking ID</b>", normal_style),
            Paragraph(str(booking_id), normal_style),
        ],
        [
            Paragraph("<b>Booking Date</b>", normal_style),
            Paragraph(
                str(created_at or datetime.now().strftime("%Y-%m-%d %H:%M")),
                normal_style
            ),
        ],
        [
            Paragraph("<b>Status</b>", normal_style),
            Paragraph(str(status or "Confirmed"), normal_style),
        ],
    ]

    info_table = Table(
        receipt_info,
        colWidths=[55 * mm, 110 * mm]
    )

    info_table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, colors.lightgrey),
        ("BACKGROUND", (0, 0), (0, -1), colors.whitesmoke),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))

    story.append(info_table)
    story.append(Spacer(1, 8))

    story.append(Paragraph("Customer Details", section_style))

    customer_data = [
        ["Name", session.get("name", "N/A")],
        ["Username", username],
        ["Mobile", session.get("mobile", "N/A")],
        ["Email", session.get("email", "N/A")],
        ["Delivery Address", address or session.get("address", "N/A")],
    ]

    customer_table = Table(
        [
            [
                Paragraph(f"<b>{label}</b>", normal_style),
                Paragraph(str(value or "N/A"), normal_style)
            ]
            for label, value in customer_data
        ],
        colWidths=[45 * mm, 120 * mm]
    )

    customer_table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, colors.lightgrey),
        ("BACKGROUND", (0, 0), (0, -1), colors.whitesmoke),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))

    story.append(customer_table)

    story.append(Paragraph("Booking Details", section_style))

    cursor.execute("""
        SELECT customer_type
        FROM users
        WHERE username=%s
        LIMIT 1
    """, (username,))
    customer_row = cursor.fetchone()
    registered_customer_type = (
        customer_row[0]
        if customer_row and customer_row[0]
        else "N/A"
    )

    booking_data = [
        ["LPG Brand", brand],
        ["Customer Type", registered_customer_type],
        ["Cylinder", "1"],
        ["Agency", agency],
        ["Agency Address", agency_address or "N/A"],
        ["Delivery Date", delivery_date],
        ["Delivery Time", delivery_time],
        ["Payment Method", payment],
        ["Booking Status", status],
    ]

    booking_table = Table(
        [
            [
                Paragraph(f"<b>{label}</b>", normal_style),
                Paragraph(str(value or "N/A"), normal_style)
            ]
            for label, value in booking_data
        ],
        colWidths=[45 * mm, 120 * mm]
    )

    booking_table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, colors.lightgrey),
        ("BACKGROUND", (0, 0), (0, -1), colors.whitesmoke),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))

    story.append(booking_table)
    story.append(Spacer(1, 18))

    story.append(
        Paragraph(
            "This is a system-generated LPG booking receipt. "
            "Please keep the Booking ID for future reference.",
            small_style
        )
    )

    story.append(Spacer(1, 5))

    story.append(
        Paragraph(
            "LPG Management System",
            small_style
        )
    )

    doc.build(story)

    pdf_buffer.seek(0)

    safe_booking_id = "".join(
        character
        for character in booking_id
        if character.isalnum() or character in ("-", "_")
    )

    return send_file(
        pdf_buffer,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"LPG_Receipt_{safe_booking_id}.pdf"
    )



# =========================================================
# BOOKING HISTORY
# =========================================================

@app.route("/booking-history")
def booking_history():

    if "username" not in session:
        return redirect("/login")

    cursor.execute("""
        SELECT booking_id,
               brand,
               agency,
               address,
               delivery_date,
               delivery_time,
               payment,
               status
        FROM bookings
        WHERE username=%s
        ORDER BY id DESC
    """, (
        session["username"],
    ))

    rows = cursor.fetchall()

    history = []

    for row in rows:

        history.append({
            "id": row[0],
            "brand": row[1],
            "agency": row[2],
            "address": row[3],
            "date": row[4],
            "time": row[5],
            "payment": row[6],
            "status": row[7]
        })

    return render_template(
        "booking_history.html",
        bookings=history
    )


# =========================================================
# TRACK DELIVERY
# =========================================================
@app.route("/track-delivery", methods=["GET"])
@app.route("/track-delivery/<booking_id>", methods=["GET"])
def track_delivery(booking_id=None):

    if "username" not in session:
        return redirect("/login")

    # Dashboard link se booking_id aayega:
    # /track-delivery/LPG12345
    #
    # Search form se booking_id aayega:
    # /track-delivery?booking_id=LPG12345

    if booking_id is None:
        booking_id = request.args.get("booking_id", "")

    booking_id = booking_id.strip().upper()

    booking = None

    if booking_id:

        cursor.execute("""
            SELECT booking_id,
                   brand,
                   agency,
                   address,
                   delivery_date,
                   delivery_time,
                   payment,
                   status
            FROM bookings
            WHERE booking_id=%s
            AND username=%s
        """, (
            booking_id,
            session["username"]
        ))

        row = cursor.fetchone()

        if row:
            booking = {
                "id": row[0],
                "brand": row[1],
                "agency": row[2],
                "address": row[3],
                "date": row[4],
                "time": row[5],
                "payment": row[6],
                "status": row[7]
            }

    return render_template(
        "track_delivery.html",
        booking=booking,
        booking_id=booking_id
    )
# =========================================================
# UPDATE DELIVERY STATUS
# =========================================================

@app.route(
    "/update-status/<booking_id>/<path:status>"
)
def update_status(
    booking_id,
    status
):

    if session.get("role") not in [
        "admin",
        "agency"
    ]:
        return redirect("/login")

    allowed_statuses = [
        "Confirmed",
        "Cylinder Prepared",
        "Out for Delivery",
        "Delivered"
    ]

    if status not in allowed_statuses:
        return "Invalid delivery status."

    cursor.execute("""
        UPDATE bookings
        SET status=%s
        WHERE booking_id=%s
    """, (
        status,
        booking_id.strip().upper()
    ))

    db.commit()

    if session.get("role") == "admin":

        return redirect(
            "/admin-dashboard"
        )

    return redirect(
        "/agency-dashboard"
    )


# =========================================================
# AGENCY STOCK MANAGEMENT
# =========================================================
# IMPORTANT:
# This is the corrected Add/Remove Stock route.
# =========================================================

@app.route(
    "/agency/update-stock",
    methods=["POST"]
)
def agency_update_stock():

    if session.get("role") != "agency":
        return redirect("/login")

    agency_name = request.form.get(
        "agency",
        ""
    ).strip()

    action = request.form.get(
        "action",
        ""
    ).strip().lower()

    quantity_text = request.form.get(
        "quantity",
        ""
    ).strip()

    # -----------------------------------------------------
    # VALIDATION
    # -----------------------------------------------------

    if not agency_name:

        return (
            "Please select an agency."
        )

    if not quantity_text.isdigit():

        return "Invalid quantity."

    quantity = int(
        quantity_text
    )

    if quantity <= 0:

        return (
            "Quantity must be greater than 0."
        )

    if action not in [
        "add",
        "remove"
    ]:

        return "Invalid stock action."

    try:

        # -------------------------------------------------
        # GET CURRENT STOCK
        # -------------------------------------------------

        cursor.execute("""
            SELECT id,
                   name,
                   brand,
                   stock
            FROM agencies
            WHERE name=%s
        """, (
            agency_name,
        ))

        agency = cursor.fetchone()

        if agency is None:

            return "Agency not found."

        current_stock = int(
            agency[3]
        )

        # -------------------------------------------------
        # ADD STOCK
        # -------------------------------------------------

        if action == "add":

            new_stock = (
                current_stock
                + quantity
            )

        # -------------------------------------------------
        # REMOVE STOCK
        # -------------------------------------------------

        else:

            if quantity > current_stock:

                return (
                    "Cannot remove more stock "
                    "than available. Current stock: "
                    + str(current_stock)
                )

            new_stock = (
                current_stock
                - quantity
            )

        # -------------------------------------------------
        # UPDATE STOCK
        # -------------------------------------------------

        cursor.execute("""
            UPDATE agencies
            SET stock=%s
            WHERE id=%s
        """, (
            new_stock,
            agency[0]
        ))

        # -------------------------------------------------
        # COMMIT
        # -------------------------------------------------

        db.commit()

        print(
            "================================"
        )

        print(
            "STOCK UPDATE SUCCESS"
        )

        print(
            "Agency:",
            agency_name
        )

        print(
            "Old Stock:",
            current_stock
        )

        print(
            "Action:",
            action
        )

        print(
            "Quantity:",
            quantity
        )

        print(
            "New Stock:",
            new_stock
        )

        print(
            "================================"
        )

    except mysql.connector.Error as e:

        db.rollback()

        print(
            "MYSQL STOCK ERROR:",
            e
        )

        return (
            "Stock update failed. "
            "Please check VS Code terminal."
        )

    except Exception as e:

        db.rollback()

        print(
            "STOCK UPDATE ERROR:",
            e
        )

        return (
            "Stock update failed. "
            "Please try again."
        )

    return redirect(
        "/agency-dashboard"
    )


# =========================================================
# ADMIN STOCK UPDATE
# =========================================================

@app.route(
    "/update-stock",
    methods=["POST"]
)
def update_stock():

    if session.get("role") not in [
        "admin",
        "agency"
    ]:
        return redirect("/login")

    agency_name = request.form.get(
        "agency",
        ""
    ).strip()

    action = request.form.get(
        "action",
        ""
    ).strip().lower()

    quantity_text = request.form.get(
        "quantity",
        ""
    ).strip()

    if not agency_name:
        return "Please select an agency."

    if not quantity_text.isdigit():
        return "Invalid quantity."

    quantity = int(
        quantity_text
    )

    if quantity <= 0:
        return (
            "Quantity must be greater than 0."
        )

    if action not in [
        "add",
        "remove"
    ]:
        return "Invalid stock action."

    try:

        cursor.execute("""
            SELECT id,
                   stock
            FROM agencies
            WHERE name=%s
        """, (
            agency_name,
        ))

        agency = cursor.fetchone()

        if agency is None:
            return "Agency not found."

        current_stock = int(
            agency[1]
        )

        if action == "add":

            new_stock = (
                current_stock
                + quantity
            )

        else:

            if quantity > current_stock:

                return (
                    "Cannot remove more stock "
                    "than available."
                )

            new_stock = (
                current_stock
                - quantity
            )

        cursor.execute("""
            UPDATE agencies
            SET stock=%s
            WHERE id=%s
        """, (
            new_stock,
            agency[0]
        ))

        db.commit()

        print(
            "Admin stock update:",
            agency_name,
            current_stock,
            "->",
            new_stock
        )

    except mysql.connector.Error as e:

        db.rollback()

        print(
            "MYSQL ADMIN STOCK ERROR:",
            e
        )

        return (
            "Stock update failed. "
            "Please check terminal."
        )

    except Exception as e:

        db.rollback()

        print(
            "ADMIN STOCK ERROR:",
            e
        )

        return (
            "Stock update failed. "
            "Please try again."
        )

    if session.get("role") == "admin":

        return redirect(
            "/admin-dashboard"
        )

    return redirect(
        "/agency-dashboard"
    )


# =========================================================
# AGENCY DASHBOARD
# =========================================================

@app.route("/agency-dashboard")
def agency_dashboard():

    if session.get("role") not in ["admin", "agency"]:
        return redirect("/login")

    cursor.execute("""
        SELECT booking_id,
               brand,
               agency,
               address,
               delivery_date,
               delivery_time,
               payment,
               status
        FROM bookings
        ORDER BY id DESC
    """)

    rows = cursor.fetchall()

    agency_bookings = []

    for row in rows:

        agency_bookings.append({
            "id": row[0],
            "brand": row[1],
            "agency": row[2],
            "address": row[3],
            "date": row[4],
            "time": row[5],
            "payment": row[6],
            "status": row[7]
        })

    current_agencies = get_agencies()

    total_stock = sum(
        agency["stock"]
        for agency in current_agencies
    )

    return render_template(
        "agency_dashboard.html",
        bookings=agency_bookings,
        stock=total_stock,
        agencies=current_agencies
    )

# =========================================================
# ADMIN DASHBOARD
# =========================================================

@app.route("/admin-dashboard")
def admin_dashboard():

    if session.get("role") != "admin":
        return redirect("/login")

    # -------------------------------------------------
    # USERS
    # -------------------------------------------------

    cursor.execute("""
        SELECT id,
               name,
               mobile,
               email,
               username,
               address,
               role
        FROM users
        ORDER BY id DESC
    """)

    users = cursor.fetchall()

    # -------------------------------------------------
    # BOOKINGS
    # -------------------------------------------------

    cursor.execute("""
        SELECT booking_id,
               username,
               brand,
               agency,
               address,
               delivery_date,
               delivery_time,
               payment,
               status
        FROM bookings
        ORDER BY id DESC
    """)

    booking_rows = cursor.fetchall()

    admin_bookings = []

    for row in booking_rows:

        admin_bookings.append({
            "id": row[0],
            "username": row[1],
            "brand": row[2],
            "agency": row[3],
            "address": row[4],
            "date": row[5],
            "time": row[6],
            "payment": row[7],
            "status": row[8]
        })

    # -------------------------------------------------
    # CONNECTION COUNT
    # -------------------------------------------------

    cursor.execute("""
        SELECT COUNT(*)
        FROM connection_applications
    """)

    connection_count = cursor.fetchone()[0]

    # -------------------------------------------------
    # SYSTEM STATUS
    # -------------------------------------------------

    system_status = "Online"
    database_status = "Connected"

    try:

        cursor.execute(
            "SELECT 1"
        )

        cursor.fetchone()

    except mysql.connector.Error:

        system_status = "Offline"
        database_status = "Disconnected"

    return render_template(
        "admin_dashboard.html",
        users=users,
        bookings=admin_bookings,
        agencies=get_agencies(),
        connection_count=connection_count,
        system_status=system_status,
        database_status=database_status
    )


# =========================================================
# SYSTEM STATUS API
# =========================================================

@app.route("/system-status")
def system_status_api():

    if session.get("role") != "admin":
        return redirect("/login")

    try:

        cursor.execute(
            "SELECT 1"
        )

        cursor.fetchone()

        return jsonify({
            "system": "Online",
            "database": "Connected",
            "status": "OK"
        })

    except mysql.connector.Error:

        return jsonify({
            "system": "Online",
            "database": "Disconnected",
            "status": "ERROR"
        }), 500


# =========================================================
# NEW CONNECTION
# =========================================================

@app.route("/new-connection")
def new_connection():

    if "username" not in session:
        return redirect("/login")

    if session.get("role") != "user":
        return redirect("/login")

    username = session["username"]
    connected_brands = get_user_connected_brands(username)
    pending_brands = get_user_pending_brands(username)
    available_brands = get_available_connection_brands(username)

    user_data = {
        "name": session.get("name", ""),
        "mobile": session.get("mobile", ""),
        "email": session.get("email", ""),
        "address": session.get("address", ""),
        "customer_type": session.get("customer_type", "Domestic")
    }

    return render_template(
        "new_connection.html",
        user=user_data,
        connected_brands=connected_brands,
        pending_brands=list(pending_brands),
        available_brands=available_brands
    )


# =========================================================
# APPLY NEW CONNECTION
# =========================================================

@app.route(
    "/apply-connection",
    methods=["POST"]
)
def apply_connection():

    if "username" not in session:
        return redirect("/login")

    if session.get("role") != "user":
        return redirect("/login")

    # -------------------------------------------------
    # FORM DATA
    # -------------------------------------------------

    name = request.form.get(
        "name",
        ""
    ).strip()

    mobile = request.form.get(
        "mobile",
        ""
    ).strip()

    email = request.form.get(
        "email",
        ""
    ).strip()

    gas_brand = request.form.get(
        "gas_brand",
        ""
    ).strip()

    process_type = request.form.get(
        "process_type",
        request.form.get(
            "process",
            ""
        )
    ).strip()

    address = request.form.get(
        "address",
        ""
    ).strip()

    city = request.form.get(
        "city",
        ""
    ).strip()

    state = request.form.get(
        "state",
        ""
    ).strip()

    pincode = request.form.get(
        "pincode",
        ""
    ).strip()

    id_type = request.form.get(
        "id_type",
        ""
    ).strip()

    id_number = request.form.get(
        "id_number",
        ""
    ).strip()

    id_proof = (
        request.files.get("id_proof")
        or request.files.get("id_document")
    )

    address_proof = (
        request.files.get("address_proof")
        or request.files.get("address_document")
    )

    photo = (
        request.files.get("photo")
        or request.files.get("photo_document")
    )

    # -------------------------------------------------
    # VALIDATION
    # -------------------------------------------------

    if (
        not name
        or not mobile
        or not gas_brand
    ):
        return (
            "Required information "
            "is missing."
        )

    if gas_brand not in ALLOWED_LPG_BRANDS:
        return "Invalid gas brand."

    username = session["username"]

    # Never trust the disabled radio buttons in HTML. Re-check the user's
    # current connections and applications on the server.
    if gas_brand in get_user_connected_brands(username):
        return "This LPG brand is already connected to your account."

    if gas_brand in get_user_pending_brands(username):
        return "An application for this LPG brand is already under process."

    customer_type = request.form.get(
        "customer_type",
        session.get("customer_type", "Domestic")
    ).strip()

    if customer_type not in ALLOWED_CONNECTION_TYPES:
        return "Invalid connection type."

    if process_type not in [
        "Online",
        "Offline"
    ]:
        return "Invalid application process."

    if (
        not city
        or not state
        or not pincode
    ):
        return (
            "Complete address information "
            "is required."
        )

    if (
        len(pincode) != 6
        or not pincode.isdigit()
    ):
        return "Invalid pincode."

    if (
        not id_type
        or not id_number
    ):
        return (
            "ID proof information "
            "is required."
        )

    if (
        not id_proof
        or id_proof.filename == ""
    ):
        return (
            "Please upload ID proof."
        )

    if (
        not address_proof
        or address_proof.filename == ""
    ):
        return (
            "Please upload address proof."
        )

    if (
        not photo
        or photo.filename == ""
    ):
        return (
            "Please upload applicant photo."
        )

    # -------------------------------------------------
    # FILE VALIDATION
    # -------------------------------------------------

    if not allowed_file(
        id_proof.filename
    ):
        return (
            "Invalid ID proof file type."
        )

    if not allowed_file(
        address_proof.filename
    ):
        return (
            "Invalid address proof file type."
        )

    if not allowed_file(
        photo.filename
    ):
        return (
            "Invalid photo file type."
        )

    # -------------------------------------------------
    # APPLICATION ID
    # -------------------------------------------------

    while True:

        application_id = (
            "CONN"
            + str(
                random.randint(
                    10000,
                    99999
                )
            )
        )

        cursor.execute("""
            SELECT application_id
            FROM connection_applications
            WHERE application_id=%s
        """, (
            application_id,
        ))

        if cursor.fetchone() is None:
            break

    # -------------------------------------------------
    # COMPLETE ADDRESS
    # -------------------------------------------------

    complete_address = (
        address
        + "\nCity: "
        + city
        + "\nState: "
        + state
        + "\nPincode: "
        + pincode
    )

    status = "Under Review"

    saved_files = []

    try:

        cursor.execute("""
            INSERT INTO connection_applications
            (
                application_id,
                username,
                name,
                mobile,
                email,
                gas_brand,
                process,
                customer_type,
                address,
                id_type,
                id_number,
                status
            )
            VALUES
            (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (
            application_id,
            session["username"],
            name,
            mobile,
            email,
            gas_brand,
            process_type,
            customer_type,
            complete_address,
            id_type,
            id_number,
            status
        ))

        documents = [
            (
                "ID Proof",
                id_proof
            ),
            (
                "Address Proof",
                address_proof
            ),
            (
                "Passport Photo",
                photo
            )
        ]

        for doc_type, file in documents:

            original_name = secure_filename(
                file.filename
            )

            extension = (
                original_name
                .rsplit(
                    ".",
                    1
                )[1]
                .lower()
            )

            saved_name = (
                application_id
                + "_"
                + doc_type.lower()
                .replace(
                    " ",
                    "_"
                )
                + "."
                + extension
            )

            file_path = os.path.join(
                app.config[
                    "UPLOAD_FOLDER"
                ],
                saved_name
            )

            file.save(
                file_path
            )

            saved_files.append(
                file_path
            )

            cursor.execute("""
                INSERT INTO connection_documents
                (
                    application_id,
                    doc_type,
                    original_name,
                    saved_name
                )
                VALUES
                (%s,%s,%s,%s)
            """, (
                application_id,
                doc_type,
                original_name,
                saved_name
            ))

        db.commit()

    except Exception as e:

        db.rollback()

        for file_path in saved_files:

            try:

                if os.path.exists(
                    file_path
                ):
                    os.remove(
                        file_path
                    )

            except Exception:
                pass

        print(
            "Connection application error:",
            e
        )

        return (
            "Error while submitting "
            "application. Please try again."
        )

    return render_template(
        "connection_success.html",
        application_id=application_id,
        gas_brand=gas_brand,
        process_type=process_type,
        customer_type=customer_type,
        status=status
    )


# =========================================================
# CONNECTION STATUS
# =========================================================

@app.route("/connection-status")
def connection_status():

    if "username" not in session:
        return redirect("/login")

    if session.get("role") != "user":
        return redirect("/login")

    cursor.execute("""
        SELECT application_id,
               name,
               mobile,
               gas_brand,
               process,
               customer_type,
               address,
               id_type,
               id_number,
               status,
               created_at
        FROM connection_applications
        WHERE username=%s
        ORDER BY id DESC
    """, (
        session["username"],
    ))

    rows = cursor.fetchall()

    applications = []

    for row in rows:

        cursor.execute("""
            SELECT doc_type,
                   original_name
            FROM connection_documents
            WHERE application_id=%s
            ORDER BY id
        """, (
            row[0],
        ))

        documents = cursor.fetchall()

        applications.append({
            "application_id": row[0],
            "name": row[1],
            "mobile": row[2],
            "gas_brand": row[3],
            "process_type": row[4],
            "customer_type": row[5],
            "address": row[6],
            "id_type": row[7],
            "id_number": row[8],
            "status": row[9],
            "application_date": row[10],
            "documents": [
                {
                    "type": document[0],
                    "name": document[1]
                }
                for document in documents
            ]
        })

    return render_template(
        "connection_status.html",
        applications=applications
    )


# =========================================================
# MY CONNECTION
# =========================================================

@app.route(
    "/my-connection/<application_id>"
)
def my_connection(application_id):

    if "username" not in session:
        return redirect("/login")

    cursor.execute("""
        SELECT application_id,
               username,
               name,
               mobile,
               email,
               gas_brand,
               process,
               customer_type,
               address,
               id_type,
               id_number,
               status,
               created_at
        FROM connection_applications
        WHERE application_id=%s
    """, (
        application_id,
    ))

    row = cursor.fetchone()

    if not row:
        return "Application not found."

    # -------------------------------------------------
    # ACCESS CONTROL
    # -------------------------------------------------

    if session.get("role") == "user":

        if row[1] != session.get(
            "username"
        ):
            return "Access denied."

    elif session.get("role") not in [
        "admin",
        "agency"
    ]:

        return "Access denied."

    cursor.execute("""
        SELECT doc_type,
               original_name
        FROM connection_documents
        WHERE application_id=%s
        ORDER BY id
    """, (
        application_id,
    ))

    documents = cursor.fetchall()

    application = {
        "application_id": row[0],
        "username": row[1],
        "name": row[2],
        "mobile": row[3],
        "email": row[4],
        "gas_brand": row[5],
        "process_type": row[6],
        "customer_type": row[7],
        "address": row[8],
        "id_type": row[9],
        "id_number": row[10],
        "status": row[11],
        "application_date": row[12],
        "documents": [
            {
                "type": document[0],
                "name": document[1]
            }
            for document in documents
        ]
    }

    return render_template(
        "my_connection.html",
        application=application
    )


# =========================================================
# ADMIN CONNECTIONS
# =========================================================

@app.route("/admin-connections")
def admin_connections():

    if session.get("role") != "admin":
        return redirect("/login")

    cursor.execute("""
        SELECT id,
               application_id,
               username,
               name,
               mobile,
               email,
               gas_brand,
               process,
               customer_type,
               address,
               id_type,
               id_number,
               status,
               created_at
        FROM connection_applications
        ORDER BY id DESC
    """)

    rows = cursor.fetchall()

    applications = []

    for row in rows:

        cursor.execute("""
            SELECT doc_type,
                   original_name
            FROM connection_documents
            WHERE application_id=%s
            ORDER BY id
        """, (
            row[1],
        ))

        documents = cursor.fetchall()

        applications.append({
            "id": row[0],
            "application_id": row[1],
            "username": row[2],
            "name": row[3],
            "mobile": row[4],
            "email": row[5],
            "gas_brand": row[6],
            "process_type": row[7],
            "customer_type": row[8],
            "address": row[9],
            "id_type": row[10],
            "id_number": row[11],
            "status": row[12],
            "application_date": row[13],
            "documents": [
                {
                    "type": document[0],
                    "name": document[1]
                }
                for document in documents
            ]
        })

    return render_template(
        "admin_connections.html",
        applications=applications
    )


# =========================================================
# VIEW CONNECTION DOCUMENT
# =========================================================

@app.route(
    "/connection-document/<application_id>/<path:doc_type>"
)
def connection_document(
    application_id,
    doc_type
):

    if session.get("role") not in [
        "admin",
        "user",
        "agency"
    ]:
        return redirect("/login")

    cursor.execute("""
        SELECT saved_name
        FROM connection_documents
        WHERE application_id=%s
        AND doc_type=%s
    """, (
        application_id,
        doc_type
    ))

    row = cursor.fetchone()

    if not row:
        return "Document not found."

    # -------------------------------------------------
    # USER ACCESS CONTROL
    # -------------------------------------------------

    if session.get("role") == "user":

        cursor.execute("""
            SELECT username
            FROM connection_applications
            WHERE application_id=%s
        """, (
            application_id,
        ))

        owner = cursor.fetchone()

        if not owner:
            return "Application not found."

        if owner[0] != session.get(
            "username"
        ):
            return "Access denied."

    return send_from_directory(
        app.config["UPLOAD_FOLDER"],
        row[0]
    )


# =========================================================
# ADMIN UPDATE CONNECTION STATUS
# =========================================================

@app.route(
    "/update-connection-status/<application_id>/<path:status>"
)
def update_connection_status(
    application_id,
    status
):

    if session.get("role") != "admin":
        return redirect("/login")

    allowed_statuses = [
        "Under Review",
        "Approved",
        "Rejected",
        "Documents Required",
        "Connection Completed"
    ]

    if status not in allowed_statuses:
        return "Invalid connection status."

    cursor.execute("""
        UPDATE connection_applications
        SET status=%s
        WHERE application_id=%s
    """, (
        status,
        application_id
    ))

    db.commit()

    return redirect(
        "/admin-connections"
    )


# =========================================================
# ADMIN VIEW SINGLE CONNECTION
# =========================================================

@app.route(
    "/admin-connection/<application_id>"
)
def admin_connection(
    application_id
):

    if session.get("role") != "admin":
        return redirect("/login")

    return redirect(
        "/my-connection/"
        + application_id
    )


# =========================================================
# ADMIN DELETE USER
# =========================================================

@app.route(
    "/admin-delete-user/<int:user_id>"
)
def admin_delete_user(
    user_id
):

    if session.get("role") != "admin":
        return redirect("/login")

    cursor.execute("""
        SELECT role
        FROM users
        WHERE id=%s
    """, (
        user_id,
    ))

    role_row = cursor.fetchone()

    if not role_row:
        return redirect(
            "/admin-dashboard"
        )

    if role_row[0] == "admin":

        return (
            "Admin account cannot be deleted."
        )

    cursor.execute("""
        DELETE FROM users
        WHERE id=%s
    """, (
        user_id,
    ))

    db.commit()

    return redirect(
        "/admin-dashboard"
    )


# =========================================================
# HEALTH CHECK
# =========================================================

@app.route("/health")
def health():

    try:

        cursor.execute(
            "SELECT 1"
        )

        cursor.fetchone()

        return (
            "LPG Management System "
            "is running successfully."
        )

    except mysql.connector.Error:

        return (
            "Database connection error."
        )


# =========================================================
# RUN APPLICATION
# =========================================================

if __name__ == "__main__":

    app.run(
        debug=False
    )

# Call run_safe_mysql_migration() from the existing application startup after DB configuration is ready
