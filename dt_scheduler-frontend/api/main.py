import os
import sys
import json
import base64
import io
from collections import Counter
from email.utils import parsedate_to_datetime
from flask import Flask, jsonify, request, Response
from icalendar import Calendar, Event
from datetime import datetime, timedelta, timezone
import pytz
from dotenv import load_dotenv

from supabase import create_client, Client
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from google.auth.exceptions import GoogleAuthError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# VERCEL FIX: Add the current directory to the Python path
current_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.append(current_dir)

# Import the master schedule processor we built together!
from schedule_processor import process_full_schedule 

# Load local environment variables (ignored in Vercel production)
load_dotenv()

app = Flask(__name__)

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY")

if SUPABASE_URL and SUPABASE_KEY:
    supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
else:
    print("WARNING: Supabase credentials are missing!")
    supabase = None


def get_gmail_service(access_token):
    """Authenticates using the crowd-sourced token passed from the frontend."""
    # We no longer use local token.json. We trust the Google access_token from the browser!
    creds = Credentials(token=access_token)
    return build('gmail', 'v1', credentials=creds)


def _find_xlsx_part(payload):
    """Recursively searches Gmail MIME parts for an .xlsx attachment (case-insensitive)."""
    if not payload:
        return None, None, None

    filename = payload.get('filename')
    body = payload.get('body', {})
    if filename and filename.lower().endswith('.xlsx'):
        if 'attachmentId' in body:
            return filename, body['attachmentId'], None
        if 'data' in body:
            return filename, None, body['data']

    for part in payload.get('parts', []):
        found_name, found_id, found_data = _find_xlsx_part(part)
        if found_name and (found_id or found_data):
            return found_name, found_id, found_data

    return None, None, None


def _extract_email_timestamp(msg):
    """Extracts a guaranteed timezone-aware UTC/offset datetime from a Gmail message."""
    email_date_str = None
    for header in msg.get('payload', {}).get('headers', []):
        if header.get('name', '').lower() == 'date':
            email_date_str = header.get('value')
            break

    if email_date_str:
        try:
            dt = parsedate_to_datetime(email_date_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception as e:
            print(f"Warning: Could not parse email Date header '{email_date_str}': {e}")

    internal_date_ms = msg.get('internalDate')
    if internal_date_ms:
        try:
            return datetime.fromtimestamp(int(internal_date_ms) / 1000.0, tz=timezone.utc)
        except Exception:
            pass

    return datetime.now(timezone.utc)


def fetch_latest_schedule_email(service):
    """
    Grabs the latest email with an .xlsx attachment, strictly from Jacky's email to prevent spoofing.
    Re-raises Google auth/API errors so callers can distinguish expired tokens from missing emails.
    """
    # SECURITY PATCH: Hardcoded to ONLY accept emails from Jacky's known address.
    query = 'from:dreamteahousejacky@gmail.com has:attachment filename:xlsx'
    results = service.users().messages().list(userId='me', q=query, maxResults=5).execute()
    messages = results.get('messages', [])

    if not messages:
        return None, None, None

    for message_ref in messages:
        msg_id = message_ref['id']
        msg = service.users().messages().get(userId='me', id=msg_id).execute()

        filename, attachment_id, inline_data = _find_xlsx_part(msg.get('payload', {}))
        if not filename or (not attachment_id and not inline_data):
            continue

        email_timestamp = _extract_email_timestamp(msg)

        if attachment_id:
            attachment = service.users().messages().attachments().get(
                userId='me', messageId=msg_id, id=attachment_id
            ).execute()
            raw_b64 = attachment['data']
        else:
            raw_b64 = inline_data

        file_data = base64.urlsafe_b64decode(raw_b64.encode('UTF-8'))
        file_stream = io.BytesIO(file_data)

        return filename, file_stream, email_timestamp

    return None, None, None


def get_schedule_data(employee_name, force_sync=False, access_token=None, req_month=None, req_year=None, skip_sync=False):
    """
    Core Logic: Implements the 24-hour TTL Cache and Crowd-Sourced Sync.
    Returns: (shifts_list, metadata_dict, sync_status, error_message)
    """
    employee_key = employee_name.strip().lower()
    
    if not supabase:
        return None, None, "ERROR", "Database connection failed."

    try:
        # 1. FETCH CACHE FROM DATABASE
        is_historical = req_month is not None and req_year is not None
        
        if is_historical:
            response = supabase.table('schedules').select('*').eq('year', int(req_year)).eq('month', int(req_month)).order('period', desc=True).execute()
            db_records = response.data
            db_record = db_records[0] if len(db_records) > 0 else None
        else:
            edmonton_tz = pytz.timezone('America/Edmonton')
            current_time_local = datetime.now(edmonton_tz)
            curr_year = current_time_local.year
            curr_month = current_time_local.month
            curr_period = 1 if current_time_local.day <= 15 else 2

            if curr_period == 2:
                prev_year = curr_year
                prev_month = curr_month
                prev_period = 1
            else:
                if curr_month == 1:
                    prev_year = curr_year - 1
                    prev_month = 12
                    prev_period = 2
                else:
                    prev_year = curr_year
                    prev_month = curr_month - 1
                    prev_period = 2

            filter_str = f"year.gt.{prev_year},and(year.eq.{prev_year},month.gt.{prev_month}),and(year.eq.{prev_year},month.eq.{prev_month},period.gte.{prev_period})"
            response = supabase.table('schedules').select('*').or_(filter_str).order('year', desc=True).order('month', desc=True).order('period', desc=True).execute()
            db_records = response.data
            db_record = db_records[0] if len(db_records) > 0 else None

        current_time = datetime.now(timezone.utc)
        needs_sync = True
        sync_status = "OK"

        if is_historical:
            needs_sync = False
            print(f"HISTORICAL FETCH: Month {req_month}, Year {req_year}. Skipping Sync.")
        elif skip_sync:
            needs_sync = False
            print(f"SKIP SYNC: Returning cached schedule for {employee_name}.")
        elif db_record and db_record.get('last_synced_at'):
            last_synced = datetime.fromisoformat(db_record['last_synced_at'].replace('Z', '+00:00'))
            if not force_sync and (current_time - last_synced) < timedelta(hours=24):
                needs_sync = False
                print(f"CACHE HIT: TTL active. Skipping Gmail for {employee_name}.")

        # 2. CROWD-SOURCED SYNC ENGINE
        if needs_sync:
            print(f"SYNC TRIGGERED (Force: {force_sync}).")
            if not access_token:
                print("SYNC BLOCKED: No Google access token provided by the client.")
                sync_status = "TOKEN_REQUIRED"
            else:
                filename, file_stream, email_date = None, None, None
                gmail_fetch_ok = False
                try:
                    print("SYNC AUTHORIZED: Access token provided. Checking inbox...")
                    gmail_service = get_gmail_service(access_token)
                    filename, file_stream, email_date = fetch_latest_schedule_email(gmail_service)
                    gmail_fetch_ok = True
                except HttpError as http_err:
                    status_code = getattr(http_err.resp, 'status', None)
                    print(f"SYNC FAILED: Gmail API HttpError (status={status_code}): {http_err}")
                    if status_code in (401, 403):
                        sync_status = "TOKEN_EXPIRED"
                    else:
                        sync_status = "SYNC_ERROR"
                except GoogleAuthError as auth_err:
                    print(f"SYNC FAILED: Google auth error: {auth_err}")
                    sync_status = "TOKEN_EXPIRED"
                except Exception as e:
                    print(f"SYNC FAILED: Unexpected error contacting Gmail API: {e}")
                    sync_status = "SYNC_ERROR"

                if gmail_fetch_ok:
                    if not file_stream:
                        print("SYNC FAILED: Could not find schedule email from Jacky in this inbox.")
                        sync_status = "EMAIL_NOT_FOUND"
                    else:
                        try:
                            db_email_time = None
                            if db_record and db_record.get('email_timestamp'):
                                db_email_time = datetime.fromisoformat(db_record['email_timestamp'].replace('Z', '+00:00'))
                                if db_email_time.tzinfo is None:
                                    db_email_time = db_email_time.replace(tzinfo=timezone.utc)

                            # COMPARE TIMESTAMPS
                            # - Strictly older email in this user's inbox: always ignore
                            # - Same email timestamp: skip during routine TTL sync, but allow re-parse on explicit force_sync
                            is_strictly_older = db_record and db_email_time and email_date < db_email_time
                            is_same_email = db_record and db_email_time and email_date == db_email_time

                            if is_strictly_older or (is_same_email and not force_sync):
                                print("GATEKEEPER: Email is stale (older or same). Ignoring attachment. Resetting TTL clock.")
                                supabase.table('schedules').update({
                                    "last_synced_at": current_time.isoformat()
                                }).eq('id', db_record['id']).execute()
                                db_record['last_synced_at'] = current_time.isoformat()
                            else:
                                print(f"GATEKEEPER: Parsing Excel attachment '{filename}' (sent {email_date.isoformat()})...")
                                master_schedule_dict, start_date, end_date = process_full_schedule(
                                    file_stream, file_name=filename, email_date=email_date
                                )

                                period_counts = Counter()
                                if master_schedule_dict:
                                    for emp, emp_shifts in master_schedule_dict.items():
                                        for shift in emp_shifts:
                                            try:
                                                dt = datetime.strptime(shift['start']['dateTime'], "%Y-%m-%dT%H:%M:%S")
                                                period_counts[(dt.year, dt.month, 1 if dt.day <= 15 else 2)] += 1
                                            except Exception:
                                                continue

                                if not period_counts:
                                    print(f"SYNC FAILED: Found attachment '{filename}' but parsed 0 shifts.")
                                    sync_status = "PARSE_FAILED"
                                else:
                                    year, month, period = period_counts.most_common(1)[0][0]
                                    print(f"SYNC PARSED: Saving schedule for {year}-{month:02d} period {period}.")

                                    new_record_data = {
                                        "year": year,
                                        "month": month,
                                        "period": period,
                                        "email_timestamp": email_date.isoformat(),
                                        "last_synced_at": current_time.isoformat(),
                                        "schedule_data": master_schedule_dict
                                    }

                                    period_check = supabase.table('schedules').select('*').eq('year', year).eq('month', month).eq('period', period).execute()
                                    if len(period_check.data) > 0:
                                        supabase.table('schedules').update(new_record_data).eq('id', period_check.data[0]['id']).execute()
                                    else:
                                        supabase.table('schedules').insert(new_record_data).execute()

                                    fresh_response = supabase.table('schedules').select('*').or_(filter_str).order('year', desc=True).order('month', desc=True).order('period', desc=True).execute()
                                    db_records = fresh_response.data
                                    db_record = db_records[0] if len(db_records) > 0 else new_record_data
                        except Exception as e:
                            import traceback
                            traceback.print_exc()
                            print(f"SYNC FAILED: Error processing or saving schedule: {e}")
                            sync_status = "SYNC_ERROR"

        # 4. RETURN THE DATA (Even if sync failed, we return the stale cache if we have it)
        if not db_records:
             return None, None, sync_status, "Database is completely empty and no emails found for this period."
             
        shifts = []
        for record in db_records:
            if employee_key == "master":
                for emp, emp_shifts in record.get('schedule_data', {}).items():
                    for shift in emp_shifts:
                        shift_with_name = shift.copy()
                        shift_with_name['employee'] = emp
                        shifts.append(shift_with_name)
            else:
                shifts.extend(record.get('schedule_data', {}).get(employee_key, []))
            
        shifts.sort(key=lambda x: x.get('start', {}).get('dateTime', x.get('start', {}).get('date', '')))

        return shifts, db_record, sync_status, None

    except Exception as e:
        import traceback
        traceback.print_exc()
        return None, None, "ERROR", str(e)

import uuid
import hashlib
# from icalendar import Calendar, Event, Timezone, TimezoneStandard, TimezoneDaylight - Removed since we are manually constructing the ICS to bypass folding rules

def generate_ics_from_shifts(shifts, employee_name):
    """Helper to convert JSON shifts back into a downloadable .ics file"""
    import pytz
    from datetime import datetime, timezone

    edmonton_tz = pytz.timezone('America/Edmonton')
    
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Dream Tea Schedule Portal//jakozeng.ca//",
        "CALSCALE:GREGORIAN"
    ]
    
    dtstamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    
    for shift in shifts:
        start_dt_local = edmonton_tz.localize(datetime.strptime(shift['start']['dateTime'], "%Y-%m-%dT%H:%M:%S"))
        end_dt_local = edmonton_tz.localize(datetime.strptime(shift['end']['dateTime'], "%Y-%m-%dT%H:%M:%S"))
        
        start_dt_utc = start_dt_local.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        end_dt_utc = end_dt_local.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        
        # Fresh UID to bypass Google Calendar deduplication during re-imports
        new_uid = f"new-{uuid.uuid4().hex}@jakozeng.ca"
        
        # Strip newlines from summary and description to prevent ICS corruption
        summary = shift.get('summary', '').replace('\n', ' ').replace('\r', '')
        description = shift.get('description', '').replace('\n', ' ').replace('\r', '')
        
        lines.append("BEGIN:VEVENT")
        lines.append(f"SUMMARY:{summary}")
        lines.append(f"DTSTART:{start_dt_utc}")
        lines.append(f"DTEND:{end_dt_utc}")
        lines.append(f"DTSTAMP:{dtstamp}")
        lines.append(f"UID:{new_uid}")
        if description:
            lines.append(f"DESCRIPTION:{description}")
        lines.append("END:VEVENT")
        
    lines.append("END:VCALENDAR")
    lines.append("") # Add a blank string to ensure trailing CRLF when joined
    
    # Manually join with strict CRLF to ensure compliance without line folding
    ics_string = "\r\n".join(lines)
    return ics_string.encode('utf-8')


def get_token_from_header():
    """Extracts the Bearer token from the incoming request headers."""
    auth_header = request.headers.get('Authorization')
    if auth_header and auth_header.startswith('Bearer '):
        return auth_header.split(' ')[1]
    return None


@app.route('/api/status', methods=['GET'])
def status_check():
    return jsonify({"status": "online", "service": "Dream Tea Nexus API", "version": "4.0-Crowdsourced"})


@app.route('/api/schedule', methods=['GET'])
def get_schedule_json():
    """JSON ENDPOINT: Used by the React Dashboard to display the schedule visually."""
    employee_name = request.args.get('name')
    force_sync = request.args.get('force_sync', 'false').lower() == 'true'
    skip_sync = request.args.get('skip_sync', 'false').lower() == 'true'
    req_month = request.args.get('month')
    req_year = request.args.get('year')
    access_token = get_token_from_header()
    
    if not employee_name:
        return jsonify({"error": "Name parameter is required"}), 400

    shifts, metadata, sync_status, error = get_schedule_data(
        employee_name, force_sync, access_token, req_month, req_year, skip_sync=skip_sync
    )
    
    if error and not shifts:
        return jsonify({"error": error, "sync_status": sync_status}), 500
        
    return jsonify({
        "employee": employee_name,
        "shifts": shifts,
        "sync_status": sync_status,
        "metadata": {
            "email_timestamp": metadata.get('email_timestamp') if metadata else None,
            "last_synced_at": metadata.get('last_synced_at') if metadata else None,
            "year": metadata.get('year') if metadata else None,
            "month": metadata.get('month') if metadata else None,
            "period": metadata.get('period') if metadata else None
        }
    })


@app.route('/api/download-schedule', methods=['GET'])
def download_schedule():
    """ICS ENDPOINT: Still works identically, routing through the cache."""
    employee_name = request.args.get('name')
    force_sync = request.args.get('force_sync', 'false').lower() == 'true'
    req_month = request.args.get('month')
    req_year = request.args.get('year')
    access_token = get_token_from_header()
    
    if not employee_name:
        return jsonify({"error": "Name parameter is required"}), 400

    shifts, metadata, sync_status, error = get_schedule_data(employee_name, force_sync, access_token, req_month, req_year)

    if error and not shifts:
        return jsonify({"error": error}), 500
    if not shifts or len(shifts) == 0:
        return jsonify({"error": f"No shifts found for {employee_name}."}), 404

    # The get_schedule_data function returns multiple periods (current and previous)
    # For the ICS download, we strictly want ONLY the most recent period.
    # 'metadata' contains the db_record for the most recent period.
    if metadata and 'schedule_data' in metadata:
        employee_key = employee_name.strip().lower()
        recent_shifts = []
        if employee_key == "master":
            for emp, emp_shifts in metadata.get('schedule_data', {}).items():
                for shift in emp_shifts:
                    shift_with_name = shift.copy()
                    shift_with_name['employee'] = emp
                    recent_shifts.append(shift_with_name)
        else:
            recent_shifts.extend(metadata.get('schedule_data', {}).get(employee_key, []))
            
        recent_shifts.sort(key=lambda x: x.get('start', {}).get('dateTime', x.get('start', {}).get('date', '')))
        shifts = recent_shifts
        
        if not shifts or len(shifts) == 0:
            return jsonify({"error": f"No recent shifts found for {employee_name}."}), 404

    ics_data = generate_ics_from_shifts(shifts, employee_name)
    
    filename = f"{employee_name.title()} schedule.ics"
    if metadata and metadata.get('month') and metadata.get('period'):
        import calendar
        from datetime import datetime
        import pytz
        
        month_name = calendar.month_name[metadata['month']]
        day_range = "1-15" if metadata['period'] == 1 else "16-31"
        
        date_suffix = ""
        email_timestamp_str = metadata.get('email_timestamp')
        if email_timestamp_str:
            try:
                dt = datetime.fromisoformat(email_timestamp_str.replace('Z', '+00:00'))
                edmonton_tz = pytz.timezone('America/Edmonton')
                dt_edmonton = dt.astimezone(edmonton_tz)
                # Using %H:%M as requested (browsers like Chrome may automatically sanitize the colon to an underscore for Windows file systems)
                date_suffix = f" ({dt_edmonton.strftime('%d-%m-%Y %H:%M')})"
            except Exception:
                pass
                
        filename = f"{employee_name.title()} {month_name} {day_range} schedule{date_suffix}.ics"
    
    return Response(
        ics_data,
        mimetype='text/calendar',
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


if __name__ == '__main__':
    app.run(port=5328)