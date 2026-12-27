import os
import json
import re
import requests
import logging
import uuid
import time
from typing import Any, Dict
from datetime import datetime, timezone, timedelta

from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
from dotenv import load_dotenv

from models import db, Customer

# ============================================================
# Logging
# ============================================================
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ============================================================
# Env
# ============================================================
load_dotenv()

UWM_USERNAME = os.getenv("UWM_USERNAME")
UWM_PASSWORD = os.getenv("UWM_PASSWORD")
UWM_CLIENT_ID = os.getenv("UWM_CLIENT_ID")
UWM_CLIENT_SECRET = os.getenv("UWM_CLIENT_SECRET")
UWM_SCOPE = os.getenv("UWM_SCOPE")
SOCKS_PROXY = os.getenv("SOCKS_PROXY")

# Allow override via env, else fallback to common defaults
TOKEN_URL = os.getenv("TOKEN_URL", "https://sso.uwm.com/adfs/oauth2/token")
PRICEQUOTE_URL = os.getenv(
    "PRICEQUOTE_URL",
    "https://stg.api.uwm.com/public/instantpricequote/v2/pricequote")

# ============================================================
# UWM Rate Limit — minimum gap between consecutive API calls
# ============================================================
UWM_REQUEST_DELAY_SECONDS = 1.5  # proactive delay to stay under rate limit

# UWM loanTermIds → actual years mapping (from builder UI)
TERM_ID_TO_YEARS = {"0": 10, "1": 15, "2": 20, "3": 25, "4": 30, "5": 40}

# ============================================================
# Flask
# ============================================================
app = Flask(__name__, static_folder="static", static_url_path="/")
CORS(app)
app.secret_key = os.environ.get("SESSION_SECRET", "dev-secret-key")
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///mortgage_analyzer.db"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

with app.app_context():
    db.init_app(app)
    db.create_all()

# ============================================================
# Requests session (SOCKS)
# ============================================================
session = requests.Session()
if SOCKS_PROXY:
    session.proxies = {"http": SOCKS_PROXY, "https": SOCKS_PROXY}
session.headers.update({
    "User-Agent": "uwm-ipq-python/1.0",
    "Accept": "application/json",
})


# ============================================================
# Helpers
# ============================================================
def safe_float(x):
    try:
        if x is None:
            return None
        return float(x)
    except (TypeError, ValueError):
        return None


def interest_rate_value(ir):
    """Extract numeric interest rate value."""
    if isinstance(ir, dict):
        return safe_float(ir.get("value"))
    return safe_float(ir)


def _to_str(x):
    if x is None:
        return None
    return str(x)


def _coerce_list_str(value):
    """
    Ensure value is a list[str]. Handles:
      - [0] -> ["0"]
      - "0" -> ["0"]
      - None -> []
    """
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v) for v in value]
    return [str(value)]


def normalize_uwm_pricequote_payload(
        payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Normalizes payload fields for UWM expectations WITHOUT wrapping in priceQuoteRequest.
    - Fix key casing issues (*ID -> *Id)
    - Force ID-ish fields to strings
    - Force array-of-ids to list[str] (loanTypeIds etc)
    """
    if not isinstance(payload, dict):
        payload = {}

    # If someone accidentally sent wrapped payload, unwrap it
    inner = payload.get(
        "priceQuoteRequest") if "priceQuoteRequest" in payload else payload
    if not isinstance(inner, dict):
        inner = {}

    # Fix common casing variants you used in your builder
    key_map = {
        "purposeTypeID": "purposeTypeId",
        "compensationPayerTypeID": "compensationPayerTypeId",
        "buyDownAliasID": "buyDownAliasId",
    }
    for old_k, new_k in key_map.items():
        if old_k in inner:
            if new_k not in inner:
                inner[new_k] = inner.pop(old_k)
            else:
                del inner[old_k]  # remove stale wrong-casing duplicate

    # Ensure list-of-strings where UWM expects string IDs
    if "loanTypeIds" in inner:
        inner["loanTypeIds"] = _coerce_list_str(inner.get("loanTypeIds"))
    if "loanTermIds" in inner:
        inner["loanTermIds"] = _coerce_list_str(inner.get("loanTermIds"))
    if "waivableFeeTypeIds" in inner:
        inner["waivableFeeTypeIds"] = _coerce_list_str(
            inner.get("waivableFeeTypeIds"))

    # Force typical ID fields to string (but don't stringify booleans)
    string_id_fields = [
        "monthsOfReservesId",
        "monthsOfBankStatementsId",
        "commitmentPeriodId",
        "occupancyTypeId",
        "propertyTypeId",
        "compensationPayerTypeId",
        "escrowWaiverTypeId",
        "tracTypeId",
        "loanShieldTypeId",
        "paPlusTypeId",
        "exactRateTypeId",
        "purposeTypeId",
        "numberOfBorrowers",
    ]
    for f in string_id_fields:
        if f in inner and inner[f] is not None and not isinstance(
                inner[f], bool):
            inner[f] = _to_str(inner[f])

    # purposeTypeId in particular often needs to be string
    if "purposeTypeId" in inner and inner[
            "purposeTypeId"] is not None and not isinstance(
                inner["purposeTypeId"], str):
        inner["purposeTypeId"] = str(inner["purposeTypeId"])

    return inner


# =========================
# Robust JSON parsing
# =========================
def coerce_json_to_dict(obj: Any) -> Dict[str, Any]:
    """
    Ensure obj is a dict.
    Handles:
      - dict
      - list -> wrapped in {"_list": [...]}
      - JSON returned as quoted string (stringified JSON)
      - double-stringified JSON
    """
    if isinstance(obj, dict):
        return obj

    if isinstance(obj, list):
        return {"_list": obj}

    if isinstance(obj, str):
        s = obj.strip()
        for _ in range(2):
            try:
                parsed = json.loads(s)
            except Exception:
                break

            if isinstance(parsed, dict):
                return parsed
            if isinstance(parsed, list):
                return {"_list": parsed}
            if isinstance(parsed, str):
                s = parsed.strip()
                continue
            break

    return {}


def parse_response_json(resp: requests.Response) -> Dict[str, Any]:
    """Safely parse response to a dict, even if server returns stringified JSON."""
    try:
        data = resp.json()
    except Exception:
        data = resp.text

    data = coerce_json_to_dict(data)

    if not data:
        try:
            data = coerce_json_to_dict(resp.text)
        except Exception:
            return {}

    return data


# ============================================================
# Auth + UWM Call
# ============================================================
def get_access_token() -> str:
    missing = [
        k for k, v in {
            "UWM_USERNAME": UWM_USERNAME,
            "UWM_PASSWORD": UWM_PASSWORD,
            "UWM_CLIENT_ID": UWM_CLIENT_ID,
            "UWM_CLIENT_SECRET": UWM_CLIENT_SECRET,
            "UWM_SCOPE": UWM_SCOPE,
        }.items() if not v
    ]
    if missing:
        raise RuntimeError(
            f"Missing required UWM env vars: {', '.join(missing)}")

    data = {
        "grant_type": "password",
        "username": UWM_USERNAME,
        "password": UWM_PASSWORD,
        "client_id": UWM_CLIENT_ID,
        "client_secret": UWM_CLIENT_SECRET,
        "scope": UWM_SCOPE,
    }

    # Use a small retry loop for the token request to handle transient proxy issues
    last_err = None
    for attempt in range(1, 6):
        try:
            # Check if proxy is reachable
            import socket
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(2)
                    s.connect(("127.0.0.1", 1080))
            except Exception as e:
                raise RuntimeError(f"Proxy connection failed: {e}")

            resp = session.post(
                TOKEN_URL,
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=30)

            if resp.status_code == 200:
                token_json = resp.json()
                access_token = token_json.get("access_token")
                if not access_token:
                    raise RuntimeError(f"No access_token in response: {resp.text}")
                return access_token

            last_err = f"Token request failed ({resp.status_code}): {resp.text}"
        except Exception as e:
            last_err = str(e)

        if attempt < 5:
            logger.warning("Token request attempt %d failed: %s. Retrying in 5s...", attempt, last_err)
            time.sleep(5)

    raise RuntimeError(f"Token request failed after 5 attempts: {last_err}")


def post_price_quote(access_token: str, payload: dict, max_retries: int = 5) -> requests.Response:
    """
    Normalize payload (fix casing, list[str], ID strings).
    Automatically retries on 429 Rate Limit responses, waiting the number of
    seconds UWM specifies in the message (or a default backoff).
    """
    normalized = normalize_uwm_pricequote_payload(payload)

    logger.info(
        ">>> UWM REQUEST  buydown=%s  loanAmount=%s  creditScore=%s  term=%s",
        normalized.get("buyDownAliasId") or normalized.get("buyDownAliasID"),
        normalized.get("loanAmount"),
        normalized.get("creditScore"),
        normalized.get("loanTermIds"),
    )

    for attempt in range(1, max_retries + 1):
        resp = session.post(
            PRICEQUOTE_URL,
            json=normalized,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            timeout=60,
        )

        try:
            resp_body_parsed = coerce_json_to_dict(resp.text)
        except Exception:
            resp_body_parsed = {}

        if resp.status_code == 200:
            valid_count   = len(resp_body_parsed.get("validQuoteItems", []))
            invalid_count = len(resp_body_parsed.get("invalidQuoteItems", []))
            logger.info(
                "<<< UWM RESPONSE  status=200  validQuoteItems=%d  invalidQuoteItems=%d  (attempt %d/%d)",
                valid_count, invalid_count, attempt, max_retries,
            )
        else:
            # Log non-200 with a short excerpt of the error body
            error_preview = resp.text[:400] if resp.text else "(empty)"
            logger.warning(
                "<<< UWM RESPONSE  status=%d  body=%s  (attempt %d/%d)",
                resp.status_code, error_preview, attempt, max_retries,
            )

        if resp.status_code != 429:
            return resp

        # Parse wait time from UWM message: "Try again in 13 seconds."
        wait_seconds = 15  # default
        msg = resp_body_parsed.get("message", "") if isinstance(resp_body_parsed, dict) else ""
        import re as _re
        match = _re.search(r"(\d+)\s*second", msg)
        if match:
            wait_seconds = int(match.group(1)) + 1  # +1 buffer

        logger.warning(
            "Rate limited by UWM (429). Waiting %d seconds before retry %d/%d...",
            wait_seconds, attempt, max_retries
        )
        time.sleep(wait_seconds)

    # Exhausted retries — return the last 429 response
    logger.error("Exhausted %d retries due to UWM rate limiting.", max_retries)
    return resp


# ============================================================
# Payload building
# ============================================================
def build_payload_from_customer(customer: Customer,
                                base_payload: dict) -> dict:
    """Build API payload from customer data and template (UNWRAPPED inner payload)."""
    import copy
    payload = copy.deepcopy(base_payload) if isinstance(base_payload,
                                                        dict) else {}

    # Override customer-specific fields
    if "borrowerName" in payload:
        payload["borrowerName"] = customer.name
    if "creditScore" in payload:
        payload["creditScore"] = customer.credit_score
    if "monthlyIncome" in payload:
        payload["monthlyIncome"] = customer.monthly_income
    if "loanAmount" in payload:
        payload["loanAmount"] = customer.remaining_balance
    if "appraisedValue" in payload:
        payload["appraisedValue"] = customer.property_value
    if "propertyZipCode" in payload:
        payload["propertyZipCode"] = customer.property_zip
    if "propertyState" in payload:
        payload["propertyState"] = customer.property_state
    if "propertyCounty" in payload:
        payload["propertyCounty"] = customer.property_county or ""

    # Early coercion for common gotchas
    if "loanTypeIds" in payload:
        payload["loanTypeIds"] = _coerce_list_str(payload.get("loanTypeIds"))
    if "loanTermIds" in payload:
        payload["loanTermIds"] = _coerce_list_str(payload.get("loanTermIds"))

    # Drop any terms longer than the customer's current loan term.
    # e.g. if customer has a 20-yr loan, don't request 25-yr or 30-yr quotes.
    if "loanTermIds" in payload and customer.loan_term:
        payload["loanTermIds"] = [
            t for t in payload["loanTermIds"]
            if TERM_ID_TO_YEARS.get(str(t), 999) <= int(customer.loan_term)
        ]
        if not payload["loanTermIds"]:
            logger.warning(
                "build_payload: all selected terms exceed customer '%s' current term (%s yr). "
                "No terms left to request.",
                customer.name, customer.loan_term
            )

    return payload


# ============================================================
# Buydown helpers
# ============================================================
def calculate_buydown_details(base_rate: float, buydown_type: str,
                              loan_amount: float, term_years: int):
    """
    Lightweight placeholder so your /analysis flow doesn't crash.
    For "accurate" year-by-year, you already use calculate_buydown_details_from_response
    in the legacy detailed endpoint.
    """
    if base_rate is None or buydown_type == "None":
        return None

    if "2-1" in (buydown_type or ""):
        return {
            "year1": {
                "rate": round(base_rate - 2.0, 3)
            },
            "year2": {
                "rate": round(base_rate - 1.0, 3)
            },
            "actual": {
                "rate": round(base_rate, 3)
            },
            "note":
            "Estimated rates only (use /api/customers/<key>/analyze for accurate lookup)"
        }
    if "1-0" in (buydown_type or ""):
        return {
            "year1": {
                "rate": round(base_rate - 1.0, 3)
            },
            "year2": {
                "rate": round(base_rate, 3)
            },
            "actual": {
                "rate": round(base_rate, 3)
            },
            "note":
            "Estimated rates only (use /api/customers/<key>/analyze for accurate lookup)"
        }
    return None


def calculate_buydown_details_from_response(base_rate: float,
                                            buydown_type: str,
                                            all_scenarios: list,
                                            term_years: int,
                                            product_name: str):
    """
    Look up actual year-by-year rates from the full API response
    """
    if not base_rate or buydown_type == "None":
        return None

    if "2-1" in buydown_type:
        year1_target = base_rate - 2.0
        year2_target = base_rate - 1.0
    elif "1-0" in buydown_type:
        year1_target = base_rate - 1.0
        year2_target = base_rate
    else:
        return None

    def find_closest_rate(scenarios,
                          target_rate,
                          term,
                          product,
                          tolerance=0.5):
        closest_match = None
        closest_diff = float('inf')

        for scenario in scenarios:
            if not scenario.get("products"):
                continue

            for prod in scenario["products"]:
                if prod.get("term_years") != term or prod.get(
                        "product_name") != product:
                    continue

                for rate in prod.get("rates", []):
                    rate_val = rate.get("interest_rate")
                    if rate_val is None:
                        continue

                    diff = abs(rate_val - target_rate)
                    if diff <= tolerance and diff < closest_diff:
                        closest_diff = diff
                        closest_match = {
                            "rate": rate_val,
                            "payment": rate.get("monthly_payment"),
                            "savings": rate.get("monthly_savings"),
                            "credit_cost": rate.get("credit_cost"),
                            "is_exact": diff < 0.01
                        }

        return closest_match

    year1 = find_closest_rate(all_scenarios, year1_target, term_years,
                              product_name)
    year2 = find_closest_rate(all_scenarios, year2_target, term_years,
                              product_name)
    actual = find_closest_rate(all_scenarios, base_rate, term_years,
                               product_name)

    if not year1:
        year1 = {
            "rate": None,
            "payment": None,
            "savings": None,
            "credit_cost": None,
            "is_exact": False,
            "note": "No Year 1 data found"
        }
    if not year2:
        year2 = {
            "rate": None,
            "payment": None,
            "savings": None,
            "credit_cost": None,
            "is_exact": False,
            "note": "No Year 2 data found"
        }
    if not actual:
        actual = {
            "rate": base_rate,
            "payment": None,
            "savings": None,
            "credit_cost": None,
            "is_exact": True,
            "note": "Actual rate (future years)"
        }

    return {"year1": year1, "year2": year2, "actual": actual}


def filter_rates_by_target(rates_list, target_amount):
    """
    Filter rates to show rows around the closest match to target_amount.

    1. Find row where credit_cost closest to target_amount
    2. Sort by interest_rate asc
    3. Select: 3 lower + closest + 2 higher
    """
    if not rates_list:
        return []

    valid_rates = [
        r for r in rates_list if r.get('credit_cost') is not None
        and r.get('interest_rate') is not None
    ]
    if not valid_rates:
        return rates_list

    closest_match = min(valid_rates,
                        key=lambda x: abs(x['credit_cost'] - target_amount))
    sorted_rates = sorted(valid_rates, key=lambda x: x['interest_rate'])
    closest_index = sorted_rates.index(closest_match)

    start_index = max(0, closest_index - 3)
    end_index = min(len(sorted_rates), closest_index + 3)

    selected_rates = sorted_rates[start_index:end_index]
    for rate in selected_rates:
        rate['is_closest_to_target'] = (rate is closest_match)

    return selected_rates


@app.route("/api/debug/tunnel")
def debug_tunnel():
    """Diagnostic route to check if the SSH tunnel is active."""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(2)
            s.connect(("127.0.0.1", 1080))
        return jsonify({
            "status": "active",
            "proxy": "127.0.0.1:1080",
            "message": "Tunnel is accepting connections"
        }), 200
    except Exception as e:
        return jsonify({
            "status": "inactive",
            "error": str(e),
            "message": "Tunnel is NOT reachable"
        }), 500


# ============================================================
# ZIPCODE LOOKUP
# ============================================================
import pandas as pd
from io import BytesIO

@app.route("/api/customers/template", methods=["GET"])
def download_template():
    """Generate and return a sample Excel template for customer uploads."""
    df = pd.DataFrame(columns=[
        "Full Name", "Phone", "Email",
        "Remaining Balance", "Property Value", "Credit Score",
        "Monthly Income", "Zip Code", "Interest Rate", "Term", "Product"
    ])
    # Add a sample row
    df.loc[0] = ["John Doe", "555-123-4567", "john@example.com",
                 350000, 500000, 720, 8000, "90210", 6.875, 30, "UWM"]

    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False)
    output.seek(0)

    from flask import make_response
    resp = make_response(output.read())
    resp.headers["Content-Type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    resp.headers["Content-Disposition"] = "attachment; filename=customer_template.xlsx"
    return resp

def _zip_to_state_county(zipcode: str, _cache: dict = {}) -> dict:
    """Resolve state and county from a 5-digit zip code via zippopotam.us.
    Results are cached in-process so bulk uploads don't re-fetch the same zip."""
    if not zipcode or not re.match(r"^\d{5}$", zipcode):
        return {"state": None, "county": None}
    if zipcode in _cache:
        return _cache[zipcode]
    try:
        zp = requests.get(
            f"https://api.zippopotam.us/us/{zipcode}",
            timeout=5,
            headers={"User-Agent": "zipcode-lookup/1.0"},
        )
        if zp.status_code != 200:
            _cache[zipcode] = {"state": None, "county": None}
            return _cache[zipcode]
        data = zp.json()
        place = (data.get("places") or [{}])[0]
        state = place.get("state abbreviation") or None
        lat = place.get("latitude")
        lon = place.get("longitude")
        county = None
        if lat and lon:
            cg = requests.get(
                "https://geocoding.geo.census.gov/geocoder/geographies/coordinates",
                params={"x": lon, "y": lat, "benchmark": "Public_AR_Current",
                        "vintage": "Current_Current", "format": "json"},
                timeout=5,
                headers={"User-Agent": "zipcode-lookup/1.0"},
            )
            if cg.status_code == 200:
                counties = ((cg.json().get("result") or {})
                            .get("geographies", {}).get("Counties", []))
                if counties:
                    county = counties[0].get("NAME") or None
        _cache[zipcode] = {"state": state, "county": county}
    except Exception:
        _cache[zipcode] = {"state": None, "county": None}
    return _cache[zipcode]


@app.route("/api/customers/upload", methods=["POST"])
def upload_customers():
    """Parse an uploaded XLSX file and add customers to the database."""
    if 'file' not in request.files:
        return jsonify({"error": "No file part", "success": False}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({"error": "No selected file", "success": False}), 400

    try:
        df = pd.read_excel(file)
        # Expected columns mapping
        mapping = {
            "Full Name": "name",
            "Phone": "phone",
            "Email": "email",
            "Remaining Balance": "remaining_balance",
            "Property Value": "property_value",
            "Credit Score": "credit_score",
            "Monthly Income": "monthly_income",
            "Zip Code": "property_zip",
            "Interest Rate": "interest_rate",
            "Term": "loan_term",
            "Product": "loan_product"
        }

        # Verify columns
        missing = [col for col in mapping.keys() if col not in df.columns]
        if missing:
            return jsonify({"error": f"Missing columns: {', '.join(missing)}", "success": False}), 400

        def calc_monthly_payment(balance, annual_rate, term_years):
            """Standard mortgage payment formula: M = P*r(1+r)^n / ((1+r)^n - 1)"""
            try:
                r = annual_rate / 100 / 12
                n = int(term_years) * 12
                if r == 0:
                    return round(balance / n, 2)
                return round(balance * r * (1 + r)**n / ((1 + r)**n - 1), 2)
            except Exception:
                return None

        count = 0
        for _, row in df.iterrows():
            # Basic validation
            if pd.isna(row["Full Name"]) or pd.isna(row["Remaining Balance"]) \
                    or pd.isna(row["Interest Rate"]) or pd.isna(row["Term"]):
                continue

            monthly_payment = calc_monthly_payment(
                float(row["Remaining Balance"]),
                float(row["Interest Rate"]),
                int(row["Term"])
            )

            zip_str = str(row["Zip Code"]).split('.')[0].zfill(5)
            geo = _zip_to_state_county(zip_str)

            customer = Customer(
                customer_key=str(uuid.uuid4()),
                name=str(row["Full Name"]),
                phone=str(row["Phone"]) if not pd.isna(row["Phone"]) else None,
                email=str(row["Email"]) if not pd.isna(row["Email"]) else None,
                current_monthly_payment=monthly_payment,
                remaining_balance=float(row["Remaining Balance"]),
                property_value=float(row["Property Value"]),
                credit_score=int(row["Credit Score"]),
                monthly_income=float(row["Monthly Income"]),
                property_zip=zip_str,
                property_state=geo["state"],
                property_county=geo["county"],
                interest_rate=float(row["Interest Rate"]),
                loan_term=int(row["Term"]),
                loan_product=str(row["Product"]) if not pd.isna(row["Product"]) else None
            )
            db.session.add(customer)
            count += 1

        db.session.commit()
        return jsonify({"success": True, "message": f"Successfully imported {count} customers"}), 201

    except Exception as e:
        db.session.rollback()
        logger.exception("Excel upload error")
        return jsonify({"error": str(e), "success": False}), 500

@app.route("/api/zipcode/<zipcode>", methods=["GET"])
def lookup_zipcode(zipcode):
    try:
        if not re.match(r"^\d{5}$", zipcode):
            return jsonify({
                "error": "Invalid zipcode format",
                "success": False
            }), 400

        zp = requests.get(
            f"https://api.zippopotam.us/us/{zipcode}",
            timeout=5,
            headers={"User-Agent": "zipcode-lookup/1.0"},
        )

        if zp.status_code == 404:
            return jsonify({
                "error": "Zipcode not found",
                "success": False
            }), 404
        if zp.status_code != 200:
            return jsonify({
                "error": "Lookup service unavailable",
                "success": False
            }), 503

        data = zp.json()
        place = (data.get("places") or [{}])[0]

        city = place.get("place name", "") or ""
        state = place.get("state abbreviation", "") or ""

        lat = place.get("latitude")
        lon = place.get("longitude")

        county_name = ""
        county_fips = ""

        if lat and lon:
            cg = requests.get(
                "https://geocoding.geo.census.gov/geocoder/geographies/coordinates",
                params={
                    "x": lon,
                    "y": lat,
                    "benchmark": "Public_AR_Current",
                    "vintage": "Current_Current",
                    "format": "json",
                },
                timeout=5,
                headers={"User-Agent": "zipcode-lookup/1.0"},
            )

            if cg.status_code == 200:
                gj = cg.json()
                counties = ((gj.get("result")
                             or {}).get("geographies", {}).get("Counties", []))
                if counties:
                    county_name = counties[0].get("NAME", "") or ""
                    county_fips = counties[0].get("GEOID", "") or ""

        return jsonify({
            "zipcode": zipcode,
            "state": state,
            "city": city,
            "county": county_name,
            "countyFips": county_fips,
            "latitude": lat,
            "longitude": lon,
            "success": True,
        }), 200

    except requests.Timeout:
        return jsonify({
            "error": "Lookup service timeout",
            "success": False
        }), 504
    except requests.RequestException as e:
        logger.error(f"Zipcode lookup request error: {e}")
        return jsonify({"error": "Lookup failed", "success": False}), 502
    except Exception as e:
        logger.exception(f"Zipcode lookup error: {e}")
        return jsonify({"error": "Lookup failed", "success": False}), 500


# ============================================================
# SCREEN 1: Lead Generation
# ============================================================
@app.route("/api/screen1/analyze", methods=["POST"])
def screen1_analyze():
    try:
        data = request.json or {}
        min_savings = float(data.get("min_savings", 200))
        target_amount = float(data.get("target_amount", -2000))
        base_payload = data.get("payload", {}) or {}

        logger.info("Screen 1 Analysis - Min Savings: $%.2f", min_savings)

        customers = Customer.get_current_customers()
        access_token = get_access_token()

        buydown_scenarios = ["None", "1-0 LLPA", "2-1 LLPA"]
        qualifying_leads = []

        for customer in customers:
            logger.info("Analyzing customer: %s", customer.name)
            current_payment = customer.current_monthly_payment

            for buydown in buydown_scenarios:
                payload = build_payload_from_customer(customer, base_payload)
                payload["buyDownAliasId"] = buydown  # consistent casing

                loan_terms = payload.get("loanTermIds", ["4"])
                loan_terms = _coerce_list_str(loan_terms)

                for term in loan_terms:
                    payload_copy = payload.copy()
                    payload_copy["loanTermIds"] = [str(term)]

                    resp = post_price_quote(access_token, payload_copy)
                    time.sleep(UWM_REQUEST_DELAY_SECONDS)
                    if resp.status_code != 200:
                        continue

                    quote_body = parse_response_json(resp)
                    if not isinstance(quote_body, dict) or not quote_body:
                        logger.warning(
                            "Screen1: Could not parse quote response as dict. status=%s body_snip=%r",
                            resp.status_code, (resp.text or "")[:300])
                        continue

                    for item in quote_body.get("validQuoteItems", []):
                        for pp in item.get("quotePricePoints", []):
                            mp_val = safe_float((pp.get("monthlyPayment")
                                                 or {}).get("value"))
                            if mp_val is None:
                                continue

                            savings = current_payment - mp_val
                            if savings >= min_savings:
                                rate_val = interest_rate_value(
                                    pp.get("interestRate"))
                                fpa = pp.get(
                                    "finalPriceAfterOriginationFee") or {}

                                qualifying_leads.append({
                                    "customer_key":
                                    customer.customer_key,
                                    "name":
                                    customer.name,
                                    "phone":
                                    customer.phone,
                                    "email":
                                    customer.email,
                                    "current_payment":
                                    current_payment,
                                    "new_payment":
                                    mp_val,
                                    "monthly_savings":
                                    round(savings, 2),
                                    "annual_savings":
                                    round(savings * 12, 2),
                                    "product_name":
                                    item.get("mortgageProductName"),
                                    "product_alias":
                                    item.get("mortgageProductAlias"),
                                    "term_years":
                                    item.get("actualTermYears"),
                                    "interest_rate":
                                    rate_val,
                                    "buydown_type":
                                    buydown,
                                    "credit_cost":
                                    safe_float(fpa.get("amount")),
                                })
                                break
                        if qualifying_leads and qualifying_leads[-1][
                                "name"] == customer.name:
                            break
                    if qualifying_leads and qualifying_leads[-1][
                            "name"] == customer.name:
                        break
                if qualifying_leads and qualifying_leads[-1][
                        "name"] == customer.name:
                    break

        return jsonify({
            "total_leads": len(qualifying_leads),
            "leads": qualifying_leads
        })

    except Exception as e:
        logger.error("Error in screen1_analyze: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ============================================================
# Customers CRUD
# ============================================================
@app.route("/api/customers", methods=["GET"])
def get_customers():
    customers = Customer.get_current_customers()
    return jsonify([c.to_dict() for c in customers])


@app.route("/api/customers/<customer_key>/history", methods=["GET"])
def get_customer_history(customer_key):
    history = Customer.get_customer_history(customer_key)
    return jsonify([c.to_dict() for c in history])


@app.route("/api/customers", methods=["POST"])
def add_customer():
    data = request.json or {}

    customer_key = str(uuid.uuid4())
    new_customer = Customer(
        customer_key=customer_key,
        version=1,
        name=data.get("name"),
        phone=data.get("phone"),
        email=data.get("email"),
        current_monthly_payment=safe_float(
            data.get("current_monthly_payment")),
        remaining_balance=safe_float(data.get("remaining_balance")),
        property_value=safe_float(data.get("property_value")),
        property_zip=data.get("property_zip"),
        property_county=data.get("property_county"),
        property_state=data.get("property_state"),
        credit_score=int(data.get("credit_score", 0)),
        monthly_income=safe_float(data.get("monthly_income")),
        interest_rate=safe_float(data.get("interest_rate")),
        loan_term=int(data.get("loan_term")) if data.get("loan_term") is not None else None,
        loan_product=data.get("loan_product"),
        is_current=True,
        effective_date=datetime.now(timezone.utc),
    )

    db.session.add(new_customer)
    db.session.commit()

    return jsonify({"message": "Customer added", "customer_key": customer_key})


@app.route("/api/customers/<customer_key>", methods=["PUT"])
def update_customer(customer_key):
    data = request.json or {}

    current = Customer.get_current_by_key(customer_key)
    if not current:
        return jsonify({"error": "Customer not found"}), 404

    current.is_current = False
    current.end_date = datetime.now(timezone.utc)

    raw_lt = data.get("loan_term", current.loan_term)
    new_version = Customer(
        customer_key=customer_key,
        version=current.version + 1,
        name=data.get("name", current.name),
        phone=data.get("phone", current.phone),
        email=data.get("email", current.email),
        current_monthly_payment=safe_float(
            data.get("current_monthly_payment",
                     current.current_monthly_payment)),
        remaining_balance=safe_float(
            data.get("remaining_balance", current.remaining_balance)),
        property_value=safe_float(
            data.get("property_value", current.property_value)),
        property_zip=data.get("property_zip", current.property_zip),
        property_county=data.get("property_county", current.property_county),
        property_state=data.get("property_state", current.property_state),
        credit_score=int(data.get("credit_score", current.credit_score)),
        monthly_income=safe_float(
            data.get("monthly_income", current.monthly_income)),
        interest_rate=safe_float(data.get("interest_rate", current.interest_rate)),
        loan_term=int(raw_lt) if raw_lt is not None else None,
        loan_product=data.get("loan_product", current.loan_product),
        is_current=True,
        effective_date=datetime.now(timezone.utc),
    )

    db.session.add(new_version)
    db.session.commit()

    return jsonify({
        "message": "Customer updated",
        "version": new_version.version
    })


@app.route("/api/customers/<customer_key>", methods=["DELETE"])
def delete_customer(customer_key):
    current = Customer.get_current_by_key(customer_key)
    if not current:
        return jsonify({"error": "Customer not found"}), 404

    current.is_current = False
    current.end_date = datetime.now(timezone.utc)
    db.session.commit()

    return jsonify({"message": "Customer deactivated"})


# ============================================================
# Analysis cache
# ============================================================
analysis_cache = {}  # {cache_key: {...}}


@app.route("/api/analysis/start", methods=["POST"])
def start_batch_analysis():
    data = request.json or {}
    base_payload = data.get("payload", {}) or {}
    min_savings = float(data.get("min_savings", 200))
    target_amount = float(data.get("target_amount", -2000))
    ttl_hours = float(data.get("ttl_hours", 2))

    cache_key = str(uuid.uuid4())

    analysis_cache[cache_key] = {
        "created_at": datetime.now(timezone.utc),
        "expires_at": datetime.now(timezone.utc) + timedelta(hours=ttl_hours),
        "payload": base_payload,
        "min_savings": min_savings,
        "target_amount": target_amount,
        "results": {},
        "total_customers": 0,
        "analyzed_count": 0,
        "qualified_count": 0
    }

    return jsonify({"cache_key": cache_key, "message": "Analysis started"})


@app.route("/api/analysis/<cache_key>/analyze-next", methods=["POST"])
def analyze_next_customer(cache_key):
    try:
        if cache_key not in analysis_cache:
            return jsonify({"error": "Cache key not found"}), 404

        cache_entry = analysis_cache[cache_key]

        if datetime.now(timezone.utc) > cache_entry["expires_at"]:
            del analysis_cache[cache_key]
            return jsonify({"error": "Cache expired"}), 410

        data = request.json or {}
        customer_key = data.get("customer_key")
        if not customer_key:
            return jsonify({"error": "customer_key required"}), 400

        customer = Customer.get_current_by_key(customer_key)
        if not customer:
            return jsonify({"error": "Customer not found"}), 404

        base_payload = cache_entry["payload"]
        min_savings = cache_entry["min_savings"]
        target_amount = cache_entry["target_amount"]

        logger.info(
            "\n" + "="*60 +
            "\nANALYZING: %s (key=%s)"
            "\n  min_savings=$%.2f  target_credit/cost=$%.2f"
            "\n  current_payment=$%.2f  balance=$%.2f" +
            "\n" + "="*60,
            customer.name, customer_key,
            float(min_savings or 0), float(target_amount or 0),
            float(customer.current_monthly_payment or 0),
            float(customer.remaining_balance or 0)
        )

        access_token = get_access_token()
        buydown_scenarios = ["None", "1-0 LLPA", "2-1 LLPA"]

        results = []
        best_option = None
        best_savings = 0.0

        for buydown in buydown_scenarios:
            payload = build_payload_from_customer(customer, base_payload)
            payload["buyDownAliasId"] = buydown

            logger.info("  [%s] Sending price quote request...", buydown)
            resp = post_price_quote(access_token, payload)
            time.sleep(UWM_REQUEST_DELAY_SECONDS)

            if resp.status_code != 200:
                logger.warning(
                    "  [%s] UWM ERROR  status=%d  body=%s",
                    buydown, resp.status_code, resp.text[:300]
                )
                results.append({
                    "buydown_type": buydown,
                    "error": resp.text,
                    "products": []
                })
                continue

            quote_body = parse_response_json(resp)
            if not isinstance(quote_body, dict) or not quote_body:
                logger.warning(
                    "  [%s] Could not parse UWM response as JSON. status=%d",
                    buydown, resp.status_code
                )
                results.append({
                    "buydown_type": buydown,
                    "error": "Could not parse response",
                    "products": []
                })
                continue

            valid_items = quote_body.get("validQuoteItems", [])
            logger.info(
                "  [%s] OK  status=200  validQuoteItems=%d",
                buydown, len(valid_items)
            )

            products_by_term = {}

            for item in valid_items:
                term = item.get("actualTermYears")
                product_name = item.get("mortgageProductName")

                key = (term, product_name)
                if key not in products_by_term:
                    products_by_term[key] = {
                        "term_years": term,
                        "product_name": product_name,
                        "product_alias": item.get("mortgageProductAlias"),
                        "rates": []
                    }

                for pp in item.get("quotePricePoints", []):
                    mp_val = safe_float((pp.get("monthlyPayment")
                                         or {}).get("value"))
                    if mp_val is None:
                        continue

                    savings = customer.current_monthly_payment - mp_val
                    rate_val = interest_rate_value(pp.get("interestRate"))
                    fpa = pp.get("finalPriceAfterOriginationFee") or {}
                    credit_cost = safe_float(fpa.get("amount"))

                    buydown_details = calculate_buydown_details(
                        rate_val, buydown, customer.remaining_balance,
                        int(term) if term else 0)

                    # Both criteria must be true for a rate to count as qualifying:
                    # 1. Monthly savings meets the minimum threshold
                    # 2. Credit/Cost meets the target (credit_cost <= target_amount:
                    #    e.g. target=-2000 means ≥$2000 credit, so credit_cost must be ≤ -2000)
                    meets_savings = savings >= min_savings
                    meets_target = (credit_cost is not None and credit_cost <= target_amount)
                    qualifies = meets_savings and meets_target

                    rate_data = {
                        "interest_rate": rate_val,
                        "monthly_payment": mp_val,
                        "monthly_savings": round(savings, 2),
                        "credit_cost": credit_cost,
                        "buydown_breakdown": buydown_details,
                        "meets_savings": meets_savings,
                        "meets_target": meets_target,
                        "qualifies": qualifies
                    }

                    products_by_term[key]["rates"].append(rate_data)

                    # best_option requires BOTH criteria to be satisfied
                    if qualifies and savings > best_savings:
                        best_savings = float(savings)
                        best_option = {
                            "buydown": buydown,
                            "product": product_name,
                            "term": term,
                            **rate_data
                        }

            # Log a summary table for this buydown scenario
            for (term, pname), prod in products_by_term.items():
                all_rates = prod["rates"]
                sv_pass  = [r for r in all_rates if r["meets_savings"]]
                tgt_pass = [r for r in all_rates if r["meets_target"]]
                both     = [r for r in all_rates if r["qualifies"]]
                logger.info(
                    "    %-10s  %-3s-yr  rates=%d  savings_ok=%d  target_ok=%d  BOTH=%d  | %s",
                    buydown, term,
                    len(all_rates), len(sv_pass), len(tgt_pass), len(both),
                    pname[:55]
                )

            # Sort rates by interest rate; mark the one closest to target
            # among rates that at least meet the savings threshold
            for product in products_by_term.values():
                product["rates"].sort(
                    key=lambda x: x.get("interest_rate")
                    if x.get("interest_rate") is not None else 999)

                # Only highlight rates that meet ALL conditions:
                # 1. credit_cost <= target_amount (e.g. ≤ -2000 means ≥$2000 credit)
                # 2. monthly_savings >= min_savings (Minimum Monthly Savings threshold)
                # 3. credit_cost must be negative (credit to borrower, not a cost)
                qualifying_with_cost = [
                    r for r in product["rates"]
                    if r.get("credit_cost") is not None
                    and r.get("credit_cost") < 0
                    and r.get("credit_cost") <= target_amount
                    and r.get("monthly_savings", 0) >= min_savings
                ]
                if qualifying_with_cost:
                    closest_rate = min(
                        qualifying_with_cost,
                        key=lambda x: abs(x.get("credit_cost", 0) - target_amount))
                    closest_rate["is_closest_to_target"] = True

            results.append({
                "buydown_type": buydown,
                "products": list(products_by_term.values())
            })

        # Final qualification outcome
        qualified = best_option is not None
        if qualified:
            logger.info(
                "  RESULT: QUALIFIED ✓"
                "  buydown=%s  product=%s  term=%s"
                "  savings=$%.2f  credit_cost=$%.2f",
                best_option.get("buydown"), best_option.get("product"),
                best_option.get("term"), float(best_savings or 0),
                float(best_option.get("credit_cost") or 0)
            )
        else:
            logger.info(
                "  RESULT: NOT QUALIFIED"
                "  (no rate met both savings>=$%.2f AND credit/cost<=$%.2f across all buydowns)",
                float(min_savings or 0), float(target_amount or 0)
            )

        analysis_result = {
            "customer": customer.to_dict(),
            "scenarios": results,
            "target_amount": target_amount,
            "min_savings": min_savings,
            "best_option": best_option,
            "analyzed_at": datetime.now(timezone.utc).isoformat(),
            "viewed": False,
            "payload": base_payload,
        }

        cache_entry["results"][customer_key] = analysis_result
        cache_entry["analyzed_count"] += 1

        if qualified:
            cache_entry["qualified_count"] += 1

        return jsonify({
            "qualified": qualified,
            "customer_key": customer_key,
            "customer_name": customer.name,
            "best_savings": best_savings if best_option else 0,
            "analysis": analysis_result if qualified else None
        })

    except Exception as e:
        logger.error("Error in analyze_next_customer: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/analysis/<cache_key>/results", methods=["GET"])
def get_cached_results(cache_key):
    if cache_key not in analysis_cache:
        return jsonify({"error": "Cache key not found"}), 404

    cache_entry = analysis_cache[cache_key]

    if datetime.now(timezone.utc) > cache_entry["expires_at"]:
        del analysis_cache[cache_key]
        return jsonify({"error": "Cache expired"}), 410

    return jsonify({
        "cache_key": cache_key,
        "created_at": cache_entry["created_at"].isoformat(),
        "expires_at": cache_entry["expires_at"].isoformat(),
        "analyzed_count": cache_entry["analyzed_count"],
        "qualified_count": cache_entry["qualified_count"],
        "results": cache_entry["results"]
    })


@app.route("/api/analysis/<cache_key>/result/<customer_key>", methods=["GET"])
def get_customer_analysis(cache_key, customer_key):
    if cache_key not in analysis_cache:
        return jsonify({"error": "Cache key not found"}), 404

    cache_entry = analysis_cache[cache_key]

    if customer_key not in cache_entry["results"]:
        return jsonify({"error": "Customer analysis not found"}), 404

    return jsonify(cache_entry["results"][customer_key])


@app.route("/api/analysis/<cache_key>/mark-viewed/<customer_key>",
           methods=["POST"])
def mark_analysis_viewed(cache_key, customer_key):
    if cache_key not in analysis_cache:
        return jsonify({"error": "Cache key not found"}), 404

    cache_entry = analysis_cache[cache_key]
    if customer_key in cache_entry["results"]:
        cache_entry["results"][customer_key]["viewed"] = True
        return jsonify({"success": True})

    return jsonify({"error": "Customer analysis not found"}), 404


# ============================================================
# Legacy detailed analysis (accurate buydown lookup)
# ============================================================
@app.route("/api/customers/<customer_key>/analyze", methods=["POST"])
def analyze_customer_detailed(customer_key):
    try:
        data = request.json or {}
        base_payload = data.get("payload", {}) or {}
        min_savings = float(data.get("min_savings", 200))
        target_amount = float(data.get("target_amount", -2000))

        customer = Customer.get_current_by_key(customer_key)
        if not customer:
            return jsonify({"error": "Customer not found"}), 404

        access_token = get_access_token()
        buydown_scenarios = ["None", "1-0 LLPA", "2-1 LLPA"]

        # FIRST PASS: Collect ALL rates from ALL scenarios (no filtering)
        all_scenarios_data = []

        for buydown in buydown_scenarios:
            payload = build_payload_from_customer(customer, base_payload)
            payload["buyDownAliasId"] = buydown

            resp = post_price_quote(access_token, payload)
            time.sleep(UWM_REQUEST_DELAY_SECONDS)

            if resp.status_code != 200:
                all_scenarios_data.append({
                    "buydown_type": buydown,
                    "error": resp.text,
                    "products": []
                })
                continue

            quote_body = parse_response_json(resp)
            if not isinstance(quote_body, dict) or not quote_body:
                all_scenarios_data.append({
                    "buydown_type": buydown,
                    "error":
                    f"Could not parse response as JSON object. status={resp.status_code}",
                    "products": []
                })
                continue

            products_by_term = {}

            for item in quote_body.get("validQuoteItems", []):
                term = item.get("actualTermYears")
                product_name = item.get("mortgageProductName")

                key = (term, product_name)
                if key not in products_by_term:
                    products_by_term[key] = {
                        "term_years": term,
                        "product_name": product_name,
                        "product_alias": item.get("mortgageProductAlias"),
                        "rates": []
                    }

                for pp in item.get("quotePricePoints", []):
                    mp_val = safe_float((pp.get("monthlyPayment")
                                         or {}).get("value"))
                    if mp_val is None:
                        continue

                    rate_val = interest_rate_value(pp.get("interestRate"))
                    fpa = pp.get("finalPriceAfterOriginationFee") or {}
                    savings = customer.current_monthly_payment - mp_val

                    products_by_term[key]["rates"].append({
                        "interest_rate":
                        rate_val,
                        "monthly_payment":
                        mp_val,
                        "monthly_savings":
                        round(savings, 2),
                        "credit_cost":
                        safe_float(fpa.get("amount")),
                    })

            all_scenarios_data.append({
                "buydown_type":
                buydown,
                "products":
                list(products_by_term.values())
            })

        # SECOND PASS: Build filtered results with buydown details
        results = []

        for scenario in all_scenarios_data:
            buydown_type = scenario["buydown_type"]
            filtered_products = []

            if "error" in scenario:
                results.append(scenario)
                continue

            for product in scenario.get("products", []):
                filtered_rates = [
                    r for r in product["rates"]
                    if r["monthly_savings"] >= min_savings
                ]
                if not filtered_rates:
                    continue

                filtered_rates.sort(key=lambda x: x.get("interest_rate", 999))

                for rate in filtered_rates:
                    if buydown_type != "None":
                        buydown_details = calculate_buydown_details_from_response(
                            rate["interest_rate"], buydown_type,
                            all_scenarios_data, product["term_years"],
                            product["product_name"])
                        rate["buydown_breakdown"] = buydown_details
                    else:
                        rate["buydown_breakdown"] = None

                qualifying_with_cost = [
                    r for r in filtered_rates
                    if r.get("credit_cost") is not None and r.get("credit_cost") <= target_amount
                ]
                if qualifying_with_cost:
                    closest_rate = min(
                        qualifying_with_cost,
                        key=lambda x: abs(
                            x.get("credit_cost", 0) - target_amount))
                    closest_rate["is_closest_to_target"] = True

                filtered_products.append({
                    "term_years":
                    product["term_years"],
                    "product_name":
                    product["product_name"],
                    "product_alias":
                    product["product_alias"],
                    "rates":
                    filtered_rates
                })

            results.append({
                "buydown_type": buydown_type,
                "products": filtered_products
            })

        return jsonify({
            "customer": customer.to_dict(),
            "scenarios": results,
            "target_amount": target_amount,
            "min_savings": min_savings,
            "payload": base_payload,
        })

    except Exception as e:
        logger.error("Error in analyze_customer_detailed: %s",
                     e,
                     exc_info=True)
        return jsonify({"error": str(e)}), 500


# ============================================================
# Debug: payload build
# ============================================================
@app.route("/api/debug/payload/<customer_key>", methods=["POST"])
def debug_build_payload(customer_key):
    try:
        data = request.json or {}
        base_payload = data.get("payload", {}) or {}
        buydown = data.get("buydown")
        loan_term = data.get("loan_term")

        customer = Customer.get_current_by_key(customer_key)
        if not customer:
            return jsonify({"error": "Customer not found"}), 404

        payload = build_payload_from_customer(customer, base_payload)
        if buydown:
            payload["buyDownAliasId"] = buydown
        if loan_term:
            payload["loanTermIds"] = [str(loan_term)]

        logger.info("Built debug payload for customer %s:\n%s", customer_key,
                    json.dumps(payload, indent=2, default=str))

        return jsonify({
            "payload_unwrapped":
            payload,
            "payload_sent_to_uwm":
            normalize_uwm_pricequote_payload(payload)
        })
    except Exception as e:
        logger.exception("Error building debug payload: %s", e)
        return jsonify({"error": str(e)}), 500


# ============================================================
# FIXED: Accurate buydown endpoint (MUST be above catch-all + above app.run)
# ============================================================
@app.route("/api/buydown/accurate", methods=["POST"])
def get_accurate_buydown():
    try:
        data = request.json or {}
        customer_key = data.get("customer_key")
        product_name = data.get("product_name")
        term_years = int(data.get("term_years", 0))
        buydown_type = data.get("buydown_type")
        target_rate_raw = data.get("target_rate")
        if target_rate_raw is None:
            return jsonify({"error": "Missing target_rate"}), 400
        target_rate = float(target_rate_raw)

        base_payload = data.get("payload", {}) or {}

        customer = Customer.get_current_by_key(customer_key)
        if not customer:
            return jsonify({"error": "Customer not found"}), 404

        payload = build_payload_from_customer(customer, base_payload)
        payload["buyDownAliasId"] = buydown_type
        payload["targetRateValue"] = target_rate

        logger.info(
            "\n=== ACCURATE BUYDOWN PAYLOAD (to UWM) ===\n%s",
            json.dumps(payload, indent=2, default=str)
        )

        logger.info(
            "\n=== ACCURATE BUYDOWN REQUEST ===\ncustomer=%s  product=%s  term=%s  buydown=%s  targetRate=%.3f",
            customer_key, product_name, term_years, buydown_type, target_rate
        )
        access_token = get_access_token()
        resp = post_price_quote(access_token, payload)
        time.sleep(UWM_REQUEST_DELAY_SECONDS)
        if resp.status_code != 200:
            return jsonify({"error": resp.text}), resp.status_code

        quote_body = parse_response_json(resp)
        if not isinstance(quote_body, dict) or not quote_body:
            return jsonify({"error": "Could not parse response"}), 500

        # product_name is the base name (e.g. "Conventional Elite 10 Year Fixed")
        # UWM returns buydown products with a suffix e.g. "... - Buydown 2-1 LLPA"
        # So match by: same term_years AND product name starts with or contains base name
        best_match = None
        best_diff = float('inf')

        for item in quote_body.get("validQuoteItems", []):
            if item.get("actualTermYears") != term_years:
                continue
            item_product = item.get("mortgageProductName") or ""
            # Accept if the item product name contains the base product name
            if product_name not in item_product:
                continue
            for pp in item.get("quotePricePoints", []):
                rate_val = interest_rate_value(pp.get("interestRate"))
                if rate_val is None:
                    continue
                diff = abs(rate_val - target_rate)
                if diff < best_diff:
                    best_diff = diff
                    mp = safe_float((pp.get("monthlyPayment")
                                     or {}).get("value"))
                    best_match = {
                        "rate": rate_val,
                        "payment": mp,
                        "savings": (customer.current_monthly_payment - mp)
                                    if mp is not None else None,
                        "credit_cost": safe_float(
                            (pp.get("finalPriceAfterOriginationFee") or {}).get("amount")),
                        "is_exact": diff < 0.01
                    }

        MAX_RATE_DIFF = 0.125  # more than this means UWM doesn't have the Year 1 rate

        if best_match:
            diff = abs(best_match["rate"] - target_rate)
            logger.info("Accurate buydown match: target=%.3f returned=%.3f diff=%.4f",
                        target_rate, best_match["rate"], diff)
            if diff > MAX_RATE_DIFF:
                logger.warning(
                    "Closest rate %.3f is %.4f away from target %.3f — exceeds threshold, returning 404",
                    best_match["rate"], diff, target_rate)
                return jsonify({"error": f"No rate close enough to {target_rate} (closest was {best_match['rate']})"}), 404
            return jsonify(best_match)

        logger.warning("No accurate match found. term=%s product=%s target=%.3f items=%s",
                       term_years, product_name, target_rate,
                       [(i.get("actualTermYears"), i.get("mortgageProductName"))
                        for i in quote_body.get("validQuoteItems", [])])
        return jsonify({"error": "No accurate match found"}), 404

    except Exception as e:
        logger.error("Error in get_accurate_buydown: %s", e, exc_info=True)
        return jsonify({"error": str(e)}), 500


# ============================================================
# Payload Templates CRUD
# ============================================================
@app.route("/api/payloads", methods=["GET"])
def get_payloads():
    from models import Payload
    payloads = Payload.query.filter_by(is_active=True).order_by(Payload.name).all()
    return jsonify([{
        "id": p.id,
        "name": p.name,
        "description": p.description,
        "payload_data": json.loads(p.payload_data),
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    } for p in payloads])


@app.route("/api/payloads/<int:payload_id>", methods=["GET"])
def get_payload(payload_id):
    from models import Payload
    p = Payload.query.filter_by(id=payload_id, is_active=True).first()
    if not p:
        return jsonify({"error": "Payload not found"}), 404
    return jsonify({
        "id": p.id,
        "name": p.name,
        "description": p.description,
        "payload_data": json.loads(p.payload_data),
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    })


@app.route("/api/payloads", methods=["POST"])
def create_payload():
    from models import Payload
    data = request.json or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400

    payload_data = data.get("payload_data", {})

    existing = Payload.query.filter_by(name=name, is_active=True).first()
    if existing:
        # Update existing
        existing.payload_data = json.dumps(payload_data)
        existing.description = data.get("description", existing.description)
        existing.updated_at = datetime.now(timezone.utc)
        db.session.commit()
        return jsonify({"message": "Payload updated", "id": existing.id, "name": existing.name})

    new_payload = Payload(
        name=name,
        description=data.get("description", ""),
        payload_data=json.dumps(payload_data),
        is_active=True,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        created_by=data.get("created_by", ""),
    )
    db.session.add(new_payload)
    db.session.commit()
    return jsonify({"message": "Payload created", "id": new_payload.id, "name": new_payload.name}), 201


@app.route("/api/payloads/<int:payload_id>", methods=["PUT"])
def update_payload(payload_id):
    from models import Payload
    p = Payload.query.filter_by(id=payload_id, is_active=True).first()
    if not p:
        return jsonify({"error": "Payload not found"}), 404

    data = request.json or {}
    if "name" in data:
        p.name = (data["name"] or "").strip() or p.name
    if "description" in data:
        p.description = data["description"]
    if "payload_data" in data:
        p.payload_data = json.dumps(data["payload_data"])
    p.updated_at = datetime.now(timezone.utc)
    db.session.commit()
    return jsonify({"message": "Payload updated", "id": p.id, "name": p.name})


@app.route("/api/payloads/<int:payload_id>", methods=["DELETE"])
def delete_payload_route(payload_id):
    from models import Payload
    p = Payload.query.filter_by(id=payload_id, is_active=True).first()
    if not p:
        return jsonify({"error": "Payload not found"}), 404
    p.is_active = False
    p.updated_at = datetime.now(timezone.utc)
    db.session.commit()
    return jsonify({"message": "Payload deleted"})


@app.route("/api/payloads/by-name/<path:name>", methods=["DELETE"])
def delete_payload_by_name(name):
    from models import Payload
    p = Payload.query.filter_by(name=name, is_active=True).first()
    if not p:
        return jsonify({"error": "Payload not found"}), 404
    p.is_active = False
    p.updated_at = datetime.now(timezone.utc)
    db.session.commit()
    return jsonify({"message": "Payload deleted"})


# ============================================================
# RETELL AI — Outbound calling for qualified leads
# ============================================================

RETELL_API_KEY = os.getenv("RETELL_API_KEY", "")
RETELL_FROM_NUMBER = os.getenv("RETELL_FROM_NUMBER", "")
_retell_agent_id_cache = os.getenv("RETELL_AGENT_ID", "")

RETELL_AGENT_PROMPT = """You are Alex, a friendly and professional mortgage advisor calling on behalf of our team.

You are calling {{customer_name}} to share an exciting refinancing opportunity we have identified specifically for them.

Key details for this customer:
- Their current monthly payment: {{current_payment}}
- New monthly payment with our program: {{new_payment}}
- Monthly savings: {{monthly_savings}} per month
- Annual savings: {{annual_savings}} per year
- Loan product: {{product_name}}
- Lender credit available: {{credit_amount}} — this credit can be used to cover the closing costs of their existing loan

Your call flow:
1. Introduce yourself warmly and confirm you are speaking with {{customer_name}}
2. Ask if they have about 60 seconds to hear about a savings opportunity on their mortgage
3. Clearly explain the monthly savings and annual savings
4. Mention the lender credit of {{credit_amount}} and that it can be applied toward closing their existing loan
5. Ask directly: "Based on what I have shared, would you be interested in moving forward to learn more?"
6. Listen carefully to their response
7. If interested: thank them enthusiastically, let them know a loan officer will follow up soon
8. If not interested: thank them graciously and wish them well
9. If they do not respond or seem confused: note that and end the call politely

Keep the call under 2 minutes. Do not pressure the customer. Be warm, concise, and respectful."""


def _get_webhook_url():
    domain = os.getenv("REPLIT_DEV_DOMAIN", "")
    if domain:
        return f"https://{domain}/api/retell/webhook"
    return ""


def _get_or_create_retell_agent():
    global _retell_agent_id_cache
    if _retell_agent_id_cache:
        return _retell_agent_id_cache, None

    if not RETELL_API_KEY:
        return None, "RETELL_API_KEY not configured"

    headers = {"Authorization": f"Bearer {RETELL_API_KEY}", "Content-Type": "application/json"}
    webhook_url = _get_webhook_url()

    # Step 1: Create Retell LLM
    llm_resp = requests.post(
        "https://api.retellai.com/create-retell-llm",
        headers=headers,
        json={
            "model": "gpt-4o-mini",
            "general_prompt": RETELL_AGENT_PROMPT,
            "begin_message": "Hello, may I please speak with {{customer_name}}?",
            "post_call_analysis_data": [
                {
                    "name": "customer_interest",
                    "type": "enum",
                    "description": "The customer's response to the refinancing offer",
                    "choices": ["expressed_interest", "not_interested", "didnt_respond"]
                }
            ]
        },
        timeout=15
    )
    if llm_resp.status_code not in (200, 201):
        return None, f"Failed to create Retell LLM: {llm_resp.text}"

    llm_id = llm_resp.json().get("llm_id")

    # Step 2: Create Agent
    agent_payload = {
        "llm_websocket_url": f"wss://api.retellai.com/llm-websocket/{llm_id}",
        "agent_name": "Mortgage Advisor",
        "voice_id": "11labs-Adrian",
        "enable_backchannel": True,
        "post_call_analysis_data": [
            {
                "name": "customer_interest",
                "type": "enum",
                "description": "The customer's response to the refinancing offer",
                "choices": ["expressed_interest", "not_interested", "didnt_respond"]
            }
        ]
    }
    if webhook_url:
        agent_payload["webhook_url"] = webhook_url

    agent_resp = requests.post(
        "https://api.retellai.com/create-agent",
        headers=headers,
        json=agent_payload,
        timeout=15
    )
    if agent_resp.status_code not in (200, 201):
        return None, f"Failed to create Retell agent: {agent_resp.text}"

    _retell_agent_id_cache = agent_resp.json().get("agent_id")
    logger.info("Created Retell agent: %s", _retell_agent_id_cache)
    return _retell_agent_id_cache, None


@app.route("/api/leads/<customer_key>/call", methods=["POST"])
def trigger_retell_call(customer_key):
    """Initiate an outbound Retell AI call to a qualified lead."""
    if not RETELL_API_KEY:
        return jsonify({"error": "Retell AI not configured (missing RETELL_API_KEY)"}), 503

    if not RETELL_FROM_NUMBER:
        return jsonify({"error": "RETELL_FROM_NUMBER not set — add your Retell phone number to env vars"}), 503

    data = request.json or {}
    customer = Customer.get_current_by_key(customer_key)
    if not customer:
        return jsonify({"error": "Customer not found"}), 404

    if not customer.phone:
        return jsonify({"error": "Customer has no phone number on file"}), 400

    # Clean phone number to E.164
    phone_digits = re.sub(r"\D", "", customer.phone)
    if len(phone_digits) == 10:
        phone_digits = "1" + phone_digits
    to_number = f"+{phone_digits}"

    # Get or create agent
    agent_id, err = _get_or_create_retell_agent()
    if err:
        return jsonify({"error": err}), 500

    # Build dynamic variables from lead data
    monthly_savings = data.get("monthly_savings", 0)
    monthly_payment = data.get("monthly_payment", 0)
    credit_cost = data.get("credit_cost", 0)
    product_name = data.get("product", "")
    current_payment = customer.current_monthly_payment or 0

    dynamic_vars = {
        "customer_name": customer.name,
        "current_payment": f"${current_payment:,.0f}",
        "new_payment": f"${monthly_payment:,.0f}",
        "monthly_savings": f"${monthly_savings:,.0f}",
        "annual_savings": f"${monthly_savings * 12:,.0f}",
        "product_name": product_name,
        "credit_amount": f"${abs(credit_cost):,.0f}" if credit_cost else "$0"
    }

    headers = {"Authorization": f"Bearer {RETELL_API_KEY}", "Content-Type": "application/json"}
    call_resp = requests.post(
        "https://api.retellai.com/v2/create-phone-call",
        headers=headers,
        json={
            "from_number": RETELL_FROM_NUMBER,
            "to_number": to_number,
            "agent_id": agent_id,
            "retell_llm_dynamic_variables": dynamic_vars
        },
        timeout=15
    )

    if call_resp.status_code not in (200, 201):
        logger.error("Retell call failed: %s", call_resp.text)
        return jsonify({"error": f"Retell API error: {call_resp.text}"}), 500

    call_id = call_resp.json().get("call_id")
    customer.retell_call_id = call_id
    customer.call_status = "calling"
    db.session.commit()

    logger.info("Retell call initiated: call_id=%s customer=%s", call_id, customer_key)
    return jsonify({"success": True, "call_id": call_id, "call_status": "calling"})


@app.route("/api/retell/webhook", methods=["POST"])
def retell_webhook():
    """Receive Retell AI call completion webhook and update customer call status."""
    payload = request.json or {}
    event = payload.get("event")
    call = payload.get("call", {})

    if event != "call_ended":
        return jsonify({"ok": True})

    call_id = call.get("call_id")
    analysis = call.get("post_call_analysis_data", {})
    interest = analysis.get("customer_interest", "didnt_respond")

    # Map Retell value to our status
    status_map = {
        "expressed_interest": "expressed_interest",
        "not_interested": "not_interested",
        "didnt_respond": "didnt_respond"
    }
    new_status = status_map.get(interest, "didnt_respond")

    customer = Customer.query.filter_by(retell_call_id=call_id, is_current=True).first()
    if customer:
        customer.call_status = new_status
        db.session.commit()
        logger.info("Retell webhook: call_id=%s status=%s customer=%s", call_id, new_status, customer.customer_key)

    return jsonify({"ok": True})


@app.route("/api/customers/<customer_key>/call-status", methods=["GET"])
def get_call_status(customer_key):
    customer = Customer.get_current_by_key(customer_key)
    if not customer:
        return jsonify({"error": "Not found"}), 404
    return jsonify({"call_status": customer.call_status or "not_called", "retell_call_id": customer.retell_call_id})


# ============================================================
# Static serving (KEEP THIS LAST among routes)
# This is what caused your 405 earlier when placed above /api routes.
# ============================================================
@app.route("/", defaults={"path": ""}, methods=["GET"])
@app.route("/<path:path>", methods=["GET"])
def serve(path):
    if path != "" and os.path.exists(os.path.join(app.static_folder, path)):
        return send_from_directory(app.static_folder, path)
    return send_from_directory(app.static_folder, "index.html")


# ============================================================
# Run (KEEP THIS LAST in file)
# ============================================================
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port, debug=True)
