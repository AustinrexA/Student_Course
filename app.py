import os
import json
import hmac
import hashlib
import base64
import io
import mimetypes
import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, render_template, request, redirect, url_for, session, flash, abort, jsonify, send_file, Response
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import or_, and_, inspect, text, func, case
from sqlalchemy.orm import defer, joinedload
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

load_dotenv()
ROOT = Path(__file__).resolve().parent
UPLOAD_FOLDER = ROOT / "static" / "uploads"
UPLOAD_FOLDER.mkdir(parents=True, exist_ok=True)
PRIVATE_MEDIA_FOLDER = ROOT / "private_media"
PRIVATE_MEDIA_FOLDER.mkdir(parents=True, exist_ok=True)
INTRO_VIDEO_FILES = {
    "intro-1": "20261201045115536891_Recording_2025-03-28_110747.mp4",
    "intro-2": "20261202105309137463_Recording_2025-03-28_111349.mp4",
}
ALLOWED_IMAGES = {"png", "jpg", "jpeg", "webp"}
ALLOWED_VIDEOS = {"mp4", "webm", "mov", "m4v"}

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "development-only-change-me")
db_url = os.getenv("DATABASE_URL", "").strip()
if not db_url:
    raise RuntimeError("DATABASE_URL is missing. Add your Neon PostgreSQL connection string to .env.")
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql+psycopg2://", 1)
elif db_url.startswith("postgresql://"):
    db_url = db_url.replace("postgresql://", "postgresql+psycopg2://", 1)
app.config.update(
    SQLALCHEMY_DATABASE_URI=db_url,
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    SQLALCHEMY_ENGINE_OPTIONS={
        "pool_pre_ping": True,
        "pool_recycle": 300,
        "pool_size": 5,
        "max_overflow": 5,
        "pool_timeout": 20,
    },
    MAX_CONTENT_LENGTH=600 * 1024 * 1024,
    UPLOAD_FOLDER=str(UPLOAD_FOLDER),
)
db = SQLAlchemy(app)

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(180), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default="student", server_default="student")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    profile_completed = db.Column(db.Boolean, nullable=False, default=False, server_default="false")
    email_verified = db.Column(db.Boolean, nullable=False, default=False, server_default="false")
    course_access_mode = db.Column(db.String(20), nullable=False, default="all", server_default="all")

class Course(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(220), nullable=False, index=True)
    subtitle = db.Column(db.String(300), default="")
    description = db.Column(db.Text, nullable=False)
    category = db.Column(db.String(100), nullable=False, index=True)
    subcategory = db.Column(db.String(100), default="")
    level = db.Column(db.String(30), default="Beginner")
    language = db.Column(db.String(50), default="English")
    price = db.Column(db.Numeric(10,2), default=0)
    discount_price = db.Column(db.Numeric(10,2), nullable=True)
    # JSON mapping of duration in months to INR price, e.g. {"1":999,"2":1799,"3":2499,"6":4499}
    duration_prices = db.Column(db.Text, nullable=False, default="{}")
    thumbnail = db.Column(db.String(500), default="")
    promo_video = db.Column(db.String(500), default="")
    # Uploaded course media is persisted in PostgreSQL BYTEA, not Render's ephemeral disk.
    thumbnail_data = db.Column(db.LargeBinary, nullable=True)
    thumbnail_mimetype = db.Column(db.String(100), default="")
    promo_video_data = db.Column(db.LargeBinary, nullable=True)
    promo_video_mimetype = db.Column(db.String(100), default="")
    instructor_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    instructor_bio = db.Column(db.Text, default="")
    requirements = db.Column(db.Text, default="")
    target_audience = db.Column(db.Text, default="")
    learning_outcomes = db.Column(db.Text, default="[]")
    status = db.Column(db.String(20), default="draft", index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    instructor = db.relationship("User", backref="courses")
    sections = db.relationship("CourseSection", backref="course", cascade="all, delete-orphan", order_by="CourseSection.position")
    enrollments = db.relationship("Enrollment", backref="course", cascade="all, delete-orphan")
    reviews = db.relationship("CourseReview", backref="course", cascade="all, delete-orphan")

    @property
    def lessons_count(self):
        return sum(len(section.lessons) for section in self.sections)

    @property
    def duration_minutes(self):
        return sum(lesson.duration_minutes or 0 for section in self.sections for lesson in section.lessons)

    @property
    def rating(self):
        ratings = [r.rating for r in self.reviews]
        return round(sum(ratings) / len(ratings), 1) if ratings else 4.7

    @property
    def current_price(self):
        return self.discount_price if self.discount_price is not None else self.price

    @property
    def duration_price_map(self):
        try:
            raw = json.loads(self.duration_prices or "{}")
            return {str(k): Decimal(str(v)) for k, v in raw.items()
                    if str(k) in {"1", "2", "3", "6"} and v is not None and Decimal(str(v)) >= 0}
        except (ValueError, TypeError, json.JSONDecodeError):
            return {}

    def price_for_duration(self, months):
        prices = self.duration_price_map
        return prices.get(str(months), self.current_price or Decimal("0"))

    @property
    def student_count(self):
        return len(self.enrollments)

    @property
    def outcomes(self):
        try:
            return json.loads(self.learning_outcomes or "[]")
        except (TypeError, ValueError):
            return []

class StudentCourseAccess(db.Model):
    __tablename__ = "student_course_access"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    course_id = db.Column(db.Integer, db.ForeignKey("course.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint("user_id", "course_id", name="uq_student_course_access"),)


class CourseSection(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    course_id = db.Column(db.Integer, db.ForeignKey("course.id"), nullable=False)
    title = db.Column(db.String(220), nullable=False)
    position = db.Column(db.Integer, default=0)
    lessons = db.relationship("CourseLesson", backref="section", cascade="all, delete-orphan", order_by="CourseLesson.position")

class CourseLesson(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    section_id = db.Column(db.Integer, db.ForeignKey("course_section.id"), nullable=False)
    title = db.Column(db.String(220), nullable=False)
    lesson_type = db.Column(db.String(20), default="video")
    content = db.Column(db.Text, default="")
    video_url = db.Column(db.String(500), default="")
    resource_url = db.Column(db.String(500), default="")
    duration_minutes = db.Column(db.Integer, default=0)
    is_preview = db.Column(db.Boolean, default=False)
    position = db.Column(db.Integer, default=0)
    progress_rows = db.relationship("LessonProgress", backref="lesson", cascade="all, delete-orphan")

class Enrollment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    course_id = db.Column(db.Integer, db.ForeignKey("course.id"), nullable=False)
    enrolled_at = db.Column(db.DateTime, default=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint("user_id", "course_id", name="uq_enrollment_user_course"),)
    student = db.relationship("User", backref="enrollments")

class PurchaseOrder(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    razorpay_order_id = db.Column(db.String(100), unique=True, nullable=True, index=True)
    razorpay_payment_id = db.Column(db.String(100), unique=True, nullable=True)
    amount_paise = db.Column(db.Integer, nullable=False)
    currency = db.Column(db.String(8), default="INR", nullable=False)
    status = db.Column(db.String(20), default="created", nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    paid_at = db.Column(db.DateTime, nullable=True)
    items = db.relationship("PurchaseOrderItem", backref="order", cascade="all, delete-orphan")

class PurchaseOrderItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("purchase_order.id"), nullable=False)
    course_id = db.Column(db.Integer, db.ForeignKey("course.id"), nullable=False)
    course_title = db.Column(db.String(220), nullable=False)
    unit_price = db.Column(db.Numeric(10, 2), nullable=False)
    duration_months = db.Column(db.Integer, nullable=False, default=1, server_default="1")

class UserActivity(db.Model):
    __tablename__ = "user_activity"
    id = db.Column(db.BigInteger, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    event_type = db.Column(db.String(50), nullable=False, index=True)
    entity_type = db.Column(db.String(40), nullable=True)
    entity_id = db.Column(db.String(80), nullable=True)
    description = db.Column(db.String(500), nullable=False)
    details = db.Column(db.Text, nullable=False, default="{}")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    user = db.relationship("User", backref=db.backref("activity_events", lazy="dynamic"))


class VideoViewLimit(db.Model):
    __tablename__ = "video_view_limit"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    video_key = db.Column(db.String(100), nullable=False)
    video_title = db.Column(db.String(220), nullable=False)
    play_count = db.Column(db.Integer, nullable=False, default=0)
    last_played_at = db.Column(db.DateTime, nullable=True)
    user = db.relationship("User")
    __table_args__ = (db.UniqueConstraint("user_id", "video_key", name="uq_video_view_user_video"),)


class LessonProgress(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    lesson_id = db.Column(db.Integer, db.ForeignKey("course_lesson.id"), nullable=False)
    completed_at = db.Column(db.DateTime, default=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint("user_id", "lesson_id", name="uq_progress_user_lesson"),)

class CourseReview(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    course_id = db.Column(db.Integer, db.ForeignKey("course.id"), nullable=False)
    rating = db.Column(db.Integer, nullable=False)
    review = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    student = db.relationship("User")


# --- Student onboarding module ---
import secrets, string, smtplib, imaplib, email as email_lib, re, time
from email.message import EmailMessage
from email.header import decode_header, make_header
from datetime import timedelta
from sqlalchemy import LargeBinary

# Added with db.create_all(); legacy user columns are added by migrate_onboarding_schema().
class Testimonial(db.Model):
    __tablename__ = "testimonial"
    id = db.Column(db.Integer, primary_key=True)
    testimonial_type = db.Column(db.String(20), nullable=False)  # "video" or "text"
    person_name = db.Column(db.String(160), nullable=False)
    designation = db.Column(db.String(160), default="")
    message = db.Column(db.Text, default="")
    video_path = db.Column(db.String(500), default="")
    cover_image_path = db.Column(db.String(500), default="")
    is_published = db.Column(db.Boolean, nullable=False, default=True, server_default="true")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class StudentFeedbackPoster(db.Model):
    __tablename__ = "student_feedback_poster"
    id = db.Column(db.Integer, primary_key=True)
    image_path = db.Column(db.String(500), nullable=False)
    title = db.Column(db.String(180), default="Student feedback")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class StudentEnquiry(db.Model):
    __tablename__ = "student_enquiry"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    email = db.Column(db.String(180), nullable=False, index=True)
    phone = db.Column(db.String(40), default="")
    interested_course = db.Column(db.String(220), default="")
    source_email_uid = db.Column(db.String(180), unique=True, nullable=True)
    status = db.Column(db.String(30), default="new", nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class StudentInvitation(db.Model):
    __tablename__ = "student_invitation"
    id = db.Column(db.Integer, primary_key=True)
    enquiry_id = db.Column(db.Integer, db.ForeignKey("student_enquiry.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    token_hash = db.Column(db.String(64), unique=True, nullable=False, index=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    enquiry = db.relationship("StudentEnquiry")
    user = db.relationship("User")

class StudentProfile(db.Model):
    __tablename__ = "student_profile"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), unique=True, nullable=False)
    enquiry_source = db.Column(db.String(60), nullable=False)
    qualification = db.Column(db.String(80), nullable=False)
    experience = db.Column(db.String(40), nullable=False)
    cv_filename = db.Column(db.String(255), nullable=False)
    cv_content_type = db.Column(db.String(120), nullable=False)
    cv_data = db.Column(db.LargeBinary, nullable=False)
    submitted_at = db.Column(db.DateTime, default=datetime.utcnow)
    user = db.relationship("User")

class StudentOtp(db.Model):
    __tablename__ = "student_otp"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    otp_hash = db.Column(db.String(64), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    attempts = db.Column(db.Integer, default=0)
    consumed_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

def send_company_email(to_email, subject, body):
    host = os.getenv("SMTP_HOST", "").strip()
    port = int(os.getenv("SMTP_PORT", "587"))
    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    sender = os.getenv("SMTP_FROM", username).strip()
    if not all([host, username, password, sender]):
        raise RuntimeError("SMTP is not configured. Set SMTP_HOST, SMTP_USERNAME, SMTP_PASSWORD and SMTP_FROM.")
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, sender, to_email
    msg.set_content(body)
    with smtplib.SMTP(host, port, timeout=25) as server:
        server.ehlo()
        if os.getenv("SMTP_STARTTLS", "true").lower() == "true":
            server.starttls()
            server.ehlo()
        server.login(username, password)
        server.send_message(msg)

def make_token():
    raw = secrets.token_urlsafe(40)
    return raw, hashlib.sha256(raw.encode()).hexdigest()

def migrate_onboarding_schema():
    inspector = inspect(db.engine)
    if "user" in inspector.get_table_names():
        cols = {c["name"] for c in inspector.get_columns("user")}
        if "profile_completed" not in cols:
            db.session.execute(text('ALTER TABLE "user" ADD COLUMN profile_completed BOOLEAN NOT NULL DEFAULT FALSE'))
        if "email_verified" not in cols:
            db.session.execute(text('ALTER TABLE "user" ADD COLUMN email_verified BOOLEAN NOT NULL DEFAULT FALSE'))

        # Reconcile every student account against an actual completed profile.
        # A student is complete only when a StudentProfile row (including CV data) exists.
        # This also repairs accounts incorrectly marked complete by an earlier migration.
        if "student_profile" in inspect(db.engine).get_table_names():
            db.session.execute(text("""
                UPDATE "user" AS u
                SET profile_completed = EXISTS (
                    SELECT 1 FROM student_profile AS sp WHERE sp.user_id = u.id
                )
                WHERE u.role = 'student'
            """))
        db.session.commit()

def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user():
            return redirect(url_for("login", next=request.path))
        return fn(*args, **kwargs)
    return wrapper

def roles_required(*roles):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = current_user()
            if not user:
                return redirect(url_for("login", next=request.path))
            if user.role not in roles:
                abort(403)
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def profile_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = current_user()
        if not user:
            return redirect(url_for("login", next=request.path))
        if user.role == "student" and not getattr(user, "profile_completed", False):
            return redirect(url_for("profile_incomplete"))
        return fn(*args, **kwargs)
    return wrapper

@app.route("/admin/student/<int:student_id>/course-access", methods=["POST"])
@roles_required("admin")
def update_student_course_access(student_id):
    student = User.query.filter_by(id=student_id, role="student").first_or_404()
    selected_ids = set()
    for raw_id in request.form.getlist("course_ids"):
        try:
            selected_ids.add(int(raw_id))
        except (TypeError, ValueError):
            pass
    published_ids = {row[0] for row in db.session.query(Course.id).filter_by(status="published").all()}
    selected_ids &= published_ids
    StudentCourseAccess.query.filter_by(user_id=student.id).delete(synchronize_session=False)
    for course_id in selected_ids:
        db.session.add(StudentCourseAccess(user_id=student.id, course_id=course_id))
    student.course_access_mode = "selected" if request.form.get("access_mode") == "selected" else "all"
    db.session.commit()
    flash(f"Course visibility updated for {student.name}.", "success")
    return redirect(url_for("user_activity", manage=student.id))


@app.route("/admin/student/<int:student_id>/delete", methods=["POST"])
@roles_required("admin")
def delete_student(student_id):
    student = User.query.filter_by(id=student_id, role="student").first_or_404()
    if request.form.get("confirm_delete") != "yes":
        abort(400)
    uid = student.id
    # Keep historical enquiry rows. Delete account-owned profile, activity, progress,
    # access rules, enrolments and purchase/payment records for this student.
    order_ids = [row[0] for row in db.session.query(PurchaseOrder.id).filter_by(user_id=uid).all()]
    if order_ids:
        PurchaseOrderItem.query.filter(PurchaseOrderItem.order_id.in_(order_ids)).delete(synchronize_session=False)
        PurchaseOrder.query.filter(PurchaseOrder.id.in_(order_ids)).delete(synchronize_session=False)
    StudentCourseAccess.query.filter_by(user_id=uid).delete(synchronize_session=False)
    StudentInvitation.query.filter_by(user_id=uid).delete(synchronize_session=False)
    StudentOtp.query.filter_by(user_id=uid).delete(synchronize_session=False)
    StudentProfile.query.filter_by(user_id=uid).delete(synchronize_session=False)
    UserActivity.query.filter_by(user_id=uid).delete(synchronize_session=False)
    VideoViewLimit.query.filter_by(user_id=uid).delete(synchronize_session=False)
    LessonProgress.query.filter_by(user_id=uid).delete(synchronize_session=False)
    CourseReview.query.filter_by(user_id=uid).delete(synchronize_session=False)
    Enrollment.query.filter_by(user_id=uid).delete(synchronize_session=False)
    db.session.delete(student)
    db.session.commit()
    flash("Student account and associated portal data were deleted. Historical enquiry records were retained.", "success")
    return redirect(url_for("user_activity"))


@app.route("/admin/user-activity")
@roles_required("admin")
def user_activity():
    page = max(request.args.get("page", 1, type=int), 1)
    per_page = 100

    # Load the audit timeline with student details in one query.
    query = UserActivity.query.join(User, User.id == UserActivity.user_id)
    filtered_total = query.order_by(None).count()
    events = (query.options(joinedload(UserActivity.user))
              .order_by(UserActivity.created_at.desc(), UserActivity.id.desc())
              .offset((page - 1) * per_page).limit(per_page).all())

    # Load only the columns needed by the student management list.
    students = (db.session.query(
        User.id, User.name, User.email, User.course_access_mode,
        StudentProfile.id.isnot(None).label("has_cv")
    ).outerjoin(StudentProfile, StudentProfile.user_id == User.id)
     .filter(User.role == "student").order_by(User.name.asc()).all())

    selected_student_id = request.args.get("manage", type=int)
    selected_student = db.session.get(User, selected_student_id) if selected_student_id else None
    if selected_student and selected_student.role != "student":
        selected_student = None

    published_courses = (Course.query.options(
        defer(Course.thumbnail_data), defer(Course.promo_video_data),
        defer(Course.description), defer(Course.learning_outcomes)
    ).filter_by(status="published").order_by(Course.title.asc()).all())

    selected_course_ids = ({row[0] for row in db.session.query(StudentCourseAccess.course_id)
                            .filter_by(user_id=selected_student.id).all()}
                           if selected_student else set())

    return render_template(
        "user_activity.html", events=events, students=students,
        published_courses=published_courses, selected_student=selected_student,
        selected_course_ids=selected_course_ids,
        timedelta=timedelta, page=page, per_page=per_page,
        filtered_total=filtered_total,
        total_pages=max(1, (filtered_total + per_page - 1) // per_page)
    )


@app.route("/admin/student-enquiries", methods=["GET", "POST"])
@roles_required("admin")
def student_enquiries():
    # Legacy endpoint remains available for historical enquiry management,
    # but is no longer linked in the admin navigation.
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email_addr = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        course = request.form.get("interested_course", "").strip()
        if not name or not email_addr or "@" not in email_addr:
            flash("Enter a valid student name and email.", "error")
            return redirect(url_for("student_enquiries"))
        enquiry = StudentEnquiry(name=name, email=email_addr, phone=phone,
                                 interested_course=course, status="new")
        db.session.add(enquiry)
        db.session.commit()
        try:
            issue_invitation(enquiry)
            flash("Invitation sent to " + email_addr, "success")
        except Exception:
            app.logger.exception("Invitation email failed")
            flash("Enquiry saved, but invitation email failed. Check SMTP settings and resend.", "error")
        return redirect(url_for("student_enquiries"))
    rows = StudentEnquiry.query.order_by(StudentEnquiry.created_at.desc()).limit(300).all()
    return render_template("student_enquiries.html", enquiries=rows)

def issue_invitation(enquiry):
    user = User.query.filter_by(email=enquiry.email).first()
    if not user:
        user = User(name=enquiry.name, email=enquiry.email,
                    password_hash=generate_password_hash(secrets.token_urlsafe(32)),
                    role="student", profile_completed=False, email_verified=False)
        db.session.add(user)
        db.session.flush()
    if user.profile_completed:
        enquiry.status = "registered"
        db.session.commit()
        return
    raw, digest = make_token()
    invitation = StudentInvitation(enquiry_id=enquiry.id, user_id=user.id,
                                   token_hash=digest, expires_at=datetime.utcnow()+timedelta(hours=48))
    db.session.add(invitation)
    db.session.flush()
    link = os.getenv("PUBLIC_BASE_URL", request.url_root.rstrip("/")).rstrip("/") + url_for("student_invite", token=raw)
    send_company_email(enquiry.email, "Complete your V4Career student registration",
        f"Hello {enquiry.name},\n\nPlease complete your student registration using this secure link:\n{link}\n\nThis link expires in 48 hours. Sign in using the username and password provided by the administrator. You can then complete your profile and upload your CV.\n\nRegards,\nV4Career")
    enquiry.status = "invited"
    db.session.commit()

@app.post("/admin/student-enquiries/<int:enquiry_id>/resend")
@roles_required("admin")
def resend_student_invitation(enquiry_id):
    enquiry = db.session.get(StudentEnquiry, enquiry_id) or abort(404)
    try:
        issue_invitation(enquiry)
        flash("Invitation sent.", "success")
    except Exception:
        db.session.rollback()
        app.logger.exception("Invitation resend failed")
        flash("Could not send invitation. Check SMTP configuration.", "error")
    return redirect(url_for("student_enquiries"))

@app.route("/student/invite/<token>", methods=["GET", "POST"])
def student_invite(token):
    # Legacy invitation links no longer perform email OTP verification.
    # Students sign in with their issued username/password, then complete their profile.
    digest = hashlib.sha256(token.encode()).hexdigest()
    invite = StudentInvitation.query.filter_by(token_hash=digest, used_at=None).first()
    if not invite or invite.expires_at < datetime.utcnow():
        return render_template("error.html", code=400, message="This registration link is invalid or expired. Contact the administrator."), 400
    flash("Please sign in using the username and password provided to you to complete your profile.", "info")
    return redirect(url_for("login"))

@app.route("/student/profile/complete", methods=["GET", "POST"])
@login_required
def complete_student_profile():
    user = current_user()
    if user.role != "student":
        return redirect(url_for("courses"))
    if user.profile_completed:
        return redirect(url_for("courses"))
    enquiry = StudentEnquiry.query.filter_by(email=user.email).order_by(StudentEnquiry.created_at.desc()).first()
    if request.method == "POST":
        source = request.form.get("enquiry_source", "").strip()
        qualification = request.form.get("qualification", "").strip()
        experience = request.form.get("experience", "").strip()
        cv = request.files.get("cv")
        allowed_sources = {"WhatsApp", "Website", "Call", "Walk-in", "Email", "Other"}
        allowed_qualifications = {"Undergraduate", "Graduate", "Post Graduate", "Diploma", "Other"}
        allowed_experience = {"Fresher", "1-3 Years", "3-5 Years", "5+ Years"}
        if source not in allowed_sources or qualification not in allowed_qualifications or experience not in allowed_experience:
            flash("Please select valid profile details.", "error")
        elif not cv or not cv.filename:
            flash("CV upload is mandatory.", "error")
        else:
            filename = secure_filename(cv.filename)
            ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
            if ext not in {"pdf", "doc", "docx"}:
                flash("Upload your CV as PDF, DOC or DOCX.", "error")
            else:
                data = cv.read()
                if not data or len(data) > 8 * 1024 * 1024:
                    flash("CV must be a non-empty file up to 8 MB.", "error")
                else:
                    profile = StudentProfile.query.filter_by(user_id=user.id).first()
                    if not profile:
                        profile = StudentProfile(user_id=user.id, enquiry_source=source, qualification=qualification,
                            experience=experience, cv_filename=filename,
                            cv_content_type=cv.mimetype or "application/octet-stream", cv_data=data)
                        db.session.add(profile)
                    else:
                        profile.enquiry_source, profile.qualification, profile.experience = source, qualification, experience
                        profile.cv_filename, profile.cv_content_type, profile.cv_data = filename, cv.mimetype or "application/octet-stream", data
                    user.profile_completed = True
                    if enquiry:
                        enquiry.status = "registered"
                    db.session.commit()
                    session.pop("onboarding_intro_pending", None)
                    flash("Your profile is complete. You can now explore V4Career services.", "success")
                    return redirect(url_for("courses"))
    return render_template("student_profile_complete.html", student=user, enquiry=enquiry)

@app.route("/student/profile-required")
def profile_incomplete():
    if not current_user():
        return redirect(url_for("login"))
    if current_user().role != "student" or current_user().profile_completed:
        return redirect(url_for("courses"))
    return redirect(url_for("complete_student_profile"))

@app.get("/admin/student-enquiries/<int:enquiry_id>/cv")
@roles_required("admin")
def download_student_cv(enquiry_id):
    from flask import Response
    enquiry = db.session.get(StudentEnquiry, enquiry_id) or abort(404)
    user = User.query.filter_by(email=enquiry.email).first()
    profile = StudentProfile.query.filter_by(user_id=user.id).first() if user else None
    if not profile:
        abort(404)
    response = Response(profile.cv_data, mimetype=profile.cv_content_type)
    response.headers["Content-Disposition"] = f'attachment; filename="{secure_filename(profile.cv_filename)}"'
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response

@app.get("/admin/student/<int:student_id>/cv")
@roles_required("admin")
def download_student_profile_cv(student_id):
    """Download the CV uploaded by a student from their profile record."""
    from flask import Response
    student = db.session.get(User, student_id) or abort(404)
    if student.role != "student":
        abort(404)
    profile = StudentProfile.query.filter_by(user_id=student.id).first()
    if not profile or not profile.cv_data:
        abort(404, description="This student has not uploaded a CV.")
    filename = secure_filename(profile.cv_filename or f"student-{student.id}-cv")
    response = Response(profile.cv_data, mimetype=profile.cv_content_type or "application/octet-stream")
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.post("/admin/student-enquiries/sync")
@roles_required("admin")
def sync_enquiry_inbox():
    # Admin-triggered IMAP sync. For unattended ingestion, schedule scripts/sync_enquiry_inbox.py.
    try:
        count = sync_imap_enquiries()
        flash(f"Inbox sync complete. Imported {count} new enquiry email(s).", "success")
    except Exception:
        app.logger.exception("IMAP enquiry sync failed")
        flash("Inbox sync failed. Check IMAP settings and email format.", "error")
    return redirect(url_for("student_enquiries"))

def _decode_part(part):
    payload = part.get_payload(decode=True)
    if payload is None:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try: return payload.decode(charset, errors="replace")
    except LookupError: return payload.decode("utf-8", errors="replace")

def _extract_enquiry(message):
    body = ""
    if message.is_multipart():
        for part in message.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition", "")):
                body += "\n" + _decode_part(part)
    else:
        body = _decode_part(message)
    body = re.sub(r"\r", "", body)
    def field(*labels):
        for label in labels:
            match = re.search(rf"(?im)^\s*(?:{label})\s*[:\-]\s*(.+?)\s*$", body)
            if match: return match.group(1).strip()
        return ""
    name = field("Full Name", "Name", "Student Name")
    email_addr = field("Email Address", "Email", "E-mail")
    phone = field("Phone Number", "Phone", "Mobile")
    course = field("Interested In", "Interested Course", "Course")
    if not email_addr:
        found = re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", body)
        email_addr = found.group(0) if found else ""
    if not name or not email_addr:
        return None
    return {"name": name[:160], "email": email_addr.lower()[:180], "phone": phone[:40], "course": course[:220]}

def sync_imap_enquiries():
    host = os.getenv("IMAP_HOST", "").strip()
    username = os.getenv("IMAP_USERNAME", "").strip()
    password = os.getenv("IMAP_PASSWORD", "")
    folder = os.getenv("IMAP_FOLDER", "INBOX")
    sender_filter = os.getenv("ENQUIRY_SENDER_FILTER", "").strip().lower()
    subject_filter = os.getenv("ENQUIRY_SUBJECT_FILTER", "").strip().lower()
    if not all([host, username, password]):
        raise RuntimeError("Set IMAP_HOST, IMAP_USERNAME and IMAP_PASSWORD.")
    mail = imaplib.IMAP4_SSL(host, int(os.getenv("IMAP_PORT", "993")))
    mail.login(username, password)
    mail.select(folder)
    typ, data = mail.search(None, "UNSEEN")
    imported = 0
    try:
        for uid in data[0].split():
            typ, fetched = mail.fetch(uid, "(RFC822)")
            if typ != "OK" or not fetched or not isinstance(fetched[0], tuple): continue
            msg = email_lib.message_from_bytes(fetched[0][1])
            sender = str(msg.get("From", "")).lower()
            subject = str(make_header(decode_header(msg.get("Subject", "")))).lower()
            if sender_filter and sender_filter not in sender: continue
            if subject_filter and subject_filter not in subject: continue
            parsed = _extract_enquiry(msg)
            if not parsed: continue
            uid_key = f"{folder}:{uid.decode()}"
            if StudentEnquiry.query.filter_by(source_email_uid=uid_key).first():
                mail.store(uid, "+FLAGS", "\\Seen"); continue
            enquiry = StudentEnquiry(name=parsed["name"], email=parsed["email"], phone=parsed["phone"],
                interested_course=parsed["course"], source_email_uid=uid_key, status="new")
            db.session.add(enquiry); db.session.commit()
            try:
                issue_invitation(enquiry)
            except Exception:
                db.session.rollback()
                app.logger.exception("Unable to send invitation for imported enquiry %s", uid_key)
                # Leave message unread so the operator can retry after SMTP is fixed.
                continue
            mail.store(uid, "+FLAGS", "\\Seen")
            imported += 1
    finally:
        try: mail.logout()
        except Exception: pass
    return imported


CATEGORIES = [
    "Artificial Intelligence", "Cloud Computing", "Cybersecurity",
    "Data Science & Analytics", "DevOps & Automation",
    "Full Stack Infra Engineer", "Full Stack Development",
    "IT Service Management", "Project Management"
]
def migrate_program_categories():
    """Map legacy catalogue categories to the nine V4Career program families."""
    category_map = {
        "Web Development": "Full Stack Development",
        "App Development": "Full Stack Infra Engineer",
        "Python Programming": "Data Science & Analytics",
        "Java Programming": "Full Stack Development",
        "Machine Learning": "Artificial Intelligence",
        "Data Science": "Data Science & Analytics",
        "Database Management": "Data Science & Analytics",
        "Software Testing": "IT Service Management",
        "UI/UX Design": "Full Stack Development",
        "Digital Marketing": "Project Management",
        "Business & Entrepreneurship": "Project Management",
    }
    changed = False
    for old_category, new_category in category_map.items():
        result = db.session.query(Course).filter(
            Course.category == old_category
        ).update({Course.category: new_category}, synchronize_session=False)
        changed = changed or bool(result)
    if changed:
        db.session.commit()


COURSE_SEEDS = [('Artificial Intelligence Program', 'Build practical foundations in artificial intelligence and generative AI.', 'Artificial Intelligence', 'Beginner', 0, 'AI fundamentals, practical applications, model evaluation and responsible AI.', 'photo-1677442136019-21780ecad995'), ('Cloud Computing Program', 'Develop skills to work with cloud platforms and services.', 'Cloud Computing', 'Beginner', 0, 'Cloud concepts, compute, storage, networking, deployment and cloud security.', 'photo-1451187580459-43490279c0fa'), ('Cybersecurity Program', 'Learn the foundations of protecting systems, networks and information.', 'Cybersecurity', 'Beginner', 0, 'Security fundamentals, threats, access control, network security and safe practices.', 'photo-1550751827-4bd374c3f58b'), ('Data Science & Analytics Program', 'Turn data into insights using analysis and visualization.', 'Data Science & Analytics', 'Beginner', 0, 'Data preparation, analytics, visualization, SQL and practical reporting.', 'photo-1551288049-bebda4e38f71'), ('DevOps & Automation Program', 'Understand modern delivery pipelines and workflow automation.', 'DevOps & Automation', 'Beginner', 0, 'Version control, CI/CD, containers, deployment automation and monitoring.', 'photo-1667372393119-3d4c48d07fc9'), ('Full Stack Infra Engineer Program', 'Build and manage the infrastructure behind modern applications.', 'Full Stack Infra Engineer', 'Beginner', 0, 'Linux, networking, cloud infrastructure, containers and infrastructure as code.', 'photo-1518770660439-4636190af475'), ('Full Stack Development Program', 'Learn to build complete web applications from frontend to backend.', 'Full Stack Development', 'Beginner', 0, 'Frontend development, backend APIs, databases, authentication and deployment.', 'photo-1498050108023-c5249f4df085'), ('IT Service Management Program', 'Learn service-management practices used in IT support environments.', 'IT Service Management', 'Beginner', 0, 'Service desk workflows, incident management, change enablement and SLAs.', 'photo-1553877522-43269d4ea984'), ('Project Management Program', 'Plan, coordinate and deliver projects using structured methods.', 'Project Management', 'Beginner', 0, 'Project planning, scheduling, communication, risk management and Agile basics.', 'photo-1521737711867-e3b97375f902')]
# normalize deliberately generic photo IDs with safe fallbacks in case a seed URL was mistyped
COURSE_SEEDS = [tuple(list(row[:6])+[row[6] if row[6].startswith("photo-") and "##" not in row[6] and " " not in row[6] else "photo-1498050108023-c5249f4df085"]) for row in COURSE_SEEDS]

def record_activity(user_id, event_type, description, entity_type=None, entity_id=None, details=None):
    """Persist a student activity event without changing existing business records."""
    try:
        db.session.add(UserActivity(
            user_id=user_id, event_type=event_type, description=description,
            entity_type=entity_type, entity_id=str(entity_id) if entity_id is not None else None,
            details=json.dumps(details or {}, default=str)
        ))
        db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception("Could not record user activity: %s", event_type)


@app.get("/course/<int:course_id>/thumbnail")
def course_thumbnail(course_id):
    course = Course.query.options(defer(Course.promo_video_data)).filter_by(id=course_id).first_or_404()
    viewer = current_user()
    if course.status != "published" and not (
        viewer and (viewer.role == "admin" or course.instructor_id == viewer.id)
    ):
        abort(404)
    if course.thumbnail_data:
        response = send_file(io.BytesIO(course.thumbnail_data),
                             mimetype=course.thumbnail_mimetype or "application/octet-stream",
                             conditional=True, max_age=86400)
        response.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
        return response
    value = course.thumbnail or ""
    if value.startswith("uploads/"):
        path = UPLOAD_FOLDER / Path(value).name
        if path.is_file():
            return send_file(path, conditional=True, max_age=3600)
    if value.startswith("http://") or value.startswith("https://"):
        return redirect(value)
    abort(404)


def protected_video_path(video_key):
    if video_key in INTRO_VIDEO_FILES:
        return PRIVATE_MEDIA_FOLDER / INTRO_VIDEO_FILES[video_key], f"V4Career {video_key.replace('-', ' ').title()}"
    if video_key.startswith("service-") and video_key[8:].isdigit():
        course = db.session.get(Course, int(video_key[8:]))
        if not course or not course.promo_video:
            return None, None
        stored = course.promo_video
        if stored.startswith("private:"):
            filename = Path(stored.split(":", 1)[1]).name
            return PRIVATE_MEDIA_FOLDER / filename, course.title + " preview"
        return None, None
    return None, None


def migrate_private_video_storage():
    """Move existing intro and uploaded service preview videos out of public static URLs."""
    for filename in INTRO_VIDEO_FILES.values():
        public_file = UPLOAD_FOLDER / filename
        private_file = PRIVATE_MEDIA_FOLDER / filename
        if public_file.exists():
            if not private_file.exists():
                private_file.write_bytes(public_file.read_bytes())
            public_file.unlink()
    for course in Course.query.filter(Course.promo_video.like("uploads/%")).all():
        value = course.promo_video or ""
        if value.startswith("uploads/"):
            filename = Path(value).name
            public_file = UPLOAD_FOLDER / filename
            private_file = PRIVATE_MEDIA_FOLDER / filename
            if public_file.exists():
                if not private_file.exists():
                    private_file.write_bytes(public_file.read_bytes())
                public_file.unlink()
            if private_file.exists():
                course.promo_video = "private:" + filename
    db.session.commit()


def save_private_video(file):
    if not file or not file.filename:
        return ""
    filename = secure_filename(file.filename)
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in ALLOWED_VIDEOS:
        raise ValueError("Unsupported video type.")
    stamp = datetime.utcnow().strftime("%Y%m%d%H%M%S%f")
    safe_name = f"{stamp}_{filename}"
    file.save(PRIVATE_MEDIA_FOLDER / safe_name)
    return "private:" + safe_name


def read_uploaded_media(file, allowed):
    """Validate and read an uploaded file into memory for durable PostgreSQL storage."""
    if not file or not file.filename:
        return None, "", ""
    filename = secure_filename(file.filename)
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in allowed:
        raise ValueError("Unsupported file type.")
    data = file.read()
    if not data:
        raise ValueError("The uploaded file is empty.")
    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return data, mime, filename


def migrate_course_media_to_neon():
    """One-time style migration of legacy local course media, without loading existing BYTEA blobs."""
    inspector = inspect(db.engine)
    if "course" not in inspector.get_table_names():
        return

    cols = {c["name"] for c in inspector.get_columns("course")}
    additions = {
        "thumbnail_data": "BYTEA",
        "thumbnail_mimetype": "VARCHAR(100) DEFAULT ''",
        "promo_video_data": "BYTEA",
        "promo_video_mimetype": "VARCHAR(100) DEFAULT ''",
    }
    schema_changed = False
    for name, sql_type in additions.items():
        if name not in cols:
            db.session.execute(text(f"ALTER TABLE course ADD COLUMN {name} {sql_type}"))
            schema_changed = True
    if schema_changed:
        db.session.commit()

    # Only inspect rows that still point to legacy local files. Do not load
    # every course or transfer already-stored image/video BYTEA data on startup.
    legacy_rows = db.session.query(
        Course.id, Course.thumbnail, Course.promo_video
    ).filter(or_(
        and_(Course.thumbnail_data.is_(None), Course.thumbnail.like("uploads/%")),
        and_(Course.promo_video_data.is_(None), or_(
            Course.promo_video.like("private:%"),
            Course.promo_video.like("uploads/%")
        ))
    )).all()

    migrated_any = False
    for course_id, thumbnail, promo_video in legacy_rows:
        updates = {}

        if thumbnail and thumbnail.startswith("uploads/"):
            image_path = UPLOAD_FOLDER / Path(thumbnail).name
            if image_path.is_file():
                updates["thumbnail_data"] = image_path.read_bytes()
                updates["thumbnail_mimetype"] = (
                    mimetypes.guess_type(image_path.name)[0] or "application/octet-stream"
                )

        if promo_video and promo_video.startswith(("private:", "uploads/")):
            filename = promo_video.split(":", 1)[1] if promo_video.startswith("private:") else promo_video
            video_path = (PRIVATE_MEDIA_FOLDER if promo_video.startswith("private:")
                          else UPLOAD_FOLDER) / Path(filename).name
            if video_path.is_file():
                updates["promo_video_data"] = video_path.read_bytes()
                updates["promo_video_mimetype"] = (
                    mimetypes.guess_type(video_path.name)[0] or "video/mp4"
                )

        if updates:
            db.session.execute(
                Course.__table__.update().where(Course.id == course_id).values(**updates)
            )
            migrated_any = True

    if migrated_any:
        db.session.commit()


def current_user():
    uid = session.get("user_id")
    return db.session.get(User, uid) if uid else None

def save_upload(file, allowed):
    if not file or not file.filename:
        return ""
    filename = secure_filename(file.filename)
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in allowed:
        raise ValueError("Unsupported file type.")
    stamp = datetime.utcnow().strftime("%Y%m%d%H%M%S%f")
    safe_name = f"{stamp}_{filename}"
    file.save(UPLOAD_FOLDER / safe_name)
    return f"uploads/{safe_name}"

def parse_price(value, field_name):
    try:
        price = Decimal(value or "0")
        if price < 0:
            raise InvalidOperation
        return price
    except (InvalidOperation, ValueError):
        raise ValueError(f"Enter a valid {field_name}.")

def migrate_testimonial_cover_image():
    inspector = inspect(db.engine)
    if "testimonial" in inspector.get_table_names():
        columns = {column["name"] for column in inspector.get_columns("testimonial")}
        if "cover_image_path" not in columns:
            db.session.execute(text("ALTER TABLE testimonial ADD COLUMN cover_image_path VARCHAR(500) DEFAULT ''"))
            db.session.commit()

def migrate_legacy_user_role():
    inspector = inspect(db.engine)
    if "user" in inspector.get_table_names():
        cols = {col["name"] for col in inspector.get_columns("user")}
        if "role" not in cols:
            db.session.execute(text('ALTER TABLE "user" ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT \'student\''))
        if "created_at" not in cols:
            db.session.execute(text('ALTER TABLE "user" ADD COLUMN created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP'))
        db.session.commit()

def seed_courses():
    if Course.query.count() == 0:
        admin = User.query.filter_by(role="admin").first()
        instructor = admin or User.query.first()
        if not instructor:
            email = os.getenv("ADMIN_EMAIL", "admin@v4career.local").strip().lower()
            password = os.getenv("ADMIN_PASSWORD", "")
            if not password:
                password = "BrandNameAdmin!2026"
            instructor = User(name="V4Career Instructor", email=email,
                              password_hash=generate_password_hash(password), role="admin")
            db.session.add(instructor)
            db.session.commit()
        for idx, row in enumerate(COURSE_SEEDS):
            title, subtitle, category, level, price, desc, image_id = row
            c = Course(title=title, subtitle=subtitle, description=desc, category=category,
                       level=level, language="English", price=Decimal(price),
                       thumbnail=f"https://images.unsplash.com/{image_id}?auto=format&fit=crop&w=1000&q=85",
                       instructor_id=instructor.id, instructor_bio="V4Career instructors combine practical experience with clear, project-based teaching.",
                       requirements="A computer and a willingness to learn. No prior experience required unless noted.",
                       target_audience="Students, beginners and professionals who want practical skills.",
                       learning_outcomes=json.dumps([f"Understand the core concepts of {title.lower()}.",
                                                     "Apply the skills through guided practical exercises.",
                                                     "Build confidence with a portfolio-ready learning outcome."]),
                       status="published")
            db.session.add(c)
        db.session.commit()

@app.context_processor
def inject_globals():
    user = current_user()
    return {"current_user": user, "course_categories": CATEGORIES, "cart_count": len(session.get("cart", []))}

@app.route("/")
def home():
    # The course catalogue is the sole entry page for this project.
    # Keep the landing-page template available internally, but never show it on startup.
    return redirect(url_for("courses"))

@app.post("/video/play/<path:video_key>")
@login_required
@profile_required
def video_play(video_key):
    user = current_user()
    path, title = None, None
    media_available = False
    if video_key.startswith("service-") and video_key[8:].isdigit():
        course_media = db.session.query(
            Course.id, Course.title, Course.promo_video,
            Course.promo_video_data.isnot(None)
        ).filter(Course.id == int(video_key[8:]), Course.status == "published").first()
        if course_media and (course_media[2] or course_media[3]):
            media_available = True
            title = (course_media[1] or "Service") + " preview"
    else:
        path, title = protected_video_path(video_key)
        media_available = bool(path and path.is_file())
    if not media_available:
        return jsonify(ok=False, message="This video is currently unavailable."), 404
    # Preview limits apply to student accounts only. Administrators can review
    # previews without consuming or recording a student's three-play allowance.
    remaining = None
    if user.role != "admin":
        row = VideoViewLimit.query.filter_by(user_id=user.id, video_key=video_key).first()
        if row and row.play_count >= 3:
            return jsonify(ok=False, limit_reached=True,
                           message="You have reached the maximum of 3 plays for this video."), 403
        if not row:
            row = VideoViewLimit(user_id=user.id, video_key=video_key, video_title=title,
                                 play_count=0)
            db.session.add(row)
        row.play_count += 1
        row.last_played_at = datetime.utcnow()
        remaining = 3 - row.play_count
        db.session.add(UserActivity(
            user_id=user.id, event_type="video_play",
            description=f"Played {title} ({row.play_count}/3)",
            entity_type="video", entity_id=str(video_key),
            details=json.dumps({"video_title": title, "play_count": row.play_count, "limit": 3})
        ))
        db.session.commit()
    issued = int(datetime.utcnow().timestamp())
    payload = f"{video_key}|{user.id}|{issued}"
    signature = hmac.new(app.config["SECRET_KEY"].encode(), payload.encode(), hashlib.sha256).hexdigest()
    token = base64.urlsafe_b64encode(video_key.encode()).decode().rstrip("=")
    stream_url = url_for("protected_video", token=token, user_id=user.id, issued=issued, signature=signature)
    return jsonify(ok=True, remaining=remaining, limit_exempt=(user.role == "admin"), stream_url=stream_url)


@app.get("/protected-video/<token>/<int:user_id>/<int:issued>/<signature>")
@login_required
@profile_required
def protected_video(token, user_id, issued, signature):
    user = current_user()
    if user.id != user_id or int(datetime.utcnow().timestamp()) - issued > 900 or issued > int(datetime.utcnow().timestamp()) + 30:
        abort(403)
    try:
        video_key = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
    except Exception:
        abort(404)
    payload = f"{video_key}|{user_id}|{issued}"
    expected = hmac.new(app.config["SECRET_KEY"].encode(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        abort(403)
    if video_key.startswith("service-") and video_key[8:].isdigit():
        course_id = int(video_key[8:])
        # Stream BYTEA in small chunks directly from PostgreSQL. Never materialize
        # the complete video in Flask worker memory.
        with db.engine.connect() as conn:
            meta = conn.execute(
                text("SELECT octet_length(promo_video_data), promo_video_mimetype "
                     "FROM course WHERE id = :course_id AND status = 'published'"),
                {"course_id": course_id}
            ).first()
        if not meta or not meta[0]:
            abort(404)
        total_size = int(meta[0])
        mime_type = meta[1] or "video/mp4"
        range_header = request.headers.get("Range", "")
        start, end = 0, total_size - 1
        status_code = 200
        if range_header:
            match = re.match(r"bytes=(\d*)-(\d*)$", range_header.strip())
            if not match:
                return Response(status=416, headers={"Content-Range": f"bytes */{total_size}"})
            if match.group(1):
                start = int(match.group(1))
                if match.group(2):
                    end = int(match.group(2))
            elif match.group(2):
                suffix = int(match.group(2))
                start = max(0, total_size - suffix)
            if start >= total_size or end < start:
                return Response(status=416, headers={"Content-Range": f"bytes */{total_size}"})
            end = min(end, total_size - 1)
            status_code = 206

        chunk_size = 4 * 1024 * 1024
        content_length = end - start + 1

        def stream_blob():
            offset = start
            remaining = content_length
            # Keep one DB connection for the response and fetch larger slices
            # to reduce round trips while retaining bounded memory use.
            with db.engine.connect() as conn:
                while remaining > 0:
                    take = min(chunk_size, remaining)
                    chunk = conn.execute(
                        text("SELECT substring(promo_video_data FROM :start FOR :length) "
                             "FROM course WHERE id = :course_id"),
                        {"start": offset + 1, "length": take, "course_id": course_id}
                    ).scalar()
                    if not chunk:
                        break
                    yield bytes(chunk)
                    received = len(chunk)
                    offset += received
                    remaining -= received

        headers = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(content_length),
            "Cache-Control": "private, max-age=300",
            "X-Content-Type-Options": "nosniff",
        }
        if status_code == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{total_size}"
        return Response(stream_blob(), status=status_code, mimetype=mime_type, headers=headers,
                        direct_passthrough=True)

    path, _ = protected_video_path(video_key)
    if not path or not path.is_file():
        abort(404)
    return send_file(path, conditional=True, etag=True, max_age=0)


@app.route("/student/onboarding-intro", methods=["GET", "POST"])
@login_required
@profile_required
def student_onboarding_intro():
    # Legacy route retained for old bookmarks; skip the retired intro step.
    session.pop("onboarding_intro_pending", None)
    return redirect(url_for("courses"))


@app.route("/courses")
@login_required
@profile_required
def courses():
    q = request.args.get("q", "").strip()
    category = request.args.get("category", "").strip()
    level = request.args.get("level", "").strip()
    price = request.args.get("price", "").strip()
    sort = request.args.get("sort", "popular")
    query = Course.query.options(
        defer(Course.thumbnail_data), defer(Course.promo_video_data)
    ).filter_by(status="published")
    viewer = current_user()
    if viewer and viewer.role == "student" and viewer.course_access_mode == "selected":
        allowed_course_ids = db.session.query(StudentCourseAccess.course_id).filter_by(user_id=viewer.id)
        query = query.filter(Course.id.in_(allowed_course_ids))
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Course.title.ilike(like), Course.subtitle.ilike(like),
                                 Course.description.ilike(like), Course.category.ilike(like)))
    if category in CATEGORIES:
        query = query.filter_by(category=category)
    if level in {"Beginner", "Intermediate", "Advanced"}:
        query = query.filter_by(level=level)
    if price == "free":
        query = query.filter(Course.price == 0)
    elif price == "paid":
        query = query.filter(Course.price > 0)
    if sort == "newest":
        query = query.order_by(Course.created_at.desc())
    elif sort == "rating":
        query = query.order_by(Course.id.desc())
    elif sort == "price-low":
        query = query.order_by(Course.price.asc())
    else:
        query = query.order_by(Course.id.asc())
    testimonial_rows = Testimonial.query.filter_by(is_published=True).order_by(Testimonial.created_at.desc()).all()
    # Keep the newest copy of repeated written feedback in the public carousel.
    # Historical rows remain untouched in the database and are still available to admins.
    testimonials = []
    seen_text_messages = set()
    for testimonial in testimonial_rows:
        if (testimonial.testimonial_type or "text") == "text":
            normalized_message = " ".join((testimonial.message or "").casefold().split())
            if normalized_message and normalized_message in seen_text_messages:
                continue
            if normalized_message:
                seen_text_messages.add(normalized_message)
        testimonials.append(testimonial)
    course_rows = query.all()
    feedback_posters = StudentFeedbackPoster.query.order_by(StudentFeedbackPoster.created_at.desc()).all()
    enrolled_course_ids = set()
    if viewer:
        enrolled_course_ids = {
            row[0] for row in db.session.query(Enrollment.course_id)
            .filter(Enrollment.user_id == viewer.id).all()
        }
    return render_template("courses.html", courses=course_rows, testimonials=testimonials,
                           feedback_posters=feedback_posters,
                           enrolled_course_ids=enrolled_course_ids,
                           q=q, selected_category=category, selected_level=level,
                           selected_price=price, selected_sort=sort,
                           course_categories=CATEGORIES)



def migrate_duration_pricing_schema():
    """Add duration pricing columns safely to existing Neon/PostgreSQL databases."""
    inspector = inspect(db.engine)
    tables = set(inspector.get_table_names())
    if "course" in tables:
        cols = {c["name"] for c in inspector.get_columns("course")}
        if "duration_prices" not in cols:
            db.session.execute(text("ALTER TABLE course ADD COLUMN duration_prices TEXT NOT NULL DEFAULT '{}'"))
    if "purchase_order_item" in tables:
        cols = {c["name"] for c in inspector.get_columns("purchase_order_item")}
        if "duration_months" not in cols:
            db.session.execute(text("ALTER TABLE purchase_order_item ADD COLUMN duration_months INTEGER NOT NULL DEFAULT 1"))
    db.session.commit()


def read_duration_prices(form, fallback_price=None, existing=None):
    prices = {}
    for months in (1, 2, 3, 6):
        raw = (form.get(f"duration_price_{months}") or "").strip()
        if raw:
            prices[str(months)] = str(parse_price(raw, f"{months}-month price"))
        elif existing and str(months) in existing:
            prices[str(months)] = str(existing[str(months)])
    if not prices and fallback_price is not None:
        prices["1"] = str(fallback_price)
    return json.dumps(prices)


def cart_duration_selections(courses):
    saved = session.get("cart_durations", {})
    if not isinstance(saved, dict):
        saved = {}
    selections = {}
    for course in courses:
        available = course.duration_price_map
        if not available:
            available = {"1": course.current_price or Decimal("0")}
        selected = str(saved.get(str(course.id), ""))
        if selected not in available:
            selected = next(iter(available.keys()))
        selections[course.id] = {"months": int(selected), "price": available[selected]}
    session["cart_durations"] = {str(cid): str(row["months"]) for cid, row in selections.items()}
    session.modified = True
    return selections

def get_cart_courses():
    ids = session.get("cart", [])
    if not isinstance(ids, list):
        ids = []
    query = Course.query.filter(Course.id.in_(ids), Course.status == "published") if ids else Course.query.filter(False)
    viewer = current_user()
    if viewer and viewer.role == "student" and viewer.course_access_mode == "selected":
        allowed_ids = db.session.query(StudentCourseAccess.course_id).filter_by(user_id=viewer.id)
        query = query.filter(Course.id.in_(allowed_ids))
    courses = query.all()
    by_id = {course.id: course for course in courses}
    valid_ids = [int(cid) for cid in ids if str(cid).isdigit() and int(cid) in by_id]
    session["cart"] = valid_ids
    return [by_id[cid] for cid in valid_ids]

@app.post("/cart/add/<int:course_id>")
@login_required
@profile_required
def cart_add(course_id):
    course = Course.query.filter_by(id=course_id, status="published").first_or_404()
    viewer = current_user()
    if viewer and viewer.role == "student" and viewer.course_access_mode == "selected":
        if not StudentCourseAccess.query.filter_by(user_id=viewer.id, course_id=course.id).first():
            abort(404)
    ids = session.get("cart", [])
    if not isinstance(ids, list):
        ids = []
    # Normalize IDs to integers so duplicate checks are consistent.
    ids = [int(cid) for cid in ids if str(cid).isdigit()]

    if Enrollment.query.filter_by(user_id=current_user().id, course_id=course.id).first():
        message, status = "You already have access to this course.", "already_enrolled"
    elif course.id in ids:
        message, status = "This course is already in your cart.", "already_in_cart"
    else:
        ids.append(course.id)
        message, status = f"{course.title} added to your cart.", "added"
        record_activity(current_user().id, "cart_add", f"Added {course.title} to cart",
                        entity_type="service", entity_id=course.id)

    session["cart"] = ids
    session.modified = True
    cart_count = len(ids)

    # AJAX callers receive JSON, while regular form submissions retain fallback behaviour.
    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in request.headers.get("Accept", ""):
        return jsonify(ok=True, status=status, message=message, cart_count=cart_count,
                       course_id=course.id), 200
    flash(message, "success" if status == "added" else "info")
    return redirect(request.referrer or url_for("courses"))

@app.post("/cart/remove/<int:course_id>")
@login_required
@profile_required
def cart_remove(course_id):
    session["cart"] = [cid for cid in session.get("cart", []) if str(cid) != str(course_id)]
    flash("Course removed from your cart.", "info")
    return redirect(url_for("cart"))

@app.route("/cart", methods=["GET", "POST"])
@login_required
@profile_required
def cart():
    courses = get_cart_courses()
    selections = cart_duration_selections(courses)
    if request.method == "POST":
        for course in courses:
            chosen = str(request.form.get(f"duration_{course.id}", selections[course.id]["months"]))
            allowed = course.duration_price_map or {"1": course.current_price or Decimal("0")}
            if chosen in allowed:
                previous = str(session["cart_durations"].get(str(course.id), selections[course.id]["months"]))
                session["cart_durations"][str(course.id)] = chosen
                if previous != chosen:
                    record_activity(current_user().id, "duration_selected",
                                    f"Selected {chosen} month duration for {course.title}",
                                    entity_type="service", entity_id=course.id,
                                    details={"duration_months": int(chosen), "price": str(allowed[chosen])})
        session.modified = True
        return redirect(url_for("cart"))
    cart_rows = [{"course": c, "months": selections[c.id]["months"],
                  "price": selections[c.id]["price"],
                  "available_durations": sorted((c.duration_price_map or {"1": c.current_price or Decimal("0")}).items(),
                                                key=lambda item: int(item[0]))}
                 for c in courses]
    total = sum((row["price"] for row in cart_rows), Decimal("0"))
    return render_template("cart.html", cart_courses=courses, cart_rows=cart_rows, cart_total=total)

@app.route("/checkout", methods=["GET", "POST"])
@login_required
@profile_required
def checkout():
    courses = get_cart_courses()
    if not courses:
        flash("Your cart is empty. Add a service before checkout.", "info")
        return redirect(url_for("courses"))
    selections = cart_duration_selections(courses)
    if request.method == "GET":
        record_activity(current_user().id, "checkout_started", "Student opened checkout",
                        entity_type="cart", details={"service_count": len(courses)})
    existing_ids = {e.course_id for e in Enrollment.query.filter_by(user_id=current_user().id).all()}
    courses = [c for c in courses if c.id not in existing_ids]
    if not courses:
        session["cart"] = []
        session["cart_durations"] = {}
        flash("All selected items are already enrolled.", "info")
        return redirect(url_for("my_learning"))

    selections = cart_duration_selections(courses)
    rows = [{"course": c, "months": selections[c.id]["months"], "price": selections[c.id]["price"]}
            for c in courses]
    total = sum((row["price"] for row in rows), Decimal("0"))
    if request.method == "POST":
        # Server-side prices and durations are read from the database, never from browser-submitted totals.
        key_id = os.getenv("RAZORPAY_KEY_ID", "").strip()
        key_secret = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
        if not key_id or not key_secret:
            flash("Online payment is not configured yet. Add Razorpay keys to your .env file.", "error")
            return redirect(url_for("cart"))
        try:
            import razorpay
            amount_paise = int(total * 100)
            client = razorpay.Client(auth=(key_id, key_secret))
            rp_order = client.order.create({"amount": amount_paise, "currency": "INR", "payment_capture": 1,
                                            "receipt": f"v4c-{current_user().id}-{int(datetime.utcnow().timestamp())}"})
            order = PurchaseOrder(user_id=current_user().id, razorpay_order_id=rp_order["id"], amount_paise=amount_paise)
            db.session.add(order)
            db.session.flush()
            for row in rows:
                db.session.add(PurchaseOrderItem(order_id=order.id, course_id=row["course"].id,
                    course_title=row["course"].title, unit_price=row["price"], duration_months=row["months"]))
            db.session.commit()
            record_activity(current_user().id, "payment_initiated", "Razorpay payment order created",
                            entity_type="order", entity_id=order.id,
                            details={"amount_paise": amount_paise, "razorpay_order_id": rp_order["id"]})
            return render_template("checkout.html", order=order, cart_courses=courses, cart_rows=rows,
                                   total=total, razorpay_key_id=key_id, student=current_user())
        except Exception:
            db.session.rollback()
            app.logger.exception("Unable to create Razorpay order")
            flash("Could not start payment. Please try again or contact the administrator.", "error")
            return redirect(url_for("cart"))
    return render_template("checkout.html", order=None, cart_courses=courses, cart_rows=rows, total=total,
                           razorpay_key_id=os.getenv("RAZORPAY_KEY_ID", ""), student=current_user())

@app.post("/payment/verify")
@login_required
@profile_required
def payment_verify():
    payload = request.get_json(silent=True) or {}
    order_id = str(payload.get("razorpay_order_id", ""))
    payment_id = str(payload.get("razorpay_payment_id", ""))
    signature = str(payload.get("razorpay_signature", ""))
    order = PurchaseOrder.query.filter_by(razorpay_order_id=order_id, user_id=current_user().id).first()
    secret = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
    if not order or not payment_id or not signature or not secret:
        return jsonify(ok=False, message="Payment verification details are incomplete."), 400
    expected = hmac.new(secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return jsonify(ok=False, message="Payment signature could not be verified."), 400
    if order.status != "paid":
        order.razorpay_payment_id = payment_id
        order.status = "paid"
        order.paid_at = datetime.utcnow()
        for item in order.items:
            if not Enrollment.query.filter_by(user_id=current_user().id, course_id=item.course_id).first():
                db.session.add(Enrollment(user_id=current_user().id, course_id=item.course_id))
        db.session.commit()
        record_activity(current_user().id, "payment_verified", "Razorpay payment successfully verified",
                        entity_type="order", entity_id=order.id,
                        details={"amount_paise": order.amount_paise, "payment_id": payment_id})
        for item in order.items:
            record_activity(current_user().id, "enrolment", f"Enrolled in {item.course_title}",
                            entity_type="service", entity_id=item.course_id,
                            details={"duration_months": item.duration_months, "price": str(item.unit_price),
                                     "order_id": order.id})
    purchased_ids = [i.course_id for i in order.items]
    session["cart"] = [cid for cid in session.get("cart", []) if cid not in purchased_ids]
    session["cart_durations"] = {k: v for k, v in session.get("cart_durations", {}).items() if int(k) not in purchased_ids}
    return jsonify(ok=True, redirect=url_for("my_learning"))

@app.post("/admin/feedback-poster/create")
@roles_required("admin")
def create_feedback_poster():
    try:
        image_path = save_upload(request.files.get("poster_image"), ALLOWED_IMAGES)
        if not image_path:
            raise ValueError("Choose a poster image to upload.")
        title = request.form.get("name", "").strip()[:180]
        if not title:
            raise ValueError("Enter a name for the poster.")
        db.session.add(StudentFeedbackPoster(image_path=image_path, title=title))
        db.session.commit()
        flash("Student feedback poster uploaded.", "success")
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("courses"))


@app.post("/admin/feedback-poster/<int:poster_id>/delete")
@roles_required("admin")
def delete_feedback_poster(poster_id):
    poster = db.session.get(StudentFeedbackPoster, poster_id)
    if poster:
        db.session.delete(poster)
        db.session.commit()
        flash("Student feedback poster deleted.", "success")
    return redirect(url_for("courses"))


@app.post("/admin/testimonials/create")
@roles_required("admin")
def create_testimonial():
    try:
        person_name = request.form.get("person_name", "").strip()
        designation = request.form.get("designation", "").strip()
        message = request.form.get("message", "").strip()
        if not person_name:
            raise ValueError("Enter the person's name.")

        video_path = save_upload(request.files.get("video_file"), ALLOWED_VIDEOS)
        cover_image_path = save_upload(request.files.get("cover_image"), ALLOWED_IMAGES)

        # A supplied video makes this a video testimonial; otherwise save the written message.
        testimonial_type = "video" if video_path else "text"
        if testimonial_type == "text" and not message:
            raise ValueError("Enter a testimonial message or upload a video.")

        testimonial = Testimonial(
            testimonial_type=testimonial_type,
            person_name=person_name[:160],
            designation=designation[:160],
            message=message if testimonial_type == "text" else "",
            video_path=video_path,
            cover_image_path=cover_image_path,
            is_published=True,
        )
        db.session.add(testimonial)
        db.session.commit()
        flash("Testimonial added successfully.", "success")
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "error")
    except Exception:
        db.session.rollback()
        app.logger.exception("Could not create testimonial")
        flash("Could not save the testimonial. Please try again.", "error")
    return redirect(url_for("courses"))


@app.post("/admin/testimonials/<int:testimonial_id>/delete")
@roles_required("admin")
def delete_testimonial(testimonial_id):
    testimonial = db.session.get(Testimonial, testimonial_id)
    if not testimonial:
        abort(404)
    for media_path in (testimonial.video_path, testimonial.cover_image_path):
        if media_path:
            try:
                media_file = UPLOAD_FOLDER / Path(media_path).name
                if media_file.exists():
                    media_file.unlink()
            except OSError:
                app.logger.warning("Could not remove testimonial media file: %s", media_path)
    db.session.delete(testimonial)
    db.session.commit()
    flash("Testimonial removed.", "success")
    return redirect(url_for("courses"))


@app.post("/admin/course/quick-create")
@roles_required("admin")
def quick_create_course():
    try:
        title = request.form.get("title", "").strip()
        subtitle = request.form.get("subtitle", "").strip()
        category = request.form.get("category", "").strip()
        level = request.form.get("level", "Beginner").strip()
        if not title:
            raise ValueError("Service title is required.")
        if not subtitle:
            raise ValueError("Short description is required.")
        if category not in CATEGORIES:
            raise ValueError("Please choose a valid service category.")
        if level not in {"Beginner", "Intermediate", "Advanced"}:
            raise ValueError("Please choose a valid level.")
        duration_prices_json = read_duration_prices(request.form, fallback_price=None)
        duration_prices = json.loads(duration_prices_json)
        if not duration_prices:
            raise ValueError("Enter a price for at least one duration.")
        image_data, image_mime, _ = read_uploaded_media(request.files.get("thumbnail"), ALLOWED_IMAGES)
        video_data, video_mime, _ = read_uploaded_media(request.files.get("promo_video"), ALLOWED_VIDEOS)
        thumbnail = "database" if image_data else request.form.get("thumbnail_url", "").strip()
        preview_url = "database" if video_data else request.form.get("promo_video_url", "").strip()
        first_price = Decimal(str(next(iter(duration_prices.values()))))
        course = Course(
            title=title, subtitle=subtitle, description=subtitle, category=category,
            level=level, price=first_price, duration_prices=duration_prices_json,
            thumbnail=thumbnail, promo_video=preview_url,
            thumbnail_data=image_data, thumbnail_mimetype=image_mime,
            promo_video_data=video_data, promo_video_mimetype=video_mime,
            instructor_id=current_user().id, status="published"
        )
        db.session.add(course)
        db.session.commit()
        flash("Service published successfully with duration-based pricing.", "success")
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "error")
    return redirect(url_for("courses"))

@app.route("/course/<int:course_id>")
@profile_required
def course_detail(course_id):
    # Course details are intentionally shown on the catalogue cards now.
    # Keep this route for old bookmarks, but never render the retired enrolment page.
    course = Course.query.filter_by(id=course_id, status="published").first_or_404()
    user = current_user()
    if user and user.role == "student" and user.course_access_mode == "selected":
        if not StudentCourseAccess.query.filter_by(user_id=user.id, course_id=course.id).first():
            abort(404)
    return redirect(url_for("courses", _anchor=f"course-{course.id}"))

@app.route("/enroll/<int:course_id>", methods=["POST"])
@login_required
def enroll(course_id):
    course = Course.query.filter_by(id=course_id, status="published").first_or_404()
    viewer = current_user()
    if viewer and viewer.role == "student" and viewer.course_access_mode == "selected":
        if not StudentCourseAccess.query.filter_by(user_id=viewer.id, course_id=course.id).first():
            abort(404)
    existing = Enrollment.query.filter_by(user_id=current_user().id, course_id=course.id).first()
    if not existing and (course.current_price or Decimal("0")) > 0:
        flash("Please add this course to your cart and complete payment before enrollment.", "info")
        return redirect(url_for("course_detail", course_id=course.id))
    if not existing:
        db.session.add(Enrollment(user_id=current_user().id, course_id=course.id))
        db.session.commit()
        flash("You are enrolled in this free course!", "success")
    else:
        flash("You are already enrolled in this course.", "info")
    return redirect(url_for("my_learning"))

@app.route("/my-learning")
@login_required
@profile_required
def my_learning():
    enrollments = Enrollment.query.filter_by(user_id=current_user().id).order_by(Enrollment.enrolled_at.desc()).all()
    rows = []
    for enrollment in enrollments:
        total = CourseLesson.query.join(CourseSection).filter(CourseSection.course_id == enrollment.course_id).count()
        done = LessonProgress.query.join(CourseLesson).join(CourseSection).filter(
            LessonProgress.user_id == current_user().id, CourseSection.course_id == enrollment.course_id).count()
        rows.append({"course": enrollment.course, "done": done, "total": total,
                     "percent": int(done / total * 100) if total else 0})
    return render_template("my_learning.html", rows=rows)

@app.route("/learn/<int:course_id>/<int:lesson_id>")
@login_required
def learn_lesson(course_id, lesson_id):
    enrollment = Enrollment.query.filter_by(user_id=current_user().id, course_id=course_id).first()
    if not enrollment:
        flash("Enroll in this course to access its lessons.", "error")
        return redirect(url_for("course_detail", course_id=course_id))
    course = Course.query.get_or_404(course_id)
    lesson = CourseLesson.query.join(CourseSection).filter(
        CourseLesson.id == lesson_id, CourseSection.course_id == course_id).first_or_404()
    completed = LessonProgress.query.filter_by(user_id=current_user().id, lesson_id=lesson.id).first() is not None
    return render_template("learn.html", course=course, lesson=lesson, completed=completed)

@app.post("/lesson/<int:lesson_id>/complete")
@login_required
def complete_lesson(lesson_id):
    lesson = CourseLesson.query.get_or_404(lesson_id)
    course_id = lesson.section.course_id
    if not Enrollment.query.filter_by(user_id=current_user().id, course_id=course_id).first():
        abort(403)
    if not LessonProgress.query.filter_by(user_id=current_user().id, lesson_id=lesson.id).first():
        db.session.add(LessonProgress(user_id=current_user().id, lesson_id=lesson.id))
        db.session.commit()
    flash("Lesson marked as complete.", "success")
    return redirect(url_for("learn_lesson", course_id=course_id, lesson_id=lesson.id))

@app.route("/dashboard")
@login_required
def dashboard():
    user = current_user()
    if user.role in {"admin", "instructor"}:
        owned = Course.query.filter_by(instructor_id=user.id).order_by(Course.updated_at.desc()).all()
        if user.role == "admin":
            owned = Course.query.order_by(Course.updated_at.desc()).all()
        return render_template("instructor_dashboard.html", courses=owned,
                               total_students=sum(c.student_count for c in owned))
    return redirect(url_for("my_learning"))

@app.route("/course/create", methods=["GET", "POST"])
@roles_required("admin", "instructor")
def create_course():
    if request.method == "POST":
        try:
            title = request.form.get("title", "").strip()
            if not title:
                raise ValueError("Course title is required.")
            price = parse_price(request.form.get("price"), "course price")
            discount_raw = request.form.get("discount_price", "").strip()
            discount = parse_price(discount_raw, "discounted price") if discount_raw else None
            if discount is not None and discount > price:
                raise ValueError("Discounted price cannot be higher than the course price.")
            image_data, image_mime, _ = read_uploaded_media(request.files.get("thumbnail"), ALLOWED_IMAGES)
            video_data, video_mime, _ = read_uploaded_media(request.files.get("promo_video"), ALLOWED_VIDEOS)
            thumbnail = "database" if image_data else request.form.get("thumbnail_url", "").strip()
            outcomes = [x.strip() for x in request.form.getlist("outcomes[]") if x.strip()]
            course = Course(
                title=title, subtitle=request.form.get("subtitle", "").strip(),
                description=request.form.get("description", "").strip(),
                category=request.form.get("category", CATEGORIES[0]),
                subcategory=request.form.get("subcategory", "").strip(),
                level=request.form.get("level", "Beginner"), language=request.form.get("language", "English"),
                price=price, discount_price=discount,
                duration_prices=read_duration_prices(request.form, fallback_price=(discount if discount is not None else price)),
                thumbnail=thumbnail,
                promo_video="database" if video_data else request.form.get("promo_video_url", "").strip(),
                thumbnail_data=image_data, thumbnail_mimetype=image_mime,
                promo_video_data=video_data, promo_video_mimetype=video_mime,
                instructor_id=current_user().id,
                instructor_bio=request.form.get("instructor_bio", "").strip(),
                requirements=request.form.get("requirements", "").strip(),
                target_audience=request.form.get("target_audience", "").strip(),
                learning_outcomes=json.dumps(outcomes),
                status="published" if request.form.get("action") == "publish" else "draft")
            db.session.add(course)
            db.session.flush()
            save_curriculum(course, request.form)
            db.session.commit()
            flash("Course published successfully." if course.status == "published" else "Course saved as draft.", "success")
            return redirect(url_for("dashboard"))
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "error")
    return render_template("course_form.html", course=None, categories=CATEGORIES)

def save_curriculum(course, form):
    titles = form.getlist("section_title[]")
    lesson_titles = form.getlist("lesson_title[]")
    lesson_types = form.getlist("lesson_type[]")
    lesson_contents = form.getlist("lesson_content[]")
    lesson_videos = form.getlist("lesson_video_url[]")
    existing_videos = form.getlist("lesson_existing_video[]")
    lesson_video_files = request.files.getlist("lesson_video_file[]")
    lesson_durations = form.getlist("lesson_duration[]")
    section_map = {}
    for i, title in enumerate(titles):
        title = title.strip()
        if title:
            section = CourseSection(course=course, title=title, position=i)
            db.session.add(section)
            section_map[i] = section

    for j, lesson_title in enumerate(lesson_titles):
        lesson_title = lesson_title.strip()
        if not lesson_title:
            continue
        try:
            section_idx = int(form.getlist("lesson_section[]")[j])
        except (ValueError, IndexError):
            section_idx = 0
        section = section_map.get(section_idx) or next(iter(section_map.values()), None)
        if not section:
            section = CourseSection(course=course, title="Course content", position=0)
            db.session.add(section)
            db.session.flush()
            section_map[0] = section

        lesson_type = lesson_types[j] if j < len(lesson_types) else "video"
        video_url = lesson_videos[j].strip() if j < len(lesson_videos) else ""
        if not video_url and j < len(existing_videos):
            video_url = existing_videos[j].strip()
        uploaded_video = lesson_video_files[j] if j < len(lesson_video_files) else None
        if lesson_type == "video" and uploaded_video and uploaded_video.filename:
            video_url = save_upload(uploaded_video, ALLOWED_VIDEOS)

        duration = int(lesson_durations[j] or 0) if j < len(lesson_durations) else 0
        db.session.add(CourseLesson(
            section=section,
            title=lesson_title,
            position=j,
            lesson_type=lesson_type,
            content=lesson_contents[j] if j < len(lesson_contents) else "",
            video_url=video_url if lesson_type == "video" else "",
            resource_url=video_url if lesson_type == "resource" else "",
            duration_minutes=max(0, duration),
            is_preview=(form.get(f"preview_{j}") == "yes")
        ))

@app.route("/course/<int:course_id>/edit", methods=["GET", "POST"])
@roles_required("admin", "instructor")
def edit_course(course_id):
    course = Course.query.get_or_404(course_id)
    if current_user().role != "admin" and course.instructor_id != current_user().id:
        abort(403)
    if request.method == "POST":
        try:
            course.title = request.form.get("title", "").strip()
            course.subtitle = request.form.get("subtitle", "").strip()
            course.description = request.form.get("description", "").strip()
            course.category = request.form.get("category", CATEGORIES[0])
            course.subcategory = request.form.get("subcategory", "").strip()
            course.level = request.form.get("level", "Beginner")
            course.language = request.form.get("language", "English")
            course.price = parse_price(request.form.get("price"), "course price")
            discount_raw = request.form.get("discount_price", "").strip()
            course.discount_price = parse_price(discount_raw, "discounted price") if discount_raw else None
            course.duration_prices = read_duration_prices(request.form, fallback_price=(course.discount_price if course.discount_price is not None else course.price),
                                                          existing=course.duration_price_map)
            course.requirements = request.form.get("requirements", "").strip()
            course.target_audience = request.form.get("target_audience", "").strip()
            course.instructor_bio = request.form.get("instructor_bio", "").strip()
            outcomes = [x.strip() for x in request.form.getlist("outcomes[]") if x.strip()]
            course.learning_outcomes = json.dumps(outcomes)
            image_data, image_mime, _ = read_uploaded_media(request.files.get("thumbnail"), ALLOWED_IMAGES)
            video_data, video_mime, _ = read_uploaded_media(request.files.get("promo_video"), ALLOWED_VIDEOS)
            if image_data:
                course.thumbnail = "database"
                course.thumbnail_data = image_data
                course.thumbnail_mimetype = image_mime
            elif request.form.get("thumbnail_url", "").strip():
                course.thumbnail = request.form["thumbnail_url"].strip()
                course.thumbnail_data = None
                course.thumbnail_mimetype = ""
            if video_data:
                course.promo_video = "database"
                course.promo_video_data = video_data
                course.promo_video_mimetype = video_mime
            elif request.form.get("promo_video_url", "").strip():
                course.promo_video = request.form["promo_video_url"].strip()
                course.promo_video_data = None
                course.promo_video_mimetype = ""
            course.status = "published" if request.form.get("action") == "publish" else "draft"
            CourseSection.query.filter_by(course_id=course.id).delete()
            db.session.flush()
            save_curriculum(course, request.form)
            db.session.commit()
            flash("Course changes saved.", "success")
            return redirect(url_for("dashboard"))
        except (ValueError, TypeError) as exc:
            db.session.rollback()
            flash(str(exc), "error")
    return render_template("course_form.html", course=course, categories=CATEGORIES)

@app.post("/course/<int:course_id>/delete")
@roles_required("admin")
def delete_course(course_id):
    # Archive with a narrow SQL UPDATE. Do not load the Course ORM object:
    # it contains the preview-video BYTEA column, which can be very large.
    # Keeping this as a single UPDATE avoids transferring that video from Neon
    # just to change the course status.
    try:
        updated = (
            Course.query
            .filter(Course.id == course_id, Course.status != "archived")
            .update(
                {Course.status: "archived"},
                synchronize_session=False
            )
        )
        if not updated:
            db.session.rollback()
            abort(404)

        db.session.commit()

        # AJAX catalogue deletion avoids a full page reload.
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({
                "ok": True,
                "course_id": course_id,
                "message": "Course removed from the student catalogue. Historical records were preserved."
            })

        flash("Course removed from the student catalogue. Historical records were preserved.", "success")
        return redirect(url_for("courses"))
    except Exception:
        db.session.rollback()
        app.logger.exception("Could not archive course %s", course_id)
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({
                "ok": False,
                "message": "Could not remove this course. Please try again."
            }), 500
        flash("Could not remove this course. Please try again.", "error")
        return redirect(url_for("courses"))

@app.post("/course/<int:course_id>/unpublish")
@roles_required("admin", "instructor")
def unpublish_course(course_id):
    course = Course.query.get_or_404(course_id)
    if current_user().role != "admin" and course.instructor_id != current_user().id:
        abort(403)
    course.status = "draft"
    db.session.commit()
    flash("Course moved to drafts.", "success")
    return redirect(url_for("dashboard"))

@app.route("/admin/users", methods=["GET", "POST"])
@roles_required("admin")
def manage_users():
    if request.method == "POST":
        user = User.query.get_or_404(int(request.form.get("user_id", 0)))
        if user.id == current_user().id:
            flash("You cannot change your own role here.", "error")
        else:
            role = request.form.get("role")
            if role in {"student", "instructor", "admin"}:
                user.role = role
                db.session.commit()
                flash(f"{user.name}'s role updated.", "success")
        return redirect(url_for("manage_users"))
    users = User.query.order_by(User.created_at.desc()).all()
    return render_template("manage_users.html", users=users)

@app.route("/register", methods=["GET", "POST"])
def register():
    # Registration is staged in the signed session until email ownership is verified.
    # No User row is created before a valid OTP is submitted.
    if current_user():
        return redirect(url_for("home"))

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not name:
            flash("Enter your full name.", "error")
            return render_template("auth.html", mode="register")
        if len(name) > 120:
            flash("Name must be 120 characters or fewer.", "error")
            return render_template("auth.html", mode="register")
        if not email or len(email) > 180 or "@" not in email:
            flash("Enter a valid email address.", "error")
            return render_template("auth.html", mode="register")
        if User.query.filter_by(email=email).first():
            flash("An account with this email already exists. Please log in.", "error")
            return render_template("auth.html", mode="register")
        if len(password) < 8:
            flash("Password must contain at least 8 characters.", "error")
            return render_template("auth.html", mode="register")
        if password != confirm_password:
            flash("The passwords do not match.", "error")
            return render_template("auth.html", mode="register")

        otp = f"{secrets.randbelow(1_000_000):06d}"
        secret = app.config["SECRET_KEY"]
        otp_digest = hmac.new(secret.encode(), f"{email}:{otp}".encode(), hashlib.sha256).hexdigest()
        session["pending_registration"] = {
            "name": name,
            "email": email,
            "password_hash": generate_password_hash(password),
            "otp_hash": otp_digest,
            "expires_at": (datetime.utcnow() + timedelta(minutes=10)).isoformat(),
            "attempts": 0,
        }
        try:
            send_company_email(
                email,
                "Your V4Career email verification code",
                f"Hello {name},\n\nYour V4Career verification code is: {otp}\n\nThis code expires in 10 minutes. Do not share it with anyone.\n\nIf you did not request this account, you can ignore this email.\n\nRegards,\nV4Career",
            )
        except Exception:
            session.pop("pending_registration", None)
            app.logger.exception("Registration OTP email could not be sent")
            flash("We couldn't send the verification code. Please check the email service configuration and try again.", "error")
            return render_template("auth.html", mode="register")

        return redirect(url_for("verify_registration_otp"))

    return render_template("auth.html", mode="register")


@app.route("/verify-registration-otp", methods=["GET", "POST"])
def verify_registration_otp():
    if current_user():
        return redirect(url_for("home"))

    pending = session.get("pending_registration")
    if not pending:
        flash("Please start registration again.", "error")
        return redirect(url_for("register"))

    if request.method == "POST":
        entered_otp = request.form.get("otp", "").strip()
        try:
            expires_at = datetime.fromisoformat(pending.get("expires_at", ""))
        except (TypeError, ValueError):
            expires_at = datetime.min

        if datetime.utcnow() > expires_at:
            session.pop("pending_registration", None)
            return render_template("registration_otp.html", email=pending.get("email", ""), error="This code has expired. Please register again.")

        attempts = int(pending.get("attempts", 0))
        if attempts >= 5:
            session.pop("pending_registration", None)
            return render_template("registration_otp.html", email=pending.get("email", ""), error="Too many incorrect attempts. Please register again.")

        expected = pending.get("otp_hash", "")
        secret = app.config["SECRET_KEY"]
        actual = hmac.new(secret.encode(), f"{pending.get('email', '')}:{entered_otp}".encode(), hashlib.sha256).hexdigest()
        if not (len(entered_otp) == 6 and entered_otp.isdigit() and hmac.compare_digest(actual, expected)):
            pending["attempts"] = attempts + 1
            session["pending_registration"] = pending
            return render_template("registration_otp.html", email=pending.get("email", ""), error=f"Incorrect code. {max(0, 4-attempts)} attempts remaining.")

        email = pending["email"]
        if User.query.filter_by(email=email).first():
            session.pop("pending_registration", None)
            return render_template("registration_otp.html", email=email, error="An account with this email already exists. Please log in.")

        user = User(
            name=pending["name"],
            email=email,
            password_hash=pending["password_hash"],
            role="student",
            profile_completed=False,
            email_verified=True,
        )
        db.session.add(user)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.exception("Verified student registration could not be saved")
            return render_template("registration_otp.html", email=email, error="We couldn't create your account. Please try again.")

        session.clear()
        session["user_id"] = user.id
        flash("Email verified. Complete your student profile to continue.", "success")
        return redirect(url_for("complete_student_profile"))

    return render_template("registration_otp.html", email=pending.get("email", ""))


@app.route("/resend-registration-otp", methods=["POST"])
def resend_registration_otp():
    if current_user():
        return redirect(url_for("home"))
    pending = session.get("pending_registration")
    if not pending:
        return redirect(url_for("register"))

    otp = f"{secrets.randbelow(1_000_000):06d}"
    secret = app.config["SECRET_KEY"]
    pending["otp_hash"] = hmac.new(secret.encode(), f"{pending['email']}:{otp}".encode(), hashlib.sha256).hexdigest()
    pending["expires_at"] = (datetime.utcnow() + timedelta(minutes=10)).isoformat()
    pending["attempts"] = 0
    session["pending_registration"] = pending
    try:
        send_company_email(
            pending["email"],
            "Your new V4Career verification code",
            f"Your new V4Career verification code is: {otp}\n\nThis code expires in 10 minutes. Use only the latest code.",
        )
    except Exception:
        app.logger.exception("Registration OTP resend failed")
        return render_template("registration_otp.html", email=pending["email"], error="We couldn't resend the code. Please try again.")
    return render_template("registration_otp.html", email=pending["email"], notice="A new verification code has been sent.")

@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user():
        return redirect(url_for("home"))
    if request.method == "POST":
        identifier = request.form.get("identifier", request.form.get("email", "")).strip()
        password = request.form.get("password", "")
        # Email remains the primary identifier. For username-style login,
        # allow an exact, case-insensitive name match only when it is unique.
        user = User.query.filter(func.lower(User.email) == identifier.lower()).first() if identifier else None
        if user is None and identifier:
            name_matches = User.query.filter(func.lower(User.name) == identifier.lower()).limit(2).all()
            if len(name_matches) == 1:
                user = name_matches[0]
        if user and check_password_hash(user.password_hash, password):
            session.clear()
            session["user_id"] = user.id
            if user.role == "student":
                record_activity(user.id, "login", "Student logged in")
            flash(f"Welcome back, {user.name.split()[0]}!", "success")
            if user.role == "student" and not user.profile_completed:
                return redirect(url_for("complete_student_profile"))
            target = request.args.get("next", "")
            if target.startswith("/") and not target.startswith("//"):
                return redirect(target)
            return redirect(url_for("courses"))
        flash("Invalid email or password.", "error")
    return render_template("auth.html", mode="login")

@app.post("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("login"))

@app.errorhandler(403)
def forbidden(_):
    return render_template("error.html", code=403, message="You do not have permission to access this page."), 403

@app.errorhandler(404)
def not_found(_):
    return render_template("error.html", code=404, message="The page you are looking for could not be found."), 404

@app.errorhandler(413)
def too_large(_):
    return render_template("error.html", code=413, message="The uploaded file is too large. Maximum request size is 600 MB."), 413

def migrate_student_course_access():
    inspector = inspect(db.engine)
    if "user" in inspector.get_table_names():
        cols = {c["name"] for c in inspector.get_columns("user")}
        if "course_access_mode" not in cols:
            db.session.execute(text('ALTER TABLE "user" ADD COLUMN course_access_mode VARCHAR(20) NOT NULL DEFAULT \'all\''))
            db.session.commit()
    db.create_all()


with app.app_context():
    db.create_all()
    migrate_student_course_access()
    migrate_testimonial_cover_image()
    migrate_legacy_user_role()
    migrate_onboarding_schema()
    migrate_duration_pricing_schema()
    migrate_course_media_to_neon()
    migrate_private_video_storage()
    migrate_program_categories()
    # Create an admin only when explicit credentials are configured or on a new empty install.
    admin_email = os.getenv("ADMIN_EMAIL", "admin@v4career.local").strip().lower()
    admin_password = os.getenv("ADMIN_PASSWORD", "BrandNameAdmin!2026")
    if not User.query.filter_by(role="admin").first():
        existing_admin_email = User.query.filter_by(email=admin_email).first()
        if existing_admin_email:
            # Do not silently elevate an existing learner account.
            admin_email = "brandname-admin@v4career.local"
        if not User.query.filter_by(email=admin_email).first():
            db.session.add(User(name="Instructor", email=admin_email,
                                password_hash=generate_password_hash(admin_password), role="admin"))
            db.session.commit()
    seed_courses()

if __name__ == "__main__":
    app.run(debug=os.getenv("FLASK_DEBUG", "false").lower() == "true")
