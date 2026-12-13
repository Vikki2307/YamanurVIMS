

from flask import Flask, render_template, request, redirect, url_for, session, send_file
import os
import psycopg
from psycopg.rows import tuple_row
from pathlib import Path
from io import BytesIO
import uuid

from openpyxl import Workbook

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.platypus import (
    SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
)
from reportlab.lib.styles import getSampleStyleSheet

from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename


app = Flask(__name__)

app.secret_key = os.environ.get("VIMS_SECRET_KEY")

if not app.secret_key:
    raise RuntimeError("VIMS_SECRET_KEY is not configured")

app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("APP_ENV") == "production"

DATABASE_URL = os.environ.get("DATABASE_URL")
UPLOAD_FOLDER = Path(__file__).resolve().parent / "private_uploads"

ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}

app.config["UPLOAD_FOLDER"] = str(UPLOAD_FOLDER)
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024


# ========================================
# DATABASE CONNECTION
# ========================================

class CursorAdapter:
    """Keep the existing SQLite-style ? placeholders working with PostgreSQL."""
    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, query, params=()):
        self._cursor.execute(query.replace("?", "%s"), params)
        return self

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    @property
    def rowcount(self):
        return self._cursor.rowcount


class ConnectionAdapter:
    def __init__(self, connection):
        self._connection = connection

    def cursor(self):
        return CursorAdapter(self._connection.cursor())

    def execute(self, query, params=()):
        return CursorAdapter(self._connection.cursor()).execute(query, params)

    def commit(self):
        self._connection.commit()

    def close(self):
        self._connection.close()


def get_db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")
    connection = psycopg.connect(DATABASE_URL, row_factory=tuple_row)
    return ConnectionAdapter(connection)


# ========================================
# CITIZEN PHOTO FUNCTIONS
# ========================================

def allowed_photo(filename):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS
    )


def save_citizen_photo(file):

    if not file or not file.filename:
        return None

    if not allowed_photo(file.filename):
        raise ValueError(
            "Only JPG, JPEG, PNG and WEBP photos are allowed"
        )

    safe_original = secure_filename(file.filename)
    extension = safe_original.rsplit(".", 1)[1].lower()
    filename = f"{uuid.uuid4().hex}.{extension}"

    UPLOAD_FOLDER.mkdir(parents=True, exist_ok=True)
    file.save(UPLOAD_FOLDER / filename)

    return filename


def delete_citizen_photo(filename):

    if filename:
        safe_filename = Path(filename).name
        photo_path = UPLOAD_FOLDER / safe_filename

        if photo_path.is_file():
            photo_path.unlink()


# ========================================
# CREATE DATABASE AND TABLES
# ========================================

def create_database():
    """Verify that the already-migrated Supabase tables are available.

    This function deliberately does not create, clear, or modify tables.
    The six tables and their existing records were migrated separately.
    """
    conn = get_db()
    required_tables = [
        "citizens", "families", "family_members",
        "announcements", "complaints", "admins"
    ]
    missing = []
    for table in required_tables:
        result = conn.execute(
            "SELECT to_regclass(%s)", (f"public.{table}",)
        ).fetchone()
        if not result or result[0] is None:
            missing.append(table)
    conn.close()

    if missing:
        raise RuntimeError(
            "Missing Supabase tables: " + ", ".join(missing)
        )


# ========================================
# ADMIN LOGIN PROTECTION
# ========================================

@app.before_request
def require_login():

    allowed_routes = [
    "login",
    "setup_admin",
    "static",
    "public_home"
]

    if request.endpoint in allowed_routes:
        return

    conn = get_db()
    admin = conn.execute(
        "SELECT id FROM admins LIMIT 1"
    ).fetchone()
    conn.close()

    if admin is None:
        return redirect(url_for("setup_admin"))

    if "admin_id" not in session:
        return redirect(url_for("login"))


# ========================================
# FIRST ADMIN SETUP
# ========================================


@app.route("/admin/citizen-photo/<filename>")
def citizen_photo(filename):
    """Serve citizen photos only to authenticated administrators."""
    safe_filename = Path(filename).name
    if safe_filename != filename or not allowed_photo(safe_filename):
        return "Photo not found", 404

    photo_path = UPLOAD_FOLDER / safe_filename
    if not photo_path.is_file():
        return "Photo not found", 404

    return send_file(photo_path)

@app.route("/setup", methods=["GET", "POST"])
def setup_admin():

    conn = get_db()
    admin = conn.execute(
        "SELECT id FROM admins LIMIT 1"
    ).fetchone()
    conn.close()

    if admin:
        return redirect(url_for("login"))

    if request.method == "POST":

        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        if not username or not password:
            return "Username and password are required", 400

        if len(password) < 8:
            return "Password must contain at least 8 characters", 400

        password_hash = generate_password_hash(password)

        conn = get_db()

        try:
            conn.execute("""
                INSERT INTO admins (username, password_hash)
                VALUES (?, ?)
            """, (username, password_hash))

            conn.commit()

            admin_id = conn.execute(
                "SELECT id FROM admins WHERE username = ?",
                (username,)
            ).fetchone()[0]

        except psycopg.IntegrityError:
            conn.close()
            return "Username already exists", 400

        conn.close()

        session.clear()
        session["admin_id"] = admin_id

        return redirect(url_for("home"))

    return render_template("setup_admin.html")


# ========================================
# ADMIN LOGIN
# ========================================

@app.route("/login", methods=["GET", "POST"])
def login():

    if "admin_id" in session:
        return redirect(url_for("home"))

    if request.method == "POST":

        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        conn = get_db()

        admin = conn.execute("""
            SELECT id, password_hash
            FROM admins
            WHERE username = ?
        """, (username,)).fetchone()

        conn.close()

        if admin and check_password_hash(admin[1], password):
            session.clear()
            session["admin_id"] = admin[0]
            return redirect(url_for("home"))

        return render_template(
            "login.html",
            error="Invalid username or password"
        )

    return render_template("login.html")


# ========================================
# ADMIN LOGOUT
# ========================================

@app.route("/logout", methods=["POST"])
def logout():

    session.clear()
    return redirect(url_for("login"))


# ========================================
# DASHBOARD
# ========================================


@app.route("/public")
def public_home():

    conn = get_db()

    announcements = conn.execute(
        "SELECT title FROM announcements ORDER BY id DESC LIMIT 10"
    ).fetchall()

    family_count = conn.execute(
        "SELECT COUNT(*) FROM families"
    ).fetchone()[0]

    population = conn.execute("""
        SELECT
            (SELECT COUNT(*) FROM families) +
            (SELECT COUNT(*) FROM family_members)
    """).fetchone()[0]

    conn.close()

    return render_template(
        "public_home.html",
        announcements=announcements,
        family_count=family_count,
        population=population
    )

@app.route("/")
def home():

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT
            f.id,
            f.family_name,
            f.family_head,
            (
                SELECT COUNT(*)
                FROM family_members fm
                WHERE fm.family_id = f.id
            ) + 1 AS total_members
        FROM families f
        ORDER BY f.id ASC
    """)

    family_list = cursor.fetchall()

    # Total population = all family heads + all additional members

    citizens = cursor.execute("""
        SELECT
            (SELECT COUNT(*) FROM families) +
            (SELECT COUNT(*) FROM family_members)
    """).fetchone()[0]

    families = len(family_list)

    announcements = cursor.execute(
        "SELECT COUNT(*) FROM announcements"
    ).fetchone()[0]

    complaints = cursor.execute(
        "SELECT COUNT(*) FROM complaints"
    ).fetchone()[0]

    conn.close()

    return render_template(
        "index.html",
        citizens=citizens,
        families=families,
        announcements=announcements,
        complaints=complaints,
        family_list=family_list
    )


# ========================================
# ADD CITIZEN - LEGACY RECORDS
# ========================================

@app.route("/add_citizen", methods=["GET", "POST"])
def add_citizen():

    if request.method == "POST":

        name = request.form.get("name", "").strip()
        father_name = request.form.get("father_name", "").strip()
        age = request.form.get("age", type=int)
        gender = request.form.get("gender", "").strip()
        phone = request.form.get("phone", "").strip()
        house_number = request.form.get("house_number", "").strip()
        address = request.form.get("address", "").strip()
        family_id = request.form.get("family_id", type=int)

        if not name:
            return "Citizen name is required", 400

        if not family_id:
            return "Please select a family", 400

        conn = get_db()
        cursor = conn.cursor()

        family = cursor.execute(
            "SELECT id FROM families WHERE id = ?",
            (family_id,)
        ).fetchone()

        if not family:
            conn.close()
            return "Selected family not found", 400

        try:
            photo = save_citizen_photo(
                request.files.get("photo")
            )
        except ValueError as error:
            conn.close()
            return str(error), 400

        cursor.execute("""
            INSERT INTO citizens
            (
                name, father_name, age, gender, phone,
                house_number, address, photo, family_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            name, father_name, age, gender, phone,
            house_number, address, photo, family_id
        ))

        conn.commit()
        conn.close()

        return redirect(url_for("citizens"))

    conn = get_db()

    families = conn.execute("""
        SELECT id, family_name
        FROM families
        ORDER BY family_name ASC
    """).fetchall()

    conn.close()

    return render_template(
        "add_citizen.html",
        families=families
    )


# ========================================
# CITIZENS LIST - FAMILY HEADS + MEMBERS
# ========================================

@app.route("/citizens")
def citizens():

    search = request.args.get("search", "").strip()

    conn = get_db()
    cursor = conn.cursor()

    # Family heads and additional members are combined.
    # The first 9 fields are kept in a consistent order.
    # Fields 9, 10 and 11 identify the record type and real ID.

    query = """
        SELECT
            (2000000000 + f.id) AS display_id,
            f.family_head AS name,
            'Head' AS relationship,
            f.head_age AS age,
            f.head_gender AS gender,
            f.head_phone AS phone,
            f.family_name AS family_name,
            f.address AS address,
            NULL AS photo,
            'head' AS record_type,
            f.id AS family_id,
            f.id AS real_id
        FROM families f

        UNION ALL

        SELECT
            (1000000000 + fm.id) AS display_id,
            fm.member_name AS name,
            fm.relationship AS relationship,
            fm.age AS age,
            fm.gender AS gender,
            fm.phone AS phone,
            f.family_name AS family_name,
            f.address AS address,
            NULL AS photo,
            'member' AS record_type,
            f.id AS family_id,
            fm.id AS real_id
        FROM family_members fm
        JOIN families f ON f.id = fm.family_id
    """

    params = []

    if search:

        query = """
            SELECT * FROM (
        """ + query + """
            ) AS combined_citizens
            WHERE name ILIKE ?
               OR phone ILIKE ?
               OR family_name ILIKE ?
               OR CAST(display_id AS TEXT) LIKE ?
            ORDER BY family_id ASC, record_type DESC, name ASC
        """

        params = [
            f"%{search}%",
            f"%{search}%",
            f"%{search}%",
            f"%{search}%"
        ]

    else:

        query = """
            SELECT * FROM (
        """ + query + """
            ) AS combined_citizens
            ORDER BY family_id ASC, record_type DESC, name ASC
        """

    cursor.execute(query, params)
    citizen_list = cursor.fetchall()

    conn.close()

    return render_template(
        "citizens.html",
        citizens=citizen_list,
        search=search
    )


# ========================================
# EDIT FAMILY HEAD
# ========================================

@app.route("/edit_family_head/<int:family_id>", methods=["GET", "POST"])
def edit_family_head(family_id):

    conn = get_db()
    cursor = conn.cursor()

    family = cursor.execute("""
        SELECT id, family_name, family_head, address,
               head_age, head_gender, head_phone
        FROM families
        WHERE id = ?
    """, (family_id,)).fetchone()

    if family is None:
        conn.close()
        return "Family not found", 404

    if request.method == "POST":

        family_head = request.form.get(
            "family_head", ""
        ).strip()

        address = request.form.get(
            "address", ""
        ).strip()

        age_raw = request.form.get("head_age", "").strip()
        gender = request.form.get("head_gender", "").strip()
        phone = request.form.get("head_phone", "").strip()

        if not family_head:
            conn.close()
            return "Family head name is required", 400

        try:
            age = int(age_raw) if age_raw else None
        except ValueError:
            conn.close()
            return "Age must be a number", 400

        cursor.execute("""
            UPDATE families
            SET family_head = ?,
                address = ?,
                head_age = ?,
                head_gender = ?,
                head_phone = ?
            WHERE id = ?
        """, (
            family_head, address, age, gender, phone, family_id
        ))

        conn.commit()
        conn.close()

        return redirect(url_for("citizens"))

    conn.close()

    return render_template(
        "edit_family_head.html",
        family=family
    )


# ========================================
# EDIT LEGACY CITIZEN
# ========================================

@app.route("/edit_citizen/<int:citizen_id>", methods=["GET", "POST"])
def edit_citizen(citizen_id):

    conn = get_db()
    cursor = conn.cursor()

    existing = cursor.execute(
        "SELECT photo FROM citizens WHERE id = ?",
        (citizen_id,)
    ).fetchone()

    if existing is None:
        conn.close()
        return "Citizen not found", 404

    old_photo = existing[0]

    if request.method == "POST":

        name = request.form.get("name", "").strip()
        father_name = request.form.get("father_name", "").strip()
        age = request.form.get("age", type=int)
        gender = request.form.get("gender", "").strip()
        phone = request.form.get("phone", "").strip()
        house_number = request.form.get("house_number", "").strip()
        address = request.form.get("address", "").strip()

        if not name:
            conn.close()
            return "Citizen name is required", 400

        try:
            new_photo = save_citizen_photo(
                request.files.get("photo")
            )
        except ValueError as error:
            conn.close()
            return str(error), 400

        photo_to_save = new_photo if new_photo else old_photo

        cursor.execute("""
            UPDATE citizens
            SET name = ?, father_name = ?, age = ?,
                gender = ?, phone = ?, house_number = ?,
                address = ?, photo = ?
            WHERE id = ?
        """, (
            name, father_name, age, gender, phone,
            house_number, address, photo_to_save, citizen_id
        ))

        conn.commit()
        conn.close()

        if new_photo and old_photo:
            delete_citizen_photo(old_photo)

        return redirect(url_for("citizens"))

    citizen = cursor.execute("""
        SELECT id, name, father_name, age, gender,
               phone, house_number, address, photo
        FROM citizens
        WHERE id = ?
    """, (citizen_id,)).fetchone()

    conn.close()

    return render_template(
        "edit_citizen.html",
        citizen=citizen
    )


# ========================================
# DELETE LEGACY CITIZEN
# ========================================

@app.route("/delete_citizen/<int:citizen_id>", methods=["POST"])
def delete_citizen(citizen_id):

    conn = get_db()
    cursor = conn.cursor()

    citizen = cursor.execute(
        "SELECT photo FROM citizens WHERE id = ?",
        (citizen_id,)
    ).fetchone()

    if citizen is None:
        conn.close()
        return "Citizen not found", 404

    cursor.execute(
        "DELETE FROM citizens WHERE id = ?",
        (citizen_id,)
    )

    conn.commit()
    conn.close()

    if citizen[0]:
        delete_citizen_photo(citizen[0])

    return redirect(url_for("citizens"))


# ========================================
# FAMILY DETAILS
# ========================================

@app.route("/family_details/<int:family_id>")
def family_details(family_id):

    conn = get_db()
    cursor = conn.cursor()

    family = cursor.execute("""
        SELECT id, family_name, family_head, address,
               head_age, head_gender, head_phone
        FROM families
        WHERE id = ?
    """, (family_id,)).fetchone()

    if family is None:
        conn.close()
        return "Family not found", 404

    members = cursor.execute("""
        SELECT id, member_name, relationship, age, gender, phone
        FROM family_members
        WHERE family_id = ?
        ORDER BY id
    """, (family_id,)).fetchall()

    conn.close()

    return render_template(
        "family_details.html",
        family=family,
        members=members
    )


# ========================================
# EDIT FAMILY MEMBER
# ========================================

@app.route("/edit_family_member/<int:member_id>", methods=["GET", "POST"])
def edit_family_member(member_id):

    conn = get_db()
    cursor = conn.cursor()

    if request.method == "POST":

        member_name = request.form.get(
            "member_name", ""
        ).strip()

        relationship = request.form.get(
            "relationship", ""
        ).strip()

        age_raw = request.form.get("age", "").strip()
        gender = request.form.get("gender", "").strip()
        phone = request.form.get("phone", "").strip()

        if not member_name or not relationship:
            conn.close()
            return "Member name and relationship are required", 400

        try:
            age = int(age_raw) if age_raw else None
        except ValueError:
            conn.close()
            return "Age must be a number", 400

        result = cursor.execute("""
            SELECT family_id
            FROM family_members
            WHERE id = ?
        """, (member_id,)).fetchone()

        if result is None:
            conn.close()
            return "Family member not found", 404

        family_id = result[0]

        cursor.execute("""
            UPDATE family_members
            SET member_name = ?, relationship = ?,
                age = ?, gender = ?, phone = ?
            WHERE id = ?
        """, (
            member_name, relationship, age,
            gender, phone, member_id
        ))

        conn.commit()
        conn.close()

        return redirect(url_for(
            "family_details",
            family_id=family_id
        ))

    member = cursor.execute("""
        SELECT id, member_name, relationship, age,
               gender, phone, family_id
        FROM family_members
        WHERE id = ?
    """, (member_id,)).fetchone()

    conn.close()

    if member is None:
        return "Family member not found", 404

    return render_template(
        "edit_family_member.html",
        member=member
    )


# ========================================
# DELETE FAMILY MEMBER
# ========================================

@app.route("/delete_family_member/<int:member_id>", methods=["POST"])
def delete_family_member(member_id):

    conn = get_db()
    cursor = conn.cursor()

    member = cursor.execute("""
        SELECT family_id
        FROM family_members
        WHERE id = ?
    """, (member_id,)).fetchone()

    if member is None:
        conn.close()
        return "Family member not found", 404

    family_id = member[0]

    cursor.execute(
        "DELETE FROM family_members WHERE id = ?",
        (member_id,)
    )

    conn.commit()
    conn.close()

    return redirect(url_for(
        "family_details",
        family_id=family_id
    ))


# ========================================
# FAMILIES LIST WITH TOTAL POPULATION
# ========================================

@app.route("/families")
def families():

    conn = get_db()

    family_list = conn.execute("""
        SELECT
            f.id,
            f.family_name,
            f.family_head,
            f.address,
            (
                SELECT COUNT(*)
                FROM family_members fm
                WHERE fm.family_id = f.id
            ) + 1 AS member_count
        FROM families f
        ORDER BY f.id DESC
    """).fetchall()

    conn.close()

    return render_template(
        "families.html",
        families=family_list
    )


# ========================================
# ADD FAMILY
# ========================================

@app.route("/add_family", methods=["GET", "POST"])
def add_family():

    if request.method == "POST":

        family_name = request.form.get(
            "family_name", ""
        ).strip()

        family_head = request.form.get(
            "family_head", ""
        ).strip()

        address = request.form.get(
            "address", ""
        ).strip()

        age_raw = request.form.get("head_age", "").strip()
        gender = request.form.get("head_gender", "").strip()
        phone = request.form.get("head_phone", "").strip()

        if not family_name or not family_head or not address:
            return "Family name, head name and address are required", 400

        try:
            head_age = int(age_raw) if age_raw else None
        except ValueError:
            return "Family head age must be a number", 400

        conn = get_db()

        conn.execute("""
            INSERT INTO families
            (
                family_name, family_head, address,
                head_age, head_gender, head_phone
            )
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            family_name, family_head, address,
            head_age, gender, phone
        ))

        conn.commit()
        conn.close()

        return redirect(url_for("families"))

    return render_template("add_family.html")


# ========================================
# DELETE FULL FAMILY
# ========================================

@app.route("/delete_family/<int:family_id>", methods=["POST"])
def delete_family(family_id):

    conn = get_db()
    cursor = conn.cursor()

    family = cursor.execute(
        "SELECT id FROM families WHERE id = ?",
        (family_id,)
    ).fetchone()

    if family is None:
        conn.close()
        return "Family not found", 404

    cursor.execute(
        "DELETE FROM family_members WHERE family_id = ?",
        (family_id,)
    )

    # Preserve old citizen records

    cursor.execute("""
        UPDATE citizens
        SET family_id = NULL
        WHERE family_id = ?
    """, (family_id,))

    cursor.execute(
        "DELETE FROM families WHERE id = ?",
        (family_id,)
    )

    conn.commit()
    conn.close()

    return redirect(url_for("families"))


# ========================================
# ADD FAMILY MEMBER
# ========================================

@app.route("/add_family_member", methods=["GET", "POST"])
def add_family_member():

    conn = get_db()
    cursor = conn.cursor()

    if request.method == "POST":

        family_id = request.form.get("family_id", type=int)

        member_name = request.form.get(
            "member_name", ""
        ).strip()

        relationship = request.form.get(
            "relationship", ""
        ).strip()

        age_raw = request.form.get("age", "").strip()
        gender = request.form.get("gender", "").strip()
        phone = request.form.get("phone", "").strip()

        if not family_id or not member_name or not relationship:
            conn.close()
            return "Family, member name and relationship are required", 400

        family = cursor.execute(
            "SELECT id FROM families WHERE id = ?",
            (family_id,)
        ).fetchone()

        if family is None:
            conn.close()
            return "Selected family not found", 400

        try:
            age = int(age_raw) if age_raw else None
        except ValueError:
            conn.close()
            return "Age must be a number", 400

        cursor.execute("""
            INSERT INTO family_members
            (family_id, member_name, relationship, age, gender, phone)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            family_id, member_name, relationship,
            age, gender, phone
        ))

        conn.commit()
        conn.close()

        return redirect(url_for("families"))

    family_list = cursor.execute("""
        SELECT id, family_name, family_head
        FROM families
        ORDER BY family_name
    """).fetchall()

    conn.close()

    return render_template(
        "add_family_member.html",
        families=family_list
    )


# ========================================
# ANNOUNCEMENTS LIST
# ========================================

@app.route("/announcements")
def announcements():

    conn = get_db()

    announcement_list = conn.execute("""
        SELECT id, title
        FROM announcements
        ORDER BY id DESC
    """).fetchall()

    conn.close()

    return render_template(
        "announcements.html",
        announcements=announcement_list
    )


# ========================================
# ADD ANNOUNCEMENT
# ========================================

@app.route("/add_announcement", methods=["GET", "POST"])
def add_announcement():

    if request.method == "POST":

        title = request.form.get("title", "").strip()

        if not title:
            return "Announcement title is required", 400

        conn = get_db()
        conn.execute(
            "INSERT INTO announcements (title) VALUES (?)",
            (title,)
        )
        conn.commit()
        conn.close()

        return redirect(url_for("announcements"))

    return render_template("add_announcement.html")


# ========================================
# DELETE ANNOUNCEMENT
# ========================================

@app.route("/delete_announcement/<int:announcement_id>", methods=["POST"])
def delete_announcement(announcement_id):

    conn = get_db()
    conn.execute(
        "DELETE FROM announcements WHERE id = ?",
        (announcement_id,)
    )
    conn.commit()
    conn.close()

    return redirect(url_for("announcements"))


# ========================================
# COMPLAINTS LIST
# ========================================

@app.route("/complaints")
def complaints():

    conn = get_db()

    complaint_list = conn.execute("""
        SELECT id, subject
        FROM complaints
        ORDER BY id DESC
    """).fetchall()

    conn.close()

    return render_template(
        "complaints.html",
        complaints=complaint_list
    )


# ========================================
# ADD COMPLAINT
# ========================================

@app.route("/add_complaint", methods=["GET", "POST"])
def add_complaint():

    if request.method == "POST":

        subject = request.form.get("subject", "").strip()

        if not subject:
            return "Complaint subject is required", 400

        conn = get_db()
        conn.execute(
            "INSERT INTO complaints (subject) VALUES (?)",
            (subject,)
        )
        conn.commit()
        conn.close()

        return redirect(url_for("complaints"))

    return render_template("add_complaint.html")


# ========================================
# DELETE COMPLAINT
# ========================================

@app.route("/delete_complaint/<int:complaint_id>", methods=["POST"])
def delete_complaint(complaint_id):

    conn = get_db()
    conn.execute(
        "DELETE FROM complaints WHERE id = ?",
        (complaint_id,)
    )
    conn.commit()
    conn.close()

    return redirect(url_for("complaints"))


# ========================================
# EXPORT CITIZENS TO EXCEL
# FAMILY HEADS + FAMILY MEMBERS
# ========================================

@app.route("/export_citizens")
def export_citizens():

    conn = get_db()

    citizens_data = conn.execute("""
        SELECT f.family_head, 'Head', f.head_age,
               f.head_gender, f.head_phone,
               f.family_name, f.address
        FROM families f

        UNION ALL

        SELECT fm.member_name, fm.relationship, fm.age,
               fm.gender, fm.phone,
               f.family_name, f.address
        FROM family_members fm
        JOIN families f ON f.id = fm.family_id

        ORDER BY 6, 1
    """).fetchall()

    conn.close()

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Village Citizens"

    sheet.append([
        "Name",
        "Relationship",
        "Age",
        "Gender",
        "Phone",
        "Family Name",
        "Address"
    ])

    for citizen in citizens_data:
        sheet.append(list(citizen))

    widths = [22, 18, 10, 14, 18, 22, 30]

    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[
            chr(64 + index)
        ].width = width

    output = BytesIO()
    workbook.save(output)
    output.seek(0)

    return send_file(
        output,
        as_attachment=True,
        download_name="Yamanur_Village_Citizens.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )


# ========================================
# EXPORT CITIZENS TO PDF
# FAMILY HEADS + FAMILY MEMBERS
# ========================================

@app.route("/export_citizens_pdf")
def export_citizens_pdf():

    conn = get_db()

    citizens_data = conn.execute("""
        SELECT f.family_head, 'Head', f.head_age,
               f.head_gender, f.head_phone,
               f.family_name, f.address
        FROM families f

        UNION ALL

        SELECT fm.member_name, fm.relationship, fm.age,
               fm.gender, fm.phone,
               f.family_name, f.address
        FROM family_members fm
        JOIN families f ON f.id = fm.family_id

        ORDER BY 6, 1
    """).fetchall()

    conn.close()

    output = BytesIO()

    pdf = SimpleDocTemplate(
        output,
        pagesize=landscape(A4),
        rightMargin=25,
        leftMargin=25,
        topMargin=30,
        bottomMargin=30
    )

    styles = getSampleStyleSheet()
    elements = []

    elements.append(
        Paragraph(
            "Yamanur Village - Citizens List",
            styles["Title"]
        )
    )

    elements.append(Spacer(1, 20))

    data = [[
        "Name",
        "Relationship",
        "Age",
        "Gender",
        "Phone",
        "Family",
        "Address"
    ]]

    for citizen in citizens_data:
        data.append([
            str(value) if value is not None else ""
            for value in citizen
        ])

    table = Table(
        data,
        repeatRows=1,
        colWidths=[100, 75, 35, 55, 85, 85, 150]
    )

    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1),
         [colors.white, colors.HexColor("#eff6ff")]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 6),
    ]))

    elements.append(table)
    pdf.build(elements)
    output.seek(0)

    return send_file(
        output,
        as_attachment=True,
        download_name="Yamanur_Village_Citizens.pdf",
        mimetype="application/pdf"
    )


# ========================================
# RUN VIMS PROJECT LOCALLY
# ========================================

if __name__ == "__main__":
    UPLOAD_FOLDER.mkdir(parents=True, exist_ok=True)
    create_database()
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000)),
        debug=False
    )
