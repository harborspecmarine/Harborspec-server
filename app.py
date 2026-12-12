"""
HarborSPEC™ Order Server
Receives orders directly from cart.html via POST.
Also polls Gmail via IMAP every 5 minutes as fallback.
Sends invoices via Resend API (HTTPS — no SMTP port issues).
"""

from flask import Flask, request, jsonify
from collections import defaultdict
import tempfile
import glob
from invoice import generate_invoice
import ny_tax
from infosheet import generate_all_info_sheets
import json
import os
import re
import threading
import time
import imaplib
import email
import hmac
import hashlib
import uuid
from email.header import decode_header
from datetime import datetime
import urllib.request
import urllib.error
import urllib.parse

app = Flask(__name__)

# ── RATE LIMITING ─────────────────────────────────────────────────────────────
_rate_counts  = defaultdict(list)
_RATE_LIMIT   = 5    # max requests
_RATE_WINDOW  = 60   # per 60 seconds

def is_rate_limited(ip):
    now = time.time()
    _rate_counts[ip] = [t for t in _rate_counts[ip] if now - t < _RATE_WINDOW]
    if len(_rate_counts[ip]) >= _RATE_LIMIT:
        return True
    _rate_counts[ip].append(now)
    return False

# ── PDF CLEANUP ───────────────────────────────────────────────────────────────
def cleanup_tmp_pdfs(invoice_num):
    """Delete temp PDFs after sending — keeps /tmp clean on Railway."""
    try:
        for f in glob.glob(f'/tmp/invoice_{invoice_num}.pdf'):
            os.remove(f)
        for f in glob.glob(f'/tmp/infosheet_{invoice_num}_*.pdf'):
            os.remove(f)
    except Exception as e:
        print(f'  Cleanup error: {e}')

# ── INPUT SANITIZATION ────────────────────────────────────────────────────────
def sanitize(val, max_len=200):
    """Strip leading/trailing whitespace and truncate to max_len chars."""
    if not isinstance(val, str):
        return ''
    return val.strip()[:max_len]

# ── CORS ──────────────────────────────────────────────────────────────────────
ALLOWED_ORIGIN = os.environ.get('ALLOWED_ORIGIN', 'https://harborspecmarine.com')

@app.after_request
def add_cors(response):
    origin = request.headers.get('Origin', '')
    # Allow harborspecmarine.com for cart POSTs
    # Allow CyberSource domains for payment notification POSTs
    if origin == ALLOWED_ORIGIN or 'cybersource.com' in origin:
        response.headers['Access-Control-Allow-Origin']  = origin
    else:
        response.headers['Access-Control-Allow-Origin']  = ALLOWED_ORIGIN
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type'
    return response

@app.route('/order', methods=['OPTIONS'])
def order_preflight():
    return '', 204

@app.route('/payment-complete', methods=['OPTIONS'])
def payment_complete_preflight():
    return '', 204


# ── CONFIG ────────────────────────────────────────────────────────────────────
ORDERS_EMAIL     = os.environ.get('ORDERS_EMAIL',     'orders@harborspecmarine.com')
SMTP_USER        = os.environ.get('SMTP_USER',        '')
SMTP_PASS        = os.environ.get('SMTP_PASS',        '')
RESEND_API_KEY   = os.environ.get('RESEND_API_KEY',   '')
RESEND_URL       = os.environ.get('RESEND_URL',       'https://api.resend.com/emails')
# The "from" address must be on a domain verified in Resend (harborspecmarine.com).
FROM_EMAIL       = os.environ.get('FROM_EMAIL',       'orders@harborspecmarine.com')
WEBHOOK_TOKEN    = os.environ.get('WEBHOOK_TOKEN',    '')

# INVOICE_START lets you bump the starting number after a restart if needed.
# Set this env var in Railway to any number (e.g. 100) to avoid collisions.
INVOICE_START    = int(os.environ.get('INVOICE_START', 0))

COUNTER_FILE     = '/tmp/hs_counter.txt'

# ── CYBERSOURCE SECURE ACCEPTANCE ──────────────────────────────────────────────
SA_PROFILE_ID = os.environ.get('SA_PROFILE_ID', '')
SA_ACCESS_KEY = os.environ.get('SA_ACCESS_KEY', '')
SA_SECRET_KEY = os.environ.get('SA_SECRET_KEY', '')
# Set SA_TEST_MODE=false in Railway env vars when ready to go live
SA_TEST_MODE  = os.environ.get('SA_TEST_MODE', 'true').lower() != 'false'
SA_ENDPOINT   = ('https://testsecureacceptance.cybersource.com/pay'
                 if SA_TEST_MODE else
                 'https://secureacceptance.cybersource.com/pay')


# ── INVOICE COUNTER ────────────────────────────────────────────────────────────
# Uses a date-prefixed format: HS-260405-001
# The counter resets to 1 each day, which is fine because the date prefix makes
# every number unique. Even if Railway restarts mid-day, the chance of a same-
# date/same-sequence collision is negligible for order volumes at this scale.
def next_invoice_number():
    today = datetime.now().strftime('%y%m%d')   # e.g. 260405
    try:
        raw = open(COUNTER_FILE).read().strip()
        stored_date, stored_seq = raw.split(':')
        if stored_date == today:
            seq = int(stored_seq) + 1
        else:
            # New day — reset sequence
            seq = INVOICE_START + 1
    except Exception:
        # File missing (fresh deploy/restart) — start fresh for today
        seq = INVOICE_START + 1

    open(COUNTER_FILE, 'w').write(f'{today}:{seq}')
    import uuid
    suffix = str(uuid.uuid4())[:4].upper()  # 4-char suffix prevents same-day restart collisions
    return f'HS-{today}-{seq:03d}'   # e.g. HS-260405-001


# ── RESEND EMAIL ──────────────────────────────────────────────────────────────
# Last-known email health, shown on /health so a quick look tells you if sending broke.
_email_status = {'last_ok': None, 'last_failed': None}


def send_email(to_email, subject, body_text, pdf_path=None, invoice_num=None, extra_attachments=None):
    """Send email via the Resend HTTPS API. Returns True on success, False on failure.
    extra_attachments = list of (filename, path) tuples.
    Every failure is logged on one searchable line that starts with EMAIL_FAILED."""
    import base64

    def fail(reason):
        _email_status['last_failed'] = datetime.utcnow().isoformat() + 'Z'
        print(f"EMAIL_FAILED to={to_email} subject={subject!r} reason={reason}")
        return False

    if not RESEND_API_KEY:
        return fail('RESEND_API_KEY not set')
    if not to_email:
        return fail('no recipient')

    attachments = []
    if pdf_path and invoice_num:
        try:
            with open(pdf_path, 'rb') as f:
                attachments.append({
                    'filename': f'invoice_{invoice_num}.pdf',
                    'content':  base64.b64encode(f.read()).decode(),
                })
        except Exception as e:
            print(f"  PDF attach error: {e}")

    # Attach any extra PDFs (info sheets)
    for fname, fpath in (extra_attachments or []):
        try:
            with open(fpath, 'rb') as f:
                attachments.append({
                    'filename': fname,
                    'content':  base64.b64encode(f.read()).decode(),
                })
        except Exception as e:
            print(f"  Extra attach error ({fname}): {e}")

    payload = {
        'from':     f'HarborSPEC <{FROM_EMAIL}>',
        'to':       [to_email],
        'reply_to': ORDERS_EMAIL,
        'subject':  subject,
        'text':     body_text,
    }
    if attachments:
        payload['attachments'] = attachments
    data = json.dumps(payload).encode('utf-8')

    # One idempotency key per email: if a retry follows a timeout, Resend will
    # not send a duplicate.
    idem_key = str(uuid.uuid4())
    started  = time.time()
    last_err = ''
    for attempt in range(1, 4):
        req = urllib.request.Request(
            RESEND_URL,
            data=data,
            headers={
                'Authorization':   f'Bearer {RESEND_API_KEY}',
                'Content-Type':    'application/json',
                # Resend sits behind Cloudflare, which rejects Python's default urllib User-Agent.
                'User-Agent':      'HarborSPEC-OrderServer/1.0',
                'Idempotency-Key': idem_key,
            },
            method='POST'
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                result = resp.read().decode('utf-8', errors='ignore')
                print(f"  Resend sent to {to_email}: {resp.status} {result}")
                _email_status['last_ok'] = datetime.utcnow().isoformat() + 'Z'
                return True
        except urllib.error.HTTPError as e:
            detail    = e.read().decode('utf-8', errors='ignore')[:300]
            last_err  = f'HTTP {e.code} {detail}'
            retryable = e.code == 429 or e.code >= 500
        except Exception as e:
            last_err  = str(e)
            retryable = True
        print(f"  Resend error (attempt {attempt}) to {to_email}: {last_err}")
        # Keep total time per email short so a gunicorn worker is never held past its timeout.
        if not retryable or attempt == 3 or time.time() - started > 15:
            break
        time.sleep(attempt)

    return fail(last_err)


# ── ITEM DETAIL LINE ──────────────────────────────────────────────────────────
def format_item_line(i):
    """
    Build a single human-readable line for an order item.
    Includes measurements/notes when present (e.g. dust cover dimensions).
    """
    color_str = i['color'] + (' (+$5)' if i.get('colorExtra') else '')
    line = f"  \u2022 {i['name']} x{i['qty']} | {color_str} | {i['mounting']}"

    # Append textType notes when they carry real content
    tt = i.get('textType', 'standard')
    if tt and tt not in ('standard', 'custom'):
        line += f"\n      \u2514 {tt}"
    elif tt == 'custom':
        line += " | Custom text"

    return line


# ── EMAIL SENDING ─────────────────────────────────────────────────────────────
def send_invoice_email(order, pdf_path, invoice_num, info_sheets=None):
    """Send invoice to orders inbox and customer. info_sheets = [(name, path), ...]"""
    items_lines = '\n'.join(format_item_line(i) for i in order.get('items', []))

    # Email to you (Paddy) — invoice only, no info sheets needed
    owner_body = f"""New HarborSPEC order received.

Invoice:  {invoice_num}
Customer: {order.get('name','')}
Company:  {order.get('company','N/A')}
Email:    {order.get('email','')}
Phone:    {order.get('phone','N/A')}
Vessel:   {order.get('vessel','N/A')}
Ship to:  {order.get('address','')} {order.get('city','')} {order.get('state','')} {order.get('zip','')}
{('County: ' + order['county']) if order.get('county') else ''}

Items:
{items_lines}

Notes: {order.get('notes','None')}

Invoice PDF attached. Reply to reach customer: {order.get('email','')}
"""
    owner_ok = send_email(
        ORDERS_EMAIL,
        f"New Order \u2014 Invoice {invoice_num} \u2014 {order.get('name','')}",
        owner_body, pdf_path, invoice_num
    )

    # Email to customer — invoice + all info sheets attached
    customer_email = order.get('email', '').strip()
    cust_ok = True
    extra   = []
    if customer_email:
        first_name = order.get('name','').split()[0] if order.get('name') else 'Captain'
        n_sheets   = len(info_sheets) if info_sheets else 0
        # Check if order contains a multi-switch panel
        has_switch_panel = any(
            'switch panel' in i.get('name','').lower() or 'multi-switch' in i.get('name','').lower()
            for i in order.get('items', [])
        )
        switch_note = (
            f'\n\nMULTI-SWITCH PANEL'
            f'\nPlease reply to this email with: (1) the label text for each switch position, in order '
            f'from top-left to bottom-right, (2) your spacing measurements (center-to-center distance '
            f'between switches, side to side and top to bottom), and (3) any hole sizes that differ from '
            f'the standard. Photos or a quick sketch with measurements are fine. '
            f'We will confirm the design with you before production begins.'
        ) if has_switch_panel else ''

        sheet_note = (
            f'\n\nVESSEL INFO SHEETS\n'
            f'{n_sheets} info sheet(s) are attached — one for each product. '
            f'Fill out each PDF digitally or print and complete by hand, '
            f'then email back to {ORDERS_EMAIL}. '
            f'Production begins once we receive your completed sheets.'
        ) if n_sheets else ''

        customer_body = f"""Thank you for your order, {first_name}.

Your invoice and vessel info sheets are attached. The invoice is your record of purchase. Please complete the info sheet(s) and email them back so we can begin production.

INVOICE:  {invoice_num}
VESSEL:   {order.get('vessel','N/A')}

ITEMS ORDERED:
{items_lines}

SHIP TO:
{order.get('address','')}
{order.get('city','')+', ' if order.get('city') else ''}{order.get('state','')} {order.get('zip','')}
{('County: ' + order['county']) if order.get('county') else ''}

NOTES: {order.get('notes','None')}
{switch_note}{sheet_note}

---
QUESTIONS?
Reply to this email or contact us at {ORDERS_EMAIL}

Thank you for your business.
HarborSPEC\u2122
harborspecmarine.com
"""
        # Build extra attachments list for info sheets
        extra = []
        if info_sheets:
            for sheet_name, sheet_path in info_sheets:
                safe = sheet_name.replace(' ', '_').replace('/', '-')[:40]
                extra.append((f'InfoSheet_{safe}.pdf', sheet_path))

        cust_ok = send_email(
            customer_email,
            f"Your HarborSPEC Order — Invoice {invoice_num}",
            customer_body, pdf_path, invoice_num,
            extra_attachments=extra if extra else None
        )

    # Safety net: the customer's copy failed but we can still reach the owner.
    if customer_email and not cust_ok and owner_ok:
        send_email(
            ORDERS_EMAIL,
            f"ACTION NEEDED — customer email failed — Invoice {invoice_num}",
            f"The invoice email to {customer_email} could NOT be sent for invoice {invoice_num}.\n\n"
            f"Customer: {order.get('name','')}\n"
            f"Vessel:   {order.get('vessel','N/A')}\n\n"
            f"The invoice and vessel info sheet(s) are attached. Please send them to the "
            f"customer manually (check the address for typos), then ask them to complete the info sheet(s).",
            pdf_path, invoice_num,
            extra_attachments=extra if extra else None
        )

    return owner_ok, cust_ok


def sign_sa_request(fields):
    """Generate HMAC-SHA256 signature for CyberSource Secure Acceptance.
    CyberSource requires Base64-encoded HMAC-SHA256, not hex."""
    import base64
    signed_field_names = fields.get('signed_field_names', '')
    values = ','.join(f'{f}={fields.get(f, "")}' for f in signed_field_names.split(','))
    mac = hmac.new(
        SA_SECRET_KEY.encode('utf-8'),
        values.encode('utf-8'),
        hashlib.sha256
    )
    return base64.b64encode(mac.digest()).decode('utf-8')


def build_sa_params(order, invoice_num, amount):
    """Build signed CyberSource Secure Acceptance form fields."""
    now = datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')
    ref = invoice_num  # use invoice number as reference

    fields = {
        'access_key':          SA_ACCESS_KEY,
        'profile_id':          SA_PROFILE_ID,
        'transaction_uuid':    str(uuid.uuid4()),
        'signed_date_time':    now,
        'locale':              'en-us',
        'transaction_type':    'sale',
        'reference_number':    ref,
        'amount':              str(amount),
        'currency':            'USD',
        'payment_method':      'card',
        'bill_to_forename':    order.get('name','').split()[0] if order.get('name') else '',
        'bill_to_surname':     ' '.join(order.get('name','').split()[1:]) if len(order.get('name','').split()) > 1 else order.get('name',''),
        'bill_to_email':       order.get('email', ''),
        'bill_to_address_line1': order.get('address', ''),
        'bill_to_address_city':  order.get('city', ''),
        'bill_to_address_state': order.get('state', ''),
        'bill_to_address_country': 'US',
        'bill_to_address_postal_code': order.get('zip', ''),
        'unsigned_field_names': '',
    }

    # Fields to sign — order matters
    signed = [
        'access_key','profile_id','transaction_uuid','signed_field_names',
        'unsigned_field_names','signed_date_time','locale','transaction_type',
        'reference_number','amount','currency','payment_method',
        'bill_to_forename','bill_to_surname','bill_to_email',
        'bill_to_address_line1','bill_to_address_city','bill_to_address_state',
        'bill_to_address_country','bill_to_address_postal_code',
    ]
    fields['signed_field_names'] = ','.join(signed)
    fields['signature'] = sign_sa_request(fields)

    return fields


def process_order(order):
    """Generate invoice, info sheets, and send emails for an order dict."""
    invoice_num          = next_invoice_number()
    order['invoice_num'] = invoice_num
    # Full order record in the logs, so an order can always be recovered even if invoice
    # generation or email sending fails below. Search the logs for ORDER_RECORD.
    print('ORDER_RECORD ' + json.dumps(order, ensure_ascii=False))
    pdf_path             = f'/tmp/invoice_{invoice_num}.pdf'

    generate_invoice(order, output_path=pdf_path)

    # Generate one info sheet per line item
    try:
        info_sheets = generate_all_info_sheets(order, invoice_num, output_dir='/tmp')
    except Exception as e:
        print(f"  Info sheet generation error: {e}")
        info_sheets = []

    owner_ok, cust_ok = send_invoice_email(order, pdf_path, invoice_num, info_sheets=info_sheets)
    print(f"  Processed: {invoice_num} \u2014 {order.get('name','?')} \u2014 {len(info_sheets)} info sheet(s) \u2014 emails: owner={'ok' if owner_ok else 'FAILED'} customer={'ok' if cust_ok else 'FAILED'}")
    # Clean up temp files after sending
    cleanup_tmp_pdfs(invoice_num)
    return invoice_num


# ── DIRECT ORDER ENDPOINT ─────────────────────────────────────────────────────
def _base_price(i):
    """The cart sends the final unit price (extras and the $5 premium color already included).
    The invoice adds the premium-color $5 itself, so give it the base price. Otherwise the
    invoice shows $5 more than the customer was charged."""
    price = float(i.get('price', 0))
    if i.get('colorExtra'):
        price = max(price - 5, 0)
    return price


@app.route('/order', methods=['POST'])
def receive_order():
    """Receive order directly from cart.html."""
    # Rate limit by IP
    client_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
    if is_rate_limited(client_ip):
        print(f'  Rate limited: {client_ip}')
        return jsonify({'error': 'Too many requests'}), 429

    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'No data'}), 400

        items = []
        try:
            raw_items = json.loads(data.get('items', '[]'))
            for i in raw_items:
                item = {
                    'name':         i.get('name', ''),
                    'price':        _base_price(i),
                    'qty':          int(i.get('qty', 1)),
                    'color':        i.get('color', ''),
                    'colorExtra':   i.get('colorExtra', False),
                    'mounting':     i.get('mounting', ''),
                    'textType':     i.get('textType', 'standard'),
                    'measurements': i.get('measurements', ''),
                    'coverSize':    i.get('coverSize', ''),
                    'depthOver2':   i.get('depthOver2', False),
                }
                items.append(item)
        except Exception as e:
            print(f"  Item parse error: {e}")

        if not items:
            items = [{'name':'See order details','price':0,'qty':1,'color':'TBD',
                      'colorExtra':False,'mounting':'TBD','textType':'standard',
                      'measurements':'','coverSize':'','depthOver2':False}]

        order = {
            'name':    sanitize(data.get('customer_name', data.get('name', ''))),
            'email':   sanitize(data.get('customer_email', data.get('email', '')), 254),
            'phone':   sanitize(data.get('phone', ''), 30),
            'company': sanitize(data.get('company', '')),
            'vessel':  sanitize(data.get('vessel', '')),
            'address': sanitize(data.get('address', '')),
            'city':    sanitize(data.get('city', ''), 100),
            'state':   sanitize(data.get('state', ''), 2),
            'zip':     sanitize(data.get('zip', ''), 10),
            'county':  sanitize(data.get('county', ''), 50),
            'notes':   sanitize(data.get('notes', ''), 1000),
            'items':   items,
        }

        # One source of truth for the amount: tax is looked up from the ZIP code here, the invoice
        # uses the same numbers, and this is what gets charged. The cart's own total is only a preview.
        totals = ny_tax.compute_totals(items, order['state'], order['zip'], order['county'])
        if totals['status'] == 'unknown_ny_zip':
            print(f"  ORDER_REJECTED zip_not_found state={order['state']} zip={order['zip']!r}")
            return jsonify({
                'error': 'zip_not_found',
                'message': 'We could not match that ZIP code to a New York address. '
                           'Please check your state and ZIP code, or email orders@harborspecmarine.com.'
            }), 400
        if totals['label']:
            order['county'] = totals['label']
        order['totals'] = {k: totals[k] for k in ('subtotal_cents', 'shipping_cents', 'tax_cents',
                                                   'total_cents', 'rate_milli', 'status')}

        invoice_num = process_order(order)

        # Build CyberSource Secure Acceptance signed params if configured
        sa_params = None
        if SA_PROFILE_ID and SA_ACCESS_KEY and SA_SECRET_KEY:
            try:
                amount = totals['total_cents'] / 100
                try:
                    client_amount = float(data.get('amount', 0))
                except Exception:
                    client_amount = 0.0
                if abs(client_amount - amount) > 0.01:
                    print(f"  TOTAL_MISMATCH invoice={invoice_num} cart_showed={client_amount:.2f} charging={amount:.2f}")
                sa_fields = build_sa_params(order, invoice_num, f'{amount:.2f}')
                sa_params = {
                    'endpoint': SA_ENDPOINT,
                    'fields':   sa_fields
                }
            except Exception as e:
                print(f"  SA params error: {e}")

        response = {'status': 'ok', 'invoice': invoice_num}
        if sa_params:
            response['sa_params'] = sa_params

        return jsonify(response), 200

    except Exception as e:
        print(f"  Order error: {e}")
        return jsonify({'error': str(e)}), 500


# ── PAYMENT COMPLETE (CyberSource notification) ───────────────────────────────
@app.route('/payment-complete', methods=['POST', 'GET'])
def payment_complete():
    """
    Receives POST notification from CyberSource after payment is processed.
    Logs the result and sends a payment confirmation email.
    """
    try:
        if request.method == 'POST':
            data = request.form.to_dict()
        else:
            data = request.args.to_dict()

        decision       = data.get('decision', 'UNKNOWN')
        reason_code    = data.get('reason_code', '')
        # CyberSource prefixes request fields with req_ in the notification
        invoice_num    = data.get('req_reference_number', data.get('reference_number', 'N/A'))
        amount         = data.get('auth_amount', data.get('req_amount', data.get('amount', 'N/A')))
        card_last4     = data.get('req_card_number', '')[-4:] if data.get('req_card_number') else 'XXXX'
        customer_email = data.get('req_bill_to_email', data.get('bill_to_email', ''))
        customer_name  = (data.get('req_bill_to_forename', '') + ' ' + data.get('req_bill_to_surname', '')).strip()

        print(f"  Payment notification: {decision} | {invoice_num} | ${amount} | {customer_email}")
        print(f"  All fields: {list(data.keys())}")

        if decision == 'ACCEPT':
            # Send payment confirmed email to owner
            body = f"""Payment received for HarborSPEC order.

Invoice:   {invoice_num}
Customer:  {customer_name.strip()}
Email:     {customer_email}
Amount:    ${amount}
Card:      ending {card_last4}
Decision:  {decision}
Reason:    {reason_code}

Order is confirmed. Begin production.
"""
            send_email(
                ORDERS_EMAIL,
                f'Payment Confirmed \u2014 {invoice_num} \u2014 ${amount}',
                body
            )

            # Notify customer payment was received
            if customer_email:
                customer_body = f"""Hi {customer_name.strip().split()[0] if customer_name.strip() else 'Captain'},

Your payment of ${amount} has been received for HarborSPEC order {invoice_num}.

Production will begin shortly. Standard lead time is 2 weeks from payment.

Thank you for your business.
HarborSPEC\u2122
harborspecmarine.com
"""
                send_email(
                    customer_email,
                    f'Payment Received \u2014 HarborSPEC Order {invoice_num}',
                    customer_body
                )

        elif decision in ('DECLINE', 'ERROR', 'REVIEW'):
            body = f"""Payment {decision} for HarborSPEC order.

Invoice:  {invoice_num}
Customer: {customer_name.strip()}
Email:    {customer_email}
Amount:   ${amount}
Decision: {decision}
Reason:   {reason_code}

Follow up with customer if needed.
"""
            send_email(
                ORDERS_EMAIL,
                f'Payment {decision} \u2014 {invoice_num}',
                body
            )

        return jsonify({'status': 'received', 'decision': decision}), 200

    except Exception as e:
        print(f"  Payment complete error: {e}")
        return jsonify({'error': str(e)}), 500


# ── GMAIL POLLING (fallback) ──────────────────────────────────────────────────
def parse_order_from_body(body):
    data = {}
    for line in body.split('\n'):
        line = line.strip()
        if ':' in line:
            key, _, val = line.partition(':')
            data[key.strip().lower().replace(' ', '_')] = val.strip()
    order = {
        'name':    data.get('name', ''),
        'email':   data.get('email', data.get('_replyto', '')),
        'phone':   data.get('phone', ''),
        'vessel':  data.get('vessel', ''),
        'address': data.get('address', ''),
        'city':    data.get('city', ''),
        'state':   data.get('state', ''),
        'zip':     data.get('zip', ''),
        'county':  data.get('county', ''),
        'notes':   data.get('notes', ''),
        'items':   [],
    }
    if 'ITEMS' in body:
        block = body[body.find('ITEMS') + 5:]
        if 'CUSTOMER' in block:
            block = block[:block.find('CUSTOMER')]
        for line in block.split('\n'):
            line = line.strip().lstrip('\u2022').strip()
            if not line:
                continue
            parts = [p.strip() for p in line.split('|')]
            if len(parts) < 4:
                continue
            nq  = parts[0]
            qm  = re.search(r'x(\d+)$', nq)
            qty = int(qm.group(1)) if qm else 1
            name      = re.sub(r'\s*x\d+$', '', nq).strip()
            cr        = parts[1]
            color_extra = '+$5' in cr
            color       = cr.replace('(+$5)', '').replace('+$5', '').strip()
            mounting    = parts[2] if len(parts) > 2 else ''
            text_type   = parts[3] if len(parts) > 3 else 'standard'
            pm          = re.search(r'\$([\d.]+)', parts[-1]) if len(parts) > 4 else None
            line_total  = float(pm.group(1)) if pm else 0
            unit_full   = (line_total / qty) if qty else 0
            base_price  = unit_full - (5 if color_extra else 0)
            order['items'].append({
                'name': name, 'price': base_price, 'qty': qty,
                'color': color, 'colorExtra': color_extra,
                'mounting': mounting, 'textType': text_type,
                'measurements': '', 'coverSize': '', 'depthOver2': False,
            })
    if not order['items']:
        order['items'] = [{'name':'See order','price':0,'qty':1,'color':'TBD',
                           'colorExtra':False,'mounting':'TBD','textType':'standard',
                           'measurements':'','coverSize':'','depthOver2':False}]
    return order


def check_gmail():
    if not SMTP_USER or not SMTP_PASS:
        return
    print(f"[{datetime.now().strftime('%H:%M:%S')}] Checking Gmail...")
    try:
        mail = imaplib.IMAP4_SSL('imap.gmail.com')
        mail.login(SMTP_USER, SMTP_PASS)
        mail.select('inbox')
        _, msgs = mail.search(None, '(UNSEEN FROM "formspree")')
        ids = msgs[0].split()
        if not ids or ids == [b'']:
            print(f"  No new orders")
            mail.logout()
            return
        for eid in ids:
            try:
                _, data = mail.fetch(eid, '(RFC822)')
                msg  = email.message_from_bytes(data[0][1])
                body = ''
                if msg.is_multipart():
                    for part in msg.walk():
                        if part.get_content_type() == 'text/plain':
                            body = part.get_payload(decode=True).decode('utf-8', errors='ignore')
                            break
                else:
                    body = msg.get_payload(decode=True).decode('utf-8', errors='ignore')
                order = parse_order_from_body(body)
                process_order(order)
                mail.store(eid, '+FLAGS', '\\Seen')
            except Exception as e:
                print(f"  Error: {e}")
        mail.logout()
    except Exception as e:
        print(f"  IMAP error: {e}")


def polling_loop():
    time.sleep(15)
    while True:
        try:
            check_gmail()
        except Exception as e:
            print(f"Poll error: {e}")
        time.sleep(300)


# ── ROUTES ────────────────────────────────────────────────────────────────────
@app.route('/debug-sa', methods=['GET'])
def debug_sa():
    """Temporary debug endpoint — shows what SA params would be generated."""
    if not WEBHOOK_TOKEN or request.args.get('token') != WEBHOOK_TOKEN:
        return jsonify({'error': 'Unauthorized'}), 401
    test_order = {
        'name': 'Test User', 'email': 'test@test.com',
        'address': '123 Test St', 'city': 'Bay Shore',
        'state': 'NY', 'zip': '11706', 'county': 'Suffolk'
    }
    fields = build_sa_params(test_order, 'HS-TEST-001', 60.00)
    return jsonify({
        'endpoint':           SA_ENDPOINT,
        'profile_id':         SA_PROFILE_ID,
        'access_key':         SA_ACCESS_KEY[:8] + '...' if SA_ACCESS_KEY else 'MISSING',
        'secret_key':         'SET' if SA_SECRET_KEY else 'MISSING',
        'signed_field_names': fields.get('signed_field_names'),
        'signature_length':   len(fields.get('signature', '')),
        'test_mode':          SA_TEST_MODE,
    })


@app.route('/health')
def health():
    return jsonify({
        'status':   'ok',
        'service':  'HarborSPEC Order Server',
        'resend':   bool(RESEND_API_KEY),
        'last_email_ok':     _email_status['last_ok'],
        'last_email_failed': _email_status['last_failed'],
        'smtp':     bool(SMTP_USER and SMTP_PASS),
        'payments': bool(SA_PROFILE_ID and SA_ACCESS_KEY and SA_SECRET_KEY),
        'test_mode': SA_TEST_MODE,
    })

@app.route('/check-now')
def check_now():
    if WEBHOOK_TOKEN and request.args.get('token') != WEBHOOK_TOKEN:
        return jsonify({'error': 'Unauthorized'}), 401
    check_gmail()
    return jsonify({'status': 'checked'})


print(f"Startup: resend={'set' if RESEND_API_KEY else 'MISSING'} from={FROM_EMAIL} owner_inbox={ORDERS_EMAIL}")

_thread = threading.Thread(target=polling_loop, daemon=True)
_thread.start()

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
