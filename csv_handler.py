import re
import pandas as pd
from io import StringIO

# Column name hints for auto-detection
DATE_HINTS    = ['date', 'transaction date', 'trans date', 'value date',
                  'posting date', 'settlement date', 'effective date']
DESC_HINTS    = ['description', 'narrative', 'narration', 'details', 'memo',
                  'transaction details', 'particulars', 'reference', 'transaction']
AMOUNT_HINTS  = ['amount', 'transaction amount', 'net amount']
DEBIT_HINTS   = ['debit', 'debit amount', 'withdrawals', 'withdrawal', 'dr']
CREDIT_HINTS  = ['credit', 'credit amount', 'deposits', 'deposit', 'cr']

# Prefixes to strip when building merchant keys
_STRIP_PREFIXES = re.compile(
    r'^(EFTPOS|VISA DEBIT|VISA|MASTERCARD|MC|DIRECT DEBIT|DIRECT CREDIT|'
    r'DD|DC|SQ \*|TST\*\s*|PP\.\s*|PAYPAL\s+\d+\s+)',
    re.IGNORECASE
)
# Trailing codes to strip (ref numbers, state abbrevs, asterisk codes)
_STRIP_SUFFIX_CODE  = re.compile(r'\s+[A-Z0-9*]{5,}\s*$')
_STRIP_SUFFIX_STATE = re.compile(r'\s+[A-Z]{2,3}\s*$')
_STRIP_ASTERISK_REF = re.compile(r'\*[A-Z0-9]+')
_STRIP_DATE_IN_DESC = re.compile(r'\b\d{1,2}/\d{1,2}\b')


def _col_lower(df):
    return {c: c.lower().strip() for c in df.columns}


def auto_detect_columns(df):
    """
    Inspect DataFrame column names and return best guesses for each role.
    Returns a dict with keys: date, description, amount, debit, credit.
    Values are column names or None if not found.
    """
    mapping = {'date': None, 'description': None,
               'amount': None, 'debit': None, 'credit': None}
    cols = _col_lower(df)

    for col, lower in cols.items():
        if mapping['date'] is None and any(h in lower for h in DATE_HINTS):
            mapping['date'] = col
        elif mapping['description'] is None and any(h in lower for h in DESC_HINTS):
            mapping['description'] = col
        elif mapping['amount'] is None and any(h == lower for h in AMOUNT_HINTS):
            mapping['amount'] = col
        elif mapping['debit'] is None and any(h in lower for h in DEBIT_HINTS):
            mapping['debit'] = col
        elif mapping['credit'] is None and any(h in lower for h in CREDIT_HINTS):
            mapping['credit'] = col

    return mapping


def parse_csv_file(uploaded_file):
    """
    Read an uploaded Streamlit file object and return a DataFrame.
    Tries to handle banks that put metadata rows before the real header.
    """
    content = uploaded_file.read().decode('utf-8', errors='replace')
    lines = content.splitlines()

    # Find the first line that looks like column headers
    header_idx = 0
    for i, line in enumerate(lines[:15]):
        ll = line.lower()
        if any(h in ll for h in ['date', 'amount', 'description',
                                   'narration', 'debit', 'credit']):
            header_idx = i
            break

    csv_text = '\n'.join(lines[header_idx:])
    df = pd.read_csv(StringIO(csv_text), dtype=str, skipinitialspace=True)
    df.columns = [str(c).strip().strip('"') for c in df.columns]
    # Drop fully-empty rows
    df.dropna(how='all', inplace=True)
    return df


def _parse_date(raw):
    """Try multiple date formats; return ISO string YYYY-MM-DD."""
    raw = str(raw).strip()
    for fmt in ('%d/%m/%Y', '%Y-%m-%d', '%d %b %Y', '%d-%m-%Y',
                '%m/%d/%Y', '%d/%m/%y', '%Y/%m/%d', '%d %B %Y'):
        try:
            return pd.to_datetime(raw, format=fmt).strftime('%Y-%m-%d')
        except Exception:
            pass
    try:
        return pd.to_datetime(raw, dayfirst=True).strftime('%Y-%m-%d')
    except Exception:
        return raw


def _parse_amount(raw):
    """Strip currency symbols / commas and return float, or None on failure."""
    if pd.isna(raw) or str(raw).strip() in ('', '-'):
        return None
    cleaned = re.sub(r'[,$\s]', '', str(raw))
    try:
        return float(cleaned)
    except ValueError:
        return None


def normalize_merchant_key(description):
    """
    Produce a short, normalised key that groups the same merchant across
    slightly different raw descriptions (e.g. different reference codes).
    """
    if not description or str(description).strip() == '':
        return 'UNKNOWN'

    desc = str(description).strip()
    desc = _STRIP_PREFIXES.sub('', desc)
    desc = _STRIP_DATE_IN_DESC.sub('', desc)
    desc = _STRIP_ASTERISK_REF.sub('', desc)
    desc = _STRIP_SUFFIX_CODE.sub('', desc)
    desc = _STRIP_SUFFIX_STATE.sub('', desc)
    desc = ' '.join(desc.split()).upper()
    return desc[:60] if desc else 'UNKNOWN'


def process_transactions(df, column_mapping, source_file):
    """
    Convert a DataFrame into a list of transaction dicts ready for the DB.

    column_mapping keys: date, description, amount, debit, credit
    At minimum, date + description + (amount OR debit/credit) must be present.
    """
    date_col  = column_mapping.get('date')
    desc_col  = column_mapping.get('description')
    amt_col   = column_mapping.get('amount')
    deb_col   = column_mapping.get('debit')
    cre_col   = column_mapping.get('credit')

    if not date_col or not desc_col:
        raise ValueError("Date and description columns are required.")
    if not amt_col and not deb_col and not cre_col:
        raise ValueError("At least one of amount / debit / credit column is required.")

    transactions = []
    skipped = 0

    for _, row in df.iterrows():
        try:
            date = _parse_date(row[date_col])
            description = str(row[desc_col]).strip()
            if not description or description.lower() in ('nan', ''):
                skipped += 1
                continue

            merchant_key = normalize_merchant_key(description)
            is_debit = 1
            amount = 0.0

            if amt_col:
                val = _parse_amount(row[amt_col])
                if val is None:
                    skipped += 1
                    continue
                if val < 0:
                    is_debit = 1
                    amount = abs(val)
                else:
                    # Positive amounts on a single-column statement are usually
                    # credits (income/refunds), but some banks invert this.
                    # We store them as credits so the user sees them but they
                    # don't inflate tax-deductible totals.
                    is_debit = 0
                    amount = val
            else:
                deb = _parse_amount(row.get(deb_col)) if deb_col else None
                cre = _parse_amount(row.get(cre_col)) if cre_col else None
                if deb and deb > 0:
                    amount = deb; is_debit = 1
                elif cre and cre > 0:
                    amount = cre; is_debit = 0
                else:
                    skipped += 1
                    continue

            if amount == 0:
                skipped += 1
                continue

            transactions.append({
                'date': date,
                'raw_description': description,
                'merchant_key': merchant_key,
                'amount': round(amount, 2),
                'is_debit': is_debit,
                'source_file': source_file,
            })

        except Exception:
            skipped += 1

    return transactions, skipped
