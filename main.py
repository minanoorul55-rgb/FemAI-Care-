from flask import Flask, render_template, request, session, redirect, url_for
import pymysql
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash, check_password_hash
import secrets
import hashlib
import json
from pywebpush import webpush, WebPushException
from apscheduler.schedulers.background import BackgroundScheduler
from datetime import datetime, timedelta, date
from google import genai
from dotenv import load_dotenv
import os
app = Flask(__name__)
load_dotenv()

client = genai.Client(
    api_key=os.getenv("GEMINI_API_KEY")
)
def generate_recovery_key():
    return secrets.token_hex(16).upper()


def hash_recovery_key(key):
    return hashlib.sha256(key.encode()).hexdigest()
app.secret_key = "femai-secret-key"

# MySQL connection
def get_db_connection():
    return pymysql.connect(
        host="127.0.0.1",
        user="root",
        password="NewPassword@123",
        database="FemAI",
        cursorclass=pymysql.cursors.DictCursor
    )
def get_user_cycle_data(user_id):
    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:

            # Get latest period date from period history
            cursor.execute("""
                SELECT MAX(period_start_date) AS last_period
                FROM period_history
                WHERE user_id = %s
            """, (user_id,))

            history = cursor.fetchone()

            # Get latest cycle tracker record
            cursor.execute("""
                SELECT last_period_date, cycle_length, period_length
                FROM cycle_data
                WHERE user_id = %s
                ORDER BY last_period_date DESC, id DESC
                LIMIT 1
            """, (user_id,))

            tracker = cursor.fetchone()

            # Get saved profile cycle details
            cursor.execute("""
                SELECT typical_cycle_length, bleeding_duration
                FROM user_profile
                WHERE user_id = %s
                LIMIT 1
            """, (user_id,))

            profile = cursor.fetchone()

        history_date = history["last_period"] if history else None
        tracker_date = tracker["last_period_date"] if tracker else None

        dates = [
            d.date() if isinstance(d, datetime) else d
            for d in [history_date, tracker_date]
            if d is not None
        ]

        last_period = max(dates) if dates else None

        cycle_length = (
            profile["typical_cycle_length"]
            if profile and profile["typical_cycle_length"]
            else tracker["cycle_length"]
            if tracker and tracker["cycle_length"]
            else 28
        )

        period_length = (
            profile["bleeding_duration"]
            if profile and profile["bleeding_duration"]
            else tracker["period_length"]
            if tracker and tracker["period_length"]
            else 5
        )

        cycle_length = int(cycle_length)
        period_length = int(period_length)

        cycle_day = None
        next_period = None

        if last_period:
            today = datetime.now().date()
            elapsed_days = max(0, (today - last_period).days)

            cycle_day = elapsed_days + 1

            next_period = last_period + timedelta(days=cycle_length)
        return {
            "last_period": last_period,
            "cycle_length": cycle_length,
            "period_length": period_length,
            "cycle_day": cycle_day,
            "next_period": next_period
        }

    finally:
        connection.close()

def get_cycle_phase(cycle_day, cycle_length, period_length):

    if cycle_day <= period_length:
        return "Menstrual"

    ovulation_day = cycle_length - 14

    if cycle_day < ovulation_day - 5:
        return "Follicular"

    elif cycle_day <= ovulation_day + 1:
        return "Ovulation"

    else:
        return "Luteal"
def build_health_insights(intervals, symptoms, age):
    possible_conditions = []

    # Require at least 3 intervals (4 period start dates)
    if len(intervals) < 3:
        cycle_status = "Insufficient cycle history"
        cycle_message = (
            "Please record at least 4 period start dates "
            "to assess your cycle pattern more reliably."
        )

    elif age is None:
        cycle_status = "Age information needed"
        cycle_message = (
            "Age is needed to interpret cycle intervals appropriately."
        )

    elif age < 18:
        cycle_status = "Age-specific assessment needed"
        cycle_message = (
            "Cycle patterns can vary during adolescence. "
            "A healthcare professional can assess your pattern."
        )

    else:
        irregular_intervals = [
            days for days in intervals if days < 21 or days > 35
        ]

        if irregular_intervals:
            cycle_status = "Irregular cycle pattern detected"
            cycle_message = (
                "Some recorded cycle intervals fall outside the "
                "general adult reference range of 21–35 days. "
                "This is a screening observation, not a diagnosis."
            )
        else:
            cycle_status = "Within general reference range"
            cycle_message = (
                "Your recorded intervals are within the general "
                "adult reference range of 21–35 days."
            )

    # Symptom-based health awareness
    if "acne" in symptoms or "excess_hair" in symptoms:
        possible_conditions.append(
            "PCOS may be associated with irregular cycles, acne "
            "and excess facial or body hair."
        )

    if "fatigue" in symptoms or "weight_change" in symptoms:
        possible_conditions.append(
            "Thyroid disorders can sometimes affect menstrual cycles "
            "and may be associated with fatigue or weight changes."
        )

    if "heavy_bleeding" in symptoms or "long_bleeding" in symptoms:
        possible_conditions.append(
            "Fibroids, polyps or bleeding disorders may be associated "
            "with heavy or prolonged bleeding."
        )

    if "severe_pain" in symptoms:
        possible_conditions.append(
            "Endometriosis or adenomyosis may be associated with "
            "severe menstrual pain."
        )

    if not possible_conditions:
        possible_conditions.append(
            "No specific association identified from the selected symptoms."
        )

    return {
        "cycle_status": cycle_status,
        "cycle_message": cycle_message,
        "possible_conditions": possible_conditions,
        "cycle_intervals": [
            {
                "number": index + 1,
                "days": days,
                "status": (
                    "Outside reference range"
                    if age is not None and age >= 18
                       and (days < 21 or days > 35)
                    else "Within reference range"
                    if age is not None and age >= 18
                    else "Reference range not assessed"
                )
            }
            for index, days in enumerate(intervals)
        ]
    }


def send_femai_reminder(user_id, reminder_type, title, body):
    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT endpoint, p256dh, auth
                FROM push_subscriptions
                WHERE user_id = %s
                LIMIT 1
            """, (user_id,))

            subscription = cursor.fetchone()

            if not subscription:
                return False

            cursor.execute("""
                INSERT IGNORE INTO reminder_logs
                    (user_id, reminder_type, reminder_date)
                VALUES (%s, %s, %s)
            """, (user_id, reminder_type, date.today()))

            if cursor.rowcount == 0:
                return False

            connection.commit()

        try:
            webpush(
                subscription_info={
                    "endpoint": subscription["endpoint"],
                    "keys": {
                        "p256dh": subscription["p256dh"],
                        "auth": subscription["auth"]
                    }
                },
                data=json.dumps({
                    "title": title,
                    "body": body,
                    "url": "/dashboard"
                }),
                vapid_private_key="private_key.pem",
                vapid_claims={
                    "sub": "mailto:admin@example.com"
                }
            )
            return True

        except WebPushException:
            connection.rollback()
            raise

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()



def check_femai_reminders():

    now = datetime.now()
    today = now.date()

    print("FemAI scheduler checking reminders:", now)

    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT
                    user_id,
                    notifications,
                    daily_tracking,
                    wellness_reminder
                FROM user_profile
            """)

            users = cursor.fetchall()

    finally:
        connection.close()

    for user in users:
        user_id = user["user_id"]

        # Period reminder: two days before predicted period
        if user["notifications"]:
            cycle_data = get_user_cycle_data(user_id)

            last_period = cycle_data["last_period"]
            cycle_length = cycle_data["cycle_length"]

            if last_period:
                elapsed_days = (today - last_period).days
                completed_cycles = max(0, elapsed_days // cycle_length)

                next_period = last_period + timedelta(
                    days=completed_cycles * cycle_length
                )

                if next_period < today:
                    next_period += timedelta(days=cycle_length)

                reminder_date = next_period - timedelta(days=2)

                if reminder_date == today:
                    send_femai_reminder(
                        user_id,
                        "period",
                        "FemAI 💜 Period reminder",
                        "Your predicted period may start in two days."
                    )

        # Daily tracking reminder: 8 PM
        if (
                user["daily_tracking"]
                and now.hour == 20
                and now.minute < 5
        ):
            send_femai_reminder(
                user_id,
                "daily_tracking",
                "FemAI 💜 Daily tracking",
                "Take a moment to log your symptoms and mood."
            )

        # Wellness reminder: 10 AM
        if (
                user["wellness_reminder"]
                and now.hour == 10
                and now.minute < 5
        ):
            send_femai_reminder(
                user_id,
                "wellness",
                "FemAI 💜 Wellness reminder",
                "Remember to hydrate and take care of yourself."
            )


# APP LOCK PROTECTION

@app.before_request
def enforce_app_lock():

    allowed_routes = [
        "home",
        "login",
        "register",
        "unlock",
        "logout",
        "static",
        "recover_pin"
    ]

    if request.endpoint in allowed_routes:
        return

    if "user_id" not in session:
        return

    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT app_lock
                FROM user_profile
                WHERE user_id = %s
                LIMIT 1
            """, (session["user_id"],))

            profile = cursor.fetchone()

    finally:
        connection.close()

    if not profile or not profile["app_lock"]:
        session["pin_verified"] = True
        return

    if not session.get("pin_verified"):
        return redirect(url_for("unlock"))



@app.route("/")
def home():
    return render_template("index.html")


@app.route("/login", methods=["GET", "POST"])
def login():

    if request.method == "POST":

        email = request.form["email"]
        password = request.form["password"]

        connection = get_db_connection()

        with connection.cursor() as cursor:
            sql = "SELECT * FROM users WHERE email = %s"
            cursor.execute(sql, (email,))
            user = cursor.fetchone()

        connection.close()

        if user and check_password_hash(user["password"], password):
            session.clear()

            session["user_id"] = user["id"]
            session["user_name"] = user["name"]

            return redirect(url_for("trust"))

        # Show error ONLY when login actually fails
        return render_template(
            "login.html",
            message="We couldn't sign you in. Please check your email and password and try again. 💜"
        )

    # Normal login page — no error message
    return render_template("login.html")


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():

    if request.method == "POST":

        email = request.form.get("email", "").strip().lower()
        recovery_key = request.form.get(
            "recovery_key", ""
        ).strip().upper()

        new_pin = request.form.get("new_pin", "").strip()
        confirm_pin = request.form.get("confirm_pin", "").strip()

        if not new_pin.isdigit() or len(new_pin) != 4:
            return render_template(
                "forgot_password.html",
                error="Please enter a valid 4-digit PIN."
            )

        if new_pin != confirm_pin:
            return render_template(
                "forgot_password.html",
                error="The new PINs do not match."
            )

        if len(recovery_key) != 32:
            return render_template(
                "forgot_password.html",
                error="Recovery Key must contain 32 characters."
            )

        connection = get_db_connection()

        try:
            with connection.cursor() as cursor:

                # Find account using registered email
                cursor.execute("""
                    SELECT id
                    FROM users
                    WHERE LOWER(email) = %s
                    LIMIT 1
                """, (email,))

                user = cursor.fetchone()

                if not user:
                    return render_template(
                        "forgot_password.html",
                        error="Invalid email or Recovery Key."
                    )

                user_id = user["id"]

                # Get recovery key hash
                cursor.execute("""
                    SELECT recovery_key_hash
                    FROM user_profile
                    WHERE user_id = %s
                    LIMIT 1
                """, (user_id,))

                profile = cursor.fetchone()

                if (
                    not profile
                    or not profile["recovery_key_hash"]
                ):
                    return render_template(
                        "forgot_password.html",
                        error="No active Recovery Key found."
                    )

                entered_hash = hash_recovery_key(recovery_key)

                if not secrets.compare_digest(
                    entered_hash,
                    profile["recovery_key_hash"]
                ):
                    return render_template(
                        "forgot_password.html",
                        error="Invalid email or Recovery Key."
                    )

                # Update PIN and invalidate recovery key
                new_pin_hash = generate_password_hash(new_pin)

                cursor.execute("""
                    UPDATE user_profile
                    SET pin_hash = %s,
                        recovery_key_hash = NULL
                    WHERE user_id = %s
                """, (new_pin_hash, user_id))

            connection.commit()

            return render_template(
                "forgot_password.html",
                success="PIN reset successfully! Please login again."
            )

        except Exception:
            connection.rollback()
            app.logger.exception("PIN recovery failed")

            return render_template(
                "forgot_password.html",
                error="Something went wrong. Please try again."
            )

        finally:
            connection.close()

    return render_template("forgot_password.html")


@app.route("/unlock", methods=["GET", "POST"])
def unlock():

    if "user_id" not in session:
        return redirect(url_for("login"))

    if request.method == "POST":

        pin = request.form.get("pin", "").strip()

        connection = get_db_connection()

        try:
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT app_lock, pin_hash
                    FROM user_profile
                    WHERE user_id = %s
                    LIMIT 1
                """, (session["user_id"],))

                profile = cursor.fetchone()

        finally:
            connection.close()

        if not profile or not profile["app_lock"]:
            session["pin_verified"] = True
            return redirect(url_for("dashboard"))

        if (
            profile["pin_hash"]
            and check_password_hash(profile["pin_hash"], pin)
        ):
            session["pin_verified"] = True
            return redirect(url_for("dashboard"))

        return render_template(
            "unlock.html",
            error="Incorrect PIN. Please try again."
        )

    return render_template("unlock.html")

@app.route("/logout")
def logout():

    session.clear()

    return redirect(url_for("login"))


@app.route("/generate-recovery-key", methods=["POST"])
def generate_recovery():

    if "user_id" not in session:
        return redirect(url_for("login"))

    recovery_key = generate_recovery_key()
    recovery_hash = hash_recovery_key(recovery_key)

    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                UPDATE user_profile
                SET recovery_key_hash = %s
                WHERE user_id = %s
            """, (recovery_hash, session["user_id"]))

        connection.commit()

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()

    return render_template(
        "recovery_key.html",
        recovery_key=recovery_key
    )
@app.route("/recover-pin", methods=["GET", "POST"])
def recover_pin():

    # User must already be logged into their account
    if "user_id" not in session:
        return redirect(url_for("login"))

    if request.method == "POST":

        recovery_key = request.form.get("recovery_key", "").strip().upper()
        new_pin = request.form.get("new_pin", "").strip()
        confirm_pin = request.form.get("confirm_pin", "").strip()

        # Validate PIN
        if not new_pin.isdigit() or len(new_pin) != 4:
            return render_template(
                "recover_pin.html",
                error="Please enter a valid 4-digit PIN."
            )

        if new_pin != confirm_pin:
            return render_template(
                "recover_pin.html",
                error="The new PINs do not match."
            )

        connection = get_db_connection()

        try:
            with connection.cursor() as cursor:

                cursor.execute("""
                    SELECT recovery_key_hash
                    FROM user_profile
                    WHERE user_id = %s
                    LIMIT 1
                """, (session["user_id"],))

                profile = cursor.fetchone()

                if not profile or not profile["recovery_key_hash"]:
                    return render_template(
                        "recover_pin.html",
                        error="No recovery key found for this account."
                    )

                entered_hash = hash_recovery_key(recovery_key)

                if not secrets.compare_digest(
                    entered_hash,
                    profile["recovery_key_hash"]
                ):
                    return render_template(
                        "recover_pin.html",
                        error="Invalid Recovery Key. Please try again."
                    )

                # Update PIN and invalidate the used recovery key
                new_pin_hash = generate_password_hash(new_pin)

                cursor.execute("""
                    UPDATE user_profile
                    SET pin_hash = %s,
                        recovery_key_hash = NULL
                    WHERE user_id = %s
                """, (new_pin_hash, session["user_id"]))

            connection.commit()

            session["pin_verified"] = True

            return redirect(url_for("dashboard"))

        except Exception:
            connection.rollback()
            raise

        finally:
            connection.close()

    return render_template("recover_pin.html")

@app.route("/register", methods=["GET", "POST"])
def register():

    if request.method == "POST":

        name = request.form["name"].strip()
        email = request.form["email"].strip()
        password = request.form["password"]
        confirm_password = request.form["confirm_password"]
        print("REGISTER ROUTE CALLED")
        print("PASSWORD LENGTH:", len(password))
        # Password validation
        if len(password) < 8:
            return render_template(
                "register.html",
                error="Password must contain at least 8 characters.",
                name=name,
                email=email
            )

        if not any(char.isupper() for char in password):
            return render_template(
                "register.html",
                error="Password must contain at least one uppercase letter.",
                name=name,
                email=email
            )

        if not any(char.isdigit() for char in password):
            return render_template(
                "register.html",
                error="Password must contain at least one number.",
                name=name,
                email=email
            )

        if not any(not char.isalnum() for char in password):
            return render_template(
                "register.html",
                error="Password must contain at least one special character.",
                name=name,
                email=email
            )
        # Check passwords
        if password != confirm_password:
            return render_template(
                "register.html",
                error="Passwords don't match. Please try again."
            )

        # Hash password
        hashed_password = generate_password_hash(password)

        connection = None

        try:
            connection = get_db_connection()

            with connection.cursor() as cursor:

                # Create user
                cursor.execute("""
                    INSERT INTO users (name, email, password)
                    VALUES (%s, %s, %s)
                """, (name, email, hashed_password))

                # Get newly created user's ID
                user_id = cursor.lastrowid

                # Create corresponding user profile
                cursor.execute("""
                    INSERT INTO user_profile
                    (
                        user_id,
                        age,
                        primary_goal,
                        typical_cycle_length,
                        bleeding_duration,
                        notifications,
                        theme,
                        app_lock
                    )
                    VALUES (%s, NULL, NULL, 28, 5, 1, 'Purple', 0)
                """, (user_id,))

            # Save both inserts together
            connection.commit()

            return redirect(url_for("login"))

        except pymysql.err.IntegrityError:
            if connection:
                connection.rollback()

            return render_template(
                "register.html",
                error="This email is already registered. Please sign in."
            )

        except Exception:
            if connection:
                connection.rollback()

            return render_template(
                "register.html",
                error="Something went wrong while creating your account."
            )

        finally:
            if connection:
                connection.close()

    return render_template("register.html")


@app.route("/dashboard")
def dashboard():

    if "user_id" not in session:
        return redirect(url_for("login"))

    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:

            user_id = session["user_id"]

            cursor.execute("""
                SELECT name
                FROM users
                WHERE id = %s
                LIMIT 1
            """, (user_id,))
            user = cursor.fetchone()

            cursor.execute("""
                SELECT theme, typical_cycle_length, bleeding_duration
                FROM user_profile
                WHERE user_id = %s
                LIMIT 1
            """, (user_id,))
            profile = cursor.fetchone()

            # Get historical period dates


        name = user["name"] if user else "User"
        theme = (
            profile["theme"]
            if profile and profile["theme"]
            else "Purple"
        )

        # Calculate average cycle length from history
        # Get consistent cycle data
        cycle_data = get_user_cycle_data(user_id)

        last_period = cycle_data["last_period"]
        cycle_length = cycle_data["cycle_length"]
        period_length = cycle_data["period_length"]

        cycle = None

        if last_period:
            cycle_day = cycle_data["cycle_day"]
            next_period = cycle_data["next_period"]

            phase = get_cycle_phase(
                cycle_day,
                cycle_length,
                period_length
            )

            insights = {
                "Menstrual": "Take rest when needed and track how you feel.",
                "Follicular": "Energy may increase during this phase. Notice how you feel.",
                "Ovulation": "Some people notice changes around ovulation.",
                "Luteal": "Notice premenstrual symptoms and prioritize self-care."
            }

            insight = insights[phase]

            cycle = {
                "cycle_day": cycle_day,
                "next_period": next_period,
                "cycle_length": cycle_length,
                "phase": phase,
                "insight": insight
            }

    finally:
        connection.close()

    return render_template(
        "dashboard.html",
        name=name,
        theme=theme,
        cycle=cycle
    )


@app.route("/edit-profile", methods=["GET", "POST"])
def edit_profile():

    if "user_id" not in session:
        return redirect(url_for("login"))

    user_id = session["user_id"]
    connection = get_db_connection()
    error = None
    theme = "Purple"
    profile = None

    try:
        with connection.cursor() as cursor:

            if request.method == "POST":

                name = request.form.get("name", "").strip()
                age = request.form.get("age", "").strip()
                primary_goal = request.form.get("primary_goal", "").strip()

                if not name:
                    error = "Name cannot be empty."

                elif len(name) > 100:
                    error = "Name must be within 100 characters."

                elif not age.isdigit() or not 13 <= int(age) <= 100:
                    error = "Please enter a valid age."

                else:
                    cursor.execute("""
                        UPDATE users
                        SET name = %s
                        WHERE id = %s
                    """, (name, user_id))

                    cursor.execute("""
                        UPDATE user_profile
                        SET age = %s,
                            primary_goal = %s
                        WHERE user_id = %s
                    """, (int(age), primary_goal, user_id))

                    connection.commit()
                    session["user_name"] = name

                    return redirect(
                        url_for("edit_profile", updated=1)
                    )

            cursor.execute("""
                SELECT
                    u.name,
                    u.email,
                    p.age,
                    p.primary_goal,
                    p.theme
                FROM users u
                LEFT JOIN user_profile p
                    ON u.id = p.user_id
                WHERE u.id = %s
                LIMIT 1
            """, (user_id,))

            profile = cursor.fetchone()

            if profile and profile.get("theme"):
                theme = profile["theme"]

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()

    return render_template(
        "edit_profile.html",
        profile=profile,
        error=error,
        theme=theme
    )

@app.route("/edit-cycle-details", methods=["GET", "POST"])
def edit_cycle_details():

    if "user_id" not in session:
        return redirect(url_for("login"))

    user_id = session["user_id"]
    connection = get_db_connection()
    error = None
    cycle_profile = None
    theme = "Purple"

    try:
        with connection.cursor() as cursor:

            if request.method == "POST":

                cycle_length = request.form.get(
                    "cycle_length", ""
                ).strip()

                bleeding_duration = request.form.get(
                    "bleeding_duration", ""
                ).strip()

                if (
                    not cycle_length.isdigit()
                    or not 15 <= int(cycle_length) <= 60
                ):
                    error = "Cycle length must be between 15 and 60 days."

                elif (
                    not bleeding_duration.isdigit()
                    or not 1 <= int(bleeding_duration) <= 10
                ):
                    error = "Period duration must be between 1 and 10 days."

                elif int(bleeding_duration) >= int(cycle_length):
                    error = "Period duration must be shorter than cycle length."

                else:

                    cursor.execute("""
                        UPDATE user_profile
                        SET typical_cycle_length = %s,
                            bleeding_duration = %s
                        WHERE user_id = %s
                    """, (
                        int(cycle_length),
                        int(bleeding_duration),
                        user_id
                    ))

                    connection.commit()

                    return redirect(
                        url_for("edit_cycle_details", updated=1)
                    )

            # Fetch cycle details and theme together
            cursor.execute("""
                SELECT
                    typical_cycle_length,
                    bleeding_duration,
                    theme
                FROM user_profile
                WHERE user_id = %s
                LIMIT 1
            """, (user_id,))

            cycle_profile = cursor.fetchone()

            if cycle_profile and cycle_profile.get("theme"):
                theme = cycle_profile["theme"]

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()

    return render_template(
        "edit_cycle_details.html",
        cycle_profile=cycle_profile,
        error=error,
        theme=theme
    )


@app.route("/cycle", methods=["GET", "POST"])
def cycle():

    if "user_id" not in session:
        return redirect(url_for("login"))

    connection = get_db_connection()

    try:
        user_id = session["user_id"]

        with connection.cursor() as cursor:

            # 1. Fetch user's profile and theme
            cursor.execute("""
                SELECT theme, bleeding_duration, typical_cycle_length
                FROM user_profile
                WHERE user_id = %s
                LIMIT 1
            """, (user_id,))

            profile = cursor.fetchone()

            theme = (
                profile["theme"]
                if profile and profile["theme"]
                else "Purple"
            )

            # 2. Fetch historical period dates
            cursor.execute("""
                SELECT period_start_date
                FROM period_history
                WHERE user_id = %s
                ORDER BY period_start_date ASC
            """, (user_id,))

            history = cursor.fetchall()

        # 3. Calculate average from historical dates
        # 3. Get consistent cycle length
        cycle_data = get_user_cycle_data(user_id)
        cycle_length = cycle_data["cycle_length"]
        # 4. Process cycle tracker form
        if request.method == "POST":

            last_period_date = request.form.get(
                "last_period_date"
            )
            period_length_value = request.form.get(
                "period_length"
            )

            if not last_period_date or not period_length_value:
                return render_template(
                    "cycle.html",
                    theme=theme,
                    average_cycle_length=cycle_length,
                    error="Please fill in all fields."
                )

            try:
                last_date = datetime.strptime(
                    last_period_date, "%Y-%m-%d"
                ).date()

                period_length = int(period_length_value)

                if last_date > datetime.today().date():
                    raise ValueError

                if not 1 <= period_length <= 10:
                    raise ValueError

            except ValueError:
                return render_template(
                    "cycle.html",
                    theme=theme,
                    average_cycle_length=cycle_length,
                    error="Enter a valid date and period length (1–10 days)."
                )

            # Calculate next period and cycle day
            next_period = last_date + timedelta(
                days=cycle_length
            )

            today = datetime.today().date()

            cycle_day = (
                (today - last_date).days % cycle_length
            ) + 1

            # 5. Estimate menstrual phase
            # 5. Estimate menstrual phase
            phase = get_cycle_phase(
                cycle_day,
                cycle_length,
                period_length
            )

            insights = {
                "Menstrual": (
                    "Your body may need extra rest today. "
                    "Stay hydrated and take care of yourself. 💗"
                ),
                "Follicular": (
                    "Your energy may gradually increase during "
                    "this phase. Maintain a balanced routine. 🌱"
                ),
                "Ovulation": (
                    "You may be around your ovulation phase. "
                    "Stay hydrated and care for your wellbeing. 🥚"
                ),
                "Luteal": (
                    "Your body may be preparing for the next "
                    "period. Prioritize rest and self-care. 🌙"
                )
            }

            insight = insights[phase]

            # 6. Update existing record or insert a new one
            # 6. Update existing record or insert a new one
            with connection.cursor() as cursor:

                cursor.execute("""
                    SELECT id
                    FROM cycle_data
                    WHERE user_id = %s
                      AND last_period_date = %s
                    ORDER BY id ASC
                """, (user_id, last_date))

                existing_records = cursor.fetchall()

                if existing_records:
                    keep_id = existing_records[0]["id"]

                    # Update the first record
                    cursor.execute("""
                        UPDATE cycle_data
                        SET cycle_length = %s,
                            period_length = %s
                        WHERE id = %s
                    """, (
                        cycle_length,
                        period_length,
                        keep_id
                    ))

                    # Remove any extra duplicates for this date
                    duplicate_ids = [
                        row["id"] for row in existing_records[1:]
                    ]

                    if duplicate_ids:
                        placeholders = ", ".join(
                            ["%s"] * len(duplicate_ids)
                        )

                        cursor.execute(
                            f"""
                            DELETE FROM cycle_data
                            WHERE id IN ({placeholders})
                            """,
                            tuple(duplicate_ids)
                        )

                else:
                    cursor.execute("""
                        INSERT INTO cycle_data
                        (user_id, last_period_date,
                         cycle_length, period_length)
                        VALUES (%s, %s, %s, %s)
                    """, (
                        user_id,
                        last_date,
                        cycle_length,
                        period_length
                    ))

            connection.commit()

            return render_template(
                "cycle_result.html",
                next_period=next_period,
                cycle_length=cycle_length,
                period_length=period_length,
                phase=phase,
                cycle_day=cycle_day,
                insight=insight,
                theme=theme
            )

        # 7. Display saved average on the cycle page
        return render_template(
            "cycle.html",
            theme=theme,
            average_cycle_length=cycle_length
        )

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


@app.route("/trust")
def trust():

    if "user_id" not in session:
        return redirect(url_for("login"))

    return render_template("trust.html")

@app.route("/about-you", methods=["GET", "POST"])
def about_you():

    if "user_id" not in session:
        return redirect(url_for("login"))

    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:

            if request.method == "POST":
                age = request.form["age"]
                primary_goal = request.form["goal"]

                cursor.execute("""
                    UPDATE user_profile
                    SET age = %s,
                        primary_goal = %s
                    WHERE user_id = %s
                """, (age, primary_goal, session["user_id"]))

                connection.commit()

                return redirect(url_for("baseline"))

            # Retrieve previously saved details
            cursor.execute("""
                SELECT age, primary_goal
                FROM user_profile
                WHERE user_id = %s
            """, (session["user_id"],))

            profile = cursor.fetchone()

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()

    return render_template(
        "about_you.html",
        profile=profile
    )

@app.route("/baseline", methods=["GET", "POST"])
def baseline():

    if "user_id" not in session:
        return redirect(url_for("login"))

    if request.method == "POST":

        bleeding_duration = request.form.get("bleeding_duration")

        connection = get_db_connection()

        with connection.cursor() as cursor:
            cursor.execute("""
                UPDATE user_profile
                SET bleeding_duration = %s
                WHERE user_id = %s
            """, (
                bleeding_duration,
                session["user_id"]
            ))

        connection.commit()
        connection.close()

        return redirect(url_for("cycle_history"))

    return render_template("baseline.html")




@app.route("/cycle-history", methods=["GET", "POST"])
def cycle_history():

    if "user_id" not in session:
        return redirect(url_for("login"))

    user_id = session["user_id"]
    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT theme
                FROM user_profile
                WHERE user_id = %s
                LIMIT 1
            """, (user_id,))

            profile = cursor.fetchone()

        theme = (
            profile["theme"]
            if profile and profile.get("theme")
            else "Purple"
        )

        if request.method == "POST":

            dates = []

            for i in range(1, 7):
                date_value = request.form.get(f"cycle_{i}")

                if not date_value:
                    return render_template(
                        "cycle_history.html",
                        theme=theme,
                        error="Please enter all 6 cycle dates."
                    )

                try:
                    period_date = datetime.strptime(
                        date_value, "%Y-%m-%d"
                    ).date()
                except ValueError:
                    return render_template(
                        "cycle_history.html",
                        theme=theme,
                        error="Please enter valid dates."
                    )

                if period_date > datetime.today().date():
                    return render_template(
                        "cycle_history.html",
                        theme=theme,
                        error="Period dates cannot be in the future."
                    )

                dates.append(period_date)

            # Dates must be oldest to newest
            for i in range(5):
                if dates[i] >= dates[i + 1]:
                    return render_template(
                        "cycle_history.html",
                        theme=theme,
                        error="Enter dates from oldest to newest."
                    )

            cycle_lengths = [
                (dates[i + 1] - dates[i]).days
                for i in range(5)
            ]

            if any(length < 15 or length > 60 for length in cycle_lengths):
                return render_template(
                    "cycle_history.html",
                    theme=theme,
                    error="Cycle intervals must be between 15 and 60 days."
                )

            average_cycle_length = round(
                sum(cycle_lengths) / len(cycle_lengths)
            )

            with connection.cursor() as cursor:

                for period_date in dates:
                    cursor.execute("""
                        SELECT id
                        FROM period_history
                        WHERE user_id = %s
                        AND period_start_date = %s
                        LIMIT 1
                    """, (user_id, period_date))

                    if cursor.fetchone():
                        return render_template(
                            "cycle_history.html",
                            theme=theme,
                            error="One or more dates are already saved in your period history."
                        )

                for period_date in dates:
                    cursor.execute("""
                        INSERT INTO period_history
                            (user_id, period_start_date)
                        VALUES (%s, %s)
                    """, (user_id, period_date))

                cursor.execute("""
                    UPDATE user_profile
                    SET typical_cycle_length = %s
                    WHERE user_id = %s
                """, (average_cycle_length, user_id))

            connection.commit()

            return redirect(url_for("reminders"))

        return render_template(
            "cycle_history.html",
            theme=theme
        )

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()

@app.route("/save-push-subscription", methods=["POST"])
def save_push_subscription():

    if "user_id" not in session:
        return {"success": False, "message": "Please login first."}, 401

    subscription = request.get_json(silent=True)

    if not subscription:
        return {"success": False, "message": "Invalid subscription data."}, 400

    endpoint = subscription.get("endpoint")
    keys = subscription.get("keys", {})

    p256dh = keys.get("p256dh")
    auth = keys.get("auth")

    if not endpoint or not p256dh or not auth:
        return {"success": False, "message": "Incomplete subscription data."}, 400
    print("SUBSCRIPTION USER ID:", session.get("user_id"))
    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO push_subscriptions
                    (user_id, endpoint, p256dh, auth)
                VALUES (%s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    user_id = VALUES(user_id),
                    p256dh = VALUES(p256dh),
                    auth = VALUES(auth)
            """, (
                session["user_id"],
                endpoint,
                p256dh,
                auth
            ))

        connection.commit()

        return {
            "success": True,
            "message": "Push subscription saved successfully."
        }, 200

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()

@app.route("/test-push", methods=["POST"])
def test_push():

    if "user_id" not in session:
        return {"success": False, "message": "Please login."}, 401
    print("CURRENT USER ID:", session.get("user_id"))
    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT endpoint, p256dh, auth
                FROM push_subscriptions
                WHERE user_id = %s
                LIMIT 1
            """, (session["user_id"],))

            subscription = cursor.fetchone()

        if not subscription:
            return {
                "success": False,
                "message": "No push subscription found."
            }, 404

        webpush(
            subscription_info={
                "endpoint": subscription["endpoint"],
                "keys": {
                    "p256dh": subscription["p256dh"],
                    "auth": subscription["auth"]
                }
            },
            data=json.dumps({
                "title": "FemAI 💜",
                "body": "Your first server-side push notification is working!",
                "url": "/dashboard"
            }),
            vapid_private_key="private_key.pem",
            vapid_claims={
                "sub": "mailto:admin@example.com"
            }
        )

        return {
            "success": True,
            "message": "Push notification sent!"
        }

    except WebPushException as error:
        return {
            "success": False,
            "message": str(error)
        }, 500

    finally:
        connection.close()

@app.route("/reminders", methods=["GET", "POST"])
def reminders():

    if "user_id" not in session:
        return redirect(url_for("login"))

    connection = get_db_connection()
    print("CURRENT USER ID:", session.get("user_id"))
    user_id = session["user_id"]

    try:

        if request.method == "POST":

            period_reminder = (
                1 if request.form.get("period_reminder") else 0
            )

            daily_tracking = (
                1 if request.form.get("daily_tracking") else 0
            )

            wellness_reminder = (
                1 if request.form.get("wellness_reminder") else 0
            )

            with connection.cursor() as cursor:
                cursor.execute("""
                    UPDATE user_profile
                    SET notifications = %s,
                        daily_tracking = %s,
                        wellness_reminder = %s
                    WHERE user_id = %s
                """, (
                    period_reminder,
                    daily_tracking,
                    wellness_reminder,
                    user_id
                ))

            connection.commit()

            return redirect(url_for("privacy"))

        with connection.cursor() as cursor:

            cursor.execute("""
                SELECT
                    notifications,
                    daily_tracking,
                    wellness_reminder,
                    theme
                FROM user_profile
                WHERE user_id = %s
                LIMIT 1
            """, (user_id,))

            settings = cursor.fetchone()

        theme = (
            settings["theme"]
            if settings and settings.get("theme")
            else "Purple"
        )

        return render_template(
            "reminders.html",
            settings=settings,
            theme=theme
        )

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


@app.route("/privacy", methods=["GET", "POST"])
def privacy():

    if "user_id" not in session:
        return redirect(url_for("login"))

    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:

            if request.method == "POST":

                app_lock = (
                    1 if request.form.get("app_lock") else 0
                )

                pin = request.form.get("pin", "").strip()
                confirm_pin = request.form.get("confirm_pin", "").strip()

                if app_lock == 1:

                    if not pin or not confirm_pin:
                        raise ValueError(
                            "Please enter and confirm your 4-digit PIN."
                        )

                    if not pin.isdigit() or len(pin) != 4:
                        raise ValueError(
                            "PIN must contain exactly 4 digits."
                        )

                    if pin != confirm_pin:
                        raise ValueError(
                            "PIN and Confirm PIN do not match."
                        )

                    pin_hash = generate_password_hash(pin)

                    cursor.execute("""
                        UPDATE user_profile
                        SET app_lock = %s,
                            pin_hash = %s
                        WHERE user_id = %s
                    """, (
                        app_lock,
                        pin_hash,
                        session["user_id"]
                    ))

                else:
                    cursor.execute("""
                        UPDATE user_profile
                        SET app_lock = %s
                        WHERE user_id = %s
                    """, (
                        app_lock,
                        session["user_id"]
                    ))

                connection.commit()
                session["pin_verified"] = True

                return redirect(url_for("theme"))

            cursor.execute("""
                SELECT app_lock, theme
                FROM user_profile
                WHERE user_id = %s
                LIMIT 1
            """, (session["user_id"],))

            profile = cursor.fetchone()

        app_lock = (
            bool(profile["app_lock"])
            if profile else False
        )

        theme = (
            profile["theme"]
            if profile and profile.get("theme")
            else "Purple"
        )

        return render_template(
            "privacy.html",
            app_lock=app_lock,
            theme=theme
        )

    except ValueError as error:
        connection.rollback()

        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT app_lock, theme
                FROM user_profile
                WHERE user_id = %s
                LIMIT 1
            """, (session["user_id"],))

            profile = cursor.fetchone()

        return render_template(
            "privacy.html",
            app_lock=bool(profile["app_lock"]) if profile else False,
            theme=profile.get("theme", "Purple") if profile else "Purple",
            error=str(error)
        )

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()



@app.route("/theme", methods=["GET", "POST"])
def theme():

    if "user_id" not in session:
        return redirect(url_for("login"))

    connection = get_db_connection()

    if request.method == "POST":

        selected_theme = request.form.get("theme")

        allowed_themes = ["Purple", "Rose", "Peach", "Blue"]

        if selected_theme not in allowed_themes:
            connection.close()
            return render_template(
                "theme.html",
                selected_theme="Purple",
                error="Please select a valid theme."
            )

        try:
            with connection.cursor() as cursor:
                cursor.execute("""
                    UPDATE user_profile
                    SET theme = %s
                    WHERE user_id = %s
                """, (selected_theme, session["user_id"]))

            connection.commit()

        except Exception:
            connection.rollback()
            raise

        finally:
            connection.close()

        return redirect(url_for("dashboard"))

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT theme
                FROM user_profile
                WHERE user_id = %s
                LIMIT 1
            """, (session["user_id"],))

            profile = cursor.fetchone()

        selected_theme = (
            profile["theme"]
            if profile and profile["theme"]
            else "Purple"
        )

    finally:
        connection.close()

    return render_template(
        "theme.html",
        selected_theme=selected_theme
    )


@app.route("/health-info")
def health_info():

    if "user_id" not in session:
        return redirect(url_for("login"))

    connection = get_db_connection()
    theme = "Purple"

    try:
        with connection.cursor(pymysql.cursors.DictCursor) as cursor:

            cursor.execute("""
                SELECT theme
                FROM user_profile
                WHERE user_id = %s
                LIMIT 1
            """, (session["user_id"],))

            profile = cursor.fetchone()

            if profile and profile.get("theme"):
                theme = profile["theme"]

    finally:
        connection.close()

    return render_template(
        "health_info.html",
        theme=theme
    )


@app.route('/cycle-health-assessment', methods=['POST'])
def cycle_health_assessment():
    if 'user_id' not in session:
        return redirect(url_for('login'))

    symptoms = request.form.getlist('symptoms')
    user_id = session['user_id']

    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        "SELECT age, theme FROM user_profile WHERE user_id = %s",
        (user_id,)
    )
    profile = cursor.fetchone()

    cursor.execute(
        """
        SELECT period_start_date
        FROM period_history
        WHERE user_id = %s
        """,
        (user_id,)
    )
    history = cursor.fetchall()

    conn.close()

    cycle_data = get_user_cycle_data(user_id)

    if not cycle_data["last_period"]:
        return redirect(url_for('cycle'))
    last_date = cycle_data["last_period"]

    dates = set()

    for row in history:
        value = row['period_start_date']
        if isinstance(value, str):
            value = datetime.strptime(value, '%Y-%m-%d').date()
        dates.add(value)

    if isinstance(last_date, str):
        last_date = datetime.strptime(last_date, '%Y-%m-%d').date()

    dates.add(last_date)
    sorted_dates = sorted(dates)

    intervals = [
        (sorted_dates[i] - sorted_dates[i - 1]).days
        for i in range(1, len(sorted_dates))
    ]

    age = profile['age'] if profile else None
    theme = profile['theme'] if profile else 'Purple'

    assessment = build_health_insights(intervals, symptoms, age)

    last_date = cycle_data["last_period"]
    cycle_length = cycle_data["cycle_length"]
    period_length = cycle_data["period_length"]
    next_period = cycle_data["next_period"]
    cycle_day = cycle_data["cycle_day"]

    phase = get_cycle_phase(
        cycle_day,
        cycle_length,
        period_length
    )

    return render_template(
        'cycle_result.html',
        next_period=next_period,
        cycle_length=cycle_length,
        period_length=period_length,
        phase=phase,
        cycle_day=cycle_day,
        insight="Your cycle prediction is an estimate.",
        theme=theme,
        assessment=assessment,
        selected_symptoms=symptoms
    )


def start_femai_scheduler():

    scheduler = BackgroundScheduler(
        timezone="Asia/Kolkata"
    )

    scheduler.add_job(
        check_femai_reminders,
        trigger="cron",
        minute="*/5",
        id="femai_reminder_checker",
        replace_existing=True,
        max_instances=1
    )

    scheduler.start()

    print("FemAI automatic reminder scheduler started!")

    return scheduler

@app.route('/chatbot')
def chatbot():
    if 'user_id' not in session:
        return redirect(url_for('login'))

    connection = get_db_connection()

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT theme
                FROM user_profile
                WHERE user_id = %s
            """, (session['user_id'],))

            result = cursor.fetchone()

    finally:
        connection.close()

    if result:
        selected_theme = (
            result['theme']
            if isinstance(result, dict)
            else result[0]
        )
    else:
        selected_theme = 'Purple'

    return render_template(
        'chatbot.html',
        selected_theme=selected_theme
    )

@ app.route('/chatbot/history')
def chatbot_history():
        if 'user_id' not in session:
            return {"error": "Please log in first."}, 401

        connection = get_db_connection()

        try:
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT id, message, response, created_at
                    FROM chat_history
                    WHERE user_id = %s
                    ORDER BY created_at ASC, id ASC
                """, (session['user_id'],))

                history = cursor.fetchall()

            for item in history:
                if item["created_at"]:
                    item["created_at"] = item["created_at"].strftime(
                        "%d %b %Y, %I:%M %p"
                    )

            return {"history": history}

        finally:
            connection.close()

@app.route('/chatbot/message', methods=['POST'])
def chatbot_message():
    if 'user_id' not in session:
        return {"error": "Please log in first."}, 401

    data = request.get_json(silent=True) or {}
    message = data.get('message', '').strip()

    if not message or len(message) > 1000:
        return {"error": "Enter a message under 1000 characters."}, 400

    connection = None

    try:
        # Get Gemini response
        response = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=(
                "You are FemAI Health Assistant. "
                "Provide friendly and clear menstrual health education. "
                "Explain periods, cycle phases, PCOS awareness, "
                "menstrual hygiene and general wellness. "
                "Never diagnose diseases or prescribe medicines. "
                "Encourage professional medical care for persistent "
                "or concerning symptoms. "
                "For emergencies, advise urgent medical attention.\n\n"
                "User question: " + message
            )
        )

        if not response.text:
            return {"error": "FemAI could not generate a response. Please try again."}, 502

        ai_reply = response.text

        # Save conversation in MySQL
        connection = get_db_connection()

        with connection.cursor() as cursor:
            sql = """
                INSERT INTO chat_history
                (user_id, message, response)
                VALUES (%s, %s, %s)
            """

            cursor.execute(
                sql,
                (session['user_id'], message, ai_reply)
            )

        connection.commit()

        return {"reply": ai_reply}

    except Exception as e:
        if connection:
            connection.rollback()

        app.logger.exception("FemAI chatbot error")

        if "503" in str(e):
            return {
                "error": "Gemini is currently busy. Please try again in a minute. 💜"
            }, 503

        return {
            "error": "Sorry, FemAI is temporarily unavailable. Please try again."
        }, 500

    finally:
        if connection:
            connection.close()


if __name__ == "__main__":

    scheduler = start_femai_scheduler()

    try:
        app.run(
            debug=True,
            use_reloader=False
        )
    finally:
        scheduler.shutdown()

if __name__ == "__main__":
    app.run(debug=True)
